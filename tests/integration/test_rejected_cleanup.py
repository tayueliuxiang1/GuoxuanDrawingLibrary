"""显式清理已驳回项：隔离文件、真实事务失败与子进程中断验证。"""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from core import admission, database
from core.database import DatabaseManager
from core.hashing import sha256_file
from core.rejected_cleanup import RejectedCleanupService
from core.security import SafetyGuard

from tests.conftest import pump_until, wait_review_ready

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def library(tmp_path, isolated_workspace):
    db = DatabaseManager(tmp_path / "cleanup.db")
    db.initialize()
    lib = db.create_library("CLEAN", "清理验证", str(tmp_path))
    sandbox = tmp_path / "sandbox"
    pending, official = sandbox / "PendingReview", sandbox / "OfficialLibrary"
    pending.mkdir(parents=True)
    official.mkdir()
    masters = tmp_path / "masters"
    masters.mkdir()
    service = RejectedCleanupService(db, sandbox, pending, official, SafetyGuard([masters]))

    def add(uid="unit-1", status="rejected", library_id=None, fmt="dwg"):
        original = masters / f"{uid}.{fmt}"
        original.write_bytes(b"ORIGINAL NEVER DELETE")
        run = sandbox / "runs" / uid
        raw = run / "_staging" / f"{uid}.{fmt}"
        final = run / "pending" / f"{uid}.{fmt}"
        staged = pending / uid / f"{uid}.{fmt}"
        thumb = run / "thumbnails" / f"{uid}.png"
        for p in [raw, final, staged]:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"DERIVED DRAWING")
        thumb.parent.mkdir(parents=True)
        Image.new("RGB", (100, 80), "blue").save(thumb)
        (run / "recognition_results.json").write_text(json.dumps({"units": [
            {"unit_id": uid, "output_file_path": str(final), "thumbnail_path": str(thumb)}]}))
        (run / "_staging" / "s1_staged_units.json").write_text(json.dumps({"units": [
            {"unit_id": uid, "output_file_path": str(raw), "thumbnail_path": str(thumb)}]}))
        did = db.add_drawing_record(
            library_id=library_id or lib, source_name="test", source_file_path=str(original),
            source_sha256=sha256_file(original), derived_file_path=str(staged),
            derived_sha256=sha256_file(staged), staging_file_path=str(staged),
            section_image_path=str(thumb), file_format=fmt, layout_or_page="Model",
            drawing_no="GX-CLEAN", agent_run_id=uid, unit_id=uid, review_status=status,
            metadata_json=json.dumps({"original_run_derived_path": str(final), "sandbox_run_dir": str(run)}),
        )
        return did, [staged, final, raw, thumb], original

    return db, lib, service, add


def assert_present(db, item):
    did, paths, original = item
    assert db.get_drawing(did)
    assert all(p.exists() for p in paths)
    assert original.read_bytes() == b"ORIGINAL NEVER DELETE"


def test_permanent_delete_requires_confirmed_void_and_removes_only_selected_files(library):
    db, lib, service, add = library
    voided = add(uid="voided", status="pending_review")
    retained = add(uid="retained", status="pending_review")
    db.confirm_drawing_void(voided[0], pending_review_dir=service.pending,
                            official_library_dir=service.official, safety_guard=service.guard)
    retained_row = db.get_drawing(retained[0])
    blocked = service.clear_void_groups(lib, {retained[0]: retained_row["version"]})
    assert blocked["deleted_records"] == 0 and blocked["skipped"]
    row = db.get_drawing(voided[0])
    stale = service.clear_void_groups(lib, {voided[0]: row["version"] - 1})
    assert stale["deleted_records"] == 0 and stale["skipped"]
    progress = []
    result = service.clear_void_groups(lib, {voided[0]: row["version"]},
                                       progress_cb=lambda pct, text: progress.append((pct, text)))
    assert result["deleted_records"] == 1
    assert progress[0][0] == 0 and progress[-1][0] == 100
    assert any("正在校验并删除" in text for _, text in progress)
    assert not result["skipped"] and result["pending_files"] == 0
    assert db.get_drawing(voided[0]) is None
    assert not any(path.exists() for path in voided[1])
    assert voided[2].read_bytes() == b"ORIGINAL NEVER DELETE"
    assert_present(db, retained)


def test_void_delete_button_confirms_before_cleaning(library, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from apps.desktop.views.query_page import _VoidRecordsDialog
    from apps.desktop.views import workflow_actions

    db, lib, service, add = library
    items = [add(uid=f"void-dialog-{index}", status="pending_review") for index in range(3)]
    for did, _, _ in items:
        db.confirm_drawing_void(did, pending_review_dir=service.pending,
                                official_library_dir=service.official, safety_guard=service.guard)
    app = QApplication.instance() or QApplication([])
    dialog = _VoidRecordsDialog(db, lib, cleanup_service=service)
    button = dialog.delete_selected_btn
    assert not button.isEnabled()
    dialog.select_all_check.click()
    assert button.text() == "删除所选（3）"
    dialog.select_all_check.click()
    assert not button.isEnabled()
    dialog.tbl.item(0, 0).setCheckState(Qt.Checked)
    assert dialog.select_all_check.checkState() == Qt.PartiallyChecked
    dialog.kw_edit.setText("no results")
    assert not button.isEnabled()
    assert not dialog.select_all_check.isEnabled()
    dialog.kw_edit.clear()
    selected_ids = {items[0][0], items[1][0]}
    for index, row in enumerate(dialog._rows):
        if row["id"] in selected_ids:
            dialog.tbl.item(index, 0).setCheckState(Qt.Checked)
    assert button.text() == "删除所选（2）"
    decisions = iter((False, True))

    def confirm(_parent, title, summary, details="", execute_text="确认执行", **kwargs):
        assert "永久删除" in title
        assert "永久删除" in execute_text
        assert all(f"#{did}  " in details for did in selected_ids)
        assert f"#{items[2][0]}  " not in details
        return next(decisions)

    monkeypatch.setattr(workflow_actions, "confirm_action", confirm)
    button.click()
    for item in items:
        assert_present(db, item)
    button.click()
    pump_until(lambda: dialog._delete_worker is None and dialog.tbl.rowCount() == 1, app=app)
    assert all(db.get_drawing(did) is None for did in selected_ids)
    assert all(original.is_file() for _, _, original in items)
    assert_present(db, items[2])
    dialog.close()


def test_clears_only_current_library_rejected_and_all_owned_copies(library):
    db, lib, service, add = library
    rejected = add()
    pending = add("pending", "pending_review")
    void = add("void", "void")
    other_lib = db.create_library("OTHER", "其他图库", "other")
    other = add("other", library_id=other_lib)
    result = service.clear_all(lib)
    assert result["deleted_records"] == 1 and result["deleted_files"] == 4
    assert result["pending_files"] == 0 and not result["skipped"]
    assert db.get_drawing(rejected[0]) is None
    assert all(not p.exists() for p in rejected[1])
    assert rejected[2].read_bytes() == b"ORIGINAL NEVER DELETE"
    for item in (pending, void, other):
        assert_present(db, item)
    with db.connect() as conn:
        audit = json.loads(conn.execute("SELECT value FROM system_state WHERE key LIKE 'rejected_cleanup:%'").fetchone()[0])
    assert audit["rows"][0]["id"] == rejected[0]
    assert audit["operator"] and audit["machine"]
    assert service.clear_all(lib)["deleted_records"] == 0


def test_old_task_cannot_recreate_removed_unit(library):
    db, lib, service, add = library
    did, paths, original = add()
    service.clear_all(lib)
    with pytest.raises(ValueError, match="已由用户清除"):
        db.add_drawing_record(library_id=lib, source_name="replay", source_file_path=str(original),
                              source_sha256=sha256_file(original), derived_file_path=str(paths[1]),
                              derived_sha256="", file_format="dwg", layout_or_page="Model",
                              drawing_no="GX-CLEAN", agent_run_id="unit-1", unit_id="unit-1")
    assert db.get_drawing(did) is None


def test_annotated_section_cache_is_removed_with_rejected_record(library):
    db,lib,service,add=library
    did,paths,original=add()
    section=paths[-1].with_name('annotated-section.png')
    Image.new('RGB',(100,60),'white').save(section)
    with db.connect() as conn:
        row=conn.execute('SELECT metadata_json FROM drawings WHERE id=?',(did,)).fetchone()
        meta=json.loads(row['metadata_json']);meta['recognition_evidence']={'section_preview':{'path':str(section)}}
        conn.execute('UPDATE drawings SET metadata_json=? WHERE id=?',(json.dumps(meta),did))
    result=service.clear_all(lib)
    assert result['deleted_records']==1 and result['deleted_files']==5
    assert not section.exists() and original.read_bytes()==b'ORIGINAL NEVER DELETE'


def test_clears_one_blocked_run_outputs_and_cache_without_touching_original(library):
    db, lib, service, add = library
    blocked = add("blocked", "review_blocked")
    pending = add("pending", "pending_review")
    cache = service.sandbox / "runs" / "blocked" / "_staging" / "dxf_cache" / "page.dxf"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"DERIVED DXF CACHE")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO review_history(drawing_id, action, old_status, new_status, reviewer, created_at) "
            "VALUES (?, 's2_block', 'reviewing', 'review_blocked', 'reviewer', '2026-11-12T00:00:00+00:00')",
            (blocked[0],),
        )

    result = service.clear_blocked_run(lib, "blocked")

    assert result["deleted_records"] == 1
    assert result["deleted_files"] == 5
    assert result["pending_files"] == 0 and not result["skipped"]
    assert db.get_drawing(blocked[0]) is None
    assert all(not path.exists() for path in blocked[1]) and not cache.exists()
    assert blocked[2].read_bytes() == b"ORIGINAL NEVER DELETE"
    assert_present(db, pending)
    with db.connect() as conn:
        archive = json.loads(conn.execute(
            "SELECT value FROM system_state WHERE key LIKE 'review_blocked_cleanup:%'"
        ).fetchone()[0])
        assert len(archive["history"]) == 1
        assert conn.execute(
            "SELECT 1 FROM system_state WHERE key LIKE 'removed_drawing_unit:%'"
        ).fetchone()
    with pytest.raises(ValueError, match="已由用户清除"):
        db.add_drawing_record(library_id=lib, source_name="replay", source_file_path=str(blocked[2]),
                              source_sha256=sha256_file(blocked[2]), derived_file_path=str(blocked[1][1]),
                              derived_sha256="", file_format="dwg", layout_or_page="Model",
                              drawing_no="GX-CLEAN", agent_run_id="blocked", unit_id="blocked")


def test_blocked_run_cleanup_refuses_mixed_status_run(library):
    db, lib, service, add = library
    blocked = add("blocked", "review_blocked")
    pending = add("pending", "pending_review")
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET agent_run_id='blocked' WHERE id=?", (pending[0],))
    with pytest.raises(ValueError, match="非审校阻断"):
        service.clear_blocked_run(lib, "blocked")
    assert_present(db, blocked)
    assert_present(db, pending)


def test_shared_preview_is_preserved_with_entire_item(library):
    db, lib, service, add = library
    rejected = add()
    pending = add("keep", "pending_review")
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET section_image_path=? WHERE id=?", (str(rejected[1][-1]), pending[0]))
    result = service.clear_all(lib)
    assert result["deleted_records"] == 0 and "共享" in result["skipped"][0]["reason"]
    assert_present(db, rejected)


def test_original_path_in_derivative_metadata_is_never_deleted(library):
    db, lib, service, add = library
    item = add()
    with db.connect() as conn:
        meta = json.loads(db.get_drawing(item[0])["metadata_json"])
        meta["original_run_derived_path"] = str(item[2])
        conn.execute("UPDATE drawings SET metadata_json=? WHERE id=?", (json.dumps(meta), item[0]))
    assert service.clear_all(lib)["deleted_records"] == 0
    assert_present(db, item)


def test_official_reference_is_never_cleared(library):
    db, lib, service, add = library
    item = add()
    target = service.official / "official.dwg"
    target.write_bytes(b"OFFICIAL")
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET official_file_path=? WHERE id=?", (str(target), item[0]))
    assert service.clear_all(lib)["deleted_records"] == 0
    assert target.read_bytes() == b"OFFICIAL"
    assert_present(db, item)


def test_mixed_group_skips_but_fully_rejected_group_clears(library):
    db, lib, service, add = library
    first = add("cad", "pending_review")
    second = add("pdf", "pending_review", fmt="pdf")
    ids = [first[0], second[0]]
    db.link_drawing_group(ids, expected_versions={i: db.get_drawing(i)["version"] for i in ids})
    db.update_drawing_review(first[0], new_drawing_no="GX-CLEAN", new_status="rejected", action="reject")
    assert service.clear_all(lib)["deleted_records"] == 0
    assert_present(db, first)
    assert_present(db, second)
    db.update_drawing_review(second[0], new_drawing_no="GX-CLEAN", new_status="rejected", action="reject")
    assert service.clear_all(lib)["deleted_records"] == 2
    assert all(not p.exists() for p in first[1]+second[1])
    with db.connect() as conn:
        archive = json.loads(conn.execute("SELECT value FROM system_state WHERE key LIKE 'rejected_cleanup:%'").fetchone()[0])
    assert len(archive["history"]) >= 4  # 关联与驳回历史均保留。


def test_second_file_is_locked_rolls_back_files_and_records(library, monkeypatch):
    db, lib, service, add = library
    item = add()
    real_move = admission.move_no_replace
    calls = 0

    def fail_second(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("file locked")
        return real_move(src, dst)

    monkeypatch.setattr(admission, "move_no_replace", fail_second)
    result = service.clear_all(lib)
    assert result["deleted_records"] == 0 and result["skipped"]
    assert_present(db, item)


def test_commit_failure_restores_everything(library, monkeypatch):
    db, lib, service, add = library
    item = add()
    connect = sqlite3.connect
    failed = False

    class CommitFailure(sqlite3.Connection):
        def commit(self):
            nonlocal failed
            if self.in_transaction and not failed and self.execute(
                "SELECT 1 FROM system_state WHERE key LIKE 'rejected_cleanup:%'").fetchone():
                failed = True
                raise sqlite3.OperationalError("cleanup COMMIT failed")
            return super().commit()

    monkeypatch.setattr(database.sqlite3, "connect", lambda *a, **k: connect(*a, factory=CommitFailure, **k))
    result = service.clear_all(lib)
    assert failed and result["deleted_records"] == 0 and result["skipped"]
    assert_present(db, item)
    with db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM system_state WHERE key LIKE 'removed_drawing_unit:%'").fetchone()


def test_purge_failure_is_retried_without_restoring_deleted_records(library, monkeypatch):
    db, lib, service, add = library
    item = add()

    def locked(path):
        raise PermissionError("antivirus locked quarantine")

    real = service._unlink_quarantined
    monkeypatch.setattr(service, "_unlink_quarantined", locked)
    result = service.clear_all(lib)
    assert result["deleted_records"] == 1 and result["pending_files"] == 4
    assert db.get_drawing(item[0]) is None
    assert all(not p.exists() for p in item[1])
    monkeypatch.setattr(service, "_unlink_quarantined", real)
    assert service.recover() == 0
    assert not list(service.root.glob("*/files/*"))


@pytest.mark.parametrize("checkpoint", ["after_move", "after_commit", "after_unlink"])
def test_process_interruption_recovers_on_application_start(library, checkpoint, isolated_workspace):
    db, lib, service, add = library
    item = add()
    script = r'''
import os,sys
from pathlib import Path
from core.database import DatabaseManager
from core.rejected_cleanup import RejectedCleanupService
from core import admission
db=DatabaseManager(sys.argv[1]); base=Path(sys.argv[2]); mode=sys.argv[4]
service=RejectedCleanupService(db,base,base/'PendingReview',base/'OfficialLibrary')
real_move=admission.move_no_replace
def move(src,dst):
 real_move(src,dst)
 if mode=='after_move':os._exit(74)
admission.move_no_replace=move
real_commit=service._commit
def commit(plan, **kwargs):
 real_commit(plan, **kwargs)
 if mode=='after_commit':os._exit(74)
service._commit=commit
real_unlink=service._unlink_quarantined
def unlink(path):
 real_unlink(path)
 if mode=='after_unlink':os._exit(74)
service._unlink_quarantined=unlink
service.clear_all(int(sys.argv[3]))
'''
    child = subprocess.run([sys.executable, "-B", "-c", script, str(db.db_path), str(service.sandbox),
                            str(lib), checkpoint], cwd=REPO, capture_output=True, timeout=20)
    assert child.returncode == 74, child.stderr.decode(errors="replace")
    from apps.desktop.context import AppContext
    AppContext(project_root=isolated_workspace, db_path=db.db_path, sandbox_dir=service.sandbox)
    if checkpoint == "after_move":
        assert_present(db, item)
    else:
        assert db.get_drawing(item[0]) is None
        assert all(not p.exists() for p in item[1])
        assert not list(service.root.glob("*/files/*"))
    assert item[2].read_bytes() == b"ORIGINAL NEVER DELETE"
    assert service.recover() == 0


def test_running_task_blocks_cleanup(library):
    from core.task_manager import TaskManager
    db, lib, service, add = library
    item = add()
    manager = TaskManager(db)
    task = manager.create_task("处理中", "split", library_id=lib)
    manager.start_task(task)
    with pytest.raises(ValueError, match="处理任务运行"):
        service.clear_all(lib)
    assert_present(db, item)


def test_unmanaged_path_is_preserved(library, tmp_path):
    db, lib, service, add = library
    item = add()
    unrelated = tmp_path / "unmanaged.dwg"
    unrelated.write_bytes(b"UNRELATED")
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET organized_path=? WHERE id=?", (str(unrelated), item[0]))
    assert service.clear_all(lib)["deleted_records"] == 0
    assert unrelated.read_bytes() == b"UNRELATED"
    assert_present(db, item)


def test_new_shared_reference_after_quarantine_causes_rollback(library, monkeypatch):
    db, lib, service, add = library
    rejected = add()
    pending = add("pending", "pending_review")
    real_commit = service._commit

    def linked_during_cleanup(plan, **kwargs):
        with db.connect() as conn:
            conn.execute("UPDATE drawings SET section_image_path=? WHERE id=?",
                         (str(rejected[1][-1]), pending[0]))
        real_commit(plan, **kwargs)

    monkeypatch.setattr(service, "_commit", linked_during_cleanup)
    assert service.clear_all(lib)["deleted_records"] == 0
    assert_present(db, rejected)


def test_manifest_change_after_quarantine_invalidates_cached_paths(library, monkeypatch):
    db, lib, service, add = library
    item = add()
    manifest = service.sandbox / "runs" / "unit-1" / "recognition_results.json"
    real_commit = service._commit

    def update_manifest(plan, **kwargs):
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        payload["units"].append({"unit_id": "other", "thumbnail_path": str(item[1][-1])})
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        real_commit(plan, **kwargs)

    monkeypatch.setattr(service, "_commit", update_manifest)
    result = service.clear_all(lib)
    assert not result["deleted_records"] and result["skipped"]
    assert_present(db, item)


def test_no_rejected_rows_button_can_retry_pending_file_deletion(library, monkeypatch):
    from apps.desktop.views.rejected_cleanup import confirm_clear_rejected
    db, lib, service, add = library
    item = add()
    real = service._unlink_quarantined

    def locked(path):
        raise PermissionError("locked")

    monkeypatch.setattr(service, "_unlink_quarantined", locked)
    assert service.clear_all(lib)["pending_files"] == 4
    monkeypatch.setattr(service, "_unlink_quarantined", real)
    # 按钮入口已改为“作废留档”，物理删除只允许通过显式的作废记录清理；
    # clear_all 已把该驳回记录删除，故这里不再有待作废行。
    message = confirm_clear_rejected(type("Ctx", (), {
        "rejected_cleanup": service, "active_library_id": lib,
    })(), None)
    assert "没有已驳回图纸" in message
    # 锁释放后由显式恢复入口重试隔离文件清理（原“按钮重试pending删除”语义）。
    service.recover()
    assert not list(service.root.glob("*/files/*"))
    assert db.get_drawing(item[0]) is None


def test_import_page_has_no_batch_void_shortcut(library, isolated_workspace):
    from PySide6.QtWidgets import QPushButton
    from apps.desktop.main import create_application
    db, lib, service, add = library
    item = add(status="rejected")
    app, win, ctx = create_application(project_root=isolated_workspace, db_path=db.db_path,
                                       sandbox_dir=service.sandbox, skip_first_run_dialog=True,
                                       argv=["cleanup-gui"])
    try:
        win.show()
        page = win.import_page
        page._current_run_id = "unit-1"
        win.navigate_to("import")
        app.processEvents()
        assert page.results_tree.topLevelItemCount() == 1
        assert all(button.text() != "作废本批已驳回" for button in page.findChildren(QPushButton))
        assert db.get_drawing(item[0])["review_status"] == "rejected"
        assert_present(db, item)
    finally:
        win.close()
        app.processEvents()


@pytest.mark.parametrize("status", ["pending_review", "auto_confirmed", "review_blocked", "rejected", "void"])
def test_selected_cleanup_removes_only_explicit_unapproved_records(library, status):
    db, lib, service, add = library
    item = add("selected", status)
    untouched = add("untouched", "auto_confirmed")
    result = service.clear_selected(lib, [item[0]])
    assert result['deleted_records'] == 1
    assert result['deleted_files'] == 4
    assert db.get_drawing(item[0]) is None
    assert all(not path.exists() for path in item[1])
    assert item[2].read_bytes() == b'ORIGINAL NEVER DELETE'
    assert_present(db, untouched)


def test_selected_cleanup_preserves_approved_and_partial_groups(library):
    db, lib, service, add = library
    a, b = add('a','pending_review'), add('b','pending_review',fmt='pdf')
    db.link_drawing_group([a[0], b[0]], expected_versions={i:db.get_drawing(i)['version'] for i in (a[0],b[0])})
    assert service.clear_selected(lib,[a[0]])['deleted_records'] == 0
    assert_present(db,a); assert_present(db,b)
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET admission_status='approved' WHERE id=?",(a[0],))
    assert service.clear_selected(lib,[a[0],b[0]])['deleted_records'] == 0
    assert_present(db,a); assert_present(db,b)


def test_selected_cleanup_failed_commit_restores_files(library, monkeypatch):
    db,lib,service,add=library
    item=add('selected','auto_confirmed')
    def fail(plan, **_kwargs): raise OSError('injected failure')
    monkeypatch.setattr(service,'_commit',fail)
    assert service.clear_selected(lib,[item[0]])['deleted_records']==0
    assert_present(db,item)


def test_promotion_continues_after_group_failure(library, monkeypatch):
    db,lib,service,add=library
    first=add('first','auto_confirmed'); second=add('second','auto_confirmed')
    calls=[]
    def approve(did, **kwargs):
        calls.append(did)
        assert kwargs['expected_group_versions']=={did:db.get_drawing(did)['version']}
        if did==first[0]:raise ValueError('Excel occupied')
    monkeypatch.setattr(db,'approve_drawing_admission',approve)
    failures=[]
    result=db.promote_auto_confirmed(lib,official_library_dir=service.official,
        pending_review_dir=service.pending,failures=failures)
    assert result==[second[0]] and calls==[first[0],second[0]]
    assert len(failures)==1 and 'Excel occupied' in failures[0]



def test_review_select_all_cancel_delete_and_refresh(library, isolated_workspace, monkeypatch):
    from PySide6.QtCore import Qt
    from apps.desktop.views import workflow_actions
    from apps.desktop.main import create_application
    db,lib,service,add=library
    item=add('select-ui','auto_confirmed')
    app,win,ctx=create_application(project_root=isolated_workspace,db_path=db.db_path,
        sandbox_dir=service.sandbox,skip_first_run_dialog=True,argv=['selected-cleanup'])
    try:
        page=win.review_page
        page.refresh()
        # 等异步列表与字段加载完成，避免刷新回调覆盖勾选状态。
        assert pump_until(lambda: page.drawings_table.rowCount() >= 1, app=app)
        assert wait_review_ready(page, app=app)
        page.select_all_btn.click()
        assert page.drawings_table.item(0,0).checkState()==Qt.Checked
        page.select_all_btn.click()
        assert page.drawings_table.item(0,0).checkState()==Qt.Unchecked
        assert wait_review_ready(page, app=app)
        page.select_all_btn.click()
        decisions = iter((False, True))
        monkeypatch.setattr(workflow_actions, "confirm_action",
                            lambda *a, **k: next(decisions))
        page.delete_selected_btn.click()
        assert_present(db,item)
        # 取消后重新勾选并等待页面就绪，避免异步刷新清空勾选导致确认点击被忽略。
        assert wait_review_ready(page, app=app)
        if page._checked_drawing_ids() != [item[0]]:
            page.select_all_btn.click()
        assert page._checked_drawing_ids()
        page.delete_selected_btn.click()
        # 删除已改为后台执行：按钮应立即禁用。处理中状态（进度条/处理标志）
        # 对小样本可能瞬间结束，故只断言同步生效的按钮状态与最终清理结果。
        assert not page.delete_selected_btn.isEnabled()
        assert page.wait_for_cleanup(30000)
        assert pump_until(lambda: (db.get_drawing(item[0]) or {}).get("void_status") == "void", app=app)
        app.processEvents()
        assert page.is_processing() is False
        assert page.progress_bar.isHidden()
        # 作废留档：记录与文件保留，仅退出默认待审核列表；物理删除走作废记录独立入口。
        row = db.get_drawing(item[0])
        assert row and row["review_status"] == "void" and row["void_status"] == "void"
        assert all(p.exists() for p in item[1])
        assert pump_until(lambda: not page._drawings_cache, app=app)
        page.refresh()
        assert pump_until(lambda: not page._drawings_cache, app=app)
        assert item[2].exists()
    finally:
        win.close();app.processEvents()


def test_cleanup_hashes_each_file_at_prepare_and_purge_only(library, monkeypatch):
    """准备阶段与永久删除前各算一次；移动/回滚阶段用 stat 校验。"""
    from core import rejected_cleanup
    db, lib, service, add = library
    add()
    calls = []
    real_hash = rejected_cleanup.sha256_file

    def counted(path):
        calls.append(str(path))
        return real_hash(path)

    monkeypatch.setattr(rejected_cleanup, "sha256_file", counted)
    result = service.clear_all(lib)
    assert result["deleted_records"] == 1 and result["deleted_files"] == 4
    assert result["pending_files"] == 0 and not result["skipped"]
    # 4 份文件 × (准备阶段 1 次 + 永久删除前强制校验 1 次)；移动后不再重算。
    assert len(calls) == 8, f"每份派生文件应在准备与清除前各算一次，实际 {len(calls)} 次"

    plans = list(service.root.glob("*/operation.json"))
    assert len(plans) == 1
    plan = json.loads(plans[0].read_text(encoding="utf-8"))
    assert all("size" in f and "mtime_ns" in f for f in plan["files"])


def test_purge_rejects_tampered_file_even_with_identical_stat(library):
    """即使大小和 mtime_ns 被伪装成一致，也必须回退哈希发现内容改动。"""
    db, lib, service, add = library
    did, paths, original = add()
    quarantined = service.root / ("b" * 32) / "files" / "0000.dwg"
    quarantined.parent.mkdir(parents=True)
    quarantined.write_bytes(b"DERIVED DRAWING")
    st = quarantined.stat()
    plan = {"id": "b" * 32, "database": str(db.db_path.resolve()),
            "sandbox": str(service.sandbox), "state": "prepared",
            "files": [{"src": str(paths[2]), "dst": str(quarantined),
                       "sha256": sha256_file(quarantined),
                       "size": st.st_size, "mtime_ns": st.st_mtime_ns}]}
    service._write(plan)
    quarantined.write_bytes(b"XXXXXXX DRAWING")
    os.utime(quarantined, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert quarantined.stat().st_size == st.st_size
    assert quarantined.stat().st_mtime_ns == st.st_mtime_ns
    assert service._purge(plan) == 1
    assert quarantined.exists()
    assert plan["state"] == "awaiting_purge"


def test_matches_snapshot_accepts_legacy_plan_without_stat_fields(library):
    """历史 operation.json 没有 size/mtime_ns 时仍按原哈希校验，不误杀。"""
    db, lib, service, add = library
    did, paths, original = add()
    target = paths[2]
    assert service._matches_snapshot({"sha256": sha256_file(target)}, target) is True
    assert service._matches_snapshot({"sha256": "0" * 64}, target) is False


def test_protection_snapshot_built_once_for_all_groups(library, monkeypatch):
    """全选清理 N 组时，全表与历史索引快照只准备一次。"""
    db, lib, service, add = library
    groups = [add("grp-a"), add("grp-b"), add("grp-c")]
    calls = []
    real_snapshot = service._protection_snapshot

    def counted(conn):
        calls.append(1)
        return real_snapshot(conn)

    monkeypatch.setattr(service, "_protection_snapshot", counted)
    result = service.clear_all(lib)
    assert result["deleted_records"] == 3 and result["deleted_files"] == 12
    assert result["pending_files"] == 0 and not result["skipped"]
    assert len(calls) == 1
    for did, paths, original in groups:
        assert db.get_drawing(did) is None
        assert all(not p.exists() for p in paths)
        assert original.read_bytes() == b"ORIGINAL NEVER DELETE"


def test_snapshot_keeps_shared_file_protection_across_groups(library):
    """共享文件被其他图组引用时，新快照口径仍必须整组保留。"""
    db, lib, service, add = library
    a = add("shared-a")
    b = add("shared-b")
    with db.connect() as conn:
        meta = json.loads(conn.execute("SELECT metadata_json FROM drawings WHERE id=?", (b[0],)).fetchone()[0])
        meta["original_run_derived_path"] = str(a[1][1])
        conn.execute("UPDATE drawings SET metadata_json=? WHERE id=?", (json.dumps(meta), b[0]))
    result = service.clear_all(lib)
    assert result["deleted_records"] == 0 and result["deleted_files"] == 0
    assert len(result["skipped"]) == 2
    for did, paths, original in (a, b):
        assert db.get_drawing(did)
        assert all(p.exists() for p in paths)
        assert original.read_bytes() == b"ORIGINAL NEVER DELETE"


def test_thumbnail_icon_is_cached_until_image_changes(library, isolated_workspace, monkeypatch):
    from PIL import Image as PILImage
    from apps.desktop.main import create_application
    from apps.desktop.views import review_page as rp
    db, lib, service, add = library
    item = add("thumb-cache", "auto_confirmed")
    app, win, ctx = create_application(project_root=isolated_workspace, db_path=db.db_path,
                                       sandbox_dir=service.sandbox, skip_first_run_dialog=True,
                                       argv=["thumb-cache"])
    try:
        page = win.review_page
        decoded = []
        real_icon = rp.QIcon

        class CountingIcon(real_icon):
            def __init__(self, *args, **kwargs):
                decoded.append(str(args[0]) if args else "")
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(rp, "QIcon", CountingIcon)
        page._thumb_cache.clear()  # create_application 初始 refresh 已预热缓存
        page.refresh()
        assert page.drawings_table.rowCount() == 1, [r.get("drawing_no") for r in page._drawings_cache]
        assert Path(page._drawings_cache[0]["section_image_path"]).is_file()
        first = len(decoded)
        assert first >= 1
        page.refresh()
        assert len(decoded) == first, "重复 refresh 不应重新解码同一张缩略图"
        PILImage.new("RGB", (100, 80), "red").save(item[1][-1])
        page.refresh()
        assert len(decoded) == first + 1, "缩略图变化后必须重新解码"
    finally:
        win.close(); app.processEvents()


def test_clear_all_reports_determinate_progress(library):
    db, lib, service, add = library
    add("prog-a")
    add("prog-b")
    seen = []
    result = service.clear_all(lib, progress_cb=lambda pct, text: seen.append((int(pct), str(text))))
    assert result["deleted_records"] == 2 and not result["skipped"]
    assert seen and seen[-1] == (100, "清理完成")
    assert [pct for pct, _ in seen] == sorted(pct for pct, _ in seen)
    assert any("已隔离" in text for _, text in seen)


def test_progress_callback_failure_does_not_abort_cleanup(library):
    db, lib, service, add = library
    item = add("prog-raise")

    def broken_cb(pct, text):
        raise RuntimeError("界面回调异常")

    result = service.clear_all(lib, progress_cb=broken_cb)
    assert result["deleted_records"] == 1 and result["deleted_files"] == 4
    assert db.get_drawing(item[0]) is None


def test_select_all_updates_actions_only_once(library, isolated_workspace, monkeypatch):
    """N 行全选只刷新一次按钮状态，不触发 N 次全表 COUNT。"""
    from PySide6.QtCore import Qt
    from apps.desktop.main import create_application
    db, lib, service, add = library
    for i in range(5):
        add(f"bulk-{i}", "auto_confirmed")
    app, win, ctx = create_application(project_root=isolated_workspace, db_path=db.db_path,
                                       sandbox_dir=service.sandbox, skip_first_run_dialog=True,
                                       argv=["bulk-select"])
    try:
        page = win.review_page
        page.refresh()
        assert page.drawings_table.rowCount() == 5
        calls = []
        real = page._update_selection_actions

        def counted():
            calls.append(1)
            return real()

        monkeypatch.setattr(page, "_update_selection_actions", counted)
        page.select_all_btn.click()
        assert len(calls) == 1, f"全选 5 行只应刷新一次，实际 {len(calls)} 次"
        assert all(page.drawings_table.item(r, 0).checkState() == Qt.Checked
                   for r in range(5))
        page.select_all_btn.click()
        assert len(calls) == 2
        assert all(page.drawings_table.item(r, 0).checkState() == Qt.Unchecked
                   for r in range(5))
    finally:
        win.close(); app.processEvents()
