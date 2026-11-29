"""Legacy entry names now lead to explicit voiding; never delete drawing assets."""
from PySide6.QtWidgets import QMessageBox


def confirm_clear_rejected(ctx, parent, *, run_id=None):
    library_id = ctx.active_library_id
    rows = ctx.rejected_cleanup.list_rejected(library_id)
    if run_id is not None:
        if not run_id:
            return '请先选择处理批次；未作废任何图纸。'
        rows = [row for row in rows if str(row.get('agent_run_id') or '') == str(run_id)]
    scope = '当前批次' if run_id is not None else '当前图库全部批次'
    if not rows:
        return scope + '没有已驳回图纸。'
    if QMessageBox.question(parent, '作废已驳回图纸',
            f'将{scope}的 {len(rows)} 份已驳回图纸设为作废。\n'
            '图纸文件、缓存及操作记录保留；作废记录退出默认待审核和处理结果列表。\n'
            '如果涉及正式总账，无其他有效关联的行将移除，其余只更新文件类别。图组必须完整选择。是否继续？',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
        return None
    from core.drawing_void import BatchVoidService
    result = BatchVoidService(ctx.db, ctx.pending_review_dir, ctx.official_library_dir, ctx.safety_guard).clear_selected(
        library_id, [row['id'] for row in rows], expected_versions={row['id']: row['version'] for row in rows},
        expected_status='rejected')
    from apps.desktop.views.workflow_actions import action_report
    report = action_report(ctx, 'void_rejected', dict(scope=scope, run_id=run_id, result=result))
    if parent is not None:
        parent._last_ui_report_path = report
    ctx.emit_event('DRAWINGS_VOIDED', '已驳回图纸作废完成', extra=result)
    message = f"已作废 {result['voided_records']} 份图纸；文件及记录留档，保留 {len(result['skipped'])} 组。"
    if result['skipped']:
        message += ' 原因：' + '；'.join(item['reason'] for item in result['skipped'][:3])
    return message
