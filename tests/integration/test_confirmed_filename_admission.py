"""新入库使用最终人工确认图号；已正式入库文件保持原路径。"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from core import admission, database
from core.database import DatabaseManager
from core.hashing import sha256_file

from tests.conftest import seed_ledger_import

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def group(tmp_path):
    db = DatabaseManager(tmp_path / "names.db")
    db.initialize()
    lib = db.create_library("NAMES", "命名验证", str(tmp_path))
    seed_ledger_import(db, lib, tmp_path)
    pending, official = tmp_path / "PendingReview", tmp_path / "OfficialLibrary"
    (pending / "batch").mkdir(parents=True)
    official.mkdir()
    original = tmp_path / "master.dwg"
    original.write_bytes(b"ORIGINAL")
    ids, paths = [], []
    for uid, fmt, cs in (("u_3cb8229f2c", "dwg", False), ("u_0000000002", "pdf", False),
                         ("u_0000000003", "pdf", True)):
        path = pending / "batch" / f"{uid}_CN2337-09.{fmt}"
        path.write_bytes((uid + fmt).encode())
        paths.append(path)
        ids.append(db.add_drawing_record(
            library_id=lib, source_name="test", source_file_path=str(original),
            source_sha256=sha256_file(original), derived_file_path=str(path),
            derived_sha256=sha256_file(path), staging_file_path=str(path), file_format=fmt,
            layout_or_page="Model", drawing_no="CN2337-09", agent_run_id="batch", unit_id=uid,
            is_countersigned=cs, review_status="pending_review"))
    db.link_drawing_group(ids, expected_versions={i: db.get_drawing(i)["version"] for i in ids})
    return db, pending, official, original, ids, paths


def approve(group, number="CN2337-09", **kwargs):
    db, pending, official, _, ids, _ = group
    return db.approve_drawing_admission(ids[0], new_drawing_no=number,
        pending_review_dir=pending, official_library_dir=official, **kwargs)


def assert_pending(group):
    db, _, official, original, ids, paths = group
    assert all(p.is_file() for p in paths)
    assert not list(official.iterdir())
    assert all(db.get_drawing(i)["admission_status"] == "pending_review" for i in ids)
    assert original.read_bytes() == b"ORIGINAL"


def test_prefixed_staging_names_become_final_confirmed_names(group):
    db, _, official, original, ids, paths = group
    approve(group, number="cn2337-09")
    assert {p.name for p in official.iterdir()} == {"CN2337-09.dwg", "CN2337-09.pdf", "CN2337-09会签.pdf"}
    assert all(not p.exists() for p in paths)
    assert all(db.get_drawing(i)["drawing_no"] == "CN2337-09" for i in ids)
    assert original.read_bytes() == b"ORIGINAL"


def test_final_manual_number_is_used_instead_of_candidate_in_staging_filename(group):
    approve(group, number="CN2337-19")
    assert {p.name for p in group[2].iterdir()} == {"CN2337-19.dwg", "CN2337-19.pdf", "CN2337-19会签.pdf"}


@pytest.mark.parametrize("conflicting", ["CN2337-09.dwg", "cn2337-09.PDF", "CN2337-09会签.pdf"])
def test_any_final_role_name_conflict_blocks_entire_group(group, conflicting):
    db, _, official, _, ids, paths = group
    target = official / conflicting
    target.write_bytes(b"EXISTING NEVER OVERWRITE")
    with pytest.raises(FileExistsError, match="文件名冲突"):
        approve(group)
    assert target.read_bytes() == b"EXISTING NEVER OVERWRITE"
    assert list(official.iterdir()) == [target]
    assert all(p.exists() for p in paths)
    assert all(db.get_drawing(i)["admission_status"] == "pending_review" for i in ids)


@pytest.mark.parametrize("number", ["CN/2337-09", "CN2337:09", "CON", "CN2337-09."])
def test_invalid_final_number_is_rejected_without_sanitizing_or_moving(group, number):
    with pytest.raises(ValueError, match="文件名"):
        approve(group, number=number)
    assert_pending(group)


def test_failure_after_renaming_restores_original_prefixed_names(group):
    with pytest.raises(RuntimeError, match="simulated"):
        approve(group, simulate_db_error_after_move=True)
    assert_pending(group)


def test_actual_commit_failure_restores_prefixed_source_paths(group, monkeypatch):
    real_connect = sqlite3.connect
    failed = False

    class CommitFailure(sqlite3.Connection):
        def commit(self):
            nonlocal failed
            if self.in_transaction and not failed and self.execute(
                "SELECT 1 FROM system_state WHERE key LIKE 'admission_operation:%'").fetchone():
                failed = True
                raise sqlite3.OperationalError("COMMIT filename failure")
            return super().commit()

    monkeypatch.setattr(database.sqlite3, "connect", lambda *a, **k: real_connect(*a, factory=CommitFailure, **k))
    with pytest.raises(sqlite3.OperationalError, match="filename failure"):
        approve(group)
    assert failed
    assert_pending(group)


def test_existing_prefixed_official_paths_are_not_renamed_by_metadata_edit(group):
    db, _, official, _, ids, paths = group
    with db.connect() as conn:
        for did, src in zip(ids, paths):
            dest = official / src.name
            admission.move_no_replace(src, dest)
            conn.execute("UPDATE drawings SET admission_status='approved', review_status='confirmed', "
                         "official_file_path=?, derived_file_path=?, staging_file_path='' WHERE id=?",
                         (str(dest), str(dest), did))
    before = {i: db.get_drawing(i)["official_file_path"] for i in ids}
    approve(group, number="CN2337-99", drawing_title="仅修改元数据")
    assert {i: db.get_drawing(i)["official_file_path"] for i in ids} == before
    assert {p.name for p in official.iterdir()} == {p.name for p in paths}


def test_changed_countersign_role_uses_final_countersign_name(tmp_path):
    db = DatabaseManager(tmp_path / "pdf.db")
    db.initialize()
    lib = db.create_library("PDF", "PDF", str(tmp_path))
    seed_ledger_import(db, lib, tmp_path)
    pending = tmp_path / "PendingReview"
    pending.mkdir()
    source = tmp_path / "original.pdf"
    source.write_bytes(b"ORIGINAL")
    split = pending / "u_temp_candidate.pdf"
    split.write_bytes(b"DERIVED")
    did = db.add_drawing_record(library_id=lib, source_name="test", source_file_path=str(source),
        source_sha256=sha256_file(source), derived_file_path=str(split), derived_sha256=sha256_file(split),
        staging_file_path=str(split), file_format="pdf", layout_or_page="P1", drawing_no="CN2337-09")
    row = db.approve_drawing_admission(did, new_drawing_no="CN2337-09", is_countersigned=True,
        pending_review_dir=pending, official_library_dir=tmp_path / "OfficialLibrary")
    assert Path(row["official_file_path"]).name == "CN2337-09会签.pdf"


@pytest.mark.parametrize("checkpoint", ["partial_move", "committed"])
def test_process_interruption_with_different_source_and_target_names(group, checkpoint):
    db, pending, official, _, ids, _ = group
    script = r'''
import os,sys
from core import admission
from core.database import DatabaseManager
mode=sys.argv[5]
real_move=admission.move_no_replace
def move(src,dst):
 real_move(src,dst)
 if mode=='partial_move':os._exit(75)
admission.move_no_replace=move
write=admission.AdmissionService._write
def save(self,plan):
 if mode=='committed' and plan['state']=='committed':os._exit(75)
 write(self,plan)
admission.AdmissionService._write=save
DatabaseManager(sys.argv[1]).approve_drawing_admission(int(sys.argv[2]),new_drawing_no='CN2337-09',
 pending_review_dir=sys.argv[3],official_library_dir=sys.argv[4])
'''
    child = subprocess.run([sys.executable, "-B", "-c", script, str(db.db_path), str(ids[0]),
                            str(pending), str(official), checkpoint], cwd=REPO, capture_output=True, timeout=30)
    assert child.returncode == 75, child.stderr.decode(errors="replace")
    db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending)
    if checkpoint == "partial_move":
        assert_pending(group)
    else:
        assert {p.name for p in official.iterdir()} == {"CN2337-09.dwg", "CN2337-09.pdf", "CN2337-09会签.pdf"}
        assert all(db.get_drawing(i)["admission_status"] == "approved" for i in ids)
