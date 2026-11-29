r"""审校阻断退回待审（BlockedRequeueService）回归测试。

背景：v0.1.4 因打包漏了 OCR 数据，S2 独立审校把**所有 PDF** 判为阻断；修好打包后，
库里已经阻断的记录不会自动恢复，需要「退回待审」让它们重新进入人工复核队列。

这里锁死几条不能破的约束：
- 只动 `review_blocked + failed`，不碰待审/已确认记录；
- 不删除任何记录，只改状态；
- 原阻断原因必须留在 metadata.requeue_history，不能因为"清掉误导字段"就丢证据；
- 有任务在跑、列表被并发修改时拒绝执行（不做半截操作）。
"""

from __future__ import annotations

import json

import pytest

from core.blocked_requeue import BlockedRequeueService
from core.database import DatabaseManager
from core.user_facing_error import UserFacingError

OCR_REASON = (
    "S2 独立审校阻断 (failed): 独立审校器执行异常: FileNotFoundError: "
    r"C:\app\_internal\rapidocr_onnxruntime\config.yaml"
)


def _make_db(tmp_path):
    db = DatabaseManager(tmp_path / "requeue.db")
    db.initialize() if hasattr(db, "initialize") else None
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO libraries (id, code, name, root_path, created_at, updated_at) "
            "VALUES (1, 'LIB1', '测试图库', ?, '2026-01-01T00:00:00', '2026-01-01T00:00:00')",
            (str(tmp_path),),
        )
    return db


def _insert(db, *, review_status, admission_status, metadata=None, drawing_no="GX-001", fmt="pdf"):
    with db.connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO drawings
                (library_id, source_name, source_file_path, source_sha256, file_format,
                 review_status, admission_status, metadata_json, drawing_no,
                 created_at, updated_at, version)
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00', '2026-01-01T00:00:00', 1)
            """,
            (
                f"{drawing_no}.{fmt}",
                str(db.db_path.parent / f"{drawing_no}.{fmt}"),
                "0" * 64,
                fmt,
                review_status,
                admission_status,
                json.dumps(metadata or {}, ensure_ascii=False),
                drawing_no,
            ),
        )
        return int(cur.lastrowid)


def _row(db, drawing_id):
    with db.connect() as conn:
        r = conn.execute("SELECT * FROM drawings WHERE id=?", (drawing_id,)).fetchone()
    return dict(r)


def test_preview_groups_reasons_and_counts(tmp_path):
    db = _make_db(tmp_path)
    _insert(db, review_status="review_blocked", admission_status="failed",
            metadata={"error_message": OCR_REASON, "s2_blocked": True}, drawing_no="A")
    _insert(db, review_status="review_blocked", admission_status="failed",
            metadata={"error_message": OCR_REASON, "s2_blocked": True}, drawing_no="B")
    _insert(db, review_status="pending_review", admission_status="pending_review", drawing_no="C")

    preview = BlockedRequeueService(db).preview(1)
    assert preview["count"] == 2
    assert len(preview["ids"]) == 2
    labels = {item["label"]: item["count"] for item in preview["reasons"]}
    assert any("OCR" in label for label in labels), labels


def test_requeue_moves_only_blocked_and_preserves_reason(tmp_path):
    db = _make_db(tmp_path)
    blocked = _insert(db, review_status="review_blocked", admission_status="failed",
                      metadata={"error_message": OCR_REASON, "s2_blocked": True,
                                "s2_blocking_reasons": [OCR_REASON]}, drawing_no="A")
    untouched = _insert(db, review_status="pending_review",
                        admission_status="pending_review", drawing_no="C")

    result = BlockedRequeueService(db).requeue_all(1)
    assert result["requeued"] == 1

    row = _row(db, blocked)
    assert row["review_status"] == "pending_review"
    assert row["admission_status"] == "pending_review"
    assert row["version"] == 2, "状态变更必须递增 version，供并发校验"

    meta = json.loads(row["metadata_json"])
    # 误导性字段被清掉，避免界面继续显示旧阻断原因
    assert meta.get("error_message") == ""
    assert meta.get("s2_blocked") is False
    assert meta.get("s2_blocking_reasons") == []
    # 但证据必须保留在退回历史里
    history = meta.get("requeue_history")
    assert history and len(history) == 1
    assert "rapidocr_onnxruntime" in history[0]["error_message"]
    assert history[0]["from_review_status"] == "review_blocked"

    # 未阻断的记录一个字都不能动
    other = _row(db, untouched)
    assert other["review_status"] == "pending_review"
    assert other["version"] == 1


def test_requeue_writes_review_history_row(tmp_path):
    db = _make_db(tmp_path)
    drawing_id = _insert(db, review_status="review_blocked", admission_status="failed",
                         metadata={"error_message": OCR_REASON}, drawing_no="A")

    BlockedRequeueService(db).requeue_all(1)

    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM review_history WHERE drawing_id=?", (drawing_id,))]
    assert len(rows) == 1
    assert rows[0]["action"] == "requeue_blocked"
    assert rows[0]["old_status"] == "review_blocked"
    assert rows[0]["new_status"] == "pending_review"
    assert "退回重审" in rows[0]["comment"]


def test_requeue_refuses_when_task_running(tmp_path):
    db = _make_db(tmp_path)
    _insert(db, review_status="review_blocked", admission_status="failed",
            metadata={"error_message": OCR_REASON}, drawing_no="A")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO tasks (library_id, title, task_type, status, progress, created_at, updated_at) "
            "VALUES (1, '导入中', 'import', 'running', 10, '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
        )

    with pytest.raises(UserFacingError) as exc:
        BlockedRequeueService(db).requeue_all(1)
    assert "任务" in str(exc.value)


def test_requeue_refuses_when_list_changed(tmp_path):
    db = _make_db(tmp_path)
    _insert(db, review_status="review_blocked", admission_status="failed",
            metadata={"error_message": OCR_REASON}, drawing_no="A")

    service = BlockedRequeueService(db)
    stale = service.preview(1)["versions"]
    # 模拟确认弹窗之后，列表被别处改动（这里直接改版本号）
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET version=version+1 WHERE review_status='review_blocked'")

    with pytest.raises(UserFacingError) as exc:
        service.requeue_all(1, expected_versions=stale)
    assert "重新预览" in str(exc.value)


def test_requeue_writes_audit_log(tmp_path):
    db = _make_db(tmp_path)
    _insert(db, review_status="review_blocked", admission_status="failed",
            metadata={"error_message": OCR_REASON}, drawing_no="A")
    audit_dir = tmp_path / "logs"

    BlockedRequeueService(db, audit_dir=audit_dir).requeue_all(1)

    path = audit_dir / "blocked_requeue.jsonl"
    assert path.is_file()
    payload = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert payload["requeued"] == 1
    assert payload["items"][0]["drawing_no"] == "A"


def test_requeue_empty_library_is_noop(tmp_path):
    db = _make_db(tmp_path)
    result = BlockedRequeueService(db).requeue_all(1)
    assert result["requeued"] == 0


def test_requires_library_id(tmp_path):
    db = _make_db(tmp_path)
    with pytest.raises(UserFacingError):
        BlockedRequeueService(db).preview(None)
    with pytest.raises(UserFacingError):
        BlockedRequeueService(db).requeue_all(None)
