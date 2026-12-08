"""台账编辑边界回归：使用临时 SQLite、伪工作簿和真实业务事务，不调用 Office/CAD。"""
from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.database import DatabaseManager
from core.hashing import sha256_file
from core.ledger_editor import LedgerEditorService
from modules import ledger_admission as ledger


@pytest.fixture
def library(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "boundaries.db")
    db.initialize()
    lib = db.create_library("BOUNDARY", "边界验证", str(tmp_path))
    target = tmp_path / "ledger.xls"
    pending, official = tmp_path / "PendingReview", tmp_path / "OfficialLibrary"
    pending.mkdir()
    official.mkdir()
    writes = []

    def read_book(path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def write_book(path, rows):
        Path(path).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    def snapshot(path):
        rows = read_book(path)
        cells = {(r, c): (2 if isinstance(value, (int, float)) else 1, value, [])
                 for r, row in enumerate(rows) for c, value in enumerate(row)
                 if value not in (None, "")}
        return [("总账", cells, [])], {}

    def append(path, values, section_image=None, *, edit_sheet=None, edit_row=None, edit_columns=None, supplement=False, fill_missing_section=False):
        assert section_image is None
        assert edit_sheet in (None, "总账")
        merged = False
        if supplement:
            values, edits = ledger.supplement_existing(snapshot(path)[0], values)
            if edits:
                edit_sheet, edit_row, edit_columns = edits['edit_sheet'],edits['edit_row'],edits['edit_columns']
                merged = True
        rows = read_book(path)
        values = list(values)
        if edit_row is None:
            if values[0] in (None, ""):
                values[0] = max([0, *[row[0] for row in rows[1:]
                    if row and isinstance(row[0], (int, float))]]) + 1
            edit_row = len(rows) + 1
            rows.append(values)
        else:
            for column in edit_columns:
                assert column != 4
                rows[edit_row - 1][column] = values[column]
        writes.append({"row": edit_row, "values": values})
        write_book(path, rows)
        receipt = {"sheet": "总账", "row": edit_row, "mould_number": values[2], "seq_no": values[0]}
        if merged:receipt['values']=values
        return receipt

    @contextmanager
    def lock(_):
        yield

    monkeypatch.setattr(ledger, "snapshot", snapshot)
    monkeypatch.setattr(ledger, "append_native_xls", append)
    monkeypatch.setattr(ledger, "workbook_lock", lock)
    monkeypatch.setattr(ledger, "ledger_mutex", lock)

    def row_values(number="GX-001", material="6063-T6", sequence=1):
        values = [None] * len(ledger.HEADERS)
        values[0], values[1], values[2], values[3] = sequence, "GX", number, material
        values[9] = "cad"
        return values

    def link_for(drawing_id):
        drawing = db.get_drawing(drawing_id)
        path = drawing["official_file_path"] or drawing["derived_file_path"]
        return {"file_name": Path(path).name, "file_path": path, "file_ext": "." + drawing["file_format"],
                "file_role": "cad" if drawing["file_format"] == "dwg" else "pdf",
                "detected_drawing_no": drawing["drawing_no"], "extracted_material": "6063-T6"}

    def import_rows(entries=(), path=target):
        rows = [list(ledger.HEADERS)]
        records = []
        for index, entry in enumerate(entries, 2):
            values = entry["values"]
            rows.append(list(values))
            records.append({"sheet_name": "总账", "row_index": index, "seq_no": str(values[0]),
                "raw_drawing_no": values[2], "normalized_drawing_no": values[2], "material": values[3],
                "raw_fields_json": json.dumps(dict(zip(ledger.HEADERS, values)), ensure_ascii=False),
                "links": entry.get("links", [])})
        write_book(path, rows)
        imported = db.save_ledger_import(library_id=lib, workbook_path=str(path), workbook_sha256=sha256_file(path),
            drawing_dir_path=str(tmp_path), records=records, images=[], unlinked_files=[])
        with db.connect() as connection:
            ids = [row[0] for row in connection.execute("SELECT id FROM ledger_records WHERE import_id=? ORDER BY row_index", (imported,))]
        return imported, ids

    counter = 0

    def add(number="GX-001", *, fmt="dwg", approved=False, meta=None):
        nonlocal counter
        counter += 1
        source = tmp_path / f"master-{counter}.{fmt}"
        source.write_bytes(b"ORIGINAL")
        output = (official if approved else pending) / f"unit-{counter}.{fmt}"
        output.write_bytes(f"DERIVED-{counter}".encode())
        metadata = {"recognition_evidence": {"extracted_material": "6063-T6", "material_variants": ["6063-T6"]}}
        metadata.update(meta or {})
        return db.add_drawing_record(library_id=lib, source_name="boundary-test", source_file_path=str(source),
            source_sha256=sha256_file(source), derived_file_path=str(output), derived_sha256=sha256_file(output),
            official_file_path=str(output) if approved else "", staging_file_path="" if approved else str(output),
            file_format=fmt, layout_or_page="Model", drawing_no=number, drawing_title="原名称",
            review_status="confirmed" if approved else "pending_review", admission_status="approved" if approved else "pending_review",
            metadata_json=json.dumps(metadata, ensure_ascii=False))

    def group(number="GX-001"):
        ids = [add(number), add(number, fmt="pdf")]
        db.link_drawing_group(ids, expected_versions={did: db.get_drawing(did)["version"] for did in ids})
        return ids

    def approve(drawing_id, number="GX-001", material="6061-T6"):
        db.approve_drawing_admission(drawing_id, new_drawing_no=number, drawing_title="正式名称",
            manual_confirmed_material=material, official_library_dir=official, pending_review_dir=pending)

    import_rows()
    return SimpleNamespace(db=db, lib=lib, target=target, pending=pending, official=official,
        writes=writes, read_book=read_book, snapshot=snapshot, row_values=row_values,
        link_for=link_for, import_rows=import_rows, add=add, group=group, approve=approve,
        service=LedgerEditorService(db))


def test_authoritative_receipt_is_not_rebound_by_another_rows_shared_path(library):
    env = library
    receipt = {"workbook": str(env.target), "sheet": "总账", "row": 2, "mould_number": "GX-001"}
    did = env.add(approved=True, meta={"ledger_admission": receipt})
    links = [env.link_for(did)]
    _, record_ids = env.import_rows([
        {"values": env.row_values(), "links": links},
        {"values": env.row_values(sequence=2), "links": links},
    ])
    original = env.db.get_drawing(did)
    state = env.service.load(record_id=record_ids[1])
    assert state["drawing"] is None and state["versions"] == {}
    values = list(state["values"])
    values[14] = "只修改第三行"
    env.service.save(state, values)
    assert env.db.get_drawing(did) == original
    assert env.read_book(env.target)[2][14] == "只修改第三行"
    assert env.read_book(env.target)[1][14] is None


def test_one_index_linking_multiple_official_groups_is_rejected(library):
    env = library
    first, second = env.add(approved=True), env.add(approved=True)
    _, record_ids = env.import_rows([{"values": env.row_values(), "links": [env.link_for(first), env.link_for(second)]}])
    before = sha256_file(env.target)
    with pytest.raises(ValueError, match="多个正式图组"):
        env.service.load(record_id=record_ids[0])
    assert sha256_file(env.target) == before and not env.writes


def test_number_conflict_with_unindexed_official_group_stops_before_excel_write(library):
    env = library
    first = env.add("GX-001", approved=True)
    other = env.add("GX-002", approved=True)
    env.import_rows([{"values": env.row_values("GX-001")}])
    state = env.service.load(drawing_id=first)
    values = list(state["values"])
    values[2] = "GX-002"
    before = sha256_file(env.target)
    original = env.db.get_drawing(first)
    with pytest.raises(ValueError, match="其他正式图组冲突"):
        env.service.save(state, values, title="不能保存")
    assert sha256_file(env.target) == before and not env.writes
    assert env.db.get_drawing(first) == original
    assert env.db.get_drawing(other)["drawing_no"] == "GX-002"


def test_pdf_draft_is_shared_with_cad_and_used_when_cad_is_approved(library):
    env = library
    cad, pdf = env.group()
    before_versions = {did: env.db.get_drawing(did)["version"] for did in (cad, pdf)}
    state = env.service.load(drawing_id=pdf)
    assert set(state["versions"]) == {cad, pdf}
    values = list(state["values"])
    values[1], values[5], values[6], values[8], values[14] = "人工项目", 123.5, 48.25, "物料-08", "PDF成员录入的备注"
    result = env.service.save(state, values, title="人工名称")
    assert result["draft"] and not env.writes
    for did in (cad, pdf):
        drawing = env.db.get_drawing(did)
        draft = json.loads(drawing["metadata_json"])["ledger_draft_fields"]
        assert draft["总宽（MM）"] == 123.5 and draft["备注"] == "PDF成员录入的备注"
        assert drawing["version"] == before_versions[did] + 1
        assert drawing["admission_status"] == "pending_review"
    env.approve(cad)
    actual = env.read_book(env.target)[1]
    assert [actual[i] for i in (1, 5, 6, 8, 14)] == ["人工项目", 123.5, 48.25, "物料-08", "PDF成员录入的备注"]
    assert all(env.db.get_drawing(did)["admission_status"] == "approved" for did in (cad, pdf))


@pytest.mark.parametrize("workbook", ["missing.xls", "unsupported.xlsx"])
def test_draft_save_does_not_depend_on_excel_file_or_format(library, tmp_path, monkeypatch, workbook):
    env = library
    path = tmp_path / workbook
    if path.suffix == ".xlsx":
        path.write_bytes(b"NOT A REAL WORKBOOK")
    env.db.save_ledger_import(library_id=env.lib, workbook_path=str(path), workbook_sha256="unavailable",
        drawing_dir_path=str(tmp_path), records=[], images=[], unlinked_files=[])
    monkeypatch.setattr(ledger, "snapshot", lambda _: pytest.fail("草稿不应读取总账"))
    did = env.add()
    state = env.service.load(drawing_id=did)
    assert state["target"] is None
    values = list(state["values"])
    values[3] = "6061-T6"
    result = env.service.save(state, values, title="可离线编辑的名称")
    drawing = env.db.get_drawing(did)
    assert result["draft"] and drawing["drawing_title"] == "可离线编辑的名称"
    assert drawing["admission_status"] == "pending_review" and not env.writes
    if path.exists():
        assert path.read_bytes() == b"NOT A REAL WORKBOOK"


def test_load_rejects_old_content_paired_with_fresh_group_versions(library, monkeypatch):
    env = library
    did = env.add(approved=True)
    env.import_rows([{"values": env.row_values()}])
    original_group = env.service.admission.group
    changed = False

    def concurrent_group(drawing_id, conn=None):
        nonlocal changed
        if conn is None and not changed:
            changed = True
            with env.db.connect() as connection:
                connection.execute("UPDATE drawings SET drawing_title='其他编辑者的新名称', version=version+1 WHERE id=?", (did,))
        return original_group(drawing_id, conn)

    monkeypatch.setattr(env.service.admission, "group", concurrent_group)
    with pytest.raises(ValueError, match="读取期间图纸信息已变化"):
        env.service.load(drawing_id=did)
    assert env.db.get_drawing(did)["drawing_title"] == "其他编辑者的新名称"
    assert not env.writes


def test_new_index_counts_and_roles_use_files_without_overwriting_original_material(library):
    env = library
    cad, pdf = env.group()
    env.approve(cad)
    state = env.service.load(drawing_id=cad)
    values = list(state["values"])
    values[11] = "A库"
    env.service.save(state, values, title="修订名称")
    with env.db.connect() as connection:
        record = dict(connection.execute("SELECT * FROM ledger_records WHERE import_id=?", (state["imported"]["id"],)).fetchone())
        links = [dict(row) for row in connection.execute("SELECT * FROM ledger_file_links WHERE record_id=?", (record["id"],))]
    assert record["matched_file_count"] == 2
    assert record["matched_file_types"] == "dwg+pdf"
    assert record["match_status"] == "已匹配"
    assert record["material"] == "6061-T6" and record["has_material_conflict"] == 1
    assert {link["extracted_material"] for link in links} == {"6063-T6"}
    assert {tuple(json.loads(link["material_variants_json"])) for link in links} == {("6063-T6",)}
    state = env.service.load(drawing_id=pdf)
    env.service.save(state, list(state["values"]), title=state["title"], is_countersigned=True)
    refreshed = env.db.get_ledger_record_detail(record["id"])
    assert refreshed["matched_file_count"] == 2 and refreshed["matched_file_types"] == "dwg+会签"
    pdf_link = next(link for link in refreshed["links"] if link["file_ext"] == ".pdf")
    assert pdf_link["file_role"] == "countersign" and pdf_link["is_countersigned"] == 1
    assert pdf_link["extracted_material"] == "6063-T6"



def test_separate_cad_then_pdf_supplements_original_row_and_forms_one_editable_group(library):
    env=library
    cad=env.add();env.approve(cad)
    first=env.read_book(env.target)
    pdf=env.add(fmt='pdf');env.approve(pdf)
    book=env.read_book(env.target)
    assert len(book)==len(first)==2
    assert book[1][9]=='cad+pdf'
    assert set(r['id'] for r in env.db.get_drawing_group(pdf))=={cad,pdf}
    with env.db.connect() as conn:
        records=conn.execute('SELECT * FROM ledger_records').fetchall()
        links=conn.execute('SELECT * FROM ledger_file_links').fetchall()
    assert len(records)==1 and len(links)==2
    assert {link['file_role'] for link in links}=={'cad','pdf'}
    state=env.service.load(record_id=records[0]['id'])
    assert set(state['versions'])=={cad,pdf}
    assert state['values'][9]=='cad+pdf'
    assert not list(env.target.parent.glob('.guoxuan-ledger-*'))



def test_pending_number_change_renames_only_selected_and_preserves_sibling(library):
    env=library;cad,pdf=env.group()
    cad_before=env.db.get_drawing(cad);pdf_before=env.db.get_drawing(pdf)
    source_hash=sha256_file(cad_before['source_file_path'])
    workbook=env.target.read_bytes()
    state=env.service.load(drawing_id=cad);values=list(state['values']);values[2]='GX-NEW-02'
    env.service.save(state,values,title='当前文件新名称')
    changed=env.db.get_drawing(cad);other=env.db.get_drawing(pdf)
    assert Path(changed['derived_file_path']).name=='GX-NEW-02.dwg'
    assert Path(changed['derived_file_path']).is_file()
    assert not Path(cad_before['derived_file_path']).exists()
    assert changed['drawing_no']=='GX-NEW-02'
    assert other['drawing_no']==pdf_before['drawing_no']
    assert other['derived_file_path']==pdf_before['derived_file_path']
    assert other['drawing_title']==pdf_before['drawing_title']
    assert len(env.db.get_drawing_group(cad))==len(env.db.get_drawing_group(pdf))==1
    assert sha256_file(cad_before['source_file_path'])==source_hash
    assert env.target.read_bytes()==workbook


def test_approved_group_number_change_renames_selected_and_splits_ledger_row(library):
    env=library;cad,pdf=env.group();env.approve(cad)
    cad_before=env.db.get_drawing(cad);pdf_before=env.db.get_drawing(pdf)
    state=env.service.load(drawing_id=cad);values=list(state['values']);values[2]='NEW-002'
    env.service.save(state,values,title='新名称')
    changed=env.db.get_drawing(cad);other=env.db.get_drawing(pdf)
    assert Path(changed['official_file_path']).name=='NEW-002.dwg'
    assert changed['admission_status']=='approved'
    assert changed['drawing_no']=='NEW-002' and other['drawing_no']=='GX-001'
    assert other['official_file_path']==pdf_before['official_file_path']
    assert not Path(cad_before['official_file_path']).exists()
    rows=env.read_book(env.target)
    assert len(rows)==3 and rows[1][2]=='GX-001' and rows[1][9]=='pdf'
    assert rows[2][2]=='NEW-002' and rows[2][9]=='cad'
    with env.db.connect() as conn:
        links=conn.execute('SELECT l.*,r.raw_drawing_no FROM ledger_file_links l JOIN ledger_records r ON r.id=l.record_id').fetchall()
    assert {(r['raw_drawing_no'],Path(r['file_path']).name) for r in links}=={
        ('NEW-002','NEW-002.dwg'),('GX-001','GX-001.pdf')}
    assert len(env.db.get_drawing_group(cad))==len(env.db.get_drawing_group(pdf))==1
    assert env.service.load(drawing_id=pdf)['values'][2]=='GX-001'


@pytest.mark.parametrize('approved',[False,True])
def test_single_rename_conflict_leaves_files_excel_and_records_unchanged(library,approved):
    env=library;did=env.add()
    if approved:env.approve(did)
    before=env.db.get_drawing(did);workbook=env.target.read_bytes()
    root=env.official if approved else env.pending
    conflict=root/'taken.dwg';conflict.write_bytes(b'KEEP EXISTING')
    state=env.service.load(drawing_id=did);values=list(state['values']);values[2]='TAKEN'
    with pytest.raises(FileExistsError):env.service.save(state,values)
    assert env.db.get_drawing(did)==before and env.target.read_bytes()==workbook
    assert conflict.read_bytes()==b'KEEP EXISTING'
    assert Path(before['derived_file_path']).exists()


@pytest.mark.parametrize('approved',[False,True])
def test_renaming_database_failure_restores_original_filename_and_excel(library,monkeypatch,approved):
    env=library;cad,pdf=env.group()
    if approved:env.approve(cad)
    before=[env.db.get_drawing(did) for did in (cad,pdf)];workbook=env.target.read_bytes()
    state=env.service.load(drawing_id=cad);values=list(state['values']);values[2]='AFTER-001'
    def fail(*args,**kwargs):raise RuntimeError('injected DB failure')
    monkeypatch.setattr(env.service,'_database_commit',fail)
    with pytest.raises(RuntimeError,match='injected'):env.service.save(state,values)
    assert [env.db.get_drawing(did) for did in (cad,pdf)]==before
    assert env.target.read_bytes()==workbook
    assert all(Path(r['derived_file_path']).is_file() for r in before)
    assert not list(env.pending.glob('AFTER*')) and not list(env.official.glob('AFTER*'))


def test_countersign_file_rename_keeps_required_suffix(library):
    env=library;did=env.add(fmt='pdf')
    with env.db.connect() as conn:conn.execute('UPDATE drawings SET is_countersigned=1 WHERE id=?',(did,))
    state=env.service.load(drawing_id=did);values=list(state['values']);values[2]='NEW-001'
    env.service.save(state,values)
    assert Path(env.db.get_drawing(did)['derived_file_path']).name=='NEW-001会签.pdf'


@pytest.mark.parametrize('committed',[False,True])
def test_single_file_rename_recovers_after_process_exit(library,committed):
    import subprocess,sys
    from core.admission import AdmissionService
    env=library;did=env.add()
    before=env.db.get_drawing(did)
    state=env.service.load(drawing_id=did);values=list(state['values']);values[2]='AFTER-001'
    data=env.pending.parent/'rename-state.json'
    data.write_text(json.dumps({'state':state,'values':values}),encoding='utf-8')
    code="""
import json,os,sys
from pathlib import Path
from core.database import DatabaseManager
from core.ledger_editor import LedgerEditorService
service=LedgerEditorService(DatabaseManager(sys.argv[1]))
data=json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
data['state']['versions']={int(k):v for k,v in data['state']['versions'].items()}
real=service._database_commit
def stop(*args,**kwargs):
 if sys.argv[3]=='True':real(*args,**kwargs)
 os._exit(73)
service._database_commit=stop
service.save(data['state'],data['values'])
"""
    proc=subprocess.run([sys.executable,'-B','-c',code,str(env.db.db_path),str(data),str(committed)],
        cwd=Path(__file__).resolve().parents[2],capture_output=True,timeout=30)
    assert proc.returncode==73,proc.stderr.decode(errors='replace')
    AdmissionService(env.db).recover(env.official,env.pending)
    after=env.db.get_drawing(did)
    assert after['drawing_no']==('AFTER-001' if committed else before['drawing_no'])
    assert Path(after['derived_file_path']).is_file()
    assert Path(before['source_file_path']).read_bytes()==b'ORIGINAL'
    assert Path(before['derived_file_path']).exists() is (not committed)



def test_workbench_confirm_renumber_admits_selected_only_despite_old_search_filter(library,isolated_workspace):
    from apps.desktop.main import create_application
    from tests.conftest import wait_review_ready
    env=library;cad,pdf=env.group()
    pdf_before=env.db.get_drawing(pdf)
    app,win,ctx=create_application(project_root=isolated_workspace,db_path=env.db.db_path,
        sandbox_dir=env.pending.parent,skip_first_run_dialog=True,argv=['rename-workbench'])
    try:
        ctx.pending_review_dir=env.pending;ctx.official_library_dir=env.official
        page=win.review_page
        page.drawing_search_edit.setText('GX-001');page.refresh(preferred_drawing_id=cad)
        assert page._current_drawing_id==cad
        assert wait_review_ready(page, app=app)
        page.drawing_no_edit.setText('NEW-005')
        # M4: confirm_and_save() may open the unified "入库前核对清单" dialog.
        # Drive the real acceptance button asynchronously; assertions and gate are unchanged.
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QMessageBox, QDialogButtonBox
        def _accept_conflict_dialog(attempt=0):
            dlg = QApplication.activeModalWidget()
            if dlg is None and attempt < 40:
                QTimer.singleShot(25, lambda: _accept_conflict_dialog(attempt + 1))
                return
            if dlg is None:
                return
            box = dlg.findChild(QDialogButtonBox)
            if box is not None:
                for button in box.buttons():
                    if "继续入库" in button.text():
                        button.click()
                        return
            if isinstance(dlg, QMessageBox):
                yes = dlg.button(QMessageBox.StandardButton.Yes)
                if yes is not None:
                    yes.click()
        QTimer.singleShot(30, _accept_conflict_dialog)
        assert page.confirm_and_save()
        # 入库走后台 FunctionWorker，等待落库完成
        from tests.conftest import pump_until
        assert pump_until(lambda: (env.db.get_drawing(cad) or {}).get('admission_status')=='approved',
                          timeout=20.0, app=app)
        updated=env.db.get_drawing(cad)
        assert updated['admission_status']=='approved' and updated['drawing_no']=='NEW-005'
        assert Path(updated['official_file_path']).name=='NEW-005.dwg'
        untouched=env.db.get_drawing(pdf)
        assert untouched['admission_status']=='pending_review'
        assert untouched['drawing_no']=='GX-001' and untouched['derived_file_path']==pdf_before['derived_file_path']
        assert Path(untouched['derived_file_path']).exists()
    finally:
        win.close();app.processEvents()
