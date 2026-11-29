"""审校阻断清理服务单元测试：范围锁定、文件隔离、清单与回滚证据。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.database import DatabaseManager
from core.review_blocked_cleanup import ReviewBlockedCleanupService


@pytest.fixture()
def cleanup_env(test_db: DatabaseManager, isolated_workspace: Path, tmp_path: Path):
    sandbox = isolated_workspace / "sandbox"
    pending = sandbox / "PendingReview" / "agt_test0001"
    official = sandbox / "OfficialLibrary"
    pending.mkdir(parents=True, exist_ok=True)
    official.mkdir(parents=True, exist_ok=True)
    service = ReviewBlockedCleanupService(test_db, sandbox, pending, official)
    lib = test_db.create_library("GX-RB", "阻断清理测试库", str(isolated_workspace))
    return service, test_db, lib, pending, official, isolated_workspace


def _add(test_db, lib, *, unit, review, admission, staging="", source="", run="agt_test0001"):
    return test_db.add_drawing_record(
        library_id=lib,
        source_name=f"{unit}.pdf",
        source_file_path=str(source),
        source_sha256=f"sha_{unit}",
        derived_file_path="",
        derived_sha256="",
        file_format="pdf",
        layout_or_page="PDF:P1",
        drawing_no=f"GX-{unit}",
        review_status=review,
        admission_status=admission,
        staging_file_path=str(staging),
        agent_run_id=run,
        unit_id=unit,
    )


def test_preview_counts_only_blocked_and_flags_unsafe(cleanup_env, tmp_path):
    service, db, lib, pending, official, ws = cleanup_env
    src = tmp_path / "source.pdf"
    src.write_bytes(b"src")
    inside = pending / "u_good.pdf"
    inside.write_bytes(b"blocked")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"outside")

    _add(db, lib, unit="u_good", review="review_blocked", admission="failed", staging=inside, source=src)
    _add(db, lib, unit="u_unsafe", review="review_blocked", admission="failed", staging=outside, source=src)
    _add(db, lib, unit="u_pending", review="pending_review", admission="pending_review", source=src)

    preview = service.preview(lib)
    assert preview["count"] == 2
    assert preview["file_count"] == 1
    assert len(preview["unsafe"]) == 1
    assert preview["unsafe"][0]["field"] == "staging_file_path"
    assert preview["run_ids"] == ["agt_test0001"]


def test_clear_all_deletes_only_blocked_and_follows_purge_closed_loop(cleanup_env, tmp_path):
    service, db, lib, pending, official, ws = cleanup_env
    src = tmp_path / "source.pdf"
    src.write_bytes(b"src")
    blocked_file = pending / "u_blocked.pdf"
    blocked_file.write_bytes(b"blocked-content")
    pending_file = pending / "u_keep.pdf"
    pending_file.write_bytes(b"keep-content")

    blocked_id = _add(db, lib, unit="u_blocked", review="review_blocked", admission="failed",
                      staging=blocked_file, source=src)
    keep_id = _add(db, lib, unit="u_keep", review="pending_review", admission="pending_review",
                   staging=pending_file, source=src)

    versions = {r["id"]: r["version"] for r in service.list_blocked(lib)}
    result = service.clear_all(lib, expected_versions=versions)

    assert result["deleted_records"] == 1
    assert result["quarantined_files"] == 1
    assert result["purged_files"] == 1, "提交的隔离文件应被闭环清除"
    assert not blocked_file.exists(), "阻断件拆分产物应被隔离后清除"
    assert pending_file.exists(), "待审件文件不得被触碰"
    assert src.exists(), "源图不得被删除"

    with db.connect() as conn:
        remaining = {r["id"] for r in conn.execute("SELECT id FROM drawings")}
    assert blocked_id not in remaining
    assert keep_id in remaining

    # 兼容 operation.json 闭环：plan 落为 purged，隔离文件已清除
    qdir = Path(result["quarantine_dir"])
    plan = json.loads((qdir / "operation.json").read_text(encoding="utf-8"))
    assert plan["operation"] == "purge_review_blocked"
    assert plan["state"] == "purged"
    assert plan["source_files_preserved"] is True
    assert len(plan["files"]) == 1
    assert not Path(plan["files"][0]["dst"]).exists(), "purged 后隔离文件应已彻底删除"
    # 已 purged 的批次再 recover 不应重复处理
    assert service.purge_pending()["pending_files"] == 0


def test_purge_rejects_tampered_quarantine_file(cleanup_env, tmp_path):
    """_purge 对隔离文件强制 SHA-256 校验，哈希不符时拒绝删除并保留文件。"""
    service, db, lib, pending, official, ws = cleanup_env
    src = tmp_path / "source.pdf"
    src.write_bytes(b"src")
    blocked_file = pending / "u_tamper.pdf"
    blocked_file.write_bytes(b"original-content")
    _add(db, lib, unit="u_tamper", review="review_blocked", admission="failed",
         staging=blocked_file, source=src)

    versions = {r["id"]: r["version"] for r in service.list_blocked(lib)}
    result = service.clear_all(lib, expected_versions=versions)
    plan = json.loads((Path(result["quarantine_dir"]) / "operation.json").read_text(encoding="utf-8"))

    # 篡改隔离文件后直接调用 _purge：应拒绝删除该份并保留文件
    dst = Path(plan["files"][0]["dst"])
    dst.write_bytes(b"tampered")
    errors = service._purge(plan)
    assert errors >= 1
    assert dst.exists(), "哈希不符的隔离文件应被保留"
    assert plan["state"] == "awaiting_purge"


def test_clear_all_rejects_version_drift(cleanup_env, tmp_path):
    service, db, lib, pending, official, ws = cleanup_env
    src = tmp_path / "source.pdf"
    src.write_bytes(b"src")
    _add(db, lib, unit="u_drift", review="review_blocked", admission="failed", source=src)

    with pytest.raises(ValueError, match="发生变化"):
        service.clear_all(lib, expected_versions={999: 1})

    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM drawings").fetchone()[0] == 1


def test_clear_all_skips_running_task(cleanup_env, tmp_path):
    service, db, lib, pending, official, ws = cleanup_env
    src = tmp_path / "source.pdf"
    src.write_bytes(b"src")
    _add(db, lib, unit="u_run", review="review_blocked", admission="failed", source=src)

    from core.database import utc_now_iso
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO tasks(id,library_id,title,task_type,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("task-run-999", lib, "running-task", "split", "running", utc_now_iso(), utc_now_iso()),
        )
        conn.commit()

    with pytest.raises(ValueError, match="处理任务运行"):
        service.clear_all(lib)
