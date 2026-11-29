"""受控版本替换契约；临时文件与伪总账，不使用真实图库或 Office。"""
from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.database import DatabaseManager
from core.hashing import sha256_file
from core.drawing_replacement import DrawingReplacementService
from modules import ledger_admission as ledger
from modules.profile_dimensions import DIMENSION_RULE


@pytest.fixture
def versions(tmp_path,monkeypatch):
    db=DatabaseManager(tmp_path/'versions.db')
    db.initialize()
    library_id=db.create_library('REPLACE','替换',str(tmp_path))
    pending,official=tmp_path/'PendingReview',tmp_path/'OfficialLibrary'
    pending.mkdir();official.mkdir()
    workbook=tmp_path/'ledger.xls'
    old=[1,'GX','GX-001','6063',None,100,50,6000,'人工物料','cad','可用','A区',None,'型材','保留备注']
    workbook.write_text(json.dumps(old),encoding='utf-8')
    import_id=db.save_ledger_import(library_id=library_id,workbook_path=str(workbook),
        workbook_sha256=sha256_file(workbook),drawing_dir_path=str(official),
        records=[{'sheet_name':'总账','row_index':2,'raw_drawing_no':'GX-001','normalized_drawing_no':'GX-001'}],
        images=[],unlinked_files=[])

    def snapshot(path):
        values=json.loads(Path(path).read_text(encoding='utf-8'))
        cells={(0,c):(1,h) for c,h in enumerate(ledger.HEADERS)}
        cells.update({(1,c):(2 if isinstance(v,(int,float)) else 1,v) for c,v in enumerate(values) if v is not None})
        return [('总账',cells,[])],{}

    def write(path,values,section_image=None,*,edit_sheet=None,edit_row=None,edit_columns=None,**kwargs):
        assert edit_sheet=='总账' and edit_row==2
        assert section_image is None
        current=json.loads(Path(path).read_text(encoding='utf-8'))
        for column in edit_columns:current[column]=values[column]
        Path(path).write_text(json.dumps(current),encoding='utf-8')
        return {'sheet':'总账','row':2,'mould_number':values[2],'seq_no':values[0]}

    monkeypatch.setattr(ledger,'snapshot',snapshot)
    monkeypatch.setattr(ledger,'append_native_xls',write)
    monkeypatch.setattr(ledger,'workbook_lock',lambda path:nullcontext())

    def add(approved=False,fmt='dwg',material='6061',width=200):
        source=tmp_path/('original-'+str(len(list(tmp_path.glob('original-*'))))+'.'+fmt)
        source.write_bytes(b'ORIGINAL')
        path=(official if approved else pending)/('GX-001.'+fmt)
        path.write_bytes(b'OLD' if approved else b'NEW')
        meta={'recognition_evidence':{'extracted_material':material,'profile_dimensions':{
            'schema':1,'dimension_rule':DIMENSION_RULE,'width_mm':width,'height_mm':None,
            'source_sha256':sha256_file(path),'subject_verified':True,
            'selected_annotations':{'width_mm':{'value_mm':width,'handle':'sample','p1':[0,0],'p2':[100,0]}}}}}
        if approved:
            meta['ledger_admission']={'workbook':str(workbook),'sheet':'总账','row':2}
        return db.add_drawing_record(library_id=library_id,source_name='test',source_file_path=str(source),
            source_sha256=sha256_file(source),derived_file_path=str(path),derived_sha256=sha256_file(path),
            staging_file_path='' if approved else str(path),official_file_path=str(path) if approved else '',
            file_format=fmt,layout_or_page='Model',drawing_no='GX-001',drawing_title='旧名称' if approved else '新名称',
            review_status='confirmed' if approved else 'auto_confirmed',admission_status='approved' if approved else 'pending_review',
            metadata_json=json.dumps(meta))

    old_id=add(approved=True,material='6063',width=100)
    new_id=add()
    service=DrawingReplacementService(db)
    return SimpleNamespace(db=db,pending=pending,official=official,workbook=workbook,old=old,
        old_id=old_id,new_id=new_id,service=service,add=add,
        preview=lambda **kwargs:service.preview(new_id,official=official,pending=pending,**kwargs))


def test_replace_updates_original_row_preserves_manual_values_and_restores(versions):
    env=versions
    preview=env.preview()
    assert preview['values'][3]=='6061' and preview['values'][5]==200
    assert preview['values'][6]==50 and '总高（MM）' in preview['missing_fields']
    assert preview['values'][7:9]==env.old[7:9] and preview['values'][11:]==env.old[11:]
    result=env.service.execute(preview,reason='新版确认')
    assert (env.official/'GX-001.dwg').read_bytes()==b'NEW'
    assert Path(env.db.get_drawing(env.old_id)['derived_file_path']).read_bytes()==b'OLD'
    assert env.db.get_drawing(env.old_id)['admission_status']=='superseded'
    assert env.db.get_drawing(env.new_id)['admission_status']=='approved'
    assert not (env.pending/'GX-001.dwg').exists()
    assert (Path(result['archive_dir'])/'ledger_before.xls').is_file()
    actual=json.loads(env.workbook.read_text(encoding='utf-8'))
    assert actual[3:7]==['6061',None,200,50] and actual[14]=='保留备注'
    restore=env.service.preview(env.new_id,official=env.official,pending=env.pending,restore=True)
    env.service.execute(restore,reason='恢复旧版')
    assert (env.official/'GX-001.dwg').read_bytes()==b'OLD'
    assert json.loads(env.workbook.read_text(encoding='utf-8'))==env.old
    assert env.db.get_drawing(env.old_id)['admission_status']=='approved'
    assert env.db.get_drawing(env.new_id)['admission_status']=='superseded'


def test_confirmation_rejects_changed_source_workbook_without_moving_files(versions):
    env=versions;preview=env.preview()
    values=list(env.old);values[11]='B区'
    env.workbook.write_text(json.dumps(values),encoding='utf-8')
    with pytest.raises(ValueError,match='确认后'):
        env.service.execute(preview,reason='不应执行')
    assert (env.official/'GX-001.dwg').read_bytes()==b'OLD'
    assert (env.pending/'GX-001.dwg').read_bytes()==b'NEW'


def test_database_failure_rolls_back_reused_official_path_and_excel(versions,monkeypatch):
    env=versions;preview=env.preview();before=env.workbook.read_bytes()
    def fail(*args,**kwargs):raise RuntimeError('injected commit failure')
    monkeypatch.setattr(env.service.admission,'_commit',fail)
    with pytest.raises(RuntimeError,match='injected'):
        env.service.execute(preview,reason='回滚检查')
    assert (env.official/'GX-001.dwg').read_bytes()==b'OLD'
    assert (env.pending/'GX-001.dwg').read_bytes()==b'NEW'
    assert env.workbook.read_bytes()==before
    assert env.db.get_drawing(env.old_id)['admission_status']=='approved'
    assert env.db.get_drawing(env.new_id)['admission_status']=='pending_review'


def test_restore_rejects_subsequent_dimension_edit(versions):
    env=versions
    env.service.execute(env.preview(),reason='新版确认')
    values=json.loads(env.workbook.read_text(encoding='utf-8'));values[5]=999
    env.workbook.write_text(json.dumps(values),encoding='utf-8')
    with pytest.raises(ValueError,match='替换后又被修改'):
        env.service.preview(env.new_id,official=env.official,pending=env.pending,restore=True)
    assert (env.official/'GX-001.dwg').read_bytes()==b'NEW'


def test_different_file_category_stays_on_normal_admission_path(versions):
    env=versions
    pdf=env.add(fmt='pdf')
    before=env.workbook.read_bytes()
    with pytest.raises(ValueError,match='新增类别请使用普通入库'):
        env.service.preview(pdf,official=env.official,pending=env.pending)
    assert env.workbook.read_bytes()==before
    assert (env.pending/'GX-001.pdf').read_bytes()==b'NEW'
    assert (env.official/'GX-001.dwg').read_bytes()==b'OLD'


@pytest.mark.parametrize('committed',[False,True])
def test_interrupted_replacement_recovery_handles_reused_official_path(versions,monkeypatch,committed):
    env=versions
    real_commit=env.service.admission._commit
    def interrupt(*args,**kwargs):
        if committed:real_commit(*args,**kwargs)
        # 模拟不经过 Exception 回滚分支的中断；下一次恢复以 DB 持久标记为准。
        raise KeyboardInterrupt('interrupted replacement')
    monkeypatch.setattr(env.service.admission,'_commit',interrupt)
    with pytest.raises(KeyboardInterrupt):
        env.service.execute(env.preview(),reason='中断恢复契约')
    env.service.admission.recover(env.official,env.pending)
    assert (env.official/'GX-001.dwg').read_bytes()==(b'NEW' if committed else b'OLD')
    assert (env.pending/'GX-001.dwg').exists() is (not committed)
    assert env.db.get_drawing(env.new_id)['admission_status']==('approved' if committed else 'pending_review')
    assert env.service.admission.recover(env.official,env.pending)==[]
