"""Plan and execute explicit, versioned drawing-group removals."""
import json
from pathlib import Path

from core.admission import AdmissionRecoveryError, AdmissionService, file_absent, metadata
from core.admission_batch import describe_failure
from core.user_facing_error import UserFacingError
from core.void_ledger import binding, locate_bound_row, _check_missing_index
from modules import ledger_admission as ledger
from modules.drawing_identity import normalize_drawing_no


def plan_removal(db, library_id, guard, *, selected_versions=None):
    """Read the current library or the selected drawings without changing any assets."""
    if library_id is None:
        raise UserFacingError('请先选择当前图库')
    scan = selected_versions is None
    result = {'groups': [], 'blocked': []}
    books = {}
    service = AdmissionService(db, guard)
    with db.connect() as conn:
        ids = ([r['id'] for r in conn.execute(
            "SELECT id FROM drawings WHERE library_id=? AND admission_status='approved' ORDER BY id",
            (library_id,))] if scan else list(selected_versions))
        seen = set()
        for drawing_id in ids:
            if drawing_id in seen:
                continue
            number = f'#{drawing_id}'
            try:
                members = service.group(drawing_id, conn)
                versions = {r['id']: r['version'] for r in members}
                seen.update(versions)
                number = members[0]['drawing_no']
                if not number or len({normalize_drawing_no(r['drawing_no']) for r in members}) != 1:
                    raise UserFacingError('图组成员图号缺失或不一致，请先核对')
                if any(r['library_id'] != library_id or r['admission_status'] != 'approved' for r in members):
                    raise UserFacingError('仅能在此处理当前图库的正式图组')
                if not scan and any(versions[did] != selected_versions[did]
                                    for did in versions.keys() & selected_versions.keys()):
                    raise UserFacingError('图组版本已变化，请刷新后重新选择')
                missing_files = {}
                for member in members:
                    value = member['official_file_path']
                    if not value:
                        raise UserFacingError('正式图纸没有登记文件路径，请先核对')
                    service._check_path(Path(value))
                    if file_absent(value):
                        missing_files[str(member['id'])] = Path(value).name
                target, sheet, row, _ = binding(db, members)
                if guard:
                    guard.assert_writable(target, operation='void_ledger')
                if target not in books:
                    sheets = ledger.snapshot(target)[0]
                    books[target] = (sheets, ledger.match_ledger_headers(sheets))
                sheets, header_match = books[target]
                missing_ledger = not locate_bound_row(sheets, sheet, row, number, header_match=header_match)
                if missing_ledger:
                    _check_missing_index(conn, members, {'target': target, 'sheet': sheet, 'row': row,
                                                         'number': normalize_drawing_no(number)})
                if not scan or missing_files or missing_ledger:
                    result['groups'].append(dict(drawing_no=number, versions=versions, drawing_id=drawing_id,
                        order=(str(target).casefold(), sheet, -row), missing_ledger=missing_ledger,
                        missing_files=missing_files, filenames=[Path(r['official_file_path']).name for r in members]))
            except Exception as exc:
                result['blocked'].append(f'{number}：{describe_failure(exc)}')
    return result


def remove_groups(db, library_id, groups, *, cleanup, official, pending, guard,
                  backup_root=None, require_missing=False, progress=None):
    result = dict(voided=0, deleted=0, backups=[], skipped=[], recovery_error='')
    service = AdmissionService(db, guard)
    for group in sorted(groups, key=lambda item: item['order']):
        number = group['drawing_no']
        try:
            if progress:
                progress(f'正在退库 {number}…')
            drawing_id = group['drawing_id']
            members = service.group(drawing_id)
            # 作废会删除总账索引行，所以总账原件必须在退库前先定位。
            ledger_sources = (cleanup.ledger_sources_for_ids(
                library_id, [r['id'] for r in members]) if backup_root is not None else {})
            if any(r['library_id'] != library_id or r['admission_status'] != 'approved' for r in members):
                raise UserFacingError('图组已不再属于当前图库的正式记录，请刷新')
            voided = service.execute('void', drawing_id, official=official, pending=pending,
                expected_group_versions=group['versions'], allow_cross_volume=True,
                allow_missing_ledger_row=group['missing_ledger'], require_missing=require_missing,
                expected_missing_official_ids=sorted(group['missing_files']),
                comment='从图纸查询退库')
            result['voided'] += len(members)
            if backup_root is not None:
                operation = json.loads(voided['void_evidence_json'])['operation_id']
                after = service.group(drawing_id)
                if any(not cleanup.is_deletable_void(r)
                       or json.loads(r['void_evidence_json']).get('operation_id') != operation for r in after):
                    raise UserFacingError('图组已在退库后变化，不能继续清除')
                if {r['id'] for r in after} != set(group['versions']):
                    raise UserFacingError('图组成员已在退库后变化，不能继续清除')
                deleted = cleanup.clear_void_groups(library_id, {r['id']: r['version'] for r in after},
                                                    backup_root=backup_root,
                                                    include_ledger_sources=backup_root is not None,
                                                    ledger_cleanup=ledger_sources)
                result['deleted'] += deleted['deleted_records']
                result['backups'].extend(deleted['backups'])
                result['skipped'].extend(f"{number}：已退库，清除未完成。{item['reason']}" for item in deleted['skipped'])
                if deleted['pending_files']:
                    result['skipped'].append(f'{number}：记录已清除，部分隔离文件待清理')
        except AdmissionRecoveryError as exc:
            result['recovery_error'] = f'{number}：{describe_failure(exc)}'
            break
        except Exception as exc:
            result['skipped'].append(f'{number}：{describe_failure(exc)}')
    return result


class BatchVoidService:
    def __init__(self, db, pending_dir, official_dir, safety_guard=None):
        self.db = db
        self.pending = pending_dir
        self.official = official_dir
        self.guard = safety_guard

    def clear_selected(self, library_id, ids, *, expected_versions=None,
                       expected_status=None, progress_cb=None):
        # The method name preserves the background worker interface, not deletion semantics.
        selected = set(map(int, ids))
        expected = dict(expected_versions or {})
        result = dict(voided_records=0, skipped=[], voided_ids=[])
        groups, visited = [], set()
        for drawing_id in sorted(selected):
            if drawing_id in visited:
                continue
            try:
                members = self.db.get_drawing_group(drawing_id)
                member_ids = {int(row['id']) for row in members}
                visited.update(member_ids)
                if not members or not member_ids.issubset(selected):
                    raise ValueError('图组未完整勾选，整组保留')
                if any(row['library_id'] != library_id for row in members):
                    raise ValueError('图纸属于其他图库，已保留')
                if any(row['id'] not in expected or int(row['version']) != int(expected[row['id']]) for row in members):
                    raise ValueError('图纸版本已变化，请刷新后重新选择')
                if expected_status and any(row['review_status'] != expected_status for row in members):
                    raise ValueError('图组含非目标状态成员，整组保留')
                if all(row['void_status'] == 'void' for row in members):
                    continue
                bound = metadata(members[0]).get('ledger_admission') or {}
                # Bottom-up removal keeps the remaining selected rows' coordinates stable.
                order = (str(Path(bound['workbook']).resolve()).casefold() if bound.get('workbook') else '',
                         str(bound.get('sheet') or ''), -int(bound.get('row') or 0))
                groups.append((order, members))
            except Exception as exc:
                result['skipped'].append(dict(ids=[drawing_id], reason=str(exc)))
        for index, (_, members) in enumerate(sorted(groups, key=lambda value: value[0])):
            try:
                self.db.confirm_drawing_void(members[0]['id'], comment='用户批量确认作废',
                    expected_version=expected[members[0]['id']],
                    expected_group_versions={row['id']: expected[row['id']] for row in members},
                    pending_review_dir=self.pending, official_library_dir=self.official,
                    safety_guard=self.guard, allow_cross_volume=True)
                result['voided_records'] += len(members)
                result['voided_ids'].extend(row['id'] for row in members)
            except AdmissionRecoveryError:
                raise  # An uncertain transaction must stop the batch before another write.
            except Exception as exc:
                result['skipped'].append(dict(ids=[row['id'] for row in members], reason=str(exc)))
            if progress_cb:
                progress_cb(int((index+1)*100/max(1, len(groups))),
                            f"已作废 {result['voided_records']} 份，保留 {len(result['skipped'])} 组")
        return result
