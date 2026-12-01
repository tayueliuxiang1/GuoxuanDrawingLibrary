"""Explicit batch voiding; preserve drawings and history, never hard-delete files."""
from pathlib import Path

from core.admission import AdmissionRecoveryError, metadata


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
