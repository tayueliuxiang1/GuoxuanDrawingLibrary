"""Embedded business editor backed by the existing transactional ledger service."""
import math
from collections import OrderedDict

from PySide6.QtCore import Signal
from PySide6.QtGui import QImage, QImageReader, QPixmap
from apps.desktop.views.preview_image import PreviewImageLabel
from apps.desktop.views.review_reads import ReviewReadCache
from pathlib import Path
import json
from PySide6.QtWidgets import QWidget, QVBoxLayout, QGridLayout, QLineEdit, QLabel, QTextEdit, QFrame

from apps.desktop.views.read_jobs import LatestRead
from apps.desktop.views.workers import FunctionWorker
from apps.desktop.error_display import friendly_error, friendly_exception
from apps.desktop.widgets.toast_banner import show_toast
from core.ledger_editor import LedgerEditorService
from core.rules import evaluate_review_item
from modules.ledger_admission import HEADERS


LABELS = ['序号', '项目号', '模具编号', '材质', '截面图', '总宽（mm）', '总高（mm）',
          '型材定尺（mm）', '物料编码', '文件类别', '模具使用情况', '模具存放地',
          '挤压机兼容性', '型材类型', '备注']


class RuleValidationCard(QFrame):
    """审核工作台高密度工程规则校验卡片，提供绿灯/黄灯/红灯对照"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("RuleValidationCard")
        self._results = []
        self._status = "ok"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)

        self.header_lbl = QLabel(self)
        self.header_lbl.setWordWrap(True)
        layout.addWidget(self.header_lbl)

        self.items_container = QWidget(self)
        self.items_layout = QVBoxLayout(self.items_container)
        self.items_layout.setContentsMargins(0, 0, 0, 0)
        self.items_layout.setSpacing(2)
        layout.addWidget(self.items_container)
        self.items_container.hide()

        self.clear()

    @property
    def current_status(self) -> str:
        return self._status

    @property
    def results(self) -> list:
        return list(self._results)

    def get_errors(self) -> list:
        return [r for r in self._results if r.get("level") == "error"]

    def has_errors(self) -> bool:
        return any(r.get("level") == "error" for r in self._results)

    def clear(self):
        self._results = []
        self._status = "ok"
        while self.items_layout.count():
            item = self.items_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        self.setStyleSheet(
            "RuleValidationCard {"
            "  background-color: #F8FAFC;"
            "  border: 1px solid #E2E8F0;"
            "  border-left: 4px solid #94A3B8;"
            "  border-radius: 4px;"
            "}"
        )
        self.header_lbl.setStyleSheet("color: #64748B; font-size: 12px;")
        self.header_lbl.setText("规则校验就绪 · 等待图纸加载")
        self.items_container.hide()

    def set_results(self, results: list):
        self._results = list(results or [])

        while self.items_layout.count():
            item = self.items_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        if not self._results:
            self.clear()
            return

        has_error = any(r.get("level") == "error" for r in self._results)
        has_warning = any(r.get("level") == "warning" for r in self._results)

        if has_error:
            self._status = "error"
            self.setStyleSheet(
                "RuleValidationCard {"
                "  background-color: #FEF2F2;"
                "  border: 1px solid #FECACA;"
                "  border-left: 4px solid #EF4444;"
                "  border-radius: 4px;"
                "}"
            )
            errors = [r for r in self._results if r.get("level") == "error"]
            other_warns = [r for r in self._results if r.get("level") == "warning"]
            self.header_lbl.setStyleSheet("color: #991B1B; font-weight: 700; font-size: 12px;")
            self.header_lbl.setText(f"⛔ 严重规则冲突（{len(errors)} 项需核实后方可入库）")

            display_items = errors + other_warns
            for item in display_items:
                lbl = QLabel(self.items_container)
                lbl.setWordWrap(True)
                lvl = item.get("level")
                prefix = "• " if lvl == "error" else "  - "
                color = "#991B1B" if lvl == "error" else "#B45309"
                weight = "600" if lvl == "error" else "normal"
                lbl.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: {weight}; margin-left: 2px;")
                lbl.setText(f"{prefix}{friendly_error(item.get('summary', ''), max_len=0)}")
                self.items_layout.addWidget(lbl)
            self.items_container.show()

        elif has_warning:
            self._status = "warning"
            self.setStyleSheet(
                "RuleValidationCard {"
                "  background-color: #FFFBEB;"
                "  border: 1px solid #FDE68A;"
                "  border-left: 4px solid #F59E0B;"
                "  border-radius: 4px;"
                "}"
            )
            warns = [r for r in self._results if r.get("level") == "warning"]
            self.header_lbl.setStyleSheet("color: #92400E; font-weight: 700; font-size: 12px;")
            self.header_lbl.setText(f"⚠ 规则待核对事项（{len(warns)} 项提示）")

            for item in warns:
                lbl = QLabel(self.items_container)
                lbl.setWordWrap(True)
                lbl.setStyleSheet("color: #92400E; font-size: 12px; margin-left: 2px;")
                lbl.setText(f"• {friendly_error(item.get('summary', ''), max_len=0)}")
                self.items_layout.addWidget(lbl)
            self.items_container.show()

        else:
            self._status = "ok"
            self.setStyleSheet(
                "RuleValidationCard {"
                "  background-color: #F0FDF4;"
                "  border: 1px solid #BBF7D0;"
                "  border-left: 4px solid #10B981;"
                "  border-radius: 4px;"
                "}"
            )
            self.header_lbl.setStyleSheet("color: #15803D; font-weight: 600; font-size: 12px;")
            summary = friendly_error(self._results[0].get("summary", "规则校验通过 · 无材质/版本冲突"), max_len=0)
            self.header_lbl.setText(f"✔ {summary}")
            self.items_container.hide()


class BusinessFieldsPanel(QWidget):
    ready_changed = Signal(bool)
    busy_changed = Signal(bool)
    saved = Signal(object)

    def __init__(self, ctx, parent=None, *, fields=None, title_edit=None):
        super().__init__(parent)
        self.ctx = ctx
        self.state = None
        self.key = None
        self.busy = False
        self._save_worker = None
        self._drafts = OrderedDict()
        self._initial = {}
        self._image_cache = ReviewReadCache()
        self._reader = LatestRead(self)
        self._reader.completed.connect(self._loaded)
        self._reader.failed.connect(self._failed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        self.rule_card = RuleValidationCard(self)
        layout.addWidget(self.rule_card)
        self.notice = QLabel('选择图纸后读取原总账业务字段')
        self.notice.setWordWrap(True)
        self.notice.setObjectName('MutedText')
        layout.addWidget(self.notice)
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(7)
        self.title_edit = title_edit if title_edit is not None else QLineEdit()
        grid.addWidget(QLabel('图纸名称'), 0, 0)
        grid.addWidget(self.title_edit, 0, 1, 1, 3)
        self.edits = {}
        for position, index in enumerate((2, 1, 3, 13, 5, 6, 7, 8, 10, 11, 12, 9, 0, 14)):
            edit = (fields or {}).get(index)
            if edit is None:
                edit = QLineEdit()
            edit.setMinimumWidth(0)
            edit.setPlaceholderText('未填写')
            self.edits[index] = edit
            row, col = 1+position//2, (position % 2)*2
            grid.addWidget(QLabel(LABELS[index]), row, col)
            grid.addWidget(edit, row, col+1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addLayout(grid)
        # 实时监听图号与材质输入框变化，联动规则卡片
        if 2 in self.edits:
            self.edits[2].textChanged.connect(lambda _txt: self.re_evaluate())
        if 3 in self.edits:
            self.edits[3].textChanged.connect(lambda _txt: self.re_evaluate())
        self.dimension_note=QLabel('宽高来源：待选择图纸', self)
        self.dimension_note.setWordWrap(True)
        self.dimension_note.setObjectName('MutedText')
        self.dimension_note.hide()
        layout.addWidget(QLabel('Excel 截面图（只读）'))
        self.section_image=PreviewImageLabel('尚无可靠截面图')
        self.section_image.setMinimumHeight(110)
        self.section_image.setMaximumHeight(150)
        layout.addWidget(self.section_image)
        self.diff = QTextEdit()
        self.diff.setReadOnly(True)
        self.diff.setMaximumHeight(100)
        self.diff.setPlaceholderText('修改内容在此预览；只有保存按钮会写入。')
        self.diff.hide()
        layout.addWidget(self.diff)
        self.clear()

    @property
    def ready(self):
        return self.state is not None and not self.busy

    def refresh_section_image(self, path: str = ''):
        """人工框选或还原后，立即用新截面图刷新右侧预览（不走异步读取）。"""
        if not path:
            self.section_image.clear_preview('尚无可靠截面图')
            return
        image, _ = self._image_cache.image(path, (420, 160))
        if image.isNull():
            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            image = reader.read()
        if image.isNull():
            self.section_image.clear_preview('截面图不可用')
            return
        image.setDevicePixelRatio(1.0)
        self.section_image.set_preview_pixmap(QPixmap.fromImage(image))

    def _set_notice(self, message=''):
        self.notice.setText(message)
        self.notice.setVisible(bool(message))

    def _texts(self):
        return dict(fields={i: edit.text() for i, edit in self.edits.items()}, title=self.title_edit.text())

    def has_changes(self):
        return self.state is not None and self._texts() != self._initial

    def capture_draft(self):
        if self.key and self.has_changes() and not self.busy:
            self._drafts[self.key] = dict(texts=self._texts(), versions=dict(self.state['versions']), workbook_hash=self.state.get('hash'))
            self._drafts.move_to_end(self.key)
            while len(self._drafts) > 32:
                self._drafts.popitem(last=False)

    def re_evaluate(self):
        """结合当前图纸与总账记录（及当前编辑框输入）重新执行规则校验并刷新卡片"""
        dwg = dict(self.state.get('drawing') or {}) if self.state else {}
        if 2 in self.edits and self.edits[2].text().strip():
            dwg['drawing_no'] = self.edits[2].text().strip()
        if 3 in self.edits and self.edits[3].text().strip():
            dwg['manual_confirmed_material'] = self.edits[3].text().strip()
            dwg['material'] = self.edits[3].text().strip()
        results = evaluate_review_item(dwg, self.state)
        self.rule_card.set_results(results)

    def clear(self):
        self._reader.invalidate()
        self.state = None
        self.key = None
        for edit in (*self.edits.values(), self.title_edit):
            edit.clear()
            edit.setReadOnly(True)
        self.diff.hide()
        self.section_image.clear_preview('尚无可靠截面图')
        self.dimension_note.setText('宽高来源：待选择图纸')
        self._set_notice()
        self.rule_card.clear()
        self.ready_changed.emit(False)

    def bind(self, *, drawing_id=None, record_id=None, overrides=None, versions=None):
        self._reader.invalidate()
        self.state = None
        self.key = (self.ctx.active_library_id, drawing_id, record_id)
        key = self.key
        for edit in (*self.edits.values(), self.title_edit):
            edit.clear()
            edit.setReadOnly(True)
        self.section_image.clear_preview('正在读取当前图纸截面图…')
        self.dimension_note.setText('正在读取当前图纸尺寸来源…')
        self._set_notice('正在读取业务字段…')
        initial_dwg = {}
        if overrides and 'fields' in overrides:
            if 2 in overrides['fields']:
                initial_dwg['drawing_no'] = overrides['fields'][2]
            if 3 in overrides['fields']:
                initial_dwg['material'] = overrides['fields'][3]
        if initial_dwg:
            self.rule_card.set_results(evaluate_review_item(initial_dwg, None))
        else:
            self.rule_card.clear()
        self.ready_changed.emit(False)
        service = LedgerEditorService(self.ctx.db, self.ctx.safety_guard)
        def load():
            state = service.load(drawing_id=drawing_id, record_id=record_id)
            if versions is not None and state['versions'] != versions:
                raise ValueError('图纸版本已变化，请刷新后重新选择')
            record=state.get('record') or {}
            drawing=state.get('drawing') or {}
            meta=json.loads(drawing.get('metadata_json') or '{}')
            evidence = meta.get('recognition_evidence') or {}
            section = evidence.get('section_preview') or {}
            dimensions = (state.get('recognition_updates') or {}).get(drawing_id)
            if dimensions is not None:
                evidence['profile_dimensions'] = dimensions
                meta['recognition_evidence'] = evidence
            from modules.section_preview import read_cached_cad_section, section_matches_dimensions
            path=record.get('section_image_path') or ''
            # 人工框选的截面图落在 drawings.section_image_path；保存草稿后重新绑定时
            # 不能只用总账记录的旧路径，否则预览会被误判为「尚无可靠截面图」。
            if meta.get('manual_section_crop') and drawing.get('section_image_path'):
                path=str(drawing['section_image_path'])
            if (not path and section.get('verified') and section.get('source_sha256')==drawing.get('derived_sha256')
                    and section_matches_dimensions(section, evidence.get('profile_dimensions'))):
                from core.file_cache import display_sha256
                source=drawing.get('official_file_path') or drawing.get('staging_file_path') or drawing.get('derived_file_path')
                try:
                    if display_sha256(source)==section['source_sha256'] and display_sha256(section['path'])==section.get('sha256'):
                        path=section['path']
                except (OSError,TypeError,ValueError):pass
            image=self._image_cache.image(path, (420,160))[0]
            if image.isNull() and drawing.get('file_format') in ('dwg', 'dxf'):
                crop = read_cached_cad_section(drawing, meta)
                if crop:
                    section_image, _ = crop
                    section_image.thumbnail((420, 160))
                    image = QImage(section_image.tobytes(), section_image.width, section_image.height,
                                   section_image.width * 3, QImage.Format_RGB888).copy()
            return state, overrides or {}, image
        self._reader.submit(key, load)

    def _loaded(self, key, payload, elapsed):
        if key != self.key or key[0] != self.ctx.active_library_id:
            return
        state, overrides, image = payload
        if state.get('drawing') and state['drawing']['library_id'] != key[0]:
            self._failed(key, '图库已切换，请重新选择')
            return
        self.state = state
        prefix='原 Excel 已保存值；' if state.get('row') else '当前图纸草稿或识别建议；'
        self.dimension_note.setText('宽高来源：'+prefix+(state.get('dimension_suggestions') or {}).get('note','没有可定位的尺寸识别证据'))
        if image.isNull():self.section_image.clear_preview('尚无可靠截面图；不以整张图纸替代')
        else:self.section_image.set_preview_pixmap(QPixmap.fromImage(image))
        suggestions = state.get('dimension_suggestions') or {}
        for i, edit in self.edits.items():
            value = overrides.get('fields', {}).get(i, state['values'][i])
            if i in (5, 6) and value in (None, ''):
                value = suggestions.get('width_mm' if i == 5 else 'height_mm')
            edit.setText('' if value is None else str(value))
            edit.setReadOnly(False)
        self.title_edit.setText(overrides.get('title', state['title']) or '')
        self.title_edit.setReadOnly(not bool(state.get('drawing')))
        self.title_edit.setToolTip('图纸名称' if state.get('drawing') else '原总账没有独立名称列；可编辑型材类型')
        self._initial = self._texts()
        draft = self._drafts.get(key)
        conflict = bool(draft and (draft['versions'] != state['versions'] or draft['workbook_hash'] != state.get('hash')))
        if draft and not conflict:
            for i, value in draft['texts']['fields'].items():
                self.edits[i].setText(value)
            self.title_edit.setText(draft['texts']['title'])
        is_draft = bool(state.get('drawing') and state['drawing']['admission_status'] != 'approved')
        self._set_notice('尚未关联原 Excel，正式信息保存前需导入总账。'
                         if not is_draft and not state.get('target') else '')
        if conflict:
            self._set_notice('图纸或原 Excel 已变化；旧草稿保留但未自动覆盖，请核对右侧字段后保存。')
        self.re_evaluate()
        self.ready_changed.emit(True)

    def _failed(self, key, message):
        if key == self.key:
            self._set_notice('无法读取业务字段：' + friendly_error(message))
            self.ready_changed.emit(False)

    def values(self):
        if not self.ready:
            raise ValueError('业务字段尚未加载完成或正在保存')
        values = list(self.state['values'])
        for i, edit in self.edits.items():
            text = edit.text().strip()
            initial = '' if values[i] is None else str(values[i]).strip()
            if text == initial:
                continue
            if i in (0, 5, 6, 7) and text:
                number = float(text)
                if not math.isfinite(number) or number < 0 or (i == 0 and not number.is_integer()):
                    raise ValueError(LABELS[i]+'必须为有效非负数；序号须为整数')
                values[i] = int(number) if number.is_integer() else number
            else:
                values[i] = text or None
        return values

    def show_differences(self):
        try:
            values = self.values()
            lines = [f"{LABELS[i]}：{self.state['values'][i] if self.state['values'][i] is not None else '空'} → {values[i] if values[i] is not None else '空'}"
                     for i in self.edits if values[i] != self.state['values'][i]]
            if self.title_edit.text() != (self.state['title'] or ''):
                lines.append(f"名称：{self.state['title'] or '空'} → {self.title_edit.text() or '空'}")
            draft=self._drafts.get(self.key)
            if draft and (draft['versions']!=self.state['versions'] or draft['workbook_hash']!=self.state.get('hash')):
                lines.append('旧版本暂存草稿（未应用，需人工核对）：')
                lines.extend(f'{LABELS[i]}：{text}' for i,text in draft['texts']['fields'].items())
                lines.append('图纸名称：'+draft['texts']['title'])
            self.diff.setPlainText('\n'.join(lines) or '没有业务字段差异。')
            self.diff.show()
            return True
        except Exception as exc:
            self._set_notice(friendly_exception(exc))
            return False

    def save(self, *, on_success=None, is_countersigned=None, show_feedback=True):
        try:
            values = self.values()
            state, key = self.state, self.key
            title = self.title_edit.text().strip() if state.get('drawing') else None
            service = LedgerEditorService(self.ctx.db, self.ctx.safety_guard)
            self.busy = True
            self.busy_changed.emit(True)
            self.ready_changed.emit(False)
            self.setEnabled(False)
            self._set_notice('正在保存，请勿关闭程序…')
            worker = FunctionWorker(lambda progress: service.save(state, values, title=title,
                                    is_countersigned=is_countersigned), self)
            self._save_worker = worker
            def completed(result):
                self._drafts.pop(key, None)
                self.busy = False
                self.setEnabled(True)
                self.busy_changed.emit(False)
                if key == self.key:
                    self._initial = self._texts()
                    msg = '已保存人工草稿。' if result.get('draft') else '已保存并同步原 Excel。'
                    #  chained save（草稿→正式入库）的最终状态交给调用方发布，
                    #  否则草稿的绿色成功提示会和后续入库失败提示同时出现。
                    if show_feedback:
                        self._set_notice(msg)
                        show_toast(self, msg)
                    else:
                        self._set_notice('')
                self.saved.emit(result)
                if on_success:
                    on_success(result)
            def failed(message):
                self.busy = False
                self.setEnabled(True)
                self.busy_changed.emit(False)
                self._set_notice('保存失败，输入保留：'+message)
                self.ready_changed.emit(self.state is not None)
            worker.completed.connect(completed)
            worker.failed.connect(failed)
            worker.finished.connect(self._save_finished)
            worker.start()
            return True
        except Exception as exc:
            self._set_notice('无法保存：'+friendly_exception(exc))
            return False

    def _save_finished(self):
        worker = self.sender()
        if self._save_worker is worker:
            self._save_worker = None
        worker.deleteLater()

    def prepare_close(self):
        self._reader.close()
