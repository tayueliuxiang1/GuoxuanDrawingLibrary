"""Workbench wiring in a temporary project; never use real CAD, Excel or a real DB."""
import json
import os
import time
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtCore import SIGNAL, Qt
from PySide6.QtGui import QColor, QFontDatabase, QImage, QPainter, QPen
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from apps.desktop.main import create_application
from core.hashing import sha256_file
from modules.ledger_admission import HEADERS


def idle(app, win, *, ready=None):
    deadline = time.monotonic()+20
    while time.monotonic() < deadline:
        time.sleep(0.01)
        app.processEvents()
        query, review = win.query_page, win.review_page
        readers = (query._query_reads, query._preview_reads, query._thumb_reads, review._selection_reads,
                   review._prefetch_reads, review.business_panel._reader)
        workers = (review.business_panel._save_worker,)
        if (not any(reader.busy for reader in readers)
                and not review.business_panel.busy
                and not any(worker and worker.isRunning() for worker in workers)):
            if ready is None or ready():
                return
    raise AssertionError('Background work or requested UI state did not finish')


@pytest.fixture(autouse=True)
def _auto_confirm_modal(monkeypatch):
    """无人值守自动化：红灯门禁等二次确认框一律自动确认，避免异步回调弹出模态框阻塞整包。"""
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, 'warning', lambda *args, **kwargs: QMessageBox.StandardButton.Yes)


@pytest.fixture
def workbench(isolated_workspace, monkeypatch):
    import sys
    slot_errors=[]
    monkeypatch.setattr(sys,'excepthook',lambda kind,error,tb:slot_errors.append(str(error)))
    app = QApplication.instance() or QApplication([])
    font = Path('C:/Windows/Fonts/msyh.ttc')
    if font.is_file():
        QFontDatabase.addApplicationFont(str(font))
    app, win, ctx = create_application(project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db",
        skip_first_run_dialog=True, argv=['workbench-isolated-check'])
    win.resize(1920, 1080)
    win.show()
    idle(app, win)
    yield app, win, ctx
    idle(app, win)
    win.close()
    app.processEvents()
    assert not slot_errors, slot_errors


def drawing(ctx, *, approved=False, run_id=''):
    source = ctx.original_dir/'synthetic-source.pdf'
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b'%PDF-1.4\n% synthetic UI fixture\n%%EOF')
    directory = ctx.official_library_dir if approved else ctx.pending_review_dir/'ui-fixture'
    directory.mkdir(parents=True, exist_ok=True)
    derived = directory/'XL-DT2128-002.pdf'
    derived.write_bytes(source.read_bytes())
    preview = directory/'synthetic-preview.png'
    image = QImage(1000, 800, QImage.Format_RGB32)
    image.fill(QColor('white'))
    painter = QPainter(image)
    painter.setPen(QPen(QColor('#172033'), 4))
    painter.drawRect(340, 160, 280, 400)
    painter.drawRect(370, 190, 220, 340)
    painter.drawText(400, 130, '14 ±0.1 mm')
    painter.drawText(150, 380, '20 ±0.1 mm')
    painter.end()
    assert image.save(str(preview))
    meta = dict(recognition_evidence=dict(extracted_material='6063-T6', preview_sha256=sha256_file(preview)))
    return ctx.db.add_drawing_record(library_id=ctx.active_library_id, source_name='UI synthetic',
        source_file_path=str(source), source_sha256=sha256_file(source), derived_file_path=str(derived),
        derived_sha256=sha256_file(derived), file_format='pdf', layout_or_page='PDF:P1',
        drawing_no='XL-DT2128-002', drawing_title='矩形管', section_image_path=str(preview),
        review_status='confirmed' if approved else 'auto_confirmed',
        admission_status='approved' if approved else 'pending_review',
        agent_run_id=run_id,
        official_file_path=str(derived) if approved else '', staging_file_path='' if approved else str(derived),
        metadata_json=json.dumps(meta, ensure_ascii=False))


def test_navigation_empty_gates_and_button_connections(workbench):
    app, win, ctx = workbench
    assert set(('dashboard','query','review','import','settings')) <= set(win._nav_buttons)
    for key in ('dashboard','query','review','import','settings'):
        win._nav_buttons[key].click()
        idle(app, win)
        assert win.stack.currentWidget() is win._pages[key]
    query, review, importing = win.query_page, win.review_page, win.import_page
    assert not hasattr(query,'business_panel')
    assert not hasattr(query,'workbench_splitter')
    assert review.splitter.count() == 3
    assert not hasattr(importing,'import_splitter')
    win.navigate_to('logs')
    assert win.stack.currentWidget() is win.settings_page
    assert query._selected_entry is None  # The restored query retains its previous empty-state behavior.
    assert not review.confirm_btn.isEnabled()
    assert not importing.start_process_btn.isEnabled()
    for action in review.more_btn.menu().actions():
        if not action.isSeparator():assert action.receivers(SIGNAL('triggered(bool)'))>0, action.text()
    for page in (query, review, importing):
        win.stack.setCurrentWidget(page)
        app.processEvents()
        for button in page.findChildren(QPushButton):
            if button.isVisible() and button.text():
                assert (button.receivers(SIGNAL('clicked(bool)')) +
                        (button.receivers(SIGNAL('toggled(bool)')) if button.isCheckable() else 0)) > 0, button.text()


def test_void_dialog_review_opens_one_row(workbench):
    app, win, ctx = workbench
    selected = drawing(ctx)
    other = drawing(ctx)
    with ctx.db.connect() as conn:
        conn.execute("UPDATE drawings SET review_status='void',admission_status='void',void_status='void' "
                     "WHERE id IN (?, ?)", (selected, other))
    dialog = win.query_page.build_void_records_dialog()
    assert dialog.tbl.rowCount() == 2
    row_index = next(i for i, row in enumerate(dialog._rows) if row['id'] == selected)
    buttons = dialog.tbl.cellWidget(row_index, 7).findChildren(QPushButton)
    assert dialog.tbl.item(row_index, 0).checkState() == Qt.Unchecked
    assert not dialog.delete_selected_btn.isEnabled()
    next(button for button in buttons if button.text() == '去审核').click()
    idle(app, win)
    assert [row['id'] for row in win.review_page._drawings_cache] == [selected]
    assert win.review_page.clear_scope_action.isVisible()
    win.review_page.clear_scope_action.trigger()
    assert not win.review_page.clear_scope_action.isVisible()
    assert win.review_page.status_filter.currentData() == 'pending_queue'


def test_full_review_form_saves_all_draft_fields(workbench):
    app, win, ctx = workbench
    did = drawing(ctx)
    win.navigate_to('review')
    idle(app, win, ready=lambda: win.review_page.business_panel.ready)
    review = win.review_page
    panel = review.business_panel
    assert panel.key[1] == did
    win.refresh_pending_badge()
    assert win.pending_badge.text() == '待审核 1'
    panel.edits[5].setText('14')
    panel.edits[6].setText('20')
    panel.edits[11].setText('A区-03')
    panel.edits[14].setText('人工备注')
    review.save_information_btn.click()
    idle(app, win, ready=lambda: panel.ready)
    row = ctx.db.get_drawing(did)
    fields = json.loads(row['metadata_json'])['ledger_draft_fields']
    assert fields[HEADERS[5]] == 14 and fields[HEADERS[6]] == 20
    assert fields[HEADERS[11]] == 'A区-03'
    assert fields[HEADERS[14]] == '人工备注'
    assert row['admission_status'] == 'pending_review'


def test_pending_select_all_and_bulk_void_exclude_official_drawings(workbench, monkeypatch):
    app, win, ctx = workbench
    pending = drawing(ctx)
    approved = drawing(ctx, approved=True)
    review = win.review_page
    win.navigate_to('review')
    # 「有效图纸」同时包含待审与已入库记录，用于验证批量作废不会误选已入库图纸。
    review.status_filter.setCurrentIndex(review.status_filter.findData('void_valid'))
    idle(app, win, ready=lambda: len(review._drawings_cache) == 2)
    review.select_all_btn.click()
    assert review._checked_drawing_ids() == [pending]
    assert review.delete_selected_btn.isEnabled()
    approved_row = next(i for i, row in enumerate(review._drawings_cache) if row['id'] == approved)
    review.drawings_table.item(approved_row, 0).setCheckState(Qt.Checked)
    assert not review.delete_selected_btn.isEnabled()
    monkeypatch.setattr(review, '_start_cleanup_async', lambda *_: pytest.fail('bulk void started'))
    review.delete_selected_pending()
    assert ctx.db.get_drawing(approved)['admission_status'] == 'approved'


def test_approval_actions_are_unique_and_global_search_clears_filters(workbench):
    app, win, ctx = workbench
    pending = drawing(ctx)
    approved = drawing(ctx, approved=True)
    win.navigate_to('review')
    review = win.review_page
    idle(app, win, ready=lambda: review.business_panel.ready and review._current_drawing_id == pending)
    review.void_status_combo.setCurrentIndex(review.void_status_combo.findData('void'))
    assert review.confirm_btn.text() == '确认入库'
    assert not review.confirm_btn.isEnabled()
    assert review.void_btn.isEnabled()
    assert review.save_information_btn.isVisible()

    review.status_filter.setCurrentIndex(review.status_filter.findData('approved'))
    idle(app, win, ready=lambda: review._current_drawing_id == approved and not review._selection_loading)
    assert review.confirm_btn.text() == '保存并同步 Excel'
    assert review.save_information_btn.isHidden()

    query = win.query_page
    win._handle_view_ledger_query()
    assert query.batch_banner.isVisible()
    query.status_filter.setCurrentIndex(query.status_filter.findData('duplicate_no'))
    query.material_filter.addItem('Temporary test filter', 'fixture')
    query.material_filter.setCurrentIndex(query.material_filter.findData('fixture'))
    win.global_search_edit.setText('XL-DT2128-002')
    win.global_search_edit.returnPressed.emit()
    idle(app, win)
    assert all(widget.currentData() == 'all' for widget in
               (query.status_filter, query.material_filter))
    assert query._query_request()['source'] == 'all'
    assert query.batch_banner.isHidden()
    assert query.search_edit.text() == 'XL-DT2128-002'

    win.navigate_to('dashboard')
    home = win.dashboard_page
    home.search_edit.setText(' 矩形管 ')
    QTest.keyClick(home.search_edit, Qt.Key_Return)
    idle(app, win)
    assert win.stack.currentWidget() is query
    assert query.search_edit.text() == '矩形管'
    assert query.result_table.item(0, 0).text() == 'XL-DT2128-002'

    win.navigate_to('dashboard')
    home.search_edit.clear()
    home.search_btn.click()
    idle(app, win)
    assert win.stack.currentWidget() is query
    assert query.search_edit.text() == ''
    assert query.result_table.rowCount() == 1
    assert win._nav_buttons['import'].text() == '图纸导入'


def test_import_batch_official_results_button_requires_approved_record(workbench):
    app, win, ctx = workbench
    run_id = 'fixture-button-gate'
    drawing(ctx, run_id=run_id)
    win.navigate_to('import')
    importing = win.import_page
    importing._current_run_id = run_id
    importing._refresh_results_tree()
    assert not importing.view_completed_btn.isEnabled()
    assert importing.goto_review_btn.isEnabled()
    drawing(ctx, approved=True, run_id=run_id)
    importing._refresh_results_tree()
    assert importing.view_completed_btn.isEnabled()


def test_confirm_persists_full_form_before_admission_callback(workbench, monkeypatch):
    app, win, ctx = workbench
    did = drawing(ctx)
    win.navigate_to('review')
    idle(app, win, ready=lambda: win.review_page.business_panel.ready)
    from apps.desktop.views import workflow_actions
    monkeypatch.setattr(workflow_actions, 'ledger_reason', lambda _ctx: '')
    calls = []
    def admission(drawing_id, **kwargs):
        fields = json.loads(ctx.db.get_drawing(drawing_id)['metadata_json'])['ledger_draft_fields']
        calls.append((drawing_id, fields[HEADERS[5]], kwargs['expected_version']))
    monkeypatch.setattr(ctx.db, 'approve_drawing_admission', admission)
    review = win.review_page
    review.business_panel.edits[5].setText('14')
    review._business_ready(True)
    assert review.confirm_btn.isEnabled()
    review.confirm_btn.click()
    idle(app, win)
    assert len(calls) == 1 and calls[0][0:2] == (did, 14)
    assert calls[0][2] == ctx.db.get_drawing(did)['version']


def test_old_query_keeps_preview_and_review_entry(workbench, monkeypatch):
    app,win,ctx=workbench
    did=drawing(ctx,approved=True)
    win.navigate_to('query')
    idle(app,win)
    query=win.query_page
    assert query._selected_entry is not None
    assert query._current_preview_img_path
    assert not hasattr(query,'preview_canvas')
    routed=[]
    query.on_goto_review=lambda drawing_id:routed.append(drawing_id)
    query.goto_review_btn.click()
    assert routed==[did]


def test_review_preview_toolbar_keeps_fit_wheel_and_drag(workbench):
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QGraphicsView

    app, win, ctx = workbench
    drawing(ctx)
    win.navigate_to('review')
    page = win.review_page
    canvas = page.canvas
    idle(app, win, ready=canvas.has_valid_preview)

    buttons = {button.text(): button for button in canvas.parentWidget().findChildren(QPushButton)}
    assert buttons.keys() == {
        '适应窗口', '框选截面图', '识别截面宽高', '还原自动截面', '打开拆分图纸', '定位源文件',
    }
    assert canvas.dragMode() == QGraphicsView.ScrollHandDrag
    fitted = canvas.transform().m11()
    viewport = canvas.viewport()
    center = viewport.rect().center()
    event = QWheelEvent(QPointF(center), QPointF(viewport.mapToGlobal(center)), QPoint(), QPoint(0, 120),
                        Qt.NoButton, Qt.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(viewport, event)
    assert canvas.transform().m11() > fitted
    buttons['适应窗口'].click()
    assert canvas.transform().m11() == pytest.approx(fitted)


def test_review_alt_navigation_yields_and_discards_inflight_results(workbench):
    from threading import Event
    from PySide6.QtGui import QInputMethodEvent
    from PySide6.QtWidgets import QDialog, QMenu

    app, win, ctx = workbench
    drawing(ctx)
    drawing(ctx)
    win.navigate_to('review')
    page = win.review_page
    idle(app, win, ready=lambda: page.business_panel.ready)
    page.drawings_table.selectRow(0)
    idle(app, win, ready=lambda: page.business_panel.ready)

    def press(key, widget):
        QTest.keyClick(widget, key, Qt.AltModifier)
        app.processEvents()

    first = page._current_drawing_id
    win.activateWindow()
    page.drawing_search_edit.setFocus()
    app.processEvents()
    assert QApplication.focusWidget() is page.drawing_search_edit
    press(Qt.Key_W, page.drawing_search_edit)
    assert page._current_drawing_id == first
    draft = page.business_panel.edits[11]
    draft.setText('切图前草稿')
    page.canvas.setFocus()
    app.processEvents()
    focus = QApplication.focusWidget()
    assert focus in (page.canvas, page.canvas.viewport())

    QApplication.sendEvent(focus, QInputMethodEvent('pin', []))
    press(Qt.Key_W, focus)
    assert page._current_drawing_id == first
    QApplication.sendEvent(focus, QInputMethodEvent('', []))

    menu = QMenu(page)
    menu.addAction('测试菜单')
    menu.popup(page.mapToGlobal(page.rect().topLeft()))
    try:
        app.processEvents()
        assert QApplication.activePopupWidget() is menu
        press(Qt.Key_W, focus)
        assert page._current_drawing_id == first
    finally:
        menu.close()

    page.status_filter.showPopup()
    try:
        app.processEvents()
        assert page.status_filter.view().isVisible()
        press(Qt.Key_W, focus)
        assert page._current_drawing_id == first
    finally:
        page.status_filter.hidePopup()

    dialog = QDialog(page)
    dialog.setModal(True)
    dialog.show()
    try:
        app.processEvents()
        assert QApplication.activeModalWidget() is dialog
        press(Qt.Key_W, focus)
        assert page._current_drawing_id == first
    finally:
        dialog.close()

    win.activateWindow()
    focus.setFocus()
    app.processEvents()
    readers = (page._selection_reads, page._prefetch_reads, page._section_ocr)
    stale_results = []
    release = Event()
    for reader in readers:
        reader.completed.connect(
            lambda key, *_: stale_results.append(key) if key == 'old drawing' else None
        )
        reader.submit('old drawing', lambda: release.wait(5))
    generations = [reader._generation for reader in readers]
    try:
        press(Qt.Key_W, focus)
        assert page.drawings_table.currentRow() == 1
        assert page._current_drawing_id != first
        assert all(reader._generation > generation for reader, generation in zip(readers, generations))
    finally:
        release.set()
    idle(app, win, ready=lambda: page.business_panel.ready and not page._section_ocr.busy)
    assert stale_results == []

    focus.setFocus()
    press(Qt.Key_Q, focus)
    idle(app, win, ready=lambda: page.business_panel.ready)
    assert page._current_drawing_id == first
    assert draft.text() == '切图前草稿'


def test_switch_drawing_preserves_draft_without_applying_stale_versions(workbench):
    app, win, ctx = workbench
    did = drawing(ctx)
    win.navigate_to('review')
    idle(app, win, ready=lambda: win.review_page.business_panel.ready)
    panel = win.review_page.business_panel
    panel.edits[11].setText('本地未保存草稿')
    panel.capture_draft()
    with ctx.db.connect() as conn:
        conn.execute('UPDATE drawings SET version=version+1 WHERE id=?', (did,))
    win.review_page.refresh()
    idle(app, win, ready=lambda: panel.ready)
    assert panel.edits[11].text() != '本地未保存草稿'
    panel.show_differences()
    assert '本地未保存草稿' in panel.diff.toPlainText()


def test_void_button_preserves_files_and_database_record(workbench, monkeypatch):
    app, win, ctx = workbench
    did = drawing(ctx)
    source = Path(ctx.db.get_drawing(did)['source_file_path'])
    derived = Path(ctx.db.get_drawing(did)['derived_file_path'])
    from apps.desktop.views import workflow_actions
    monkeypatch.setattr(workflow_actions, 'confirm_action', lambda *args, **kwargs: True)
    win.navigate_to('review')
    idle(app, win, ready=lambda: win.review_page.business_panel.ready)
    assert win.review_page.void_btn.isEnabled()
    win.review_page.void_btn.click()
    idle(app, win)
    assert ctx.db.get_drawing(did)['admission_status'] == 'void'
    assert source.is_file() and derived.is_file()
    assert not ctx.db.list_pending_review_drawings()


def test_close_waits_for_read_worker(workbench):
    from threading import Event
    app, win, ctx = workbench
    release = Event()
    reader = win.review_page.business_panel._reader
    reader.submit(('test',), lambda: release.wait(2))
    try:
        assert not win.close()
        assert win.isVisible()
    finally:
        reader.invalidate()
        release.set()
        idle(app, win)
