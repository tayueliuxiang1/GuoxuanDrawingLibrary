"""当前总账索引结果缓存；命中时复用现有索引，不重新插入业务记录。"""
from pathlib import Path
from functools import lru_cache
import hashlib
import json
import os
import sys
import threading
import uuid

from core.hashing import sha256_file
from core.database import utc_now_iso

CACHE_VERSION=1
_LOCKS={}
_LOCKS_GUARD=threading.Lock()
_TABLES=('ledger_records','ledger_file_links','ledger_images','ledger_unlinked_files')


@lru_cache(maxsize=1)
def parser_revision():
    digest=hashlib.sha256(f'ledger-cache:{CACHE_VERSION}'.encode())
    root=Path(__file__).resolve().parents[1]
    for name in ('modules/ledger_index_cache.py','modules/ledger_linker.py','modules/drawing_identity.py',
                 'modules/drawing_organizer.py','modules/excel_catalog.py',
                 'modules/dxf_splitter.py','core/database.py'):
        path=root/name
        if path.is_file():digest.update(name.encode()+path.read_bytes())
    if getattr(sys,'frozen',False):
        stat=Path(sys.executable).stat()
        digest.update(f'{stat.st_size}:{stat.st_mtime_ns}'.encode())
    return digest.hexdigest()


def drawing_signature(folder):
    """与原匹配器一致，只检查目录直接包含的 DWG/DXF/PDF，不递归。"""
    folder=Path(folder).resolve()
    if not folder.is_dir():raise NotADirectoryError(f'图纸目录不存在: {folder}')
    entries=[]
    for path in folder.iterdir():
        if path.suffix.lower() not in {'.dwg','.dxf','.pdf'} or not path.is_file():continue
        stat=path.stat()
        entries.append((path.name,str(path.resolve()),stat.st_size,stat.st_mtime_ns,
                        stat.st_ctime_ns,stat.st_ino))
    entries.sort(key=lambda row:(row[0].casefold(),row[0]))
    encoded=json.dumps({'directory':str(folder),'files':entries},ensure_ascii=False,separators=(',',':'))
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest(),len(entries)


def context(db,excel_path,drawing_dir,assets_dir,library_id,inspect_material):
    workbook=Path(excel_path).expanduser().resolve()
    signature,count=drawing_signature(drawing_dir)
    return {'version':CACHE_VERSION,'database':str(db.db_path.resolve()),'library_id':library_id,
            'workbook_path':str(workbook),'workbook_sha256':sha256_file(workbook),
            'drawing_dir_path':str(Path(drawing_dir).expanduser().resolve()),
            'drawing_dir_signature':signature,'drawing_file_count':count,
            'assets_dir':str(Path(assets_dir).expanduser().resolve()),
            'inspect_material':bool(inspect_material),'parser_revision':parser_revision()}


def context_key(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode('utf-8')).hexdigest()


def assert_inputs_unchanged(value):
    if sha256_file(value['workbook_path'])!=value['workbook_sha256']:
        raise ValueError('导入过程中源总账发生变化，请重新导入')
    if drawing_signature(value['drawing_dir_path'])[0]!=value['drawing_dir_signature']:
        raise ValueError('导入过程中图纸目录发生变化，请重新导入')


def _shape(conn,import_id):
    return {table:list(conn.execute(f'SELECT COUNT(*),COALESCE(MIN(id),0),COALESCE(MAX(id),0) '
                                    f'FROM {table} WHERE import_id=?',(import_id,)).fetchone()) for table in _TABLES}


def _bound(row,value,key):
    if not row:return False
    row=dict(row)
    return (row['library_id']==value['library_id'] and row['workbook_path']==value['workbook_path']
            and row['workbook_sha256']==value['workbook_sha256']
            and row['drawing_dir_path']==value['drawing_dir_path']
            and json.loads(row['summary_json'] or '{}').get('index_cache_key')==key)


def _reuse(db,path,value,key):
    try:
        saved=json.loads(path.read_text(encoding='utf-8'))
        if saved['context']!=value or saved['cache_key']!=key:return None,'context_changed'
        assets=Path(value['assets_dir'])
        for item in saved['assets']:
            asset=Path(item['path'])
            if not asset.resolve().is_relative_to(assets) or not asset.is_file():return None,'asset_missing'
            if sha256_file(asset)!=item['sha256']:return None,'asset_changed'
        assert_inputs_unchanged(value)
        # 不重建索引或改行号，保留人工匹配、备注和既有记录 ID。
        with db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute('SELECT * FROM ledger_imports WHERE id=?',(saved['import_id'],)).fetchone()
            if not _bound(row,value,key):return None,'index_binding_changed'
            if _shape(conn,saved['import_id'])!=saved['index_shape']:return None,'index_records_changed'
            # 用户刚选中这份总账，即使缓存命中也要保持“最近导入总账”语义。
            conn.execute('UPDATE ledger_imports SET updated_at=? WHERE id=?',(utc_now_iso(),saved['import_id']))
        return {'import_id':saved['import_id'],'workbook_path':value['workbook_path'],
                'workbook_sha256':value['workbook_sha256'],'drawing_dir_path':value['drawing_dir_path'],
                'sheet_names':saved['sheet_names'],'stats':db.get_ledger_stats(saved['import_id']),
                'assets_dir':value['assets_dir'],'cache_hit':True,'reused_result':True,
                'drawing_dir_signature':value['drawing_dir_signature'],'cache_key':key},''
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError):
        return None,'cache_missing_or_invalid'


def _store(db,path,value,key,result,guard):
    assert_inputs_unchanged(value)
    with db.connect() as conn:
        conn.execute('BEGIN')
        row=conn.execute('SELECT * FROM ledger_imports WHERE id=?',(result['import_id'],)).fetchone()
        if not _bound(row,value,key):raise ValueError('索引已被其他操作更新，不保存旧缓存')
        shape=_shape(conn,result['import_id'])
        references={r[0] for r in conn.execute('SELECT asset_path FROM ledger_images WHERE import_id=?',
                                              (result['import_id'],)) if r[0]}
        references.update(r[0] for r in conn.execute('SELECT section_image_path FROM ledger_records WHERE import_id=?',
                                                    (result['import_id'],)) if r[0])
    assets=[]
    for item in sorted(references):
        asset=Path(item).resolve()
        if not asset.is_relative_to(Path(value['assets_dir'])) or not asset.is_file():
            raise ValueError('索引图片缺失或不属于当前缓存资源目录')
        assets.append({'path':str(asset),'sha256':sha256_file(asset)})
    payload={'cache_key':key,'context':value,'import_id':result['import_id'],'index_shape':shape,
             'stats':result['stats'],'sheet_names':result['sheet_names'],'assets_dir':value['assets_dir'],
             'assets':assets,'created_at':utc_now_iso()}
    if guard:guard.assert_writable(path,operation='write_ledger_index_cache')
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with temporary.open('x',encoding='utf-8') as stream:
            json.dump(payload,stream,ensure_ascii=False,separators=(',',':'))
            stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
    finally:temporary.unlink(missing_ok=True)


def cached_import(db,excel_path,drawing_dir,*,assets_dir,library_id,safety_guard,
                  inspect_material,material_extractor,progress_cb,build,use_cache=True):
    lock_key=(str(db.db_path.resolve()),str(Path(excel_path).expanduser().resolve()),
              str(Path(drawing_dir).expanduser().resolve()))
    with _LOCKS_GUARD:lock=_LOCKS.setdefault(lock_key,threading.RLock())
    with lock:
        if progress_cb:progress_cb(5,'正在检查当前总账索引缓存…')
        value=context(db,excel_path,drawing_dir,assets_dir,library_id,inspect_material)
        key=context_key(value);path=Path(value['assets_dir'])/'.index_cache'/(key+'.json')
        enabled=use_cache and material_extractor is None
        reason='forced_rebuild' if not use_cache else 'custom_material_extractor'
        if enabled:
            hit,reason=_reuse(db,path,value,key)
            if hit:
                if progress_cb:progress_cb(100,'总账索引命中缓存，已复用现有记录和图片')
                return hit
        result=build(db,excel_path,drawing_dir,assets_dir=assets_dir,library_id=library_id,
                     safety_guard=safety_guard,inspect_material=inspect_material,
                     material_extractor=material_extractor,progress_cb=progress_cb,_cache_context=value)
        result.update(cache_hit=False,reused_result=False,cache_saved=False,cache_miss_reason=reason,
                      cache_key=key,assets_dir=value['assets_dir'],drawing_dir_signature=value['drawing_dir_signature'])
        if enabled:
            try:
                _store(db,path,value,key,result,safety_guard);result['cache_saved']=True
            except Exception as exc:result['cache_write_error']=str(exc)
        return result
