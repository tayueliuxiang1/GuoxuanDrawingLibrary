"""显式图纸版本替换：差异确认、旧版留档、同事务总账更新及受控恢复。"""
from contextlib import ExitStack
import getpass
import hashlib
import json
from pathlib import Path
import platform
import re
import shutil
import uuid

from core.admission import (
    AdmissionService, NUMBERED_ARCHIVE_LAYOUT, check_admission_directory, metadata,
    filename_key, move_no_replace, numbered_archive_name, numbered_archive_root,
)
from core.hashing import sha256_file
from core.user_facing_error import UserFacingError
from modules import ledger_admission as ledger
from modules.drawing_identity import normalize_drawing_no


def role(row):
    """判定文件角色：CAD 只看格式；会签 PDF 才有 countersign 角色。

    审核页会把「会签 PDF」勾选值覆盖到当前成员上，历史数据里也可能存在
    文件名带「会签」但 is_countersigned 未落库的 PDF。这里以文件格式、
    落库标记、文件名为序判定，避免把 CAD 误认成会签，或把会签 PDF 误认成
    普通 PDF 而挡住「普通 PDF 已在库、会签版作为新角色入库」的路径。
    """
    def value(key, default=None):
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return default

    fmt = str(value('file_format') or '').strip().lower()
    if fmt in ('dwg', 'dxf'):
        return 'cad'
    if fmt != 'pdf':
        return fmt
    if value('is_countersigned'):
        return 'countersign'
    for key in ('derived_file_path', 'official_file_path', 'staging_file_path',
                'organized_path', 'source_file_path'):
        path = str(value(key) or '')
        if path and '会签' in Path(path).stem:
            return 'countersign'
    return 'pdf'


def numbered_archive_source_name(number, role, extension, sequence):
    """总账原图与正式库旧版共用同一套 `图号（序号）` 命名。

    现场约定：归档名只在图号后追加 `（数字）`，同一图号有多份就按 1、2、3 连续排序，
    不再额外加 `_总账原件` 之类后缀区分；来源靠序号先后体现。
    """
    return numbered_archive_name(number, role, extension, sequence)


def token(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode('utf-8')).hexdigest()


class DrawingReplacementService:
    def __init__(self, db, safety_guard=None):
        self.db = db
        self.admission = AdmissionService(db,safety_guard)

    def matching_approved(self, library_id, number):
        """Find formal records by engineering drawing number within the active library."""
        number = normalize_drawing_no(number)
        if not number:
            return []
        with self.db.connect() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM drawings WHERE library_id=? AND admission_status='approved'",
                (library_id,)) if normalize_drawing_no(row['drawing_no']) == number]

    def _ledger_row_sources(self, import_id, sheet, row, *, exclude, official, drawing_dir,
                            keep_roles=None):
        """该总账行在历史图纸目录里关联的同名旧图（移动归档的对象）。

        只收：文件存在、落在历史图纸目录或正式库内、没有被其他总账行或
        其他图纸引用、且不与本次待入库文件重复的那几份。

        `keep_roles` 是本次真正替换掉的文件类别（cad/pdf/会签）。同图号的
        其他类别文件（例如只替换 cad 时的 pdf）仍在正式库服役，不能被当成
        「总账原件」一并移进归档，否则总账登记的 cad+pdf 与实际文件对不上。
        类别而非扩展名：新图 dxf、旧图 dwg 都属 cad，仍要归档旧图。
        """
        found: list[dict] = []
        seen: set[Path] = set()

        def source_role(path: Path) -> str:
            ext = path.suffix.lower()
            if ext in (".dwg", ".dxf"):
                return "cad"
            if ext == ".pdf":
                return "countersign" if "会签" in path.stem else "pdf"
            return ""

        with self.db.connect() as conn:
            links = conn.execute(
                'SELECT l.file_path FROM ledger_file_links l '
                'JOIN ledger_records r ON r.id=l.record_id '
                'WHERE l.import_id=? AND r.sheet_name=? AND r.row_index=?',
                (import_id, sheet, row),
            ).fetchall()
            for link in links:
                raw = str(link['file_path'] or '').strip()
                if not raw:
                    continue
                path = Path(raw).resolve()
                if path in seen or path in exclude or not path.is_file():
                    continue
                if keep_roles and source_role(path) not in keep_roles:
                    # 只换 cad 时，同图号的 pdf 仍是正式库在用的文件，留在原位。
                    continue
                in_scope = path.is_relative_to(official) or (
                    drawing_dir is not None and path.is_relative_to(drawing_dir))
                if not in_scope:
                    continue
                shared_row = conn.execute(
                    'SELECT 1 FROM ledger_file_links l '
                    'JOIN ledger_records r ON r.id=l.record_id '
                    'WHERE l.file_path=? AND NOT (l.import_id=? AND r.sheet_name=? AND r.row_index=?) '
                    'LIMIT 1',
                    (str(path), import_id, sheet, row),
                ).fetchone()
                if shared_row:
                    continue
                used_as_source = conn.execute(
                    'SELECT 1 FROM drawings WHERE source_file_path=? AND admission_status!="approved" LIMIT 1',
                    (str(path),),
                ).fetchone()
                if used_as_source:
                    continue
                seen.add(path)
                found.append({'path': str(path), 'sha256': sha256_file(path)})
        return found

    def _next_archive_sequence(self, archive, number):
        highest = 0
        for path in archive.iterdir():
            match = re.fullmatch(r'(.*?)[（(]([0-9]{1,18})[）)]', path.stem)
            stem = match[1] if match else ''
            if stem.endswith('_总账原件'):
                stem = stem[:-len('_总账原件')]
            if match and normalize_drawing_no(stem) in {number, number + '会签'}:
                highest = max(highest, int(match[2]))
        for journal in self.admission.journal_dir.glob('*.json'):
            plan = json.loads(journal.read_text(encoding='utf-8'))
            if (plan.get('archive_layout') == NUMBERED_ARCHIVE_LAYOUT
                    and Path(plan['archive_root']) == archive
                    and plan['replacement']['number'] == number):
                highest = max(highest, plan['archive_sequence'])
        return highest + 1

    def preview(self, drawing_id, *, official, pending, restore=False, countersign_override=None):
        """只读生成确认依据；不把磁盘上无法关联的同名文件当成可替换目标。"""
        official, pending = Path(official).resolve(), Path(pending).resolve()
        archive = numbered_archive_root(official)
        if official.is_relative_to(pending) or pending.is_relative_to(official):
            raise UserFacingError('正式库与待审核目录必须独立')
        if any(archive.is_relative_to(root) or root.is_relative_to(archive) for root in (official,pending)):
            raise UserFacingError('版本归档目录必须与正式库和待审核目录独立')
        selected = self.db.get_drawing(drawing_id)
        if not selected:
            raise UserFacingError('图纸不存在')
        receipt = metadata(selected).get('replacement_receipt') or {}
        source_plan = None
        if restore:
            operation = receipt.get('operation_id','')
            if not operation or uuid.UUID(hex=operation).hex != operation:
                raise UserFacingError('当前图纸没有可恢复的替换版本')
            source_plan = json.loads((self.admission.journal_dir/(operation+'.json')).read_text(encoding='utf-8'))
            self.admission._validate_plan(source_plan,official,pending)
            if not self.admission._committed(source_plan):
                raise UserFacingError('原替换事务未提交，不能恢复')
            old_data = source_plan['replacement']
            rows = [self.db.get_drawing(i) for i in old_data['old_ids']]
            if not rows:
                raise UserFacingError(
                    '这次替换把历史总账原图移进了「已替换文档」（文件名形如 '
                    f'{old_data.get("number") or ""}（1）.dwg），'
                    '没有可恢复的旧版本记录；如需退回旧图，请到「已替换文档」按该文件名取回')
            if any(not r or r['admission_status']!='superseded' for r in rows):
                raise UserFacingError('旧版本已变化或已恢复，请重新核对')
            if any(metadata(r).get('archived_by_operation') != operation for r in rows):
                raise UserFacingError('旧版本归档关联不匹配')
        else:
            rows = self.admission.group(drawing_id)
        # 入库按钮的角色判定使用界面上尚未落库的会签勾选；替换预览必须沿用
        # 同一个值，否则会出现「确认入库提示已有」→「替换又说没有旧版本」的死循环。
        if countersign_override is not None:
            rows = [
                dict(r, is_countersigned=bool(countersign_override)) if r['id'] == drawing_id else r
                for r in rows
            ]
        self.admission._roles(rows)
        number = normalize_drawing_no(rows[0]['drawing_no'])
        if not number or any(normalize_drawing_no(r['drawing_no'])!=number for r in rows):
            raise UserFacingError('替换图组的模具编号必须一致且非空')
        filename_key(number)
        for r in rows:
            if (r['library_id']!=selected['library_id'] or r['void_status']!='valid'
                    or r['review_status'] in {'reviewing','review_blocked','needs_reconcile','rejected','void'}
                    or metadata(r).get('integrity_ok') is False
                    or (not restore and r['admission_status']=='approved')):
                raise UserFacingError('仅允许审核通过、有效的待入库图纸替换正式版本')
        approved = self.matching_approved(selected['library_id'], number)
        incoming_roles = {role(r) for r in rows}
        old = ([r for r in approved if r['id'] in source_plan['replacement']['new_ids']] if restore else
               [r for r in approved if role(r) in incoming_roles])
        # 替换的旧目标可以是正式库旧版，也可以是总账里最初的那一行。
        # 恢复入口必须指向历史替换事务，不能回退到总账原行。
        ledger_row_replacement = False
        if not old:
            if restore:
                raise UserFacingError('没有可恢复的同类别旧版本，请重新核对替换记录')
            ledger_row_replacement = True
        self.admission._roles(approved)
        if restore and set(r['id'] for r in old)!=set(source_plan['replacement']['new_ids']):
            raise UserFacingError('正式图纸已被后续版本替换，不能跨版本直接恢复')
        if any(r['void_status']!='valid' or r['review_status'] in {'reviewing','review_blocked','needs_reconcile'} for r in approved):
            raise UserFacingError('原正式图组存在作废或锁定状态，禁止替换')
        if restore and any(r['drawing_title']!=source_plan['replacement']['title'] for r in old):
            raise UserFacingError('名称在替换后又被修改，禁止直接恢复覆盖')
        touched = {r['id']:r for r in rows}
        for candidate in approved:
            for member in self.admission.group(candidate['id']):
                if normalize_drawing_no(member['drawing_no'])!=number or member['admission_status']!='approved':
                    raise UserFacingError('原图组存在其他编号或状态，不能部分替换')
                touched[member['id']] = member
        imported = self.db.get_latest_ledger_import()
        if not imported or imported['library_id']!=selected['library_id']:
            raise UserFacingError('请先导入当前图库的原当前总账')
        check_admission_directory(official, imported, selected['library_id'])
        workbook = Path(imported['workbook_path']).resolve()
        ledger_dir = Path(imported['drawing_dir_path']).resolve() if imported.get('drawing_dir_path') else None
        if workbook.suffix.lower()!='.xls':
            raise UserFacingError('替换当前仅支持可保真回写的 XLS 总账')
        workbook_hash = sha256_file(workbook)
        # 旧正式图纸可能仍绑定切换前的历史总账批次。只要当前总账能按图号唯一定位
        # 目标行（replacement_values 在下面校验），允许按当前总账替换；
        # 历史批次的旧链接只作留痕，不能当成「被其他总账行引用」而硬拦。
        rebound_old_ids: set[int] = set()
        for candidate in old:
            bound = metadata(candidate).get('ledger_admission') or {}
            if not bound.get('workbook') or Path(bound['workbook']).resolve()!=workbook:
                rebound_old_ids.add(int(candidate['id']))
        paths=[]
        for candidate in [*rows,*old]:
            is_old = candidate in old
            stored_path = candidate['official_file_path'] if is_old else candidate['derived_file_path']
            root = official if is_old else Path(source_plan['archive_root']) if restore else pending
            label = '旧正式图纸' if is_old else '旧版归档图纸' if restore else '新版待审核拆分件'
            if not stored_path:
                raise UserFacingError(f'{label}未登记文件路径，请先核对')
            self.admission._check_path(Path(stored_path))
            source = Path(stored_path).resolve()
            if not source.is_relative_to(root):
                raise UserFacingError(f'{label}不在当前配置的目录内，请核对图库目录和文件位置')
            if not source.is_file():
                raise UserFacingError(f'{label}文件缺失，请先核对关联')
            if (source == Path(candidate['source_file_path']).resolve()
                    or source.suffix.lower() != '.'+candidate['file_format']):
                raise UserFacingError(f'{label}指向原始总图或文件格式与登记不一致，禁止移动')
            digest=sha256_file(source)
            if not candidate['derived_sha256'] or digest!=candidate['derived_sha256']:
                raise UserFacingError('图纸内容已变化，禁止替换或恢复')
            if restore and not is_old and not any(
                    item['drawing_id'] == candidate['id'] and Path(item['dst']) == source
                    and item['sha256'] == digest for item in source_plan['files']):
                raise UserFacingError('恢复来源与原替换事务记录不一致')
            paths.append({'id':candidate['id'],'path':str(source),'sha256':digest,'role':role(candidate),
                          'archive_kind':'official' if is_old else 'incoming'})
            # 总账原图与正式库文件一视同仁：同批归档并改名，不留在原总账目录。
            if is_old and not restore:
                raw_source = str(candidate.get('source_file_path') or '').strip()
                if raw_source:
                    original = Path(raw_source).resolve()
                    in_scope = (original == source or original.is_relative_to(official)
                                or bool(ledger_dir and original.is_relative_to(ledger_dir)))
                    if in_scope and original != source and original.is_file():
                        with self.db.connect() as conn:
                            shared = conn.execute(
                                "SELECT 1 FROM drawings WHERE id!=? AND source_file_path=? LIMIT 1",
                                (candidate['id'], str(original))).fetchone()
                            other_ledger = conn.execute(
                                "SELECT 1 FROM ledger_file_links l JOIN ledger_records r ON r.id=l.record_id "
                                "WHERE l.file_path=? AND l.import_id=? AND NOT (r.sheet_name=? "
                                "AND r.row_index=?) LIMIT 1",
                                (str(original), imported['id'], bound.get('sheet'), bound.get('row'))).fetchone()
                            other_unlinked = conn.execute(
                                "SELECT 1 FROM ledger_unlinked_files WHERE file_path=? LIMIT 1",
                                (str(original),)).fetchone()
                        if shared or other_ledger or other_unlinked:
                            raise UserFacingError('总账原件被其他图纸或总账行共用，不能随本版本归档')
                        self.admission._check_path(original)
                        paths.append({'id':candidate['id'],'path':str(original),
                                      'sha256':sha256_file(original),'role':role(candidate),
                                      'archive_kind':'ledger_source'})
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
        sheets = ledger.snapshot(workbook)[0]
        try:
            merged,edits,before,missing=ledger.replacement_values(sheets,values)
        except ValueError as exc:
            raise UserFacingError(str(exc)) from exc
        # 历史关联可能尚未生成 drawings 行；不能因此丢失原类别。
        original_roles=ledger.file_roles(before[9])
        if (not restore and not ledger_row_replacement
                and (incoming_roles & original_roles)-{role(r) for r in old}):
            raise UserFacingError('原总账已有该类文件，但未关联可受控替换的正式记录；请先核对历史关联')
        target_roles=original_roles|incoming_roles|{role(r) for r in approved}
        merged[9]=ledger.roles_text(target_roles)
        for candidate in old:
            if int(candidate['id']) in rebound_old_ids:
                continue
            bound=metadata(candidate)['ledger_admission']
            if bound.get('sheet')!=edits['edit_sheet'] or bound.get('row')!=edits['edit_row']:
                raise UserFacingError('旧正式图纸与总账行关联不一致')
            with self.db.connect() as conn:
                links=conn.execute('SELECT l.import_id,r.sheet_name,r.row_index FROM ledger_file_links l '
                    'JOIN ledger_records r ON r.id=l.record_id WHERE l.file_path=?',(candidate['official_file_path'],)).fetchall()
            if any((link['import_id'],link['sheet_name'],link['row_index']) !=
                   (imported['id'],edits['edit_sheet'],edits['edit_row']) for link in links):
                raise UserFacingError('旧文件被其他总账行引用，不能自动替换')
        # 替换总账原行（正式库还没有同类别旧版）时，该总账行在历史图纸目录里
        # 关联的同名旧图也必须随本次替换移入版本归档；否则旧图留在原目录、
        # 既没有备份也无法回退，恢复提示还会指向一个空归档。
        ledger_sources = []
        if ledger_row_replacement and not restore:
            ledger_sources = self._ledger_row_sources(
                imported['id'], edits['edit_sheet'], edits['edit_row'],
                exclude={Path(item['path']).resolve() for item in paths},
                official=official,
                drawing_dir=(Path(imported['drawing_dir_path']).resolve()
                             if imported.get('drawing_dir_path') else None),
                # 本次替换的类别才归档；同图号的其他类别（pdf 等）留在正式库继续服役。
                keep_roles={role(r) for r in rows},
            )
        restore_source=None
        restore_source_row=None
        image_changed=True
        if restore:
            original=source_plan['replacement']
            changed=original['changed_columns']
            for column in changed:
                if ledger._normal(before[column])!=ledger._normal(original['values'][column]):
                    raise UserFacingError(f'{ledger.HEADERS[column]}在替换后又被修改，禁止直接恢复覆盖')
            merged=list(before)
            for column in changed:
                merged[column]=original['before_values'][column]
            edits['edit_columns']=set(changed)
            missing=[]
            image_changed=original['image_changed']
            if image_changed:
                if not original.get('after_section_signature'):
                    raise UserFacingError('旧替换记录未保存截面图指纹，不能自动核实恢复')
                restore_source_row=original['edits']['edit_row']
                if ledger.section_signature(workbook,edits['edit_sheet'],edits['edit_row'],reference_row=restore_source_row)!=original.get('after_section_signature'):
                    raise UserFacingError('该行截面图在替换后又被修改，禁止直接恢复覆盖')
                restore_source=original['archive_workbook']
                if sha256_file(restore_source)!=original['workbook_sha256']:
                    raise UserFacingError('归档总账副本损坏，禁止恢复')
        else:
            image_changed=any((metadata(r).get('recognition_evidence') or {}).get('section_preview',{}).get('verified')
                              for r in rows)
            if not image_changed:
                missing.append('截面图')
        if sha256_file(workbook)!=workbook_hash:
            raise UserFacingError('读取期间总账发生变化，请重试')
        def _section_image_of(record):
            direct = str(record.get('section_image_path') or '')
            if direct and Path(direct).is_file():
                return direct
            meta = metadata(record)
            evidence = meta.get('recognition_evidence') or {}
            candidates = [
                (evidence.get('section_preview') or {}).get('path'),
                meta.get('auto_section_image_path'),
                meta.get('section_image_path'),
            ]
            for candidate in candidates:
                path = str(candidate or '')
                if path and Path(path).is_file():
                    return path
            return ''

        old_section_image = ''
        for record in old:
            old_section_image = _section_image_of(record)
            if old_section_image:
                break
        new_section_image = ''
        for record in rows:
            new_section_image = _section_image_of(record)
            if new_section_image:
                break
        if not old_section_image:
            # 替换总账原行时，旧截面图来自已导入的总账索引记录。
            with self.db.connect() as conn:
                indexed = conn.execute(
                    'SELECT section_image_path FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?',
                    (imported['id'], edits['edit_sheet'], edits['edit_row']),
                ).fetchone()
            candidate = str(indexed[0] or '') if indexed else ''
            if candidate and Path(candidate).is_file():
                old_section_image = candidate

        result={'drawing_id':drawing_id,'number':number,'restore':restore,'official':str(official),'pending':str(pending),
                'archive_root':str(archive),'new_ids':[r['id'] for r in rows],'old_ids':[r['id'] for r in old],
                'versions':{str(i):r['version'] for i,r in touched.items()},'files':paths,
                'workbook':str(workbook),'workbook_sha256':workbook_hash,'import_id':imported['id'],
                'before_values':before,'values':merged,'missing_fields':missing,
                'edits':{**edits,'edit_columns':sorted(edits['edit_columns'])},
                'changed_columns':[i for i in (3,5,6,9) if before[i]!=merged[i]],
                'image_changed':bool(image_changed),'restore_source':restore_source,'restore_source_row':restore_source_row,
                'ledger_row_replacement':bool(ledger_row_replacement),
                'rebound_old_ids':sorted(rebound_old_ids),
                'ledger_sources':ledger_sources,
                'ledger_source_roots':([str(Path(imported['drawing_dir_path']).resolve())]
                                       if ledger_sources and imported.get('drawing_dir_path') else []),
                'countersign_override':countersign_override,
                'old_section_image_path':old_section_image,'new_section_image_path':new_section_image,
                'title':main['drawing_title'] or (old[0]['drawing_title'] if old else ''),
                'old_titles':{str(r['id']):r['drawing_title'] for r in old}}
        result['role_actions']={role(r):('替换总账原行' if ledger_row_replacement
                                         else '替换' if any(role(o)==role(r) for o in old) else '补充')
                                for r in rows}
        result['before_section_signature']=ledger.section_signature(workbook,edits['edit_sheet'],edits['edit_row']) if image_changed else None
        if restore:
            result['restore_values'] = merged
            result['restore_from_operation'] = source_plan['id']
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
            fresh=self.preview(
                preview['drawing_id'], official=preview['official'], pending=preview['pending'],
                restore=preview['restore'], countersign_override=preview.get('countersign_override'),
            )
            if fresh!=preview:
                raise UserFacingError('确认后图纸、总账或关联已变化，请重新查看差异')
            rows=[self.db.get_drawing(i) for i in fresh['new_ids']]
            if not rows:
                raise UserFacingError('替换记录里的图纸已不存在，请刷新后重新核对')
            # 界面上的会签勾选可能还没落库：预览按它判定角色，提交也必须用同一个值，
            # 否则会出现「预览按会签 PDF 匹配旧版、实际却存成 GX-001.pdf 且会签为 0」。
            primary_id = preview['drawing_id'] if any(
                r['id'] == preview['drawing_id'] for r in rows) else rows[0]['id']
            countersign_override = fresh.get('countersign_override')
            if countersign_override is not None:
                rows = [dict(r, is_countersigned=int(bool(countersign_override)))
                        if r['id'] == primary_id else r for r in rows]
            operation=uuid.uuid4().hex
            archive=Path(fresh['archive_root'])
            assets=service.journal_dir/'version-assets'/operation
            service._check_path(archive)
            archive.mkdir(parents=True,exist_ok=True)
            service._check_path(archive/'.version-archive.guoxuan.lock')
            resources.enter_context(ledger.ledger_mutex(archive/'.version-archive'))
            sequence = self._next_archive_sequence(archive, fresh['number'])
            source_plan = None
            if fresh['restore'] and fresh.get('restore_from_operation'):
                source_plan = json.loads(
                    (service.journal_dir/(fresh['restore_from_operation']+'.json')).read_text(encoding='utf-8'))
            service._check_path(assets)
            files=[]
            archive_names = set()
            for item in fresh['files']:
                if item['id'] in fresh['old_ids']:
                    name_fn = (numbered_archive_source_name if item.get('archive_kind') == 'ledger_source'
                               else numbered_archive_name)
                    seq = sequence
                    destination = archive / name_fn(
                        fresh['number'], item['role'], Path(item['path']).suffix, seq)
                    # 同一图号可能同时归档正式库旧版、总账原件等多份文件：序号按归档先后
                    # 连续递增（GX-001（1）、GX-001（2）…），既不覆盖也不改后缀。
                    while destination.name.casefold() in archive_names or destination.exists():
                        seq += 1
                        destination = archive / name_fn(
                            fresh['number'], item['role'], Path(item['path']).suffix, seq)
                    archive_names.add(destination.name.casefold())
                    entry = {'drawing_id':item['id'],'src':item['path'],'dst':str(destination),
                             'sha256':item['sha256'],'archive_kind':item.get('archive_kind','official')}
                    if seq != sequence:
                        entry['archive_sequence'] = seq
                    files.append(entry)
            old_by_role={role(self.db.get_drawing(i)):self.db.get_drawing(i) for i in fresh['old_ids']}
            orphan_candidates=[]
            for row in rows:
                source=next(p for p in fresh['files'] if p['id']==row['id'])
                # 同角色沿用旧正式文件名；DWG/DXF 格式变化仍使用当前扩展名。
                old=old_by_role.get(role(row))
                destination=Path(fresh['official'])/(fresh['number']+('会签' if role(row)=='countersign' else '')+'.'+row['file_format'])
                filename_key(destination.name)
                occupied=[p for p in destination.parent.iterdir() if p.name.rstrip(' .').casefold()==destination.name.casefold()]
                # 两侧都要 resolve：登记值可能是 8.3 短路径（如 ADMINI~1）而 iterdir 给的是长路径，
                # 直接比较会把「本组旧版本自己」误判成外来同名文件。
                if occupied and (old is None or any(
                        p.resolve() != Path(old['official_file_path']).resolve() for p in occupied)):
                    if old is not None:
                        raise UserFacingError('正式目录同名文件不属于所选旧版本，禁止覆盖')
                    # 替换总账原行时，正式目录可能残留没有数据库关联的同名旧文件。
                    # 不直接覆盖：先移入本次版本归档，再放入新文件；失败会移回。
                    orphan_candidates.extend(occupied)
                files.append({'drawing_id':row['id'],'src':source['path'],'dst':str(destination),
                              'sha256':source['sha256'],'archive_kind':source.get('archive_kind','incoming')})
            if source_plan:
                # 恢复时把上次一并归档的总账原件退回原总账目录，与正式版本同步恢复。
                for item in source_plan['files']:
                    if item.get('archive_kind') != 'ledger_source':
                        continue
                    restore_to = Path(item['src'])
                    if restore_to.exists():
                        raise UserFacingError('恢复总账原件时目标路径已被占用，请先核对')
                    if not Path(item['dst']).is_file():
                        raise UserFacingError('归档的总账原件缺失，不能恢复')
                    files.append({'drawing_id':item['drawing_id'],'src':item['dst'],'dst':str(restore_to),
                                  'sha256':item['sha256'],'archive_kind':'ledger_source_restore'})
            for item in files:
                service._check_path(Path(item['dst']))
                if Path(item['src']).stat().st_dev!=Path(item['dst']).parent.stat().st_dev and not allow_cross_volume:
                    raise UserFacingError('版本替换暂未启用跨卷移动')
            plan={'id':operation,'database':str(self.db.db_path.resolve()),'kind':'approve','state':'prepared',
                  'official_root':fresh['official'],'pending_root':fresh['pending'],'archive_root':str(archive),
                  'archive_layout':NUMBERED_ARCHIVE_LAYOUT,'archive_sequence':sequence,
                  'allow_cross_volume':bool(allow_cross_volume),
                  'files':files,'replacement':fresh,'versions':{r['id']:r['version'] for r in rows}}
            options={'new_drawing_no':fresh['number'],'drawing_title':fresh['title'],
                     'manual_confirmed_material':str(fresh['values'][3] or ''),'reviewer':getpass.getuser(),
                     'comment':reason.strip(),'action':'restore_version' if fresh['restore'] else 'replace_version'}
            if countersign_override is not None:
                # 与预览同一口径：文件名（会签/不带会签）、总账类别列、数据库会签位一起改。
                options['is_countersigned'] = bool(countersign_override)
            progress('正在准备并校验原 Excel 的事务副本…')
            ledger.prepare(self.db,plan,rows,{**options,'primary_id':primary_id},resources,service.guard)
            assets.mkdir(parents=True, exist_ok=False)
            if fresh['image_changed'] and not fresh['restore']:
                image=Path(plan['ledger']['backup']).parent/'section.png'
                section_asset=assets/'section_new.png'
                shutil.copy2(image,section_asset)
                if sha256_file(section_asset)!=sha256_file(image):
                    raise UserFacingError('新版截面图归档校验失败')
                fresh['section_asset']=str(section_asset)
            elif fresh['restore']:
                fresh['section_asset']=metadata(rows[0]).get('archived_section_asset','')
            archive_workbook=assets/'ledger_before.xls'
            shutil.copy2(plan['ledger']['backup'],archive_workbook)
            if sha256_file(archive_workbook)!=fresh['workbook_sha256']:
                raise UserFacingError('旧版总账归档校验失败')
            with archive_workbook.open('r+b') as stream:
                import os
                os.fsync(stream.fileno())
            fresh['archive_workbook']=str(archive_workbook)
            fresh['after_workbook_sha256']=plan['ledger']['after']
            fresh['after_section_signature']=ledger.section_signature(plan['ledger']['prepared'],fresh['edits']['edit_sheet'],fresh['edits']['edit_row']) if fresh['image_changed'] else None
            plan['draft']=options
            # 没有数据库关联的同名旧文件也要先写进事务日志：否则崩溃后恢复程序
            # 只回滚 plan['files']，这些旧图会留在归档目录、正式目录却空着。
            planned_orphans=[]
            for occupied in orphan_candidates:
                if not occupied.is_file():
                    continue
                suffix = occupied.suffix.lower()
                orphan_role = (
                    'cad' if suffix in ('.dwg', '.dxf')
                    else 'countersign' if '会签' in occupied.stem
                    else 'pdf'
                )
                orphan_sequence = sequence
                target = archive / numbered_archive_name(
                    fresh['number'], orphan_role, occupied.suffix, orphan_sequence
                )
                # 归档名同时避开磁盘已存在文件与本次已预留的旧版本归档名，避免移动时互相覆盖。
                while target.exists() or target.name.casefold() in archive_names:
                    orphan_sequence += 1
                    target = archive / numbered_archive_name(
                        fresh['number'], orphan_role, occupied.suffix, orphan_sequence
                    )
                archive_names.add(target.name.casefold())
                service._check_path(target)
                planned_orphans.append({
                    'src': str(occupied), 'dst': str(target), 'sha256': sha256_file(occupied),
                })
            # 替换总账原行时，历史图纸目录里的同名旧图同批移入版本归档；
            # 命名沿用 `图号（序号）`，序号接着本次替换已占用的位置往后排。
            # 同样写进事务日志，崩溃或提交失败时由 _rollback 按日志搬回原目录。
            for item in fresh.get('ledger_sources') or []:
                occupied = Path(item['path'])
                if not occupied.is_file():
                    continue
                suffix = occupied.suffix.lower()
                source_role = (
                    'cad' if suffix in ('.dwg', '.dxf')
                    else 'countersign' if '会签' in occupied.stem
                    else 'pdf'
                )
                source_sequence = sequence
                target = archive / numbered_archive_source_name(
                    fresh['number'], source_role, occupied.suffix, source_sequence)
                while target.exists() or target.name.casefold() in archive_names:
                    source_sequence += 1
                    target = archive / numbered_archive_source_name(
                        fresh['number'], source_role, occupied.suffix, source_sequence)
                archive_names.add(target.name.casefold())
                service._check_path(target)
                planned_orphans.append({
                    'src': str(occupied), 'dst': str(target), 'sha256': item['sha256'],
                })
            if planned_orphans:
                plan['orphan_archive'] = planned_orphans
            if fresh.get('ledger_source_roots'):
                plan['ledger_source_roots'] = list(fresh['ledger_source_roots'])
            service._validate_plan(plan, fresh['official'], fresh['pending'])
            service._write(plan)
            orphan_moves=[]
            try:
                progress('正在归档旧图纸并安装新版本…')
                for move in plan.get('orphan_archive') or []:
                    occupied, target = Path(move['src']), Path(move['dst'])
                    if not occupied.is_file():
                        continue
                    move_no_replace(occupied, target)
                    if sha256_file(target) != move['sha256']:
                        raise OSError('孤立旧文件归档后哈希不一致')
                    orphan_moves.append((occupied, target))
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
                service._commit(plan,rows,primary_id,options)
            except Exception:
                if not service._committed(plan):
                    # 孤立旧文件的回滚已由事务日志负责（plan['orphan_archive']），此处不再重复搬回。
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
                    'archive_dir':str(archive),'archive_backup_dir':str(assets),'archive_sequence':sequence,
                    'missing_fields':fresh['missing_fields'],'restored':fresh['restore'],
                    'orphan_archived':[str(dst) for _,dst in orphan_moves]}


def commit_archives(service,conn,plan,options,now):
    """在 Admission 同一数据库事务中撤下旧正式成员并保存可恢复关联。"""
    replacement=plan['replacement']
    for did,version in replacement['versions'].items():
        current=conn.execute('SELECT version FROM drawings WHERE id=?',(int(did),)).fetchone()
        if not current or current[0]!=version:
            raise UserFacingError('替换关联成员版本变化，请刷新重试')
    old_ids=set(replacement['old_ids'])
    for did in old_ids:
        row=dict(conn.execute('SELECT * FROM drawings WHERE id=?',(did,)).fetchone())
        meta=metadata(row)
        item=next(i for i in plan['files']
                  if i['drawing_id']==did and i.get('archive_kind','official')=='official')
        ledger_item=next((i for i in plan['files']
                          if i['drawing_id']==did and i.get('archive_kind')=='ledger_source'),None)
        meta['archived_by_operation']=plan['id']
        meta['archived_official_path']=item['src']
        meta['archive_path']=item['dst']
        if ledger_item:
            meta['archived_ledger_source_path']=ledger_item['src']
            meta['ledger_source_archive_path']=ledger_item['dst']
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
        for path in {item['src'], ledger_item['src'] if ledger_item else None}:
            if path:
                conn.execute('DELETE FROM ledger_file_links WHERE import_id=? AND file_path=?',
                             (replacement['import_id'], path))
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
