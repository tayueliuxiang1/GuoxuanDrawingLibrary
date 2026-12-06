"""单机一致性备份与隔离恢复；恢复只写新空目录，绝不覆盖当前图库。"""
from contextlib import ExitStack,closing
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import uuid

from core.admission import AdmissionService, numbered_archive_root
from core.hashing import sha256_file
from core.sqlite_access import open_database
from modules.ledger_admission import ledger_mutex,workbook_lock


class LibraryBackupService:
    def __init__(self,db,*,official,pending,sandbox,logs=None,guard=None):
        self.db=db
        self.official=Path(official).resolve();self.pending=Path(pending).resolve()
        self.sandbox=Path(sandbox).resolve();self.admission=AdmissionService(db,guard)
        self.guard=guard
        self.logs=Path(logs).resolve() if logs else None

    @staticmethod
    def _catalog_signature(conn):
        digest=hashlib.sha256()
        for table in ('drawings','ledger_imports','ledger_records','ledger_file_links','ledger_images','ledger_unlinked_files'):
            for row in conn.execute(f'SELECT * FROM {table} ORDER BY id'):
                digest.update(json.dumps(list(row),ensure_ascii=False,default=str).encode())
        return digest.hexdigest()

    def create(self,destination,progress=None):
        progress=progress or (lambda text:None)
        destination=Path(destination).expanduser().resolve()
        legacy_archive = self.official.parent / 'VersionArchive'
        numbered_archive = numbered_archive_root(self.official)
        roots=[self.official,self.pending,legacy_archive,numbered_archive,self.sandbox,self.admission.journal_dir]
        if any(destination.is_relative_to(root) for root in roots):
            raise ValueError('备份目标必须位于业务数据目录之外，建议另一块磁盘')
        if self.guard:self.guard.assert_writable(destination,operation='library_backup')
        destination.mkdir(parents=True,exist_ok=True)
        name=datetime.now(timezone.utc).strftime('GDL_%Y%m%dT%H%M%SZ_')+uuid.uuid4().hex[:8]
        temporary=destination/(name+'.incomplete');temporary.mkdir(exist_ok=False)
        database=temporary/'database.db'
        with self.admission.exclusive(),ExitStack() as resources:
            for journal in self.admission.journal_dir.glob('*.json'):
                if json.loads(journal.read_text(encoding='utf-8')).get('state') not in {'committed','rolled_back'}:
                    raise ValueError('存在未完成业务事务，请先恢复后备份')
            progress('正在创建 SQLite 一致性快照…')
            with self.db.connect() as source:
                with closing(open_database(database)) as target,target:source.backup(target)
            sources=set()
            if self.logs and (self.logs/'gdl_events.jsonl').is_file():sources.add(self.logs/'gdl_events.jsonl')
            def evidence_paths(value):
                if isinstance(value,dict):
                    for item in value.values():evidence_paths(item)
                elif isinstance(value,list):
                    for item in value:evidence_paths(item)
                elif isinstance(value,str):
                    try:
                        path=Path(value)
                        if (path.is_absolute() and path.suffix.lower() in {'.json','.md','.csv','.jsonl','.png','.dxf'}
                                and path.resolve().is_relative_to(self.sandbox) and path.is_file()):sources.add(path.resolve())
                    except (OSError,ValueError):pass
            with closing(open_database(database, readonly=True)) as conn,conn:
                conn.row_factory=sqlite3.Row
                signature=self._catalog_signature(conn)
                books=sorted({str(Path(r[0]).resolve()) for r in conn.execute('SELECT workbook_path FROM ledger_imports') if r[0]})
                for workbook in books:
                    resources.enter_context(ledger_mutex(Path(workbook)))
                    resources.enter_context(workbook_lock(Path(workbook)))
                    sources.add(Path(workbook))
                for table,columns in (
                    ('drawings',('source_file_path','derived_file_path','staging_file_path','official_file_path','organized_path','section_image_path')),
                    ('ledger_records',('section_image_path',)),('ledger_images',('asset_path',)),
                    ('ledger_file_links',('file_path',)),('ledger_unlinked_files',('file_path',))):
                    for row in conn.execute('SELECT '+','.join(columns)+' FROM '+table):
                        sources.update(Path(value).resolve() for value in row if value)
                for row in conn.execute('SELECT metadata_json FROM drawings'):
                    meta=json.loads(row[0] or '{}');evidence=meta.get('recognition_evidence') or {}
                    evidence_paths(meta)
                    for value in ((evidence.get('section_preview') or {}).get('path'),
                                  (evidence.get('profile_dimensions') or {}).get('source_path')):
                        if value and Path(value).is_file():sources.add(Path(value).resolve())
                    run=meta.get('sandbox_run_dir')
                    if run and Path(run).resolve().is_relative_to(self.sandbox):
                        for name in ('recognition_results.json','recognition_results.csv','agent_report.json','agent_report.md'):
                            path=Path(run)/name
                            if path.is_file():sources.add(path.resolve())
            # 只遍历程序管理的目录；历史目录仅复制索引中明确关联的文件。
            for root in roots:
                if root==self.sandbox:continue  # 不把历史试验、临时处理副本整目录重复打包。
                if root.is_dir():
                    sources.update(path.resolve() for path in root.rglob('*') if path.is_file() and not path.is_symlink()
                                   and path.name not in {'writer.lock'} and not path.name.endswith('.incomplete'))
            database_files={str(self.db.db_path.resolve())+suffix for suffix in ('','-wal','-shm','-journal')}
            sources={path for path in sources if str(path) not in database_files}
            mappings=[(self.admission.journal_dir,'Data/Database/'+self.admission.journal_dir.name),
                      (self.official,'Data/OfficialLibrary'),(self.pending,'Data/PendingReview'),
                      (legacy_archive,'Data/VersionArchive'),(numbered_archive,'Data/已替换文档'),
                      (self.sandbox,'Data/Sandbox')]
            if self.logs:mappings.insert(0,(self.logs,'Data/Logs'))
            manifest={'schema':1,'created_at':datetime.now(timezone.utc).isoformat(),'database_source':str(self.db.db_path.resolve()),
                      'database_sha256':sha256_file(database),'root_mappings':[], 'files':[],'missing_files':[]}
            known=set()
            for index,path in enumerate(sorted(sources,key=str),1):
                if not path.is_file():
                    manifest['missing_files'].append(str(path));continue
                mapping=next(((root,relative) for root,relative in mappings if path.is_relative_to(root)),None)
                if mapping is None:
                    parent=path.parent
                    relative='Data/External/'+hashlib.sha256(str(parent).encode()).hexdigest()[:16]
                    mapping=(parent,relative);mappings.append(mapping)
                root,relative=mapping
                relative=str(Path(relative)/path.relative_to(root))
                target=(temporary/'files'/relative).resolve()
                if not target.is_relative_to(temporary/'files'):raise ValueError('备份文件路径越界')
                key=relative.casefold()
                if key in known:raise ValueError('备份文件路径冲突')
                known.add(key);target.parent.mkdir(parents=True,exist_ok=True)
                before=sha256_file(path);shutil.copy2(path,target)
                if sha256_file(target)!=before or sha256_file(path)!=before:
                    raise ValueError('备份期间文件发生变化：'+str(path))
                manifest['files'].append({'source':str(path),'relative':relative,'sha256':before})
                progress(f'正在备份 {index}/{len(sources)}：{path.name}')
            if manifest['missing_files']:
                (temporary/'missing_files.json').write_text(json.dumps(manifest['missing_files'],ensure_ascii=False,indent=2),encoding='utf-8')
                raise ValueError('有关联文件缺失，未发布完整备份：'+str(len(manifest['missing_files']))+' 项；保留 .incomplete 供检查')
            with self.db.connect() as conn:
                if self._catalog_signature(conn)!=signature:raise ValueError('备份期间索引发生变化，请重新备份')
            manifest['root_mappings']=[{'source':str(root),'relative':relative} for root,relative in mappings]
            (temporary/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
        finished=destination/name
        temporary.rename(finished)
        return {'backup_dir':str(finished),'files':len(manifest['files']),'database_sha256':manifest['database_sha256']}

    @staticmethod
    def verify(bundle,progress=None):
        progress=progress or (lambda text:None);bundle=Path(bundle).resolve()
        if bundle.name.endswith('.incomplete'):raise ValueError('该目录是未完成的备份，不能用于恢复')
        manifest=json.loads((bundle/'manifest.json').read_text(encoding='utf-8'))
        if manifest.get('schema')!=1 or sha256_file(bundle/'database.db')!=manifest['database_sha256']:
            raise ValueError('备份数据库版本或哈希不匹配')
        for item in manifest['root_mappings']:
            if not (bundle/'files'/item['relative']).resolve().is_relative_to(bundle/'files'):
                raise ValueError('备份根目录映射越界')
        for index,item in enumerate(manifest['files'],1):
            path=(bundle/'files'/item['relative']).resolve()
            if not path.is_relative_to(bundle/'files') or sha256_file(path)!=item['sha256']:
                raise ValueError('备份文件校验失败：'+item['relative'])
            progress(f'正在校验备份 {index}/{len(manifest["files"])}')
        with closing(open_database(bundle/'database.db', readonly=True)) as conn,conn:
            if conn.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('备份数据库完整性检查失败')
        return manifest

    @staticmethod
    def restore_to(bundle,destination,progress=None,*,protected_roots=()):
        """恢复至独立数据根；保持当前运行的图库及原文件完全不动。"""
        progress=progress or (lambda text:None);bundle=Path(bundle).resolve();destination=Path(destination).resolve()
        if destination.exists() and any(destination.iterdir()):raise ValueError('恢复目录必须为空')
        if any(destination.is_relative_to(Path(root).resolve()) or Path(root).resolve().is_relative_to(destination)
               for root in protected_roots):raise ValueError('不能恢复到当前业务或受保护目录中')
        if destination.is_relative_to(bundle) or bundle.is_relative_to(destination):raise ValueError('恢复与备份目录不能重叠')
        manifest=LibraryBackupService.verify(bundle,progress)
        destination.mkdir(parents=True,exist_ok=True)
        marker=destination/'.restore_incomplete';marker.write_text('恢复未完成，不能启用',encoding='utf-8')
        target_db=destination/'Data/Database'/Path(manifest['database_source']).name
        target_db.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(bundle/'database.db',target_db)
        for item in manifest['files']:
            target=(destination/item['relative']).resolve()
            if not target.is_relative_to(destination):raise ValueError('恢复目标越界')
            target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(bundle/'files'/item['relative'],target)
        roots=sorted(manifest['root_mappings'],key=lambda item:len(item['source']),reverse=True)
        def rewrite(value):
            if isinstance(value,dict):return {k:rewrite(v) for k,v in value.items()}
            if isinstance(value,list):return [rewrite(v) for v in value]
            if not isinstance(value,str):return value
            if value.casefold()==manifest['database_source'].casefold():return str(target_db)
            for item in roots:
                prefix=item['source'].rstrip('\\/')
                if value.casefold()==prefix.casefold():return str(destination/item['relative'])
                if value.casefold().startswith(prefix.casefold()+'\\') or value.casefold().startswith(prefix.casefold()+'/'):
                    return str(destination/item['relative']/value[len(prefix)+1:])
            return value
        with closing(open_database(target_db)) as conn,conn:
            for table in ('drawings','ledger_imports','ledger_records','ledger_file_links','ledger_images','ledger_unlinked_files','excel_records','libraries','system_state'):
                columns=[row[1] for row in conn.execute(f'PRAGMA table_info({table})')]
                for row in conn.execute(f'SELECT rowid,* FROM {table}').fetchall():
                    updates={}
                    for column,value in zip(columns,row[1:]):
                        if not isinstance(value,str):continue
                        new=rewrite(value)
                        if column.endswith('_json'):
                            try:new=json.dumps(rewrite(json.loads(value)),ensure_ascii=False)
                            except (ValueError,TypeError):pass
                        if new!=value:updates[column]=new
                    if updates:conn.execute(f'UPDATE {table} SET '+','.join(f'{key}=?' for key in updates)+' WHERE rowid=?',(*updates.values(),row[0]))
            conn.execute('UPDATE libraries SET root_path=?',(str(destination),))
        for path in (destination/'Data/Database').rglob('*.json'):
            try:payload=json.loads(path.read_text(encoding='utf-8'))
            except (ValueError,OSError):continue
            path.write_text(json.dumps(rewrite(payload),ensure_ascii=False,indent=2),encoding='utf-8')
        # 不切换正在使用的配置，只生成独立恢复启动所需的路径说明。
        config={'database':str(target_db),'sandbox':str(destination/'Data/Sandbox'),
                'official':str(destination/'Data/OfficialLibrary'),'pending':str(destination/'Data/PendingReview')}
        (destination/'restore_paths.json').write_text(json.dumps(config,ensure_ascii=False,indent=2),encoding='utf-8')
        import yaml
        config_dir=destination/'Config';config_dir.mkdir(exist_ok=True)
        (config_dir/'local_settings.yaml').write_text(yaml.safe_dump({
            'app':{'data_root':str(destination)},'database':{'sqlite_path':str(target_db)},
            'paths':{'sandbox':str(destination/'Data/Sandbox'),'official_library':config['official'],
                     'pending_review':config['pending'],'logs':str(destination/'Data/Logs'),
                     'backups':str(destination/'Data/Backups')}},allow_unicode=True),encoding='utf-8')
        marker.unlink()
        return {'restored_dir':str(destination),'database':str(target_db),'files':len(manifest['files'])}
