"""桌面端独立页签：跨表补数与自动核对（方案 A）。

支持两种源表：外部表格文件（每页签独立配置）与当前国轩图库只读数据；
目标表写入与全量核对全部在 CrossFillWorker 子线程执行，界面零阻塞。
输出先落在沙箱 CrossFillTemp，用户通过「另存」按钮主动选择最终路径。
"""

from __future__ import annotations

import csv
import json
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QBrush, QColor, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import friendly_error, friendly_exception
from apps.desktop.views.workers import CrossFillWorker
from apps.desktop.widgets.toast_banner import show_toast
from core.excel_cross_fill import (
    MATCH_CONTAINS,
    MATCH_EXACT,
    MATCH_IGNORE_CASE_SYMBOL,
    WRITE_FILL_EXISTING,
    WRITE_INSERT_RIGHT,
    _make_writable,
    export_audit_excel,
    list_sheets,
    resolve_column,
)

_TABLE_SUFFIXES = (".xls", ".xlsx", ".xlsm", ".csv")
_HEADER_PEEK_LIMIT = 60


def _peek_headers(path: Optional[Path], sheet: str, header_row: int) -> List[str]:
    """只读前 N 行探测指定页签的表头；失败时静默返回空列表，不加载整表。"""
    if path is None or not path.is_file():
        return []
    row = max(1, int(header_row or 1))
    if row > _HEADER_PEEK_LIMIT:
        return []
    try:
        suffix = path.suffix.lower()
        if suffix == ".csv":
            for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
                try:
                    with path.open("r", encoding=encoding, newline="") as handle:
                        target: Optional[List[str]] = None
                        for idx, values in enumerate(csv.reader(handle), 1):
                            if idx == row:
                                target = list(values)
                                break
                            if idx >= _HEADER_PEEK_LIMIT:
                                break
                    return [str(v).strip() for v in (target or []) if str(v).strip()]
                except UnicodeDecodeError:
                    continue
            return []
        if suffix == ".xls":
            import xlrd

            book = xlrd.open_workbook(str(path), on_demand=True)
            try:
                names = book.sheet_names()
                target_sheet = book.sheet_by_name(sheet) if sheet in names else book.sheet_by_index(0)
                values = target_sheet.row_values(row - 1) if row <= target_sheet.nrows else []
                return [str(v).strip() for v in values if str(v).strip()]
            finally:
                book.release_resources()
        if suffix in (".xlsx", ".xlsm"):
            from openpyxl import load_workbook

            book = load_workbook(path, read_only=True, data_only=True)
            try:
                name = sheet if sheet in book.sheetnames else book.sheetnames[0]
                values = next(book[name].iter_rows(min_row=row, max_row=row, values_only=True), ())
                return [str(v).strip() for v in values if v is not None and str(v).strip()]
            finally:
                book.close()
    except Exception:
        return []
    return []


def _fill_combo(
    combo: QComboBox,
    headers: Sequence[str],
    *,
    preferred: str = "",
    first_item: Optional[str] = None,
    keep_empty: bool = False,
) -> None:
    """用真实表头刷新可编辑下拉框；保留用户已有输入，读取失败时不改动。"""
    items: List[str] = []
    if first_item is not None:
        items.append(first_item)
    items.extend(name for name in dict.fromkeys(headers) if name and name != first_item)
    if not items:
        return
    current = combo.currentText().strip() if combo.count() else ""
    with QSignalBlocker(combo):
        combo.clear()
        combo.addItems(items)
        if current and current in items:
            combo.setCurrentText(current)
        elif preferred and preferred in items:
            combo.setCurrentText(preferred)
        elif keep_empty:
            combo.setCurrentText("")
        else:
            combo.setCurrentIndex(0)


def _combo_text(widget: Optional[QWidget], default: str = "") -> str:
    return widget.currentText().strip() if isinstance(widget, QComboBox) else default


def _default_output_filename(
    target_path: Path,
    write_mode: str,
    new_column_name: str = "",
) -> str:
    """生成另存报表的默认文件名：目标文件名 + 尾缀（填空=_回填；插新列=_新列名）。"""
    raw_tag = "回填" if write_mode == WRITE_FILL_EXISTING else (new_column_name.strip() or "回填")
    safe_tag = re.sub(r'[\\/:*?"<>|]+', "_", raw_tag).strip(" ._") or "回填"
    return f"{target_path.stem}_{safe_tag}{target_path.suffix}"


class CrossFillPage(QWidget):
    """跨表补数工作台页面。"""

    def __init__(self, ctx: AppContext, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._worker: Optional[CrossFillWorker] = None
        self._audit: Optional[Dict[str, Any]] = None
        self._source_path: Optional[Path] = None
        self._target_path: Optional[Path] = None
        self._temp_output: Optional[Path] = None
        self._run_save_meta: Optional[Dict[str, Any]] = None
        self.setAcceptDrops(True)
        self._build_ui()
        self._wire()
        self.refresh()

    # ------------------------------------------------------------------
    # 界面构建
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 8)
        outer.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(12)
        title = QLabel("数据回填与自动核对")
        title.setObjectName("PageTitle")
        hint = QLabel(
            "选择外部表格或当前图库作为源表，后台线程完成数据回填、插列/填列与全量核对；原报表不会被覆盖。"
        )
        hint.setObjectName("MutedText")
        hint.setWordWrap(True)
        head.addWidget(title)
        head.addWidget(hint, 1)
        outer.addLayout(head)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setStyleSheet("QScrollArea { background: transparent; }")

        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(0, 2, 4, 8)
        root.setSpacing(10)
        root.addWidget(self._build_source_panel())
        root.addWidget(self._build_target_panel())
        root.addWidget(self._build_audit_panel(), 1)

        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

    def _build_source_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("Card")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(4)

        group = QGroupBox("源表配置")
        group_lay = QVBoxLayout(group)
        group_lay.setContentsMargins(10, 6, 10, 8)
        group_lay.setSpacing(6)

        top_row = QHBoxLayout()
        top_row.setSpacing(12)
        self.src_external_radio = QRadioButton("外部表格文件（.xls/.xlsx/.xlsm/.csv）")
        self.src_library_radio = QRadioButton("当前国轩图库数据")
        self._source_group = QButtonGroup(self)
        self._source_group.addButton(self.src_external_radio)
        self._source_group.addButton(self.src_library_radio)
        self.src_library_radio.setChecked(True)
        top_row.addWidget(self.src_external_radio)
        top_row.addWidget(self.src_library_radio)

        self._ext_file_widget = QWidget()
        ext_lay = QHBoxLayout(self._ext_file_widget)
        ext_lay.setContentsMargins(8, 0, 0, 0)
        ext_lay.setSpacing(8)
        self.src_path_label = QLabel("尚未选择源文件")
        self.src_path_label.setObjectName("MutedText")
        self.src_path_label.setMinimumWidth(160)
        self.src_choose_btn = QPushButton("选择源文件")
        self.src_choose_btn.setMinimumHeight(26)
        ext_lay.addWidget(self.src_path_label, 1)
        ext_lay.addWidget(self.src_choose_btn)
        self._ext_file_widget.setVisible(False)
        top_row.addWidget(self._ext_file_widget, 1)
        group_lay.addLayout(top_row)

        self._source_stack = QStackedWidget()
        self._source_stack.addWidget(self._build_external_source_widget())
        self._source_stack.addWidget(self._build_library_source_widget())
        self._source_stack.setCurrentIndex(1)
        group_lay.addWidget(self._source_stack, 1)
        lay.addWidget(group, 1)
        return panel

    def _build_external_source_widget(self) -> QWidget:
        widget = QWidget()
        lay = QHBoxLayout(widget)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(12)

        left_box = QVBoxLayout()
        left_box.setContentsMargins(0, 0, 0, 0)
        left_box.setSpacing(4)
        left_box.addWidget(QLabel("勾选页签（可独立配置）："))
        self.src_sheet_list = QListWidget()
        self.src_sheet_list.setMinimumWidth(190)
        self.src_sheet_list.setMaximumWidth(260)
        self.src_sheet_list.setMinimumHeight(150)
        left_box.addWidget(self.src_sheet_list, 1)
        lay.addLayout(left_box, 0)

        right_box = QVBoxLayout()
        right_box.setContentsMargins(0, 0, 0, 0)
        right_box.setSpacing(4)
        right_box.addWidget(QLabel("页签级配置："))
        self.src_cfg_table = QTableWidget(0, 7)
        self.src_cfg_table.setHorizontalHeaderLabels(
            ["页签", "表头行", "主键列", "取值列", "优先级列", "多行拆分", "正则提数"]
        )
        self.src_cfg_table.verticalHeader().setVisible(False)
        self.src_cfg_table.verticalHeader().setDefaultSectionSize(38)
        self.src_cfg_table.setMinimumHeight(150)
        self.src_cfg_table.setStyleSheet(
            "QTableWidget::item { padding: 2px 4px; }"
            "QComboBox, QSpinBox { min-height: 0px; padding: 2px 6px; }"
        )
        self.src_cfg_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in range(1, 7):
            self.src_cfg_table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        right_box.addWidget(self.src_cfg_table, 1)
        lay.addLayout(right_box, 1)
        return widget

    def _build_library_source_widget(self) -> QWidget:
        widget = QWidget()
        lay = QVBoxLayout(widget)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(4)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.lib_key_combo = QComboBox()
        self.lib_key_combo.addItem("图号", "drawing_no")
        self.lib_key_combo.setMinimumWidth(110)
        self.lib_key_combo.setMinimumHeight(28)
        self.lib_val_combo = QComboBox()
        for label, value in (
            ("材质", "material"),
            ("总宽", "width_mm"),
            ("总高", "height_mm"),
            ("截面规格", "section_spec"),
            ("图纸名称", "drawing_title"),
        ):
            self.lib_val_combo.addItem(label, value)
        self.lib_val_combo.setMinimumWidth(130)
        self.lib_val_combo.setMinimumHeight(28)

        self.include_ledger_check = QCheckBox("包含历史总账索引（默认勾选）")
        self.include_ledger_check.setObjectName("MutedText")
        self.include_ledger_check.setChecked(True)
        self.include_ledger_check.setMinimumHeight(28)
        self.include_ledger_check.setToolTip("勾选后同时读取历史总账索引；重复图号优先采用正式入库图纸")

        self.lib_count_label = QLabel("可用图库记录：0 条")
        self.lib_count_label.setObjectName("MutedText")
        self.lib_count_label.setMinimumHeight(28)
        self.lib_refresh_btn = QPushButton("刷新记录数")
        self.lib_refresh_btn.setMinimumHeight(28)

        row.addWidget(QLabel("主键字段："))
        row.addWidget(self.lib_key_combo)
        row.addWidget(QLabel("取值字段："))
        row.addWidget(self.lib_val_combo)
        row.addWidget(self.include_ledger_check)
        row.addWidget(self.lib_count_label, 1)
        row.addWidget(self.lib_refresh_btn)
        lay.addLayout(row)

        note = QLabel(
            "优先读取已入库且未作废的图纸；勾选历史总账索引后追加有效总账行，尺寸字段复用图库只读查询仓库的解析结果。"
        )
        note.setObjectName("MutedText")
        note.setWordWrap(True)
        lay.addWidget(note)
        return widget

    def _build_target_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("Card")
        panel.setStyleSheet(
            "QLineEdit, QComboBox, QSpinBox, QPushButton, QCheckBox { min-height: 28px; }"
        )
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        group = QGroupBox("目标表与全局策略")
        grid = QGridLayout()
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        # 第 0 行：目标报表
        self.target_path_label = QLabel("尚未选择目标报表（支持拖拽）")
        self.target_path_label.setObjectName("MutedText")
        self.target_path_label.setMinimumHeight(28)
        self.target_choose_btn = QPushButton("浏览")
        self.target_choose_btn.setFixedWidth(76)
        self.target_choose_btn.setMinimumHeight(28)
        file_row = QHBoxLayout()
        file_row.setContentsMargins(0, 0, 0, 0)
        file_row.setSpacing(8)
        file_row.addWidget(self.target_path_label, 1)
        file_row.addWidget(self.target_choose_btn)
        grid.addWidget(QLabel("目标报表："), 0, 0)
        grid.addLayout(file_row, 0, 1, 1, 3)

        # 第 1 行：写入页签
        self.target_sheet_list = QListWidget()
        self.target_sheet_list.setMinimumHeight(80)
        self.target_sheet_list.setMaximumHeight(96)
        self.target_all_btn = QPushButton("全选/取消")
        self.target_all_btn.setFixedWidth(88)
        self.target_all_btn.setMinimumHeight(28)
        sheet_side = QVBoxLayout()
        sheet_side.setContentsMargins(0, 0, 0, 0)
        sheet_side.setSpacing(4)
        sheet_side.addWidget(self.target_all_btn)
        sheet_side.addStretch(1)
        sheet_row = QHBoxLayout()
        sheet_row.setContentsMargins(0, 0, 0, 0)
        sheet_row.setSpacing(8)
        sheet_row.addWidget(self.target_sheet_list, 1)
        sheet_row.addLayout(sheet_side)
        grid.addWidget(QLabel("写入页签："), 1, 0, Qt.AlignTop)
        grid.addLayout(sheet_row, 1, 1, 1, 3)

        # 其余参数：双列成对网格（每行 2 组 标签+控件）
        self.target_header_spin = QSpinBox()
        self.target_header_spin.setRange(1, 100)
        self.target_header_spin.setValue(1)
        self.target_header_spin.setFixedWidth(96)
        self.target_header_spin.setMinimumHeight(28)

        self.target_key_edit = QComboBox()
        self.target_key_edit.setEditable(True)
        self.target_key_edit.addItem("图号")
        self.target_col_edit = QComboBox()
        self.target_col_edit.setEditable(True)
        self.target_col_edit.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.target_col_edit.setMinimumContentsLength(10)
        if self.target_col_edit.lineEdit():
            self.target_col_edit.lineEdit().setPlaceholderText("插新列=右侧定位列；填已有列=目标列名")
        self.match_combo = QComboBox()
        self.match_combo.addItem("精确匹配", MATCH_EXACT)
        self.match_combo.addItem("忽略大小写与符号", MATCH_IGNORE_CASE_SYMBOL)
        self.match_combo.addItem("包含匹配", MATCH_CONTAINS)

        self.write_mode_combo = QComboBox()
        self.write_mode_combo.addItem("在指定列右侧插入新列", WRITE_INSERT_RIGHT)
        self.write_mode_combo.addItem("填写已有列", WRITE_FILL_EXISTING)
        self.target_new_col_edit = QLineEdit("回填")
        self.target_new_col_edit.setPlaceholderText("插入新列时的表头名称（如：回填）")
        self.priority_edit = QLineEdit("量产,在研,已终止")
        self.priority_edit.setPlaceholderText("逗号分隔，越靠前优先级越高")
        self.only_empty_check = QCheckBox("仅填充空值（已有内容不覆盖）")
        self.only_empty_check.setChecked(True)
        self.only_empty_check.setMinimumHeight(28)

        for widget in (
            self.target_key_edit,
            self.target_col_edit,
            self.match_combo,
            self.write_mode_combo,
            self.target_new_col_edit,
            self.priority_edit,
        ):
            widget.setMinimumHeight(28)
            widget.setMinimumWidth(140)
            widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        grid.addWidget(QLabel("表头行号："), 2, 0)
        grid.addWidget(self.target_header_spin, 2, 1, Qt.AlignLeft)
        grid.addWidget(QLabel("匹配模式："), 2, 2)
        grid.addWidget(self.match_combo, 2, 3)

        grid.addWidget(QLabel("主键列："), 3, 0)
        grid.addWidget(self.target_key_edit, 3, 1)
        grid.addWidget(QLabel("目标列/定位列："), 3, 2)
        grid.addWidget(self.target_col_edit, 3, 3)

        grid.addWidget(QLabel("写入方式："), 4, 0)
        grid.addWidget(self.write_mode_combo, 4, 1)
        grid.addWidget(QLabel("新列名："), 4, 2)
        grid.addWidget(self.target_new_col_edit, 4, 3)

        grid.addWidget(QLabel("状态优先级："), 5, 0)
        grid.addWidget(self.priority_edit, 5, 1)
        grid.addWidget(self.only_empty_check, 5, 2, 1, 2)

        group.setLayout(grid)
        lay.addWidget(group, 1)
        return panel

    def _metric_card(self, title: str) -> Tuple[QFrame, QLabel]:
        card = QFrame()
        card.setObjectName("SubCard")
        card.setStyleSheet(
            "QFrame#SubCard { border: 1px solid #E5E7EB; border-radius: 6px; background-color: #FAFAFA; }"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(2)
        caption = QLabel(title)
        caption.setObjectName("MutedText")
        value = QLabel("0")
        value.setObjectName("MetricValue")
        value.setStyleSheet("font-size: 24px; font-weight: 700; color: #1668DC;")
        lay.addWidget(caption)
        lay.addWidget(value)
        return card, value

    def _make_table(self, headers: Tuple[str, ...]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(list(headers))
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setAlternatingRowColors(False)
        return table

    @staticmethod
    def _configure_table_columns(
        table: QTableWidget,
        widths: Sequence[Optional[int]],
        stretch_col: int,
    ) -> None:
        header = table.horizontalHeader()
        for idx, width in enumerate(widths):
            if idx == stretch_col:
                header.setSectionResizeMode(idx, QHeaderView.Stretch)
            else:
                header.setSectionResizeMode(idx, QHeaderView.Interactive)
                if width is not None:
                    table.setColumnWidth(idx, width)

    def _build_audit_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("Card")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        run_row = QHBoxLayout()
        self.run_btn = QPushButton("开始执行并自动核对")
        self.run_btn.setObjectName("PrimaryButton")
        self.status_label = QLabel("就绪")
        self.status_label.setObjectName("MutedText")
        self.save_output_btn = QPushButton("另存更新后的报表")
        self.save_report_btn = QPushButton("另存完整核对报告 (.xlsx)")
        self.save_output_btn.setEnabled(False)
        self.save_report_btn.setEnabled(False)
        run_row.addWidget(self.run_btn)
        run_row.addWidget(self.status_label, 1)
        run_row.addWidget(self.save_output_btn)
        run_row.addWidget(self.save_report_btn)
        lay.addLayout(run_row)

        self.verdict_banner = QLabel("尚未执行")
        self.verdict_banner.setObjectName("BadgeBlue")
        self.verdict_banner.setMinimumHeight(24)
        lay.addWidget(self.verdict_banner)

        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(8)
        cards = [
            self._metric_card("原数据比对格数 / 差异数"),
            self._metric_card("新增公式错误数"),
            self._metric_card("有效字典条数"),
            self._metric_card("未匹配行数"),
        ]
        self.metric_labels: List[QLabel] = []
        for card, value in cards:
            metrics_row.addWidget(card, 1)
            self.metric_labels.append(value)
        lay.addLayout(metrics_row)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(10)
        self.only_abnormal_check = QCheckBox("仅显示异常/差异/未匹配项")
        self.only_abnormal_check.setChecked(False)
        self.sheet_filter_combo = QComboBox()
        self.sheet_filter_combo.addItem("全部页签", "")
        self.sheet_filter_combo.setMinimumWidth(150)
        self.filter_count_label = QLabel("")
        self.filter_count_label.setObjectName("MutedText")
        filter_row.addWidget(self.only_abnormal_check)
        filter_row.addWidget(QLabel("页签筛选："))
        filter_row.addWidget(self.sheet_filter_combo)
        filter_row.addWidget(self.filter_count_label, 1)
        lay.addLayout(filter_row)

        self.detail_tabs = QTabWidget()
        self.closure_table = self._make_table(("页签", "原行数", "新行数", "原列数", "新列数", "已处理", "闭环"))
        self._configure_table_columns(self.closure_table, (None, 76, 76, 76, 76, 72, 76), 0)

        self.diff_table = self._make_table(("页签", "行号", "列号", "原值", "新值"))
        self._configure_table_columns(self.diff_table, (140, 68, 68, 220, None), 4)

        self.issue_table = self._make_table(("类别", "主键/类型", "来源", "说明"))
        self._configure_table_columns(self.issue_table, (115, 140, 120, None), 3)

        self.unmatched_table = self._make_table(("页签", "行号", "主键", "原因", "详情"))
        self._configure_table_columns(self.unmatched_table, (130, 68, 150, 190, None), 4)

        self.detail_tabs.addTab(self.closure_table, "页签行数闭环")
        self.detail_tabs.addTab(self.diff_table, "原数据差异明细")
        self.detail_tabs.addTab(self.issue_table, "冲突与异常记录")
        self.detail_tabs.addTab(self.unmatched_table, "未匹配清单")
        self.detail_tabs.setMinimumHeight(300)
        lay.addWidget(self.detail_tabs, 1)
        return panel

    def _wire(self) -> None:
        self.src_external_radio.toggled.connect(self._on_source_mode_changed)
        self.src_choose_btn.clicked.connect(self._choose_source_file)
        self.src_sheet_list.itemChanged.connect(self._rebuild_source_config_table)
        self.lib_refresh_btn.clicked.connect(self.refresh)
        self.include_ledger_check.toggled.connect(self.refresh)
        self.target_choose_btn.clicked.connect(self._choose_target_file)
        self.target_sheet_list.itemChanged.connect(self._refresh_target_header_combos)
        self.target_header_spin.valueChanged.connect(self._refresh_target_header_combos)
        self.target_all_btn.clicked.connect(self._toggle_target_sheets)
        self.write_mode_combo.currentIndexChanged.connect(self._on_write_mode_changed)
        self.only_abnormal_check.toggled.connect(self._apply_table_filters)
        self.sheet_filter_combo.currentIndexChanged.connect(self._apply_table_filters)
        self.detail_tabs.currentChanged.connect(self._update_filter_count_label)
        self.run_btn.clicked.connect(self._start)
        self.save_output_btn.clicked.connect(self._save_output)
        self.save_report_btn.clicked.connect(self._save_report)

    # ------------------------------------------------------------------
    # 文件与配置
    # ------------------------------------------------------------------

    def _on_source_mode_changed(self, _checked: bool = False) -> None:
        ext = self.src_external_radio.isChecked()
        self._source_stack.setCurrentIndex(0 if ext else 1)
        self._ext_file_widget.setVisible(ext)

    def _on_write_mode_changed(self, _index: int = 0) -> None:
        insert = self.write_mode_combo.currentData() == WRITE_INSERT_RIGHT
        self.target_new_col_edit.setEnabled(insert)
        self.only_empty_check.setEnabled(not insert)
        line_edit = self.target_col_edit.lineEdit()
        if line_edit:
            line_edit.setPlaceholderText(
                "在指定列右侧插入新列（留空则按主键列右侧）" if insert else "要填写的目标列名或列号"
            )

    def _choose_source_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择源表文件", "", "表格文件 (*.xls *.xlsx *.xlsm *.csv)"
        )
        if path:
            self._set_source_path(Path(path))

    def _set_source_path(self, path: Path) -> None:
        self._source_path = path
        self.src_path_label.setText(path.name)
        self.src_path_label.setToolTip(str(path))
        try:
            sheets = list_sheets(path)
        except Exception as exc:
            show_toast(self, f"读取源表失败：{friendly_exception(exc)}", 3000, "warning")
            return
        with QSignalBlocker(self.src_sheet_list):
            self.src_sheet_list.clear()
            for name in sheets:
                item = QListWidgetItem(name)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked)
                self.src_sheet_list.addItem(item)
        self._rebuild_source_config_table()

    def _checked_source_sheets(self) -> List[str]:
        return [
            self.src_sheet_list.item(i).text()
            for i in range(self.src_sheet_list.count())
            if self.src_sheet_list.item(i).checkState() == Qt.Checked
        ]

    def _header_combo(
        self,
        headers: Sequence[str],
        preferred: str,
        *,
        first_item: Optional[str] = None,
        keep_empty: bool = False,
    ) -> QComboBox:
        combo = QComboBox()
        combo.setEditable(True)
        combo.setFixedHeight(26)
        combo.setStyleSheet("padding: 2px 6px; min-height: 0px;")
        combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        _fill_combo(
            combo, headers, preferred=preferred, first_item=first_item, keep_empty=keep_empty
        )
        return combo

    def _rebuild_source_config_table(self) -> None:
        names = self._checked_source_sheets()
        with QSignalBlocker(self.src_cfg_table):
            self.src_cfg_table.setRowCount(len(names))
            for row, name in enumerate(names):
                headers = _peek_headers(self._source_path, name, 1)
                key_idx = resolve_column(headers, "图号", "key")
                value_idx = resolve_column(headers, "材质", "value")
                priority_idx = resolve_column(headers, "状态", "priority")
                self.src_cfg_table.setItem(row, 0, QTableWidgetItem(name))
                spin = QSpinBox()
                spin.setRange(1, 100)
                spin.setValue(1)
                spin.setFixedHeight(26)
                spin.setStyleSheet("padding: 2px 4px; min-height: 0px;")
                spin.valueChanged.connect(
                    lambda _value, current_row=row: self._refresh_source_header_combos(current_row)
                )
                self.src_cfg_table.setCellWidget(row, 1, spin)
                self.src_cfg_table.setCellWidget(
                    row,
                    2,
                    self._header_combo(
                        headers, str(headers[key_idx - 1]) if key_idx else "图号"
                    ),
                )
                self.src_cfg_table.setCellWidget(
                    row,
                    3,
                    self._header_combo(
                        headers, str(headers[value_idx - 1]) if value_idx else "材质"
                    ),
                )
                self.src_cfg_table.setCellWidget(
                    row,
                    4,
                    self._header_combo(
                        headers,
                        str(headers[priority_idx - 1]) if priority_idx else "不使用",
                        first_item="不使用",
                    ),
                )
                self.src_cfg_table.setCellWidget(row, 5, self._check_cell(False))
                self.src_cfg_table.setCellWidget(row, 6, self._check_cell(False))
        self.src_cfg_table.resizeColumnsToContents()

    def _refresh_source_header_combos(self, row: int) -> None:
        name_item = self.src_cfg_table.item(row, 0)
        spin = self.src_cfg_table.cellWidget(row, 1)
        if not name_item or not isinstance(spin, QSpinBox) or self._source_path is None:
            return
        headers = _peek_headers(self._source_path, name_item.text(), int(spin.value()))
        if not headers:
            return
        key_idx = resolve_column(headers, "图号", "key")
        value_idx = resolve_column(headers, "材质", "value")
        priority_idx = resolve_column(headers, "状态", "priority")
        updates = (
            (2, str(headers[key_idx - 1]) if key_idx else "图号", None),
            (3, str(headers[value_idx - 1]) if value_idx else "材质", None),
            (4, str(headers[priority_idx - 1]) if priority_idx else "不使用", "不使用"),
        )
        for col, preferred, first_item in updates:
            combo = self.src_cfg_table.cellWidget(row, col)
            if isinstance(combo, QComboBox):
                _fill_combo(
                    combo, headers, preferred=preferred, first_item=first_item, keep_empty=False
                )
        self.src_cfg_table.resizeColumnsToContents()

    def _check_cell(self, checked: bool) -> QWidget:
        holder = QWidget()
        lay = QHBoxLayout(holder)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setAlignment(Qt.AlignCenter)
        check = QCheckBox()
        check.setChecked(checked)
        lay.addWidget(check)
        return holder

    def _source_configs(self) -> List[Dict[str, Any]]:
        configs: List[Dict[str, Any]] = []
        for row in range(self.src_cfg_table.rowCount()):
            name_item = self.src_cfg_table.item(row, 0)
            if not name_item:
                continue
            header_spin = self.src_cfg_table.cellWidget(row, 1)
            split_holder = self.src_cfg_table.cellWidget(row, 5)
            regex_holder = self.src_cfg_table.cellWidget(row, 6)
            split_check = split_holder.findChild(QCheckBox) if split_holder else None
            regex_check = regex_holder.findChild(QCheckBox) if regex_holder else None
            priority = _combo_text(self.src_cfg_table.cellWidget(row, 4), "")
            if priority == "不使用":
                priority = ""
            configs.append(
                {
                    "sheet": name_item.text(),
                    "header_row": int(header_spin.value()) if header_spin else 1,
                    "key_col": _combo_text(self.src_cfg_table.cellWidget(row, 2), "图号") or "图号",
                    "value_col": _combo_text(self.src_cfg_table.cellWidget(row, 3), "材质") or "材质",
                    "priority_col": priority,
                    "split_multiline": bool(split_check and split_check.isChecked()),
                    "regex_extract_number": bool(regex_check and regex_check.isChecked()),
                }
            )
        return configs

    def _choose_target_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择目标报表", "", "表格文件 (*.xls *.xlsx *.xlsm *.csv)"
        )
        if path:
            self._set_target_path(Path(path))

    def _set_target_path(self, path: Path) -> None:
        self._target_path = path
        self.target_path_label.setText(path.name)
        self.target_path_label.setToolTip(str(path))
        try:
            sheets = list_sheets(path)
        except Exception as exc:
            show_toast(self, f"读取目标报表失败：{friendly_exception(exc)}", 3000, "warning")
            return
        with QSignalBlocker(self.target_sheet_list):
            self.target_sheet_list.clear()
            for name in sheets:
                item = QListWidgetItem(name)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Checked)
                self.target_sheet_list.addItem(item)
        self._refresh_target_header_combos()

    def _toggle_target_sheets(self) -> None:
        items = [self.target_sheet_list.item(i) for i in range(self.target_sheet_list.count())]
        if not items:
            return
        target = Qt.Unchecked if all(it.checkState() == Qt.Checked for it in items) else Qt.Checked
        for item in items:
            item.setCheckState(target)

    def _checked_target_sheets(self) -> List[str]:
        return [
            self.target_sheet_list.item(i).text()
            for i in range(self.target_sheet_list.count())
            if self.target_sheet_list.item(i).checkState() == Qt.Checked
        ]

    def _refresh_target_header_combos(self) -> None:
        """按首个含非空表头的已勾选目标页签刷新主键列/目标列下拉框。"""
        sheets = self._checked_target_sheets()
        if self._target_path is None or not sheets:
            return
        header_row = int(self.target_header_spin.value())
        headers: List[str] = []
        for sheet_name in sheets:
            headers = _peek_headers(self._target_path, sheet_name, header_row)
            if headers:
                break
        if not headers:
            return
        key_idx = resolve_column(headers, "图号", "key")
        preferred_key = str(headers[key_idx - 1]) if key_idx else ""
        _fill_combo(self.target_key_edit, headers, preferred=preferred_key, keep_empty=False)
        _fill_combo(self.target_col_edit, headers, keep_empty=True)

    def _priority_order(self) -> List[str]:
        raw = self.priority_edit.text()
        return [part.strip() for part in raw.replace("，", ",").replace("；", ",").split(",") if part.strip()]

    def _target_configs(self) -> List[Dict[str, Any]]:
        mode = self.write_mode_combo.currentData()
        target_col = self.target_col_edit.currentText().strip()
        cfg = {
            "header_row": int(self.target_header_spin.value()),
            "key_col": self.target_key_edit.currentText().strip() or "图号",
            "anchor_col": target_col,
            "value_col": target_col if mode == WRITE_FILL_EXISTING else (target_col or self.target_new_col_edit.text().strip()),
            "write_mode": mode,
            "new_column_name": self.target_new_col_edit.text().strip() or "回填",
            "only_fill_empty": self.only_empty_check.isChecked(),
        }
        return [{**cfg, "sheet": name} for name in self._checked_target_sheets()]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls() and any(u.isLocalFile() for u in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.suffix.lower() in _TABLE_SUFFIXES:
                self._set_target_path(path)
                event.acceptProposedAction()
                return

    # ------------------------------------------------------------------
    # 执行与核对看板
    # ------------------------------------------------------------------

    def _valid_ledger_rows(self) -> List[Dict[str, Any]]:
        """读取当前图库最近一次历史总账索引中的有效行（复用只读查询仓库）。"""
        from core.query_repository import ledger_overviews

        latest = next(
            (
                row
                for row in self.ctx.db.list_ledger_imports()
                if row.get("library_id") == self.ctx.active_library_id
            ),
            None,
        )
        if latest is None:
            return []
        rows = ledger_overviews(self.ctx.db, int(latest["id"]))
        return [
            row
            for row in rows
            if str(row.get("normalized_drawing_no") or row.get("raw_drawing_no") or "").strip()
        ]

    def refresh(self) -> None:
        """刷新可用记录数：已入库图纸 +（可选）历史总账索引，切换勾选即时生效。"""
        try:
            with self.ctx.db.connect() as conn:
                drawing_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM drawings WHERE library_id=? "
                        "AND COALESCE(admission_status,'pending_review')='approved' "
                        "AND COALESCE(void_status,'valid')='valid' "
                        "AND COALESCE(review_status,'')!='rejected'",
                        (self.ctx.active_library_id,),
                    ).fetchone()[0]
                )
            ledger_count = len(self._valid_ledger_rows()) if self.include_ledger_check.isChecked() else 0
            total = drawing_count + ledger_count
            self.lib_count_label.setText(f"可用图库记录：{total} 条")
            self.lib_count_label.setToolTip(
                f"已入库图纸 {drawing_count} 条；历史总账索引 {ledger_count} 条"
                + ("（未计入）" if not self.include_ledger_check.isChecked() else "")
            )
        except Exception as exc:
            self.lib_count_label.setText(f"可用图库记录：读取失败（{friendly_exception(exc)}）")

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.refresh()

    def _start(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        if not self._target_path or not self._target_path.is_file():
            show_toast(self, "请先选择目标报表文件", 2500, "warning")
            return
        sheets = self._target_configs()
        if not sheets:
            show_toast(self, "请至少勾选一个要写入的目标页签", 2500, "warning")
            return
        mode = self.write_mode_combo.currentData()
        target_col = self.target_col_edit.currentText().strip()
        key_col = self.target_key_edit.currentText().strip() or "图号"
        if mode == WRITE_FILL_EXISTING:
            if not target_col:
                show_toast(self, "填写已有列时，请先选择或输入「目标列/定位列」", 3000, "warning")
                return
            if target_col == key_col and self.only_empty_check.isChecked():
                show_toast(
                    self,
                    "「目标列」与「主键列」相同且勾选了“仅填充空值”，将无法写入任何数据，请调整目标列或改用插入新列",
                    3500,
                    "warning",
                )
                return
        external = self.src_external_radio.isChecked()
        source_configs: List[Dict[str, Any]] = []
        if external:
            if not self._source_path or not self._source_path.is_file():
                show_toast(self, "请先选择外部源表文件", 2500, "warning")
                return
            source_configs = self._source_configs()
            if not source_configs:
                show_toast(self, "请至少勾选一个源表页签", 2500, "warning")
                return

        temp_dir = Path(self.ctx.sandbox_dir) / "CrossFillTemp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        temp_output = temp_dir / f"cross_fill_{uuid.uuid4().hex[:10]}{self._target_path.suffix.lower()}"
        params: Dict[str, Any] = {
            "source_mode": "external" if external else "library",
            "source_path": str(self._source_path) if external else "",
            "source_configs": source_configs,
            "db": self.ctx.db,
            "library_id": self.ctx.active_library_id,
            "include_ledger_index": self.include_ledger_check.isChecked(),
            "key_field": self.lib_key_combo.currentData() or "drawing_no",
            "val_field": self.lib_val_combo.currentData() or "material",
            "match_mode": self.match_combo.currentData() or MATCH_EXACT,
            "priority_order": self._priority_order(),
            "target_path": str(self._target_path),
            "output_path": str(temp_output),
            "target_sheets": sheets,
            "safety_guard": self.ctx.safety_guard,
        }
        self._temp_output = temp_output
        self._run_save_meta = {
            "target_path": self._target_path,
            "write_mode": mode,
            "new_column_name": self.target_new_col_edit.text().strip() or "回填",
        }
        self._audit = None
        self._set_running(True)
        self.status_label.setText("正在构建对照字典、写入并全量核对…")
        self.verdict_banner.setText("执行中")
        self.verdict_banner.setObjectName("BadgeBlue")
        self.verdict_banner.style().unpolish(self.verdict_banner)
        self.verdict_banner.style().polish(self.verdict_banner)
        self._worker = CrossFillWorker(params, parent=self)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _set_running(self, running: bool) -> None:
        self.run_btn.setEnabled(not running)
        self.src_choose_btn.setEnabled(not running)
        self.target_choose_btn.setEnabled(not running)
        self.target_all_btn.setEnabled(not running)
        self.lib_refresh_btn.setEnabled(not running)

    def _on_progress(self, message: str) -> None:
        self.status_label.setText(message)

    def _on_finished(self, audit: Dict[str, Any]) -> None:
        self._audit = audit
        self._set_running(False)
        passed = audit.get("verdict") == "PASS"
        writes = int(audit.get("intentional_writes") or 0)
        self.verdict_banner.setText(
            f"{'通过' if passed else '未通过'} · "
            f"已回填 {writes} 格，比对 {audit['metrics']['compared_cells']} 格 / 差异 {audit['metrics']['diff_count']}，"
            f"新增公式错误 {audit['metrics']['new_formula_errors']}，未匹配 {audit['metrics']['unmatched_rows']} 行"
        )
        self.verdict_banner.setObjectName("BadgeGreen" if passed else "BadgeRed")
        self.verdict_banner.style().unpolish(self.verdict_banner)
        self.verdict_banner.style().polish(self.verdict_banner)
        if passed and writes == 0 and (audit.get("sheet_closure") or []):
            self.status_label.setText("核对完成，但本次实际回填 0 格（请检查目标列、仅填充空值或匹配情况），可另存查看")
        else:
            self.status_label.setText("核对完成，可另存更新报表与核对报告")
        self._render_metrics(audit)
        self._render_tables(audit)
        self.save_output_btn.setEnabled(True)
        self.save_report_btn.setEnabled(True)

    def _on_failed(self, message: str) -> None:
        self._set_running(False)
        self.verdict_banner.setText(f"失败 · {friendly_error(message)}")
        self.verdict_banner.setObjectName("BadgeRed")
        self.verdict_banner.style().unpolish(self.verdict_banner)
        self.verdict_banner.style().polish(self.verdict_banner)
        self.status_label.setText("执行失败")
        show_toast(self, message, 4000, "warning")

    def _render_metrics(self, audit: Dict[str, Any]) -> None:
        metrics = audit.get("metrics", {})
        compared = int(metrics.get("compared_cells", 0))
        diffs = int(metrics.get("diff_count", 0))
        formula_errors = int(metrics.get("new_formula_errors", 0))
        entries = int(metrics.get("lookup_entries", 0))
        unmatched = int(metrics.get("unmatched_rows", 0))
        specs = (
            (f"{compared} / {diffs}", "#DC2626" if diffs > 0 else "#15803D", diffs > 0),
            (str(formula_errors), "#DC2626" if formula_errors > 0 else "#15803D", formula_errors > 0),
            (str(entries), "#D97706" if entries == 0 else "#15803D", entries == 0),
            (str(unmatched), "#D97706" if unmatched > 0 else "#15803D", unmatched > 0),
        )
        for label, (text, color, danger) in zip(self.metric_labels, specs):
            label.setText(text)
            label.setObjectName("MetricValueDanger" if danger else "MetricValue")
            label.setStyleSheet(f"font-size: 24px; font-weight: 700; color: {color};")
            label.style().unpolish(label)
            label.style().polish(label)

    def _fill_table(
        self,
        table: QTableWidget,
        rows: List[Dict[str, Any]],
        keys: Tuple[str, ...],
        *,
        tooltip_keys: Tuple[str, ...] = (),
        sheet_key: str = "sheet",
    ) -> None:
        tone_brushes = {
            "error": QBrush(QColor("#FEF2F2")),
            "warn": QBrush(QColor("#FFFBEB")),
            "skip": QBrush(QColor("#F3F4F6")),
        }
        table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            tone = str(row.get("_tone") or "")
            brush = tone_brushes.get(tone)
            row_sheet = str(row.get(sheet_key) or "")
            is_abnormal = bool(row.get("_abnormal", tone in ("error", "warn")))
            for c, key in enumerate(keys):
                value = row.get(key, "")
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                text = str(value)
                item = QTableWidgetItem(text)
                if c == 0:
                    item.setData(Qt.UserRole, {"sheet": row_sheet, "abnormal": is_abnormal})
                if key in tooltip_keys or len(text) > 16:
                    if text:
                        item.setToolTip(text)
                if brush is not None:
                    item.setBackground(brush)
                    if tone == "error" and c == len(keys) - 1:
                        item.setForeground(QBrush(QColor("#991B1B")))
                table.setItem(r, c, item)
        if len(rows) <= 300:
            table.resizeRowsToContents()

    @staticmethod
    def _classify_reason_tone(text: str) -> str:
        low = text.lower()
        if any(tok in low for tok in ("跳过", "已有", "skip", "only_fill_empty")):
            return "skip"
        if any(tok in low for tok in ("错误", "冲突", "失败", "异常", "error", "conflict", "fail")):
            return "error"
        return "warn"

    def _apply_table_filters(self) -> None:
        only_abn = self.only_abnormal_check.isChecked()
        selected_sheet = str(self.sheet_filter_combo.currentData() or "")
        for table in (self.closure_table, self.diff_table, self.issue_table, self.unmatched_table):
            for r in range(table.rowCount()):
                item = table.item(r, 0)
                meta = item.data(Qt.UserRole) if item is not None else None
                if not isinstance(meta, dict):
                    table.setRowHidden(r, False)
                    continue
                row_sheet = str(meta.get("sheet") or "")
                row_abn = bool(meta.get("abnormal"))
                hide = (only_abn and not row_abn) or (
                    bool(selected_sheet) and row_sheet != selected_sheet
                )
                table.setRowHidden(r, hide)
        self._update_filter_count_label()

    def _update_filter_count_label(self) -> None:
        current_widget = self.detail_tabs.currentWidget() if hasattr(self, "detail_tabs") else None
        if not isinstance(current_widget, QTableWidget):
            self.filter_count_label.setText("")
            return
        total = current_widget.rowCount()
        visible = sum(1 for r in range(total) if not current_widget.isRowHidden(r))
        self.filter_count_label.setText(f"当前页签显示 {visible} / {total} 条")

    def _render_tables(self, audit: Dict[str, Any]) -> None:
        sheets_seen: List[str] = []

        def _track_sheet(val: Any) -> str:
            s = str(val or "").strip()
            if s and s not in sheets_seen:
                sheets_seen.append(s)
            return s

        closure_rows: List[Dict[str, Any]] = []
        for row in audit.get("sheet_closure") or []:
            ok = bool(row.get("ok"))
            item = dict(row)
            _track_sheet(item.get("sheet"))
            item["processed"] = "是" if row.get("processed") else "否"
            item["ok"] = "通过" if ok else "异常"
            item["_tone"] = "" if ok else "error"
            item["_abnormal"] = not ok
            closure_rows.append(item)
        self._fill_table(
            self.closure_table,
            closure_rows,
            ("sheet", "old_rows", "new_rows", "old_cols", "new_cols", "processed", "ok"),
        )

        diff_rows: List[Dict[str, Any]] = []
        for row in audit.get("data_diffs") or []:
            item = dict(row)
            _track_sheet(item.get("sheet"))
            item["_tone"] = "error"
            item["_abnormal"] = True
            diff_rows.append(item)
        self._fill_table(
            self.diff_table,
            diff_rows,
            ("sheet", "row", "col", "old", "new"),
            tooltip_keys=("old", "new"),
        )

        resolved_map = {
            "priority": "按优先级采纳",
            "first_seen": "保留首见值",
        }
        issues: List[Dict[str, Any]] = []
        for item in audit.get("conflicts") or []:
            raw_res = str(item.get("resolved_by", ""))
            issues.append(
                {
                    "kind": "重复冲突",
                    "key": item.get("key", ""),
                    "source": resolved_map.get(raw_res, friendly_error(raw_res)),
                    "detail": f"候选 {len(item.get('candidates') or [])} 项，最终采用 {item.get('winner', '')}",
                    "_sheet": "",
                    "_tone": "error",
                    "_abnormal": True,
                }
            )
        for item in audit.get("anomalies") or []:
            sh = _track_sheet(item.get("sheet") or item.get("source"))
            detail_parts = []
            for k, v in item.items():
                if k in {"type", "sheet", "source"} or v in (None, ""):
                    continue
                detail_parts.append(f"{k}: {friendly_error(str(v))}")
            raw_type = str(item.get("type", ""))
            type_cn = "源表取值为空" if raw_type == "source_empty_value" else friendly_error(raw_type)
            issues.append(
                {
                    "kind": "拆分/源表异常",
                    "key": type_cn,
                    "source": sh,
                    "detail": "；".join(detail_parts) if detail_parts else "源表数据存在异常",
                    "_sheet": sh,
                    "_tone": "error",
                    "_abnormal": True,
                }
            )
        for item in audit.get("header_errors") or []:
            sh = _track_sheet(item.get("sheet"))
            missing = item.get("missing", "")
            issues.append(
                {
                    "kind": "表头保护跳过",
                    "key": missing,
                    "source": sh,
                    "detail": f"工作表缺少预期表头：{missing}" if missing else "表头结构与规则不符，已跳过",
                    "_sheet": sh,
                    "_tone": "skip",
                    "_abnormal": True,
                }
            )
        self._fill_table(
            self.issue_table,
            issues,
            ("kind", "key", "source", "detail"),
            tooltip_keys=("key", "source", "detail"),
            sheet_key="_sheet",
        )

        unmatched_rows: List[Dict[str, Any]] = []
        for item in audit.get("unmatched") or []:
            row_copy = dict(item)
            _track_sheet(row_copy.get("sheet"))
            reason_cn = friendly_error(str(item.get("reason", "")))
            detail_cn = friendly_error(str(item.get("detail", "")))
            row_copy["reason"] = reason_cn
            row_copy["detail"] = detail_cn
            row_copy["_tone"] = self._classify_reason_tone(f"{reason_cn} {detail_cn}")
            row_copy["_abnormal"] = True
            unmatched_rows.append(row_copy)
        self._fill_table(
            self.unmatched_table,
            unmatched_rows,
            ("sheet", "row", "key", "reason", "detail"),
            tooltip_keys=("key", "reason", "detail"),
        )

        prev_sheet = str(self.sheet_filter_combo.currentData() or "")
        with QSignalBlocker(self.sheet_filter_combo):
            self.sheet_filter_combo.clear()
            self.sheet_filter_combo.addItem("全部页签", "")
            for sh in sheets_seen:
                self.sheet_filter_combo.addItem(sh, sh)
            idx = self.sheet_filter_combo.findData(prev_sheet)
            self.sheet_filter_combo.setCurrentIndex(idx if idx >= 0 else 0)

        metrics = audit.get("metrics") or {}
        has_abnormal = bool(
            int(metrics.get("diff_count", 0)) > 0
            or int(metrics.get("new_formula_errors", 0)) > 0
            or int(metrics.get("unmatched_rows", 0)) > 0
            or any(r.get("_abnormal") for r in closure_rows)
            or issues
        )
        with QSignalBlocker(self.only_abnormal_check):
            self.only_abnormal_check.setChecked(has_abnormal)
        self._apply_table_filters()

    def _suggested_output_path(self) -> str:
        if self._temp_output is None:
            return ""
        meta = self._run_save_meta or {}
        base_target = meta.get("target_path") or self._target_path
        if isinstance(base_target, Path):
            mode = str(meta.get("write_mode") or self.write_mode_combo.currentData() or WRITE_INSERT_RIGHT)
            new_col = str(meta.get("new_column_name") or self.target_new_col_edit.text().strip() or "回填")
            name = _default_output_filename(base_target, mode, new_col)
            return str(base_target.parent / name)
        return self._temp_output.stem + self._temp_output.suffix

    def _save_output(self) -> None:
        if not self._audit or not self._temp_output or not self._temp_output.is_file():
            show_toast(self, "暂无可另存的更新报表", 2500, "warning")
            return
        suffix = self._temp_output.suffix
        path, _ = QFileDialog.getSaveFileName(
            self, "另存更新后的报表", self._suggested_output_path(), f"表格文件 (*{suffix})"
        )
        if not path:
            return
        try:
            target = Path(path).expanduser().resolve()
            self.ctx.safety_guard.assert_writable(target, operation="cross_fill_save_output")
            target.parent.mkdir(parents=True, exist_ok=True)
            _make_writable(target)
            shutil.copyfile(self._temp_output, target)
            _make_writable(target)
            show_toast(self, f"已另存：{target.name}", 2200, "success")
        except Exception as exc:
            show_toast(self, f"另存失败：{friendly_exception(exc)}", 3500, "warning")

    def _save_report(self) -> None:
        if not self._audit:
            show_toast(self, "请先执行一次核对", 2500, "warning")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "另存完整核对报告", "数据回填核对报告.xlsx", "Excel 文件 (*.xlsx)"
        )
        if not path:
            return
        try:
            export_audit_excel(self._audit, save_path=path, safety_guard=self.ctx.safety_guard)
            show_toast(self, f"核对报告已保存：{Path(path).name}", 2200, "success")
        except Exception as exc:
            show_toast(self, f"报告导出失败：{friendly_exception(exc)}", 3500, "warning")

    def prepare_close(self) -> None:
        """窗口关闭钩子：正在执行时提示调用方阻断关闭。"""
        return
