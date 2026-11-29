"""修改图号时仅重命名当前选中的拆分件，复用文件操作日志及数据库事务。"""
import json
import re
from pathlib import Path

from core.admission import filename_key, metadata
from core.hashing import sha256_file


def prepare(service, state, values, plan, countersigned=None):
    drawing = state['drawing']
    if str(values[2] or '').strip().upper()==str(state['values'][2] or '').strip().upper():
        return state, values  # 只保存名称／材质时，不把旧的候选图号当作用户改号。
    if not drawing or str(values[2] or '').strip().upper() == str(drawing['drawing_no'] or '').strip().upper():
        return state, values
    number = str(values[2] or '').strip().upper()
    filename_key(number)
    members = service.admission.group(drawing['id'])
    if {r['id']:r['version'] for r in members} != state['versions']:
        raise ValueError('图纸已变化，请刷新后修改图号')
    if len(members)>1 and not state.get('explicit_drawing', True):
        raise ValueError('请从图纸界面选中具体拆分文件后修改图号')
    approved = drawing['admission_status']=='approved'
    src = Path(drawing['official_file_path'] if approved else drawing['staging_file_path'] or drawing['derived_file_path']).resolve()
    if not src.is_file():
        raise ValueError('当前拆分文件不存在，无法同步改名')
    with service.db.connect() as conn:
        originals = [r[0] for r in conn.execute('SELECT source_file_path FROM drawings') if r[0]]
    if any(src==Path(p).resolve() for p in originals):
        raise ValueError('当前路径指向原始总图，禁止改名')
    if sha256_file(src)!=drawing['derived_sha256']:
        raise ValueError('拆分文件内容已变化，请核对后重试')
    cs = drawing['is_countersigned'] if countersigned is None else countersigned
    suffix = '会签' if drawing['file_format']=='pdf' and cs else ''
    dst = src.with_name(number+suffix+src.suffix.lower())
    filename_key(dst.name)
    if service.guard:
        service.guard.assert_writable(src,operation='rename_drawing')
        service.guard.assert_writable(dst,operation='rename_drawing')
    if src != dst:
        if any(p!=src and filename_key(p.name)==filename_key(dst.name) for p in src.parent.iterdir()):
            raise FileExistsError(f'当前文件未改名：目标名称已被占用 {dst.name}')
        plan['files']=[{'drawing_id':drawing['id'],'src':str(src),'dst':str(dst),'sha256':sha256_file(src)}]
        plan['rename_root']=str(src.parent)
    state=dict(state);values=list(values)
    state['renamed_file']={'src':str(src),'dst':str(dst)}
    if len(members)>1:
        state['detach_versions']=dict(state['versions'])
        state['versions']={drawing['id']:drawing['version']}
        if approved and state['target'] and state['row']:
            old_values=list(state['values'])
            role='cad' if drawing['file_format'] in ('dwg','dxf') else ('会签版' if drawing['is_countersigned'] else 'pdf')
            mapping={'cad':'cad','dwg':'cad','dxf':'cad','pdf':'pdf','会签':'会签版','会签版':'会签版','会签pdf':'会签版'}
            tokens=[t for t in re.split(r'[+/,，、;；\s]+',str(old_values[9] or '').lower()) if t]
            if not tokens or any(t not in mapping for t in tokens):
                raise ValueError('原总账文件类别不明确，请先核对后改单个文件图号')
            roles={mapping[t] for t in tokens}
            if role not in roles:
                raise ValueError('原总账类别与当前文件不一致，请先核对')
            roles.discard(role)
            old_values[9]='+'.join(r for r in ('cad','pdf','会签版') if r in roles)
            state['detached_ledger']={'sheet':state['sheet'],'row':state['row'],
                                      'record':state['record'],'values':old_values}
            state.update(record=None,row=None)
            values[0]=None
        values[9]='cad' if drawing['file_format'] in ('dwg','dxf') else ('会签版' if cs else 'pdf')
    return state, values


def detach(conn, state, operation_id, now):
    versions=state.get('detach_versions')
    if not versions:
        return
    selected=state['drawing']['id']
    remaining=sorted(did for did in versions if did!=selected)
    group={'id':operation_id,'member_ids':remaining}
    for did,version in versions.items():
        row=conn.execute('SELECT * FROM drawings WHERE id=?',(did,)).fetchone()
        if not row or row['version']!=version:
            raise ValueError('关联记录已变化，请刷新后再改名')
    for did in versions:
        row=dict(conn.execute('SELECT * FROM drawings WHERE id=?',(did,)).fetchone())
        meta=metadata(row)
        if did==selected or len(remaining)==1:
            meta.pop('admission_group',None)
        else:
            meta['admission_group']=group
        if did!=selected and state.get('detached_ledger') and meta.get('ledger_fields'):
            from modules.ledger_admission import HEADERS
            meta['ledger_fields'][HEADERS[9]]=state['detached_ledger']['values'][9]
        conn.execute('UPDATE drawings SET metadata_json=?,version=version+?,updated_at=? WHERE id=?',
                     (json.dumps(meta,ensure_ascii=False),int(did!=selected),now,did))


def update_paths(conn, state, number):
    item=state.get('renamed_file')
    if not item:
        return
    did=state['drawing']['id'];src,dst=item['src'],item['dst']
    row=dict(conn.execute('SELECT * FROM drawings WHERE id=?',(did,)).fetchone())
    meta=metadata(row)
    for field in ('derived_file_path','staging_file_path','official_file_path','organized_path'):
        if row.get(field) and Path(row[field]).resolve()==Path(src):
            conn.execute(f'UPDATE drawings SET {field}=? WHERE id=?',(dst,did))
        if meta.get(field) and Path(meta[field]).resolve()==Path(src):
            meta[field]=dst
    meta['change_history'][-1]['changes']['file_name']={'old':Path(src).name,'new':Path(dst).name}
    conn.execute('UPDATE drawings SET metadata_json=? WHERE id=?',(json.dumps(meta,ensure_ascii=False),did))
    conn.execute('UPDATE ledger_file_links SET file_name=?,file_path=?,detected_drawing_no=? WHERE file_path=?',
                 (Path(dst).name,dst,number,src))
