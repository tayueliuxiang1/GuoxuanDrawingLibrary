"""界面业务字段编辑：原表副本验证、文件日志、数据库同次提交及失败恢复。"""
from contextlib import ExitStack
import getpass
import json
import os
from pathlib import Path
import platform
import shutil
import uuid

from core.admission import AdmissionService, metadata
from core.database import utc_now_iso, LOCKED_REVIEW_STATUSES
from core.hashing import sha256_file
from modules import ledger_admission as ledger


class LedgerEditorService:
    def __init__(self, db, guard=None):
        self.db, self.guard = db, guard
        self.admission = AdmissionService(db, guard)

    @staticmethod
    def _check_number_conflict(conn,state,values):
        drawing=state['drawing']
        if not drawing or drawing['admission_status']!='approved':return
        from modules.drawing_identity import normalize_drawing_no
        number=normalize_drawing_no(str(values[2] or ''))
        if number==normalize_drawing_no(drawing['drawing_no']):return
        for other in conn.execute("SELECT id,drawing_no FROM drawings WHERE library_id=? AND admission_status='approved'",(drawing['library_id'],)):
            if other['id'] not in state['versions'] and normalize_drawing_no(other['drawing_no'])==number:
                raise ValueError('修改后的模具编号与其他正式图组冲突，请先人工核对')

    @staticmethod
    def _refresh_index(conn,record_id):
        from modules.drawing_organizer import format_group_type_display
        from modules.ledger_linker import _evaluate_material_conflict
        from modules.drawing_identity import _canonical_material_key
        record=conn.execute('SELECT * FROM ledger_records WHERE id=?',(record_id,)).fetchone()
        links=conn.execute('SELECT * FROM ledger_file_links WHERE record_id=?',(record_id,)).fetchall()
        messages=[];materials={}
        for link in links:
            variants=json.loads(link['material_variants_json'] or '[]')
            if not variants and link['extracted_material']:variants=[link['extracted_material']]
            conflict,detail=_evaluate_material_conflict(record['material'],{
                'extracted_material':link['extracted_material'],'material_variants':variants,
                'internal_conflict':len({_canonical_material_key(v) for v in variants if v})>1})
            conn.execute('UPDATE ledger_file_links SET material_conflict=?,conflict_detail=? WHERE id=?',(int(conflict),detail,link['id']))
            if conflict:messages.append(link['file_name']+': '+detail)
            if link['extracted_material']:materials[_canonical_material_key(link['extracted_material'])]=link['extracted_material']
        if len(materials)>1:messages.append('同一图号关联图纸的原始材质存在差异：'+', '.join(materials.values()))
        status=('未找到对应图纸' if not links else '待人工确认'
                if record['has_duplicate_no'] and not all(link['is_confirmed'] for link in links) else '已匹配')
        if status=='已匹配':conn.execute('UPDATE ledger_file_links SET is_confirmed=1 WHERE record_id=?',(record_id,))
        roles={link['file_role'] for link in links}
        types=format_group_type_display(has_cad='cad' in roles,has_pdf='pdf' in roles,has_countersign='countersign' in roles)
        conn.execute('UPDATE ledger_records SET matched_file_count=?,matched_file_types=?,match_status=?,has_material_conflict=?,material_conflict_detail=? WHERE id=?',
            (len(links),types,status,int(bool(messages)),' | '.join(messages),record_id))

    def load(self, *, drawing_id=None, record_id=None):
        drawing = self.db.get_drawing(drawing_id) if drawing_id is not None else None
        record = self.db.get_ledger_record_detail(record_id) if record_id is not None else None
        if record and not drawing:
            imported_record=self.db.get_ledger_import(record['import_id'])
            linked_paths={str(Path(link['file_path']).resolve()).casefold() for link in record.get('links',[]) if link.get('file_path')}
            candidates=[]
            with self.db.connect() as conn:
                for candidate in conn.execute("SELECT * FROM drawings WHERE library_id=? AND admission_status='approved'",(imported_record['library_id'],)):
                    candidate=dict(candidate); receipt=metadata(candidate).get('ledger_admission') or {}
                    same_receipt=(receipt.get('workbook') and Path(receipt['workbook']).resolve()==Path(imported_record['workbook_path']).resolve()
                                  and receipt.get('sheet')==record['sheet_name'] and receipt.get('row')==record['row_index'])
                    same_path=candidate['official_file_path'] and str(Path(candidate['official_file_path']).resolve()).casefold() in linked_paths
                    if same_receipt or (not receipt and same_path):
                        candidates.append(candidate)
            groups={tuple(r['id'] for r in self.admission.group(candidate['id'])) for candidate in candidates}
            if len(groups)>1:
                raise ValueError('该总账行关联多个正式图组，请先核对关联，禁止任意选择一组修改')
            if candidates:drawing=candidates[0]
        if not drawing and not record:
            raise ValueError("请选择图纸或总账记录")
        meta = metadata(drawing) if drawing else {}
        if drawing and drawing['admission_status']=='superseded':
            raise ValueError('旧版本归档仅供留痕，请从当前正式版本恢复后编辑')
        if drawing:
            from modules.review_metadata import enrich
            meta=enrich(drawing,meta)
        if record:
            imported = self.db.get_ledger_import(record['import_id'])
        else:
            official_path = drawing.get('official_file_path')
            imported = self.db.get_current_ledger_import(
                drawing['library_id'], Path(official_path).parent if official_path else None,
            )
        group=self.admission.group(drawing['id']) if drawing else []
        if drawing and any((member['admission_status']=='approved')!=(drawing['admission_status']=='approved') for member in group):
            raise ValueError('图组混有正式与未入库成员，请先核对状态，禁止部分同步')
        is_draft=bool(drawing and drawing['admission_status']!='approved')
        draft_fields=meta.get('ledger_draft_fields') or {}
        if is_draft:
            drafts=[metadata(member).get('ledger_draft_fields') for member in group if metadata(member).get('ledger_draft_fields')]
            if drafts and any(d!=drafts[0] for d in drafts):
                raise ValueError('图组存在不同的人工草稿，请先核对后统一保存')
            if drafts:draft_fields=drafts[0]
        values = [None]*15
        receipt = {} if is_draft else (meta.get('ledger_admission') or {})
        if not record and receipt.get('workbook'):
            imported=next((item for item in self.db.list_ledger_imports()
                if item['library_id']==drawing['library_id'] and Path(item['workbook_path']).resolve()==Path(receipt['workbook']).resolve()),None)
            if not imported:
                raise ValueError('图纸关联的当前总账索引已缺失，请先重新导入该总账')
        sheet = record['sheet_name'] if record else receipt.get('sheet')
        row = int(record['row_index']) if record else receipt.get('row')
        digest = None
        target = None
        if imported and not is_draft:
            if drawing and imported['library_id'] != drawing['library_id']:
                raise ValueError("最近总账属于其他图库，请先选择当前图库的总账")
            target = Path(imported['workbook_path']).resolve()
            if receipt.get('workbook') and Path(receipt['workbook']).resolve() != target:
                raise ValueError("已入库记录关联的总账与当前总账不同，禁止写入其他文件")
            if target.suffix.lower() != '.xls':
                raise ValueError("当前安全编辑支持 XLS 总账")
            digest = sha256_file(target)
            sheets, _ = ledger.snapshot(target)
            if sha256_file(target) != digest:
                raise ValueError("读取期间总账发生变化，请重新打开")
            matches = []
            for name, cells, _ in sheets:
                for r in sorted({r for r, _ in cells}):
                    if [ledger._normal(cells.get((r,c),(0,''))[1]) for c in range(15)] == list(map(ledger._normal,ledger.HEADERS)):
                        matches.append((name,r,cells))
            if len(matches) != 1:
                raise ValueError("总账表头不唯一或不匹配")
            name, header, cells = matches[0]
            if sheet and sheet != name:
                raise ValueError("目标工作表与原表不符")
            sheet = name
            if not row and drawing and drawing['drawing_no']:
                matching = {r+1 for (r,c),cell in cells.items() if c==2 and r>header
                            and ledger._normal(cell[1])==ledger._normal(drawing['drawing_no'])}
                if len(matching)>1:
                    raise ValueError("总账中存在多个相同模具编号，请在当前总账页选择具体行")
                row = next(iter(matching),None)
            if row:
                expected = record['raw_drawing_no'] if record else receipt.get('mould_number') or drawing['drawing_no']
                if ledger._normal(cells.get((row-1,2),(0,''))[1]) != ledger._normal(expected):
                    raise ValueError("总账行号或模具编号已变化，请重新导入核对，禁止改写其他行")
                values = [cells.get((row-1,c),(0,None))[1] for c in range(15)]
        if drawing:
            if not row:
                number = drawing['drawing_no'] or meta.get('manual_proposed_drawing_no') or meta.get('m3_proposed_drawing_no','')
                values[2] = number
                import re
                values[1] = re.sub(r'-\d+$','',number)
                values[3] = meta.get('manual_confirmed_material', (meta.get('recognition_evidence') or {}).get('extracted_material',''))
                values[9] = '会签版' if drawing['is_countersigned'] else drawing['file_format']
                from modules.profile_dimensions import for_ledger
                dimensions=for_ledger(meta)
                values[5],values[6]=dimensions['width_mm'],dimensions['height_mm']
            explicit={key for member in group for key in (metadata(member).get('ledger_explicit_fields') or [])}
            values=ledger.apply_draft_fields(values,draft_fields,explicit)
        if drawing:
            fresh_group=self.admission.group(drawing['id'])
            if ({r['id']:r['version'] for r in group}!={r['id']:r['version'] for r in fresh_group}
                    or next(r for r in fresh_group if r['id']==drawing['id'])['version']!=drawing['version']):
                raise ValueError('读取期间图纸信息已变化，请重新打开编辑窗口')
        if not record and imported and row:
            with self.db.connect() as conn:
                indexed=conn.execute('SELECT id FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',
                    (imported['id'],sheet,row)).fetchone()
            if indexed:record=self.db.get_ledger_record_detail(indexed['id'])
        from modules.profile_dimensions import for_ledger
        suggestions=for_ledger(meta) if drawing else {}
        return {'drawing':drawing,'record':record,'imported':imported,'target':str(target) if target else None,
                'dimension_suggestions':suggestions,
                'recognition_updates':{drawing['id']:(meta.get('recognition_evidence') or {}).get('profile_dimensions')} if drawing else {},
                'explicit_drawing':drawing_id is not None,
                'sheet':sheet,'row':row,'hash':digest,'values':values,
                'title':(drawing['drawing_title'] if meta.get('manual_title_overridden') else
                         drawing['drawing_title'] or (meta.get('recognition_evidence') or {}).get('extracted_title','')) if drawing else None,
                'versions':{r['id']:r['version'] for r in group}}

    def _database_commit(self, plan, state, values, title, is_countersigned=None):
        now=utc_now_iso(); actor=getpass.getuser(); machine=platform.node()
        drawing=state['drawing']; record=state['record']
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._check_number_conflict(conn,state,values)
            from core.drawing_rename import detach, update_paths
            detach(conn,state,plan['id'],now)
            if plan.get('ledger') and 'seq_no' in plan['ledger']['receipt']:
                values[0]=plan['ledger']['receipt']['seq_no']
            for did, version in state['versions'].items():
                current=conn.execute('SELECT * FROM drawings WHERE id=?',(did,)).fetchone()
                if not current or current['version']!=version:
                    raise ValueError('图纸已发生变化，请重新打开编辑窗口')
                old=dict(current); meta=metadata(old)
                changes={'excel_fields':{'old':dict(zip(ledger.HEADERS,state['values'])),
                                        'new':dict(zip(ledger.HEADERS,values))},
                         'drawing_title':{'old':old['drawing_title'],'new':title}}
                meta.setdefault('change_history',[]).append({'operation_id':plan['id'],'changes':changes,
                    'operator':actor,'machine_name':machine,'changed_at':now})
                refreshed=state.get('recognition_updates',{}).get(did)
                if refreshed:meta.setdefault('recognition_evidence',{})['profile_dimensions']=refreshed
                descriptor=plan.get('section_descriptor')
                if descriptor and plan.get('section_source_id')==did and plan.get('ledger',{}).get('receipt',{}).get('section_inserted'):
                    meta.setdefault('recognition_evidence',{})['section_preview']=descriptor
                    meta['change_history'][-1]['changes']['section_preview']={'old':None,'new':descriptor['path']}
                meta['manual_confirmed_material']=values[3] or ''
                meta['manual_title_overridden']=True
                if plan.get('ledger'):
                    meta['ledger_fields']={h:v for h,v in zip(ledger.HEADERS,values) if h!=ledger.HEADERS[4]}
                    meta['ledger_admission']={'workbook':state['target'],'operation_id':plan['id'],**plan['ledger']['receipt']}
                    meta.pop('ledger_draft_fields',None)
                    number=str(values[2] or '').strip().upper()
                else:
                    meta['ledger_draft_fields']={h:v for h,v in zip(ledger.HEADERS,values) if h!=ledger.HEADERS[4]}
                    meta['ledger_explicit_fields']=plan.get('explicit_ledger_fields',[])
                    meta['manual_proposed_drawing_no']=str(values[2] or '')
                    number=old['drawing_no'] if old['review_status'] in LOCKED_REVIEW_STATUSES else str(values[2] or '')
                conn.execute('UPDATE drawings SET drawing_no=?, drawing_title=?, metadata_json=?, version=version+1, updated_at=? WHERE id=? AND version=?',
                    (number,title or '',json.dumps(meta,ensure_ascii=False),now,did,version))
                if drawing and did==drawing['id'] and is_countersigned is not None and old['file_format']=='pdf':
                    source='manual_on' if is_countersigned else 'manual_off'
                    meta.update(is_countersigned=bool(is_countersigned),countersign_source=source)
                    meta['change_history'][-1]['changes']['is_countersigned']={'old':bool(old['is_countersigned']),'new':bool(is_countersigned)}
                    conn.execute('UPDATE drawings SET is_countersigned=?,countersign_source=?,metadata_json=? WHERE id=?',
                        (int(bool(is_countersigned)),source,json.dumps(meta,ensure_ascii=False),did))
                conn.execute('INSERT INTO review_history(drawing_id,action,old_drawing_no,new_drawing_no,old_status,new_status,comment,reviewer,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                    (did,'edit_information',old['drawing_no'],number,old['review_status'],old['review_status'],
                     '；'.join([f"{header}：{before if before is not None else '空'} → {after if after is not None else '空'}"
                         for header,before,after in zip(ledger.HEADERS,state['values'],values) if header!=ledger.HEADERS[4] and before!=after]
                         + ([f"名称：{old['drawing_title']} → {title or '空'}"] if old['drawing_title']!=(title or '') else [])
                         + [f'操作人：{actor}',f'电脑：{machine}']),actor,now))
                update_paths(conn,state,number)
            if plan.get('ledger'):
                imported=state['imported']; receipt=plan['ledger']['receipt']
                if 'seq_no' in receipt:values[0]=receipt['seq_no']
                if record:
                    current=conn.execute('SELECT * FROM ledger_records WHERE id=?',(record['id'],)).fetchone()
                    if not current or any(record.get(key)!=current[key] for key in current.keys()):
                        raise ValueError('总账索引已变化，请重新打开')
                indexed=conn.execute('SELECT * FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',
                    (imported['id'],receipt['sheet'],receipt['row'])).fetchone()
                detached=state.get('detached_ledger')
                old_index=None
                if detached:
                    old_index=conn.execute('SELECT * FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',
                        (imported['id'],detached['sheet'],detached['row'])).fetchone()
                    expected=detached['record']
                    if expected and (not old_index or any(expected.get(k)!=old_index[k] for k in old_index.keys())):
                        raise ValueError('原总账索引已变化，请重新打开')
                if not indexed:
                    conn.execute('INSERT INTO ledger_records(import_id,sheet_name,row_index,raw_drawing_no,normalized_drawing_no,updated_at) VALUES (?,?,?,?,?,?)',
                        (imported['id'],receipt['sheet'],receipt['row'],str(values[2]),str(values[2]),now))
                    indexed=conn.execute('SELECT * FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',
                        (imported['id'],receipt['sheet'],receipt['row'])).fetchone()
                raw=json.loads(indexed['raw_fields_json'] or '{}')
                raw.update({h:v for h,v in zip(ledger.HEADERS,values) if h!=ledger.HEADERS[4]})
                if plan.get('section_descriptor') and receipt.get('section_inserted'):
                    descriptor=plan['section_descriptor']
                    ledger.commit_section_index(conn,imported['id'],indexed['id'],receipt,descriptor)
                from modules.drawing_identity import normalize_drawing_no
                params=[str(values[i] if values[i] is not None else '') for i in (0,1,2)]
                params += [normalize_drawing_no(str(values[2])),str(values[3] if values[3] is not None else ''),
                           str(values[5] if values[5] is not None else ''),str(values[6] if values[6] is not None else ''),
                           str(values[13] if values[13] is not None else ''),str(values[9] if values[9] is not None else ''),json.dumps(raw,ensure_ascii=False),now,
                           imported['id'],receipt['sheet'],receipt['row']]
                conn.execute('UPDATE ledger_records SET seq_no=?,project_no=?,raw_drawing_no=?,normalized_drawing_no=?,material=?,width_mm=?,height_mm=?,profile_type=?,category_hint=?,raw_fields_json=?,updated_at=? WHERE import_id=? AND sheet_name=? AND row_index=?',params)
                indexed_title=title if drawing else (str(values[13] or '') if indexed['drawing_title'] in ('',indexed['profile_type']) else indexed['drawing_title'])
                conn.execute('UPDATE ledger_records SET drawing_title=? WHERE id=?',(indexed_title or '',indexed['id']))
                conn.execute('UPDATE ledger_imports SET workbook_sha256=?,updated_at=? WHERE id=?',(plan['ledger']['after'],now,imported['id']))
                if old_index:
                    old_raw=json.loads(old_index['raw_fields_json'] or '{}')
                    old_raw[ledger.HEADERS[9]]=detached['values'][9]
                    conn.execute('UPDATE ledger_records SET category_hint=?,raw_fields_json=?,updated_at=? WHERE id=?',
                        (detached['values'][9],json.dumps(old_raw,ensure_ascii=False),now,old_index['id']))
                    conn.execute('UPDATE ledger_file_links SET record_id=? WHERE record_id=? AND file_path=?',
                        (indexed['id'],old_index['id'],state['renamed_file']['dst']))
                for did in state['versions']:
                    linked=conn.execute('SELECT * FROM drawings WHERE id=?',(did,)).fetchone()
                    file_path=linked['official_file_path']
                    if file_path:
                        role='countersign' if linked['is_countersigned'] else ('cad' if linked['file_format'] in ('dwg','dxf') else 'pdf')
                        existing_link=conn.execute('SELECT id FROM ledger_file_links WHERE record_id=? AND file_path=?',(indexed['id'],file_path)).fetchone()
                        if existing_link:
                            conn.execute('UPDATE ledger_file_links SET file_role=?,is_countersigned=? WHERE id=?',(role,linked['is_countersigned'],existing_link['id']))
                        else:
                            evidence=metadata(dict(linked)).get('recognition_evidence') or {}
                            conn.execute('INSERT INTO ledger_file_links(import_id,record_id,file_name,file_path,file_ext,file_role,is_countersigned,detected_drawing_no,extracted_material,material_variants_json) VALUES (?,?,?,?,?,?,?,?,?,?)',
                                (imported['id'],indexed['id'],Path(file_path).name,file_path,'.'+linked['file_format'],role,linked['is_countersigned'],str(values[2]),
                                 str(evidence.get('extracted_material') or ''),json.dumps(evidence.get('material_variants') or [],ensure_ascii=False)))
                conn.execute('UPDATE ledger_records SET has_duplicate_no=(SELECT COUNT(*)>1 FROM ledger_records other WHERE other.import_id=ledger_records.import_id AND other.normalized_drawing_no=ledger_records.normalized_drawing_no) WHERE import_id=?',(imported['id'],))
                affected={str(values[2]),str(state['values'][2] or '')}
                from modules.drawing_identity import normalize_drawing_no
                affected={normalize_drawing_no(number) for number in affected}
                for entry in conn.execute('SELECT id,normalized_drawing_no FROM ledger_records WHERE import_id=?',(imported['id'],)).fetchall():
                    if entry['normalized_drawing_no'] in affected:self._refresh_index(conn,entry['id'])
                if old_index:self._refresh_index(conn,old_index['id'])
                self.db._recompute_ledger_import_counts(conn,imported['id'])
            conn.execute('INSERT INTO system_state(key,value,updated_at) VALUES (?,?,?)',
                ('ledger_edit:'+plan['id'],json.dumps({'old':state['values'],'new':values,'operator':actor,'machine':machine},ensure_ascii=False),now))
            conn.execute("INSERT INTO system_state(key,value,updated_at) VALUES (?,'committed',?)",('admission_operation:'+plan['id'],now))

    def save(self, state, values, *, title=None, is_countersigned=None):
        if len(values)!=15:
            raise ValueError('总账字段数量不匹配')
        values=list(values); values[4]=state['values'][4]
        drawing=state['drawing']; draft=bool(drawing and drawing['admission_status']!='approved')
        auto_dimensions={}
        if drawing:
            for index,key in ((5,'width_mm'),(6,'height_mm')):
                suggested=(state.get('dimension_suggestions') or {}).get(key)
                if (state['values'][index] in (None,'') and suggested is not None
                        and (values[index] in (None,'') or values[index]==suggested)):
                    values[index]=suggested;auto_dimensions[ledger.HEADERS[index]]=suggested
            if auto_dimensions:
                path=Path(drawing['official_file_path'] or drawing['staging_file_path'] or drawing['derived_file_path'])
                if not path.is_file() or sha256_file(path)!=drawing['derived_sha256']:
                    raise ValueError('当前图纸版本变化，不能采用原尺寸识别结果')
        if not draft and not state.get('target'):
            raise ValueError('请先导入当前图库的历史 Excel 总账，正式信息修改需要同步原表')
        if drawing and drawing['file_format']=='pdf' and is_countersigned is not None and values[9] in ('pdf','PDF','会签版'):
            values[9]='会签版' if is_countersigned else 'pdf'
        if values[2]!=state['values'][2] and values[1]==state['values'][1]:
            import re
            values[1]=re.sub(r'-\d+$','',str(values[2] or ''))
        if not draft and not str(values[2] or '').strip():
            raise ValueError('模具编号不能为空')
        plan={'id':uuid.uuid4().hex,'database':str(self.db.db_path.resolve()),'kind':'ledger_edit',
              'state':'prepared','files':[],'official_root':None,'pending_root':None}
        if draft:
            explicit={key for member in self.admission.group(drawing['id'])
                      for key in (metadata(member).get('ledger_explicit_fields') or [])}
            explicit.update(ledger.HEADERS[i] for i in range(15) if i!=4 and values[i]!=state['values'][i])
            plan['explicit_ledger_fields']=sorted(explicit)
        with self.admission.exclusive(), ExitStack() as resources:
            self.admission._recover_locked()
            from core.drawing_rename import prepare
            state,values=prepare(self,state,values,plan,is_countersigned)
            with self.db.connect() as conn:self._check_number_conflict(conn,state,values)
            if not draft and state['target']:
                target=Path(state['target'])
                imported=self.db.get_ledger_import(state['imported']['id'])
                if not imported or Path(imported['workbook_path']).resolve()!=target.resolve() or imported['library_id']!=state['imported']['library_id']:
                    raise ValueError('总账关联来源已变化，请重新打开编辑窗口')
                if self.guard:self.guard.assert_writable(target,operation='edit_ledger')
                resources.enter_context(ledger.ledger_mutex(target))
                resources.enter_context(ledger.workbook_lock(target))
                if sha256_file(target)!=state['hash']:
                    raise ValueError('Excel 已被其他程序修改，请重新打开编辑窗口')
                base=target.parent/('.guoxuan-ledger-'+plan['id']);base.mkdir()
                resources.callback(ledger.cleanup_unprepared,plan,target)
                backup=base/'before.xls';prepared=base/'prepared.xls'
                shutil.copy2(target,backup);shutil.copy2(backup,prepared)
                changed={i for i in range(15) if i!=4 and values[i]!=state['values'][i]}
                detached=state.get('detached_ledger')
                if detached:
                    ledger.append_native_xls(prepared,detached['values'],edit_sheet=detached['sheet'],
                                             edit_row=detached['row'],edit_columns={9})
                section_image=None
                from modules.section_preview import prepare_ledger_section
                from modules.review_metadata import enrich
                for did in sorted(state['versions'],key=lambda item:self.db.get_drawing(item)['file_format'] not in ('dwg','dxf')):
                    candidate=self.db.get_drawing(did)
                    candidate_meta=enrich(candidate,metadata(candidate))
                    descriptor=prepare_ledger_section(self.db,candidate,candidate_meta,base/'section.png',self.guard)
                    if descriptor:
                        section_image=str(base/'section.png');plan['section_descriptor']=descriptor;plan['section_source_id']=did
                        break
                if state['row']:
                    receipt=ledger.append_native_xls(prepared,values,section_image,edit_sheet=state['sheet'],edit_row=state['row'],edit_columns=changed,
                        fill_missing_section=True)
                else:
                    receipt=ledger.append_native_xls(prepared,values,section_image) if section_image else ledger.append_native_xls(prepared,values)
                for p in (backup,prepared):
                    with p.open('r+b') as stream:os.fsync(stream.fileno())
                plan['ledger']={'target':str(target),'before':state['hash'],'after':sha256_file(prepared),
                    'backup':str(backup),'prepared':str(prepared),'import_id':state['imported']['id'],'receipt':receipt}
                plan['cleanup_ledger_temp']=True
            self.admission._write(plan)
            try:
                from core.admission import move_no_replace
                for item in plan['files']:
                    move_no_replace(Path(item['src']),Path(item['dst']))
                    if sha256_file(item['dst'])!=item['sha256']:
                        raise OSError('改名后文件校验失败')
                ledger.install(plan,resources)
                self._database_commit(plan,state,values,title if title is not None else state['title'],is_countersigned)
            except Exception:
                if not self.admission._committed(plan):
                    self.admission._rollback(plan)
                    resources.close()
                    try:ledger.cleanup_finished(plan)
                    except OSError:pass
                    raise
            plan['state']='committed'
            try:self.admission._write(plan)
            except OSError:pass  # 提交已完成，保留 prepared 日志供启动恢复收尾。
            resources.close()
            try:ledger.cleanup_finished(plan)
            except OSError:pass
        return {'draft':draft,'new_row':not state['row'] and bool(plan.get('ledger')),
                'excel_synced':bool(plan.get('ledger')),'auto_dimensions':auto_dimensions,
                'section_warning':('未取得可靠的截面局部缓存，图片未补入；原 Excel 已有图片不改动。'
                    if plan.get('ledger') and not plan.get('section_descriptor') and not (state.get('record') or {}).get('section_image_path') else ''),
                'section_inserted':bool(plan.get('ledger',{}).get('receipt',{}).get('section_inserted'))}
