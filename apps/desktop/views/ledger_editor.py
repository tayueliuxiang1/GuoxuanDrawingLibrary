"""图纸及总账业务字段编辑窗口。截面图片不提供编辑入口。"""
from PySide6.QtWidgets import QDialog,QVBoxLayout,QFormLayout,QLineEdit,QLabel,QScrollArea,QWidget,QDialogButtonBox,QMessageBox
from apps.desktop.error_display import friendly_exception
from core.ledger_editor import LedgerEditorService
from modules.ledger_admission import HEADERS


def edit_information(ctx,parent,*,drawing_id=None,record_id=None,overrides=None):
    service=LedgerEditorService(ctx.db,ctx.safety_guard)
    try:
        state=service.load(drawing_id=drawing_id,record_id=record_id)
        if overrides and state['versions']!=overrides['versions']:
            raise ValueError('图组信息已变化，页面输入仍保留，请刷新核对后编辑')
    except Exception as exc:
        QMessageBox.warning(parent,'无法编辑',friendly_exception(exc));return False
    dialog=QDialog(parent);dialog.setWindowTitle('编辑图纸与 Excel 业务信息');dialog.resize(560,720)
    layout=QVBoxLayout(dialog)
    draft=state['drawing'] and state['drawing']['admission_status']!='approved'
    notice=('未入库：此次保存为人工草稿，审核通过后才写入 Excel。' if draft else
            '尚未配置 Excel 总账，请先导入总账再保存正式图库信息。' if not state['target'] else
            '保存将同步原 Excel 和图库记录。' + ('未找到对应行，将新增一行。' if not state['row'] else f"目标：{state['sheet']} 第 {state['row']} 行。"))
    label=QLabel(notice);label.setWordWrap(True);layout.addWidget(label)
    scroll=QScrollArea();scroll.setWidgetResizable(True);body=QWidget();form=QFormLayout(body);edits={}
    title=None
    if state['drawing']:
        title=QLineEdit((overrides or {}).get('title',state['title']) or '');form.addRow('图纸名称',title)
    for i,header in enumerate(HEADERS):
        if i==4:continue
        value=(overrides or {}).get('fields',{}).get(i,state['values'][i])
        if i in (5,6) and value in (None,'') and i not in (overrides or {}).get('fields',{}):
            value=(state.get('dimension_suggestions') or {}).get('width_mm' if i==5 else 'height_mm')
        edit=QLineEdit('' if value is None else str(value));form.addRow(header,edit);edits[i]=edit
    scroll.setWidget(body);layout.addWidget(scroll)
    buttons=QDialogButtonBox(QDialogButtonBox.Save|QDialogButtonBox.Cancel);layout.addWidget(buttons)
    buttons.rejected.connect(dialog.reject)
    def save():
        values=list(state['values'])
        try:
            for i,edit in edits.items():
                raw=edit.text().strip()
                initial='' if state['values'][i] is None else str(state['values'][i]).strip()
                if raw==initial:
                    continue
                if i in (0,5,6,7) and raw:
                    number=float(raw)
                    import math
                    if not math.isfinite(number) or number<0 or (i==0 and not number.is_integer()):
                        raise ValueError(f'{HEADERS[i]} 必须是有效非负数，序号须为整数')
                    values[i]=int(number) if number.is_integer() else number
                else:values[i]=raw or None
            from apps.desktop.views.workflow_actions import confirm_action,action_report
            new_title=title.text().strip() if title else None
            diffs=[f"{HEADERS[i]}：{state['values'][i] if state['values'][i] is not None else '空'} → {v if v is not None else '空'}"
                   for i,v in enumerate(values) if i!=4 and v!=state['values'][i]]
            if new_title!=state['title']:diffs.append(f"图纸名称：{state['title'] or '空'} → {new_title or '空'}")
            consequence=('此次仅保存待审核信息，不正式入库、不写 Excel。' if draft else
                         f"将同步原总账：{state['target']}。")
            if state['drawing'] and values[2]!=state['values'][2]:
                consequence+='修改图号将仅重命名当前拆分文件；其他文件不改名。'
                if len(state['versions'])>1 and not draft:consequence+='当前文件将建立新的总账行，其他文件保留原行。'
            if not confirm_action(dialog,'保存前核对字段差异',f"{len(diffs)} 项业务值变化。\n"+consequence,
                "\n".join(diffs) or '没有手工字段差异；将保存当前业务信息。','确认保存'):
                return
            result=service.save(state,values,title=new_title,is_countersigned=(overrides or {}).get('is_countersigned'))
            if parent is not None:
                parent._last_ui_report_path=action_report(ctx,'edit_business_fields',{'drawing_id':drawing_id,'ledger_record_id':record_id,'changes':diffs,'result':result})
            dialog.accept()
        except Exception as exc:
            QMessageBox.warning(dialog,'保存失败，输入已保留',friendly_exception(exc))
    buttons.accepted.connect(save)
    return dialog.exec()==QDialog.Accepted
