"""Synthetic row-coordinate/void semantics only; no Excel, CAD or real files."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from core import void_ledger
from core.drawing_void import BatchVoidService
from modules.ledger_row_delete import (
    _pictures, _renumber_sequences, _same_pictures, _verify_saved_workbook_structure, shifted_snapshot,
)
from modules.ledger_admission import HEADERS


def test_row_removal_shifts_only_following_rows_and_merges():
    cells = {(0, 2): 'header', (1, 2): 'remove', (2, 2): 'keep'}
    sheets = [('ledger', cells, [(1, 2, 0, 2), (2, 3, 0, 2)]), ('other', {(1, 0): 'unchanged'}, [])]
    result = shifted_snapshot(sheets, 'ledger', 2)
    assert result == [('ledger', {(0, 2): 'header', (1, 2): 'keep'}, [(1, 2, 0, 2)]), sheets[1]]
    assert cells[(1, 2)] == 'remove'


def test_cross_row_merge_stops_removal():
    with pytest.raises(ValueError, match='跨行'):
        shifted_snapshot([('ledger', {}, [(1, 3, 0, 2)])], 'ledger', 2)


def test_renumber_updates_only_following_records():
    cells = {(r, 0): (2, r-1) for r in (2, 4, 5)}
    cells.update({(r, 2): (1, f'GX-{r}') for r in (2, 4, 5)})
    assert _renumber_sequences(cells, 1, 4) == {5: 2}
    assert _renumber_sequences(cells, 1, 2) == {4: 1, 5: 2}
    assert _renumber_sequences(cells, 1, 5) == {}


def test_excel_can_normalize_legacy_picture_offsets_but_not_change_image_or_row():
    old = dict(row1=10, row2=10, dy2=418, dx2=1001)
    normalized = dict(old, row2=11, dy2=0, dx2=1000)

    def picture(anchor, digest='same'):
        return ('ledger', json.dumps(anchor, sort_keys=True), digest)

    assert _same_pictures([picture(old)], [picture(normalized)])
    assert not _same_pictures([picture(old)], [picture(normalized, 'changed')])
    assert not _same_pictures([picture(old)], [picture(dict(normalized, row1=11))])


@pytest.mark.parametrize(("before", "after", "message"), [
    ({"ETExtData": b"abc"}, {}, "ETExtData 消失"),
    ({}, {"ETExtData": b"abc"}, "新增私有流 ETExtData"),
    ({"ETCellImageData": b"abc"}, {"ETCellImageData": b"xyz"}, "ETCellImageData 内容变化"),
])
def test_void_structure_reports_distinct_private_stream_changes(before, after, message):
    sheets = [("Sheet1", {}, [])]
    with pytest.raises(ValueError, match=message):
        _verify_saved_workbook_structure(sheets, sheets, before, after)


def test_void_structure_reports_sheet_changes_with_equal_counts():
    expected = [("Sheet1", {}, [])]
    _verify_saved_workbook_structure(expected, expected, {}, {})
    with pytest.raises(ValueError, match="工作表清单变化"):
        _verify_saved_workbook_structure(expected, [("Renamed", {}, [])], {}, {})


def test_void_accepts_wps_stream_rewrite_when_embedded_pictures_are_unchanged():
    sheets = [("Sheet1", {}, [])]
    before = {"ETCellImageData": b"a" * 682, "ETExtData": b"meta-a"}
    after = {"ETCellImageData": b"b" * 682, "ETExtData": b"meta-b"}
    diff = {"same": True, "before_count": 1, "after_count": 1, "missing": [], "added": []}
    assert _verify_saved_workbook_structure(sheets, sheets, before, after,
                                            picture_manifest_diff=diff)["reason"] == "embedded pictures unchanged"


def test_void_records_wps_metadata_shrink_after_one_verified_picture_is_removed():
    sheets = [("Sheet1", {}, [])]
    before = {"ETExtData": b"a" * 682}
    after = {"ETExtData": b"b" * 666}
    assert _verify_saved_workbook_structure(sheets, sheets, before, after, removed_pictures=1) == {
        "stream": "ETExtData", "before_bytes": 682, "after_bytes": 666,
    }
    with pytest.raises(ValueError, match="工作表清单变化"):
        _verify_saved_workbook_structure(sheets, [], before, after, removed_pictures=1)


@pytest.mark.parametrize(("before", "after", "removed"), [
    ({"ETExtData": b"abc"}, {"ETExtData": b"xy"}, 0),
    ({"ETExtData": b"abc"}, {"ETExtData": b"xy"}, 2),
    ({"ETExtData": b"abc"}, {"ETExtData": b""}, 1),
    ({"ETExtData": b"abc"}, {}, 1),
    ({"ETExtData": b"abc"}, {"ETExtData": b"xyz"}, 1),
    ({"ETExtData": b"abc"}, {"ETExtData": b"longer"}, 1),
    ({"ETExtData": b"abc", "ETCellImageData": b"image"}, {"ETExtData": b"xy", "ETCellImageData": b"image"}, 1),
])
def test_void_rejects_unverified_wps_metadata_changes(before, after, removed):
    sheets = [("Sheet1", {}, [])]
    with pytest.raises(ValueError, match="ETExtData"):
        _verify_saved_workbook_structure(sheets, sheets, before, after, removed_pictures=removed)


def test_void_counts_only_verified_embedded_picture_on_target_row(monkeypatch):
    import xlrd
    from modules import ledger_linker

    monkeypatch.setattr(xlrd, "open_workbook", lambda _: SimpleNamespace(
        sheet_names=lambda: ["Sheet1"], release_resources=lambda: None,
    ))
    monkeypatch.setattr(ledger_linker, "_read_ole2_streams", lambda _: {"Workbook": b"biff"})
    monkeypatch.setattr(ledger_linker, "_parse_biff8_embedded_drawings", lambda *_: (
        [("png", b"image")],
        {"Sheet1": [
            {"pib": 1, "anchor": {"row1": 589, "row2": 589}},
            {"pib": 1, "anchor": {"row1": 590, "row2": 590}},
        ]},
    ))
    pictures, removed = _pictures("copy.xls", "Sheet1", 589)
    assert removed == 1
    assert len(pictures) == 1
    assert json.loads(pictures[0][1]) == {"row1": 589, "row2": 589}


@pytest.fixture
def index(tmp_path):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
        PRAGMA foreign_keys=ON;
        CREATE TABLE ledger_imports(id INTEGER PRIMARY KEY,workbook_path TEXT,workbook_sha256 TEXT,updated_at TEXT);
        CREATE TABLE ledger_records(id INTEGER PRIMARY KEY,import_id INTEGER,sheet_name TEXT,row_index INTEGER,
            seq_no TEXT,raw_fields_json TEXT,category_hint TEXT,updated_at TEXT);
        CREATE TABLE ledger_file_links(id INTEGER PRIMARY KEY,record_id INTEGER REFERENCES ledger_records(id) ON DELETE CASCADE,file_path TEXT);
        CREATE TABLE ledger_images(id INTEGER PRIMARY KEY,import_id INTEGER,sheet_name TEXT,anchor_row INTEGER,row_span TEXT);
        CREATE TABLE drawings(id INTEGER PRIMARY KEY,metadata_json TEXT,version INTEGER,updated_at TEXT);
        CREATE TABLE excel_records(id INTEGER PRIMARY KEY,workbook_path TEXT,sheet_name TEXT,row_index INTEGER,updated_at TEXT);
    ''')
    path = str(tmp_path / 'ledger.xls')
    conn.execute('INSERT INTO ledger_imports VALUES(1,?,?,?)', (path, 'before', 'old'))
    for row in (2, 3):
        raw = json.dumps({HEADERS[9]: 'cad+pdf', HEADERS[10]: '在用'}, ensure_ascii=False)
        conn.execute('INSERT INTO ledger_records VALUES(?,1,?,?,?,?,?,?)', (row, 'ledger', row, str(row-1), raw, 'cad+pdf', 'old'))
        conn.execute('INSERT INTO ledger_images VALUES(?,1,?,?,?)', (row, 'ledger', row, f'R{row}C5'))
        meta = {'ledger_admission': dict(workbook=path, sheet='ledger', row=row, seq_no=row-1),
                'ledger_fields': {HEADERS[0]: row-1}}
        if row == 2:
            meta['ledger_void'] = dict(workbook=path, sheet='ledger', row=2, row_deleted=True)
        conn.execute('INSERT INTO drawings VALUES(?,?,1,?)', (row, json.dumps(meta), 'old'))
        conn.execute('INSERT INTO excel_records VALUES(?,?,?,?,?)', (row, path, 'ledger', row, 'old'))
    yield conn, path
    conn.close()


def test_commit_removed_row_rebases_indexes_but_keeps_drawing_history(index):
    conn, path = index
    values = [None] * 15
    part = dict(target=path, import_id=1, after='after', values=values,
                receipt=dict(sheet='ledger', row=2, row_deleted=True, sequence_updates={'2': 1}))
    db = SimpleNamespace(_recompute_ledger_import_counts=lambda *args: None)
    void_ledger.commit(db, conn, dict(id='operation', ledger=part), [dict(official_file_path='old.dwg')], 'now')
    record = conn.execute('SELECT * FROM ledger_records').fetchone()
    assert (record['id'], record['row_index'], record['seq_no']) == (3, 2, '1')
    assert json.loads(record['raw_fields_json'])[HEADERS[0]] == 1
    assert [(r['anchor_row'], r['row_span']) for r in conn.execute('SELECT * FROM ledger_images')] == [(2, 'R2C5')]
    assert conn.execute('SELECT row_index FROM excel_records WHERE id=3').fetchone()[0] == 2
    removed = json.loads(conn.execute('SELECT metadata_json FROM drawings WHERE id=2').fetchone()[0])
    shifted = json.loads(conn.execute('SELECT metadata_json FROM drawings WHERE id=3').fetchone()[0])
    assert 'ledger_admission' not in removed and removed['ledger_void']['previous_admission']['row'] == 2
    assert shifted['ledger_admission']['row'] == 2
    assert shifted['ledger_admission']['seq_no'] == shifted['ledger_fields'][HEADERS[0]] == 1
    assert conn.execute('SELECT COUNT(*) FROM drawings').fetchone()[0] == 2


def test_partial_void_preserves_usage_and_row(index, monkeypatch):
    from core.ledger_editor import LedgerEditorService
    conn, path = index
    conn.execute('INSERT INTO ledger_file_links VALUES(1,2,?)', ('outgoing.dwg',))
    conn.execute('INSERT INTO ledger_file_links VALUES(2,2,?)', ('remaining.pdf',))
    monkeypatch.setattr(LedgerEditorService, '_refresh_index', staticmethod(lambda *args: None))
    values = [None] * 15
    values[9] = 'pdf'
    part = dict(target=path, import_id=1, after='after', values=values,
                receipt=dict(sheet='ledger', row=2, row_deleted=False))
    void_ledger.commit(SimpleNamespace(_recompute_ledger_import_counts=lambda *args: None), conn,
        dict(id='operation', ledger=part), [dict(official_file_path='outgoing.dwg')], 'now')
    record = conn.execute('SELECT * FROM ledger_records WHERE id=2').fetchone()
    assert record['row_index'] == 2 and record['category_hint'] == 'pdf'
    assert json.loads(record['raw_fields_json'])[HEADERS[10]] == '在用'
    assert [r[0] for r in conn.execute('SELECT file_path FROM ledger_file_links')] == ['remaining.pdf']
    assert conn.execute('SELECT row_index FROM ledger_records WHERE id=3').fetchone()[0] == 3


def test_batch_void_processes_lower_rows_first_and_retains_records(tmp_path):
    rows = {i: dict(id=i, library_id=1, version=1, review_status='confirmed', void_status='valid',
        metadata_json=json.dumps(dict(ledger_admission=dict(workbook=str(tmp_path/'ledger.xls'),sheet='ledger',row=i))))
        for i in (2, 3)}
    calls = []

    def confirm(did, **kwargs):
        calls.append(did)
        assert kwargs['expected_group_versions'] == {did: 1}
        rows[did]['void_status'] = 'void'

    db = SimpleNamespace(get_drawing_group=lambda did: [rows[did]], confirm_drawing_void=confirm)
    result = BatchVoidService(db, tmp_path/'pending', tmp_path/'official').clear_selected(
        1, [2, 3], expected_versions={2: 1, 3: 1})
    assert calls == [3, 2]
    assert result['voided_records'] == 2 and not result['skipped']
    assert set(rows) == {2, 3}
