import json
from pathlib import Path

import pytest
import xlwt

from core.admission import AdmissionService
from core.com_teardown import release_com_app, safe_uninitialize
from core.database import ADMISSION_STATUS_PENDING
from core.drawing_void import plan_removal, remove_groups
from core.hashing import sha256_file
from core.rejected_cleanup import RejectedCleanupService
from core.security import SafetyGuard
from core.void_ledger import MissingLedgerRow
from modules import ledger_admission


@pytest.fixture
def removal(test_db, isolated_workspace):
    root = isolated_workspace
    pending = root / 'sandbox' / 'PendingReview'
    official = root / 'sandbox' / 'OfficialLibrary'
    masters = root / 'original_dataset'
    for path in (pending, official):
        path.mkdir()
    workbook = official / 'ledger.xls'
    original = masters / 'total.dwg'
    original.write_bytes(b'original')
    guard = SafetyGuard([masters])
    cleanup = RejectedCleanupService(test_db, root / 'sandbox', pending, official, guard)
    library = test_db.create_library('VOID', '退库测试', str(root))

    def write_book(numbers=()):
        book = xlwt.Workbook()
        sheet = book.add_sheet('Sheet1')
        for col, header in enumerate(ledger_admission.HEADERS):
            sheet.write(0, col, header)
        for row, number in enumerate(numbers, 1):
            sheet.write(row, 0, row)
            sheet.write(row, 1, number.split('-')[0])
            sheet.write(row, 2, number)
        book.save(str(workbook))

    write_book()
    imported = test_db.save_ledger_import(library_id=library, workbook_path=str(workbook),
        workbook_sha256=sha256_file(workbook), drawing_dir_path=str(official),
        records=[], images=[], unlinked_files=[])

    def add(number='PART-001', *, extension='dwg', row=2, run='run1', status='confirmed'):
        file = official / f'{number}.{extension}'
        file.write_bytes(extension.encode())
        return test_db.add_drawing_record(library_id=library, source_file_path=str(original),
            source_name=original.name, source_sha256=sha256_file(original), file_format=extension,
            layout_or_page='Model', drawing_no=number, derived_file_path=str(file),
            derived_sha256=sha256_file(file), official_file_path=str(file), agent_run_id=run,
            unit_id=extension, review_status=status, admission_status='approved', metadata_json=json.dumps(
                {'ledger_admission': {'workbook': str(workbook), 'sheet': 'Sheet1', 'row': row}}))

    def indexed(did, number, index):
        with test_db.connect() as conn:
            conn.execute('INSERT INTO excel_records(library_id,workbook_path,sheet_name,row_index,'
                         'drawing_no,linked_drawing_id,updated_at) VALUES (?,?,?,?,?,?,?)',
                         (library, str(workbook), 'Sheet1', index, number, did, 'snapshot'))
            conn.execute('INSERT INTO ledger_records(import_id,sheet_name,row_index,raw_drawing_no,'
                         'normalized_drawing_no,match_status,updated_at) VALUES (?,?,?,?,?,?,?)',
                         (imported, 'Sheet1', index, number, number, 'matched', 'snapshot'))

    return test_db, library, cleanup, workbook, original, write_book, add, indexed


def test_missing_file_and_ledger_row_can_be_cleared_and_reimported(removal, tmp_path):
    db, library, cleanup, workbook, original, write_book, add, indexed = removal
    dwg, pdf = add(), add(extension='pdf')
    db_path = cleanup.official / 'PART-001.dwg'
    db_path.unlink()
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET review_status='review_blocked' WHERE id=?", (dwg,))
        for did in (dwg, pdf):
            row = db.get_drawing(did)
            payload = json.loads(row['metadata_json'])
            payload['admission_group'] = dict(id='pair', member_ids=[dwg, pdf])
            conn.execute('UPDATE drawings SET metadata_json=? WHERE id=?', (json.dumps(payload), did))
    indexed(dwg, 'PART-001', 2)
    indexed(None, 'OTHER-002', 3)
    write_book(['OTHER-002'])
    workbook_hash = sha256_file(workbook)
    result = plan_removal(db, library, cleanup.guard)
    assert not result['blocked']
    group, = result['groups']
    assert group['missing_files'] == {str(dwg): 'PART-001.dwg'}
    assert group['missing_ledger'] and set(group['versions']) == {dwg, pdf}
    removed = remove_groups(db, library, [group], cleanup=cleanup, official=cleanup.official,
        pending=cleanup.pending, guard=cleanup.guard, backup_root=tmp_path/'backups', require_missing=True)
    assert removed['voided'] == removed['deleted'] == 2, removed
    assert not removed['skipped'], removed
    backup, = map(Path, removed['backups'])
    assert next(backup.glob('*.pdf')).read_bytes() == b'pdf'
    assert {row['id'] for row in json.loads((backup/'operation.json').read_text(encoding='utf-8'))['rows']} == {dwg, pdf}
    assert original.read_bytes() == b'original'
    assert sha256_file(workbook) == workbook_hash
    assert db.get_drawing(dwg) is None and db.get_drawing(pdf) is None
    with db.connect() as conn:
        assert [(r[0], r[1]) for r in conn.execute('SELECT normalized_drawing_no,row_index FROM ledger_records')] == [('OTHER-002', 3)]
        assert [r[0] for r in conn.execute('SELECT drawing_no FROM excel_records')] == ['OTHER-002']
    assert db.get_drawing(add(run='fresh-run'))['source_sha256'] == sha256_file(original)


def test_clear_removes_ledger_original_alongside_official_file(removal, tmp_path, monkeypatch):
    db, library, cleanup, workbook, original, write_book, add, indexed = removal
    did = add()
    indexed(did, 'PART-001', 2)
    ledger_source = cleanup.official / 'PART-001-ledger.dwg'
    ledger_source.write_bytes(b'ledger-original')
    with db.connect() as conn:
        conn.execute('UPDATE drawings SET source_file_path=? WHERE id=?', (str(ledger_source), did))
        record = conn.execute('SELECT id, import_id FROM ledger_records WHERE normalized_drawing_no=?',
                              ('PART-001',)).fetchone()
        conn.execute('INSERT INTO ledger_file_links(import_id,record_id,file_name,file_path,file_ext,'
                     'file_role,detected_drawing_no) VALUES (?,?,?,?,?,?,?)',
                     (record['import_id'], record['id'], ledger_source.name, str(ledger_source),
                      '.dwg', 'cad', 'PART-001'))
    seen_ledger_paths = []
    original_lookup = cleanup._ledger_source_paths
    def spy_lookup(conn, rows, library_id):
        found = original_lookup(conn, rows, library_id)
        seen_ledger_paths.append(found)
        return found
    monkeypatch.setattr(cleanup, '_ledger_source_paths', spy_lookup)
    result = plan_removal(db, library, cleanup.guard)
    assert not result['blocked'], result['blocked']
    group, = result['groups']
    removed = remove_groups(db, library, [group], cleanup=cleanup, official=cleanup.official,
        pending=cleanup.pending, guard=cleanup.guard, backup_root=tmp_path/'backups')
    assert any(seen_ledger_paths), seen_ledger_paths
    assert removed['voided'] == removed['deleted'] == 1, removed
    assert not removed['skipped'], removed
    backup, = map(Path, removed['backups'])
    plan = json.loads((backup / 'operation.json').read_text(encoding='utf-8'))
    assert any('PART-001-ledger.dwg' in item['src'] for item in plan['files']), plan['files']
    assert not ledger_source.exists()
    with db.connect() as conn:
        assert not conn.execute('SELECT 1 FROM ledger_file_links WHERE file_path=?',
                                (str(ledger_source),)).fetchone()


def test_same_path_ledger_source_is_cleared_not_only_returned(removal, tmp_path):
    db, library, cleanup, workbook, original, write_book, add, indexed = removal
    did = add()
    same_path = cleanup.official / 'PART-001.dwg'
    indexed(did, 'PART-001', 2)
    with db.connect() as conn:
        conn.execute('UPDATE drawings SET source_file_path=? WHERE id=?', (str(same_path), did))
        record = conn.execute('SELECT id, import_id FROM ledger_records WHERE normalized_drawing_no=?',
                              ('PART-001',)).fetchone()
        conn.execute('INSERT INTO ledger_file_links(import_id,record_id,file_name,file_path,file_ext,'
                     'file_role,detected_drawing_no) VALUES (?,?,?,?,?,?,?)',
                     (record['import_id'], record['id'], same_path.name, str(same_path),
                      '.dwg', 'cad', 'PART-001'))
    result = plan_removal(db, library, cleanup.guard)
    assert not result['blocked'], result['blocked']
    group, = result['groups']
    removed = remove_groups(db, library, [group], cleanup=cleanup, official=cleanup.official,
        pending=cleanup.pending, guard=cleanup.guard, backup_root=tmp_path/'backups')
    assert removed['voided'] == removed['deleted'] == 1, removed
    backup, = map(Path, removed['backups'])
    plan = json.loads((backup / 'operation.json').read_text(encoding='utf-8'))
    assert any('PART-001.dwg' in item['src'] for item in plan['files']), plan['files']
    assert not same_path.exists()
    assert not (cleanup.pending / 'run1' / 'PART-001.dwg').exists()


def test_existing_file_returns_to_staging_and_default_keeps_void_record(removal):
    db, library, cleanup, workbook, _, _, add, _ = removal
    did = add()
    digest = sha256_file(workbook)
    with pytest.raises(MissingLedgerRow):
        AdmissionService(db, cleanup.guard).execute('void', did, official=cleanup.official, pending=cleanup.pending)
    assert (cleanup.official/'PART-001.dwg').exists()
    plan = plan_removal(db, library, cleanup.guard, selected_versions={did: db.get_drawing(did)['version']})
    result = remove_groups(db, library, plan['groups'], cleanup=cleanup, official=cleanup.official,
                          pending=cleanup.pending, guard=cleanup.guard)
    assert (result['voided'], result['deleted']) == (1, 0), result
    row = db.get_drawing(did)
    assert Path(row['staging_file_path']).read_bytes() == b'dwg'
    db.restore_drawing_valid(did, expected_version=row['version'])
    assert db.get_drawing(did)['void_status'] == 'valid'
    assert sha256_file(workbook) == digest


def test_missing_official_file_with_existing_xls_row_still_updates_and_renumbers_ledger(removal):
    import pythoncom
    import win32com.client

    db, library, cleanup, workbook, _, write_book, add, indexed = removal
    did = add()
    indexed(did, 'PART-001', 2)
    indexed(None, 'OTHER-002', 3)
    write_book(['PART-001', 'OTHER-002'])
    # Excel normalizes font metadata produced by xlwt. Start from a native XLS
    # so the production preservation check compares two native saves.
    native = workbook.with_name('native-fixture.xls')
    pythoncom.CoInitialize()
    app = book = None
    try:
        app = win32com.client.DispatchEx('Excel.Application')
        app.DisplayAlerts = False
        book = app.Workbooks.Open(str(workbook), UpdateLinks=0, ReadOnly=True)
        book.SaveAs(str(native), FileFormat=56)
    finally:
        if book is not None:
            book.Close(False)
            book = None
        release_com_app(app)
        safe_uninitialize(pythoncom)
    native.replace(workbook)
    (cleanup.official/'PART-001.dwg').unlink()
    group, = plan_removal(db, library, cleanup.guard)['groups']
    assert group['missing_files'] and not group['missing_ledger']
    result = remove_groups(db, library, [group], cleanup=cleanup, official=cleanup.official,
                            pending=cleanup.pending, guard=cleanup.guard, require_missing=True)
    assert result['voided'] == 1, result
    _, _, cells = ledger_admission.match_ledger_headers(ledger_admission.snapshot(workbook)[0])
    assert cells[1, 2][1] == 'OTHER-002' and cells[1, 0][1] == 1
    assert (2, 2) not in cells
    with db.connect() as conn:
        assert [(r[0], r[1]) for r in conn.execute(
            'SELECT normalized_drawing_no,row_index FROM ledger_records')] == [('OTHER-002', 2)]


def test_default_removal_restores_confirmed_group_together(removal):
    db, library, cleanup, workbook, _, _, add, _ = removal
    ids = [add(), add(extension='pdf')]
    with db.connect() as conn:
        for did in ids:
            data = json.loads(conn.execute('SELECT metadata_json FROM drawings WHERE id=?', (did,)).fetchone()[0])
            data['admission_group'] = dict(id='pair', member_ids=ids)
            conn.execute('UPDATE drawings SET metadata_json=? WHERE id=?', (json.dumps(data), did))
    plan = plan_removal(db, library, cleanup.guard)
    assert len(plan['groups']) == 1
    result = remove_groups(db, library, plan['groups'], cleanup=cleanup, official=cleanup.official,
                          pending=cleanup.pending, guard=cleanup.guard, require_missing=True)
    assert result['voided'] == 2, result
    versions = {did: db.get_drawing(did)['version'] for did in ids}
    with pytest.raises(ValueError, match='图组版本已变化'):
        db.restore_drawing_valid(ids[0], expected_group_versions={ids[0]: versions[ids[0]]})
    db.restore_drawing_valid(ids[0], expected_group_versions=versions)
    for did in ids:
        row = db.get_drawing(did)
        assert row['void_status'] == 'valid' and row['admission_status'] == ADMISSION_STATUS_PENDING
        assert Path(row['staging_file_path']).is_file()


def test_query_confirmation_requires_selection_for_scan_and_defaults_to_retaining_record(monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QDialogButtonBox, QListWidget, QWidget
    from apps.desktop.views.query_page import QueryPage

    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    group = dict(drawing_no='PART-001', missing_files={'1': 'part.dwg'}, missing_ledger=True,
                 filenames=['part.dwg'], versions={1: 1})
    def interact(dialog):
        buttons = dialog.findChild(QDialogButtonBox)
        execute = next(button for button in buttons.buttons()
                       if buttons.buttonRole(button) == QDialogButtonBox.AcceptRole)
        assert not execute.isEnabled()
        assert not dialog.findChild(QCheckBox).isChecked()
        item = dialog.findChild(QListWidget).item(0)
        assert '原总账已无该图号' in item.text()
        item.setCheckState(Qt.Checked)
        assert execute.isEnabled()
        execute.click()
        return dialog.result()
    monkeypatch.setattr(QDialog, 'exec', interact)
    assert QueryPage._confirm_removal(parent, dict(groups=[group], blocked=[]), scan=True) == ([group], False)
    parent.close()


@pytest.mark.parametrize('change', ['moved', 'duplicate', 'unreadable', 'returned'])
def test_scan_stops_on_unproven_absence_or_changed_confirmation(removal, change):
    db, library, cleanup, workbook, _, write_book, add, indexed = removal
    did = add()
    indexed(did, 'PART-001', 2)
    groups = plan_removal(db, library, cleanup.guard)['groups']
    assert len(groups) == 1
    if change == 'unreadable':
        workbook.write_bytes(b'not XLS')
    elif change == 'moved':
        write_book(['OTHER-003', 'PART-001'])
    elif change == 'duplicate':
        write_book(['PART-001', 'PART-001'])
    else:
        write_book(['PART-001'])
    scan = plan_removal(db, library, cleanup.guard)
    assert not scan['groups']
    assert bool(scan['blocked']) is (change != 'returned')
    result = remove_groups(db, library, groups, cleanup=cleanup, official=cleanup.official,
                          pending=cleanup.pending, guard=cleanup.guard, require_missing=True)
    assert not result['voided']
    assert (cleanup.official/'PART-001.dwg').exists()
    assert db.get_drawing(did)['admission_status'] == 'approved'


def test_missing_scan_does_not_allow_a_shared_index_to_be_deleted(removal):
    db, library, cleanup, _, _, _, add, indexed = removal
    did = add()
    add(number='OTHER-002', run='other-run')
    indexed(did, 'PART-001', 2)
    result = plan_removal(db, library, cleanup.guard)
    assert not result['groups']
    assert '还有正式图纸依赖' in result['blocked'][0]
