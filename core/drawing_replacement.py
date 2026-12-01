"""显式图纸版本替换：差异确认、旧版留档、同事务总账更新及受控恢复。"""
from contextlib import ExitStack
import getpass
import hashlib
import json
from pathlib import Path
import platform
import shutil
import uuid

from core.admission import AdmissionService, metadata, filename_key, move_no_replace
from core.hashing import sha256_file
from core.user_facing_error import UserFacingError
from modules import ledger_admission as ledger
from modules.drawing_identity import normalize_drawing_no


def role(row):
    return 'cad' if row['file_format'] in ('dwg','dxf') else (
        'countersign' if row['is_countersigned'] else 'pdf')


def token(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode('utf-8')).hexdigest()


class DrawingReplacementService:
    def __init__(self, db, safety_guard=None):
        self.db = db
        self.admission = AdmissionService(db,safety_guard)

    def preview(self, drawing_id, *, official, pending, restore=False):
        """只读生成确认依据；不把磁盘上无法关联的同名文件当成可替换目标。"""
        official, pending = Path(official).resolve(), Path(pending).resolve()
        archive = official.parent/'VersionArchive'
        if official.is_relative_to(pending) or pending.is_relative_to(official):
            raise ValueError('正式库与待审核目录必须独立')
        if any(archive.is_relative_to(root) or root.is_relative_to(archive) for root in (official,pending)):
            raise ValueError('版本归档目录必须与正式库和待审核目录独立')
        selected = self.db.get_drawing(drawing_id)
        if not selected:
            raise ValueError('图纸不存在')
        receipt = metadata(selected).get('replacement_receipt') or {}
        source_plan = None
        if restore:
            operation = receipt.get('operation_id','')
            if not operation or uuid.UUID(hex=operation).hex != operation:
                raise ValueError('当前图纸没有可恢复的替换版本')
            source_plan = json.loads((self.admission.journal_dir/(operation+'.json')).read_text(encoding='utf-8'))
            self.admission._validate_plan(source_plan,official,pending)
            if not self.admission._committed(source_plan):
                raise ValueError('原替换事务未提交，不能恢复')
            old_data = source_plan['replacement']
            rows = [self.db.get_drawing(i) for i in old_data['old_ids']]
            if any(not r or r['admission_status']!='superseded' for r in rows):
                raise ValueError('旧版本已变化或已恢复，请重新核对')
            if any(metadata(r).get('archived_by_operation') != operation for r in rows):
                raise ValueError('旧版本归档关联不匹配')
        else:
            rows = self.admission.group(drawing_id)
        self.admission._roles(rows)
        number = normalize_drawing_no(rows[0]['drawing_no'])
        if not number or any(normalize_drawing_no(r['drawing_no'])!=number for r in rows):
            raise ValueError('替换图组的模具编号必须一致且非空')
        filename_key(number)
        for r in rows:
            if (r['library_id']!=selected['library_id'] or r['void_status']!='valid'
                    or r['review_status'] in {'reviewing','review_blocked','needs_reconcile','rejected','void'}
                    or metadata(r).get('integrity_ok') is False
                    or (not restore and r['admission_status']=='approved')):
                raise ValueError('仅允许审核通过、有效的待入库图纸替换正式版本')
        with self.db.connect() as conn:
            approved = [dict(r) for r in conn.execute(
                "SELECT * FROM drawings WHERE library_id=? AND admission_status='approved'",
                (selected['library_id'],)) if normalize_drawing_no(r['drawing_no'])==number]
        incoming_roles = {role(r) for r in rows}
        old = ([r for r in approved if r['id'] in source_plan['replacement']['new_ids']] if restore else
               [r for r in approved if role(r) in incoming_roles])
        if not old:
            raise ValueError('没有同类别旧版本；新增类别请使用普通入库')
        self.admission._roles(approved)
        if restore and set(r['id'] for r in old)!=set(source_plan['replacement']['new_ids']):
            raise ValueError('正式图纸已被后续版本替换，不能跨版本直接恢复')
        if any(r['void_status']!='valid' or r['review_status'] in {'reviewing','review_blocked','needs_reconcile'} for r in approved):
            raise ValueError('原正式图组存在作废或锁定状态，禁止替换')
        if restore and any(r['drawing_title']!=source_plan['replacement']['title'] for r in old):
            raise ValueError('名称在替换后又被修改，禁止直接恢复覆盖')
        touched = {r['id']:r for r in rows}
        for candidate in approved:
            for member in self.admission.group(candidate['id']):
                if normalize_drawing_no(member['drawing_no'])!=number or member['admission_status']!='approved':
                    raise ValueError('原图组存在其他编号或状态，不能部分替换')
                touched[member['id']] = member
        imported = self.db.get_latest_ledger_import()
        if not imported or imported['library_id']!=selected['library_id']:
            raise ValueError('请先导入当前图库的原历史总账')
        workbook = Path(imported['workbook_path']).resolve()
        if workbook.suffix.lower()!='.xls':
            raise ValueError('替换当前仅支持可保真回写的 XLS 总账')
        workbook_hash = sha256_file(workbook)
        for candidate in old:
            bound = metadata(candidate).get('ledger_admission') or {}
            if not bound.get('workbook') or Path(bound['workbook']).resolve()!=workbook:
                raise ValueError('旧正式图纸未唯一关联当前源总账，不能自动替换')
        paths=[]
        for candidate in [*rows,*old]:
            source = Path(candidate['official_file_path'] if candidate in old else candidate['derived_file_path']).resolve()
            root = official if candidate in old else archive if restore else pending
            if (not source.is_relative_to(root) or not source.is_file()
                    or source==Path(candidate['source_file_path']).resolve()
                    or source.suffix.lower()!='.'+candidate['file_format']):
                raise ValueError('图纸路径缺失、越界或指向原始总图')
            self.admission._check_path(source)
            digest=sha256_file(source)
            if not candidate['derived_sha256'] or digest!=candidate['derived_sha256']:
                raise ValueError('图纸内容已变化，禁止替换或恢复')
            paths.append({'id':candidate['id'],'path':str(source),'sha256':digest})
        main=next((r for r in rows if role(r)=='cad'),rows[0])
        meta=metadata(main)
        from modules.review_metadata import enrich
        from modules.profile_dimensions import for_ledger
        meta=enrich(main,meta)
        dims=for_ledger(meta)
        material=meta.get('manual_confirmed_material')
        if material is None:
            material=(meta.get('recognition_evidence') or {}).get('extracted_material')
        values=[None,None,number,material,None,dims['width_mm'],dims['height_mm'],None,None,
                '+'.join(label for key,label in (('cad','cad'),('pdf','pdf'),('countersign','会签版'))
                         if key in {role(r) for r in approved}),None,None,None,None,None]
        values=ledger.apply_draft_fields(values,meta.get('ledger_draft_fields') or {},meta.get('ledger_explicit_fields') or ())
        values[2]=number
        values[9]='+'.join(label for key,label in (('cad','cad'),('pdf','pdf'),('countersign','会签版'))
                           if key in {role(r) for r in approved})
        merged,edits,before,missing=ledger.replacement_values(ledger.snapshot(workbook)[0],values)
        # 历史关联可能尚未生成 drawings 行；不能因此丢失原类别。
        original_roles=ledger.file_roles(before[9])
        if not restore and (incoming_roles & original_roles)-{role(r) for r in old}:
            raise ValueError('原总账已有该类文件，但未关联可受控替换的正式记录；请先核对历史关联')
        target_roles=original_roles|incoming_roles|{role(r) for r in approved}
        merged[9]=ledger.roles_text(target_roles)
        for candidate in old:
            bound=metadata(candidate)['ledger_admission']
            if bound.get('sheet')!=edits['edit_sheet'] or bound.get('row')!=edits['edit_row']:
                raise ValueError('旧正式图纸与总账行关联不一致')
            with self.db.connect() as conn:
                links=conn.execute('SELECT l.import_id,r.sheet_name,r.row_index FROM ledger_file_links l '
                    'JOIN ledger_records r ON r.id=l.record_id WHERE l.file_path=?',(candidate['official_file_path'],)).fetchall()
            if any((link['import_id'],link['sheet_name'],link['row_index']) !=
                   (imported['id'],edits['edit_sheet'],edits['edit_row']) for link in links):
                raise ValueError('旧文件被其他总账行引用，不能自动替换')
        restore_source=None
        restore_source_row=None
        image_changed=True
        if restore:
            original=source_plan['replacement']
            changed=original['changed_columns']
            for column in changed:
                if ledger._normal(before[column])!=ledger._normal(original['values'][column]):
                    raise ValueError(f'{ledger.HEADERS[column]}在替换后又被修改，禁止直接恢复覆盖')
            merged=list(before)
            for column in changed:
                merged[column]=original['before_values'][column]
            edits['edit_columns']=set(changed)
            missing=[]
            image_changed=original['image_changed']
            if image_changed:
                if not original.get('after_section_signature'):
                    raise ValueError('旧替换记录未保存截面图指纹，不能自动核实恢复')
                restore_source_row=original['edits']['edit_row']
                if ledger.section_signature(workbook,edits['edit_sheet'],edits['edit_row'],reference_row=restore_source_row)!=original.get('after_section_signature'):
                    raise ValueError('该行截面图在替换后又被修改，禁止直接恢复覆盖')
                restore_source=original['archive_workbook']
                if sha256_file(restore_source)!=original['workbook_sha256']:
                    raise ValueError('归档总账副本损坏，禁止恢复')
        else:
            image_changed=any((metadata(r).get('recognition_evidence') or {}).get('section_preview',{}).get('verified')
                              for r in rows)
            if not image_changed:
                missing.append('截面图')
        if sha256_file(workbook)!=workbook_hash:
            raise ValueError('读取期间总账发生变化，请重试')
        result={'drawing_id':drawing_id,'number':number,'restore':restore,'official':str(official),'pending':str(pending),
                'archive_root':str(archive),'new_ids':[r['id'] for r in rows],'old_ids':[r['id'] for r in old],
                'versions':{str(i):r['version'] for i,r in touched.items()},'files':paths,
                'workbook':str(workbook),'workbook_sha256':workbook_hash,'import_id':imported['id'],
                'before_values':before,'values':merged,'missing_fields':missing,
                'edits':{**edits,'edit_columns':sorted(edits['edit_columns'])},
                'changed_columns':[i for i in (3,5,6,9) if before[i]!=merged[i]],
                'image_changed':bool(image_changed),'restore_source':restore_source,'restore_source_row':restore_source_row,
                'title':main['drawing_title'] or old[0]['drawing_title'],
                'old_titles':{str(r['id']):r['drawing_title'] for r in old}}
        result['role_actions']={role(r):('替换' if any(role(o)==role(r) for o in old) else '补充') for r in rows}
        result['before_section_signature']=ledger.section_signature(workbook,edits['edit_sheet'],edits['edit_row']) if image_changed else None
        if restore:result['restore_values']=merged
        result['confirmation_token']=token(result)
        return result

    def execute(self, preview, *, reason, progress_cb=None, allow_cross_volume: bool = False):
        progress=progress_cb or (lambda text:None)
        if not reason.strip():
            raise UserFacingError('请填写替换或恢复原因')
        service=self.admission
        with service.exclusive(),ExitStack() as resources:
            progress('正在重新核对确认后的文件和总账…')
            service._recover_locked(preview['official'],preview['pending'])
            fresh=self.preview(preview['drawing_id'],official=preview['official'],pending=preview['pending'],restore=preview['restore'])
            if fresh!=preview:
                raise ValueError('确认后图纸、总账或关联已变化，请重新查看差异')
            rows=[self.db.get_drawing(i) for i in fresh['new_ids']]
            operation=uuid.uuid4().hex
            archive=Path(fresh['archive_root'])/operation
            service._check_path(archive)
            archive.mkdir(parents=True,exist_ok=False)
            files=[]
            for item in fresh['files']:
                if item['id'] in fresh['old_ids']:
                    destination=archive/Path(item['path']).name
                    files.append({'drawing_id':item['id'],'src':item['path'],'dst':str(destination),'sha256':item['sha256']})
            old_by_role={role(self.db.get_drawing(i)):self.db.get_drawing(i) for i in fresh['old_ids']}
            for row in rows:
                source=next(p for p in fresh['files'] if p['id']==row['id'])
                # 同角色沿用旧正式文件名；DWG/DXF 格式变化仍使用当前扩展名。
                old=old_by_role.get(role(row))
                destination=Path(fresh['official'])/(fresh['number']+('会签' if role(row)=='countersign' else '')+'.'+row['file_format'])
                filename_key(destination.name)
                occupied=[p for p in destination.parent.iterdir() if p.name.rstrip(' .').casefold()==destination.name.casefold()]
                if occupied and (old is None or any(str(p.resolve())!=old['official_file_path'] for p in occupied)):
                    raise FileExistsError('正式目录同名文件不属于所选旧版本，禁止覆盖')
                files.append({'drawing_id':row['id'],'src':source['path'],'dst':str(destination),'sha256':source['sha256']})
            for item in files:
                service._check_path(Path(item['dst']))
                if Path(item['src']).stat().st_dev!=Path(item['dst']).parent.stat().st_dev and not allow_cross_volume:
                    raise UserFacingError('版本替换暂未启用跨卷移动')
            plan={'id':operation,'database':str(self.db.db_path.resolve()),'kind':'approve','state':'prepared',
                  'official_root':fresh['official'],'pending_root':fresh['pending'],'archive_root':str(archive),
                  'allow_cross_volume':bool(allow_cross_volume),
                  'files':files,'replacement':fresh,'versions':{r['id']:r['version'] for r in rows}}
            options={'new_drawing_no':fresh['number'],'drawing_title':fresh['title'],
                     'manual_confirmed_material':str(fresh['values'][3] or ''),'reviewer':getpass.getuser(),
                     'comment':reason.strip(),'action':'restore_version' if fresh['restore'] else 'replace_version'}
            progress('正在准备并校验原 Excel 的事务副本…')
            ledger.prepare(self.db,plan,rows,{**options,'primary_id':rows[0]['id']},resources,service.guard)
            if fresh['image_changed'] and not fresh['restore']:
                image=Path(plan['ledger']['backup']).parent/'section.png'
                section_asset=archive/'section_new.png'
                shutil.copy2(image,section_asset)
                if sha256_file(section_asset)!=sha256_file(image):
                    raise ValueError('新版截面图归档校验失败')
                fresh['section_asset']=str(section_asset)
            elif fresh['restore']:
                fresh['section_asset']=metadata(rows[0]).get('archived_section_asset','')
            archive_workbook=archive/'ledger_before.xls'
            shutil.copy2(plan['ledger']['backup'],archive_workbook)
            if sha256_file(archive_workbook)!=fresh['workbook_sha256']:
                raise ValueError('旧版总账归档校验失败')
            with archive_workbook.open('r+b') as stream:
                import os
                os.fsync(stream.fileno())
            fresh['archive_workbook']=str(archive_workbook)
            fresh['after_workbook_sha256']=plan['ledger']['after']
            fresh['after_section_signature']=ledger.section_signature(plan['ledger']['prepared'],fresh['edits']['edit_sheet'],fresh['edits']['edit_row']) if fresh['image_changed'] else None
            plan['draft']=options
            service._write(plan)
            try:
                progress('正在归档旧图纸并安装新版本…')
                for item in files:
                    if allow_cross_volume:
                        move_no_replace(
                            Path(item['src']),
                            Path(item['dst']),
                            expected_sha256=item['sha256'],
                            allow_cross_volume=True,
                        )
                    else:
                        move_no_replace(Path(item['src']),Path(item['dst']))
                    if sha256_file(item['dst'])!=item['sha256']:
                        raise OSError('版本文件移动后哈希不一致')
                ledger.install(plan,resources)
                progress('正在提交记录及总账关联…')
                service._commit(plan,rows,rows[0]['id'],options)
            except Exception:
                if not service._committed(plan):
                    service._rollback(plan)
                    resources.close()
                    ledger.cleanup_finished(plan)
                    raise
            plan['state']='committed'
            try:service._write(plan)
            except OSError:pass
            resources.close()
            try:ledger.cleanup_finished(plan)
            except OSError:pass
            return {'operation_id':operation,'drawing_ids':fresh['new_ids'],'archived_ids':fresh['old_ids'],
                    'archive_dir':str(archive),'missing_fields':fresh['missing_fields'],'restored':fresh['restore']}


def commit_archives(service,conn,plan,options,now):
    """在 Admission 同一数据库事务中撤下旧正式成员并保存可恢复关联。"""
    replacement=plan['replacement']
    for did,version in replacement['versions'].items():
        current=conn.execute('SELECT version FROM drawings WHERE id=?',(int(did),)).fetchone()
        if not current or current[0]!=version:
            raise ValueError('替换关联成员版本变化，请刷新重试')
    old_ids=set(replacement['old_ids'])
    for did in old_ids:
        row=dict(conn.execute('SELECT * FROM drawings WHERE id=?',(did,)).fetchone())
        meta=metadata(row)
        item=next(i for i in plan['files'] if i['drawing_id']==did)
        meta['archived_by_operation']=plan['id']
        meta['archived_official_path']=item['src']
        meta['archive_path']=item['dst']
        indexed=conn.execute('SELECT section_image_path FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',
            (replacement['import_id'],replacement['edits']['edit_sheet'],replacement['edits']['edit_row'])).fetchone()
        meta['archived_section_asset']=indexed[0] if indexed else ''
        meta.pop('admission_group',None)
        meta['official_file_path']=''
        meta['admission_status']='superseded'
        meta.setdefault('change_history',[]).append({'operation_id':plan['id'],'action':'version_archived',
            'operator':options['reviewer'],'machine_name':platform.node(),'changed_at':now,'reason':options['comment']})
        conn.execute("UPDATE drawings SET admission_status='superseded',review_status='superseded',"
                     "official_file_path='',staging_file_path='',derived_file_path=?,organized_path='',"
                     "metadata_json=?,version=version+1,updated_at=? WHERE id=?",
                     (item['dst'],json.dumps(meta,ensure_ascii=False),now,did))
        conn.execute('DELETE FROM ledger_file_links WHERE import_id=? AND file_path=?',
                     (replacement['import_id'],item['src']))
        incoming=[dict(conn.execute('SELECT * FROM drawings WHERE id=?',(i,)).fetchone()) for i in replacement['new_ids']]
        new_row=next((r for r in incoming if role(r)==role(row)),None)
        conn.execute('UPDATE excel_records SET linked_drawing_id=? WHERE linked_drawing_id=?',(new_row['id'] if new_row else None,did))
        service._history(conn,row,row['drawing_no'],'superseded','version_archived',options['comment'],options['reviewer'],now)
    # 未替换的文件角色保留正式状态，解除指向旧成员的图组关联。
    for did in replacement['versions']:
        if int(did) in old_ids or int(did) in replacement['new_ids']:continue
        row=dict(conn.execute('SELECT * FROM drawings WHERE id=?',(int(did),)).fetchone())
        meta=metadata(row)
        meta.pop('admission_group',None)
        conn.execute('UPDATE drawings SET metadata_json=?,version=version+1,updated_at=? WHERE id=?',
                     (json.dumps(meta,ensure_ascii=False),now,int(did)))
