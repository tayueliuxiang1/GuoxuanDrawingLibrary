"""受控版本替换契约；临时文件与伪总账，不使用真实图库或 Office。"""
from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.database import DatabaseManager
from core.hashing import sha256_file
from core.drawing_replacement import DrawingReplacementService, role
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

    def add(approved=False,fmt='dwg',material='6061',width=200,countersigned=False):
        source=tmp_path/('original-'+str(len(list(tmp_path.glob('original-*'))))+'.'+fmt)
        source.write_bytes(b'ORIGINAL')
        path=(official if approved else pending)/('GX-001'+('会签' if countersigned else '')+'.'+fmt)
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
            file_format=fmt,is_countersigned=countersigned,layout_or_page='Model',
            drawing_no='GX-001',drawing_title='旧名称' if approved else '新名称',
            review_status='confirmed' if approved else 'auto_confirmed',admission_status='approved' if approved else 'pending_review',
            metadata_json=json.dumps(meta))

    old_id=add(approved=True,material='6063',width=100)
    new_id=add()
    service=DrawingReplacementService(db)
    return SimpleNamespace(db=db,pending=pending,official=official,workbook=workbook,old=old,
        old_id=old_id,new_id=new_id,service=service,add=add,
        preview=lambda **kwargs:service.preview(new_id,official=official,pending=pending,**kwargs))


def test_preview_rebinds_old_drawing_from_previous_ledger_import(versions, tmp_path):
    """旧正式图纸绑定历史总账时，仍可按当前总账完成替换预览。"""
    env = versions
    old_book = tmp_path / "old_ledger.xls"
    old_book.write_text(json.dumps(env.old), encoding="utf-8")
    old_import_id = env.db.save_ledger_import(
        library_id=env.db.get_drawing(env.old_id)["library_id"],
        workbook_path=str(old_book),
        workbook_sha256=sha256_file(old_book),
        drawing_dir_path=str(env.official),
        records=[{"sheet_name": "总账", "row_index": 2, "raw_drawing_no": "GX-001",
                  "normalized_drawing_no": "GX-001"}],
        images=[], unlinked_files=[],
    )
    with env.db.connect() as conn:
        conn.execute(
            "UPDATE ledger_imports SET created_at='2026-01-01T00:00:00', updated_at='2099-01-01T00:00:00' WHERE id=?",
            (old_import_id,),
        )
        rec_id = conn.execute(
            "INSERT INTO ledger_records(import_id,sheet_name,row_index,raw_drawing_no,normalized_drawing_no,updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (old_import_id, "总账", 2, "GX-001", "GX-001", "2026-01-01T00:00:00"),
        ).lastrowid
        conn.execute(
            "INSERT INTO ledger_file_links(import_id,record_id,file_name,file_path,file_ext,file_role,"
            "detected_drawing_no,is_confirmed) VALUES (?,?,?,?,?,?,?,?)",
            (old_import_id, rec_id, "GX-001.dwg", str(env.official / "GX-001.dwg"),
             ".dwg", "cad", "GX-001", 1),
        )
        row = env.db.get_drawing(env.old_id)
        meta = json.loads(row["metadata_json"])
        meta["ledger_admission"]["workbook"] = str(old_book)
        conn.execute(
            "UPDATE drawings SET metadata_json=? WHERE id=?",
            (json.dumps(meta, ensure_ascii=False), env.old_id),
        )

    preview = env.preview()
    assert preview["rebound_old_ids"] == [env.old_id]
    assert env.db.get_latest_ledger_import()["id"] == old_import_id
    env.service.execute(preview, reason="切换总账后替换")
    assert (env.official / "GX-001.dwg").read_bytes() == b"NEW"
    assert json.loads(env.workbook.read_text(encoding="utf-8"))[5] == 200
    assert json.loads(old_book.read_text(encoding="utf-8"))[5] == 100


def test_preview_honors_unsaved_countersign_checkbox(versions):
    env = versions
    pdf_old = env.add(approved=True, fmt='pdf', countersigned=True)
    pdf_new = env.add(fmt='pdf', countersigned=False)
    preview = env.service.preview(
        pdf_new, official=env.official, pending=env.pending, countersign_override=True
    )
    assert preview['old_ids'] == [pdf_old]
    assert preview['new_ids'] == [pdf_new]


def test_preview_replaces_original_ledger_row_without_formal_old_version(versions):
    env = versions
    with env.db.connect() as conn:
        conn.execute('DELETE FROM drawings WHERE id=?', (env.old_id,))
    preview = env.preview()
    assert preview['ledger_row_replacement'] is True
    assert preview['old_ids'] == []
    assert preview['edits']['edit_row'] == 2
    assert '替换总账原行' in preview['role_actions'].values()


def test_ledger_row_replacement_archives_orphan_official_file(versions):
    env = versions
    with env.db.connect() as conn:
        conn.execute('DELETE FROM drawings WHERE id=?', (env.old_id,))
    orphan = env.official / 'GX-001.dwg'
    assert orphan.read_bytes() == b'OLD'
    preview = env.preview()
    result = env.service.execute(preview, reason='替换总账原行')
    assert result['orphan_archived']
    assert orphan.read_bytes() == b'NEW'
    assert any(Path(path).read_bytes() == b'OLD' for path in result['orphan_archived'])
    assert any(Path(path).name == 'GX-001（1）.dwg' for path in result['orphan_archived'])


def test_preview_exposes_both_section_images_for_comparison(versions, tmp_path):
    env = versions
    old_sec = tmp_path / 'old_section.png'
    new_sec = tmp_path / 'new_section.png'
    old_sec.write_bytes(b'OLD-SEC')
    new_sec.write_bytes(b'NEW-SEC')
    with env.db.connect() as conn:
        conn.execute('UPDATE drawings SET section_image_path=? WHERE id=?', (str(old_sec), env.old_id))
        conn.execute('UPDATE drawings SET section_image_path=? WHERE id=?', (str(new_sec), env.new_id))
    preview = env.preview()
    assert preview['old_section_image_path'] == str(old_sec)
    assert preview['new_section_image_path'] == str(new_sec)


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
    assert (Path(result['archive_dir'])/'GX-001（1）.dwg').read_bytes()==b'OLD'
    assert (Path(result['archive_backup_dir'])/'ledger_before.xls').is_file()
    actual=json.loads(env.workbook.read_text(encoding='utf-8'))
    assert actual[3:7]==['6061',None,200,50] and actual[14]=='保留备注'
    restore=env.service.preview(env.new_id,official=env.official,pending=env.pending,restore=True)
    env.service.execute(restore,reason='恢复旧版')
    assert (env.official/'GX-001.dwg').read_bytes()==b'OLD'
    assert json.loads(env.workbook.read_text(encoding='utf-8'))==env.old
    assert env.db.get_drawing(env.old_id)['admission_status']=='approved'
    assert env.db.get_drawing(env.new_id)['admission_status']=='superseded'


def test_repeated_replacements_number_the_whole_group_and_remember_removed_numbers(versions):
    env = versions
    env.add(approved=True, fmt='pdf', countersigned=True)
    pdf = env.add(fmt='pdf', countersigned=True)
    versions_by_id = {did: env.db.get_drawing(did)['version'] for did in (env.new_id, pdf)}
    env.db.link_drawing_group(list(versions_by_id), expected_versions=versions_by_id)
    first = env.service.execute(env.preview(), reason='第一个新版')
    archive = Path(first['archive_dir'])
    assert archive == env.official.parent/'已替换文档'
    assert {p.name for p in archive.iterdir()} == {'GX-001（1）.dwg', 'GX-001会签（1）.pdf'}
    for path in list(archive.iterdir()):
        path.rename(env.official.parent/path.name)

    latest_cad = env.add()
    latest_pdf = env.add(fmt='pdf', countersigned=True)
    latest_versions = {did: env.db.get_drawing(did)['version'] for did in (latest_cad, latest_pdf)}
    env.db.link_drawing_group(list(latest_versions), expected_versions=latest_versions)
    preview = env.service.preview(latest_cad, official=env.official, pending=env.pending)
    second = env.service.execute(preview, reason='第二个新版')
    assert second['archive_sequence'] == 2
    assert {p.name for p in archive.iterdir()} == {'GX-001（2）.dwg', 'GX-001会签（2）.pdf'}
    restore = env.service.preview(latest_cad, official=env.official, pending=env.pending, restore=True)
    assert set(restore['new_ids']) == {env.new_id, pdf}
    restored = env.service.execute(restore, reason='恢复最近旧版')
    assert restored['archive_sequence'] == 3
    assert {p.name for p in archive.iterdir()} == {'GX-001（3）.dwg', 'GX-001会签（3）.pdf'}
    assert env.db.get_drawing(env.new_id)['admission_status'] == 'approved'


def test_restore_can_read_a_previous_uuid_archive(versions):
    env = versions
    first = env.service.execute(env.preview(), reason='模拟旧版本归档')
    journal = env.service.admission.journal_dir/(first['operation_id']+'.json')
    plan = json.loads(journal.read_text(encoding='utf-8'))
    legacy = env.official.parent/'VersionArchive'/plan['id']
    legacy.mkdir(parents=True)
    archived = next(item for item in plan['files'] if item['drawing_id'] == env.old_id)
    old = Path(archived['dst'])
    target = old.rename(legacy/'GX-001.dwg')
    archived['dst'] = str(target)
    plan['archive_root'] = str(legacy)
    plan.pop('archive_layout')
    plan.pop('archive_sequence')
    original_workbook = Path(plan['replacement']['archive_workbook'])
    plan['replacement']['archive_workbook'] = str(original_workbook.rename(legacy/'ledger_before.xls'))
    journal.write_text(json.dumps(plan,ensure_ascii=False),encoding='utf-8')
    with env.db.connect() as conn:
        row = env.db.get_drawing(env.old_id)
        meta = json.loads(row['metadata_json'])
        meta['archive_path'] = str(target)
        conn.execute('UPDATE drawings SET derived_file_path=?,metadata_json=? WHERE id=?',
                     (str(target),json.dumps(meta),env.old_id))
    restore = env.service.preview(env.new_id, official=env.official, pending=env.pending, restore=True)
    env.service.execute(restore, reason='恢复旧目录里的版本')
    assert (env.official/'GX-001.dwg').read_bytes() == b'OLD'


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


def test_replace_archives_ledger_source_alongside_official_file(versions):
    env = versions
    source = env.official / 'ledger-original.dwg'
    source.write_bytes(b'LEDGER')
    imp = env.db.get_latest_ledger_import()
    with env.db.connect() as conn:
        conn.execute('UPDATE drawings SET source_file_path=? WHERE id=?', (str(source), env.old_id))
        record = conn.execute('SELECT id FROM ledger_records WHERE import_id=? LIMIT 1', (imp['id'],)).fetchone()
        conn.execute('INSERT INTO ledger_file_links(import_id,record_id,file_name,file_path,file_ext,'
                     'file_role,detected_drawing_no) VALUES (?,?,?,?,?,?,?)',
                     (imp['id'], record['id'], source.name, str(source), '.dwg', 'cad', 'GX-001'))
    preview = env.preview()
    result = env.service.execute(preview, reason='统一归档总账原件', allow_cross_volume=True)
    names = {p.name for p in env.official.parent.joinpath('已替换文档').iterdir() if p.is_file()}
    assert 'GX-001（1）.dwg' in names
    assert 'GX-001（2）.dwg' in names
    assert not any('_总账原件' in name for name in names), names
    assert not source.exists()
    with env.db.connect() as conn:
        assert not conn.execute('SELECT 1 FROM ledger_file_links WHERE file_path=?', (str(source),)).fetchone()
    assert result['operation_id']


def test_shared_ledger_source_refuses_to_archive(versions):
    env = versions
    source = env.official / 'shared-ledger.dwg'
    source.write_bytes(b'SHARED')
    imp = env.db.get_latest_ledger_import()
    with env.db.connect() as conn:
        conn.execute('UPDATE drawings SET source_file_path=? WHERE id=?', (str(source), env.old_id))
        records = conn.execute('SELECT id FROM ledger_records WHERE import_id=?', (imp['id'],)).fetchall()
        own = records[0]['id']
        conn.execute('INSERT INTO ledger_file_links(import_id,record_id,file_name,file_path,file_ext,'
                     'file_role,detected_drawing_no) VALUES (?,?,?,?,?,?,?)',
                     (imp['id'], own, source.name, str(source), '.dwg', 'cad', 'GX-001'))
        conn.execute('INSERT INTO ledger_records(import_id,sheet_name,row_index,raw_drawing_no,'
                     'normalized_drawing_no,match_status,updated_at) VALUES (?,?,?,?,?,?,?)',
                     (imp['id'], '总账', 9, 'OTHER-9', 'OTHER-9', 'matched', 'now'))
        other = conn.execute('SELECT id FROM ledger_records WHERE normalized_drawing_no=?',
                             ('OTHER-9',)).fetchone()['id']
        conn.execute('INSERT INTO ledger_file_links(import_id,record_id,file_name,file_path,file_ext,'
                     'file_role,detected_drawing_no) VALUES (?,?,?,?,?,?,?)',
                     (imp['id'], other, source.name, str(source), '.dwg', 'cad', 'OTHER-9'))
    with pytest.raises(ValueError, match='共用'):
        env.preview()
    assert source.exists()


def test_role_never_treats_cad_as_countersign_and_reads_pdf_filename():
    assert role({'file_format': 'dwg', 'is_countersigned': True}) == 'cad'
    assert role({'file_format': 'pdf', 'is_countersigned': False}) == 'pdf'
    assert role({'file_format': 'pdf', 'is_countersigned': True}) == 'countersign'
    assert role({'file_format': 'pdf', 'is_countersigned': 0,
                 'derived_file_path': r'C:\pending\GX-001会签.pdf'}) == 'countersign'


def test_different_file_category_replaces_original_ledger_row(versions):
    env=versions
    pdf=env.add(fmt='pdf')
    before=env.workbook.read_bytes()
    preview=env.service.preview(pdf,official=env.official,pending=env.pending)
    assert preview['ledger_row_replacement'] is True
    assert preview['old_ids']==[]
    assert preview['role_actions']['pdf']=='替换总账原行'
    assert 'cad' in preview['values'][9] and 'pdf' in preview['values'][9]
    assert env.workbook.read_bytes()==before
    assert (env.pending/'GX-001.pdf').read_bytes()==b'NEW'
    assert (env.official/'GX-001.dwg').read_bytes()==b'OLD'


def test_same_drawing_role_guides_review_form_to_explicit_replacement(versions):
    from apps.desktop.views.review_page import ReviewPage

    current = versions.db.get_drawing(versions.new_id)
    notices = []
    page = SimpleNamespace(
        _is_processing=False, _selection_loading=False, _current_review_status='auto_confirmed',
        _current_drawing_id=current['id'], ctx=SimpleNamespace(db=versions.db, safety_guard=None),
        business_panel=SimpleNamespace(ready=True), drawing_no_edit=SimpleNamespace(text=lambda: 'gx–001'),
        void_status_combo=SimpleNamespace(currentData=lambda: 'valid'),
        countersign_chk=SimpleNamespace(isChecked=lambda: False),
        _show_guidance=lambda message, level: notices.append((message, level)))
    assert ReviewPage.confirm_and_save(page) is False
    assert '替换已有版本' in notices[-1][0]
    assert (versions.official/'GX-001.dwg').read_bytes() == b'OLD'
    # Adding a PDF role alongside an existing CAD still uses the normal admission flow.
    page._current_drawing_id = versions.add(fmt='pdf')
    page.save_information = lambda **kwargs: 'ordinary admission'
    assert ReviewPage.confirm_and_save(page) == 'ordinary admission'


def test_countersign_pdf_enters_as_new_role_when_plain_pdf_is_approved(versions):
    from apps.desktop.views.review_page import ReviewPage

    versions.add(approved=True, fmt='pdf')
    countersign_id = versions.add(fmt='pdf', countersigned=True)
    notices = []
    page = SimpleNamespace(
        _is_processing=False, _selection_loading=False, _current_review_status='auto_confirmed',
        _current_drawing_id=countersign_id, ctx=SimpleNamespace(db=versions.db, safety_guard=None),
        business_panel=SimpleNamespace(ready=True), drawing_no_edit=SimpleNamespace(text=lambda: 'GX-001'),
        void_status_combo=SimpleNamespace(currentData=lambda: 'valid'),
        countersign_chk=SimpleNamespace(isChecked=lambda: True),
        _show_guidance=lambda message, level: notices.append((message, level)))
    page.save_information = lambda **kwargs: 'ordinary admission'
    assert ReviewPage.confirm_and_save(page) == 'ordinary admission'
    assert not notices


def test_replace_saves_confirmed_number_as_draft_before_showing_difference(versions):
    from apps.desktop.views.review_page import ReviewPage

    current = versions.db.get_drawing(versions.new_id)
    with versions.db.connect() as conn:
        conn.execute("UPDATE drawings SET drawing_no='' WHERE id=?", (current['id'],))
    events = []
    def save_draft(*, refresh_after, on_success):
        assert not refresh_after
        events.append('draft')
        on_success({'draft': True})
        return True
    page = SimpleNamespace(
        _is_processing=False, _selection_loading=False, _current_review_status='auto_confirmed',
        _current_drawing_id=current['id'], ctx=SimpleNamespace(db=versions.db),
        business_panel=SimpleNamespace(ready=True, busy=False, has_changes=lambda: True),
        drawing_no_edit=SimpleNamespace(text=lambda: 'GX-001'),
        void_status_combo=SimpleNamespace(currentData=lambda: 'valid'),
        _parse_meta=json.loads, save_information=save_draft,
        _preview_official_version=lambda did, *, restore: events.append((did, restore)))
    assert ReviewPage.replace_official_version(page) is True
    assert events == ['draft', (current['id'], False)]


def test_version_preflight_keeps_the_actual_error_visible(versions):
    from apps.desktop.error_display import friendly_exception
    from core.user_facing_error import UserFacingError

    (versions.official/'GX-001.dwg').unlink()
    with pytest.raises(UserFacingError) as error:
        versions.preview()
    assert '旧正式图纸文件缺失' in friendly_exception(error.value)
    assert (versions.pending/'GX-001.dwg').exists()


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


def test_interrupted_ledger_row_replacement_restores_orphan_official_file(versions,monkeypatch):
    """没有数据库关联的旧图被移入归档后中断，恢复必须把它搬回正式目录。"""
    env=versions
    with env.db.connect() as conn:
        conn.execute('DELETE FROM drawings WHERE id=?',(env.old_id,))
    orphan=env.official/'GX-001.dwg'
    assert orphan.read_bytes()==b'OLD'
    preview=env.preview()
    assert preview['ledger_row_replacement'] is True

    def interrupt(*args,**kwargs):
        raise KeyboardInterrupt('interrupted replacement')

    monkeypatch.setattr(env.service.admission,'_commit',interrupt)
    with pytest.raises(KeyboardInterrupt):
        env.service.execute(preview,reason='中断归档契约')
    # 中断点落在归档之后：新图已就位，旧图还在归档目录。
    assert orphan.read_bytes()==b'NEW'
    env.service.admission.recover(env.official,env.pending)
    assert orphan.read_bytes()==b'OLD'
    assert (env.pending/'GX-001.dwg').read_bytes()==b'NEW'
    assert env.service.admission.recover(env.official,env.pending)==[]


def test_restore_after_ledger_row_replacement_explains_no_recoverable_version(versions):
    """只归档过孤立旧图的替换没有旧版本记录，恢复要给出可读原因而不是 IndexError。"""
    from core.user_facing_error import UserFacingError

    env=versions
    with env.db.connect() as conn:
        conn.execute('DELETE FROM drawings WHERE id=?',(env.old_id,))
    result=env.service.execute(env.preview(),reason='替换总账原行')
    assert result['orphan_archived']
    with pytest.raises(UserFacingError,match='没有可恢复的旧版本记录'):
        env.service.preview(env.new_id,official=env.official,pending=env.pending,restore=True)


def test_replace_persists_unsaved_countersign_override(versions):
    """预览按界面勾选按会签匹配旧版后，文件名与数据库会签位必须同一个口径。"""
    env=versions
    pdf_old=env.add(approved=True,fmt='pdf',countersigned=True)
    pdf_new=env.add(fmt='pdf',countersigned=False)
    preview=env.service.preview(pdf_new,official=env.official,pending=env.pending,
                                countersign_override=True)
    assert preview['old_ids']==[pdf_old]
    env.service.execute(preview,reason='会签口径一致')
    row=env.db.get_drawing(pdf_new)
    assert int(row['is_countersigned'])==1
    assert Path(row['official_file_path']).name=='GX-001会签.pdf'
    assert Path(row['official_file_path']).is_file()
