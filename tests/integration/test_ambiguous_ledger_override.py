"""总账重号导致关联歧义：默认禁止放行，单张界面明确人工核对后允许放行。"""
from __future__ import annotations

import pytest

from core.database import DatabaseManager
from core.hashing import sha256_file
from core.database import utc_now_iso
from tests.conftest import seed_ledger_import


@pytest.fixture
def env(tmp_path, monkeypatch):
    # 本用例只验证工程规则门禁；总账写回依赖本机 Office COM，单独测试由
    # test_ledger_admission 覆盖，这里用空实现避免测试机无 Excel 时进程崩溃。
    from modules import ledger_admission as ledger

    monkeypatch.setattr(ledger, "prepare", lambda *a, **k: None)
    monkeypatch.setattr(ledger, "install", lambda *a, **k: None)
    monkeypatch.setattr(ledger, "commit_index", lambda *a, **k: None)
    db = DatabaseManager(tmp_path / "ambiguous.db")
    db.initialize()
    lib = db.create_library("GX-MAIN", "国轩型材图库", str(tmp_path))
    imp_id = seed_ledger_import(db, lib, tmp_path)
    pending, official = tmp_path / "PendingReview", tmp_path / "OfficialLibrary"
    (pending / "batch").mkdir(parents=True)
    official.mkdir()
    original = tmp_path / "master.dwg"
    original.write_bytes(b"ORIGINAL")
    split = pending / "batch" / "u_1_TEST-01.dwg"
    split.write_bytes(b"NEW")
    did = db.add_drawing_record(
        library_id=lib, source_name="test", source_file_path=str(original),
        source_sha256=sha256_file(original), derived_file_path=str(split),
        derived_sha256=sha256_file(split), staging_file_path=str(split),
        file_format="dwg", layout_or_page="Model", drawing_no="TEST-01",
        agent_run_id="batch", unit_id="u_1", review_status="pending_review",
    )
    now = utc_now_iso()
    with db.connect() as conn:
        for row in (3, 4):
            conn.execute(
                "INSERT INTO ledger_records(import_id, sheet_name, row_index, raw_drawing_no, "
                "normalized_drawing_no, material, match_status, has_duplicate_no, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (imp_id, "Sheet1", row, "TEST-01", "TEST-01", "6061", "待人工确认", now),
            )
    return db, pending, official, did, split


def _approve(env, **kwargs):
    db, pending, official, did, _ = env
    return db.approve_drawing_admission(
        did, new_drawing_no="TEST-01", official_library_dir=official,
        pending_review_dir=pending, allow_cross_volume=True, **kwargs,
    )


def test_duplicate_ledger_blocks_without_explicit_confirmation(env):
    with pytest.raises(PermissionError, match="多条记录"):
        _approve(env)
    db, _, official, did, split = env
    assert db.get_drawing(did)["admission_status"] == "pending_review"
    assert split.is_file() and not list(official.iterdir())


def test_ambiguous_override_allows_s2_advisory_warning(env):
    """S2 独立审校已降级为提示，不能再把总账重号人工放行卡死。"""
    db, _, _, did, split = env
    with db.connect() as conn:
        row = db.get_drawing(did)
        meta = __import__("json").loads(row["metadata_json"] or "{}")
        meta["s2_blocked"] = True
        meta["s2_blocking_reasons"] = ["模拟独立审校提示"]
        conn.execute("UPDATE drawings SET metadata_json=? WHERE id=?",
                     (__import__("json").dumps(meta), did))
    _approve(env, allow_ambiguous_ledger=True)
    assert db.get_drawing(did)["admission_status"] == "approved"
    assert not split.exists()


def test_explicit_confirmation_allows_only_the_current_drawing(env):
    _approve(env, allow_ambiguous_ledger=True)
    db, _, _, did, split = env
    assert db.get_drawing(did)["admission_status"] == "approved"
    assert not split.exists()
