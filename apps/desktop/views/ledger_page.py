"""当前总账关联与查询。导入仅读取；显式编辑通过事务服务同步 Excel。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import QEventLoop, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import friendly_error, friendly_exception
from apps.desktop.views.file_actions import open_or_locate_local_file
from apps.desktop.views.workers import LedgerImportWorker

_ROLE_LABELS = {
    "cad": "CAD",
    "pdf": "PDF",
    "countersign": "会签",
}


class StatFilterCard(QPushButton):
    """可点击的统计指标卡片（点击后切换筛选或页签）。"""

    def __init__(self, title: str, accent_color: str = "#1D4ED8", parent=None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setCheckable(True)
        self.setMinimumHeight(64)
        self.setObjectName("StatFilterCard")
        self._accent = accent_color

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(2)

        self.title_lbl = QLabel(title)
        self.title_lbl.setStyleSheet("color: #64748B; font-size: 11px; border: none; background: transparent;")
        self.title_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        self.val_lbl = QLabel("0")
        self.val_lbl.setStyleSheet(
            f"color: {accent_color}; font-size: 20px; font-weight: 700; border: none; background: transparent;"
        )
        self.val_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        lay.addWidget(self.title_lbl)
        lay.addWidget(self.val_lbl)
        self._apply_style(False)

    def set_value(self, value: int) -> None:
        self.val_lbl.setText(str(int(value)))

    def set_active(self, active: bool) -> None:
        self.setChecked(active)
        self._apply_style(active)

    def _apply_style(self, active: bool) -> None:
        if active:
            self.setStyleSheet(
                f"QPushButton#StatFilterCard {{ background-color: #EFF6FF; border: 2px solid {self._accent}; border-radius: 8px; text-align: left; }}"
            )
        else:
            self.setStyleSheet(
                "QPushButton#StatFilterCard { background-color: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 8px; text-align: left; }"
                "QPushButton#StatFilterCard:hover { border-color: #94A3B8; background-color: #F8FAFC; }"
            )


class LedgerPage(QWidget):
    """当前总账查询与原始图库只读关联工作台页面。"""

    import_finished = Signal(object)

    def __init__(
        self,
        ctx: AppContext,
        on_data_changed: Optional[Callable[[], None]] = None,
        parent=None,
        *,
        file_opener: Optional[Callable[[Path], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.on_data_changed = on_data_changed
        self.file_opener = file_opener
        self._current_import_id: Optional[int] = None
        self._active_stat_key: str = "total"
        self._records_cache: List[Dict[str, Any]] = []
        self._unlinked_cache: List[Dict[str, Any]] = []
        self._selected_record_detail: Optional[Dict[str, Any]] = None
        self._thumb_cache: Dict[str, QIcon] = {}
        self._worker: Optional[LedgerImportWorker] = None
        self._is_importing: bool = False
        self._build_ui()
        self.load_latest_import()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)

        # 顶部标题与只读提示
        head = QHBoxLayout()
        t_box = QVBoxLayout()
        title = QLabel("当前总账与图库关联")
        title.setObjectName("PageTitle")
        sub = QLabel(
            "导入和查询只读取原资料；点击编辑并保存后同步 Excel 业务字段。截面图片保持原值。"
        )
        sub.setObjectName("MutedText")
        t_box.addWidget(title)
        t_box.addWidget(sub)
        head.addLayout(t_box, 1)

        refresh_btn = QPushButton("刷新数据")
        refresh_btn.clicked.connect(self.refresh)
        head.addWidget(refresh_btn)
        root.addLayout(head)

        # 来源选择与只读导入卡片
        src_card = QFrame()
        src_card.setObjectName("Card")
        src_lay = QVBoxLayout(src_card)
        src_lay.setContentsMargins(14, 10, 14, 10)
        src_lay.setSpacing(6)

        row_inputs = QHBoxLayout()
        row_inputs.setSpacing(8)
        row_inputs.addWidget(QLabel("总账 Excel:"))
        self.excel_path_edit = QLineEdit()
        self.excel_path_edit.setPlaceholderText("选择只读当前总账 .xls / .xlsx 文件...")
        btn_excel = QPushButton("浏览 Excel...")
        btn_excel.clicked.connect(self._browse_excel)

        row_inputs.addWidget(self.excel_path_edit, 2)
        row_inputs.addWidget(btn_excel)

        row_inputs.addWidget(QLabel("原始图库目录:"))
        self.folder_path_edit = QLineEdit()
        self.folder_path_edit.setPlaceholderText("选择原始图纸文件夹（仅读取关联，不改动原文件）...")
        btn_folder = QPushButton("浏览目录...")
        btn_folder.clicked.connect(self._browse_folder)

        self.import_btn = QPushButton("只读导入并关联")
        self.import_btn.setToolTip("只读解析 Excel 并建立关联索引；不修改原始图纸与 Excel 文件。重复导入命中缓存时不会重复写库。")
        self.import_btn.setObjectName("PrimaryButton")
        self.import_btn.clicked.connect(self.start_import)

        row_inputs.addWidget(self.folder_path_edit, 2)
        row_inputs.addWidget(btn_folder)
        row_inputs.addWidget(self.import_btn)
        src_lay.addLayout(row_inputs)

        row_prog = QHBoxLayout()
        self.status_banner = QLabel("尚未导入当前总账；请选择总账 Excel 与原始图纸文件夹后点击「只读导入并关联」。")
        self.status_banner.setObjectName("MutedText")
        self.import_progress = QProgressBar()
        self.import_progress.setFixedWidth(180)
        self.import_progress.setRange(0, 100)
        self.import_progress.setValue(0)
        self.import_progress.setVisible(False)
        row_prog.addWidget(self.status_banner, 1)
        row_prog.addWidget(self.import_progress)
        src_lay.addLayout(row_prog)
        root.addWidget(src_card)

        # 7 项可点击统计筛选卡片
        stats_row = QHBoxLayout()
        stats_row.setSpacing(8)
        self.stat_cards: Dict[str, StatFilterCard] = {}
        card_defs = [
            ("total", "Excel 总记录数", "#1D4ED8"),
            ("matched", "已匹配", "#15803D"),
            ("unmatched", "未找到对应图纸", "#B91C1C"),
            ("manual_confirm", "待人工确认", "#B45309"),
            ("duplicate_no", "重复编号", "#C2410C"),
            ("material_conflict", "材质冲突", "#DC2626"),
            ("unlinked_files", "未关联总账文件", "#475569"),
        ]
        for key, label, color in card_defs:
            card = StatFilterCard(label, accent_color=color)
            card.clicked.connect(lambda _c=False, k=key: self._on_stat_card_clicked(k))
            self.stat_cards[key] = card
            stats_row.addWidget(card, 1)
        self.stat_cards["total"].set_active(True)
        root.addLayout(stats_row)

        # 多条件搜索筛选栏
        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.drawing_no_search = QLineEdit()
        self.drawing_no_search.setPlaceholderText("图号搜索 (如 JA-DT1910-01 / DJ2137)...")
        self.drawing_no_search.textChanged.connect(self.refresh_records_table)

        self.title_search = QLineEdit()
        self.title_search.setPlaceholderText("图纸名称 / 型材类型 / 项目号搜索...")
        self.title_search.textChanged.connect(self.refresh_records_table)

        self.material_filter = QComboBox()
        self.material_filter.setMinimumWidth(130)
        self.material_filter.addItem("全部材质", "all")
        self.material_filter.currentIndexChanged.connect(self.refresh_records_table)

        self.status_filter = QComboBox()
        self.status_filter.setMinimumWidth(145)
        self.status_filter.addItem("全部匹配状态", "all")
        self.status_filter.addItem("已匹配", "已匹配")
        self.status_filter.addItem("待人工确认", "待人工确认")
        self.status_filter.addItem("未找到对应图纸", "未找到对应图纸")
        self.status_filter.addItem("重复编号", "重复编号")
        self.status_filter.addItem("材质冲突", "材质冲突")
        self.status_filter.currentIndexChanged.connect(self._on_status_combo_changed)

        reset_btn = QPushButton("重置筛选")
        reset_btn.clicked.connect(self.reset_filters)

        filter_row.addWidget(self.drawing_no_search, 2)
        filter_row.addWidget(self.title_search, 2)
        filter_row.addWidget(self.material_filter, 1)
        filter_row.addWidget(self.status_filter, 1)
        filter_row.addWidget(reset_btn)
        root.addLayout(filter_row)

        # 主体页签：Tab 0 总账列表+详情 | Tab 1 未关联文件 | Tab 2 嵌图锚点异常
        self.view_tabs = QTabWidget()

        # --- Tab 0: 列表 + 详情分栏 ---
        ledger_tab = QWidget()
        lt_lay = QVBoxLayout(ledger_tab)
        lt_lay.setContentsMargins(4, 6, 4, 4)

        splitter = QSplitter(Qt.Horizontal)

        left_wrap = QWidget()
        lw_lay = QVBoxLayout(left_wrap)
        lw_lay.setContentsMargins(0, 0, 4, 0)
        lw_lay.setSpacing(6)

        self.list_count_lbl = QLabel("当前显示 0 条记录")
        self.list_count_lbl.setObjectName("MutedText")
        lw_lay.addWidget(self.list_count_lbl)

        self.ledger_table = QTableWidget(0, 7)
        self.ledger_table.setHorizontalHeaderLabels(
            ["图号", "图纸名称", "材质", "截面图缩略图", "已关联文件类型", "文件数量", "匹配状态"]
        )
        self.ledger_table.setIconSize(QSize(68, 42))
        self.ledger_table.verticalHeader().setDefaultSectionSize(50)
        self.ledger_table.verticalHeader().setVisible(False)
        self.ledger_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.ledger_table.setSelectionMode(QTableWidget.SingleSelection)
        self.ledger_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.ledger_table.horizontalHeader().setSectionResizeMode(6, QHeaderView.Stretch)
        self.ledger_table.setColumnWidth(0, 128)
        self.ledger_table.setColumnWidth(1, 108)
        self.ledger_table.setColumnWidth(2, 78)
        self.ledger_table.setColumnWidth(3, 88)
        self.ledger_table.setColumnWidth(4, 110)
        self.ledger_table.setColumnWidth(5, 68)
        self.ledger_table.itemSelectionChanged.connect(self._on_ledger_row_selected)
        lw_lay.addWidget(self.ledger_table, 1)
        splitter.addWidget(left_wrap)

        # 右侧详情滚动区
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        detail_container = QWidget()
        d_lay = QVBoxLayout(detail_container)
        d_lay.setContentsMargins(6, 0, 2, 0)
        d_lay.setSpacing(10)

        # 详情头卡
        info_card = QFrame()
        info_card.setObjectName("Card")
        ic_lay = QVBoxLayout(info_card)
        ic_lay.setContentsMargins(14, 12, 14, 12)
        ic_lay.setSpacing(6)
        self.detail_title_lbl = QLabel("请在左侧选择一条总账记录查看详情")
        self.detail_title_lbl.setObjectName("SectionTitle")
        self.detail_loc_lbl = QLabel("工作表: -  |  Excel 原始行号: -")
        self.detail_loc_lbl.setObjectName("MutedText")
        self.detail_alert_lbl = QLabel("")
        self.detail_alert_lbl.setWordWrap(True)
        self.detail_alert_lbl.setVisible(False)
        ic_lay.addWidget(self.detail_title_lbl)
        ic_lay.addWidget(self.detail_loc_lbl)
        ic_lay.addWidget(self.detail_alert_lbl)
        d_lay.addWidget(info_card)

        # 重复编号人工确认卡（仅重号时显示）
        self.dup_confirm_card = QFrame()
        self.dup_confirm_card.setObjectName("Card")
        self.dup_confirm_card.setVisible(False)
        dc_lay = QVBoxLayout(self.dup_confirm_card)
        dc_lay.setContentsMargins(14, 10, 14, 10)
        dc_lay.setSpacing(6)
        dc_title = QLabel("重复编号人工确认")
        dc_title.setObjectName("SectionTitle")
        self.dup_siblings_lbl = QLabel("")
        self.dup_siblings_lbl.setWordWrap(True)
        self.dup_siblings_lbl.setObjectName("MutedText")
        self.confirm_dup_btn = QPushButton("确认此行关联归属 (仅更新 SQLite 索引)")
        self.confirm_dup_btn.setToolTip("确认这一行的关联归属，只更新本地 SQLite 索引，不改动 Excel 与图纸文件。")
        self.confirm_dup_btn.setObjectName("PrimaryButton")
        self.confirm_dup_btn.clicked.connect(self.confirm_selected_duplicate_record)
        dc_lay.addWidget(dc_title)
        dc_lay.addWidget(self.dup_siblings_lbl)
        dc_lay.addWidget(self.confirm_dup_btn)
        d_lay.addWidget(self.dup_confirm_card)

        # 截面图片高清预览卡
        img_card = QFrame()
        img_card.setObjectName("Card")
        im_lay = QVBoxLayout(img_card)
        im_lay.setContentsMargins(14, 10, 14, 10)
        im_lay.setSpacing(6)
        im_head = QHBoxLayout()
        im_title = QLabel("Excel 原始截面图片预览")
        im_title.setObjectName("SectionTitle")
        self.detail_open_img_btn = QPushButton("查看高清原图")
        self.detail_open_img_btn.setEnabled(False)
        self.detail_open_img_btn.clicked.connect(self.open_selected_section_image)
        im_head.addWidget(im_title)
        im_head.addStretch()
        im_head.addWidget(self.detail_open_img_btn)
        im_lay.addLayout(im_head)

        self.detail_image_lbl = QLabel("暂无截面图片")
        self.detail_image_lbl.setAlignment(Qt.AlignCenter)
        self.detail_image_lbl.setMinimumHeight(180)
        self.detail_image_lbl.setStyleSheet(
            "background-color: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 6px; color: #64748B;"
        )
        self.detail_image_note_lbl = QLabel("")
        self.detail_image_note_lbl.setObjectName("MutedText")
        im_lay.addWidget(self.detail_image_lbl)
        im_lay.addWidget(self.detail_image_note_lbl)
        d_lay.addWidget(img_card)

        # 已关联原文件卡
        links_card = QFrame()
        links_card.setObjectName("Card")
        lk_lay = QVBoxLayout(links_card)
        lk_lay.setContentsMargins(14, 10, 14, 10)
        lk_lay.setSpacing(6)
        lk_title = QLabel("已关联图库原始文件 (CAD / PDF / 会签)")
        lk_title.setObjectName("SectionTitle")
        lk_lay.addWidget(lk_title)

        self.links_table = QTableWidget(0, 5)
        self.links_table.setHorizontalHeaderLabels(["类别", "原文件名", "材质与比对", "原文件完整路径", "操作"])
        self.links_table.verticalHeader().setVisible(False)
        self.links_table.verticalHeader().setDefaultSectionSize(36)
        self.links_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.links_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.links_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.links_table.setColumnWidth(0, 76)
        self.links_table.setColumnWidth(1, 150)
        self.links_table.setColumnWidth(2, 130)
        self.links_table.setColumnWidth(4, 132)
        self.links_table.setMinimumHeight(140)
        lk_lay.addWidget(self.links_table)
        d_lay.addWidget(links_card)

        # Excel 原始业务字段卡（只读）
        fields_card = QFrame()
        fields_card.setObjectName("Card")
        fd_lay = QVBoxLayout(fields_card)
        fd_lay.setContentsMargins(14, 10, 14, 10)
        fd_lay.setSpacing(6)
        fd_title = QLabel("Excel 业务字段（通过编辑按钮修改）")
        fd_title.setObjectName("SectionTitle")
        fd_lay.addWidget(fd_title)
        self.edit_information_btn=QPushButton("编辑业务字段并同步 Excel")
        self.edit_information_btn.setToolTip("编辑图号、材质等业务字段并同步回 Excel；执行前需逐项核对差异。")
        self.edit_information_btn.clicked.connect(self._edit_information)
        fd_lay.addWidget(self.edit_information_btn)

        self.raw_fields_table = QTableWidget(0, 2)
        self.raw_fields_table.setHorizontalHeaderLabels(["字段名", "原始值"])
        self.raw_fields_table.verticalHeader().setVisible(False)
        self.raw_fields_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.raw_fields_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.raw_fields_table.setColumnWidth(0, 150)
        self.raw_fields_table.setMinimumHeight(210)
        fd_lay.addWidget(self.raw_fields_table)
        d_lay.addWidget(fields_card)
        d_lay.addStretch()

        scroll.setWidget(detail_container)
        splitter.addWidget(scroll)
        splitter.setSizes([640, 440])
        lt_lay.addWidget(splitter, 1)
        self.view_tabs.addTab(ledger_tab, "当前总账关联清单")

        # --- Tab 1: 图库中未关联总账的文件 ---
        unlinked_tab = QWidget()
        ul_lay = QVBoxLayout(unlinked_tab)
        ul_lay.setContentsMargins(6, 8, 6, 6)
        ul_lay.setSpacing(8)

        ul_bar = QHBoxLayout()
        self.unlinked_search_edit = QLineEdit()
        self.unlinked_search_edit.setPlaceholderText("按文件名、解析图号或原因搜索未关联总账的图库文件...")
        self.unlinked_search_edit.textChanged.connect(self.refresh_unlinked_table)
        self.unlinked_summary_lbl = QLabel("共 0 个未关联文件")
        self.unlinked_summary_lbl.setObjectName("MutedText")
        ul_bar.addWidget(self.unlinked_search_edit, 2)
        ul_bar.addWidget(self.unlinked_summary_lbl)
        ul_lay.addLayout(ul_bar)

        self.unlinked_table = QTableWidget(0, 7)
        self.unlinked_table.setHorizontalHeaderLabels(
            ["原文件名", "类型", "解析图号", "提取材质", "未关联原因", "原文件完整路径", "操作"]
        )
        self.unlinked_table.verticalHeader().setVisible(False)
        self.unlinked_table.verticalHeader().setDefaultSectionSize(36)
        self.unlinked_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.unlinked_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.unlinked_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.unlinked_table.setColumnWidth(0, 180)
        self.unlinked_table.setColumnWidth(1, 64)
        self.unlinked_table.setColumnWidth(2, 140)
        self.unlinked_table.setColumnWidth(3, 92)
        self.unlinked_table.setColumnWidth(4, 210)
        self.unlinked_table.setColumnWidth(6, 132)
        ul_lay.addWidget(self.unlinked_table, 1)
        self.view_tabs.addTab(unlinked_tab, "图库中未关联总账的文件 (0)")

        # --- Tab 2: 截面嵌图锚点异常明细 ---
        img_issue_tab = QWidget()
        ii_lay = QVBoxLayout(img_issue_tab)
        ii_lay.setContentsMargins(6, 8, 6, 6)
        ii_lay.setSpacing(8)
        self.img_issue_lbl = QLabel("以下列示跨多行、无锚点或同格碰撞而未盲目猜测绑定的 Excel 图片（确保绝不错配图号）：")
        self.img_issue_lbl.setObjectName("MutedText")
        ii_lay.addWidget(self.img_issue_lbl)

        self.unmatched_images_table = QTableWidget(0, 7)
        self.unmatched_images_table.setHorizontalHeaderLabels(
            ["工作表", "嵌图机制", "对象/ID", "锚点行", "位置范围", "状态", "说明"]
        )
        self.unmatched_images_table.verticalHeader().setVisible(False)
        self.unmatched_images_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.unmatched_images_table.horizontalHeader().setSectionResizeMode(6, QHeaderView.Stretch)
        ii_lay.addWidget(self.unmatched_images_table, 1)
        self.view_tabs.addTab(img_issue_tab, "嵌图锚点异常明细 (0)")

        root.addWidget(self.view_tabs, 1)

    # ------------------------------------------------------------------
    # 文件浏览与后台只读导入
    # ------------------------------------------------------------------

    def _browse_excel(self) -> None:
        start = self.excel_path_edit.text().strip() or str(self.ctx.project_root)
        fp, _ = QFileDialog.getOpenFileName(
            self, "选择只读当前总账 Excel", start, "Excel 文件 (*.xls *.xlsx *.xlsm)"
        )
        if fp:
            self.excel_path_edit.setText(fp)

    def _browse_folder(self) -> None:
        start = self.folder_path_edit.text().strip() or str(self.ctx.project_root)
        d = QFileDialog.getExistingDirectory(self, "选择原始图库文件夹", start)
        if d:
            self.folder_path_edit.setText(d)

    def start_import(self) -> None:
        if self._is_importing:
            return
        excel_path = self.excel_path_edit.text().strip()
        folder_path = self.folder_path_edit.text().strip()
        if not excel_path or not Path(excel_path).is_file():
            QMessageBox.warning(self, "参数不完整", "请选择有效的 Excel 当前总账文件 (.xls/.xlsx)。")
            return
        if not folder_path or not Path(folder_path).is_dir():
            QMessageBox.warning(self, "参数不完整", "请选择有效的原始图库文件夹。")
            return

        self._is_importing = True
        self.import_btn.setEnabled(False)
        self.import_progress.setVisible(True)
        self.import_progress.setValue(5)
        self.status_banner.setText("正在后台只读读取 Excel 与关联图库文件（原文件绝不修改）...")

        assets_dir = str((self.ctx.sandbox_dir / "ledger_assets").resolve())
        worker = LedgerImportWorker(
            db=self.ctx.db,
            excel_path=excel_path,
            drawing_dir=folder_path,
            assets_dir=assets_dir,
            library_id=self.ctx.active_library_id,
            safety_guard=self.ctx.safety_guard,
            inspect_material=True,
            parent=self,
        )
        self._worker = worker
        worker.progressed.connect(self._on_import_progress)
        worker.completed.connect(self._on_import_completed)
        worker.failed.connect(self._on_import_failed)
        worker.finished.connect(self._on_worker_finished)
        worker.start()

    def run_import_blocking(self, excel_path: str | Path, drawing_dir: str | Path) -> Dict[str, Any]:
        """供自动化验证调用：通过真实 GUI 按钮信号流程启动后台导入并等待完成事件。"""
        self.excel_path_edit.setText(str(excel_path))
        self.folder_path_edit.setText(str(drawing_dir))
        loop = QEventLoop(self)
        holder: Dict[str, Any] = {}

        def _done(res: Any) -> None:
            holder["result"] = res
            loop.quit()

        self.import_finished.connect(_done)
        try:
            self.start_import()
            if self._is_importing:
                loop.exec()
        finally:
            self.import_finished.disconnect(_done)
        return holder.get("result") or {}

    def wait_for_background(self, timeout_ms: int = 10000) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(timeout_ms)

    def _on_import_progress(self, pct: int, msg: str) -> None:
        self.import_progress.setValue(max(0, min(100, pct)))
        self.status_banner.setText(msg)

    def _on_import_completed(self, result: Dict[str, Any]) -> None:
        self._is_importing = False
        self.import_btn.setEnabled(True)
        self.import_progress.setValue(100)
        self.import_progress.setVisible(False)
        self._current_import_id = int(result["import_id"])
        self._thumb_cache.clear()
        self.refresh()
        from apps.desktop.html_catalog_sync import schedule_html_catalog_publish
        schedule_html_catalog_publish(self.ctx)
        if self.on_data_changed:
            self.on_data_changed()
        self.import_finished.emit(result)

    def _on_import_failed(self, err: str) -> None:
        self._is_importing = False
        self.import_btn.setEnabled(True)
        self.import_progress.setVisible(False)
        self.status_banner.setText(f"⚠ 导入关联失败: {err}")
        QMessageBox.critical(self, "只读导入失败", err)
        self.import_finished.emit({"error": err})

    def _on_worker_finished(self) -> None:
        if self._worker is not None:
            self._worker.deleteLater()
            self._worker = None

    # ------------------------------------------------------------------
    # 数据加载、7 项统计筛选与表格渲染
    # ------------------------------------------------------------------

    def load_latest_import(self) -> None:
        latest = self.ctx.db.get_current_ledger_import(
            self.ctx.active_library_id, self.ctx.official_library_dir)
        if latest:
            self._current_import_id = int(latest["id"])
            self.excel_path_edit.setText(str(latest.get("workbook_path") or ""))
            self.folder_path_edit.setText(str(latest.get("drawing_dir_path") or ""))
        else:
            self._current_import_id = None
        self.refresh()

    def refresh(self) -> None:
        if self._current_import_id is None:
            latest = self.ctx.db.get_current_ledger_import(
                self.ctx.active_library_id, self.ctx.official_library_dir)
            if latest:
                self._current_import_id = int(latest["id"])

        if self._current_import_id is None:
            for c in self.stat_cards.values():
                c.set_value(0)
            self.ledger_table.setRowCount(0)
            self.unlinked_table.setRowCount(0)
            self.unmatched_images_table.setRowCount(0)
            self.view_tabs.setTabText(1, "图库中未关联总账的文件 (0)")
            self.view_tabs.setTabText(2, "嵌图锚点异常明细 (0)")
            return

        stats = self.ctx.db.get_ledger_stats(self._current_import_id)
        if not stats or int(stats.get("id") or 0) == 0:
            return

        self.stat_cards["total"].set_value(int(stats["total_records"]))
        self.stat_cards["matched"].set_value(int(stats["matched_records"]))
        self.stat_cards["unmatched"].set_value(int(stats["unmatched_records"]))
        self.stat_cards["manual_confirm"].set_value(int(stats["manual_confirm_records"]))
        self.stat_cards["duplicate_no"].set_value(int(stats["duplicate_no_records"]))
        self.stat_cards["material_conflict"].set_value(int(stats["material_conflict_records"]))
        self.stat_cards["unlinked_files"].set_value(int(stats["unlinked_files_count"]))

        self.view_tabs.setTabText(1, f"图库中未关联总账的文件 ({stats['unlinked_files_count']})")
        self.view_tabs.setTabText(2, f"嵌图锚点异常明细 ({stats['ambiguous_images_count']})")

        sha_short = str(stats.get("workbook_sha256") or "")[:12]
        upd = str(stats.get("updated_at") or "")[:19]
        amb_cnt = int(stats.get("ambiguous_images_count") or 0)
        amb_hint = f" | ⚠ 发现 {amb_cnt} 张未明确锚点图片（已列入异常明细，未猜测绑定）" if amb_cnt else " | 全部截面图已按单元格精确锚定"
        self.status_banner.setText(
            f"✔ 已加载只读总账：共 {stats['total_records']} 条，已提取截面图 {stats['images_extracted_count']} 张，"
            f"SHA-256={sha_short}... ({upd}){amb_hint}"
        )

        # 更新材质下拉选项（保留当前选中）
        prev_mat = self.material_filter.currentData() or "all"
        mats = self.ctx.db.list_ledger_materials(self._current_import_id)
        self.material_filter.blockSignals(True)
        self.material_filter.clear()
        self.material_filter.addItem("全部材质", "all")
        for m in mats:
            self.material_filter.addItem(m, m)
        idx_m = self.material_filter.findData(prev_mat)
        self.material_filter.setCurrentIndex(idx_m if idx_m >= 0 else 0)
        self.material_filter.blockSignals(False)

        self.refresh_records_table()
        self.refresh_unlinked_table()
        self.refresh_unmatched_images_table()

    def _on_stat_card_clicked(self, key: str) -> None:
        self._active_stat_key = key
        for k, card in self.stat_cards.items():
            card.set_active(k == key)

        if key == "unlinked_files":
            self.view_tabs.setCurrentIndex(1)
            self.refresh_unlinked_table()
            return

        self.view_tabs.setCurrentIndex(0)
        filter_map = {
            "total": "all",
            "matched": "已匹配",
            "unmatched": "未找到对应图纸",
            "manual_confirm": "待人工确认",
            "duplicate_no": "重复编号",
            "material_conflict": "材质冲突",
        }
        target_status = filter_map.get(key, "all")
        self.status_filter.blockSignals(True)
        idx = self.status_filter.findData(target_status)
        if idx >= 0:
            self.status_filter.setCurrentIndex(idx)
        self.status_filter.blockSignals(False)
        self.refresh_records_table()

    def _on_status_combo_changed(self) -> None:
        st = str(self.status_filter.currentData() or "all")
        rev_map = {
            "all": "total",
            "已匹配": "matched",
            "未找到对应图纸": "unmatched",
            "待人工确认": "manual_confirm",
            "重复编号": "duplicate_no",
            "材质冲突": "material_conflict",
        }
        target_card = rev_map.get(st, "total")
        self._active_stat_key = target_card
        for k, card in self.stat_cards.items():
            card.set_active(k == target_card)
        self.refresh_records_table()

    def reset_filters(self) -> None:
        self.drawing_no_search.blockSignals(True)
        self.title_search.blockSignals(True)
        self.material_filter.blockSignals(True)
        self.status_filter.blockSignals(True)
        self.drawing_no_search.clear()
        self.title_search.clear()
        self.material_filter.setCurrentIndex(0)
        self.status_filter.setCurrentIndex(0)
        self.drawing_no_search.blockSignals(False)
        self.title_search.blockSignals(False)
        self.material_filter.blockSignals(False)
        self.status_filter.blockSignals(False)
        self._on_stat_card_clicked("total")

    def _get_thumbnail_icon(self, image_path: str) -> Optional[QIcon]:
        p_str = (image_path or "").strip()
        if not p_str:
            return None
        if p_str in self._thumb_cache:
            return self._thumb_cache[p_str]
        p = Path(p_str)
        if not p.is_file():
            return None
        pix = QPixmap(str(p))
        if pix.isNull():
            return None
        canvas = QPixmap(64, 40)
        canvas.fill(QColor("#FFFFFF"))
        scaled = pix.scaled(62, 38, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        painter = QPainter(canvas)
        x = (64 - scaled.width()) // 2
        y = (40 - scaled.height()) // 2
        painter.drawPixmap(x, y, scaled)
        painter.end()
        icon = QIcon(canvas)
        self._thumb_cache[p_str] = icon
        return icon

    @staticmethod
    def _format_row_status_badge(row: Dict[str, Any]) -> tuple[str, str]:
        base = str(row.get("match_status") or "未找到对应图纸")
        tags = [base]
        if row.get("has_duplicate_no"):
            tags.append("重复编号")
        if row.get("has_material_conflict"):
            tags.append("材质冲突")
        text = " | ".join(tags)
        if row.get("has_material_conflict") or base == "未找到对应图纸":
            return text, "#DC2626"
        if base == "待人工确认" or row.get("has_duplicate_no"):
            return text, "#D97706"
        return text, "#15803D"

    def refresh_records_table(self) -> None:
        if self._current_import_id is None:
            self._records_cache = []
            self.ledger_table.setRowCount(0)
            self.list_count_lbl.setText("当前显示 0 条记录")
            return

        prev_id = int(self._selected_record_detail["id"]) if self._selected_record_detail else None
        rows = self.ctx.db.search_ledger_records(
            self._current_import_id,
            drawing_no_query=self.drawing_no_search.text().strip(),
            title_query=self.title_search.text().strip(),
            material=str(self.material_filter.currentData() or "all"),
            status_filter=str(self.status_filter.currentData() or "all"),
            limit=2000,
        )
        self._records_cache = rows
        self.list_count_lbl.setText(f"当前筛选命中 {len(rows)} 条总账记录")

        self.ledger_table.blockSignals(True)
        self.ledger_table.setRowCount(len(rows))
        target_select_row = -1

        for r, item in enumerate(rows):
            if prev_id is not None and int(item["id"]) == prev_id:
                target_select_row = r

            no_item = QTableWidgetItem(str(item.get("raw_drawing_no") or ""))
            no_item.setData(Qt.UserRole, int(item["id"]))

            title_text = str(item.get("drawing_title") or item.get("profile_type") or "-")
            mat_text = str(item.get("material") or "-")

            img_path = str(item.get("section_image_path") or "")
            img_item = QTableWidgetItem("" if img_path else "-")
            img_item.setTextAlignment(Qt.AlignCenter)
            icon = self._get_thumbnail_icon(img_path)
            if icon is not None:
                img_item.setIcon(icon)
            elif item.get("image_bind_status") == "ambiguous":
                img_item.setText("多图待核")

            types_item = QTableWidgetItem(str(item.get("matched_file_types") or "-"))
            types_item.setTextAlignment(Qt.AlignCenter)

            cnt_item = QTableWidgetItem(str(item.get("matched_file_count") or 0))
            cnt_item.setTextAlignment(Qt.AlignCenter)

            st_text, st_color = self._format_row_status_badge(item)
            st_item = QTableWidgetItem(st_text)
            st_item.setForeground(QColor(st_color))

            self.ledger_table.setItem(r, 0, no_item)
            self.ledger_table.setItem(r, 1, QTableWidgetItem(title_text))
            self.ledger_table.setItem(r, 2, QTableWidgetItem(mat_text))
            self.ledger_table.setItem(r, 3, img_item)
            self.ledger_table.setItem(r, 4, types_item)
            self.ledger_table.setItem(r, 5, cnt_item)
            self.ledger_table.setItem(r, 6, st_item)

        self.ledger_table.blockSignals(False)

        if rows:
            self.ledger_table.selectRow(target_select_row if target_select_row >= 0 else 0)
            self._on_ledger_row_selected()
        else:
            self._clear_detail_panel()

    def _edit_information(self):
        if not self._selected_record_detail:
            return
        from apps.desktop.views.ledger_editor import edit_information
        if edit_information(self.ctx,self,record_id=self._selected_record_detail['id']):
            self.refresh()
            if self.on_data_changed:self.on_data_changed()

    def _on_ledger_row_selected(self) -> None:
        row = self.ledger_table.currentRow()
        if not (0 <= row < len(self._records_cache)):
            self._clear_detail_panel()
            return
        record_id = int(self._records_cache[row]["id"])
        det = self.ctx.db.get_ledger_record_detail(record_id)
        if not det:
            self._clear_detail_panel()
            return
        self._render_record_detail(det)

    def _clear_detail_panel(self) -> None:
        self._selected_record_detail = None
        self.detail_title_lbl.setText("请在左侧选择一条总账记录查看详情")
        self.detail_loc_lbl.setText("工作表: -  |  Excel 原始行号: -")
        self.detail_alert_lbl.setVisible(False)
        self.dup_confirm_card.setVisible(False)
        self.detail_image_lbl.setPixmap(QPixmap())
        self.detail_image_lbl.setText("暂无截面图片")
        self.detail_image_note_lbl.setText("")
        self.detail_open_img_btn.setEnabled(False)
        self.links_table.setRowCount(0)
        self.raw_fields_table.setRowCount(0)

    def _render_record_detail(self, det: Dict[str, Any]) -> None:
        self._selected_record_detail = det
        st_badge, _ = self._format_row_status_badge(det)
        self.detail_title_lbl.setText(
            f"{det.get('raw_drawing_no') or '-'}  —  {det.get('drawing_title') or det.get('profile_type') or '未命名型材'}  [{st_badge}]"
        )
        self.detail_loc_lbl.setText(
            f"工作表: {det.get('sheet_name') or '-'}  |  "
            f"Excel 原始行号: 第 {det.get('row_index') or '-'} 行  |  "
            f"序号: {det.get('seq_no') or '-'}  |  项目号: {det.get('project_no') or '-'}"
        )

        # 异常提示（材质冲突、重复编号、嵌图异常）
        alerts: List[str] = []
        if det.get("has_material_conflict") and det.get("material_conflict_detail"):
            alerts.append(f"⚠ 材质冲突（规则 B）：{det['material_conflict_detail']}")
        if det.get("has_duplicate_no"):
            alerts.append("⚠ 重复编号告警：同一标准化图号在 Excel 总账中存在多条记录，请核对后人工确认归属。")
        if det.get("image_bind_status") in ("ambiguous", "missing"):
            alerts.append(f"⚠ 截面图绑定异常：{det.get('image_note') or '无法唯一绑定'}")
        if alerts:
            self.detail_alert_lbl.setText("\n".join(alerts))
            self.detail_alert_lbl.setStyleSheet(
                "background-color: #FEF2F2; color: #991B1B; border: 1px solid #FECACA; "
                "border-radius: 6px; padding: 8px; font-weight: 600;"
            )
            self.detail_alert_lbl.setVisible(True)
        else:
            self.detail_alert_lbl.setVisible(False)

        # 重复编号人工确认卡片
        siblings = det.get("duplicate_siblings") or []
        if det.get("has_duplicate_no") and siblings:
            sib_lines = [
                f"第 {s['row_index']} 行 | 项目={s.get('project_no') or '-'} | 材质={s.get('material') or '-'} | 状态={s.get('match_status')}"
                for s in siblings
            ]
            self.dup_siblings_lbl.setText("同图号全部总账候选行：\n" + "\n".join(sib_lines))
            can_confirm = (
                det.get("match_status") == "待人工确认"
                and int(det.get("matched_file_count") or 0) > 0
            )
            self.confirm_dup_btn.setEnabled(can_confirm)
            self.confirm_dup_btn.setText(
                "确认此行关联归属 (仅更新 SQLite 索引)"
                if can_confirm
                else ("该行已人工确认归属" if det.get("match_status") == "已匹配" else "暂无可确认文件")
            )
            self.dup_confirm_card.setVisible(True)
        else:
            self.dup_confirm_card.setVisible(False)

        # 截面图片预览
        img_path = str(det.get("section_image_path") or "").strip()
        p_img = Path(img_path) if img_path else None
        if p_img and p_img.is_file():
            pix = QPixmap(str(p_img))
            if not pix.isNull():
                scaled = pix.scaled(380, 190, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                self.detail_image_lbl.setPixmap(scaled)
                self.detail_image_lbl.setText("")
                self.detail_open_img_btn.setEnabled(True)
            else:
                self.detail_image_lbl.setPixmap(QPixmap())
                self.detail_image_lbl.setText("截面图片加载失败")
                self.detail_open_img_btn.setEnabled(False)
        else:
            self.detail_image_lbl.setPixmap(QPixmap())
            self.detail_image_lbl.setText("该记录暂无提取到的截面图片")
            self.detail_open_img_btn.setEnabled(False)
        self.detail_image_note_lbl.setText(str(det.get("image_note") or ""))

        # 已关联原文件表
        links = det.get("links") or []
        self.links_table.setRowCount(len(links))
        for r, lk in enumerate(links):
            role_txt = _ROLE_LABELS.get(str(lk.get("file_role") or ""), str(lk.get("file_role") or ""))
            if lk.get("is_duplicate_copy"):
                role_txt += "（副本）"
            mat_txt = str(lk.get("extracted_material") or "-")
            if lk.get("material_conflict") and lk.get("conflict_detail"):
                mat_txt = f"⚠ {mat_txt} ({lk['conflict_detail']})"

            self.links_table.setItem(r, 0, QTableWidgetItem(role_txt))
            self.links_table.setItem(r, 1, QTableWidgetItem(str(lk.get("file_name") or "")))
            mat_item = QTableWidgetItem(mat_txt)
            if lk.get("material_conflict"):
                mat_item.setForeground(QColor("#DC2626"))
            self.links_table.setItem(r, 2, mat_item)
            self.links_table.setItem(r, 3, QTableWidgetItem(str(lk.get("file_path") or "")))
            self.links_table.setCellWidget(
                r, 4, self._build_file_action_widget(str(lk.get("file_path") or ""))
            )

        # Excel 原始字段只读表
        try:
            raw_fields = json.loads(det.get("raw_fields_json") or "{}")
            if not isinstance(raw_fields, dict):
                raw_fields = {}
        except Exception:
            raw_fields = {}
        items = list(raw_fields.items())
        self.raw_fields_table.setRowCount(len(items))
        for r, (k, v) in enumerate(items):
            self.raw_fields_table.setItem(r, 0, QTableWidgetItem(str(k)))
            self.raw_fields_table.setItem(r, 1, QTableWidgetItem('' if v is None else str(v)))

    def _build_file_action_widget(self, file_path: str) -> QWidget:
        wrap = QWidget()
        lay = QHBoxLayout(wrap)
        lay.setContentsMargins(4, 2, 4, 2)
        lay.setSpacing(4)
        btn_open = QPushButton("打开")
        btn_open.setFixedHeight(26)
        btn_open.clicked.connect(lambda _c=False, p=file_path: self.open_local_file(p, locate=False))
        btn_loc = QPushButton("定位")
        btn_loc.setFixedHeight(26)
        btn_loc.clicked.connect(lambda _c=False, p=file_path: self.open_local_file(p, locate=True))
        lay.addWidget(btn_open)
        lay.addWidget(btn_loc)
        return wrap

    def open_local_file(self, path_str: str, *, locate: bool = False) -> tuple[bool, str]:
        ok, msg = open_or_locate_local_file(
            path_str,
            locate_in_explorer=locate,
            file_opener=self.file_opener,
        )
        self.status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def open_selected_section_image(self) -> tuple[bool, str]:
        if not self._selected_record_detail:
            return False, "尚未选择总账记录"
        img_path = str(self._selected_record_detail.get("section_image_path") or "")
        return self.open_local_file(img_path, locate=False)

    def confirm_selected_duplicate_record(self) -> None:
        if not self._selected_record_detail:
            return
        rid = int(self._selected_record_detail["id"])
        try:
            self.ctx.db.confirm_ledger_duplicate_record(rid)
        except Exception as exc:
            QMessageBox.warning(self, "人工确认失败", friendly_exception(exc))
            return
        self.refresh()
        self.status_banner.setText(f"✔ 已在本地数据库确认总账记录 ID={rid} 的归属关联（原 Excel 与图纸未改动）。")

    def refresh_unlinked_table(self) -> None:
        if self._current_import_id is None:
            self._unlinked_cache = []
            self.unlinked_table.setRowCount(0)
            self.unlinked_summary_lbl.setText("共 0 个未关联文件")
            return
        rows = self.ctx.db.list_ledger_unlinked_files(
            self._current_import_id,
            keyword=self.unlinked_search_edit.text().strip(),
            limit=2000,
        )
        self._unlinked_cache = rows
        self.unlinked_summary_lbl.setText(f"显示 {len(rows)} 个未关联总账文件")
        self.unlinked_table.setRowCount(len(rows))
        for r, item in enumerate(rows):
            self.unlinked_table.setItem(r, 0, QTableWidgetItem(str(item.get("file_name") or "")))
            self.unlinked_table.setItem(r, 1, QTableWidgetItem(str(item.get("file_ext") or "")))
            self.unlinked_table.setItem(r, 2, QTableWidgetItem(str(item.get("detected_drawing_no") or "")))
            self.unlinked_table.setItem(r, 3, QTableWidgetItem(str(item.get("extracted_material") or "-")))
            self.unlinked_table.setItem(r, 4, QTableWidgetItem(str(item.get("reason") or "")))
            self.unlinked_table.setItem(r, 5, QTableWidgetItem(str(item.get("file_path") or "")))
            self.unlinked_table.setCellWidget(
                r, 6, self._build_file_action_widget(str(item.get("file_path") or ""))
            )

    def refresh_unmatched_images_table(self) -> None:
        if self._current_import_id is None:
            self.unmatched_images_table.setRowCount(0)
            return
        rows = self.ctx.db.list_ledger_unmatched_images(self._current_import_id)
        self.unmatched_images_table.setRowCount(len(rows))
        _IMG_SRC_CN = {
            "floating": "浮动嵌图",
            "dispimg": "单元格嵌图",
            "wps_dispimg": "单元格嵌图",
        }
        _BIND_ST_CN = {
            "bound": "已绑定",
            "ambiguous": "匹配多行",
            "unbound": "未匹配",
            "skipped": "已跳过",
        }
        for r, item in enumerate(rows):
            src_raw = str(item.get("image_source") or "")
            st_raw = str(item.get("bind_status") or "")
            self.unmatched_images_table.setItem(r, 0, QTableWidgetItem(str(item.get("sheet_name") or "")))
            self.unmatched_images_table.setItem(r, 1, QTableWidgetItem(_IMG_SRC_CN.get(src_raw, src_raw)))
            self.unmatched_images_table.setItem(r, 2, QTableWidgetItem(str(item.get("shape_name") or "")))
            self.unmatched_images_table.setItem(r, 3, QTableWidgetItem(str(item.get("anchor_row") or 0)))
            self.unmatched_images_table.setItem(r, 4, QTableWidgetItem(str(item.get("row_span") or "")))
            self.unmatched_images_table.setItem(r, 5, QTableWidgetItem(_BIND_ST_CN.get(st_raw, st_raw)))
            self.unmatched_images_table.setItem(r, 6, QTableWidgetItem(friendly_error(str(item.get("bind_note") or ""))))
