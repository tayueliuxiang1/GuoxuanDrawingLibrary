"""正式图纸作废与源总账、索引的同事务更新。"""
import json
import os
from pathlib import Path
import shutil

from core.admission import metadata
from core.hashing import sha256_file
from modules.drawing_identity import normalize_drawing_no
from modules import ledger_admission as ledger


class MissingLedgerRow(ValueError):
    """The original, readable workbook no longer has this drawing number."""


def binding(db, rows):
    bindings = [metadata(r).get('ledger_admission') or {} for r in rows]
    keys = {(b.get('workbook'), b.get('sheet'), b.get('row')) for b in bindings}
    if len(keys) != 1:
        raise ValueError('正式图组未唯一关联源总账行，作废前需核对')
    workbook, sheet, row = next(iter(keys))
    if (not workbook or not Path(workbook).is_absolute() or not sheet
            or type(row) is not int or row < 1):
        raise ValueError('正式图组未唯一关联源总账行，作废前需核对')
    target = Path(workbook).resolve()
    imported = next((item for item in db.list_ledger_imports()
                     if item['library_id'] == rows[0]['library_id']
                     and _same_workbook(item['workbook_path'], target)), None)
    if not imported or target.suffix.lower() != '.xls':
        raise ValueError('作废需要可回写的原 XLS 总账')
    return target, sheet, row, imported


def locate_bound_row(sheets, sheet, row, number, *, header_match=None):
    name, header, cells = header_match or ledger.match_ledger_headers(sheets)
    key = normalize_drawing_no(ledger._normal(number))
    if not key or name != sheet or row <= header + 1:
        raise ValueError('总账表头、工作表或图号与原绑定不一致，请先核对')
    matches = [r + 1 for _, sheet_cells, _ in sheets
               for (r, c), cell in sheet_cells.items()
               if c == 2 and (sheet_cells is not cells or r > header)
               and normalize_drawing_no(ledger._normal(cell[1])) == key]
    if matches and matches != [row]:
        raise ValueError('总账行已移动或模具编号不唯一，请先核对')
    if matches and normalize_drawing_no(ledger._normal(cells.get((row - 1, 2), (0, ''))[1])) != key:
        raise ValueError('同图号位于其他工作表，请先核对')
    return bool(matches)


def _check_missing_index(conn, rows, part):
    """Check the original index without assuming how the user edited Excel."""
    ids = {r['id'] for r in rows}
    for other in conn.execute("SELECT * FROM drawings WHERE admission_status='approved'"):
        if other['id'] in ids:
            continue
        bound = metadata(dict(other)).get('ledger_admission') or {}
        if (bound.get('workbook') and _same_workbook(bound['workbook'], part['target'])
                and ((bound.get('sheet'), bound.get('row')) == (part['sheet'], part['row'])
                     or normalize_drawing_no(other['drawing_no']) == part['number'])):
            raise ValueError('还有正式图纸依赖此总账绑定，请先人工核对')
    records = conn.execute(
        'SELECT r.id,r.normalized_drawing_no,i.workbook_path FROM ledger_records r '
        'JOIN ledger_imports i ON i.id=r.import_id WHERE r.sheet_name=? AND r.row_index=?',
        (part['sheet'], part['row'])).fetchall()
    matching = [record for record in records if _same_workbook(record['workbook_path'], part['target'])]
    # 总账原件与正式库文件一视同仁：两者都算本图组拥有的索引关联。
    owned = {os.path.normcase(str(Path(value).resolve())) for r in rows
             for value in (r['official_file_path'], r['source_file_path']) if value}
    for record in matching:
        if record['normalized_drawing_no'] != part['number']:
            raise ValueError('总账索引原位置已指向另一图号，请先核对')
        for link in conn.execute('SELECT file_path FROM ledger_file_links WHERE record_id=?', (record['id'],)):
            if os.path.normcase(str(Path(link['file_path']).resolve())) not in owned:
                raise ValueError('总账索引还有其他文件关联，请先核对')
    return [record['id'] for record in matching]


def prepare(db,plan,rows,resources,guard,options):
    approved=[row for row in rows if row['admission_status']=='approved']
    if not approved:return
    if len(approved)!=len(rows):raise ValueError('正式与待审成员混合，不能部分作废')
    target,sheet,row,imported=binding(db,rows)
    number = normalize_drawing_no(rows[0]['drawing_no'])
    if not number or any(normalize_drawing_no(r['drawing_no']) != number for r in rows):
        raise ValueError('正式图组成员图号不一致，请先核对')
    if guard:guard.assert_writable(target,operation='void_ledger')
    resources.enter_context(ledger.ledger_mutex(target))
    resources.enter_context(ledger.workbook_lock(target))
    before=sha256_file(target)
    sheets=ledger.snapshot(target)[0]
    found = locate_bound_row(sheets,sheet,row,rows[0]['drawing_no'])
    if found and options.get('allow_missing_ledger_row'):
        raise ValueError('总账行在确认后重新出现，请重新核对')
    if not found:
        if not options.get('allow_missing_ledger_row'):
            raise MissingLedgerRow('原 XLS 总账中已无该图号，请确认后再清理残留记录')
        part = {'target':str(target),'sheet':sheet,'row':row,'number':number,'before':before}
        with db.connect() as conn:
            _check_missing_index(conn,rows,part)
        plan['missing_ledger_row'] = part
        return
    probe=[None]*15;probe[2]=rows[0]['drawing_no']
    _,edits,values,_=ledger.replacement_values(sheets,probe)
    if (edits['edit_sheet'],edits['edit_row'])!=(sheet,row):raise ValueError('总账行已移动或编号不一致，请重新关联')
    with db.connect() as conn:
        records=conn.execute('SELECT id,normalized_drawing_no,section_image_path FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',
            (imported['id'],sheet,row)).fetchall()
        if len(records)!=1:raise ValueError('作废总账行索引不唯一，请先核对')
        if records[0]['normalized_drawing_no']!=normalize_drawing_no(rows[0]['drawing_no']):
            raise ValueError('源总账与索引的模具编号不一致，请重新索引后核对')
        for drawing in rows:
            if conn.execute('SELECT 1 FROM ledger_file_links WHERE file_path=? AND record_id!=? LIMIT 1',
                            (drawing['official_file_path'],records[0]['id'])).fetchone():
                raise ValueError('正式文件被其他总账行引用，不能自动作废移动')
    previous_values=list(values)
    previous_usage=values[10]
    outgoing={'cad' if r['file_format'] in ('dwg','dxf') else 'countersign' if r['is_countersigned'] else 'pdf' for r in rows}
    outgoing_paths={str(Path(r['official_file_path']).resolve()).casefold() for r in rows}
    # A surviving CAD can share the same role as the outgoing CAD; never subtract
    # categories without checking the individual file associations.
    with db.connect() as conn:
        linked=[dict(r) for r in conn.execute('SELECT * FROM ledger_file_links WHERE record_id=?',(records[0]['id'],))]
        other_rows=[dict(r) for r in conn.execute("SELECT * FROM drawings WHERE admission_status='approved'")
                    if r['id'] not in {item['id'] for item in rows}]
    surviving={r['file_role'] for r in linked if str(Path(r['file_path']).resolve()).casefold() not in outgoing_paths}
    for other in other_rows:
        bound=metadata(other).get('ledger_admission') or {}
        if bound.get('workbook') and _same_workbook(bound['workbook'],target) and (bound.get('sheet'),bound.get('row'))==(sheet,row):
            surviving.add('cad' if other['file_format'] in ('dwg','dxf') else 'countersign' if other['is_countersigned'] else 'pdf')
    remaining=(ledger.file_roles(values[9])-outgoing)|surviving
    values[9]=ledger.roles_text(remaining)
    base=target.parent/('.guoxuan-ledger-'+plan['id']);base.mkdir(exist_ok=False)
    resources.callback(ledger.cleanup_unprepared,plan,target)
    backup,prepared=base/'before.xls',base/'prepared.xls'
    shutil.copy2(target,backup);shutil.copy2(backup,prepared)
    if sha256_file(backup)!=before:raise ValueError('总账备份不一致')
    if remaining:
        receipt=ledger.append_native_xls(prepared,values,edit_sheet=sheet,edit_row=row,edit_columns={9})
        receipt['row_deleted']=False
    else:
        from modules.ledger_row_delete import delete_native_xls_row
        receipt=delete_native_xls_row(prepared,sheet,row,rows[0]['drawing_no'])
    for path in (backup,prepared):
        with path.open('r+b') as stream:os.fsync(stream.fileno())
    plan['ledger']={'target':str(target),'before':before,'after':sha256_file(prepared),
        'backup':str(backup),'prepared':str(prepared),'import_id':imported['id'],'receipt':receipt,'values':values,
        'previous_usage_status':previous_usage,'previous_values':previous_values,
        'previous_section_image_path':records[0]['section_image_path']}
    plan['cleanup_ledger_temp']=True


def _same_workbook(left, right):
    return str(Path(left).resolve()).casefold()==str(Path(right).resolve()).casefold()


def _rebase_drawings(conn,part,plan,now):
    """Rebind live coordinates; preserve deleted coordinates only as historical evidence."""
    receipt=part['receipt']; removed=receipt['row']; sheet=receipt['sheet']
    sequences={int(row):number for row,number in receipt.get('sequence_updates',{}).items()}
    for row in conn.execute('SELECT id,metadata_json FROM drawings').fetchall():
        meta=metadata(dict(row));changed=False
        for key in ('ledger_admission','ledger_void'):
            bound=meta.get(key)
            if not isinstance(bound,dict) or not bound.get('workbook') or not _same_workbook(bound['workbook'],part['target']):continue
            if bound.get('sheet')!=sheet or bound.get('row_deleted'):continue
            bound_row=bound.get('row')
            if not isinstance(bound_row,int):continue
            if bound_row==removed:
                if key=='ledger_admission':
                    meta.setdefault('ledger_void',{})['previous_admission']=dict(bound)
                    meta.pop(key)
                else:bound['row_deleted']=True
                changed=True
            elif bound_row>removed:
                new_row=bound_row-1
                bound['row']=new_row;changed=True
                if key=='ledger_admission' and new_row in sequences:
                    bound['seq_no']=sequences[new_row]
                    if isinstance(meta.get('ledger_fields'),dict):
                        meta['ledger_fields'][ledger.HEADERS[0]]=sequences[new_row]
        if changed:
            meta.setdefault('change_history',[]).append({'operation_id':plan['id'],
                'action':'ledger_row_removed','sheet':sheet,'removed_row':removed,'changed_at':now})
            conn.execute('UPDATE drawings SET metadata_json=?,version=version+1,updated_at=? WHERE id=?',
                (json.dumps(meta,ensure_ascii=False),now,row['id']))


def commit(db,conn,plan,rows,now):
    missing = plan.get('missing_ledger_row')
    if missing:
        if sha256_file(Path(missing['target'])) != missing['before']:
            raise ValueError('总账在确认后发生变化，请重新核对')
        for record_id in _check_missing_index(conn, rows, missing):
            record = conn.execute('SELECT import_id FROM ledger_records WHERE id=?', (record_id,)).fetchone()
            conn.execute('DELETE FROM ledger_records WHERE id=?', (record_id,))
            db._recompute_ledger_import_counts(conn, record['import_id'])
        for record in conn.execute('SELECT id,workbook_path,sheet_name,row_index,drawing_no FROM excel_records').fetchall():
            if (record['sheet_name'] == missing['sheet'] and record['row_index'] == missing['row']
                    and _same_workbook(record['workbook_path'], missing['target'])
                    and normalize_drawing_no(record['drawing_no']) == missing['number']):
                conn.execute('DELETE FROM excel_records WHERE id=?', (record['id'],))
        return
    part=plan.get('ledger')
    if not part:return
    receipt=part['receipt'];values=part['values']
    imports=[dict(r) for r in conn.execute('SELECT id,workbook_path FROM ledger_imports')
             if _same_workbook(r['workbook_path'],part['target'])]
    deleted=bool(receipt.get('row_deleted'))
    sequences={int(row):number for row,number in receipt.get('sequence_updates',{}).items()}
    outgoing_paths={str(Path(r['official_file_path']).resolve()).casefold() for r in rows}
    for imported in imports:
        records=conn.execute('SELECT * FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',
            (imported['id'],receipt['sheet'],receipt['row'])).fetchall()
        if imported['id']==part['import_id'] and len(records)!=1:
            raise ValueError('作废总账行索引不唯一，请重新索引后核对')
        for record in records:
            if deleted:
                conn.execute('DELETE FROM ledger_records WHERE id=?',(record['id'],))
            else:
                raw=json.loads(record['raw_fields_json'] or '{}')
                raw[ledger.HEADERS[9]]=values[9]
                for link in conn.execute('SELECT id,file_path FROM ledger_file_links WHERE record_id=?',(record['id'],)).fetchall():
                    if str(Path(link['file_path']).resolve()).casefold() in outgoing_paths:
                        conn.execute('DELETE FROM ledger_file_links WHERE id=?',(link['id'],))
                from core.ledger_editor import LedgerEditorService
                LedgerEditorService._refresh_index(conn,record['id'])
                conn.execute('UPDATE ledger_records SET category_hint=?,raw_fields_json=?,updated_at=? WHERE id=?',
                    (values[9],json.dumps(raw,ensure_ascii=False),now,record['id']))
        if deleted:
            conn.execute('UPDATE ledger_records SET row_index=row_index-1,updated_at=? WHERE import_id=? AND sheet_name=? AND row_index>?',
                (now,imported['id'],receipt['sheet'],receipt['row']))
            if sequences:
                shifted=conn.execute('SELECT id,row_index,raw_fields_json FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index>=?',
                    (imported['id'],receipt['sheet'],receipt['row'])).fetchall()
                for record in shifted:
                    if record['row_index'] not in sequences:
                        continue
                    number=sequences[record['row_index']]
                    raw=json.loads(record['raw_fields_json'] or '{}')
                    raw[ledger.HEADERS[0]]=number
                    conn.execute('UPDATE ledger_records SET seq_no=?,raw_fields_json=? WHERE id=?',
                        (str(number),json.dumps(raw,ensure_ascii=False),record['id']))
            conn.execute('DELETE FROM ledger_images WHERE import_id=? AND sheet_name=? AND anchor_row=?',
                (imported['id'],receipt['sheet'],receipt['row']))
            import re
            for image in conn.execute('SELECT id,anchor_row,row_span FROM ledger_images WHERE import_id=? AND sheet_name=? AND anchor_row>?',
                    (imported['id'],receipt['sheet'],receipt['row'])).fetchall():
                span=re.sub(r'R(\d+)',lambda match:'R'+str(int(match[1])-int(int(match[1])>receipt['row'])),image['row_span'] or '')
                if span and span[0].isdigit() and ':' in span:
                    span=str(image['anchor_row']-1)+':'+span.split(':',1)[1]
                conn.execute('UPDATE ledger_images SET anchor_row=anchor_row-1,row_span=? WHERE id=?',(span,image['id']))
        conn.execute('UPDATE ledger_imports SET workbook_sha256=?,updated_at=? WHERE id=?',(part['after'],now,imported['id']))
        db._recompute_ledger_import_counts(conn,imported['id'])
    if deleted:
        for record in conn.execute('SELECT id,workbook_path,sheet_name,row_index FROM excel_records').fetchall():
            if not _same_workbook(record['workbook_path'],part['target']) or record['sheet_name']!=receipt['sheet']:continue
            if record['row_index']==receipt['row']:conn.execute('DELETE FROM excel_records WHERE id=?',(record['id'],))
            elif record['row_index']>receipt['row']:
                conn.execute('UPDATE excel_records SET row_index=row_index-1,updated_at=? WHERE id=?',(now,record['id']))
        _rebase_drawings(conn,part,plan,now)
