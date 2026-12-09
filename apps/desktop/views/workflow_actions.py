"""流程按钮共用的只读检查、确认、报告与整理计划入口。"""
from pathlib import Path
import getpass
import json
import platform
from datetime import datetime, timezone
import uuid

from PySide6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QLabel, QMessageBox, QPlainTextEdit, QVBoxLayout
from PySide6.QtCore import Qt
from core.admission import AdmissionService, check_admission_directory, filename_key, metadata
from core.admission_batch import describe_failure
from core.database import LOCKED_REVIEW_STATUSES
from core.hashing import sha256_file
from apps.desktop.error_display import friendly_exception
from apps.desktop.views.file_actions import open_or_locate_local_file
from apps.desktop.widgets.toast_banner import show_toast


def ledger_reason(ctx):
    return _ledger_reason(ctx.db.get_current_ledger_import(ctx.active_library_id, ctx.official_library_dir))


def _ledger_reason(item):
    if not item:return '未导入历史 XLS 总账'
    path=Path(item['workbook_path'])
    if path.suffix.lower()!='.xls':return '总账格式不是 XLS，当前不能回写'
    if not path.is_file():return '源总账文件不存在'
    return ''


def action_report(ctx, action, data):
    """日志失败不把已成功的业务动作误报为失败。"""
    try:
        root=ctx.sandbox_dir/'ui_actions'
        ctx.safety_guard.assert_writable(root,operation='ui_action_report')
        root.mkdir(parents=True,exist_ok=True)
        path=root/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'_'+uuid.uuid4().hex+'.json')
        payload={'action':action,'operator':getpass.getuser(),'machine':platform.node(),
                 'created_at_utc':datetime.now(timezone.utc).isoformat(),'library_id':ctx.active_library_id,'result':data}
        path.write_text(json.dumps(payload,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
        return path
    except Exception:return None


def _show_action_list(parent, title, summary, details, *, execute_text=None, details_label=None):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    layout = QVBoxLayout(dialog)
    message = QLabel(summary, dialog)
    message.setTextFormat(Qt.PlainText)
    message.setWordWrap(True)
    layout.addWidget(message)
    if details:
        listing = QPlainTextEdit(dialog)
        listing.setPlainText(details)
        listing.setReadOnly(True)
        listing.setAccessibleName('操作清单')
        layout.addWidget(listing, 1)
        if details_label:
            toggle = QCheckBox(details_label, dialog)
            layout.insertWidget(1, toggle)
            listing.hide()
            listing.setMaximumHeight(240)

            def toggle_details(visible):
                listing.setVisible(visible)
                dialog.adjustSize()

            toggle.toggled.connect(toggle_details)
        else:
            dialog.resize(580, 360)

    buttons = QDialogButtonBox(dialog)
    if execute_text is None:
        default_button = buttons.addButton('关闭', QDialogButtonBox.AcceptRole)
    else:
        execute = buttons.addButton(execute_text, QDialogButtonBox.AcceptRole)
        execute.setAutoDefault(False)
        default_button = buttons.addButton('取消', QDialogButtonBox.RejectRole)
    default_button.setDefault(True)
    default_button.setFocus()
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    return dialog.exec() == QDialog.Accepted


def confirm_verification(parent, title, summary, checks, *, execute_text='已核对，继续入库'):
    """统一的入库前核对清单：把规则冲突、总账重号等待确认项放在同一张清单里。"""
    lines = []
    for index, item in enumerate(checks or [], start=1):
        label = str(item.get('label') or f'核对项 {index}')
        detail = str(item.get('detail') or '').strip()
        severity = str(item.get('severity') or '需核对')
        lines.append(f'[{severity}] {label}')
        if detail:
            lines.append(detail)
        lines.append('')
    return _show_action_list(
        parent, title, summary, '\n'.join(lines).strip(),
        execute_text=execute_text, details_label='展开核对明细',
    )


def confirm_action(parent,title,summary,details='',execute_text='确认执行', *, details_label=None):
    if details:
        return _show_action_list(parent, title, summary, details, execute_text=execute_text, details_label=details_label)
    box=QMessageBox(parent);box.setWindowTitle(title);box.setIcon(QMessageBox.Warning)
    box.setTextFormat(Qt.PlainText)
    box.setText(summary)
    execute=box.addButton(execute_text,QMessageBox.AcceptRole)
    cancel = box.addButton(QMessageBox.Cancel)
    cancel.setText("取消")
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton()==execute


def admission_check(ctx, ids, *, only_auto=False):
    """不提交、不移动、不启动 CAD；后端执行时仍进行完整检查。"""
    result={'checks':[],'ready':[],'blocked':[],'groups':[],'versions':{},'library_id':ctx.active_library_id}
    imported = ctx.db.get_current_ledger_import(ctx.active_library_id, ctx.official_library_dir)
    reason = _ledger_reason(imported)
    result['checks'].append('当前总账：'+(reason or '已导入 XLS，文件存在'))
    sheets=None
    if not reason:
        try:
            from modules.ledger_admission import snapshot
            sheets=snapshot(Path(imported['workbook_path']))[0]
        except Exception as exc:reason='总账暂时无法读取：'+friendly_exception(exc)
    service=AdmissionService(ctx.db,ctx.safety_guard);seen=set()
    occupied={p.name.rstrip(' .').casefold() for p in ctx.official_library_dir.iterdir()} if ctx.official_library_dir.is_dir() else set()
    for did in dict.fromkeys(int(i) for i in ids):
        if did in seen:continue
        number = ''
        try:
            rows=service.group(did);seen.update(r['id'] for r in rows)
            number=str(rows[0]['drawing_no'] or '').strip().upper()
            service._roles(rows)
            if reason:raise ValueError(reason)
            check_admission_directory(ctx.official_library_dir, imported, ctx.active_library_id)
            filename_key(number)
            roles=[];destinations=[]
            for row in rows:
                meta=metadata(row)
                if (row['library_id']!=ctx.active_library_id or row['admission_status']=='approved'
                    or row['void_status']!='valid' or row['review_status'] in LOCKED_REVIEW_STATUSES
                    or row['review_status'] in ('void','rejected') or not meta.get('integrity_ok',True)
                    or 'duplicate_no' in meta.get('anomaly_flags',[])):
                    raise ValueError('图组含已入库、作废、审校阻断或完整性异常成员')
                if only_auto and row['review_status']!='auto_confirmed':raise ValueError('关联成员尚未预确认')
                if str(row['drawing_no']).strip().upper()!=number:raise ValueError('关联成员图号不一致')
                path=Path(row['staging_file_path'] or row['derived_file_path']).resolve()
                if not path.is_file() or not path.is_relative_to(ctx.pending_review_dir):raise ValueError('拆分文件缺失或不在待审核区')
                if row['derived_sha256'] and sha256_file(path)!=row['derived_sha256']:raise ValueError('拆分文件内容发生变化')
                role='cad' if row['file_format'] in ('dwg','dxf') else ('会签版' if row['is_countersigned'] else 'pdf')
                roles.append(role)
                name=number+('会签' if role=='会签版' else '')+path.suffix.lower();filename_key(name)
                if name.casefold() in occupied or name.casefold() in destinations:raise ValueError('正式目录同名冲突：'+name)
                destinations.append(name.casefold())
            # 统一工程规则门禁（与单张/自动/内部 API 共用同一判定）
            from core.rules.engineering_admission_gate import (
                BLOCKED, INCONCLUSIVE, REVIEW_REQUIRED, evaluate_gate,
            )
            for row in rows:
                gate = evaluate_gate(ctx.db, row, new_drawing_no=number)
                if gate['status'] == BLOCKED:
                    raise PermissionError(f"#{row['id']} 工程规则强制阻断：{', '.join(gate['error_rule_ids'])}")
                if gate['status'] == INCONCLUSIVE:
                    raise PermissionError(f"#{row['id']} 工程规则无法判断：{gate['reason']}")
                if gate['status'] == REVIEW_REQUIRED:
                    dec = ctx.db.find_valid_decision(
                        drawing_id=int(row["id"]),
                        drawing_version=int(row["version"]),
                        derived_sha256=str(row.get("derived_sha256") or ""),
                        ledger_fingerprint=gate["ledger_fingerprint"],
                        rule_fingerprint=gate["rule_fingerprint"],
                        rule_policy_version=gate["policy_version"],
                    )
                    if not dec:
                        raise PermissionError(f"#{row['id']} 存在工程冲突，等待人工决定：{', '.join(gate['error_rule_ids'])}")
            if sheets:
                from modules.ledger_admission import supplement_existing
                meta=metadata(rows[0]);values=[None]*15
                import re
                values[1:4]=[re.sub(r'-\d+$','',number),number,meta.get('manual_confirmed_material') or meta.get('extracted_material')]
                values[9]='+'.join(roles);supplement_existing(sheets,values)
            result['ready'].extend(r['id'] for r in rows)
            result['versions'].update({r['id']:r['version'] for r in rows})
            result['groups'].append({'drawing_no':number,'ids':[r['id'] for r in rows],'files':destinations})
            occupied.update(destinations)
        except Exception as exc:result['blocked'].append(f'{number or f"#{did}"}：{describe_failure(exc)}')
    result['checks']+=['检查对象：已保存的图号、状态、独立校验标记、拆分文件及目录同名冲突',
                      '未保存的表单输入不在本次检查中；请先仅保存信息。',
                      '此为只读预检；总账占用、版本变化等以提交时的完整检查为准。']
    return result


def confirm_admission(ctx,parent,ids,*,only_auto=False,preview_only=False):
    result = admission_check(ctx, ids, only_auto=only_auto)
    groups, blocked = result['groups'], result['blocked']
    file_count = len(result['ready'])
    if len(groups) == 1 and not blocked:
        group = groups[0]
        formats = ['会签 PDF' if name.endswith('会签.pdf') else Path(name).suffix[1:].upper()
                   for name in group['files']]
        summary = [group['drawing_no'], f"{' + '.join(formats)} · 共 {file_count} 份文件"]
    else:
        summary = [f'{len(groups) + len(blocked)} 组图纸 · 通过组共 {file_count} 份文件']
    summary.append(f'{len(groups)} 组通过预检 · {len(blocked)} 组阻断')
    if groups:
        summary.append('入库时同步 Excel 总账：同图号更新原行，新图号追加')
    if blocked:
        summary.extend(['', '需要处理', *blocked[:3]])
        if len(blocked) > 3:
            summary.append(f'另有 {len(blocked) - 3} 组阻断，见明细')
    details = '\n'.join([
        *(f"{g['drawing_no']}：{', '.join(g['files'])}" for g in groups),
        *(['', '全部阻断', *blocked] if blocked else []),
        '', *result['checks'],
    ]).strip()
    text = '\n'.join(summary)
    if preview_only or not groups:
        _show_action_list(parent, '入库前置检查', text, details, details_label='查看明细')
        return None
    execute_text = f'确认入库 {len(groups)} 组' if len(groups) > 1 or blocked else '确认正式入库'
    if confirm_action(parent, '确认正式入库', text, details, execute_text, details_label='查看明细'):
        return result
    return None


def show_report(ctx,parent,*,explicit=None,run_id='',run_dir=None,opener=None):
    candidates=[Path(explicit)] if explicit else []
    if run_id and Path(run_id).name==run_id:
        candidates += [ctx.sandbox_dir/'runs'/run_id/'agent_report'/name
                       for name in ('agent_execution_report.md','agent_execution_report.json')]
    if run_dir:
        candidates += [Path(run_dir)/'agent_report'/name for name in ('agent_execution_report.md','agent_execution_report.json')]
        candidates += [Path(run_dir)/'recognition_results.json']
    for path in candidates:
        if path.suffix.lower() in ('.md','.json') and path.resolve().is_relative_to(ctx.sandbox_dir.resolve()) and path.is_file():
            ok,message=open_or_locate_local_file(path,locate_in_explorer=False,file_opener=opener)
            if not ok:QMessageBox.warning(parent,'报告未打开',message)
            return
    QMessageBox.information(parent,'查看本次报告','当前批次尚无可用报告；处理完成后可在此查看。')


def organize_with_preview(ctx,parent,ids,root):
    from modules.drawing_organizer import organize_library_drawings
    try:
        plan=organize_library_drawings(ctx.db,ctx.active_library_id,root,safety_guard=ctx.safety_guard,
            drawing_ids=ids,include_pending_to_check=False,dry_run=True)
        details='\n'.join(f"#{d['id']} {d.get('source_path','')} → {d.get('organized_path',d.get('reason',''))}"
                          + (f"；移除旧整理副本 {d['remove_old_copy']}" if d.get('remove_old_copy') else '') for d in plan['details'])
        if not plan['organized_count']:
            _show_action_list(parent, '预览整理计划', '没有可整理的正式入库文件。', details)
            return None
        if not confirm_action(parent,'预览整理计划',f"本次将整理复制 {plan['organized_count']} 份至：\n{root}\n"
            '原始总图与正式图库文件保留；可能清理本程序拥有的旧整理副本。',details,'执行归档'):return None
        result=organize_library_drawings(ctx.db,ctx.active_library_id,root,safety_guard=ctx.safety_guard,
            drawing_ids=ids,include_pending_to_check=False,expected_plan=plan['details'])
        parent._last_ui_report_path=action_report(ctx,'organize',{'plan':plan,'result':result})
        notice='可通过“查看本次报告”查看。' if parent._last_ui_report_path else '本次摘要未能保存，请检查数据目录权限。'
        show_toast(parent, f"整理完成：已整理 {result['organized_count']} 份，跳过 {result['skipped_count']} 份")
        return result
    except Exception as exc:
        parent._last_ui_report_path=action_report(ctx,'organize_failed',{'error':str(exc)})
        QMessageBox.warning(parent,'整理未完成',friendly_exception(exc)+'\n请查看本次报告；已完成的整理副本会保留。');return None
