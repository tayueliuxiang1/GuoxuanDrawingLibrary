"""合成文件 + 独立 SQLite：图组事务及真实进程中断恢复，不启动 CAD。"""
from __future__ import annotations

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
from core.security import SafetyGuard

from tests.conftest import act_on_modal, pump_until, seed_ledger_import

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def bundle(tmp_path):
    db = DatabaseManager(tmp_path / "isolated.db")
    db.initialize()
    lib = db.create_library("GROUP", "测试图组", str(tmp_path))
    seed_ledger_import(db, lib, tmp_path)
    pending, official = tmp_path / "PendingReview", tmp_path / "OfficialLibrary"
    batch = pending / "batch"
    batch.mkdir(parents=True)
    official.mkdir()
    original = tmp_path / "original.dwg"
    original.write_bytes(b"DO NOT MOVE OR MODIFY ORIGINAL")
    ids, sources = [], []
    for name, fmt, cs in (("GX001.dwg", "dwg", False), ("GX001.pdf", "pdf", False),
                          ("GX001会签.pdf", "pdf", True)):
        src = batch / name
        src.write_bytes(("SYNTHETIC:" + name).encode())
        sources.append(src)
        ids.append(db.add_drawing_record(
            library_id=lib, source_file_path=str(original), source_sha256=sha256_file(original),
            file_format=fmt, layout_or_page="Model", source_name="test", derived_file_path=str(src),
            derived_sha256=sha256_file(src), staging_file_path=str(src),
            agent_run_id="batch", unit_id=name, drawing_no="GX001", review_status="pending_review",
            metadata_json=json.dumps({"recognition_evidence": {"extracted_material": "RAW"}}),
        ))
        if cs:
            db.set_drawing_countersign(ids[-1], True)
    versions = {did: db.get_drawing(did)["version"] for did in ids}
    db.link_drawing_group(ids, expected_versions=versions)
    return db, pending, official, original, ids, sources


def approve(bundle, **kwargs):
    db, pending, official, _, ids, _ = bundle
    return db.approve_drawing_admission(
        ids[0], new_drawing_no="GX001", pending_review_dir=pending,
        official_library_dir=official, **kwargs)


def assert_pending(bundle):
    db, _, official, original, ids, sources = bundle
    assert original.read_bytes() == b"DO NOT MOVE OR MODIFY ORIGINAL"
    assert all(src.is_file() for src in sources)
    assert not list(official.iterdir())
    assert all(db.get_drawing(did)["admission_status"] == "pending_review" for did in ids)
    assert not any(h["action"] == "confirm" for did in ids for h in db.get_review_history(did))


def journals(db):
    return [json.loads(p.read_text(encoding="utf-8"))
            for p in admission.AdmissionService(db).journal_dir.glob("*.json")]


def test_complete_group_flat_confirmed_names_and_metadata(bundle):
    db, pending, official, original, ids, sources = bundle
    approve(bundle, drawing_title="人工图名", manual_confirmed_material="FINAL")
    assert {p.name for p in official.iterdir()} == {p.name for p in sources}
    assert all(not p.exists() for p in sources)
    assert original.read_bytes() == b"DO NOT MOVE OR MODIFY ORIGINAL"
    assert pending.is_dir()
    for did in ids:
        row = db.get_drawing(did)
        assert row["admission_status"] == "approved"
        assert Path(row["official_file_path"]).parent == official
        assert row["staging_file_path"] == ""
        assert row["drawing_title"] == "人工图名"
        meta = json.loads(row["metadata_json"])
        assert meta["manual_confirmed_material"] == "FINAL"
        assert meta["recognition_evidence"]["extracted_material"] == "RAW"
    assert journals(db)[0]["state"] == "committed"


def test_admission_refuses_ledger_parent_and_accepts_indexed_drawing_folder(bundle):
    import shutil

    from core.user_facing_error import UserFacingError
    from tests.conftest import LEDGER_TEMPLATE

    db, pending, _, original, ids, sources = bundle
    parent = pending.parent / "工作文件夹"
    drawings = parent / "型材图库"
    drawings.mkdir(parents=True)
    workbook = parent / "总账.xls"
    shutil.copy2(LEDGER_TEMPLATE, workbook)
    original_workbook_hash = sha256_file(workbook)
    db.save_ledger_import(library_id=db.get_drawing(ids[0])['library_id'],
                          workbook_path=str(workbook), workbook_sha256=original_workbook_hash,
                          drawing_dir_path=str(drawings), records=[], images=[], unlinked_files=[])
    wrong = (db, pending, parent, original, ids, sources)
    with pytest.raises(UserFacingError, match="文件会落在历史索引范围外"):
        approve(wrong)
    assert all(src.is_file() for src in sources)
    assert not journals(db)
    assert sha256_file(workbook) == original_workbook_hash
    assert sorted(p.name for p in parent.iterdir()) == ["型材图库", "总账.xls"]

    approve((db, pending, drawings, original, ids, sources))
    assert {p.name for p in drawings.iterdir()} == {p.name for p in sources}
    assert all(Path(db.get_drawing(did)['official_file_path']).parent == drawings for did in ids)
    assert sorted(p.name for p in parent.iterdir()) == ["型材图库", "总账.xls"]


@pytest.mark.parametrize("case_variant", [False, True])
def test_filename_conflict_blocks_whole_group(bundle, case_variant):
    _, _, official, _, _, sources = bundle
    dest = official / (sources[1].name.upper() if case_variant else sources[1].name)
    dest.write_bytes(b"EXISTING")
    with pytest.raises(FileExistsError, match="文件名冲突"):
        approve(bundle)
    assert all(src.is_file() for src in sources)
    assert list(official.iterdir()) == [dest]
    assert dest.read_bytes() == b"EXISTING"


def test_missing_companion_blocks_every_file(bundle):
    db, _, official, _, ids, sources = bundle
    sources[-1].unlink()
    with pytest.raises(FileNotFoundError, match="关联文件缺失"):
        approve(bundle)
    assert sources[0].is_file() and sources[1].is_file()
    assert not list(official.iterdir())
    assert all(db.get_drawing(i)["admission_status"] == "pending_review" for i in ids)


def test_second_move_failure_rolls_back_all(bundle, monkeypatch):
    real_move = admission.move_no_replace
    calls = 0

    def fail_second(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("second file locked")
        return real_move(src, dst)

    monkeypatch.setattr(admission, "move_no_replace", fail_second)
    with pytest.raises(PermissionError, match="second file"):
        approve(bundle)
    assert_pending(bundle)
    assert journals(bundle[0])[0]["state"] == "rolled_back"


def test_post_move_hash_read_failure_is_compensated(bundle, monkeypatch):
    real_hash = admission.sha256_file
    official = bundle[2]
    failed = False

    def fail_once(path):
        nonlocal failed
        if Path(path).parent == official and not failed:
            failed = True
            raise OSError("hash read failed after move")
        return real_hash(path)

    monkeypatch.setattr(admission, "sha256_file", fail_once)
    with pytest.raises(OSError, match="hash read"):
        approve(bundle)
    assert_pending(bundle)


def test_real_connection_commit_failure_restores_group(bundle, monkeypatch):
    real_connect = sqlite3.connect
    failed = False

    class CommitFailure(sqlite3.Connection):
        def commit(self):
            nonlocal failed
            if self.in_transaction and not failed and self.execute(
                "SELECT 1 FROM system_state WHERE key LIKE 'admission_operation:%'"
            ).fetchone():
                failed = True
                raise sqlite3.OperationalError("injected connection COMMIT failure")
            return super().commit()

    def connect(*args, **kwargs):
        return real_connect(*args, factory=CommitFailure, **kwargs)

    monkeypatch.setattr(database.sqlite3, "connect", connect)
    with pytest.raises(sqlite3.OperationalError, match="COMMIT failure"):
        approve(bundle)
    assert failed
    assert_pending(bundle)


def test_failed_rollback_keeps_journal_and_can_retry(bundle, monkeypatch):
    db, pending, official, _, _, _ = bundle
    real_move = admission.move_no_replace
    calls = 0

    def fail_forward_and_back(src, dst):
        nonlocal calls
        calls += 1
        if calls in {2, 3}:
            raise PermissionError("file locked")
        return real_move(src, dst)

    monkeypatch.setattr(admission, "move_no_replace", fail_forward_and_back)
    with pytest.raises(admission.AdmissionRecoveryError, match="回滚未完成"):
        approve(bundle)
    assert journals(db)[0]["state"] == "needs_reconcile"
    monkeypatch.setattr(admission, "move_no_replace", real_move)
    db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending)
    assert_pending(bundle)
    assert db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending) == []


def test_unrelated_racing_file_is_not_removed(bundle, monkeypatch):
    db, _, official, _, _, sources = bundle
    real_move = admission.move_no_replace
    calls = 0

    def racing(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            dst.write_bytes(b"UNRELATED DO NOT DELETE")
        return real_move(src, dst)

    monkeypatch.setattr(admission, "move_no_replace", racing)
    with pytest.raises(admission.AdmissionRecoveryError):
        approve(bundle)
    assert (official / sources[1].name).read_bytes() == b"UNRELATED DO NOT DELETE"
    assert all(src.is_file() for src in sources)
    assert journals(db)[0]["state"] == "needs_reconcile"


@pytest.mark.parametrize("checkpoint", ["after_first_move", "after_last_move", "after_rollback_move", "after_commit"])
def test_process_exit_recovery_uses_transaction_marker(bundle, checkpoint, isolated_workspace):
    db, pending, official, _, ids, sources = bundle
    script = r'''
import os,sys
from core.database import DatabaseManager
from core import admission
db=DatabaseManager(sys.argv[1])
checkpoint=sys.argv[5]
move=admission.move_no_replace
calls=0
def interrupted(src,dst):
    global calls
    calls+=1
    if checkpoint == 'after_rollback_move' and calls == 2: raise OSError('second member locked')
    move(src,dst)
    if checkpoint == 'after_first_move': os._exit(73)
    if checkpoint in {'after_last_move','after_rollback_move'} and calls == 3: os._exit(73)
admission.move_no_replace=interrupted
write=admission.AdmissionService._write
def interrupted_write(self,plan):
    if checkpoint == 'after_commit' and plan['state']=='committed': os._exit(73)
    return write(self,plan)
admission.AdmissionService._write=interrupted_write
db.approve_drawing_admission(int(sys.argv[2]),new_drawing_no='GX001',
    pending_review_dir=sys.argv[3],official_library_dir=sys.argv[4])
'''
    child_env = {**os.environ, "GDL_RUNTIME_MODE": "LOCAL_TEST", "GDL_DATA_ROOT": str(isolated_workspace)}
    run = subprocess.run([sys.executable, "-B", "-c", script, str(db.db_path), str(ids[0]),
                          str(pending), str(official), checkpoint], cwd=REPO, env=child_env, capture_output=True, timeout=30)
    assert run.returncode == 73, run.stderr.decode(errors="replace")
    assert journals(db)[0]["state"] == "prepared"
    from apps.desktop.context import AppContext
    ctx = AppContext(project_root=isolated_workspace, db_path=db.db_path, sandbox_dir=pending.parent)
    assert ctx.admission_recovery
    if checkpoint != "after_commit":
        assert_pending(bundle)
    else:
        assert all(not p.exists() for p in sources)
        assert len(list(official.iterdir())) == 3
        assert all(db.get_drawing(i)["admission_status"] == "approved" for i in ids)
        assert journals(db)[0]["state"] == "committed"
    assert db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending) == []


def test_another_process_cannot_move_while_writer_locked(bundle):
    db, _, _, _, _, _ = bundle
    script = "from core.database import DatabaseManager; from core.admission import AdmissionService; import sys\n" \
             "with AdmissionService(DatabaseManager(sys.argv[1])).exclusive():\n print('locked',flush=True)\n sys.stdin.readline()"
    child = subprocess.Popen([sys.executable, "-B", "-c", script, str(db.db_path)], cwd=REPO,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(admission.AdmissionRecoveryError, match="另一进程"):
            approve(bundle)
        assert_pending(bundle)
    finally:
        child.communicate("\n", timeout=10)


def test_group_version_conflict_checks_companion(bundle):
    db, _, _, _, ids, _ = bundle
    versions = {r["id"]: r["version"] for r in db.get_drawing_group(ids[0])}
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET version=version+1 WHERE id=?", (ids[1],))
    with pytest.raises(ValueError, match="图组版本冲突"):
        approve(bundle, expected_group_versions=versions)
    assert_pending(bundle)


def test_inflight_version_conflict_rolls_back_files(bundle, monkeypatch):
    db, _, official, _, ids, sources = bundle
    real_move = admission.move_no_replace

    def change_after_move(src, dst):
        real_move(src, dst)
        if dst.parent == official and dst.name == sources[-1].name:
            with db.connect() as conn:
                conn.execute("UPDATE drawings SET version=version+1 WHERE id=?", (ids[1],))

    monkeypatch.setattr(admission, "move_no_replace", change_after_move)
    with pytest.raises(ValueError, match="版本冲突"):
        approve(bundle)
    assert_pending(bundle)


def test_pending_group_void_leaves_files_and_exits_queue(bundle):
    db, pending, official, _, ids, sources = bundle
    db.confirm_drawing_void(ids[0], pending_review_dir=pending, official_library_dir=official, comment="整组作废")
    assert all(p.exists() for p in sources)
    assert all(db.get_drawing(i)["admission_status"] == "void" for i in ids)
    assert db.list_pending_review_drawings() == []
    assert not list(official.iterdir())


def test_approved_group_void_returns_all_members(bundle):
    db, pending, official, _, ids, sources = bundle
    approve(bundle)
    db.confirm_drawing_void(ids[0], pending_review_dir=pending, official_library_dir=official)
    assert all(p.exists() for p in sources)
    assert not list(official.iterdir())
    assert all(db.get_drawing(i)["admission_status"] == "void" for i in ids)


def test_same_number_does_not_create_implicit_group(bundle):
    db, _, _, original, ids, _ = bundle
    extra = db.add_drawing_record(library_id=db.get_drawing(ids[0])["library_id"],
                                 source_file_path=str(original), source_sha256=sha256_file(original),
                                 file_format="dwg", drawing_no="GX001", layout_or_page="Model",
                                 source_name="test", derived_file_path="", derived_sha256="")
    assert [r["id"] for r in db.get_drawing_group(extra)] == [extra]
    approve(bundle)
    assert db.get_drawing(extra)["admission_status"] == "pending_review"
    from modules.drawing_organizer import group_drawings_by_no
    groups = group_drawings_by_no(db.list_drawings())
    assert len(groups) == 2  # 显式图组不能与同号、未关联的记录合并展示。


def test_corrupt_member_manifest_fails_closed(bundle):
    db, _, _, _, ids, _ = bundle
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET metadata_json='{}' WHERE id=?", (ids[-1],))
    with pytest.raises(ValueError, match="关联不完整"):
        approve(bundle)
    assert_pending(bundle)


def test_protected_source_cannot_be_moved(bundle):
    db, pending, official, _, ids, _ = bundle
    with pytest.raises(PermissionError, match="安全拦截"):
        db.approve_drawing_admission(ids[0], new_drawing_no="GX001", pending_review_dir=pending,
                                    official_library_dir=official, safety_guard=SafetyGuard([pending]))
    assert_pending(bundle)


def test_metadata_edit_preserves_group_paths(bundle):
    db, _, official, _, ids, sources = bundle
    approve(bundle)
    paths = {i: db.get_drawing(i)["official_file_path"] for i in ids}
    db.approve_drawing_admission(ids[0], new_drawing_no="GX-CHANGED", official_library_dir=official,
                                drawing_title="修改后的名称")
    assert {i: db.get_drawing(i)["official_file_path"] for i in ids} == paths
    assert {p.name for p in official.iterdir()} == {p.name for p in sources}
    assert all(db.get_drawing(i)["drawing_no"] == "GX-CHANGED" for i in ids)


def test_same_source_names_map_to_distinct_confirmed_file_roles(bundle):
    db, pending, official, _, ids, sources = bundle
    duplicate = pending / "another" / sources[1].name
    duplicate.parent.mkdir()
    sources[-1].rename(duplicate)
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET staging_file_path=?,derived_file_path=? WHERE id=?",
                     (str(duplicate), str(duplicate), ids[-1]))
    approve(bundle)
    assert not sources[0].exists() and not sources[1].exists() and not duplicate.exists()
    assert {p.name for p in official.iterdir()} == {"GX001.dwg", "GX001.pdf", "GX001会签.pdf"}


def test_cross_volume_is_rejected_without_copy_delete(bundle, monkeypatch):
    official = bundle[2]
    real_stat = Path.stat

    def other_device(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if path == official:
            values = list(st)
            values[2] = st.st_dev + 1
            return os.stat_result(values)
        return st

    monkeypatch.setattr(Path, "stat", other_device)
    with pytest.raises(ValueError, match="同一卷"):
        approve(bundle)
    assert_pending(bundle)


def test_changed_companion_cannot_silently_enter_official_library(bundle):
    sources = bundle[-1]
    sources[-1].write_bytes(b"EXTERNALLY MODIFIED")
    with pytest.raises(ValueError, match="内容已变化"):
        approve(bundle)
    assert_pending(bundle)


def test_recovery_ambiguity_blocks_next_admission(bundle, monkeypatch):
    db = bundle[0]
    real_move = admission.move_no_replace
    calls = 0

    def fail(src, dst):
        nonlocal calls
        calls += 1
        if calls in {2, 3}:
            raise PermissionError("locked")
        return real_move(src, dst)

    monkeypatch.setattr(admission, "move_no_replace", fail)
    with pytest.raises(admission.AdmissionRecoveryError):
        approve(bundle)
    moved_file = next(bundle[2].iterdir())
    moved_file.write_bytes(b"CHANGED AFTER INTERRUPTION")
    monkeypatch.setattr(admission, "move_no_replace", real_move)
    with pytest.raises(admission.AdmissionRecoveryError, match="恢复被阻断"):
        approve(bundle)
    assert moved_file.read_bytes() == b"CHANGED AFTER INTERRUPTION"
    assert all(db.get_drawing(i)["admission_status"] == "pending_review" for i in bundle[4])


def test_review_ui_links_and_approves_checked_group(bundle, isolated_workspace):
    from PySide6.QtCore import Qt
    from apps.desktop.main import create_application
    db, pending, official, _, ids, sources = bundle
    # 使用未关联的合成记录，验证实际按钮从人工关联到保存的调用链。
    with db.connect() as conn:
        for did in ids:
            meta = json.loads(db.get_drawing(did)["metadata_json"])
            meta.pop("admission_group")
            conn.execute("UPDATE drawings SET metadata_json=? WHERE id=?", (json.dumps(meta), did))
    app, win, ctx = create_application(project_root=isolated_workspace, db_path=db.db_path,
                                       sandbox_dir=pending.parent, skip_first_run_dialog=True,
                                       argv=["group-ui-test"])
    try:
        win.navigate_to("review")
        page = win.review_page
        # 导航后先等审核列表异步加载出全部候选行。
        pump_until(lambda: page.drawings_table.rowCount() == len(ids), app=app)
        for row in range(page.drawings_table.rowCount()):
            page.drawings_table.item(row, 0).setCheckState(Qt.Checked)
        pump_until(lambda: page.link_group_btn.isEnabled(), app=app)
        # 关联操作会弹确认框（阻塞 exec）；用定时器延迟点击，先安装弹窗监听并自动确认。
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QDialogButtonBox
        QTimer.singleShot(30, page.link_group_btn.click)
        act_on_modal(app, lambda dlg: (dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.Yes).click()
                     if dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.Yes) else dlg.accept()))
        pump_until(lambda: len(db.get_drawing_group(ids[0])) == 3, app=app)
        assert len(db.get_drawing_group(ids[0])) == 3
        page.drawings_table.selectRow(next(i for i, r in enumerate(page._drawings_cache) if r["id"] == ids[0]))
        pump_until(
            lambda: not page._selection_loading and page.business_panel.ready
            and len(page._current_group_versions) == 3,
            app=app,
        )
        assert len(page._current_group_versions) == 3
        page.drawing_no_edit.setText("GX001")
        # M4: confirm_and_save() may raise a modal "规则冲突确认" QMessageBox.warning.
        # Drive the real Yes button asynchronously, consistent with the group-link
        # dialog handling above; assertions and the safety gate itself remain unchanged.
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QMessageBox
        def _accept_conflict_dialog():
            dlg = QApplication.activeModalWidget()
            if dlg is not None and isinstance(dlg, QMessageBox):
                yes = dlg.button(QMessageBox.StandardButton.Yes)
                if yes is not None:
                    yes.click()
        QTimer.singleShot(30, _accept_conflict_dialog)
        assert page.confirm_and_save()
        pump_until(lambda: all(not p.exists() for p in sources), app=app)
        assert len(list(official.iterdir())) == 3
        assert all(not p.exists() for p in sources)
        assert page.drawings_table.rowCount() == 0
    finally:
        win.close()
        app.processEvents()


def test_staging_collision_preserves_original_split_names_before_any_copy(bundle, tmp_path):
    db, pending, _, original, ids, _ = bundle
    for folder, name in (("a", "same.dwg"), ("b", "SAME.DWG")):
        src = tmp_path / "run_outputs" / folder / name
        src.parent.mkdir(parents=True)
        src.write_bytes(name.encode())
        db.add_drawing_record(
            library_id=db.get_drawing(ids[0])["library_id"], source_name="test",
            source_file_path=str(original), source_sha256=sha256_file(original),
            derived_file_path=str(src), derived_sha256=sha256_file(src),
            file_format="dwg", layout_or_page="Model", drawing_no="", agent_run_id="stage_conflict")
    with pytest.raises(FileExistsError, match="不自动重命名"):
        db.stage_run_units_to_pending_review("stage_conflict", pending)
    assert not list((pending / "stage_conflict").iterdir())
    assert all(not r["staging_file_path"] for r in db.list_drawings_by_run("stage_conflict"))


def test_cross_volume_is_supported_atomically_when_enabled(bundle, monkeypatch):
    _, _, official, _, _, sources = bundle
    real_stat = Path.stat

    def other_device(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if path == official or path.parent == official:
            values = list(st)
            values[2] = st.st_dev + 1
            return os.stat_result(values)
        return st

    monkeypatch.setattr(Path, "stat", other_device)
    approve(bundle, allow_cross_volume=True)
    assert all(not p.exists() for p in sources)
    assert {p.name for p in official.iterdir()} == {"GX001.dwg", "GX001.pdf", "GX001会签.pdf"}
    assert (official / "GX001.dwg").read_bytes() == b"SYNTHETIC:GX001.dwg"


def test_cross_volume_rollback_restores_pending_on_db_failure(bundle, monkeypatch):
    _, _, official, _, _, _ = bundle
    real_stat = Path.stat

    def other_device(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if path == official or path.parent == official:
            values = list(st)
            values[2] = st.st_dev + 1
            return os.stat_result(values)
        return st

    monkeypatch.setattr(Path, "stat", other_device)
    with pytest.raises(RuntimeError, match="simulated db commit failure"):
        approve(bundle, allow_cross_volume=True, simulate_db_error_after_move=True)
    assert not list(official.iterdir())
    assert {p.name for p in bundle[1].joinpath("batch").iterdir()} == {"GX001.dwg", "GX001.pdf", "GX001会签.pdf"}
