"""用户显式清理已驳回项：先隔离文件，再提交删除记录，最后清除隔离文件。

复用 system_state 保存审计快照和防重建标记；不修改历史 Excel 或数据库 schema。
"""
from __future__ import annotations

import hashlib
import getpass
import json
import os
import platform
import re
import shutil
import uuid
from collections import Counter
from contextlib import nullcontext
from pathlib import Path

from core import admission
from core.database import utc_now_iso
from core.hashing import sha256_file
from core.user_facing_error import UserFacingError

_FILE_FIELDS = ("staging_file_path", "derived_file_path", "section_image_path", "organized_path", "official_file_path")
_EXTENSIONS = {".dwg", ".dxf", ".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}


def removed_unit_key(run_id: str, unit_id: str) -> str:
    digest = hashlib.sha256(json.dumps([run_id, unit_id], ensure_ascii=False).encode()).hexdigest()
    return "removed_drawing_unit:" + digest


class RejectedCleanupService:
    def __init__(self, db, sandbox_dir, pending_dir, official_dir, safety_guard=None):
        self.db = db
        self.sandbox = Path(sandbox_dir).resolve()
        self.pending = Path(pending_dir).resolve()
        self.official = Path(official_dir).resolve()
        self.root = self.sandbox / ".rejected-cleanup"
        self.guard = safety_guard
        self.admission = admission.AdmissionService(db, safety_guard)
        same_managed_root = (
            self.pending.parent == self.sandbox.parent
            and self.pending != self.sandbox.parent
            and self.pending != self.official
            and not self.pending.is_relative_to(self.official)
            and not self.official.is_relative_to(self.pending)
        )
        if not (self.pending.is_relative_to(self.sandbox) or same_managed_root):
            raise UserFacingError("驳回清理要求暂存目录位于受管理的数据目录内")

    def list_rejected(self, library_id):
        if library_id is None:
            raise UserFacingError("请先选择当前图库")
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM drawings WHERE library_id=? AND review_status='rejected' ORDER BY id",
                (library_id,))]

    @staticmethod
    def _references(row):
        result = {Path(str(row[k])).resolve() for k in _FILE_FIELDS if row.get(k)}
        old_output = admission.metadata(row).get("original_run_derived_path")
        if old_output:
            result.add(Path(old_output).resolve())
        section=(admission.metadata(row).get('recognition_evidence') or {}).get('section_preview') or {}
        if section.get('path'):
            result.add(Path(section['path']).resolve())
        return result

    def _assert_owned(self, path, *, allow_official=False):
        raw_path = Path(path)
        if raw_path.is_symlink():
            raise PermissionError(f"文件为符号链接，禁止按拆分/缓存产物清理，保留此项: {raw_path}")
        path = raw_path.resolve()
        if path.is_symlink():
            raise PermissionError(f"文件为符号链接，禁止按拆分/缓存产物清理，保留此项: {path}")
        if self.guard:
            self.guard.assert_writable(path, operation="clear_rejected")
        allowed = (self.pending, self.sandbox / "runs", self.sandbox / "dwg_previews",
                   self.sandbox / "整理输出")
        db_path = self.db.db_path.resolve()
        section_dirs = {
            db_path.parent / (db_path.name + ".section-cache"),
            (self.sandbox.parent / "SectionCache").resolve(),
        }
        managed_section = (
            path.parent in section_dirs
            and not raw_path.is_symlink()
            and not path.is_symlink()
            and bool(
                re.fullmatch(r"drawing_\d+_[0-9a-f]{64}\.png", path.name)
                or re.fullmatch(
                    r"(?:(?:u_[0-9a-fA-F]{6,}|drawing_\d+)(?:_[0-9a-f]{32})?|"
                    r"[A-Za-z0-9][A-Za-z0-9_.-]*_[0-9a-f]{32})_manual_section\.png",
                    path.name,
                )
            )
        )
        allowed_roots = (*allowed, self.official) if allow_official else allowed
        if (path.is_relative_to(self.root)
                or not (managed_section or any(path.is_relative_to(p) for p in allowed_roots))
                or path.suffix.lower() not in _EXTENSIONS):
            raise PermissionError(f"文件不属于可清理的拆分/缓存目录，保留此项: {path}")

    @staticmethod
    def _row_protection_paths(row):
        paths = set(RejectedCleanupService._references(row))
        if row.get("source_file_path"):
            paths.add(Path(row["source_file_path"]).resolve())
        return paths

    def _protection_snapshot(self, conn):
        """一次读取全表与历史索引，形成整个清理批次的共享文件保护快照。

        原实现每组都重新 SELECT 全表、重新解析每行 metadata_json、重新查询四张
        当前总账表；全选删除 N 组时重复 N 次。这里按路径计数，组间比较只需
        本组贡献次数与全局次数：只有全部引用都来自本组的文件才允许清理。
        """
        row_paths = {}
        counts = Counter()
        originals = set()
        for row in (dict(r) for r in conn.execute("SELECT * FROM drawings")):
            paths = self._row_protection_paths(row)
            row_paths[row["id"]] = paths
            counts.update(paths)
            if row["source_file_path"]:
                originals.add(Path(row["source_file_path"]).resolve())
        ledger_files = Counter()
        ledger_assets = set()
        for table, column in (("ledger_file_links", "file_path"), ("ledger_unlinked_files", "file_path")):
            ledger_files.update(Path(r[0]).resolve() for r in conn.execute(f"SELECT {column} FROM {table}") if r[0])
        for table, column in (("ledger_images", "asset_path"), ("ledger_records", "section_image_path")):
            ledger_assets.update(Path(r[0]).resolve() for r in conn.execute(f"SELECT {column} FROM {table}") if r[0])
        excel_linked = {int(r[0]) for r in conn.execute(
            "SELECT DISTINCT linked_drawing_id FROM excel_records WHERE linked_drawing_id IS NOT NULL")}
        return {"row_paths": row_paths, "counts": counts, "originals": originals,
                "ledger": set(ledger_files) | ledger_assets, "ledger_file_counts": ledger_files,
                "ledger_assets": ledger_assets, "excel_linked_ids": excel_linked}

    @staticmethod
    def _ledger_source_paths(conn, rows, library_id):
        """列出当前图库最新总账中、只属于这些图号的总账原件及对应索引行。"""
        from modules.drawing_identity import normalize_drawing_no

        numbers = {normalize_drawing_no(row.get("drawing_no")) for row in rows}
        numbers.discard("")
        if not numbers:
            return {}
        imported = conn.execute(
            "SELECT id FROM ledger_imports WHERE library_id=? ORDER BY id DESC LIMIT 1", (library_id,)
        ).fetchone()
        if not imported:
            return {}
        placeholders = ",".join("?" for _ in numbers)
        result = {}
        params = [imported["id"], *sorted(numbers)]
        for row in conn.execute(
            f"SELECT l.id, l.file_path FROM ledger_file_links l JOIN ledger_records r ON r.id=l.record_id "
            f"WHERE r.import_id=? AND r.normalized_drawing_no IN ({placeholders})", params
        ):
            if not row["file_path"]:
                continue
            path = Path(row["file_path"]).resolve()
            result.setdefault(path, {"links": [], "unlinked": []})["links"].append(int(row["id"]))
        for row in conn.execute(
            f"SELECT id, file_path, detected_drawing_no FROM ledger_unlinked_files WHERE import_id=?",
            (imported["id"],)
        ):
            if not row["file_path"] or normalize_drawing_no(row["detected_drawing_no"]) not in numbers:
                continue
            path = Path(row["file_path"]).resolve()
            result.setdefault(path, {"links": [], "unlinked": []})["unlinked"].append(int(row["id"]))
        return result

    @staticmethod
    def _drop_protected_rows(protection, rows):
        """记录提交成功后，把这些行对共享文件的引用从快照中移除。"""
        for row in rows:
            for path in protection["row_paths"].pop(row["id"], ()):
                remaining = protection["counts"].get(path, 0) - 1
                if remaining > 0:
                    protection["counts"][path] = remaining
                else:
                    protection["counts"].pop(path, None)

    @staticmethod
    def _manifest_paths(path, cache):
        if not path.is_file():
            return ()
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).digest() if cache is not None else None
        if cache is not None and path in cache and cache[path][0] == digest:
            return cache[path][1]
        units = json.loads(raw.decode("utf-8")).get("units", [])
        if not isinstance(units, list):
            raise UserFacingError(f"拆分清单异常，保留此项: {path.name}")
        paths = [(unit.get("unit_id"), {Path(unit[key]).resolve()
                  for key in ("output_file_path", "thumbnail_path") if unit.get(key)}) for unit in units]
        if cache is not None:
            cache[path] = (digest, paths)
        return paths

    def _paths(self, rows, all_rows, conn, extra_candidates=(), protection=None, verify_content=True,
               manifest_cache=None, ledger_cleanup=None, own_originals=()):
        ids = {r["id"] for r in rows}
        uids = {r["unit_id"] for r in rows if r["unit_id"]}
        candidates = set()
        inspected_manifests = set()
        if protection is None:
            protected = {Path(r["source_file_path"]).resolve() for r in all_rows if r["source_file_path"]}
            for row in all_rows:
                if row["id"] not in ids:
                    protected.update(self._references(row))
            for table, column in (("ledger_file_links", "file_path"), ("ledger_unlinked_files", "file_path"),
                                  ("ledger_images", "asset_path"), ("ledger_records", "section_image_path")):
                protected.update(Path(r[0]).resolve() for r in conn.execute(f"SELECT {column} FROM {table}") if r[0])
            placeholders = ",".join("?" for _ in ids)
            if conn.execute(f"SELECT 1 FROM excel_records WHERE linked_drawing_id IN ({placeholders}) LIMIT 1", list(ids)).fetchone():
                raise PermissionError("此项仍被历史 Excel 索引关联，已保留")
        else:
            if ids & protection["excel_linked_ids"]:
                raise PermissionError("此项仍被历史 Excel 索引关联，已保留")
            group_counts = Counter()
            for row in rows:
                group_counts.update(protection["row_paths"].get(row["id"], ()))
            protected = set()
        for row in rows:
            if row["official_file_path"] or row["admission_status"] in {"approved","superseded"}:
                raise PermissionError("此项仍关联正式库文件，禁止按驳回项清理")
            candidates.update(self._references(row))
            meta = admission.metadata(row)
            raw = meta.get("sandbox_run_dir")
            if not raw or not row["unit_id"]:
                continue
            run = Path(raw).resolve()
            if not run.is_relative_to(self.sandbox / "runs"):
                raise PermissionError("拆分批次目录归属不明确，保留此项")
            # 仅读取当前单元所属批次的两份明确清单，不遍历原始图纸目录。
            for manifest in (run / "recognition_results.json", run / "_staging" / "s1_staged_units.json"):
                if manifest in inspected_manifests:
                    continue
                inspected_manifests.add(manifest)
                for unit_id, paths in self._manifest_paths(manifest, manifest_cache):
                    if unit_id in uids:
                        candidates.update(paths)
                    else:
                        protected.update(paths)
        candidates.update(Path(path).resolve() for path in extra_candidates)
        files = []
        for path in sorted(candidates):
            ledger_owned = ledger_cleanup.get(path) if ledger_cleanup else None
            ledger_refs = len(ledger_owned["links"]) + len(ledger_owned["unlinked"]) if ledger_owned else 0
            if protection is None:
                shared_ledger = path in protected
                own_original = False
            else:
                shared_ledger = (
                    path in protection["ledger_assets"]
                    or protection["ledger_file_counts"].get(path, 0) > ledger_refs
                )
                own_original = path in own_originals
            shared_row = (protection is not None
                          and protection["counts"].get(path, 0) > group_counts.get(path, 0))
            if ((path in protected and not own_original) or shared_ledger or shared_row or (
                    protection is not None and path in protection["originals"]
                    and not own_original and not ledger_owned)):
                raise PermissionError(f"文件与原图/其他记录/历史索引共享，已保留: {path.name}")
            self._assert_owned(path, allow_official=bool(ledger_owned or path in own_originals))
            if path.exists():
                if not path.is_file():
                    raise PermissionError(f"目标不是普通文件: {path}")
                st = path.stat()
                # 仅当调用方需要文件内容指纹时才做全量 SHA-256。
                # _commit() 内重跑 _paths 只为复核共享关联/归属，结果丢弃，无需重复哈希大文件。
                files.append({"src": str(path),
                              "sha256": sha256_file(path) if verify_content else None,
                              "size": st.st_size, "mtime_ns": st.st_mtime_ns})
        return files

    @staticmethod
    def _progress(progress_cb, pct, text):
        """进度回调只做展示，任何异常都不能影响清理事务。"""
        if progress_cb is None:
            return
        try:
            progress_cb(int(pct), str(text))
        except Exception:
            pass

    @staticmethod
    def _matches_snapshot(item, path):
        """校验文件仍是准备阶段记录的那一份。

        同一卷内 rename/hardlink 不改动 size 与 mtime_ns，因此移动后与回滚时
        用 stat 即可确认同一性，避免对同一文件反复读全量算 SHA-256。
        旧日志缺少 stat 字段、或 stat 发生变化时回退 SHA-256：既兼容历史
        operation.json，也避免时间戳精度差异造成误判。
        注意：_purge() 属于不可逆的永久删除，仍强制逐文件哈希校验，不用 stat 代替。
        """
        if not path.is_file():
            return False
        if item.get("size") is not None and item.get("mtime_ns") is not None:
            try:
                st = path.stat()
                if st.st_size == item["size"] and st.st_mtime_ns == item["mtime_ns"]:
                    return True
            except OSError:
                return False
        expected = item.get("sha256")
        return bool(expected) and sha256_file(path) == expected

    def _write(self, plan):
        if "runtime_mode" not in plan:
            plan["runtime_mode"] = os.environ.get("GDL_RUNTIME_MODE", "PRODUCTION")
        if "data_root_fingerprint" not in plan:
            from core.recovery import compute_data_root_fingerprint

            root = Path(os.environ.get("GDL_DATA_ROOT", "").strip() or self.sandbox.parent)
            plan["data_root_fingerprint"] = compute_data_root_fingerprint(root)
        operation = self.root / plan["id"]
        operation.mkdir(parents=True, exist_ok=True)
        temp = operation / "operation.tmp"
        with temp.open("w", encoding="utf-8") as stream:
            json.dump(plan, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, operation / "operation.json")

    def _validate(self, plan):
        if (plan["database"] != str(self.db.db_path.resolve())
                or plan["sandbox"] != str(self.sandbox) or uuid.UUID(hex=plan["id"]).hex != plan["id"]):
            raise admission.AdmissionRecoveryError("驳回清理日志与当前数据库/目录不匹配")
        env_mode = os.environ.get("GDL_RUNTIME_MODE", "").strip()
        plan_mode = str(plan.get("runtime_mode") or "").strip()
        if env_mode and plan_mode and plan_mode != env_mode:
            raise admission.AdmissionRecoveryError("跨运行环境驳回清理日志禁止自动恢复")
        for item in plan["files"]:
            src, dst = Path(item["src"]), Path(item["dst"])
            self._assert_owned(src)
            if not dst.resolve().is_relative_to(self.root / plan["id"] / "files"):
                raise admission.AdmissionRecoveryError("清理日志包含越界隔离路径")

    def _committed(self, plan):
        state_key = plan.get("commit_state_key") or ("rejected_cleanup:" + plan["id"])
        return self.db.get_state(state_key) is not None

    def _restore(self, plan):
        errors = []
        for item in reversed(plan["files"]):
            src, dst = Path(item["src"]), Path(item["dst"])
            try:
                if src.is_file() and self._matches_snapshot(item, src) and not dst.exists():
                    continue
                if src.exists() or not dst.is_file() or not self._matches_snapshot(item, dst):
                    raise admission.AdmissionRecoveryError(f"无法安全退回清理文件: {src.name}")
                src.parent.mkdir(parents=True, exist_ok=True)
                admission.move_no_replace(dst, src)
            except Exception as exc:
                errors.append(str(exc))
        plan["state"] = "needs_restore" if errors else "rolled_back"
        plan["errors"] = errors
        self._write(plan)
        if errors:
            raise admission.AdmissionRecoveryError("清理回滚未完成，保留文件和日志：" + "; ".join(errors))

    def _unlink_quarantined(self, path):
        path.unlink()

    def _purge(self, plan):
        errors = []
        for item in plan["files"]:
            dst = Path(item["dst"])
            try:
                if not dst.exists():
                    continue  # 上次可能已删除部分隔离文件。
                # 永久删除前必须校验内容本身；size/mtime_ns 可被伪造，不能替代哈希。
                if not dst.is_file() or sha256_file(dst) != item["sha256"]:
                    raise UserFacingError(f"隔离文件内容改变，拒绝删除: {dst.name}")
                self._unlink_quarantined(dst)
            except Exception as exc:
                errors.append(str(exc))
        plan["state"] = "awaiting_purge" if errors else "purged"
        plan["errors"] = errors
        try:
            self._write(plan)
        except OSError as exc:
            raise admission.AdmissionRecoveryError("记录已清除，但清理日志未完成收尾，需恢复后重试") from exc
        return len(errors)

    def _recover_locked(self):
        pending = 0
        if not self.root.exists():
            return pending
        for path in sorted(self.root.glob("*/operation.json")):
            plan = json.loads(path.read_text(encoding="utf-8"))
            if plan["state"] in {"purged", "rolled_back"}:
                continue
            if path.parent.name != plan["id"]:
                raise admission.AdmissionRecoveryError("驳回清理日志的目录身份不匹配")
            self._validate(plan)
            if self._committed(plan):
                pending += self._purge(plan)
            else:
                self._restore(plan)
        return pending

    def recover(self):
        with self.admission.exclusive():
            return self._recover_locked()

    def _current_protection(self, conn, batch):
        # A connection's own commits do not change data_version. Any commit
        # from another connection invalidates the batch's reference snapshot.
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        if batch.get("data_version") != version:
            protection = self._protection_snapshot(conn)
            if batch.get("protection") is not None:
                protection["originals"].update(batch["protection"]["originals"])
            batch["protection"] = protection
            batch["data_version"] = version
        return batch["protection"]

    def _commit(self, plan, *, connection=None, batch=None):
        context = self.db.connect() if connection is None else nullcontext(connection)
        with context as conn:
            try:
                self._commit_rows(plan, conn, batch)
                if connection is not None:
                    conn.commit()
            except Exception:
                if connection is not None:
                    conn.rollback()
                raise

    def _commit_rows(self, plan, conn, batch):
        conn.execute("BEGIN IMMEDIATE")
        ids = [r["id"] for r in plan["rows"]]
        for row in plan["rows"]:
            current = conn.execute("SELECT * FROM drawings WHERE id=?", (row["id"],)).fetchone()
            expected_status = (row["review_status"] if plan.get("selected_cleanup")
                               else plan.get("expected_review_status", "rejected"))
            if (not current or dict(current) != row or current["review_status"] != expected_status
                    or current["admission_status"] in {"approved","superseded"} or current["official_file_path"]):
                raise UserFacingError("清理期间记录已变化或不再符合清理条件，已停止并退回文件")
        # 防止隔离文件之后出现新的共享关联；与 DELETE 保持同一写事务。
        # 此处仅复核路径的共享/归属，文件指纹已在准备阶段(clear_all/_paths)算过并写入 plan，
        # 无需对已隔离的大文件重复全量哈希；校验内容由 _purge 删除前强制哈希保证。
        protection = self._current_protection(conn, batch) if batch is not None else None
        all_rows = [dict(r) for r in conn.execute("SELECT * FROM drawings")] if protection is None else []
        isolated = [item["src"] for item in plan["files"]]
        ledger_cleanup = {
            Path(path).resolve(): ids for path, ids in (plan.get("ledger_cleanup") or {}).items()
        }
        self._paths(plan["rows"], all_rows, conn, [*plan.get("extra_candidates", ()), *isolated],
                    protection=protection, verify_content=False,
                    manifest_cache=batch["manifests"] if batch is not None else None,
                    ledger_cleanup=ledger_cleanup,
                    own_originals={Path(p).resolve() for p in plan.get("own_originals") or ()})
        if any(Path(item["src"]).exists() for item in plan["files"]):
            raise admission.AdmissionRecoveryError("清理期间源路径被重新占用，禁止删除或覆盖")
        plan["history"] = [dict(r) for r in conn.execute(
            f"SELECT * FROM review_history WHERE drawing_id IN ({','.join('?' for _ in ids)})", ids)]
        now = utc_now_iso()
        for row in plan["rows"]:
            if row["agent_run_id"] and row["unit_id"]:
                conn.execute("INSERT INTO system_state(key,value,updated_at) VALUES (?,?,?)",
                             (removed_unit_key(row["agent_run_id"], row["unit_id"]), plan["id"], now))
        # 审核历史先归档；删除 drawings 的级联清理不抹掉清理审计。
        state_key = plan.get("commit_state_key") or ("rejected_cleanup:" + plan["id"])
        conn.execute("INSERT INTO system_state(key,value,updated_at) VALUES (?,?,?)",
                     (state_key, json.dumps(plan, ensure_ascii=False), now))
        conn.execute(f"DELETE FROM drawings WHERE id IN ({','.join('?' for _ in ids)})", ids)
        for refs in ledger_cleanup.values():
            for link_id in refs.get("links", ()):
                conn.execute("DELETE FROM ledger_file_links WHERE id=?", (link_id,))
            for unlinked_id in refs.get("unlinked", ()):
                conn.execute("DELETE FROM ledger_unlinked_files WHERE id=?", (unlinked_id,))

    def clear_blocked_run(self, library_id, agent_run_id):
        """显式清理一个已停止的 review_blocked 批次及其专属拆分产物/缓存。"""
        if library_id is None or not str(agent_run_id or "").strip():
            raise UserFacingError("必须指定图库和 Agent 批次")
        agent_run_id = str(agent_run_id).strip()
        result = {"deleted_records": 0, "deleted_files": 0, "pending_files": 0, "skipped": []}
        with self.admission.exclusive():
            self.admission._recover_locked(self.official, self.pending)
            result["pending_files"] = self._recover_locked()
            with self.db.connect() as conn:
                if conn.execute("SELECT 1 FROM tasks WHERE library_id=? AND status='running' LIMIT 1",
                                (library_id,)).fetchone():
                    raise UserFacingError("当前图库仍有处理任务运行，请等待结束后再清理")
                row = conn.execute(
                    "SELECT status FROM agent_tasks WHERE id=?", (agent_run_id,)
                ).fetchone() if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_tasks'"
                ).fetchone() else None
                if row and row["status"] in {"ready", "running"}:
                    raise UserFacingError("Agent 批次仍在运行，禁止清理")
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM drawings WHERE library_id=? AND agent_run_id=? ORDER BY id",
                    (library_id, agent_run_id))]
                if not rows:
                    return result
                if any(r["review_status"] != "review_blocked" for r in rows):
                    raise UserFacingError("该批次包含非审校阻断记录，整批保留")
                if any(r["admission_status"] == "approved" or r["official_file_path"] for r in rows):
                    raise PermissionError("该批次包含正式图库文件，禁止清理")
                all_run_rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM drawings WHERE agent_run_id=?", (agent_run_id,))]
                if len(all_run_rows) != len(rows) or any(r["library_id"] != library_id for r in all_run_rows):
                    raise UserFacingError("Agent 批次跨图库或记录不完整，整批保留")

                run_dirs = set()
                m3_task_ids = set()
                for drawing in rows:
                    meta = admission.metadata(drawing)
                    raw_run = str(meta.get("sandbox_run_dir") or "").strip()
                    if not raw_run:
                        raise UserFacingError("批次运行目录缺失，无法安全识别派生文件")
                    run_dir = Path(raw_run).resolve()
                    if not run_dir.is_relative_to(self.sandbox / "runs"):
                        raise PermissionError("批次运行目录不属于当前图库沙箱，整批保留")
                    run_dirs.add(run_dir)
                    if meta.get("m3_task_id"):
                        m3_task_ids.add(str(meta["m3_task_id"]))
                if len(run_dirs) != 1 or len(m3_task_ids) > 1:
                    raise UserFacingError("批次记录对应多个运行目录或 M3 任务，整批保留")
                run_dir = next(iter(run_dirs))
                m3_task_id = next(iter(m3_task_ids), run_dir.name)
                m3_task = conn.execute("SELECT status FROM tasks WHERE id=?", (m3_task_id,)).fetchone()
                if m3_task and m3_task["status"] == "running":
                    raise UserFacingError("M3 拆分任务仍在运行，禁止清理")

                cache_dir = run_dir / "_staging" / "dxf_cache"
                cache_files = []
                if cache_dir.exists():
                    if cache_dir.is_symlink() or not cache_dir.is_dir():
                        raise PermissionError("DXF 缓存目录类型异常，整批保留")
                    for path in cache_dir.iterdir():
                        if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".dxf":
                            raise PermissionError(f"DXF 缓存目录含无法确认归属的项目，整批保留: {path.name}")
                        cache_files.append(path)
                all_rows = [dict(r) for r in conn.execute("SELECT * FROM drawings")]
                files = self._paths(rows, all_rows, conn, extra_candidates=cache_files)
                ids = [r["id"] for r in rows]
                history = [dict(h) for h in conn.execute(
                    f"SELECT * FROM review_history WHERE drawing_id IN ({','.join('?' for _ in ids)})", ids)]

            operation_id = uuid.uuid4().hex
            target = self.root / operation_id / "files"
            target.mkdir(parents=True, exist_ok=True)
            for i, item in enumerate(files):
                src = Path(item["src"])
                if src.stat().st_dev != target.stat().st_dev:
                    raise UserFacingError("待清理文件与隔离目录不在同一卷，已保留")
                item["dst"] = str(target / f"{i:04d}{src.suffix}")
            state_key = "review_blocked_cleanup:" + operation_id
            plan = {"id": operation_id, "database": str(self.db.db_path.resolve()),
                    "sandbox": str(self.sandbox), "state": "prepared", "created_at": utc_now_iso(),
                    "operator": getpass.getuser(), "machine": platform.node(),
                    "scope": "review_blocked_agent_run", "agent_run_id": agent_run_id,
                    "m3_task_id": m3_task_id, "expected_review_status": "review_blocked",
                    "commit_state_key": state_key,
                    "extra_candidates": [str(path) for path in cache_files],
                    "rows": rows, "history": history, "files": files}
            self._write(plan)
            try:
                for item in files:
                    admission.move_no_replace(Path(item["src"]), Path(item["dst"]))
                    if not self._matches_snapshot(item, Path(item["dst"])):
                        raise OSError("清理隔离后文件校验失败")
                self._commit(plan)
            except Exception:
                try:
                    committed = self._committed(plan)
                except Exception as exc:
                    raise admission.AdmissionRecoveryError("无法确认旧批次清理提交结果，已保留隔离文件和日志") from exc
                if not committed:
                    self._restore(plan)
                    raise
            result["deleted_records"] = len(rows)
            pending_count = self._purge(plan)
            result["pending_files"] += pending_count
            result["deleted_files"] = len(files) - pending_count
        return result

    def clear_selected(self, library_id, drawing_ids, *, expected_versions=None, expected_status=None,
                       progress_cb=None):
        """只清理用户明确选中的未入库记录；不扩展到未选中的图组成员。"""
        if library_id is None:
            raise UserFacingError("请先选择当前图库")
        ids = {int(did) for did in drawing_ids}
        if not ids:
            raise UserFacingError("请先勾选要删除的未入库图纸")
        return self.clear_all(library_id, selected_ids=ids, expected_versions=expected_versions,
                              expected_status=expected_status, progress_cb=progress_cb)

    @staticmethod
    def is_deletable_void(row):
        return (row["admission_status"] == "void" and row["void_status"] == "void"
                and row["review_status"] == "void" and not row["official_file_path"])

    def ledger_sources_for_ids(self, library_id, drawing_ids):
        """作废会删除总账索引行；必须在退库前先记下本组对应的总账原件。"""
        with self.db.connect() as conn:
            placeholders = ",".join("?" for _ in drawing_ids)
            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM drawings WHERE library_id=? AND id IN ({placeholders})",
                [library_id, *drawing_ids])]
            return self._ledger_source_paths(conn, rows, library_id)

    def clear_void_groups(self, library_id, expected_versions, *, progress_cb=None, backup_root=None,
                          include_ledger_sources=False, ledger_cleanup=None):
        """Delete only fully confirmed void groups listed in the confirmation."""
        if not expected_versions:
            raise UserFacingError("没有确认要删除的记录")
        return self.clear_all(library_id, selected_ids=set(expected_versions),
                              expected_versions=expected_versions, expected_status="void", void_only=True,
                              progress_cb=progress_cb, backup_root=backup_root,
                              include_ledger_sources=include_ledger_sources,
                              ledger_cleanup=ledger_cleanup)

    def _backup_cleanup(self, plan, backup_root):
        path = Path(backup_root) / 'drawing-removals' / plan['id']
        self.admission._check_path(path)
        path.mkdir(parents=True, exist_ok=False)
        for item in plan['files']:
            src = Path(item['dst'])
            target = path / src.name
            with src.open('rb') as reader, target.open('xb') as writer:
                shutil.copyfileobj(reader, writer)
                writer.flush()
                os.fsync(writer.fileno())
            if sha256_file(target) != item['sha256']:
                raise UserFacingError('清理备份哈希不一致，已停止')
        with (path / 'operation.json').open('x', encoding='utf-8') as stream:
            json.dump(plan, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        return str(path)

    def clear_all(self, library_id, *, selected_ids=None, expected_versions=None, expected_status=None,
                  progress_cb=None, void_only=False, backup_root=None, include_ledger_sources=False,
                  ledger_cleanup=None):
        if library_id is None:
            raise UserFacingError("请先选择当前图库")
        result = {"deleted_records": 0, "deleted_files": 0, "pending_files": 0, "skipped": []}
        if backup_root is not None:
            result['backups'] = []
        with self.admission.exclusive(), self.db.connect() as conn:
            self._progress(progress_cb, 0, "正在检查上次清理是否完成…")
            self.admission._recover_locked(self.official, self.pending)
            result["pending_files"] = self._recover_locked()
            if conn.execute("SELECT 1 FROM tasks WHERE library_id=? AND status='running' LIMIT 1",
                            (library_id,)).fetchone():
                raise UserFacingError("当前图库仍有处理任务运行，请等待结束后再清理")
            batch = {"manifests": {}}
            self._current_protection(conn, batch)
            self._progress(progress_cb, 5, "已准备文件保护清单")
            seen = set()
            if selected_ids is None:
                candidates = [dict(row) for row in conn.execute(
                    "SELECT id FROM drawings WHERE library_id=? AND review_status='rejected' ORDER BY id",
                    (library_id,))]
            else:
                candidates = []
                for did in sorted(selected_ids):
                    row = conn.execute("SELECT id,library_id FROM drawings WHERE id=?", (did,)).fetchone()
                    if not row or row["library_id"] != library_id:
                        raise UserFacingError("选择的图纸已不存在或不属于当前图库，请刷新后重试")
                    candidates.append(row)
            candidate_ids = {row["id"] for row in candidates}
            total_records = max(len(candidate_ids), 1)
            handled = 0
            for candidate in candidates:
                if candidate["id"] in seen:
                    continue
                handled += 1
                start_pct = 5 + 90 * len(seen & candidate_ids) // total_records
                seen.add(candidate["id"])
                self._progress(progress_cb, start_pct, f"正在核对第 {handled} 组")
                try:
                    rows = self.admission.group(candidate["id"], conn)
                    seen.update(r["id"] for r in rows)
                    end_pct = 5 + 90 * len(seen & candidate_ids) // total_records
                    span = end_pct - start_pct
                    if expected_versions is not None and any(r['id'] not in expected_versions
                            or r['version']!=expected_versions[r['id']] for r in rows):
                        raise UserFacingError('图组已在确认后发生变化，本组未清理')
                    if expected_status is not None and any(r['review_status']!=expected_status for r in rows):
                        raise UserFacingError('图组不再全部属于已确认的清理状态，本组未清理')
                    if void_only and not all(self.is_deletable_void(row) for row in rows):
                        raise UserFacingError('图组含未正式作废的成员，本组未删除')
                    if selected_ids is None:
                        if any(r["review_status"] != "rejected" or r["library_id"] != library_id for r in rows):
                            raise PermissionError("图组含未驳回成员，已保留整个图组")
                    elif any(r["id"] not in selected_ids or r["library_id"] != library_id for r in rows):
                        raise PermissionError("图组未完整勾选，已保留整个图组，请显示并勾选全部关联成员")
                    if ledger_cleanup is None:
                        ledger_cleanup = (self._ledger_source_paths(conn, rows, library_id)
                                          if include_ledger_sources else {})
                    own_originals = {
                        Path(r["source_file_path"]).resolve() for r in rows if r.get("source_file_path")
                    } if include_ledger_sources else set()
                    files = self._paths(rows, [], None, protection=self._current_protection(conn, batch),
                                        manifest_cache=batch["manifests"],
                                        extra_candidates=list(ledger_cleanup),
                                        ledger_cleanup=ledger_cleanup,
                                        own_originals=own_originals)
                    self._progress(progress_cb, start_pct + span // 4,
                                   f"第 {handled} 组已核对 {len(files)} 份文件")
                    ids = [r["id"] for r in rows]
                    history = [dict(h) for h in conn.execute(
                        f"SELECT * FROM review_history WHERE drawing_id IN ({','.join('?' for _ in ids)})", ids)]
                    operation_id = uuid.uuid4().hex
                    target = self.root / operation_id / "files"
                    target.mkdir(parents=True, exist_ok=True)
                    for i, item in enumerate(files):
                        src = Path(item["src"])
                        if src.stat().st_dev != target.stat().st_dev:
                            raise UserFacingError("清理文件与隔离目录必须同卷，已保留此项")
                        item["dst"] = str(target / f"{i:04d}{src.suffix}")
                    plan = {"id": operation_id, "database": str(self.db.db_path.resolve()),
                            "sandbox": str(self.sandbox), "state": "prepared", "created_at": utc_now_iso(),
                            "operator": getpass.getuser(), "machine": platform.node(),
                            "rows": rows, "history": history, "files": files,
                            "ledger_cleanup": {
                                str(path): ids for path, ids in ledger_cleanup.items()
                            },
                            "own_originals": [str(p) for p in own_originals],
                            "selected_cleanup": selected_ids is not None}
                    self._write(plan)
                    try:
                        for idx, item in enumerate(files, 1):
                            admission.move_no_replace(Path(item["src"]), Path(item["dst"]))
                            if not self._matches_snapshot(item, Path(item["dst"])):
                                raise OSError("清理隔离后文件校验失败")
                            self._progress(progress_cb,
                                           start_pct + span // 4 + span * 3 * idx // (4 * len(files)),
                                           f"已隔离第 {handled} 组 {idx}/{len(files)} 份文件")
                        if backup_root is not None:
                            plan['retained_backup'] = self._backup_cleanup(plan, backup_root)
                        self._progress(progress_cb, end_pct, f"正在提交第 {handled} 组的记录")
                        self._commit(plan, connection=conn, batch=batch)
                    except Exception:
                        try:
                            committed = self._committed(plan)
                        except Exception as exc:
                            raise admission.AdmissionRecoveryError("无法确认清理提交结果，已保留隔离文件和日志") from exc
                        if not committed:
                            self._restore(plan)
                            raise
                    result["deleted_records"] += len(rows)
                    if plan.get('retained_backup'):
                        result['backups'].append(plan['retained_backup'])
                    self._drop_protected_rows(batch["protection"], rows)
                    self._progress(progress_cb, end_pct, f"正在校验并删除第 {handled} 组的隔离文件")
                    pending_count = self._purge(plan)
                    result["pending_files"] += pending_count
                    result["deleted_files"] += len(files) - pending_count
                    self._progress(progress_cb, end_pct, f"第 {handled} 组清理完成")
                except admission.AdmissionRecoveryError:
                    raise
                except Exception as exc:
                    result["skipped"].append({"drawing_id": candidate["id"], "reason": str(exc)})
        self._progress(progress_cb, 100, "清理完成")
        return result
