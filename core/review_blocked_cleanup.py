"""清理「审校阻断」图纸：先隔离文件，再事务删除记录，纳入统一清除闭环。

与 `RejectedCleanupService` 共用同一套隔离目录（`sandbox/.rejected-cleanup`）和
`operation.json` 恢复协议：本服务生成兼容的 plan 并写入 `commit_state_key`，
随后由 `RejectedCleanupService.recover()`（`_recover_locked`）统一收尾——
已提交则校验 SHA-256 后彻底清除隔离文件，未提交则自动退回。

范围锁死在 `review_status='review_blocked' AND admission_status='failed'`；
源文件（用户个人目录）永不触碰，只处理项目内受管目录的拆分产物。
不修改历史 Excel、数据库 schema 或治理策略。
"""
from __future__ import annotations

import getpass
import json
import platform
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core import admission
from core.database import utc_now_iso
from core.hashing import sha256_file
from core.rejected_cleanup import RejectedCleanupService, removed_unit_key
from core.user_facing_error import UserFacingError

# 只处理这些字段指向的文件；source_file_path（个人目录）永不纳入
_MANAGED_FILE_FIELDS = ("staging_file_path", "derived_file_path", "section_image_path")
_BLOCKED_CONDITION = "review_status='review_blocked' AND admission_status='failed'"


class ReviewBlockedCleanupService(RejectedCleanupService):
    """审校阻断清理，复用驳回清理服务的隔离/提交/清除协议。

    继承 `RejectedCleanupService` 以获得 `_write` / `_purge` / `_validate` /
    `_recover_locked` 等闭环方法；只重写范围选择与隔离文件收集逻辑。
    用 `purge_pending()` 触发统一收尾（与本服务或历史批次的 plan 一并处理）。
    """

    # --------------------------- 只读预览 ---------------------------
    def list_blocked(self, library_id: int) -> List[Dict[str, Any]]:
        if library_id is None:
            raise UserFacingError("请先选择当前图库")
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM drawings WHERE library_id=? AND {_BLOCKED_CONDITION} ORDER BY id",
                (library_id,))]

    def preview(self, library_id: int) -> Dict[str, Any]:
        """供二次确认展示：条数、批次、隔离文件数、非法项。"""
        rows = self.list_blocked(library_id)
        run_ids = sorted({str(r.get("agent_run_id") or "(无批次)") for r in rows})
        files, unsafe = [], []
        for r in rows:
            for key in _MANAGED_FILE_FIELDS:
                raw = (r.get(key) or "").strip()
                if not raw:
                    continue
                path = Path(raw)
                if not self._is_managed(path):
                    unsafe.append({"id": r["id"], "field": key, "path": raw})
                elif path.exists():
                    files.append(str(path))
        return {
            "count": len(rows),
            "run_ids": run_ids,
            "file_count": len(files),
            "unsafe": unsafe,
            "ids": [int(r["id"]) for r in rows],
        }

    # --------------------------- 安全校验 ---------------------------
    def _is_managed(self, path: Path) -> bool:
        """只允许隔离项目内受管目录的文件；个人目录源图与正式库一律拒绝。"""
        try:
            resolved = path.resolve()
        except OSError:
            return False
        if resolved.is_relative_to(self.official) or resolved.is_relative_to(self.root):
            return False
        allowed = (self.pending, self.sandbox / "runs", self.sandbox / "dwg_previews",
                   self.sandbox / "整理输出")
        return any(resolved.is_relative_to(base) for base in allowed)

    # --------------------------- 执行清理 ---------------------------
    def clear_all(
        self,
        library_id: int,
        *,
        expected_versions: Optional[Dict[int, int]] = None,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, Any]:
        if library_id is None:
            raise UserFacingError("请先选择当前图库")

        def progress(pct: int, text: str) -> None:
            if progress_cb:
                progress_cb(int(pct), str(text))

        with self.db.connect() as conn:
            progress(0, "正在检查处理任务…")
            if conn.execute(
                "SELECT 1 FROM tasks WHERE library_id=? AND status='running' LIMIT 1", (library_id,)
            ).fetchone():
                raise UserFacingError("当前图库仍有处理任务运行，请等待结束后再清理")

            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM drawings WHERE library_id=? AND {_BLOCKED_CONDITION} ORDER BY id",
                (library_id,))]
            if not rows:
                return {"deleted_records": 0, "deleted_history": 0,
                        "quarantined_files": 0, "purged_files": 0,
                        "quarantine_dir": "", "skipped": []}

            # 版本校验：确认后若列表变化则整体放弃，避免误删新写入记录
            if expected_versions is not None:
                current = {int(r["id"]): int(r["version"]) for r in rows}
                if current != {int(k): int(v) for k, v in expected_versions.items()}:
                    raise UserFacingError("审校阻断列表在确认后发生变化，请重新预览后再清理")

            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            history = [dict(h) for h in conn.execute(
                f"SELECT * FROM review_history WHERE drawing_id IN ({placeholders})", ids)]

            operation_id = uuid.uuid4().hex
            qdir = self.root / operation_id
            target = qdir / "files"
            target.mkdir(parents=True, exist_ok=True)

            progress(5, f"正在隔离 {len(rows)} 条阻断记录的文件…")
            files: List[Dict[str, Any]] = []
            skipped: List[Dict[str, Any]] = []
            total_files = sum(1 for r in rows for k in _MANAGED_FILE_FIELDS if (r.get(k) or "").strip())
            handled = 0
            for r in rows:
                for key in _MANAGED_FILE_FIELDS:
                    raw = (r.get(key) or "").strip()
                    if not raw:
                        continue
                    handled += 1
                    src = Path(raw)
                    item: Dict[str, Any] = {"id": r["id"], "field": key, "src": raw}
                    try:
                        if not self._is_managed(src):
                            raise PermissionError("文件不属于可隔离的目录")
                        if not src.exists():
                            skipped.append({**item, "reason": "文件不存在"})
                            continue
                        digest = sha256_file(src)
                        st = src.stat()
                        dst = target / f"{r['id']}_{key}_{uuid.uuid4().hex[:8]}{src.suffix}"
                        if src.stat().st_dev != target.stat().st_dev:
                            raise UserFacingError("文件与隔离目录不在同一磁盘分区")
                        src.replace(dst)
                        files.append({"src": raw, "dst": str(dst), "sha256": digest,
                                      "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                                      "id": r["id"], "field": key})
                    except Exception as exc:
                        skipped.append({**item, "reason": str(exc)})
                    progress(5 + 85 * handled // max(total_files, 1), f"已隔离 {len(files)} 份文件")

            # 生成与 RejectedCleanupService 兼容的 operation.json plan
            commit_state_key = "rejected_cleanup:" + operation_id
            plan: Dict[str, Any] = {
                "id": operation_id,
                "database": str(self.db.db_path.resolve()),
                "sandbox": str(self.sandbox),
                "state": "prepared",
                "created_at": utc_now_iso(),
                "operator": getpass.getuser(),
                "machine": platform.node(),
                "operation": "purge_review_blocked",
                "library_id": library_id,
                "selection": _BLOCKED_CONDITION,
                "count": len(rows),
                "drawing_ids": ids,
                "agent_run_ids": sorted({str(r.get("agent_run_id") or "") for r in rows}),
                "rows": rows,
                "history": history,
                "files": files,
                "skipped": skipped,
                "commit_state_key": commit_state_key,
                "source_files_preserved": True,
            }
            self._write(plan)

            progress(95, "正在提交记录删除…")
            now = utc_now_iso()
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 提交前再次确认每条记录仍符合条件
                for row in rows:
                    current = conn.execute("SELECT * FROM drawings WHERE id=?", (row["id"],)).fetchone()
                    if (not current or dict(current) != row
                            or current["review_status"] != "review_blocked"
                            or current["admission_status"] != "failed"
                            or current["official_file_path"]):
                        raise UserFacingError("清理期间记录已变化，已停止并保留隔离文件")
                # 写墓碑，防止已删单元被再次导入时复活（与驳回清理一致）
                for row in rows:
                    if row["agent_run_id"] and row["unit_id"]:
                        conn.execute(
                            "INSERT INTO system_state(key,value,updated_at) VALUES (?,?,?)",
                            (removed_unit_key(row["agent_run_id"], row["unit_id"]), operation_id, now))
                # 归档审核历史后删除记录
                conn.execute(f"DELETE FROM review_history WHERE drawing_id IN ({placeholders})", ids)
                conn.execute(f"DELETE FROM drawings WHERE id IN ({placeholders})", ids)
                # 写提交标记：recover() 据此判定应清除而非退回
                conn.execute(
                    "INSERT INTO system_state(key,value,updated_at) VALUES (?,?,?)",
                    (commit_state_key, json.dumps(plan, ensure_ascii=False), now))
                conn.commit()
            except Exception:
                conn.rollback()
                raise

            progress(97, "正在校验并清除隔离文件…")
            # 走统一闭环：校验 SHA-256 后彻底删除，state 落为 purged
            purge_errors = self._purge(plan)
            progress(100, "清理完成")
            return {
                "deleted_records": len(rows),
                "deleted_history": len(history),
                "quarantined_files": len(files),
                "purged_files": len(files) - purge_errors,
                "pending_files": purge_errors,
                "quarantine_dir": str(qdir),
                "operation_id": operation_id,
                "skipped": skipped,
            }

    # --------------------------- 统一收尾 ---------------------------
    def purge_pending(self) -> Dict[str, Any]:
        """触发统一恢复/清除：已提交批次清隔离文件，未提交批次退回。

        会处理 `.rejected-cleanup` 下所有 operation.json（含历史驳回批次），
        与本服务新产生的阻断清理批次共用一套协议。
        """
        with self.admission.exclusive():
            pending = self._recover_locked()
        return {"pending_files": pending}
