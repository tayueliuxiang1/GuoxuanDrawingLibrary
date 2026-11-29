"""把「审校阻断」记录退回人工待审队列（不重跑自动审校、不触碰任何文件）。

**为什么需要它**：v0.1.4 的 S2 独立审校因打包漏了 OCR 数据而把全部 PDF 判为阻断，
16/16 PDF 阻断、16/16 DWG 通过。v0.1.5 修好了打包，但库里已经阻断的记录不会自己恢复
——`source_relocator` 只处理"源文件路径失效"，不管审校阻断。于是需要一个「退回去重审」
的入口，否则用户只能一条条手动改，或者用「清理审校阻断」把它们删掉。

**边界（刻意保守）**：
- 只动数据库状态，**不移动/不删除任何文件**（拆分产物、源图、正式库一概不碰）。
- 只处理 `review_status='review_blocked' AND admission_status='failed'`，
  与「清理审校阻断」的范围完全一致，不扩大到 needs_reconcile。
- **不重跑自动审校**：S2 需要原件 + OCR + 完整证据链，属于拆分流程内部逻辑；
  这里只把记录放回 `pending_review`，交给人工复核。
- 原阻断原因**不丢**：写进 `metadata_json.requeue_history`，同时清掉会继续误导界面的
  `error_message` / `s2_blocked` / `s2_blocking_reasons` 字段。
- 每次操作写审计 JSONL，可追溯"谁在什么时候把哪条记录退回去的、原原因是什么"。
"""

from __future__ import annotations

import getpass
import json
import platform
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.database import utc_now_iso
from core.user_facing_error import UserFacingError

# 与 ReviewBlockedCleanupService 完全一致的范围条件
_BLOCKED_CONDITION = "review_status='review_blocked' AND admission_status='failed'"

# 退回后要清掉的可视字段（值先搬进 requeue_history，不丢证据）
_CLEARED_META_KEYS = ("error_message",)
_CLEARED_META_FLAGS = {"s2_blocked": False, "s2_blocking_reasons": []}


def _describe_reason(row: Dict[str, Any]) -> str:
    """从 metadata 里抽出人能看懂的一句阻断原因，供确认弹窗归类。"""
    try:
        meta = json.loads(row.get("metadata_json") or "{}")
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    text = str(meta.get("error_message") or "").strip()
    if not text:
        reasons = meta.get("s2_blocking_reasons") or []
        if isinstance(reasons, list) and reasons:
            text = str(reasons[0]).strip()
    if not text:
        return "未记录阻断原因"

    # 归类：把具体异常压成一句可数的短标签，避免弹窗里出现一长串路径
    if "rapidocr_onnxruntime" in text or "config.yaml" in text:
        return "OCR 引擎数据缺失（v0.1.4 打包遗漏）"
    if "FileNotFoundError" in text:
        return "源文件或依赖文件找不到"
    if "低质量模糊" in text or "low_image_quality" in text:
        return "OCR 图像质量不足"
    if "不一致" in text:
        return "识别结果与独立校验不一致"
    # 其余保留原文前 40 字，够判断即可
    return text[:40] + ("…" if len(text) > 40 else "")


class BlockedRequeueService:
    """审校阻断退回待审。只做状态流转，不做任何文件操作。"""

    def __init__(self, db, *, audit_dir: Optional[str | Path] = None) -> None:
        self.db = db
        self.audit_dir = Path(audit_dir) if audit_dir else None

    # --------------------------- 只读预览 ---------------------------
    def list_blocked(self, library_id: int) -> List[Dict[str, Any]]:
        if library_id is None:
            raise UserFacingError("请先选择当前图库")
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM drawings WHERE library_id=? AND {_BLOCKED_CONDITION} ORDER BY id",
                (int(library_id),))]

    def preview(self, library_id: int) -> Dict[str, Any]:
        """供二次确认展示：条数、批次、按原因归类的分布、版本快照。"""
        rows = self.list_blocked(library_id)
        reason_counter = Counter(_describe_reason(r) for r in rows)
        return {
            "count": len(rows),
            "run_ids": sorted({str(r.get("agent_run_id") or "(无批次)") for r in rows}),
            "ids": [int(r["id"]) for r in rows],
            "versions": {int(r["id"]): int(r["version"]) for r in rows},
            "reasons": [
                {"label": label, "count": n}
                for label, n in reason_counter.most_common()
            ],
        }

    # --------------------------- 执行退回 ---------------------------
    def requeue_all(
        self,
        library_id: int,
        *,
        expected_versions: Optional[Dict[int, int]] = None,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, Any]:
        if library_id is None:
            raise UserFacingError("请先选择当前图库")
        library_id = int(library_id)

        def progress(pct: int, text: str) -> None:
            if progress_cb:
                progress_cb(int(pct), str(text))

        now = utc_now_iso()
        operator = _operator()
        operation_id = uuid.uuid4().hex
        changed: List[Dict[str, Any]] = []

        with self.db.connect() as conn:
            progress(0, "正在检查处理任务…")
            if conn.execute(
                "SELECT 1 FROM tasks WHERE library_id=? AND status='running' LIMIT 1", (library_id,)
            ).fetchone():
                raise UserFacingError("当前图库仍有处理任务运行，请等待结束后再退回重审")

            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM drawings WHERE library_id=? AND {_BLOCKED_CONDITION} ORDER BY id",
                (library_id,))]
            if not rows:
                progress(100, "没有需要退回的审校阻断记录")
                return {"requeued": 0, "skipped": 0, "reasons": [], "operation_id": operation_id}

            # 版本校验：确认后列表若发生变化则整体放弃，避免把新写入的记录一起退回
            if expected_versions is not None:
                current = {int(r["id"]): int(r["version"]) for r in rows}
                if current != {int(k): int(v) for k, v in expected_versions.items()}:
                    raise UserFacingError("审校阻断列表在确认后发生变化，请重新预览后再操作")

            total = len(rows)
            for idx, row in enumerate(rows, start=1):
                progress(int((idx - 1) / total * 100), f"正在退回第 {idx}/{total} 条…")
                drawing_id = int(row["id"])

                try:
                    meta = json.loads(row.get("metadata_json") or "{}")
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}

                history = meta.get("requeue_history")
                if not isinstance(history, list):
                    history = []
                reason = _describe_reason(row)
                history.append({
                    "at": now,
                    "by": operator,
                    "operation_id": operation_id,
                    "from_review_status": row.get("review_status"),
                    "from_admission_status": row.get("admission_status"),
                    "reason": reason,
                    "error_message": str(meta.get("error_message") or ""),
                    "s2_blocking_reasons": meta.get("s2_blocking_reasons") or [],
                })
                meta["requeue_history"] = history

                for key in _CLEARED_META_KEYS:
                    meta[key] = ""
                meta.update(_CLEARED_META_FLAGS)

                conn.execute(
                    """
                    UPDATE drawings
                       SET review_status='pending_review',
                           admission_status='pending_review',
                           metadata_json=?,
                           version=version+1,
                           updated_at=?
                     WHERE id=? AND review_status='review_blocked' AND admission_status='failed'
                    """,
                    (json.dumps(meta, ensure_ascii=False), now, drawing_id),
                )
                conn.execute(
                    """
                    INSERT INTO review_history
                        (drawing_id, action, old_drawing_no, new_drawing_no,
                         old_status, new_status, comment, reviewer, created_at)
                    VALUES (?, 'requeue_blocked', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        drawing_id,
                        row.get("drawing_no") or "",
                        row.get("drawing_no") or "",
                        "review_blocked",
                        "pending_review",
                        f"退回重审：{reason}",
                        operator,
                        now,
                    ),
                )
                changed.append({
                    "id": drawing_id,
                    "drawing_no": row.get("drawing_no") or "",
                    "source_name": row.get("source_name") or "",
                    "reason": reason,
                })

            progress(95, "正在写入审计记录…")

        reason_counter = Counter(item["reason"] for item in changed)
        result = {
            "requeued": len(changed),
            "skipped": 0,
            "operation_id": operation_id,
            "reasons": [{"label": k, "count": v} for k, v in reason_counter.most_common()],
            "items": changed,
        }
        self._write_audit(result, library_id=library_id, operator=operator, at=now)
        progress(100, f"已退回 {len(changed)} 条，转入待人工审核")
        return result

    # --------------------------- 审计 ---------------------------
    def _write_audit(self, result: Dict[str, Any], *, library_id: int, operator: str, at: str) -> None:
        """审计写盘失败不影响主流程（记录已在库里留痕）。"""
        if self.audit_dir is None:
            return
        try:
            self.audit_dir.mkdir(parents=True, exist_ok=True)
            path = self.audit_dir / "blocked_requeue.jsonl"
            payload = {
                "at": at,
                "operation_id": result.get("operation_id"),
                "library_id": library_id,
                "operator": operator,
                "requeued": result.get("requeued"),
                "reasons": result.get("reasons"),
                "items": result.get("items"),
            }
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception:
            pass


def _operator() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    try:
        host = platform.node()
    except Exception:
        host = ""
    return f"{user}@{host}" if host else user
