"""图组入库与恢复。仅管理显式关联的成员；复用现有表，不迁移历史数据。

文件日志先于移动持久化，system_state 提交标记与业务更新同事务提交。
当前采用同卷、不覆盖重命名；跨卷在预检时拒绝，不回退成 copy/delete。
"""
from __future__ import annotations

import json
import getpass
import os
import platform
import re
import shutil
import stat
import threading
import uuid
from contextlib import contextmanager, ExitStack
from pathlib import Path
from typing import Any

from core.hashing import sha256_file
from core.user_facing_error import UserFacingError, UserFacingFileExistsError
from core.rules.engineering_admission_gate import (
    BLOCKED, INCONCLUSIVE, OVERRIDABLE_ERROR_RULES, REVIEW_REQUIRED, evaluate_gate,
    is_ambiguous_ledger_problem, stable_fingerprint,
)

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_LOCKED = {"reviewing", "review_blocked", "needs_reconcile"}
_FINAL = {"committed", "rolled_back"}
NUMBERED_ARCHIVE_LAYOUT = "numbered_v1"


class AdmissionRecoveryError(RuntimeError):
    """恢复未完成：保留文件及日志，阻止新的入库，等待排除故障后重试。"""


def numbered_archive_root(official):
    official = Path(official).resolve()
    library = next((path for path in (official, *official.parents) if path.name == '型材图库'), None)
    return (library or official).parent / '已替换文档'


def numbered_archive_name(number, role, extension, sequence):
    suffix = '会签' if role == 'countersign' else ''
    name = f'{number}{suffix}（{sequence}）{extension.lower()}'
    filename_key(name)
    return name


def ledger_index_subdirectory(official, workbook, drawing_dir):
    """Identify a ledger parent selected instead of its indexed drawing subdirectory."""
    if not (official and workbook and drawing_dir):
        return None
    ledger, indexed = Path(workbook), Path(drawing_dir)
    if not ledger.is_absolute() or not indexed.is_absolute():
        return None
    official = Path(official).resolve()
    indexed = indexed.resolve()
    if official == ledger.resolve().parent and indexed != official and indexed.is_relative_to(official):
        return indexed
    return None


def check_admission_directory(official, imported, library_id):
    if not imported or imported['library_id'] != library_id:
        return
    expected = ledger_index_subdirectory(official, imported.get('workbook_path'), imported.get('drawing_dir_path'))
    if expected is not None:
        raise UserFacingError('当前正式入库目录是总账所在的上一级，文件会落在历史索引范围外。'
                              f'请在系统设置中将正式入库目录改为「{expected}」。')


def file_absent(value):
    """Only a missing leaf in a reachable directory counts as missing."""
    path = Path(value)
    if not path.is_absolute():
        raise UserFacingError('文件路径未登记为绝对路径，请先核对')
    try:
        info = path.stat()
    except FileNotFoundError:
        if not stat.S_ISDIR(path.parent.stat().st_mode):
            raise UserFacingError('文件所在目录不可用，请先核对')
        try:
            path.lstat()
        except FileNotFoundError:
            return True
        raise UserFacingError('文件路径存在无效的链接，请先核对')
    if not stat.S_ISREG(info.st_mode):
        raise UserFacingError('登记路径不是普通文件，请先核对')
    return False


def missing_drawing_file(row):
    paths = (row.get('official_file_path'),) if row['admission_status'] == 'approved' else (
        row.get('staging_file_path') or row.get('derived_file_path'),)
    for value in (*paths, row.get('source_file_path')):
        if value and file_absent(value):
            return True
    return False


def metadata(row: dict) -> dict:
    value = json.loads(row.get("metadata_json") or "{}")
    if not isinstance(value, dict):
        raise ValueError("图纸元数据格式错误，禁止入库")
    return value


def filename_key(name: str) -> str:
    if (not name or name.endswith((" ", "."))
            or any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name)
            or len(name) > 255):
        raise ValueError(f"不合法的 Windows 文件名: {name!r}")
    base = name.split(".")[0].upper()
    if base in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10))}:
        raise ValueError(f"Windows 保留文件名: {name}")
    return name.casefold()


def move_no_replace(
    src: Path,
    dst: Path,
    *,
    expected_sha256: str | None = None,
    allow_cross_volume: bool = False,
) -> None:
    """不覆盖移动。同卷直接 rename/hardlink；显式启用跨卷时在目标卷 fsync 校验后原子落位再删源。"""
    src_st = src.stat()
    dst_parent_st = dst.parent.stat()
    if src_st.st_dev == dst_parent_st.st_dev:
        if os.name == "nt":
            os.rename(src, dst)
        else:
            os.link(src, dst)
            src.unlink()
        return

    if not allow_cross_volume:
        raise UserFacingError("暂存与正式库必须位于同一卷，跨卷移动未启用")
    if dst.exists():
        raise FileExistsError(f"目标文件已存在，禁止覆盖: {dst.name}")

    digest = expected_sha256 or sha256_file(src)
    tmp = dst.parent / f".guoxuan-xfer-{uuid.uuid4().hex[:12]}{dst.suffix}"
    try:
        with src.open("rb") as rf, tmp.open("wb") as wf:
            shutil.copyfileobj(rf, wf, 1024 * 1024)
            wf.flush()
            os.fsync(wf.fileno())
        if sha256_file(tmp) != digest:
            raise OSError(f"跨卷复制后哈希校验失败: {dst.name}")
        if os.name == "nt":
            os.rename(tmp, dst)
        else:
            os.link(tmp, dst)
            tmp.unlink()
        if sha256_file(dst) != digest:
            raise OSError(f"跨卷落位后哈希校验失败: {dst.name}")
        src.unlink()
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


class AdmissionService:
    def __init__(self, db, safety_guard=None):
        self.db = db
        self.guard = safety_guard
        self.journal_dir = db.db_path.resolve().parent / (db.db_path.name + ".admission-journal")

    @contextmanager
    def exclusive(self):
        key = str(self.db.db_path.resolve()).casefold()
        with _LOCKS_GUARD:
            mutex = _LOCKS.setdefault(key, threading.RLock())
        with mutex:
            self.journal_dir.mkdir(parents=True, exist_ok=True)
            with (self.journal_dir / "writer.lock").open("a+b") as lock:
                if os.fstat(lock.fileno()).st_size == 0:
                    lock.write(b"0")
                    lock.flush()
                lock.seek(0)
                if os.name == "nt":
                    import msvcrt
                    try:
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    except OSError as exc:
                        raise AdmissionRecoveryError("另一进程正在入库或恢复，请稍后重试") from exc
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    yield
                finally:
                    lock.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(lock, fcntl.LOCK_UN)

    def group(self, drawing_id: int, conn=None) -> list[dict]:
        if conn is None:
            with self.db.connect() as connection:
                return self.group(drawing_id, connection)
        raw = conn.execute("SELECT * FROM drawings WHERE id = ?", (drawing_id,)).fetchone()
        if not raw:
            raise ValueError(f"图纸记录不存在: id={drawing_id}")
        row = dict(raw)
        group = metadata(row).get("admission_group")
        if not group:
            return [row]
        ids = group.get("member_ids", [])
        if (not group.get("id") or not isinstance(ids, list) or not ids
                or any(type(i) is not int for i in ids)
                or drawing_id not in ids or ids != sorted(set(ids))):
            raise ValueError("图组成员清单损坏，禁止部分入库")
        placeholders = ",".join("?" for _ in ids)
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM drawings WHERE id IN ({placeholders}) ORDER BY id", ids)]
        if len(rows) != len(ids) or any(
            metadata(r).get("admission_group") != group or r["library_id"] != row["library_id"]
            for r in rows
        ):
            raise ValueError("图组关联不完整，禁止部分入库")
        return rows

    @staticmethod
    def _roles(rows):
        roles = []
        for row in rows:
            fmt = str(row["file_format"]).lower()
            role = "cad" if fmt in {"dwg", "dxf"} else (
                "countersign" if fmt == "pdf" and row["is_countersigned"] else fmt)
            if role not in {"cad", "pdf", "countersign"} or role in roles:
                raise ValueError("图组存在重复或不支持的文件角色，请先人工核对关联")
            roles.append(role)

    def link(self, drawing_ids: list[int], expected_versions: dict[int, int]) -> str:
        ids = sorted(set(drawing_ids))
        if len(ids) < 2 or set(ids) != set(expected_versions):
            raise ValueError("至少勾选两个文件，并提供全部成员版本")
        with self.exclusive(), self.db.connect() as conn:
            # 未完成操作必须先由配置了正确根目录的启动恢复流程处理。
            for path in self.journal_dir.glob("*.json"):
                if json.loads(path.read_text(encoding="utf-8"))["state"] not in _FINAL:
                    raise AdmissionRecoveryError("存在未完成入库操作，请先恢复后再关联图组")
            conn.execute("BEGIN IMMEDIATE")
            rows = []
            for did in ids:
                members = self.group(did, conn)
                row = next(r for r in members if r["id"] == did)
                if len(members) > 1 or metadata(row).get("admission_group"):
                    raise ValueError("成员已有图组关联，禁止静默重组")
                if (row["admission_status"] == "approved" or row["review_status"] in _LOCKED
                        or row["admission_status"] in {"void", "failed", "superseded"}
                        or row["void_status"] != "valid"):
                    raise PermissionError("只能关联有效、未正式入库且可审核的文件")
                if row["version"] != expected_versions[did]:
                    raise ValueError("图组版本冲突，请刷新后重新勾选")
                rows.append(row)
            if len({r["library_id"] for r in rows}) != 1:
                raise ValueError("禁止跨图库关联")
            numbers = {str(r["drawing_no"]).strip().upper() for r in rows if r["drawing_no"]}
            if len(numbers) > 1:
                raise ValueError("图号不一致，请先核对后再关联")
            self._roles(rows)
            gid = uuid.uuid4().hex
            from core.database import utc_now_iso
            now = utc_now_iso()
            for row in rows:
                meta = metadata(row)
                meta["admission_group"] = {"id": gid, "member_ids": ids}
                conn.execute("UPDATE drawings SET metadata_json=?, version=version+1, updated_at=? WHERE id=?",
                             (json.dumps(meta, ensure_ascii=False), now, row["id"]))
                self._history(conn, row, row["drawing_no"], row["review_status"],
                              "link_group", f"人工关联图组 {gid}: {ids}", "local_user", now)
            return gid

    def _write(self, plan: dict) -> None:
        if "runtime_mode" not in plan:
            plan["runtime_mode"] = os.environ.get("GDL_RUNTIME_MODE", "PRODUCTION")
        if "data_root_fingerprint" not in plan:
            from core.recovery import compute_data_root_fingerprint

            root = Path(os.environ.get("GDL_DATA_ROOT", "").strip() or self.db.db_path.resolve().parent.parent)
            plan["data_root_fingerprint"] = compute_data_root_fingerprint(root)
        path = self.journal_dir / (plan["id"] + ".json")
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(plan, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)

    def _committed(self, plan) -> bool:
        return self.db.get_state("admission_operation:" + plan["id"]) == "committed"

    def _check_path(self, path: Path):
        if self.guard is not None:
            self.guard.assert_writable(path, operation="drawing_group_move")

    def _validate_plan(self, plan, official, pending):
        if (plan.get("database") != str(self.db.db_path.resolve())
                or plan.get("kind") not in {"approve", "void", "ledger_edit"}
                or uuid.UUID(hex=plan["id"]).hex != plan["id"]):
            raise AdmissionRecoveryError("操作日志身份不匹配")
        env_mode = os.environ.get("GDL_RUNTIME_MODE", "").strip()
        plan_mode = str(plan.get("runtime_mode") or "").strip()
        if env_mode and plan_mode and plan_mode != env_mode:
            raise AdmissionRecoveryError(
                f"拒绝跨环境事务自动恢复：日志属于 {plan_mode}，当前环境为 {env_mode}"
            )
        for key, configured in (("official_root", official), ("pending_root", pending)):
            recorded = plan.get(key)
            if configured is not None and recorded and Path(recorded).resolve() != Path(configured).resolve():
                raise AdmissionRecoveryError("目录配置已变化，禁止自动恢复到其他目录")
        if plan.get('replacement'):
            replacement = plan['replacement']
            official_root = Path(plan['official_root']).resolve()
            legacy = official_root.parent / 'VersionArchive'
            layout = plan.get('archive_layout')
            if layout == NUMBERED_ARCHIVE_LAYOUT:
                archive = numbered_archive_root(official_root)
                assets = self.journal_dir / 'version-assets' / plan['id']
                sequence = plan.get('archive_sequence')
                if type(sequence) is not int or sequence < 1:
                    raise AdmissionRecoveryError('归档序号无效')
            elif layout is None:
                archive = assets = legacy / plan['id']
            else:
                raise AdmissionRecoveryError('未知的版本归档格式')
            self._check_path(archive)
            self._check_path(assets)
            if Path(plan.get('archive_root','')).resolve()!=archive:
                raise AdmissionRecoveryError('版本归档目录与事务不匹配')
            if replacement.get('archive_workbook') and Path(replacement['archive_workbook']).resolve()!=assets/'ledger_before.xls':
                raise AdmissionRecoveryError('旧版总账归档路径不匹配')
            if (set(i['drawing_id'] for i in plan['files'])
                    !=set(replacement['old_ids'])|set(replacement['new_ids'])):
                raise AdmissionRecoveryError('版本文件清单与替换记录不一致')
            if layout == NUMBERED_ARCHIVE_LAYOUT and replacement['restore']:
                previous = replacement.get('restore_from_operation', '')
                if not re.fullmatch(r'[0-9a-f]{32}', previous) or previous == plan['id']:
                    raise AdmissionRecoveryError('恢复来源事务编号无效')
                previous_plan = json.loads((self.journal_dir / (previous + '.json')).read_text(encoding='utf-8'))
                if (previous_plan['id'] != previous or previous_plan['database'] != plan['database']
                        or not self._committed(previous_plan)):
                    raise AdmissionRecoveryError('恢复来源事务未提交或身份不匹配')
                previous_files = {item['drawing_id']: item for item in previous_plan['files']
                                  if item['drawing_id'] in previous_plan['replacement']['old_ids']}
        for item in plan["files"]:
            src, dst = Path(item["src"]), Path(item["dst"])
            self._check_path(src)
            self._check_path(dst)
            roots = [Path(plan[k]).resolve() for k in ("official_root", "pending_root") if plan.get(k)]
            for extra_root in plan.get("source_official_roots") or []:
                extra = Path(extra_root).resolve()
                self._check_path(extra)
                roots.append(extra)
            if plan.get('replacement'):
                roots.extend((archive, legacy))
                if item['drawing_id'] in replacement['old_ids']:
                    if (item.get('archive_kind') != 'ledger_source' and src.parent != official_root) or dst.parent != archive:
                        raise AdmissionRecoveryError('旧版归档路径不匹配')
                    if layout == NUMBERED_ARCHIVE_LAYOUT:
                        row = self.db.get_drawing(item['drawing_id'])
                        if not row:
                            raise AdmissionRecoveryError('归档图纸记录不存在')
                        from core.drawing_replacement import role, numbered_archive_source_name
                        name_fn = (numbered_archive_source_name if item.get('archive_kind') == 'ledger_source'
                                   else numbered_archive_name)
                        expected = name_fn(replacement['number'], role(row), src.suffix,
                                           item.get('archive_sequence') or sequence)
                        if dst.name != expected:
                            raise AdmissionRecoveryError('旧版归档文件名与事务不匹配')
                elif item.get('archive_kind') == 'ledger_source_restore':
                    if src.parent != archive:
                        raise AdmissionRecoveryError('总账原件恢复来源不属于版本归档')
                elif dst.parent != official_root:
                    raise AdmissionRecoveryError('新版正式路径不匹配')
                elif layout == NUMBERED_ARCHIVE_LAYOUT:
                    if replacement['restore']:
                        previous_item = previous_files.get(item['drawing_id'])
                        if (src.parent != archive and
                                (src.parent.parent != legacy or not re.fullmatch(r'[0-9a-f]{32}', src.parent.name))):
                            raise AdmissionRecoveryError('恢复来源不属于版本归档')
                        if (not previous_item or Path(previous_item['dst']) != src
                                or previous_item['sha256'] != item['sha256']):
                            raise AdmissionRecoveryError('恢复文件与对应历史归档不一致')
                    elif not src.is_relative_to(Path(plan['pending_root']).resolve()):
                        raise AdmissionRecoveryError('新版来源不属于待审核目录')
            if plan['kind']=='ledger_edit' and plan.get('rename_root'):
                root=Path(plan['rename_root']).resolve()
                row=self.db.get_drawing(item['drawing_id'])
                if (not row or src.parent!=root or dst.parent!=root
                        or row['source_file_path'] and Path(row['source_file_path']).resolve() in (src,dst)
                        or not any(row.get(k) and Path(row[k]).resolve() in (src,dst)
                                   for k in ('derived_file_path','staging_file_path','official_file_path'))):
                    raise AdmissionRecoveryError('改名日志与当前拆分文件不匹配')
                configured=[Path(p).resolve() for p in (official,pending) if p]
                if configured and not any(root.is_relative_to(p) for p in configured):
                    raise AdmissionRecoveryError('改名文件不属于当前图库目录')
                roots=[root]
            if not roots or any(not any(p.resolve().is_relative_to(root) for root in roots) for p in (src, dst)):
                raise AdmissionRecoveryError("操作日志包含越界文件路径")
        if plan.get("orphan_archive") and plan.get("replacement"):
            # 历史图纸目录里的总账旧图也走这条归档通道，来源目录由 ledger_source_roots 声明。
            allowed_sources = [official_root.resolve()]
            for extra in plan.get("ledger_source_roots") or []:
                extra_root = Path(extra).resolve()
                self._check_path(extra_root)
                allowed_sources.append(extra_root)
            for item in plan["orphan_archive"]:
                src, dst = Path(item["src"]).resolve(), Path(item["dst"]).resolve()
                self._check_path(src)
                self._check_path(dst)
                if not any(src.parent == root for root in allowed_sources) or dst.parent != archive:
                    raise AdmissionRecoveryError("孤立旧文件归档路径与事务不匹配")

    def _rollback(self, plan):
        errors = []
        if plan.get("ledger"):
            try:
                from modules.ledger_admission import rollback
                rollback(plan)
            except Exception as exc:
                errors.append(str(exc))
        for item in reversed(plan["files"]):
            src, dst = Path(item["src"]), Path(item["dst"])
            try:
                if src == dst:
                    continue
                if src.exists():
                    # 替换尚未开始时，新版目标仍由旧版占用；这不是重复副本。
                    predecessor_unmoved = plan.get('replacement') and dst.is_file() and any(
                        other['src']==str(dst) and not Path(other['dst']).exists()
                        and sha256_file(dst)==other['sha256'] for other in plan['files'] if other is not item)
                    if (
                        plan.get("allow_cross_volume")
                        and not predecessor_unmoved
                        and src.is_file() and sha256_file(src) == item["sha256"]
                        and dst.is_file() and sha256_file(dst) == item["sha256"]
                    ):
                        # 跨卷复制在删源前中断：源文件校验无误，安全清理目标副本。
                        dst.unlink()
                    elif (not src.is_file() or sha256_file(src) != item["sha256"]
                            or (dst.exists() and not predecessor_unmoved)):
                        raise AdmissionRecoveryError(f"源文件变化或两侧同时存在: {src}")
                elif dst.is_file() and sha256_file(dst) == item["sha256"]:
                    src.parent.mkdir(parents=True, exist_ok=True)
                    self._check_path(src)
                    if plan.get("allow_cross_volume"):
                        move_no_replace(
                            dst,
                            src,
                            expected_sha256=item["sha256"],
                            allow_cross_volume=True,
                        )
                    else:
                        move_no_replace(dst, src)
                    if sha256_file(src) != item["sha256"]:
                        raise AdmissionRecoveryError(f"回滚校验失败: {src}")
                else:
                    raise AdmissionRecoveryError(f"文件丢失或内容变化: {dst}")
            except Exception as exc:
                errors.append(str(exc))
        for item in reversed(plan.get("orphan_archive") or []):
            # 没有数据库关联的同名旧图：替换前被移入版本归档，回滚必须搬回正式目录。
            src, dst = Path(item["src"]), Path(item["dst"])
            try:
                if src == dst:
                    continue
                if src.is_file() and sha256_file(src) == item["sha256"]:
                    continue  # 还没搬走
                if not src.exists() and dst.is_file() and sha256_file(dst) == item["sha256"]:
                    src.parent.mkdir(parents=True, exist_ok=True)
                    self._check_path(src)
                    if plan.get("allow_cross_volume"):
                        move_no_replace(dst, src, expected_sha256=item["sha256"],
                                        allow_cross_volume=True)
                    else:
                        move_no_replace(dst, src)
                    if sha256_file(src) != item["sha256"]:
                        raise AdmissionRecoveryError(f"孤立旧文件回滚校验失败: {src}")
                elif src.exists() and dst.exists():
                    raise AdmissionRecoveryError(f"孤立旧文件两侧同时存在: {src}")
                else:
                    raise AdmissionRecoveryError(f"孤立旧文件丢失或内容变化: {dst}")
            except Exception as exc:
                errors.append(str(exc))
        plan["state"] = "needs_reconcile" if errors else "rolled_back"
        plan["recovery_errors"] = errors
        self._write(plan)
        if errors:
            raise AdmissionRecoveryError("整组回滚未完成，已保留日志并阻止继续入库: " + "; ".join(errors))

    def _recover_locked(self, official=None, pending=None):
        recovered = []
        for path in sorted(self.journal_dir.glob("*.json")):
            try:
                plan = json.loads(path.read_text(encoding="utf-8"))
                if plan["state"] in _FINAL:
                    from modules.ledger_admission import cleanup_finished
                    if (plan.get('ledger') and plan.get('cleanup_ledger_temp')
                            and Path(plan['ledger']['backup']).parent.exists()):
                        if path.stem != plan['id']:
                            raise AdmissionRecoveryError('操作日志文件名不匹配')
                        self._validate_plan(plan, official, pending)
                        from modules.ledger_admission import validate
                        validate(self.db, plan, self.guard)
                        cleanup_finished(plan)
                    continue
                if path.stem != plan["id"]:
                    raise AdmissionRecoveryError("操作日志文件名不匹配")
                self._validate_plan(plan, official, pending)
                with ExitStack() as resources:
                    if plan.get("ledger"):
                        from modules.ledger_admission import validate, workbook_lock, ledger_mutex, verify
                        target = validate(self.db, plan, self.guard)
                        resources.enter_context(ledger_mutex(target))
                        resources.enter_context(workbook_lock(target if target.exists() else plan["ledger"]["backup"]))
                        if self._committed(plan):
                            verify(plan)
                    if not self._committed(plan):
                        self._rollback(plan)
                        resources.close()
                        from modules.ledger_admission import cleanup_finished
                        cleanup_finished(plan)
                        recovered.append(plan["id"])
                        continue
                if self._committed(plan):
                    destinations = {item['dst'] for item in plan['files']} if plan.get('replacement') else set()
                    for item in plan["files"]:
                        dst, src = Path(item["dst"]), Path(item["src"])
                        if (
                            plan.get("allow_cross_volume")
                            and src != dst and src.is_file() and sha256_file(src) == item["sha256"]
                            and dst.is_file() and sha256_file(dst) == item["sha256"]
                            and str(src) not in destinations
                        ):
                            # 跨卷复制已在目标落盘且数据库已提交，仅未完成删除旧暂存源。
                            src.unlink()
                        if (not dst.is_file() or sha256_file(dst) != item["sha256"]
                                or (src != dst and src.exists() and str(src) not in destinations)):
                            raise AdmissionRecoveryError(f"数据库已提交，但文件核验失败: {dst}")
                    plan["state"] = "committed"
                    self._write(plan)
                    from modules.ledger_admission import cleanup_finished
                    cleanup_finished(plan)
                recovered.append(plan["id"])
            except Exception as exc:
                raise AdmissionRecoveryError(f"恢复被阻断 ({path.name}): {exc}") from exc
        return recovered

    def recover(self, official=None, pending=None):
        with self.exclusive():
            return self._recover_locked(official, pending)

    @staticmethod
    def _history(conn, old, number, status, action, comment, reviewer, now):
        conn.execute("""INSERT INTO review_history(
            drawing_id,action,old_drawing_no,new_drawing_no,old_status,new_status,comment,reviewer,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?)""",
                     (old["id"], action, old["drawing_no"], number, old["review_status"],
                      status, comment, reviewer, now))

    def _commit(self, plan, rows, primary, options):
        from core.database import utc_now_iso
        now = utc_now_iso()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if plan.get('replacement'):
                fresh=[dict(conn.execute('SELECT * FROM drawings WHERE id=?',(r['id'],)).fetchone()) for r in rows]
            else:
                fresh = self.group(primary, conn)
            if ({r["id"]: r["version"] for r in fresh} != {r["id"]: r["version"] for r in rows}
                    or [metadata(r).get("admission_group") for r in fresh]
                    != [metadata(r).get("admission_group") for r in rows]):
                raise ValueError("并发版本冲突：图组已变化，请刷新")
            if plan.get('replacement'):
                for item in plan['files']:
                    if not Path(item['dst']).is_file() or sha256_file(item['dst'])!=item['sha256']:
                        raise ValueError('版本文件在提交前发生变化，禁止提交')
                from core.drawing_replacement import commit_archives
                commit_archives(self,conn,plan,options,now)
            missing_files = plan.get('missing_official_files', {})
            if any(not file_absent(path) for path in missing_files.values()):
                raise ValueError('缺失文件在提交前重新出现，请重新核对')
            files = {item["drawing_id"]: item for item in plan["files"]}
            for row in fresh:
                meta = metadata(row)
                old_material = meta.get("manual_confirmed_material")
                if old_material is None:
                    old_material = (meta.get("recognition_evidence") or {}).get("extracted_material", "")
                item = files.get(row["id"])
                updates: dict[str, Any] = {"version": row["version"] + 1, "updated_at": now}
                number = options.get("new_drawing_no", row["drawing_no"])
                if plan["kind"] == "approve":
                    uid = row["unit_id"]
                    if uid:
                        ids = [r["id"] for r in rows]
                        dup = conn.execute(
                            f"SELECT id FROM drawings WHERE library_id=? AND unit_id=? "
                            f"AND admission_status='approved' AND id NOT IN ({','.join('?' for _ in ids)})",
                            [row["library_id"], uid, *ids]).fetchone()
                        if dup:
                            raise ValueError("同一拆分单元已存在正式入库记录，禁止重复写入")
                    meta.update(admission_status="approved", official_file_path=item["dst"])
                    updated_dimensions=plan.get('dimension_updates',{}).get(row['id'])
                    if updated_dimensions:meta.setdefault('recognition_evidence',{})['profile_dimensions']=updated_dimensions
                    if (plan.get('section_descriptor') and plan.get('section_source_id')==row['id']
                            and plan.get('ledger',{}).get('receipt',{}).get('section_inserted')):
                        meta.setdefault('recognition_evidence',{})['section_preview']=plan['section_descriptor']
                    if plan.get('replacement'):
                        meta['replacement_receipt']={'operation_id':plan['id'],
                            'previous_ids':plan['replacement']['old_ids']}
                        meta.pop('admission_group',None)
                    if plan.get("ledger"):
                        meta.pop('ledger_void',None)
                        meta.pop('ledger_draft_fields',None)
                        if plan['ledger'].get('values'):
                            from modules.ledger_admission import HEADERS
                            meta['ledger_fields']={h:v for h,v in zip(HEADERS,plan['ledger']['values']) if h!=HEADERS[4]}
                        meta["ledger_admission"] = {"operation_id": plan["id"],
                            "workbook": plan["ledger"]["target"], **plan["ledger"]["receipt"],
                            "dimensions": plan["ledger"]["dimensions"]}
                    if row["staging_file_path"]:
                        meta["last_staging_file_path"] = row["staging_file_path"]
                    meta.pop("staging_file_path", None)
                    if options.get("manual_confirmed_material") is not None:
                        meta["manual_confirmed_material"] = options["manual_confirmed_material"].strip()
                    if row["void_status"] != "valid":
                        meta.update(is_void=False, void_status="valid")
                        ev = json.loads(row["void_evidence_json"] or "{}")
                        ev.update(void_status="valid", restored_by=options["reviewer"], restored_at=now)
                        meta["void_evidence"] = ev
                        meta["anomaly_flags"] = [f for f in meta.get("anomaly_flags", []) if f != "void_drawing"]
                        updates["void_evidence_json"] = json.dumps(ev, ensure_ascii=False)
                    updates.update(drawing_no=number, review_status="confirmed", admission_status="approved",
                                   void_status="valid", staging_file_path="", official_file_path=item["dst"],
                                   derived_file_path=item["dst"], derived_sha256=item["sha256"],
                                   approved_at=row["approved_at"] or now,
                                   approved_by=row["approved_by"] or options["reviewer"])
                    if options.get("drawing_title") is not None:
                        updates["drawing_title"] = options["drawing_title"].strip()
                        meta['manual_title_overridden']=True
                    if number != row["drawing_no"]:
                        updates["recognition_method"] = "manual"
                        if row["organized_path"]:
                            updates["organized_status"] = "needs_reorganize"
                            meta["organized_status"] = "needs_reorganize"
                    if row["id"] == primary and row["file_format"] == "pdf" and options.get("is_countersigned") is not None:
                        cs = bool(options["is_countersigned"])
                        updates.update(is_countersigned=int(cs), countersign_source="manual_on" if cs else "manual_off")
                        meta.update(is_countersigned=cs, countersign_source=updates["countersign_source"])
                    action = options["action"]
                    if action == "confirm" and row["drawing_no"] not in ("", number):
                        action = "modify_no"
                else:
                    ev = json.loads(row["void_evidence_json"] or "{}")
                    ev.update(detected=True, void_status="void", source="manual_confirmed",
                              confirmed_by=options["reviewer"], confirmed_at=now, operation_id=plan['id'])
                    ev.setdefault("reasons", ["人工确认作废"])
                    ev.setdefault("previous_review_status", row["review_status"])
                    if options["comment"]:
                        ev["confirm_comment"] = options["comment"]
                    meta.update(is_void=True, void_status="void", void_evidence=ev, admission_status="void")
                    if plan.get('missing_ledger_row'):
                        meta['ledger_void'] = {'operation_id':plan['id'], 'externally_removed':True,
                                               'previous_admission':meta.pop('ledger_admission', None)}
                    if plan.get('ledger'):
                        meta['ledger_void']={'operation_id':plan['id'],'workbook':plan['ledger']['target'],
                            **plan['ledger']['receipt'],'previous_usage_status':plan['ledger'].get('previous_usage_status'),
                            'previous_values':plan['ledger'].get('previous_values'),
                            'previous_section_image_path':plan['ledger'].get('previous_section_image_path')}
                    meta.pop("official_file_path", None)
                    if "void_drawing" not in meta.setdefault("anomaly_flags", []):
                        meta["anomaly_flags"].append("void_drawing")
                    updates.update(review_status="void", void_status="void", admission_status="void",
                                   official_file_path="", void_evidence_json=json.dumps(ev, ensure_ascii=False))
                    if item:
                        updates.update(staging_file_path=item["dst"], derived_file_path=item["dst"])
                        meta["staging_file_path"] = item["dst"]
                    elif str(row['id']) in missing_files:
                        missing = Path(missing_files[str(row['id'])])
                        ev['missing_official_file'] = str(missing)
                        for field in ('staging_file_path', 'derived_file_path'):
                            if row[field] and Path(row[field]).resolve() == missing:
                                updates[field] = ''
                                meta.pop(field, None)
                        updates['void_evidence_json'] = json.dumps(ev, ensure_ascii=False)
                    action = "confirm_void"
                new_material = meta.get("manual_confirmed_material", old_material)
                changes = {}
                for field, before, after in (
                    ("drawing_no", row["drawing_no"], updates.get("drawing_no", row["drawing_no"])),
                    ("drawing_title", row["drawing_title"], updates.get("drawing_title", row["drawing_title"])),
                    ("material", old_material, new_material),
                    ("review_status", row["review_status"], updates.get("review_status", row["review_status"])),
                    ("is_countersigned", row["is_countersigned"], updates.get("is_countersigned", row["is_countersigned"])),
                ):
                    if before != after:
                        changes[field] = {"old": before, "new": after}
                if changes:
                    meta.setdefault("change_history", []).append({
                        "operation_id": plan["id"], "changes": changes,
                        "operator": options["reviewer"], "machine_name": platform.node(),
                        "changed_at": now, "reason": options["comment"],
                    })
                updates["metadata_json"] = json.dumps(meta, ensure_ascii=False)
                result = conn.execute(
                    "UPDATE drawings SET " + ",".join(f"{key}=?" for key in updates)
                    + " WHERE id=? AND version=?", [*updates.values(), row["id"], row["version"]])
                if result.rowcount != 1:
                    raise ValueError("图组版本冲突")
                self.db._close_non_material_issues_for_unit(
                    conn, library_id=row["library_id"], unit_id=row["unit_id"], resolved_no=number, now=now)
                history_comment = options["comment"] or f"整组{plan['kind']} 操作 {plan['id']}"
                labels = {"drawing_title": "名称", "material": "材质"}
                details = [f"{labels[key]}：{value['old']} → {value['new']}"
                           for key, value in changes.items() if key in labels]
                if details:
                    history_comment += "；" + "；".join(details)
                history_comment += "；电脑：" + platform.node()
                self._history(conn, row, number, updates["review_status"], action,
                              history_comment, options["reviewer"], now)
            if plan['kind']=='approve':
                from modules.ledger_admission import commit_index
                commit_index(self.db,conn,plan,rows,now)
            elif plan['kind']=='void':
                from core.void_ledger import commit
                commit(self.db,conn,plan,rows,now)
            self.db.consume_review_decisions(plan.get("consumed_decision_ids") or [], plan["id"], conn)
            conn.execute("INSERT INTO system_state(key,value,updated_at) VALUES (?,'committed',?)",
                         ("admission_operation:" + plan["id"], now))

    def execute(self, kind, drawing_id, *, official=None, pending=None, expected_version=None,
                expected_group_versions=None, allow_cross_volume: bool = False,
                allow_ambiguous_ledger: bool = False, **options):
        if kind not in {"approve", "void"}:
            raise UserFacingError("不支持的图组操作")
        options.setdefault("reviewer", "local_user")
        if not options["reviewer"] or options["reviewer"] == "local_user":
            options["reviewer"] = getpass.getuser()
        options.setdefault("comment", "")
        options.setdefault("action", "confirm")
        if kind == "approve":
            options["new_drawing_no"] = str(options.get("new_drawing_no") or "").strip().upper()
            if not options["new_drawing_no"]:
                raise UserFacingError("图号不能为空，无法通过审核正式入库")
        official = Path(official).resolve() if official else None
        pending = Path(pending).resolve() if pending else None
        if official and pending and (official.is_relative_to(pending) or pending.is_relative_to(official)):
            raise ValueError("正式库与暂存区必须是独立目录")
        with self.exclusive(), ExitStack() as resources:
            self._recover_locked(official, pending)
            rows = self.group(drawing_id)
            if any(r['admission_status']=='superseded' for r in rows):
                raise PermissionError('归档版本只能通过受控版本恢复入口重新启用')
            primary = next(r for r in rows if r["id"] == drawing_id)
            if expected_version is not None and primary["version"] != expected_version:
                raise ValueError("记录版本已变化（乐观锁拦截），请刷新页面")
            versions = {r["id"]: r["version"] for r in rows}
            if expected_group_versions is not None and versions != expected_group_versions:
                raise ValueError("图组版本冲突，请刷新所有关联文件")
            if kind == "approve":
                if any(row['admission_status'] != 'approved' for row in rows):
                    imported = self.db.get_current_ledger_import(primary['library_id'], official)
                    check_admission_directory(official, imported, primary['library_id'])
                effective_rows = [dict(r) for r in rows]
                for r in effective_rows:
                    if r["id"] == drawing_id and r["file_format"] == "pdf" and options.get("is_countersigned") is not None:
                        r["is_countersigned"] = int(bool(options["is_countersigned"]))
                self._roles(effective_rows)
                # 先保留同一拆分单元不可重复入库的业务错误，再检查目标文件名。
                # 提交事务中仍复查，避免把预检当作并发约束。
                ids = [r["id"] for r in rows]
                with self.db.connect() as conn:
                    for row in rows:
                        if row["unit_id"] and conn.execute(
                            f"SELECT 1 FROM drawings WHERE library_id=? AND unit_id=? "
                            f"AND admission_status='approved' AND id NOT IN ({','.join('?' for _ in ids)})",
                            [row["library_id"], row["unit_id"], *ids],
                        ).fetchone():
                            raise ValueError("同一拆分单元已存在正式入库记录，禁止重复写入")
            files, names, source_official_roots = [], set(), set()
            missing_files = {}
            missing_evidence = False
            other_official_paths = set()
            if kind == 'void' and any(r['admission_status'] == 'approved' for r in rows):
                with self.db.connect() as conn:
                    other_official_paths = {Path(r['official_file_path']).resolve() for r in conn.execute(
                        "SELECT id,official_file_path FROM drawings WHERE COALESCE(official_file_path,'')!=''")
                        if r['id'] not in versions}
            for row in rows:
                meta = metadata(row)
                if row["review_status"] in _LOCKED:
                    if (kind != 'void' or row['review_status'] != 'review_blocked'
                            or not missing_drawing_file(row)):
                        raise PermissionError("图组中存在审校锁定成员，禁止操作")
                    missing_evidence = True
                if kind == "approve" and (
                    meta.get("integrity_ok") is False or row["review_status"] == "rejected"
                    or (row["void_status"] != "valid" and not options.get("allow_restore_valid"))
                ):
                    raise PermissionError("图组含失败或作废成员，请先核对恢复有效")
                if kind == "void" and row["admission_status"] != "approved":
                    continue  # 待审作废只改状态，绝不移动或删除文件。
                source = str(row["official_file_path"] if row["admission_status"] == "approved"
                             else (row["staging_file_path"] or row["derived_file_path"]))
                src = Path(source).resolve() if source else None
                original = Path(row["source_file_path"]).resolve()
                # 正式库与总账图纸目录常常就是同一位置，已正式入库的文件退库时
                # 必须允许退回/清除；只有非退库场景才拦"移动原始工程总图"。
                if src == original and not (kind == "void"
                                            and row["admission_status"] == "approved"):
                    raise PermissionError("安全拦截：禁止移动原始工程总图")
                if src is None or (kind != 'void' and not src.is_file()):
                    raise FileNotFoundError(f"关联文件缺失: id={row['id']}")
                if src.suffix.lower() != "." + str(row["file_format"]).lower():
                    raise UserFacingError(f"文件格式与登记不一致: {src.name}")
                self._check_path(Path(source))
                if row["admission_status"] == "approved":
                    if not official or (pending and (src == pending or src.is_relative_to(pending))):
                        raise UserFacingError("正式文件路径与配置不一致")
                    if kind == 'void' and src in other_official_paths:
                        raise UserFacingError('正式文件也被其他图组引用，请先核对')
                    if not src.is_relative_to(official):
                        # 允许用户在设置页切换正式入库目录后，继续作废或编辑此前已入库到旧正式目录的图纸；
                        # 仍通过 SafetyGuard 可写校验、原始总图排重校验与下方 SHA-256 校验保证安全。
                        with self.db.connect() as conn:
                            source_paths = [
                                r[0]
                                for r in conn.execute(
                                    "SELECT DISTINCT source_file_path FROM drawings WHERE COALESCE(source_file_path,'')!=''"
                                )
                            ]
                        if any(src == Path(p).resolve() for p in source_paths):
                            raise PermissionError("安全拦截：禁止移动原始工程总图")
                        source_official_roots.add(str(src.parent.resolve()))
                    if kind == 'void' and file_absent(source):
                        missing_files[str(row['id'])] = str(src)
                        continue
                    if kind == "approve":
                        dst = src  # 已入库编辑不移动、不重命名既有文件。
                    else:
                        if not pending:
                            raise UserFacingError("撤销正式入库需要配置暂存目录")
                        run = str(row["agent_run_id"] or f"lib_{row['library_id']}")
                        if Path(run).name != run or run in {".", ".."}:
                            raise UserFacingError("不合法的批次目录")
                        dst = pending / run / src.name
                else:
                    if not pending or not src.is_relative_to(pending) or not official:
                        raise UserFacingError("仅允许将配置的待审核暂存区拆分件移入正式库")
                    # 新入库使用人工最终确认图号，暂存 UUID 只作为内部单元标识。
                    # 已入库编辑仍走上方 dst=src 分支，不批量重命名历史文件。
                    countersigned = bool(row["is_countersigned"])
                    if row["id"] == drawing_id and options.get("is_countersigned") is not None:
                        countersigned = bool(options["is_countersigned"])
                    suffix = "会签" if str(row["file_format"]).lower() == "pdf" and countersigned else ""
                    filename_key(options["new_drawing_no"])
                    name = options["new_drawing_no"] + suffix + src.suffix.lower()
                    filename_key(name)  # 禁止用替换字符静默改变图号；非法名称直接停止整组。
                    dst = official / name
                self._check_path(dst)
                key = filename_key(dst.name)
                if key in names:
                    raise UserFacingFileExistsError(
                        f"整组停止：组内文件名冲突，有两个文件会落成 {dst.name}，"
                        "请先核对图号（会签版与普通版同名也会撞）")
                names.add(key)
                if src != dst:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if any(p.name.rstrip(' .').casefold() == key for p in dst.parent.iterdir()):
                        raise UserFacingFileExistsError(
                            f"整组停止：文件名冲突，正式库里已经有 {dst.name}。"
                            "请改用「替换已有版本」，由程序先把旧图归档再放入新图；"
                            "不要直接删正式库文件，删了就没有可回退的旧版")
                    if src.stat().st_dev != dst.parent.stat().st_dev and not allow_cross_volume:
                        raise UserFacingError("暂存与正式库必须位于同一卷，跨卷移动未启用")
                digest = sha256_file(src)
                if row["derived_sha256"] and digest != row["derived_sha256"]:
                    raise UserFacingError(f"关联文件内容已变化，请重新核对: {src.name}")
                files.append({"drawing_id": row["id"], "src": str(src), "dst": str(dst), "sha256": digest})
            # === 统一工程规则入库门禁（单张/批量/自动/内部 API 共用）===
            # 调用方传入的 rule_snapshot/allow_override/reviewer/comment 一律不作为放行依据。
            consumed_decision_ids: List[int] = []
            ambiguous_ledger_overrides: List[int] = []
            # 仅对「首次入库」（存在尚未正式入库的成员）执行工程规则门禁；
            # 已入库图纸的编辑改号/材质（admission_status=='approved' 的 modify_no 流程）
            # 走 UI 编辑器自有二次确认，不构成“冲突图纸进入正式库”，不受此门禁约束。
            if kind == "approve" and any(r["admission_status"] != "approved" for r in rows):
                final_no = options["new_drawing_no"]
                material_override = options.get("manual_confirmed_material")
                for row in rows:
                    gate = evaluate_gate(
                        self.db, row,
                        new_drawing_no=final_no,
                        material_override=(material_override if row["id"] == drawing_id else None),
                    )
                    status = gate["status"]
                    label = f"#{row['id']}"
                    if status == BLOCKED:
                        raise PermissionError(
                            f"{label} 工程规则强制阻断：{gate['reason']}（{', '.join(gate['error_rule_ids'])}）")
                    if status == INCONCLUSIVE:
                        # 总账重号导致规则无法唯一关联时，只有单张界面明确勾选
                        # 「我已人工核对总账归属」才放行当前图纸；其他 INCONCLUSIVE
                        # 原因、图组其他成员以及批量入口仍一律禁止。
                        if (allow_ambiguous_ledger and row["id"] == drawing_id
                                and is_ambiguous_ledger_problem(gate["reason"])):
                            # 总账歧义不能抵消图纸自身规则：强制冲突仍拦，
                            # 可覆盖冲突必须有绑定当前规则的已记录人工决定。
                            ambiguous_errors = [rid for rid in gate.get("error_rule_ids", [])
                                                if rid not in OVERRIDABLE_ERROR_RULES]
                            if ambiguous_errors:
                                raise PermissionError(
                                    f"{label} 图纸自身存在强制规则冲突，不能靠总账重号人工确认放行："
                                    f"{', '.join(ambiguous_errors)}")
                            if gate.get("error_rule_ids"):
                                decision = self.db.find_valid_decision(
                                    drawing_id=int(row["id"]),
                                    drawing_version=int(row["version"]),
                                    derived_sha256=str(row["derived_sha256"] or ""),
                                    ledger_fingerprint=gate["ledger_fingerprint"],
                                    rule_fingerprint=gate["rule_fingerprint"],
                                    rule_policy_version=gate["policy_version"],
                                )
                                if not decision:
                                    raise PermissionError(
                                        f"{label} 图纸自身存在工程冲突且无有效人工决定，禁止入库："
                                        f"{', '.join(gate['error_rule_ids'])}")
                                consumed_decision_ids.append(int(decision["id"]))
                            ambiguous_ledger_overrides.append(int(row["id"]))
                            continue
                        raise PermissionError(f"{label} 工程规则无法判断，禁止默认放行：{gate['reason']}")
                    if status == REVIEW_REQUIRED:
                        decision = self.db.find_valid_decision(
                            drawing_id=int(row["id"]),
                            drawing_version=int(row["version"]),
                            derived_sha256=str(row["derived_sha256"] or ""),
                            ledger_fingerprint=gate["ledger_fingerprint"],
                            rule_fingerprint=gate["rule_fingerprint"],
                            rule_policy_version=gate["policy_version"],
                        )
                        if not decision:
                            raise PermissionError(
                                f"{label} 存在工程冲突且无有效人工决定，禁止入库："
                                f"{', '.join(gate['error_rule_ids'])}")
                        consumed_decision_ids.append(int(decision["id"]))
            plan = {"id": uuid.uuid4().hex, "database": str(self.db.db_path.resolve()), "kind": kind,
                     "state": "prepared", "official_root": str(official) if official else None,
                     "pending_root": str(pending) if pending else None, "files": files,
                     "versions": versions, "draft": options,
                     "allow_cross_volume": bool(allow_cross_volume),
                     "ambiguous_ledger_overrides": ambiguous_ledger_overrides,
                     "consumed_decision_ids": consumed_decision_ids}
            if source_official_roots:
                plan["source_official_roots"] = sorted(source_official_roots)
            if missing_files:
                plan['missing_official_files'] = missing_files
            expected_missing = options.get('expected_missing_official_ids')
            if expected_missing is not None and sorted(missing_files) != expected_missing:
                raise UserFacingError('正式文件缺失状态在确认后变化，请重新核对')
            from modules.ledger_admission import prepare, install
            prepare(self.db, plan, rows, {**options, "primary_id": drawing_id}, resources, self.guard)
            if options.get('require_missing') and not (missing_files or missing_evidence or plan.get('missing_ledger_row')):
                raise UserFacingError('图组目前未发现缺失项，请重新扫描')
            self._write(plan)  # 失败则尚未发生任何文件移动。
            try:
                for item in files:
                    src, dst = Path(item["src"]), Path(item["dst"])
                    if src != dst:
                        if allow_cross_volume:
                            move_no_replace(
                                src,
                                dst,
                                expected_sha256=item["sha256"],
                                allow_cross_volume=True,
                            )
                        else:
                            move_no_replace(src, dst)
                    if sha256_file(dst) != item["sha256"]:
                        raise OSError(f"移动后哈希不匹配: {dst.name}")
                if options.get("simulate_db_error_after_move"):
                    raise RuntimeError("simulated db commit failure after file move")
                install(plan, resources)
                self._commit(plan, rows, drawing_id, options)
            except Exception:
                # COMMIT 的结果可能不确定；必须先读持久标记，不能盲目搬回文件。
                if not self._committed(plan):
                    self._rollback(plan)
                    resources.close()
                    try:
                        from modules.ledger_admission import cleanup_finished
                        cleanup_finished(plan)
                    except OSError:
                        pass
                    raise
            plan["state"] = "committed"
            # 业务事务已成功，即使日志收尾失败，也不能逆向移动已提交的文件。
            try:
                self._write(plan)
            except OSError:
                pass  # prepared 日志 + DB 标记将在下次启动完成收尾。
            resources.close()
            try:
                from modules.ledger_admission import cleanup_finished
                cleanup_finished(plan)
            except OSError:
                pass  # 已提交，临时文件占用只延后清理，不撤销业务成功。
            return self.db.get_drawing(drawing_id) or {}
