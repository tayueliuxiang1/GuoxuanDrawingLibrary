import json
from pathlib import Path

import pytest
import xlrd

from core.com_teardown import release_com_app, safe_uninitialize
from core.database import DatabaseManager
from core.hashing import sha256_file
from core.ledger_editor import LedgerEditorService
from modules.ledger_admission import HEADERS

from tests.conftest import act_on_modal, pump_until, wait_review_ready


@pytest.fixture
def ledger_save_confirmation(monkeypatch):
    """明确模拟第二层确认的选择，避免字段窗口保存后等待人工点击。"""
    from apps.desktop.views import workflow_actions

    confirmation = {"accepted": True, "calls": []}

    def confirm(parent, title, summary, details="", execute_text="确认执行"):
        confirmation["calls"].append({
            "parent": parent,
            "title": title,
            "summary": summary,
            "details": details,
            "execute_text": execute_text,
        })
        return confirmation["accepted"]

    monkeypatch.setattr(workflow_actions, "confirm_action", confirm)
    return confirmation


def native_workbook(path):
    import pythoncom
    import win32com.client
    from PIL import Image, ImageDraw
    png=path.with_suffix('.png');image=Image.new('RGB',(100,60),'white')
    ImageDraw.Draw(image).rectangle((5,5,95,55),outline='black',width=2);image.save(png)
    pythoncom.CoInitialize();app=book=sheet=None
    try:
        app=win32com.client.DispatchEx('Excel.Application');app.Visible=False;app.DisplayAlerts=False
        book=app.Workbooks.Add();sheet=book.Worksheets(1);sheet.Name='总账'
        for c,h in enumerate(HEADERS,1):sheet.Cells(1,c).Value2=h
        sheet.Cells(2,1).Value2=1;sheet.Cells(2,2).Value2='GX';sheet.Cells(2,3).Value2='GX-001'
        sheet.Cells(2,4).Value2='6063';sheet.Cells(2,15).Value2='旧备注'
        sheet.Cells(5,17).Formula='=2+3'
        sheet.Rows(2).RowHeight=60
        anchor=sheet.Cells(2,5)
        sheet.Shapes.AddPicture(str(png),False,True,anchor.Left+2,anchor.Top+2,40,30).Name='KEEP_SECTION'
        book.SaveAs(str(path),FileFormat=56);book.Close(False);book=sheet=anchor=None
    finally:
        if book is not None:book.Close(False)
        release_com_app(app)
        safe_uninitialize(pythoncom)


def test_native_row_edit_append_and_database_failure_rollback(tmp_path,isolated_workspace,ledger_save_confirmation):
    path=tmp_path/'ledger.xls';native_workbook(path)
    db=DatabaseManager(tmp_path/'editor.db');db.initialize();lib=db.create_library('EDIT','编辑',str(tmp_path))
    iid=db.save_ledger_import(library_id=lib,workbook_path=str(path),workbook_sha256=sha256_file(path),
        drawing_dir_path=str(tmp_path),records=[{'sheet_name':'总账','row_index':2,'raw_drawing_no':'GX-001',
        'normalized_drawing_no':'GX-001','material':'6063','raw_fields_json':json.dumps({'模具编号':'GX-001'})}],
        images=[],unlinked_files=[])
    with db.connect() as c:rid=c.execute('select id from ledger_records').fetchone()[0]
    service=LedgerEditorService(db);state=service.load(record_id=rid);values=list(state['values'])
    values[0]=9;values[1]='NEW';values[2]='NEW-002';values[3]='6061';values[5]=125.5;values[6]=50
    values[7]=6000;values[8]='物料-01';values[9]='cad+pdf';values[10]='可用';values[11]='A区'
    values[12]='兼容';values[13]='型材';values[14]='新备注'
    service.save(state,values)
    book=xlrd.open_workbook(str(path));sheet=book.sheet_by_name('总账')
    assert sheet.cell_value(1,2)=='NEW-002' and sheet.cell_value(1,5)==125.5
    assert sheet.cell_value(1,11)=='A区' and sheet.cell_value(4,16)==5
    book.release_resources()
    assert db.get_ledger_record_detail(rid)['material']=='6061'
    state=service.load(record_id=rid);saved=path.read_bytes()
    path.write_bytes(saved+b'EXTERNAL CHANGE')
    with pytest.raises(ValueError,match='其他程序修改'):
        service.save(state,list(state['values']))
    path.write_bytes(saved)
    import win32file,win32con
    handle=win32file.CreateFile(str(path),win32con.GENERIC_READ|win32con.GENERIC_WRITE,
        win32con.FILE_SHARE_READ,None,win32con.OPEN_EXISTING,0,None)
    try:
        with pytest.raises(Exception):service.save(state,list(state['values']))
    finally:handle.Close()
    assert path.read_bytes()==saved
    state=service.load(record_id=rid);before=sha256_file(path);versions=state['record']['updated_at']
    values=list(state['values']);values[3]='FAIL-MATERIAL'
    original_commit=service._database_commit
    service._database_commit=lambda *a: (_ for _ in ()).throw(RuntimeError('DB COMMIT failure'))
    with pytest.raises(RuntimeError,match='DB COMMIT'):
        service.save(state,values)
    assert sha256_file(path)==before
    assert db.get_ledger_record_detail(rid)['updated_at']==versions
    service._database_commit=original_commit
    original=tmp_path/'original.dwg';original.write_bytes(b'ORIGINAL')
    official=tmp_path/'official.dwg';official.write_bytes(b'OFFICIAL')
    did=db.add_drawing_record(library_id=lib,source_name='test',source_file_path=str(original),
        source_sha256=sha256_file(original),derived_file_path=str(official),derived_sha256=sha256_file(official),
        official_file_path=str(official),file_format='dwg',layout_or_page='Model',drawing_no='NEW-003',
        drawing_title='旧名称',review_status='confirmed',admission_status='approved',
        metadata_json=json.dumps({'recognition_evidence':{'extracted_material':'6063','material_variants':['6063']}}))
    state=service.load(drawing_id=did);assert state['row'] is None
    values=list(state['values']);values[0]=42;values[3]='6005';values[11]='B区'
    result=service.save(state,values,title='新名称')
    assert result['new_row'] and db.get_drawing(did)['admission_status']=='approved'
    state=service.load(drawing_id=did);assert state['row'] and state['values'][0]==42
    assert state['record']['matched_file_count']==1 and state['record']['match_status']=='已匹配'
    assert state['record']['links'][0]['extracted_material']=='6063'
    values=list(state['values']);values[14]='再次编辑'
    service.save(state,values,title='再改名称')
    assert service.load(drawing_id=did)['row']==state['row']
    assert original.read_bytes()==b'ORIGINAL' and official.read_bytes()==b'OFFICIAL'
    from apps.desktop.main import create_application
    app,win,ctx=create_application(project_root=isolated_workspace,db_path=db.db_path,
        sandbox_dir=isolated_workspace/'sandbox',skip_first_run_dialog=True,argv=['official-editor'])
    try:
        win.show();win.navigate_to('review')
        page=win.review_page;page.set_batch_scope('',target_drawing_id=did,status_filter='approved')
        wait_review_ready(page, app=app)
        from modules.ledger_admission import append_native_xls
        external=list(state['values']);external[3]='6061'
        append_native_xls(path,external,edit_sheet='总账',edit_row=state['row'],edit_columns={3})
        # 外部修改 Excel 后，审核页哈希已过期；按守卫提示重新读取，并让材质控件反映重开后的外部值。
        page.refresh(preferred_drawing_id=did)
        wait_review_ready(page, app=app)
        page.material_edit.setText('6061')
        page.drawing_title_edit.setText('界面修改名称')
        assert page.confirm_and_save()
        assert pump_until(lambda: db.get_drawing(did)['drawing_title']=='界面修改名称', timeout=20.0, app=app)
        assert db.get_drawing(did)['drawing_title']=='界面修改名称'
        assert json.loads(db.get_drawing(did)['metadata_json'])['manual_confirmed_material']=='6061'
        external[3]='6060'
        append_native_xls(path,external,edit_sheet='总账',edit_row=state['row'],edit_columns={3})
        page.drawing_title_edit.setText('弹窗保留名称');page.material_edit.setText('6063-T6')
        assert not page.confirm_and_save()
        assert page.material_edit.text()=='6063-T6'
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication,QFormLayout,QDialogButtonBox
        from apps.desktop.views.ledger_editor import edit_information
        checked={}
        pending_state=LedgerEditorService(ctx.db).load(drawing_id=did)
        overrides={'title':'弹窗保留名称','fields':{3:'6063-T6'},'versions':pending_state['versions']}
        def confirm_modal(dialog):
            try:
                form=dialog.findChild(QFormLayout)
                fields={form.itemAt(i,QFormLayout.LabelRole).widget().text():form.itemAt(i,QFormLayout.FieldRole).widget()
                        for i in range(form.rowCount())}
                checked['title']=fields['图纸名称'].text();checked['material']=fields['材质'].text()
                fields['总宽（MM）'].setText('321')
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Save).click()
            except Exception as exc:
                checked['error']=str(exc);dialog.reject()
        QTimer.singleShot(30, lambda: edit_information(ctx, page, drawing_id=did, overrides=overrides))
        act_on_modal(app, confirm_modal)
        assert 'error' not in checked and checked=={'title':'弹窗保留名称','material':'6063-T6'}
        assert len(ledger_save_confirmation['calls']) == 1
        confirmation = ledger_save_confirmation['calls'][0]
        assert confirmation['title'] == '保存前核对字段差异'
        assert confirmation['execute_text'] == '确认保存'
        assert str(path) in confirmation['summary']
        assert all(field in confirmation['details'] for field in ('图纸名称', '材质', '总宽（MM）'))
        assert '321' in confirmation['details']
        assert db.get_drawing(did)['drawing_title']=='弹窗保留名称'
        book_read=xlrd.open_workbook(str(path))
        assert book_read.sheet_by_name('总账').cell_value(state['row']-1,3)=='6063-T6'
        assert book_read.sheet_by_name('总账').cell_value(state['row']-1,14)=='再次编辑'
        book_read.release_resources()
        assert db.get_drawing(did)['official_file_path']==str(official)
        # 模态框保存改了图纸版本，审核页缓存的 group versions 已过期；
        # 必须重新 refresh 让页面读取最新版本快照，否则字段读取会因版本不符失败、ready 恒为 False。
        page.refresh(preferred_drawing_id=did)
        assert wait_review_ready(page, app=app)
        page.drawing_no_edit.setText('NEW-004')
        assert page.confirm_and_save()
        renamed=tmp_path/'NEW-004.dwg'
        # 改名在保存 worker 成功回调里异步执行，等待文件落地产物出现。
        assert pump_until(lambda: renamed.exists(), timeout=20.0, app=app)
        assert renamed.read_bytes()==b'OFFICIAL' and not official.exists()
        assert original.read_bytes()==b'ORIGINAL'
        assert pump_until(lambda: db.get_drawing(did)['official_file_path']==str(renamed), timeout=20.0, app=app)
        assert db.get_drawing(did)['official_file_path']==str(renamed)
        updated=service.load(drawing_id=did)
        assert updated['row']==state['row'] and updated['values'][2]=='NEW-004'
        assert updated['record']['links'][0]['file_path']==str(renamed)
    finally:
        win.close();app.processEvents()
    # 原截图对象及外部公式仍然存在，修改过程没有替换截图列。
    import pythoncom,win32com.client
    pythoncom.CoInitialize();app=book=None
    try:
        app=win32com.client.DispatchEx('Excel.Application');app.Visible=False;app.DisplayAlerts=False
        book=app.Workbooks.Open(str(path),ReadOnly=True,UpdateLinks=0)
        assert book.Worksheets('总账').Shapes.Item('KEEP_SECTION').TopLeftCell.Column==5
        assert book.Worksheets('总账').Cells(5,17).Formula=='=2+3'
        book.Close(False);book=None
    finally:
        if book is not None:book.Close(False)
        release_com_app(app)
        safe_uninitialize(pythoncom)


def test_blocked_information_is_draft_and_never_admitted(tmp_path):
    db=DatabaseManager(tmp_path/'draft.db');db.initialize();lib=db.create_library('DRAFT','草稿',str(tmp_path))
    original=tmp_path/'master.dwg';original.write_bytes(b'ORIGINAL')
    did=db.add_drawing_record(library_id=lib,source_name='test',source_file_path=str(original),
        source_sha256=sha256_file(original),derived_file_path='',derived_sha256='',file_format='dwg',
        layout_or_page='Model',drawing_no='',review_status='review_blocked',
        metadata_json=json.dumps({'m3_proposed_drawing_no':'GX-001','recognition_evidence':{'extracted_material':'6063'}}))
    service=LedgerEditorService(db);state=service.load(drawing_id=did);values=list(state['values'])
    values[3]='6061';values[5]=123
    result=service.save(state,values,title='人工名称')
    row=db.get_drawing(did);meta=json.loads(row['metadata_json'])
    assert result['draft'] and not result['excel_synced']
    assert row['review_status']=='review_blocked' and row['drawing_no']==''
    assert row['drawing_title']=='人工名称' and meta['manual_confirmed_material']=='6061'
    assert meta['recognition_evidence']['extracted_material']=='6063'
    assert meta['ledger_draft_fields']['总宽（MM）']==123
    with pytest.raises(ValueError,match='发生变化'):
        service.save(state,values,title='旧版本不覆盖')


@pytest.mark.parametrize('committed',[False,True])
def test_ledger_edit_process_interruption_recovers(tmp_path,committed):
    import subprocess,sys
    from core.admission import AdmissionService
    db=DatabaseManager(tmp_path/'recover.db');db.initialize();lib=db.create_library('REC','恢复',str(tmp_path))
    path=tmp_path/'ledger.xls';path.write_bytes(b'OLD')
    iid=db.save_ledger_import(library_id=lib,workbook_path=str(path),workbook_sha256=sha256_file(path),
        drawing_dir_path=str(tmp_path),records=[],images=[],unlinked_files=[])
    state={'drawing':None,'record':None,'imported':db.get_ledger_import(iid),'target':str(path),
           'sheet':'总账','row':None,'hash':sha256_file(path),'values':[None]*15,'title':None,'versions':{}}
    p=tmp_path/'state.json';p.write_text(json.dumps(state),encoding='utf-8')
    code='''
import json,sys,os
from pathlib import Path
from core.database import DatabaseManager
from core.ledger_editor import LedgerEditorService
from modules import ledger_admission as ledger
db=DatabaseManager(sys.argv[1]);state=json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
service=LedgerEditorService(db)
def append(path,values):
 Path(path).write_bytes(b'NEW')
 return {'sheet':'总账','row':2,'mould_number':values[2]}
ledger.append_native_xls=append
real=service._database_commit
def commit(*args):
 if sys.argv[3]=='True':real(*args)
 os._exit(74)
service._database_commit=commit
values=[None]*15;values[2]='GX-REC-001';service.save(state,values)
'''
    proc=subprocess.run([sys.executable,'-B','-c',code,str(db.db_path),str(p),str(committed)],
        cwd=Path(__file__).resolve().parents[2],capture_output=True,timeout=20)
    assert proc.returncode==74,proc.stderr.decode(errors='replace')
    AdmissionService(db).recover()
    assert path.read_bytes()==(b'NEW' if committed else b'OLD')
    assert AdmissionService(db).recover()==[]


@pytest.mark.parametrize('confirm_save', [False, True], ids=['cancel-difference-confirmation', 'accept-difference-confirmation'])
def test_review_blocked_name_and_material_have_explicit_draft_save(isolated_workspace,ledger_save_confirmation,confirm_save):
    from apps.desktop.main import create_application
    app,win,ctx=create_application(project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db",skip_first_run_dialog=True,argv=['draft-editor'])
    try:
        p=isolated_workspace/'original_dataset/master.dwg';p.write_bytes(b'ORIGINAL')
        did=ctx.db.add_drawing_record(library_id=ctx.active_library_id,source_name='test',source_file_path=str(p),
            source_sha256=sha256_file(p),derived_file_path='',derived_sha256='',file_format='dwg',layout_or_page='Model',
            drawing_no='',review_status='review_blocked',metadata_json=json.dumps({'m3_proposed_drawing_no':'GX-DRAFT-001',
                'recognition_evidence':{'extracted_material':'6063','extracted_title':'识别名称'}}))
        win.show();win.navigate_to('review');page=win.review_page
        page.refresh(preferred_drawing_id=did)
        wait_review_ready(page, app=app)
        assert not page.drawing_title_edit.isReadOnly() and not page.material_edit.isReadOnly()
        assert page.drawing_no_edit.isReadOnly() and not page.confirm_btn.isEnabled()
        page.drawing_title_edit.setText('人工修订名称');page.material_edit.setText('6061-T6')
        assert page.save_information()
        pump_until(lambda: ctx.db.get_drawing(did)['drawing_title']=='人工修订名称', app=app)
        record=ctx.db.get_drawing(did)
        assert record['drawing_title']=='人工修订名称' and record['review_status']=='review_blocked'
        assert json.loads(record['metadata_json'])['manual_confirmed_material']=='6061-T6'
        # 第一次保存会触发异步 refresh；等它完成后再清空，避免被刷新覆盖输入。
        wait_review_ready(page, app=app)
        page.drawing_title_edit.clear();page.material_edit.clear()
        assert page.save_information()
        assert page.drawing_title_edit.text()=='' and page.material_edit.text()==''
        # 第二次内联保存也是异步的；等它落库再取基线，否则外层取消断言会看到它继续写入。
        assert pump_until(lambda: ctx.db.get_drawing(did)['drawing_title']=='', app=app)
        wait_review_ready(page, app=app)
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication,QFormLayout,QDialogButtonBox
        from apps.desktop.views.ledger_editor import edit_information
        checked={}
        before_confirmation = ctx.db.get_drawing(did)
        ledger_save_confirmation['accepted'] = confirm_save
        def fill_dialog(dialog):
            try:
                form=dialog.findChild(QFormLayout)
                fields={form.itemAt(i,QFormLayout.LabelRole).widget().text():
                        form.itemAt(i,QFormLayout.FieldRole).widget() for i in range(form.rowCount())}
                checked['labels']=set(fields)
                fields['总宽（MM）'].setText('88.5')
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Save).click()
                if not confirm_save:
                    # 第二层取消后第一层必须保持打开，且保留输入供继续编辑。
                    checked['retained_width'] = fields['总宽（MM）'].text()
                    checked['still_open'] = dialog.isVisible()
                    dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Cancel).click()
            except Exception as exc:
                checked['error']=str(exc);dialog.reject()
        QTimer.singleShot(30, lambda: edit_information(ctx, page, drawing_id=did))
        assert act_on_modal(app, fill_dialog)
        assert 'error' not in checked
        assert set(HEADERS)-{'截面图'} <= checked['labels'] and '截面图' not in checked['labels']
        assert len(ledger_save_confirmation['calls']) == 1
        confirmation = ledger_save_confirmation['calls'][0]
        assert confirmation['title'] == '保存前核对字段差异'
        assert confirmation['execute_text'] == '确认保存'
        assert '不正式入库、不写 Excel' in confirmation['summary']
        assert '总宽（MM）' in confirmation['details'] and '88.5' in confirmation['details']
        if confirm_save:
            assert json.loads(ctx.db.get_drawing(did)['metadata_json'])['ledger_draft_fields']['总宽（MM）']==88.5
            # 模态框保存后由本页面重新拉取异步宽高标签，等待标签从“正在读取”落到最终值。
            page.refresh(preferred_drawing_id=did)
            assert pump_until(lambda: '88.5' in page.profile_dimensions_lbl.text(), app=app)
        else:
            assert checked['retained_width'] == '88.5' and checked['still_open']
            assert ctx.db.get_drawing(did) == before_confirmation
        assert not page.submit_review('confirmed','confirm')
    finally:
        win.close();app.processEvents()
