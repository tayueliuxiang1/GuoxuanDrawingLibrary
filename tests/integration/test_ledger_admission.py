"""三方提交与中断恢复使用沙箱文件；Excel COM 在单独的真实副本验证。"""
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from core.admission import AdmissionService, AdmissionRecoveryError
from core.com_teardown import release_com_app, safe_gc_collect, safe_uninitialize
from core.database import DatabaseManager
from core.hashing import sha256_file
from modules import ledger_admission as ledger


@pytest.mark.parametrize(
    ("hresult", "recovers", "attempts", "sleeps", "last_progid"),
    [
        (-2146959355, True, 2, 1, "Excel.Application"),
        (-2146959355, False, 6, 3, "Ket.Application"),
        (-2147221164, False, 3, 0, "Ket.Application"),
    ],
)
def test_excel_startup_only_retries_server_execution_failure(
        monkeypatch, hresult, recovers, attempts, sleeps, last_progid):
    from unittest.mock import Mock

    import win32com.client
    from pywintypes import com_error

    error = com_error(hresult, "Excel startup failed", None, None)
    app = object()
    dispatch = Mock(side_effect=[error, app] if recovers else [error] * attempts)
    delay = Mock()
    monkeypatch.setattr(win32com.client, "DispatchEx", dispatch)
    monkeypatch.setattr(ledger, "sleep", delay)
    monkeypatch.setattr(ledger, "_excel_progid_used", "")

    if recovers:
        assert ledger._start_excel_application() is app
        assert ledger.excel_progid_used() == "Excel.Application"
    else:
        with pytest.raises(RuntimeError, match="既没有可用的 Microsoft Excel"):
            ledger._start_excel_application()

    assert dispatch.call_count == attempts
    assert delay.call_count == sleeps
    dispatch.assert_called_with(last_progid)


def test_excel_startup_falls_back_to_wps_when_excel_progid_missing(monkeypatch):
    """只装 WPS 时 Excel.Application 未注册，应自动回退到 KET.Application。"""
    from unittest.mock import Mock

    import win32com.client
    from pywintypes import com_error

    missing = com_error(-2147221164, "Invalid class string", None, None)
    app = object()
    dispatch = Mock(side_effect=[missing, app])
    delay = Mock()
    monkeypatch.setattr(win32com.client, "DispatchEx", dispatch)
    monkeypatch.setattr(ledger, "sleep", delay)
    monkeypatch.setattr(ledger, "_excel_progid_used", "")

    assert ledger._start_excel_application() is app
    assert dispatch.call_count == 2
    assert dispatch.call_args_list[0].args == ("Excel.Application",)
    assert dispatch.call_args_list[1].args == ("KET.Application",)
    assert delay.call_count == 0
    assert ledger.excel_progid_used() == "KET.Application"


def test_native_excel_appends_section_image_to_temporary_workbook(tmp_path):
    import pythoncom
    import win32com.client
    import xlrd
    from PIL import Image, ImageDraw
    path = tmp_path / "isolated-native-ledger.xls"
    pythoncom.CoInitialize()
    app = book = sheet = None
    try:
        app = win32com.client.DispatchEx("Excel.Application")
        app.Visible = False
        app.DisplayAlerts = False
        book = app.Workbooks.Add()
        sheet = book.Worksheets(1)
        sheet.Name = "总账"
        for column, header in enumerate(ledger.HEADERS, 1):
            sheet.Cells(1, column).Value2 = header
        sheet.Cells(2, 1).Value2 = 1
        sheet.Cells(2, 3).Value2 = "HISTORICAL-KEEP"
        sheet.Range("A3:O588").Interior.Color = 15790320
        sheet.Cells(519, 13).Value2 = "S"
        book.SaveAs(str(path), FileFormat=56)
        sheet = None
        book.Close(False)
        book = None
    finally:
        import gc
        sheet = None
        if book is not None:
            book.Close(False)
            book = None
        safe_gc_collect()
        if app is not None:
            release_com_app(app)
        safe_gc_collect()
        safe_uninitialize(pythoncom)
    png = tmp_path / "verified-section.png"
    image = Image.new("RGB", (200, 100), "white")
    ImageDraw.Draw(image).rectangle((10, 10, 190, 90), outline="black", width=3)
    image.save(png)
    receipt = ledger.append_native_xls(path,
        [None, "XL-CN2337", "XL-CN2337-09", "6063", None, 200, 100,
         None, None, "cad", None, None, None, None, "闭合截面"], png)
    assert receipt["row"] == 3
    result = xlrd.open_workbook(str(path))
    try:
        assert result.sheet_by_index(0).cell_value(1, 2) == "HISTORICAL-KEEP"
        assert result.sheet_by_index(0).cell_value(2, 2) == "XL-CN2337-09"
        assert result.sheet_by_index(0).cell_value(518, 12) == "S"
    finally:
        result.release_resources()
    old_sheets, old_streams = ledger.snapshot(path)
    receipt = ledger.append_native_xls(path,
        [None,"XL-CN2337","XL-CN2337-09","6063",None,200,100,
         6000,None,"pdf",None,None,None,None,None], png, supplement=True)
    assert receipt['row']==3 and receipt['values'][9]=='cad+pdf'
    new_sheets,new_streams=ledger.snapshot(path)
    assert old_streams==new_streams
    old_cells=old_sheets[0][1];new_cells=new_sheets[0][1]
    assert all(new_cells[k]==v for k,v in old_cells.items() if k!=(2,9))
    assert new_cells[2,14][1]=='闭合截面'
    with pytest.raises(ValueError,match='相同文件类别'):
        ledger.append_native_xls(path,
            [None,None,'XL-CN2337-09',None,None,None,None,None,None,'pdf',None,None,None,None,None],
            supplement=True)
    db=DatabaseManager(tmp_path/'native-admission.db');db.initialize()
    lib=db.create_library('NATIVE','原表补充验证',str(tmp_path))
    db.save_ledger_import(library_id=lib,workbook_path=str(path),workbook_sha256=sha256_file(path),
        drawing_dir_path=str(tmp_path),records=[],images=[],unlinked_files=[])
    pending,official=tmp_path/'PendingReview',tmp_path/'OfficialLibrary'
    pending.mkdir();official.mkdir()
    original=tmp_path/'source.pdf';original.write_bytes(b'SYNTHETIC ORIGINAL')
    staged=pending/'internal-id.pdf';staged.write_bytes(b'SYNTHETIC DERIVED')
    did=db.add_drawing_record(library_id=lib,source_name='native-test',source_file_path=str(original),
        source_sha256=sha256_file(original),derived_file_path=str(staged),derived_sha256=sha256_file(staged),
        staging_file_path=str(staged),file_format='pdf',layout_or_page='P1',drawing_no='XL-CN2337-09',
        is_countersigned=True,review_status='auto_confirmed')
    failures=[]
    assert db.promote_auto_confirmed(lib,official_library_dir=official,pending_review_dir=pending,
                                    failures=failures)==[did]
    assert not failures
    assert (official/'XL-CN2337-09会签.pdf').read_bytes()==b'SYNTHETIC DERIVED'
    assert not staged.exists() and original.read_bytes()==b'SYNTHETIC ORIGINAL'
    cells=ledger.snapshot(path)[0][0][1]
    assert cells[2,9][1]=='cad+pdf+会签版' and cells[2,14][1]=='闭合截面'
    business_rows = {
        r for (r, c), cell in cells.items()
        if c in (0, 1, 2) and cell[0] not in (0, 6) and str(cell[1] or "").strip()
    }
    assert business_rows == {0, 1, 2}  # 仍是原工作簿原行，不因格式空白单元格或孤立备注新增重复行。
    assert cells[518, 12][1] == "S"
    assert not list(tmp_path.glob('.guoxuan-ledger-*'))
    assert not Path(str(path)+'.guoxuan.lock').exists()
    with db.connect() as conn:
        indexed=conn.execute('SELECT * FROM ledger_records').fetchall()
    assert len(indexed)==1 and indexed[0]['category_hint']=='cad+pdf+会签版'


@pytest.fixture
def setup(tmp_path, monkeypatch):
    db = DatabaseManager(tmp_path / "test.db")
    db.initialize()
    lib = db.create_library("TEST", "隔离验证", str(tmp_path))
    target = tmp_path / "history.xls"
    target.write_bytes(b"OLD WORKBOOK")
    imported = db.save_ledger_import(library_id=lib, workbook_path=str(target),
        workbook_sha256=sha256_file(target), drawing_dir_path=str(tmp_path), records=[], images=[], unlinked_files=[])
    pending, official = tmp_path / "PendingReview", tmp_path / "OfficialLibrary"
    pending.mkdir()
    official.mkdir()
    original = tmp_path / "master.dwg"
    original.write_bytes(b"ORIGINAL")
    ids = []
    for ext, cs in (("dwg", False), ("pdf", False), ("pdf", True)):
        p = pending / (str(len(ids)) + "." + ext)
        p.write_bytes(p.name.encode())
        ids.append(db.add_drawing_record(library_id=lib, source_name="test",
            source_file_path=str(original), source_sha256=sha256_file(original),
            derived_file_path=str(p), derived_sha256=sha256_file(p), staging_file_path=str(p),
            file_format=ext, layout_or_page="Model", drawing_no="XL-CN2337-09",
            is_countersigned=cs, review_status="pending_review"))
    db.link_drawing_group(ids, expected_versions={i: db.get_drawing(i)["version"] for i in ids})
    @contextmanager
    def lock(_):
        yield
    monkeypatch.setattr(ledger, "workbook_lock", lock)
    def append(path, values, section_image=None, *, supplement=False):
        assert supplement
        path.write_bytes(b"NEW WORKBOOK:" + json.dumps(values, ensure_ascii=False).encode())
        return {"sheet": "Sheet1", "row": 632, "mould_number": values[2]}
    monkeypatch.setattr(ledger, "append_native_xls", append)
    def approve():
        return db.approve_drawing_admission(ids[0], new_drawing_no="XL-CN2337-09",
            official_library_dir=official, pending_review_dir=pending,
            drawing_title="型材", manual_confirmed_material="6063")
    return db, target, pending, official, ids, approve


def test_group_appends_one_row_and_stores_receipt(setup):
    db, target, pending, official, ids, approve = setup
    approve()
    assert target.read_bytes().startswith(b"NEW WORKBOOK:")
    values = json.loads(target.read_bytes().split(b":", 1)[1])
    assert values[1:4] == ["XL-CN2337", "XL-CN2337-09", "6063"]
    assert values[5:7] == [None, None]
    assert values[9] == "cad+pdf+会签版"
    assert values[14] is None  # 名称、备注和识别提示不自动填入备注列。
    assert not list(pending.iterdir()) and len(list(official.iterdir())) == 3
    assert len({json.loads(db.get_drawing(i)["metadata_json"])["ledger_admission"]["operation_id"] for i in ids}) == 1
    # 已入库直接编辑不追加、不重命名历史文件。
    before = target.read_bytes()
    approve()
    assert target.read_bytes() == before


def test_admission_uses_current_library_ledger_after_other_library_edit(setup, tmp_path):
    db, target, _, official, ids, approve = setup
    other = db.create_library("OTHER", "另一图库", str(tmp_path))
    other_book = tmp_path / "other.xls"
    other_book.write_bytes(b"OTHER WORKBOOK")
    old_id = db.save_ledger_import(
        library_id=other, workbook_path=str(other_book), workbook_sha256=sha256_file(other_book),
        drawing_dir_path=str(official), records=[], images=[], unlinked_files=[],
    )
    with db.connect() as conn:
        conn.execute("UPDATE ledger_imports SET updated_at='2099-01-01' WHERE id=?", (old_id,))

    assert db.get_latest_ledger_import()["id"] == old_id
    approve()
    assert target.read_bytes().startswith(b"NEW WORKBOOK:")
    assert other_book.read_bytes() == b"OTHER WORKBOOK"
    receipt = json.loads(db.get_drawing(ids[0])["metadata_json"])["ledger_admission"]
    assert Path(receipt["workbook"]) == target


def test_excel_failure_stops_before_any_file_move(setup, monkeypatch):
    db, target, pending, official, ids, approve = setup
    def fail(*args, **kwargs):
        raise PermissionError("Excel 被占用")
    monkeypatch.setattr(ledger, "append_native_xls", fail)
    with pytest.raises(PermissionError):
        approve()
    assert target.read_bytes() == b"OLD WORKBOOK"
    assert len(list(pending.iterdir())) == 3 and not list(official.iterdir())
    assert all(db.get_drawing(i)["admission_status"] != "approved" for i in ids)


def test_official_title_material_edit_keeps_files_and_complete_history(setup):
    db, target, pending, official, ids, approve = setup
    approve()
    ledger_before = target.read_bytes()
    paths_before = sorted(p.name for p in official.iterdir())
    db.approve_drawing_admission(ids[0], new_drawing_no="XL-CN2337-10",
        official_library_dir=official, pending_review_dir=pending,
        drawing_title="修改后的名称", manual_confirmed_material="6061", reviewer="reviewer-A")
    row = db.get_drawing(ids[0])
    history = json.loads(row["metadata_json"])["change_history"][-1]
    assert history["changes"]["drawing_title"] == {"old": "型材", "new": "修改后的名称"}
    assert history["changes"]["material"] == {"old": "6063", "new": "6061"}
    assert history["changes"]["drawing_no"] == {"old": "XL-CN2337-09", "new": "XL-CN2337-10"}
    assert history["operator"] == "reviewer-A" and history["machine_name"] and history["changed_at"]
    assert row["admission_status"] == "approved"
    assert target.read_bytes() == ledger_before
    assert sorted(p.name for p in official.iterdir()) == paths_before


def test_db_failure_after_excel_replace_restores_everything(setup, monkeypatch):
    db, target, pending, official, ids, approve = setup
    def fail(*args):
        raise RuntimeError("DB failed")
    monkeypatch.setattr(AdmissionService, "_commit", fail)
    with pytest.raises(RuntimeError, match="DB failed"):
        approve()
    assert target.read_bytes() == b"OLD WORKBOOK"
    assert len(list(pending.iterdir())) == 3 and not list(official.iterdir())
    assert all(db.get_drawing(i)["admission_status"] != "approved" for i in ids)


def test_power_loss_before_db_commit_recovered_without_excel(setup, monkeypatch):
    db, target, pending, official, ids, approve = setup
    def crash(*args):
        raise SystemExit("abrupt stop")
    monkeypatch.setattr(AdmissionService, "_commit", crash)
    with pytest.raises(SystemExit):
        approve()
    assert target.read_bytes().startswith(b"NEW")
    assert len(list(official.iterdir())) == 3
    db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending)
    assert target.read_bytes() == b"OLD WORKBOOK"
    assert len(list(pending.iterdir())) == 3 and not list(official.iterdir())


def test_power_loss_after_db_commit_keeps_excel_and_files(setup, monkeypatch):
    db, target, pending, official, ids, approve = setup
    real = AdmissionService._commit
    def crash(self, *args):
        real(self, *args)
        raise SystemExit("after commit")
    monkeypatch.setattr(AdmissionService, "_commit", crash)
    with pytest.raises(SystemExit):
        approve()
    db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending)
    assert target.read_bytes().startswith(b"NEW")
    assert len(list(official.iterdir())) == 3 and not list(pending.iterdir())
    assert all(db.get_drawing(i)["admission_status"] == "approved" for i in ids)


def test_external_excel_change_after_crash_is_never_overwritten(setup, monkeypatch):
    db, target, pending, official, ids, approve = setup
    monkeypatch.setattr(AdmissionService, "_commit", lambda *args: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        approve()
    target.write_bytes(b"USER EDITED WORKBOOK")
    with pytest.raises(AdmissionRecoveryError, match="外部修改"):
        db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending)
    assert target.read_bytes() == b"USER EDITED WORKBOOK"
    with pytest.raises(AdmissionRecoveryError):
        approve()


def test_workbook_lock_failure_stops_group(setup, monkeypatch):
    _, target, pending, official, _, approve = setup
    @contextmanager
    def fail(_):
        raise PermissionError("locked")
        yield
    monkeypatch.setattr(ledger, "workbook_lock", fail)
    with pytest.raises(PermissionError):
        approve()
    assert target.read_bytes() == b"OLD WORKBOOK"
    assert len(list(pending.iterdir())) == 3 and not list(official.iterdir())


def test_ledger_path_tampering_blocks_recovery(setup, monkeypatch):
    db, target, pending, official, ids, approve = setup
    monkeypatch.setattr(AdmissionService, "_commit", lambda *args: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit):
        approve()
    path = next(AdmissionService(db).journal_dir.glob("*.json"))
    data = json.loads(path.read_text(encoding="utf-8"))
    data["ledger"]["backup"] = str(target)
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AdmissionRecoveryError, match="副本路径"):
        db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending)


def test_crash_between_two_ledger_renames_restores_missing_target(setup, monkeypatch):
    from core import admission
    db, target, pending, official, ids, approve = setup
    real = admission.move_no_replace
    def crash(src, dst):
        real(src, dst)
        if dst.name == "displaced.xls":
            raise SystemExit("between renames")
    monkeypatch.setattr(admission, "move_no_replace", crash)
    with pytest.raises(SystemExit):
        approve()
    assert not target.exists()
    monkeypatch.setattr(admission, "move_no_replace", real)
    db.recover_admission_operations(official_library_dir=official, pending_review_dir=pending)
    assert target.read_bytes() == b"OLD WORKBOOK"
    assert len(list(pending.iterdir())) == 3 and not list(official.iterdir())


def test_approval_after_rollback_can_retry_once(setup, monkeypatch):
    db, target, pending, official, ids, approve = setup
    real = AdmissionService._commit
    monkeypatch.setattr(AdmissionService, "_commit", lambda *args: (_ for _ in ()).throw(RuntimeError("once")))
    with pytest.raises(RuntimeError):
        approve()
    monkeypatch.setattr(AdmissionService, "_commit", real)
    approve()
    assert db.get_drawing(ids[0])["admission_status"] == "approved"
    assert target.read_bytes().count(b"NEW WORKBOOK:") == 1


def test_real_windows_office_write_handle_blocks_lock(tmp_path):
    import win32con
    import win32file
    target = tmp_path / "occupied.xls"
    target.write_bytes(b"OLD")
    handle = win32file.CreateFile(str(target), win32con.GENERIC_READ | win32con.GENERIC_WRITE,
        win32con.FILE_SHARE_READ, None, win32con.OPEN_EXISTING, 0, None)
    try:
        with pytest.raises(Exception):
            with ledger.workbook_lock(target):
                pytest.fail("不应取得已被 Office 写入者占用的总账")
    finally:
        handle.Close()
    assert target.read_bytes() == b"OLD"


def test_real_windows_ledger_mutex_blocks_second_writer(tmp_path):
    target = tmp_path / "shared.xls"
    target.write_bytes(b"OLD")
    with ledger.ledger_mutex(target):
        with pytest.raises(Exception):
            with ledger.ledger_mutex(target):
                pytest.fail("不应允许第二个写入者")



def existing_sheet(values):
    cells={(r,c):(1,value,[]) for r,row in enumerate([ledger.HEADERS,values])
           for c,value in enumerate(row) if value not in (None,'')}
    return [('总账',cells,[])]


def test_supplement_same_number_different_role_preserves_old_values():
    old=[1,'GX','GX-01','6063',None,100,50,None,None,'dwg',None,None,None,None,'历史备注']
    incoming=[None,'GX','GX-01','6063',None,100.0,None,6000,None,'pdf',None,None,None,None,None]
    values,options=ledger.supplement_existing(existing_sheet(old),incoming)
    assert values[0]==1 and values[14]=='历史备注' and values[6]==50
    assert values[7]==6000 and values[9]=='cad+pdf'
    assert options=={'edit_sheet':'总账','edit_row':2,'edit_columns':{7,9}}


@pytest.mark.parametrize('role,material,width', [('cad','6063',100),('pdf','6061',100),('pdf','6063',101)])
def test_supplement_rejects_same_role_or_conflicting_business_fields(role,material,width):
    old=[1,'GX','GX-01','6063',None,100,None,None,None,'cad',None,None,None,None,None]
    new=list(old); new[0]=None; new[3]=material; new[5]=width; new[9]=role
    with pytest.raises(ValueError):ledger.supplement_existing(existing_sheet(old),new)


def test_supplement_rejects_multiple_rows_with_same_number():
    old=[1,'GX','GX-01',None,None,None,None,None,None,'cad',None,None,None,None,None]
    sheets=existing_sheet(old)
    sheets[0][1][2,2]=(1,'gx-01',[])
    new=list(old);new[9]='pdf'
    with pytest.raises(ValueError,match='多行'):ledger.supplement_existing(sheets,new)



def test_admission_leaves_unverified_legacy_annotation_maxima_blank(setup):
    db,target,pending,official,ids,approve=setup
    row=db.get_drawing(ids[0]);meta=json.loads(row['metadata_json'])
    meta['recognition_evidence']={'profile_dimensions':{'schema':1,
        'dimension_rule':'max_subject_annotations_v1','insunits':1,'width_mm':None,'height_mm':None,
        'annotation_maxima':{'width_mm':27,'height_mm':76},'reason':'插入单位为英制、绘图环境为公制'}}
    with db.connect() as conn:conn.execute('UPDATE drawings SET metadata_json=? WHERE id=?',(json.dumps(meta),ids[0]))
    approve()
    values=json.loads(target.read_bytes().split(b':',1)[1])
    assert values[5:7] == [None,None]
    receipt=json.loads(db.get_drawing(ids[0])['metadata_json'])['ledger_admission']
    assert receipt['dimensions']['width_mm'] is None and receipt['dimensions']['height_mm'] is None
    assert '宽高待核对' in receipt['dimensions']['note']


def test_admission_writes_verified_overall_annotations_as_mm(setup):
    from modules.profile_dimensions import DIMENSION_RULE

    db,target,_,_,ids,approve=setup
    row=db.get_drawing(ids[0])
    meta=json.loads(row['metadata_json'])
    meta['recognition_evidence']={'profile_dimensions':{
        'schema':1,'dimension_rule':DIMENSION_RULE,'insunits':4,
        'source_sha256':row['derived_sha256'],'subject_verified':True,
        'subject_bbox':[0,0,27,76],
        'annotation_maxima':{'width_mm':27,'height_mm':76},
        'width_mm':27,'height_mm':76,
        'selected_annotations':{
            'width_mm':{'value_mm':27,'text':'27','handle':'10','p1':[0,0],'p2':[27,0]},
            'height_mm':{'value_mm':76,'text':'76','handle':'11','p1':[0,0],'p2':[0,76]},
        },
    }}
    with db.connect() as conn:
        conn.execute('UPDATE drawings SET metadata_json=? WHERE id=?',(json.dumps(meta),ids[0]))
    approve()
    values=json.loads(target.read_bytes().split(b':',1)[1])
    assert values[5:7]==[27,76]
    receipt=json.loads(db.get_drawing(ids[0])['metadata_json'])['ledger_admission']
    assert receipt['dimensions']['width_mm']==27 and receipt['dimensions']['height_mm']==76
    assert '宽高来源' in receipt['dimensions']['note']


def test_native_excel_survives_duplicate_section_shape_name(tmp_path):
    """总账里已存在同名图形时仍能插图。

    复现「新增截面图锚点验证失败」：Excel 允许新图形赋已存在的名字，
    之后 Shapes.Item(name) 只会返回旧图形，按名字回读锚点就校验到别的行。
    总账多轮增删行后行号会被复用，重名必然出现。
    """
    import pythoncom
    import win32com.client
    from PIL import Image, ImageDraw

    path = tmp_path / "duplicate-name-ledger.xls"
    png = tmp_path / "sec.png"
    image = Image.new("RGB", (200, 100), "white")
    ImageDraw.Draw(image).rectangle((10, 10, 190, 90), outline="black", width=3)
    image.save(png)

    pythoncom.CoInitialize()
    app = book = sheet = None
    try:
        app = win32com.client.DispatchEx("Excel.Application")
        app.Visible = False
        app.DisplayAlerts = False
        book = app.Workbooks.Add()
        sheet = book.Worksheets(1)
        sheet.Name = "总账"
        for column, header in enumerate(ledger.HEADERS, 1):
            sheet.Cells(1, column).Value2 = header
        sheet.Cells(2, 1).Value2 = 1
        sheet.Cells(2, 3).Value2 = "HISTORICAL-KEEP"
        # 第 9 行放一个占用 GX_SECTION_3 这个名字的旧图（模拟行号复用后的遗留图形）
        sheet.Shapes.AddPicture(str(png), False, True, 10, 120, 40, 20).Name = "GX_SECTION_3"
        book.SaveAs(str(path), FileFormat=56)
        sheet = None
        book.Close(False)
        book = None
    finally:
        import gc
        sheet = None
        if book is not None:
            book.Close(False)
            book = None
        safe_gc_collect()
        if app is not None:
            release_com_app(app)
        safe_gc_collect()
        safe_uninitialize(pythoncom)

    receipt = ledger.append_native_xls(path,
        [None, "XL-CN2337", "XL-CN2337-09", "6063", None, 200, 100,
         None, None, "cad", None, None, None, None, "闭合截面"], png)

    assert receipt["row"] == 3
    assert receipt["section_inserted"] is True
    # 不能沿用被占用的名字，否则回读拿到的是旧图
    assert receipt["section_shape_name"] == "GX_SECTION_3_2"
