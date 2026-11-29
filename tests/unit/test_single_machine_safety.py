"""单机优化的关键反例；所有文件和数据库均由 tmp_path 生成。"""
import json
from pathlib import Path
import pytest

from core.database import DatabaseManager
from core.library_backup import LibraryBackupService
from core.query_repository import drawing_overviews
from modules.profile_dimensions import analyze,for_ledger
from modules.ledger_admission import apply_draft_fields,HEADERS


def test_untraced_old_draft_dimensions_cannot_override_verified_values():
    values=[None]*15;values[5:7]=[200,80]
    fields={HEADERS[5]:999,HEADERS[6]:888}
    assert apply_draft_fields(values,fields)[5:7]==[200,80]
    assert apply_draft_fields(values,fields,[HEADERS[5]])[5:7]==[999,80]


def test_block_dimensions_are_transformed_and_traced(tmp_path):
    import ezdxf
    doc=ezdxf.new();block=doc.blocks.new('PROFILE')
    block.add_lwpolyline([(0,0),(100,0),(100,50),(0,50)],close=True)
    # DIMENSION 必须 render() 生成完整虚拟几何（含 text_midpoint），
    # 否则块展开 (virtual_entities) 时 ezdxf 新版会抛 AttributeError。
    d_h=block.add_linear_dim(base=(0,-10),p1=(0,0),p2=(100,0),angle=0,text='200');d_h.render()
    d_v=block.add_linear_dim(base=(-10,0),p1=(0,0),p2=(0,50),angle=90,text='80');d_v.render()
    doc.modelspace().add_blockref('PROFILE',(1000,200),dxfattribs={'rotation':90})
    path=tmp_path/'block.dxf';doc.saveas(path)
    evidence=analyze(path)
    assert evidence['width_mm']==80 and evidence['height_mm']==200
    assert evidence['selected_annotations']['width_mm']['block_path']
    assert for_ledger({'recognition_evidence':{'profile_dimensions':evidence}})['width_mm']==80


def test_ordinary_query_does_not_search_or_load_full_recognition_evidence(tmp_path):
    db=DatabaseManager(tmp_path/'query.db');db.initialize()
    lib=db.create_library('QUERY','查询',str(tmp_path))
    db.add_drawing_record(library_id=lib,source_name='fixture',source_file_path=str(tmp_path/'source.dwg'),
        source_sha256='a'*64,derived_file_path=str(tmp_path/'official.dwg'),derived_sha256='b'*64,
        file_format='dwg',layout_or_page='Model',drawing_no='GX-001',review_status='confirmed',admission_status='approved',
        metadata_json=json.dumps({'recognition_evidence':{'extracted_material':'DP780','large_raw_text':'ONLY_IN_EVIDENCE'*100}}))
    rows=drawing_overviews(db,lib,'DP780')
    assert len(rows)==1 and 'large_raw_text' not in rows[0]['metadata_json']
    assert drawing_overviews(db,lib,'ONLY_IN_EVIDENCE')==[]
    assert len(drawing_overviews(db,lib,'ONLY_IN_EVIDENCE',deep=True))==1


def test_backup_bundle_restores_only_to_empty_isolated_directory(tmp_path):
    data=tmp_path/'data';data.mkdir()
    db=DatabaseManager(data/'database/library.db');db.initialize()
    db.create_library('BACKUP','备份',str(data))
    sandbox=data/'sandbox';official=sandbox/'OfficialLibrary';pending=sandbox/'PendingReview'
    official.mkdir(parents=True);pending.mkdir()
    (official/'GX-001.dwg').write_bytes(b'OFFICIAL FIXTURE')
    service=LibraryBackupService(db,official=official,pending=pending,sandbox=sandbox)
    result=service.create(tmp_path/'backup')
    bundle=Path(result['backup_dir'])
    manifest=service.verify(bundle)
    assert manifest['files']
    target=tmp_path/'restored'
    restored=service.restore_to(bundle,target)
    assert Path(restored['database']).is_file()
    assert (target/'Data/OfficialLibrary/GX-001.dwg').read_bytes()==b'OFFICIAL FIXTURE'
    with pytest.raises(ValueError,match='为空'):service.restore_to(bundle,data)
    item=manifest['files'][0]
    (bundle/'files'/item['relative']).write_bytes(b'CORRUPTED FIXTURE')
    with pytest.raises(ValueError,match='校验失败'):service.verify(bundle)
