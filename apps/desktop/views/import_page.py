"""导入与整理统一页面（ImportPage）。

单页顶部两个 Tab 清晰分流两类导入职责：
1. 「导入新图纸」：支持文件/文件夹选择与拖拽加入队列（从列表移除绝不删除磁盘文件）、
   仅点击「开始拆分识别与审校」后后台拆分识别、按源文件可折叠树状展示（异常默认展开、全部正常默认折叠、保留手动状态）、
   处理完成停留本页并提供后续分流动作（查看已完成图纸 / 前往审核 / 按图号整理归档 / 查看失败原因）。
2. 「导入当前图库」：严格只读关联历史 Excel 总账与历史图纸目录（不拆图、不修改原文件、不自动启动扫描），
   记住上次导入路径与最近更新结果，仅点击「更新历史索引」后执行只读索引建立并支持跳转图纸查询。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QEventLoop, QSettings, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import (
    friendly_error, friendly_exception, friendly_reasons, friendly_run_id, friendly_task_stage,
)
from apps.desktop.views.workers import DrawingProcessWorker, LedgerImportWorker
from core.admission import ledger_index_subdirectory
from core.agent import AgentExecutionReport, AgentTaskMode, AgentTaskRequest
from core.database import ADMISSION_STATUS_APPROVED, ADMISSION_STATUS_FAILED
from modules.drawing_organizer import format_single_type_display, organize_library_drawings
from modules.void_detector import (
    VOID_STATUS_CONFIRMED,
    VOID_STATUS_SUSPECTED,
    VOID_STATUS_VALID,
    format_void_status_label,
    normalize_void_status,
)

SUPPORTED_EXTENSIONS = {".dwg", ".dxf", ".pdf"}

_STATUS_TEXT_CN = {
    "confirmed": "已确认",
    "auto_confirmed": "自动预确认",
    "pending_review": "待审核",
    "reviewing": "审校中",
    "review_blocked": "审校阻断",
    "needs_reconcile": "待人工核对",
    "rejected": "已驳回",
    "void": "作废",
}


def _parse_meta(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


class _FailureDetailDialog(QDialog):
    """查看处理失败 / 审校阻断原因详情对话框。"""

    def __init__(self, summary_lines: List[str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("导入处理失败与异常原因明细")
        self.resize(700, 420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)
        hint = QLabel("以下列示本次导入过程中未通过或发生异常的文件与处理建议：")
        hint.setObjectName("MutedText")
        lay.addWidget(hint)
        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setPlainText("\n\n".join(summary_lines) if summary_lines else "无异常失败明细。")
        lay.addWidget(txt, 1)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)


class ImportPage(QWidget):
    """统一「导入与整理」工作区（Tab 0: 导入新图纸 | Tab 1: 导入当前图库）。"""

    split_finished = Signal(object)
    ledger_finished = Signal(object)
    _agent_stage_signal = Signal(str)

    STATE_KEY_LEDGER_EXCEL = "last_ledger_excel_path"
    STATE_KEY_LEDGER_DIR = "last_ledger_dir_path"
    STATE_KEY_LAST_RUN_ID = "last_import_agent_run_id"

    def __init__(
        self,
        ctx: AppContext,
        *,
        on_data_changed: Optional[Callable[[], None]] = None,
        on_view_completed: Optional[Callable[[str], None]] = None,
        on_goto_review_batch: Optional[Callable[[str, Optional[int]], None]] = None,
        on_view_ledger_in_query: Optional[Callable[[], None]] = None,
        on_configure_official_directory: Optional[Callable[[Path], None]] = None,
        file_opener: Optional[Callable[[Path], None]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.on_data_changed = on_data_changed
        self.on_view_completed = on_view_completed
        self.on_goto_review_batch = on_goto_review_batch
        self.on_view_ledger_in_query = on_view_ledger_in_query
        self.on_configure_official_directory = on_configure_official_directory
        self.file_opener = file_opener

        # Tab 0 状态
        self._queued_paths: List[str] = []
        self._last_batch_source_paths: List[str] = []
        self._current_run_id: str = ""
        self._last_agent_report: Optional[AgentExecutionReport] = None
        # 拆分完成结论需要跨刷新保留，避免被"队列为空"的默认提示覆盖。
        self._last_completion_status: str = ""
        self._batch_failures: List[str] = []
        self._batch_level_failures: List[str] = []
        self._manual_expand_state: Dict[str, bool] = {}
        self._populating_tree: bool = False
        self._split_worker: Optional[DrawingProcessWorker] = None
        self._is_splitting: bool = False

        # Tab 1 状态
        self._ledger_worker: Optional[LedgerImportWorker] = None
        self._is_ledger_importing: bool = False

        self._agent_stage_signal.connect(self._on_background_stage)
        self.ctx.task_manager.add_listener(self._on_task_manager_event)

        self.setAcceptDrops(True)
        self._build_ui()
        self.refresh()

    # ------------------------------------------------------------------
    # 界面构建
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)

        head = QHBoxLayout()
        t_box = QVBoxLayout()
        t_box.setSpacing(2)
        title = QLabel("图纸导入")
        title.setObjectName("PageTitle")
        sub = QLabel(
            "集中完成新图纸拆分整理与当前总账只读建索；加入列表不会立即处理，仅点击开始按钮后运行。"
        )
        sub.setObjectName("MutedText")
        t_box.addWidget(title)
        t_box.addWidget(sub)
        head.addLayout(t_box, 1)
        root.addLayout(head)

        self.mode_tabs = QTabWidget()

        # ================= Tab 0: 导入新图纸 =================
        tab_new = QWidget()
        tn_lay = QVBoxLayout(tab_new)
        tn_lay.setContentsMargins(6, 10, 6, 6)
        tn_lay.setSpacing(10)

        # 1. 待处理队列卡（支持文件/文件夹选择 + 拖拽）
        queue_card = QFrame()
        queue_card.setObjectName("Card")
        qc_lay = QVBoxLayout(queue_card)
        qc_lay.setContentsMargins(14, 12, 14, 12)
        qc_lay.setSpacing(8)

        q_bar = QHBoxLayout()
        q_bar.setSpacing(8)
        self.add_files_btn = QPushButton("添加图纸文件...")
        self.add_files_btn.clicked.connect(self._browse_add_files)
        self.add_folder_btn = QPushButton("添加文件夹...")
        self.add_folder_btn.clicked.connect(self._browse_add_folder)
        self.clear_queue_btn = QPushButton("清空待处理列表（不删除源文件）")
        self.clear_queue_btn.clicked.connect(self.clear_queue)

        self.auto_organize_chk = QCheckBox("处理完成后自动按图号整理")
        self.auto_organize_chk.setChecked(False)
        self.auto_organize_chk.setEnabled(False)
        self.auto_organize_chk.setVisible(False)
        self.auto_organize_chk.setToolTip("须先人工审核确认并正式入库后再整理归档")

        self.start_process_btn = QPushButton("开始拆分识别与审校")
        self.start_process_btn.setObjectName("PrimaryButton")
        self.start_process_btn.setMinimumWidth(116)
        self.start_process_btn.setEnabled(False)
        self.start_process_btn.clicked.connect(self.start_processing)

        self.cancel_process_btn = QPushButton("取消剩余任务")
        self.cancel_process_btn.setMinimumWidth(100)
        self.cancel_process_btn.setVisible(False)
        self.cancel_process_btn.clicked.connect(self.request_cancel_processing)

        q_bar.addWidget(self.add_files_btn)
        q_bar.addWidget(self.add_folder_btn)
        q_bar.addWidget(self.clear_queue_btn)
        q_bar.addStretch()
        q_bar.addWidget(self.auto_organize_chk)
        q_bar.addWidget(self.start_process_btn)
        q_bar.addWidget(self.cancel_process_btn)
        qc_lay.addLayout(q_bar)
        self.queue_reason_lbl=QLabel("请先添加待处理图纸；原始文件始终保留。")
        self.queue_reason_lbl.setObjectName("MutedText")
        self.queue_reason_lbl.setWordWrap(True)
        qc_lay.addWidget(self.queue_reason_lbl)

        drop_hint = QLabel(
            "可将 DWG / DXF / PDF 文件或文件夹直接拖拽至此区域加入待处理队列（点击「移除」仅移出列表，绝不删除磁盘原文件）。"
        )
        drop_hint.setObjectName("MutedText")
        drop_hint.setWordWrap(True)
        qc_lay.addWidget(drop_hint)

        self.queue_alert_lbl = QLabel("")
        self.queue_alert_lbl.setObjectName("InlineAlertWarn")
        self.queue_alert_lbl.setWordWrap(True)
        self.queue_alert_lbl.setVisible(False)
        qc_lay.addWidget(self.queue_alert_lbl)

        self.queue_table = QTableWidget(0, 4)
        self.queue_table.setHorizontalHeaderLabels(["文件名", "类型", "所在目录 / 大小", "操作"])
        self.queue_table.verticalHeader().setVisible(False)
        self.queue_table.verticalHeader().setDefaultSectionSize(34)
        self.queue_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.queue_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.queue_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.queue_table.setColumnWidth(0, 240)
        self.queue_table.setColumnWidth(1, 70)
        self.queue_table.setColumnWidth(3, 84)
        self.queue_table.setMinimumHeight(135)
        self.queue_table.setMaximumHeight(205)
        qc_lay.addWidget(self.queue_table)
        tn_lay.addWidget(queue_card)

        # 2. 运行进度与分组结果树卡
        res_card = QFrame()
        res_card.setObjectName("Card")
        rc_lay = QVBoxLayout(res_card)
        rc_lay.setContentsMargins(14, 12, 14, 12)
        rc_lay.setSpacing(8)

        prog_row = QHBoxLayout()
        self.process_status_lbl = QLabel("待处理队列为空：添加图纸文件后点击「开始拆分识别与审校」。")
        self.process_status_lbl.setObjectName("MutedText")
        self.process_status_lbl.setWordWrap(True)
        self.process_progress = QProgressBar()
        self.process_progress.setRange(0, 0)
        self.process_progress.setFixedWidth(180)
        self.process_progress.setMaximumHeight(14)
        self.process_progress.setTextVisible(False)
        self.process_progress.setVisible(False)
        prog_row.addWidget(self.process_status_lbl, 1)
        prog_row.addWidget(self.process_progress)
        rc_lay.addLayout(prog_row)

        sum_row = QHBoxLayout()
        self.result_summary_lbl = QLabel("处理结果汇总：尚未开始本轮导入")
        self.result_summary_lbl.setStyleSheet("font-weight: 600; color: #0F172A;")
        self.expand_all_btn = QPushButton("全部展开")
        self.expand_all_btn.clicked.connect(lambda: self._set_all_groups_expanded(True))
        self.collapse_all_btn = QPushButton("全部折叠")
        self.collapse_all_btn.clicked.connect(lambda: self._set_all_groups_expanded(False))
        self.clear_results_btn = QPushButton("清空显示")
        self.clear_results_btn.setToolTip("仅清空本页处理结果展示，不会删除已拆分或已入库的图纸")
        self.clear_results_btn.setEnabled(False)
        self.clear_results_btn.clicked.connect(self.clear_current_results)
        sum_row.addWidget(self.result_summary_lbl, 1)
        sum_row.addWidget(self.expand_all_btn)
        sum_row.addWidget(self.collapse_all_btn)
        sum_row.addWidget(self.clear_results_btn)
        rc_lay.addLayout(sum_row)

        self.results_tree = QTreeWidget()
        self.results_tree.setColumnCount(5)
        self.results_tree.setHeaderLabels(
            ["源文件 / 拆分图纸", "图号", "状态与异常", "类型", "操作与位置"]
        )
        self.results_tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.results_tree.setColumnWidth(1, 140)
        self.results_tree.setColumnWidth(2, 230)
        self.results_tree.setColumnWidth(3, 86)
        self.results_tree.setColumnWidth(4, 150)
        self.results_tree.setAlternatingRowColors(True)
        self.results_tree.itemExpanded.connect(lambda it: self._on_tree_item_toggled(it, True))
        self.results_tree.itemCollapsed.connect(lambda it: self._on_tree_item_toggled(it, False))
        self.results_tree.itemDoubleClicked.connect(self._on_tree_item_double_clicked)
        rc_lay.addWidget(self.results_tree, 1)

        # 完成后分流动作条（停留在本页，提供下一步出口）
        act_bar = QHBoxLayout()
        act_bar.setSpacing(8)
        self.view_completed_btn = QPushButton("查看已入库图纸")
        self.view_completed_btn.setEnabled(False)
        self.view_completed_btn.clicked.connect(self._handle_view_completed)

        self.goto_review_btn = QPushButton("前往审核")
        self.goto_review_btn.setObjectName("PrimaryButton")
        self.goto_review_btn.setEnabled(False)
        self.goto_review_btn.clicked.connect(self._handle_goto_review_batch)

        self.organize_batch_btn = QPushButton("导出本批整理副本…")
        self.organize_batch_btn.setEnabled(False)
        self.organize_batch_btn.clicked.connect(self.organize_current_batch)

        self.report_btn=QPushButton("查看本次报告")
        self.report_btn.clicked.connect(self.show_current_report)
        self.report_btn.setToolTip("查看最近操作摘要或当前处理批次的报告")

        self.view_failures_btn = QPushButton("查看失败原因")
        self.view_failures_btn.setObjectName("DangerButton")
        self.view_failures_btn.setVisible(False)
        self.view_failures_btn.clicked.connect(self.show_failure_details)

        act_bar.addWidget(self.view_completed_btn)
        act_bar.addWidget(self.goto_review_btn)
        act_bar.addWidget(self.organize_batch_btn)
        act_bar.addWidget(self.report_btn)
        act_bar.addStretch()
        act_bar.addWidget(self.view_failures_btn)
        rc_lay.addLayout(act_bar)
        self.result_actions_hint=QLabel("处理完成后可前往审核；正式入库后才可预览整理计划。")
        self.result_actions_hint.setWordWrap(True)
        self.result_actions_hint.setObjectName("MutedText")
        rc_lay.addWidget(self.result_actions_hint)

        tn_lay.addWidget(res_card, 1)
        self.mode_tabs.addTab(tab_new, "导入新图纸")

        # ================= Tab 1: 导入当前图库 =================
        tab_hist = QWidget()
        th_lay = QVBoxLayout(tab_hist)
        th_lay.setContentsMargins(6, 10, 6, 6)
        th_lay.setSpacing(12)

        ro_banner = QLabel(
            "只读建索说明：仅读取指定历史 Excel 总账与历史图纸目录建立本地索引及截面图缓存，"
            "绝不修改原 Excel、绝不移动/重命名原始图纸、绝不执行拆图；程序启动时不会自动扫描历史目录。"
        )
        ro_banner.setObjectName("InlineAlertSuccess")
        ro_banner.setWordWrap(True)
        th_lay.addWidget(ro_banner)

        cfg_card = QFrame()
        cfg_card.setObjectName("Card")
        cfg_lay = QVBoxLayout(cfg_card)
        cfg_lay.setContentsMargins(16, 14, 16, 14)
        cfg_lay.setSpacing(10)

        ex_row = QHBoxLayout()
        ex_row.setSpacing(8)
        lbl_ex = QLabel("当前总账 Excel:")
        lbl_ex.setFixedWidth(112)
        lbl_ex.setToolTip("这是入库会写回的总账文件；建索引阶段只读，确认入库后会更新对应行。")
        self.ledger_excel_edit = QLineEdit()
        self.ledger_excel_edit.setPlaceholderText("选择当前总账 .xls / .xlsx（建索引只读，入库回写）...")
        btn_ex = QPushButton("浏览 Excel...")
        btn_ex.clicked.connect(self._browse_ledger_excel)
        ex_row.addWidget(lbl_ex)
        ex_row.addWidget(self.ledger_excel_edit, 1)
        ex_row.addWidget(btn_ex)
        cfg_lay.addLayout(ex_row)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        lbl_dir = QLabel("历史图纸文件夹:")
        lbl_dir.setFixedWidth(112)
        self.ledger_dir_edit = QLineEdit()
        self.ledger_dir_edit.setPlaceholderText("选择历史原始图纸所在文件夹（仅只读扫描建立索引）...")
        btn_dir = QPushButton("浏览目录...")
        btn_dir.clicked.connect(self._browse_ledger_dir)
        dir_row.addWidget(lbl_dir)
        dir_row.addWidget(self.ledger_dir_edit, 1)
        dir_row.addWidget(btn_dir)
        cfg_lay.addLayout(dir_row)

        official_row = QHBoxLayout()
        self.official_destination_lbl = QLabel()
        self.official_destination_lbl.setTextFormat(Qt.PlainText)
        self.official_destination_lbl.setWordWrap(True)
        self.configure_official_btn = QPushButton("用此文件夹作为正式入库目录…")
        self.configure_official_btn.clicked.connect(self._configure_official_destination)
        official_row.addWidget(self.official_destination_lbl, 1)
        official_row.addWidget(self.configure_official_btn)
        cfg_lay.addLayout(official_row)
        self.ledger_excel_edit.textChanged.connect(self._refresh_official_destination)
        self.ledger_dir_edit.textChanged.connect(self._refresh_official_destination)

        run_row = QHBoxLayout()
        run_row.setSpacing(10)
        self.update_ledger_btn = QPushButton("更新历史索引")
        self.update_ledger_btn.setObjectName("PrimaryButton")
        self.update_ledger_btn.setMinimumWidth(136)
        self.update_ledger_btn.clicked.connect(self.start_ledger_import)

        self.goto_query_ledger_btn = QPushButton("前往图纸查询查看当前图库")
        self.goto_query_ledger_btn.clicked.connect(self._handle_view_ledger_query)

        self.ledger_progress = QProgressBar()
        self.ledger_progress.setRange(0, 100)
        self.ledger_progress.setValue(0)
        self.ledger_progress.setFixedWidth(200)
        self.ledger_progress.setVisible(False)

        run_row.addWidget(self.update_ledger_btn)
        run_row.addWidget(self.goto_query_ledger_btn)
        run_row.addStretch()
        run_row.addWidget(self.ledger_progress)
        cfg_lay.addLayout(run_row)

        self.ledger_status_lbl = QLabel("尚未执行过当前总账索引建立；确认路径后请点击「更新历史索引」。")
        self.ledger_status_lbl.setObjectName("MutedText")
        self.ledger_status_lbl.setWordWrap(True)
        cfg_lay.addWidget(self.ledger_status_lbl)

        th_lay.addWidget(cfg_card)

        # 最近一次历史索引状态统计卡（纯 SQLite 汇总读取）
        stat_card = QFrame()
        stat_card.setObjectName("Card")
        st_lay = QVBoxLayout(stat_card)
        st_lay.setContentsMargins(16, 14, 16, 14)
        st_lay.setSpacing(8)
        st_title = QLabel("最近历史索引结果摘要")
        st_title.setObjectName("SectionTitle")
        st_lay.addWidget(st_title)

        self.ledger_summary_lbl = QLabel("暂无历史索引数据。")
        self.ledger_summary_lbl.setWordWrap(True)
        self.ledger_summary_lbl.setStyleSheet("line-height: 1.5; color: #334155;")
        st_lay.addWidget(self.ledger_summary_lbl)

        self.ledger_detail_lbl = QLabel("")
        self.ledger_detail_lbl.setObjectName("MutedText")
        self.ledger_detail_lbl.setWordWrap(True)
        st_lay.addWidget(self.ledger_detail_lbl)
        th_lay.addWidget(stat_card)
        th_lay.addStretch(1)

        self.mode_tabs.addTab(tab_hist, "导入当前图库")
        root.addWidget(self.mode_tabs, 1)

    # ------------------------------------------------------------------
    # 拖拽与文件选择（仅添加路径到列表，绝不自动启动处理）
    # ------------------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        local_paths = [
            url.toLocalFile()
            for url in event.mimeData().urls()
            if url.isLocalFile() and url.toLocalFile()
        ]
        if local_paths:
            self.mode_tabs.setCurrentIndex(0)
            self.add_paths_to_queue(local_paths)
            event.acceptProposedAction()
        else:
            event.ignore()

    def _get_start_dir(self) -> str:
        from core.startup import create_app_qsettings

        settings = create_app_qsettings()
        saved = settings.value("last_import_dir")
        if saved and Path(str(saved)).is_dir():
            return str(saved)
        return str(self.ctx.settings.app.data_root or self.ctx.project_root)

    def _save_last_import_dir(self, selected_path: str) -> None:
        from core.startup import create_app_qsettings

        p = Path(selected_path)
        d = p if p.is_dir() else p.parent
        if d.is_dir():
            settings = create_app_qsettings()
            settings.setValue("last_import_dir", str(d.resolve()))

    def _browse_add_files(self) -> None:
        start_dir = self._get_start_dir()
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要导入处理的工程图纸",
            start_dir,
            "工程图纸 (*.dwg *.dxf *.pdf);;所有文件 (*.*)",
        )
        if files:
            self._save_last_import_dir(files[0])
            self.add_paths_to_queue(files)

    def _browse_add_folder(self) -> None:
        start_dir = self._get_start_dir()
        folder = QFileDialog.getExistingDirectory(self, "选择包含工程图纸的文件夹", start_dir)
        if folder:
            self._save_last_import_dir(folder)
            self.add_paths_to_queue([folder])

    def add_paths_to_queue(self, raw_paths: List[str | Path]) -> Tuple[int, List[str]]:
        """展开文件夹并去重加入待处理队列（不会修改磁盘，也不会立即执行后台拆分）。"""
        added = 0
        skipped: List[str] = []
        seen = {str(Path(p).resolve()).lower() for p in self._queued_paths}

        def _try_add(fp: Path) -> None:
            nonlocal added
            if fp.name.startswith("~$"):
                return
            ext = fp.suffix.lower()
            if ext not in SUPPORTED_EXTENSIONS:
                skipped.append(fp.name)
                return
            resolved = str(fp.resolve())
            key = resolved.lower()
            if key not in seen:
                seen.add(key)
                self._queued_paths.append(resolved)
                added += 1

        for raw in raw_paths:
            p = Path(raw)
            if p.is_file():
                _try_add(p)
            elif p.is_dir():
                for sub in sorted(p.rglob("*")):
                    if sub.is_file():
                        _try_add(sub)
            else:
                skipped.append(str(raw))

        self._refresh_queue_table()
        if skipped:
            preview = "、".join(skipped[:5]) + (" 等" if len(skipped) > 5 else "")
            self.queue_alert_lbl.setText(
                f"已跳过 {len(skipped)} 个非 DWG/DXF/PDF 文件：{preview}"
            )
            self.queue_alert_lbl.setVisible(True)
        elif added > 0:
            self.queue_alert_lbl.setVisible(False)

        if added > 0 and not self._is_splitting:
            self.process_status_lbl.setText(
                f"待处理列表已有 {len(self._queued_paths)} 个文件，确认后请点击「开始拆分识别与审校」。"
            )
        return added, skipped

    def remove_queue_index(self, row: int) -> None:
        """从队列中移除一项——严格只移出界面列表，绝不删除磁盘源文件。"""
        if self._is_splitting:
            return
        if 0 <= row < len(self._queued_paths):
            self._queued_paths.pop(row)
            self._refresh_queue_table()

    def clear_queue(self) -> None:
        if self._is_splitting:
            return
        from apps.desktop.views.workflow_actions import confirm_action
        if self._queued_paths and not confirm_action(self,"清空待处理列表",f"将移除列表中的 {len(self._queued_paths)} 个文件。源文件不删除。",execute_text="清空列表"):
            return
        from apps.desktop.views.workflow_actions import action_report
        self._last_ui_report_path=action_report(self.ctx,'clear_queue',{'source_files_retained':list(self._queued_paths)})
        from apps.desktop.views.workflow_actions import action_report
        self._last_ui_report_path=action_report(self.ctx,'clear_queue',{'removed_from_list':list(self._queued_paths),'source_files_preserved':True})
        self._queued_paths.clear()
        self.queue_alert_lbl.setVisible(False)
        self._refresh_queue_table()

    def _refresh_queue_table(self) -> None:
        self.queue_table.setRowCount(len(self._queued_paths))
        for r, p_str in enumerate(self._queued_paths):
            p = Path(p_str)
            size_kb = (p.stat().st_size / 1024.0) if p.is_file() else 0.0
            self.queue_table.setItem(r, 0, QTableWidgetItem(p.name))
            ext_item = QTableWidgetItem(p.suffix.lstrip(".").upper() or "-")
            ext_item.setTextAlignment(Qt.AlignCenter)
            self.queue_table.setItem(r, 1, ext_item)
            loc_item = QTableWidgetItem(f"{p.parent}  ({size_kb:.1f} KB)")
            loc_item.setToolTip(p_str)
            self.queue_table.setItem(r, 2, loc_item)

            rm_btn = QPushButton("移除")
            rm_btn.setObjectName("GhostButton")
            rm_btn.setToolTip("仅移出待处理列表，不删除原文件")
            rm_btn.setFixedHeight(26)
            rm_btn.setEnabled(not self._is_splitting)
            rm_btn.clicked.connect(lambda _c=False, idx=r: self.remove_queue_index(idx))
            self.queue_table.setCellWidget(r, 3, rm_btn)

        has_items = len(self._queued_paths) > 0
        self.start_process_btn.setEnabled(has_items and not self._is_splitting)
        reason="正在处理，请等待完成" if self._is_splitting else (f"待处理 {len(self._queued_paths)} 个源文件；原始文件保留。" if has_items else "当前未添加文件，不能开始处理")
        self.queue_reason_lbl.setText(reason)
        self.start_process_btn.setToolTip(reason)
        self.clear_queue_btn.setEnabled(has_items and not self._is_splitting)
        if not has_items and not self._is_splitting:
            self.process_status_lbl.setText(
                self._last_completion_status
                or "待处理队列为空：添加图纸文件后点击「开始拆分识别与审校」。"
            )

    # ------------------------------------------------------------------
    # Tab 0: 执行处理与可折叠源文件分组树
    # ------------------------------------------------------------------

    def start_processing(self) -> bool:
        if self._is_splitting:
            self.process_status_lbl.setText("⏳ 当前已有批次正在后台处理中，请稍候...")
            return False
        if not self._queued_paths:
            self.process_status_lbl.setText("⚠ 请先添加至少一个图纸文件。")
            return False
        if self.ctx.active_library_id is None:
            self.process_status_lbl.setText("⚠ 当前未激活任何工作图库，请先在右上或设置中确认图库。")
            return False

        if self._split_worker is not None and self._split_worker.isRunning():
            self._split_worker.wait(5000)

        paths = list(self._queued_paths)
        self._last_batch_source_paths = list(paths)
        self._batch_failures = []
        self._batch_level_failures = []
        self._last_agent_report = None
        self._last_completion_status = ""

        self.ctx.emit_event(
            "IMPORT_STARTED",
            f"开始导入 {len(paths)} 个源文件",
            extra={
                "source_count": len(paths),
                "library_id": int(self.ctx.active_library_id),
                "source_files": [Path(p).name for p in paths[:20]],
                "source_files_truncated": len(paths) > 20,
            },
        )

        req = AgentTaskRequest(
            intent=f"导入与整理页面批量导入图纸 ({len(paths)} 份源文件)",
            input_paths=paths,
            library_id=int(self.ctx.active_library_id),
            source_name="gui_import_page",
            mode=AgentTaskMode.LOCAL_FIRST,
            allow_network_llm=False,
        )

        total_files = len(paths)
        self.process_progress.setRange(0, total_files)
        self.process_progress.setValue(0)
        first_name = Path(paths[0]).name if paths else ""
        self._set_split_running(
            True,
            f"⏳ 正在处理第 1 / {total_files} 份：{first_name}（已完成 0 份）",
        )
        worker = DrawingProcessWorker(
            self.ctx.agent,
            req,
            pending_review_dir=self.ctx.pending_review_dir,
            safety_guard=self.ctx.safety_guard,
            parent=self,
        )
        worker.completed.connect(self._on_split_completed)
        worker.failed.connect(self._on_split_failed)
        worker.finished.connect(self._clear_split_worker)
        worker.file_started.connect(self._on_split_file_started)
        worker.file_completed.connect(self._on_split_file_completed)
        worker.cancelled.connect(self._on_split_cancelled)
        self._split_worker = worker
        worker.start()
        return True

    def request_cancel_processing(self) -> None:
        """用户请求安全取消当前批次剩余未开始文件的处理。"""
        if self._split_worker is not None and self._split_worker.isRunning():
            self.cancel_process_btn.setEnabled(False)
            self.cancel_process_btn.setText("正在安全停止…（等待当前文件完成）")
            self.process_status_lbl.setText("⏳ 正在安全停止…（等待当前文件完成后退出）")
            self._split_worker.request_cancel()

    def _on_split_file_started(self, cur_idx: int, total: int, fname: str, completed_cnt: int) -> None:
        if self._split_worker and self._split_worker.is_cancel_requested:
            self.process_status_lbl.setText(
                f"⏳ 正在处理第 {cur_idx} / {total} 份：{fname}（停止中，当前文件完成后退出…）"
            )
        else:
            self.process_status_lbl.setText(
                f"⏳ 正在处理第 {cur_idx} / {total} 份：{fname}（已完成 {completed_cnt} 份）"
            )

    def _on_split_file_completed(self, cur_idx: int, total: int, fname: str, completed_cnt: int) -> None:
        self.process_progress.setValue(completed_cnt)
        if self._split_worker and self._split_worker.is_cancel_requested:
            self.process_status_lbl.setText(
                f"⏳ 第 {cur_idx} / {total} 份 {fname} 处理完成（正在安全退出…）"
            )
        else:
            self.process_status_lbl.setText(
                f"⏳ 第 {cur_idx} / {total} 份 {fname} 处理完成（已完成 {completed_cnt} / {total} 份）"
            )

    def _on_split_cancelled(self, report: Optional[AgentExecutionReport], completed_cnt: int, skipped_cnt: int) -> None:
        total_files = completed_cnt + skipped_cnt
        msg = f"已取消：已完成 {completed_cnt} / {total_files} 份，跳过剩余 {skipped_cnt} 份"
        self._set_split_running(False, msg)

        if report is not None and getattr(report, "task_id", ""):
            self._last_agent_report = report
            self._last_ui_report_path = None
            self._current_run_id = str(report.task_id or "").strip()
            if self._current_run_id:
                self.ctx.db.set_state(self.STATE_KEY_LAST_RUN_ID, self._current_run_id)

        self._refresh_results_tree()
        if completed_cnt > 0:
            self.goto_review_btn.setEnabled(True)
            self.view_completed_btn.setEnabled(True)
        if self.on_data_changed:
            self.on_data_changed()

    def run_split_files_blocking(self, paths: List[str | Path]) -> Optional[AgentExecutionReport]:
        """供自动化验证使用：先加入队列，再走「开始拆分识别与审校」流程并同步等待结果。

        主线程不再使用 processEvents() 或嵌套事件循环抽水：直接 join 后台线程，
        再把 worker 已捕获的结果同步派发给完成/失败分支，避免重入与信号丢失。
        """
        self.clear_queue()
        # 保留含非法后缀路径直传场景，便于测试异常拦截
        self._queued_paths = [str(Path(p).resolve()) if Path(p).exists() else str(p) for p in paths]
        self._refresh_queue_table()
        if not self.start_processing():
            return None
        worker = self._split_worker
        if worker is None:
            return None
        if not worker.wait(180000):
            # 线程仍在运行：不强杀、不抽水，交由正常信号链路收尾
            return None
        self._dispatch_split_worker_result(worker)
        self.wait_for_background(timeout_ms=10000)
        return self._last_agent_report

    def _dispatch_split_worker_result(self, worker: DrawingProcessWorker) -> None:
        """线程已结束后，把结果同步派发给完成/失败分支（替代主线程事件泵）。"""
        for sig in (
            worker.completed,
            worker.failed,
            worker.finished,
            worker.file_started,
            worker.file_completed,
            worker.cancelled,
        ):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        if worker.error is not None:
            self._on_split_failed(worker.error, list(worker.error_paths))
        elif worker.is_cancel_requested:
            total = len(worker.request.input_paths)
            completed_cnt = len(getattr(worker.result, "persisted_drawing_ids", []) or []) if worker.result else 0
            self._on_split_cancelled(worker.result, completed_cnt, total - completed_cnt)
        else:
            self._on_split_completed(worker.result)
        self._clear_split_worker()

    def _set_split_running(self, running: bool, status_text: Optional[str] = None) -> None:
        self._is_splitting = running
        self.add_files_btn.setEnabled(not running)
        self.add_folder_btn.setEnabled(not running)
        self.clear_queue_btn.setEnabled(not running and len(self._queued_paths) > 0)
        self.start_process_btn.setEnabled(not running and len(self._queued_paths) > 0)
        self.start_process_btn.setText("正在处理…" if running else "开始拆分识别与审校")
        self.process_progress.setVisible(running)
        self.cancel_process_btn.setVisible(running)
        if running:
            self.cancel_process_btn.setEnabled(True)
            self.cancel_process_btn.setText("取消剩余任务")
        self._refresh_queue_table()
        if status_text is not None:
            self.process_status_lbl.setText(status_text)

    def _on_task_manager_event(self, event: str, payload: Dict[str, Any]) -> None:
        if not self._is_splitting:
            return
        stage = str(payload.get("stage") or "").strip()
        if not stage and event == "task_created":
            stage = "正在创建后台处理任务"
        if stage:
            try:
                self._agent_stage_signal.emit(stage)
            except RuntimeError:
                pass

    def _on_background_stage(self, stage: str) -> None:
        if self._is_splitting and stage:
            if self._split_worker and self._split_worker.is_cancel_requested:
                self.process_status_lbl.setText("⏳ 正在安全停止…（等待当前文件完成后退出）")
            else:
                stage_cn = friendly_task_stage(stage)
                self.process_status_lbl.setText(f"⏳ 正在处理：{stage_cn}...")

    def _clear_split_worker(self) -> None:
        sender = self.sender()
        w = sender if isinstance(sender, DrawingProcessWorker) else self._split_worker
        if w is None:
            return
        if w is self._split_worker:
            self._split_worker = None
        if w.isRunning():
            w.wait(5000)
        w.deleteLater()

    def _on_split_completed(self, report: AgentExecutionReport) -> None:
        self._last_agent_report = report
        self._last_ui_report_path=None
        self._current_run_id = str(report.task_id or "").strip()
        if self._current_run_id:
            self.ctx.db.set_state(self.STATE_KEY_LAST_RUN_ID, self._current_run_id)
        # 一旦本批开始并完成，清空已提交队列（但保留 _last_batch_source_paths 供展示对照）
        self._queued_paths.clear()

        if report.status == "failed" or (report.status != "partial_blocked" and report.error_message):
            self._batch_failures = [
                f"{friendly_run_id(report.task_id)}处理异常：{friendly_error(report.error_message)}"
            ]
        else:
            self._batch_failures = []

        # 幂等兜底：确保拆分输出均在 PendingReview 暂存区，严禁跳过人工审核自动正式入库
        if self._current_run_id:
            try:
                self.ctx.db.stage_run_units_to_pending_review(
                    self._current_run_id,
                    self.ctx.pending_review_dir,
                    safety_guard=self.ctx.safety_guard,
                )
            except Exception as exc:
                self._batch_failures.append(f"暂存目录分发异常：{friendly_exception(exc)}")

        self._batch_level_failures = list(self._batch_failures)

        summary = report.review_verdict.get("unit_audit_summary") or {}
        total_units = int(summary.get("total_units", len(report.m3_batch_summary.get("units", []))))
        src_cnt = len(self._last_batch_source_paths) or 1
        if report.replayed_from_idempotency:
            msg = f"♻ 处理完成（已复用相同批次结果）：源文件 {src_cnt} 个 -> 拆分图纸 {total_units} 幅（保留在待审核暂存目录，须人工审核后正式入库）"
        elif report.status == "completed":
            msg = f"✔ 拆分识别完成：源文件 {src_cnt} 个 -> 共拆分 {total_units} 张图纸（已全部进入待审核暂存目录，请前往审核确认后正式入库）"
        elif report.status == "needs_human_review":
            msg = f"⚠ 拆分识别完成（需人工审核）：源文件 {src_cnt} 个 -> 共拆分 {total_units} 张图纸（已进入待审核暂存目录）"
        elif report.status == "partial_blocked":
            blocked_cnt = int(summary.get("blocked_count", 0))
            passable_cnt = int(summary.get("passable_count", max(0, total_units - blocked_cnt)))
            msg = (
                f"⚠ 拆分识别部分通过：源文件 {src_cnt} 个 -> 共 {total_units} 张图纸"
                f"（{passable_cnt} 张已进入待审核暂存目录，{blocked_cnt} 张未通过独立校验；可点击「前往审核」或「查看失败原因」）"
            )
        else:
            msg = f"✖ 处理完成但存在校验阻断：{friendly_error(report.error_message, max_len=140) or '请点击查看失败原因'}"

        # 通知外部刷新时会重建队列表；先记住本次结论，供刷新后恢复状态栏。
        self._last_completion_status = msg
        report_status = str(report.status or "")
        if report_status == "failed" or self._batch_failures:
            event_level = "ERROR"
        elif report_status in {"needs_human_review", "partial_blocked"}:
            event_level = "WARN"
        else:
            event_level = "INFO"
        self.ctx.emit_event(
            "IMPORT_FINISHED",
            f"导入处理完成：源文件 {src_cnt} 个，拆分单元 {total_units} 张，状态 {report_status or '-'}",
            level=event_level,
            task_id=self._current_run_id or None,
            extra={
                "status": report_status,
                "source_count": src_cnt,
                "unit_count": total_units,
                "replayed": bool(report.replayed_from_idempotency),
                "failure_count": len(self._batch_failures),
            },
        )

        # 先通知外部刷新并发射完成信号（两者都可能重建队列并重置状态栏），
        # 最后再写入本次拆分结论，避免"部分通过/完成"被默认提示覆盖。
        self._refresh_results_tree()
        if self.on_data_changed:
            self.on_data_changed()
        self.split_finished.emit(report)
        self._set_split_running(False, msg)

    def _on_split_failed(self, err_text: str, paths: List[str]) -> None:
        self._last_agent_report = None
        self._current_run_id = ""
        friendly_msg = friendly_error(err_text) or "处理过程中发生异常，请检查源文件后重试"
        self._last_completion_status = f"✖ 导入处理失败：{friendly_msg}"
        self._batch_failures = [
            f"输入文件：{', '.join(Path(p).name for p in paths) or '-'}\n原因：{friendly_msg}"
        ]
        self._batch_level_failures = list(self._batch_failures)
        self._queued_paths.clear()
        self.ctx.emit_event(
            "IMPORT_FAILED",
            f"导入处理失败：{err_text}",
            level="ERROR",
            extra={
                "source_count": len(paths),
                "source_files": [Path(p).name for p in paths[:20]],
                "error": err_text,
            },
        )
        self._set_split_running(False, f"✖ 导入处理失败：{friendly_error(err_text)}")
        self._refresh_results_tree()
        if self.on_data_changed:
            self.on_data_changed()
        self.split_finished.emit(None)

    def _on_tree_item_toggled(self, item: QTreeWidgetItem, expanded: bool) -> None:
        if self._populating_tree:
            return
        data = item.data(0, Qt.UserRole)
        if isinstance(data, tuple) and len(data) == 2 and data[0] == "source":
            self._manual_expand_state[str(data[1])] = bool(expanded)

    def _set_all_groups_expanded(self, expanded: bool) -> None:
        for i in range(self.results_tree.topLevelItemCount()):
            top = self.results_tree.topLevelItem(i)
            top.setExpanded(expanded)
            data = top.data(0, Qt.UserRole)
            if isinstance(data, tuple) and len(data) == 2 and data[0] == "source":
                self._manual_expand_state[str(data[1])] = bool(expanded)

    def _on_tree_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        data = item.data(0, Qt.UserRole)
        if isinstance(data, tuple) and len(data) == 2 and data[0] == "unit":
            did = int(data[1])
            if self.on_goto_review_batch is not None:
                self.on_goto_review_batch(self._current_run_id, did)

    @staticmethod
    def _classify_unit_health(item: Dict[str, Any]) -> Tuple[bool, List[str]]:
        """判断拆分单元是否需要人工注意（非正常状态返回 True 及简短中文说明）。"""
        meta = _parse_meta(item.get("metadata_json"))
        ev = meta.get("recognition_evidence") or {}
        if not isinstance(ev, dict):
            ev = {}

        st = str(item.get("review_status") or "pending_review")
        v_st = normalize_void_status(item.get("void_status") or meta.get("void_status"))
        has_mc = bool(ev.get("material_conflict") or meta.get("material_conflict"))
        flags = list(meta.get("anomaly_flags") or [])

        issues: List[str] = []
        if v_st == VOID_STATUS_SUSPECTED:
            issues.append("疑似作废")
        elif v_st == VOID_STATUS_CONFIRMED or st == "void":
            issues.append("已作废")

        if st == "review_blocked":
            issues.append("审校阻断")
        elif st == "needs_reconcile":
            issues.append("待人工核对")
        elif st == "pending_review":
            issues.append("待审核")
        elif st == "reviewing":
            issues.append("审校中")
        elif st == "rejected":
            issues.append("已驳回")

        if has_mc:
            issues.append("材质冲突")
        if "missing_drawing_no" in flags or not str(item.get("drawing_no") or "").strip():
            if "缺图号" not in issues and st not in ("confirmed", "auto_confirmed"):
                issues.append("缺图号")
        if "duplicate_no" in flags:
            issues.append("重号提示")
        if "low_image_quality" in flags:
            issues.append("图像模糊")

        abnormal = bool(
            issues
            or st not in ("confirmed", "auto_confirmed")
            or v_st != VOID_STATUS_VALID
        )
        return abnormal, issues

    def _refresh_results_tree(self) -> None:
        self._populating_tree = True
        try:
            self.results_tree.clear()
            # 逐行异常每次由现存记录重算，防止清除后还显示历史累加的失败项。
            self._batch_failures = list(self._batch_level_failures)

            rows = (
                self.ctx.db.list_drawings_by_run(self._current_run_id)
                if self._current_run_id
                else []
            )

            voided_count = sum(normalize_void_status(row.get('void_status')) == VOID_STATUS_CONFIRMED for row in rows)
            rows = [row for row in rows if normalize_void_status(row.get('void_status')) != VOID_STATUS_CONFIRMED]
            has_content = bool(self._current_run_id or rows or self._batch_failures or voided_count)
            self.clear_results_btn.setEnabled(has_content)
            if voided_count and not rows:
                self.result_summary_lbl.setText(f'本批已作废 {voided_count} 份图纸，文件和记录留档，可在审核页“已作废”筛选中查看。')
                self.view_completed_btn.setEnabled(False)
                self.goto_review_btn.setEnabled(False)
                self.organize_batch_btn.setEnabled(False)
                self.view_failures_btn.setVisible(bool(self._batch_failures))
                return

            if not rows and not self._batch_failures:
                self.result_summary_lbl.setText("处理结果汇总：当前暂无已完成的导入批次")
                self.view_completed_btn.setEnabled(False)
                self.goto_review_btn.setEnabled(False)
                self.organize_batch_btn.setEnabled(False)
                self.view_failures_btn.setVisible(False)
                return

            # 若整批前置校验失败且无数据库写入记录，为输入文件构建失败组
            if not rows and self._batch_failures:
                failed_sources = self._last_batch_source_paths or ["(导入任务异常)"]
                for sp in failed_sources:
                    sp_name = Path(sp).name if Path(sp).name else sp
                    parent_item = QTreeWidgetItem(
                        [sp_name, "-", "处理失败（未入库）", Path(sp).suffix.lstrip(".").upper() or "-", "点击「查看失败原因」"]
                    )
                    parent_item.setData(0, Qt.UserRole, ("source", sp))
                    parent_item.setForeground(2, QBrush(QColor("#B91C1C")))
                    for line in self._batch_failures:
                        child = QTreeWidgetItem(["失败详情", "-", line.replace("\n", " | "), "-", "-"])
                        child.setForeground(2, QBrush(QColor("#B91C1C")))
                        parent_item.addChild(child)
                    self.results_tree.addTopLevelItem(parent_item)
                    parent_item.setExpanded(self._manual_expand_state.get(sp, True))

                self.result_summary_lbl.setText(
                    f"处理失败：源文件 {len(failed_sources)} 个 -> 未生成拆分图纸单元（失败 {len(self._batch_failures)} 项）"
                )
                self.view_completed_btn.setEnabled(False)
                self.goto_review_btn.setEnabled(False)
                self.organize_batch_btn.setEnabled(False)
                self.view_failures_btn.setVisible(True)
                return

            # 按源文件分组（保留输入顺序）
            grouped: Dict[str, List[Dict[str, Any]]] = {}
            for r in rows:
                src_key = str(r.get("source_file_path") or r.get("source_name") or f"run:{self._current_run_id}")
                grouped.setdefault(src_key, []).append(r)

            total_units = len(rows)
            approved_cnt = 0
            pending_cnt = 0
            void_cnt = 0
            failed_cnt = 0
            extra_failures: List[str] = list(self._batch_level_failures)

            for src_key, items in grouped.items():
                src_name = Path(src_key).name or src_key
                group_abnormal = False
                g_approved = 0
                g_pending = 0
                g_void = 0
                g_blocked = 0
                g_conflict = 0

                child_items: List[Tuple[QTreeWidgetItem, bool]] = []
                for it in items:
                    is_abn, issues = self._classify_unit_health(it)
                    if is_abn:
                        group_abnormal = True
                    st = str(it.get("review_status") or "")
                    v_st = normalize_void_status(it.get("void_status"))
                    adm_st = str(it.get("admission_status") or "pending_review")
                    meta = _parse_meta(it.get("metadata_json"))
                    if adm_st == ADMISSION_STATUS_APPROVED and v_st == VOID_STATUS_VALID:
                        approved_cnt += 1
                        g_approved += 1
                    elif adm_st == ADMISSION_STATUS_FAILED or st in ("review_blocked", "needs_reconcile", "rejected"):
                        failed_cnt += 1
                        g_blocked += 1
                        reasons = (
                            meta.get("s2_blocking_reasons")
                            or meta.get("s2_blocked_reasons")
                            or [meta.get("error_message") or "审校未通过"]
                        )
                        extra_failures.append(
                            f"{src_name}（{it.get('layout_or_page', '')}）：{friendly_reasons(reasons)}"
                        )
                    elif v_st == VOID_STATUS_CONFIRMED:
                        void_cnt += 1
                        g_void += 1
                    else:
                        pending_cnt += 1
                        if v_st == VOID_STATUS_SUSPECTED:
                            g_void += 1
                        else:
                            g_pending += 1

                    if meta.get("material_conflict") or (meta.get("recognition_evidence") or {}).get("material_conflict"):
                        g_conflict += 1

                    dno = str(it.get("drawing_no") or "").strip() or "(待确认)"
                    unit_lbl = str(
                        it.get("layout_or_page")
                        or Path(str(it.get("derived_file_path") or "")).name
                        or f"单元#{it['id']}"
                    )
                    if issues:
                        st_disp = " · ".join(issues)
                    elif adm_st == ADMISSION_STATUS_APPROVED and v_st == VOID_STATUS_VALID:
                        st_disp = "已正式入库"
                    elif st == "auto_confirmed":
                        st_disp = "待人工确认入库"
                    else:
                        st_disp = _STATUS_TEXT_CN.get(st, st)

                    type_disp = format_single_type_display(
                        str(it.get("file_format") or ""),
                        bool(it.get("is_countersigned")),
                    )
                    if adm_st == ADMISSION_STATUS_APPROVED and v_st == VOID_STATUS_VALID:
                        op_hint = "已归档" if it.get("organized_status") == "organized" else "已正式入库"
                    elif v_st == VOID_STATUS_CONFIRMED:
                        op_hint = "作废(留暂存区)"
                    elif is_abn:
                        op_hint = "双击前往审核"
                    else:
                        op_hint = "待审核(暂存区)"
                    ch = QTreeWidgetItem([unit_lbl, dno, st_disp, type_disp, op_hint])
                    ch.setData(0, Qt.UserRole, ("unit", int(it["id"])))
                    if st in ("review_blocked", "needs_reconcile", "rejected") or v_st == VOID_STATUS_CONFIRMED:
                        ch.setForeground(2, QBrush(QColor("#B91C1C")))
                    elif is_abn or adm_st != ADMISSION_STATUS_APPROVED:
                        ch.setForeground(2, QBrush(QColor("#B45309")))
                    else:
                        ch.setForeground(2, QBrush(QColor("#15803D")))
                    child_items.append((ch, is_abn))

                # 父级汇总文案（清晰区分源文件与子图数量，未审核前绝不显示「全部已入库」）
                parts: List[str] = []
                if g_blocked:
                    parts.append(f"失败/阻断 {g_blocked}")
                if g_pending:
                    parts.append(f"待审核 {g_pending}")
                if g_void:
                    parts.append(f"作废 {g_void}")
                if g_approved:
                    parts.append(f"已入库 {g_approved}")
                if g_conflict:
                    parts.append(f"材质冲突 {g_conflict}")

                if parts:
                    grp_status = f"共 {len(items)} 张子图（{' · '.join(parts)}）"
                else:
                    grp_status = f"共 {len(items)} 张子图（已正式入库 {g_approved}）"

                src_ext = Path(src_key).suffix.lstrip(".").upper() or "-"
                parent_item = QTreeWidgetItem([src_name, "-", grp_status, src_ext, "可展开查看子图"])
                parent_item.setData(0, Qt.UserRole, ("source", src_key))
                font_p = parent_item.font(0)
                font_p.setBold(True)
                parent_item.setFont(0, font_p)
                if g_blocked:
                    parent_item.setForeground(2, QBrush(QColor("#B91C1C")))
                elif group_abnormal or g_approved < len(items):
                    parent_item.setForeground(2, QBrush(QColor("#B45309")))
                else:
                    parent_item.setForeground(2, QBrush(QColor("#15803D")))

                for ch, _ in child_items:
                    parent_item.addChild(ch)
                self.results_tree.addTopLevelItem(parent_item)

                # 默认规则：含异常展开，全部正常折叠；若用户手动操作过，严格保留用户选择
                should_expand = (
                    self._manual_expand_state[src_key]
                    if src_key in self._manual_expand_state
                    else group_abnormal
                )
                parent_item.setExpanded(should_expand)

            self._batch_failures = extra_failures
            self.result_summary_lbl.setText(
                f"本批处理结果：源文件 {len(grouped)} 个 -> 共拆分 {total_units} 张图纸单元"
                f"（待审核 {pending_cnt} · 已正式入库 {approved_cnt} · 作废留档 {void_cnt+voided_count} · 处理失败 {failed_cnt}）"
            )
            self.view_completed_btn.setEnabled(approved_cnt > 0)
            self.view_completed_btn.setToolTip("查看本批已正式入库的图纸" if approved_cnt else "本批暂无已正式入库图纸")
            self.goto_review_btn.setEnabled(total_units > 0)
            self.goto_review_btn.setText(
                f"下一步：前往审核（{pending_cnt}）" if pending_cnt > 0 else "查看本批审核结果"
            )
            self.result_actions_hint.setText(f"待审核 {pending_cnt} 份；正式入库 {approved_cnt} 份。" + ("暂无正式入库图纸，整理按钮不可用。" if not approved_cnt else "整理前会显示复制与旧副本清理计划。"))
            self.organize_batch_btn.setEnabled(approved_cnt > 0)
            self.organize_batch_btn.setToolTip("先预览复制及旧副本清理计划，再确认执行" if approved_cnt else "本批暂无已正式入库的有效图纸")
            self.view_failures_btn.setVisible(len(extra_failures) > 0)
        finally:
            self._populating_tree = False

    def show_current_report(self):
        from apps.desktop.views.workflow_actions import show_report
        report=getattr(self,'_last_agent_report',None)
        explicit=getattr(self,'_last_ui_report_path',None) or (report.report_md_path or report.report_json_path if report else None)
        show_report(self.ctx,self,explicit=explicit,run_id=self._current_run_id,opener=self.file_opener)

    def organize_output_root(self) -> Path:
        return (self.ctx.sandbox_dir / "整理输出").resolve()

    def organize_current_batch(self) -> Dict[str, Any]:
        if not self._current_run_id or self.ctx.active_library_id is None:
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        rows = self.ctx.db.list_drawings_by_run(self._current_run_id)
        ids = [
            int(r["id"])
            for r in rows
            if str(r.get("admission_status") or "") == ADMISSION_STATUS_APPROVED
            and normalize_void_status(r.get("void_status")) == VOID_STATUS_VALID
        ]
        if not ids:
            self.process_status_lbl.setText("⚠ 本批暂无已人工审核正式入库的有效图纸，请先在「图纸审核」确认入库后再整理。")
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        from apps.desktop.views.workflow_actions import organize_with_preview
        summary=organize_with_preview(self.ctx,self,ids,self.organize_output_root())
        if summary is None:return {"total_targets":0,"organized_count":0,"pending_check_count":0}
        self.process_status_lbl.setText(
            f"✔ 本批整理归档完成：已按图号归档 {summary['organized_count']} 份，"
            f"放入待核对 {summary['pending_check_count']} 份 | 目录: {summary['output_root']}"
        )
        self._refresh_results_tree()
        if self.on_data_changed:
            self.on_data_changed()
        return summary

    def show_failure_details(self) -> None:
        dlg = _FailureDetailDialog(self._batch_failures, parent=self)
        dlg.exec()

    def _handle_view_completed(self) -> None:
        if self._current_run_id and self.on_view_completed is not None:
            self.on_view_completed(self._current_run_id)

    def _handle_goto_review_batch(self) -> None:
        if self._current_run_id and self.on_goto_review_batch is not None:
            self.on_goto_review_batch(self._current_run_id, None)

    # ------------------------------------------------------------------
    # Tab 1: 导入当前图库（严格只读、记忆路径、禁止自动启动解析）
    # ------------------------------------------------------------------

    def _browse_ledger_excel(self) -> None:
        start = self.ledger_excel_edit.text().strip() or str(self.ctx.project_root)
        fp, _ = QFileDialog.getOpenFileName(
            self, "选择当前总账 Excel", start, "Excel 文件 (*.xls *.xlsx *.xlsm)"
        )
        if fp:
            self.ledger_excel_edit.setText(fp)
            self.ctx.db.set_state(self.STATE_KEY_LEDGER_EXCEL, fp)

    def _browse_ledger_dir(self) -> None:
        start = self.ledger_dir_edit.text().strip() or str(self.ctx.project_root)
        d = QFileDialog.getExistingDirectory(self, "选择历史图纸文件夹", start)
        if d:
            self.ledger_dir_edit.setText(d)
            self.ctx.db.set_state(self.STATE_KEY_LEDGER_DIR, d)

    def _refresh_official_destination(self):
        official = self.ctx.official_library_dir
        folder = self.ledger_dir_edit.text().strip()
        try:
            selected = Path(folder).resolve() if folder and Path(folder).is_dir() else None
            mismatch = ledger_index_subdirectory(official, self.ledger_excel_edit.text().strip(), selected)
        except (OSError, ValueError):
            selected = mismatch = None
        text = f"当前正式入库目录  {official}"
        if mismatch is not None:
            text += "\n当前目录是历史图纸文件夹的上一级，请先改到历史图纸文件夹再入库。"
        self.official_destination_lbl.setText(text)
        self.configure_official_btn.setVisible(bool(
            self.on_configure_official_directory and selected is not None and selected != official))

    def _configure_official_destination(self):
        folder = self.ledger_dir_edit.text().strip()
        if self.on_configure_official_directory and folder and Path(folder).is_dir():
            self.on_configure_official_directory(Path(folder).resolve())

    def _load_saved_ledger_info(self) -> None:
        """只从 SQLite 读取保存的路径与最近摘要——绝不在加载或切换时自动解析 Excel/目录。"""
        saved_excel = self.ctx.db.get_state(self.STATE_KEY_LEDGER_EXCEL) or ""
        saved_dir = self.ctx.db.get_state(self.STATE_KEY_LEDGER_DIR) or ""
        latest = self.ctx.db.get_current_ledger_import(
            self.ctx.active_library_id, self.ctx.official_library_dir)

        if not saved_excel and latest:
            saved_excel = str(latest.get("workbook_path") or "")
        if not saved_dir and latest:
            saved_dir = str(latest.get("drawing_dir_path") or "")

        if saved_excel and not self.ledger_excel_edit.text().strip():
            self.ledger_excel_edit.setText(saved_excel)
        if saved_dir and not self.ledger_dir_edit.text().strip():
            self.ledger_dir_edit.setText(saved_dir)
        self._refresh_official_destination()

        if latest:
            upd = str(latest.get("updated_at") or "")[:19].replace("T", " ")
            self.ledger_summary_lbl.setText(
                f"最近更新时间：{upd}  |  Excel 总记录 {latest.get('total_records', 0)} 条  |  "
                f"已匹配 {latest.get('matched_records', 0)} 条  |  待人工确认 {latest.get('manual_confirm_records', 0)} 条  |  "
                f"未找到对应图纸 {latest.get('unmatched_records', 0)} 条"
            )
            self.ledger_detail_lbl.setText(
                f"材质冲突：{latest.get('material_conflict_records', 0)} 条  |  "
                f"重复编号：{latest.get('duplicate_no_records', 0)} 条  |  "
                f"未关联总账文件：{latest.get('unlinked_files_count', 0)} 个  |  "
                f"已提取截面图：{latest.get('images_extracted_count', 0)} 张  |  "
                f"来源总账：{latest.get('workbook_path', '-')}"
            )
            self.goto_query_ledger_btn.setEnabled(True)
        else:
            self.ledger_summary_lbl.setText("暂无当前总账索引记录。")
            self.ledger_detail_lbl.setText("选择历史 Excel 总账与原始图纸目录后，点击「更新历史索引」开始只读建立索引。")
            self.goto_query_ledger_btn.setEnabled(False)

    def start_ledger_import(self) -> bool:
        if self._is_ledger_importing:
            return False
        excel_path = self.ledger_excel_edit.text().strip()
        folder_path = self.ledger_dir_edit.text().strip()
        if not excel_path or not Path(excel_path).is_file():
            self.ledger_status_lbl.setText("⚠ 请选择有效的 Excel 当前总账文件 (.xls/.xlsx)。")
            if self.isVisible():
                QMessageBox.warning(self, "参数不完整", "请选择有效的 Excel 当前总账文件 (.xls/.xlsx)。")
            return False
        if not folder_path or not Path(folder_path).is_dir():
            self.ledger_status_lbl.setText("⚠ 请选择有效的历史图纸文件夹。")
            if self.isVisible():
                QMessageBox.warning(self, "参数不完整", "请选择有效的历史图纸文件夹。")
            return False

        self.ctx.db.set_state(self.STATE_KEY_LEDGER_EXCEL, excel_path)
        self.ctx.db.set_state(self.STATE_KEY_LEDGER_DIR, folder_path)

        self._is_ledger_importing = True
        self.update_ledger_btn.setEnabled(False)
        self.ledger_progress.setVisible(True)
        self.ledger_progress.setValue(5)
        self.ledger_status_lbl.setText("正在后台只读读取 Excel 与扫描历史图纸建立索引（原文件绝不改动）...")
        self.ctx.emit_event(
            "LEDGER_IMPORT_STARTED",
            "开始更新当前图库索引",
            extra={
                "excel_path": excel_path,
                "drawing_dir": folder_path,
                "library_id": self.ctx.active_library_id,
            },
        )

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
        self._ledger_worker = worker
        worker.progressed.connect(self._on_ledger_progress)
        worker.completed.connect(self._on_ledger_completed)
        worker.failed.connect(self._on_ledger_failed)
        worker.finished.connect(self._clear_ledger_worker)
        worker.start()
        return True

    def run_import_blocking(self, excel_path: str | Path, drawing_dir: str | Path) -> Dict[str, Any]:
        """供自动化验证使用：写入路径并触发只读历史索引更新后等待完成。"""
        self.ledger_excel_edit.setText(str(excel_path))
        self.ledger_dir_edit.setText(str(drawing_dir))
        loop = QEventLoop(self)
        holder: Dict[str, Any] = {}

        def _done(res: Any) -> None:
            holder["result"] = res
            loop.quit()

        self.ledger_finished.connect(_done)
        try:
            if self.start_ledger_import() and self._is_ledger_importing:
                loop.exec()
        finally:
            try:
                self.ledger_finished.disconnect(_done)
            except (RuntimeError, TypeError):
                pass
        return holder.get("result") or {}

    def _on_ledger_progress(self, pct: int, msg: str) -> None:
        self.ledger_progress.setValue(max(0, min(100, pct)))
        self.ledger_status_lbl.setText(msg)

    def _on_ledger_completed(self, result: Dict[str, Any]) -> None:
        self._is_ledger_importing = False
        self.update_ledger_btn.setEnabled(True)
        self.ledger_progress.setValue(100)
        self.ledger_progress.setVisible(False)
        stats = result.get("stats") or {}
        cache_hit = bool(result.get("cache_hit"))
        completion = "总账索引命中缓存，已复用" if cache_hit else "当前图库索引更新完成，共读取"
        self.ledger_status_lbl.setText(
            f"✔ {completion} {stats.get('total_records', 0)} 条，"
            f"已匹配 {stats.get('matched_records', 0)} 条，截面图 {stats.get('images_extracted_count', 0)} 张。"
        )
        self.ctx.emit_event(
            "LEDGER_IMPORT_FINISHED",
            "总账索引命中缓存" if cache_hit else "当前图库索引更新完成",
            extra={
                "total_records": stats.get("total_records", 0),
                "matched_records": stats.get("matched_records", 0),
                "images_extracted_count": stats.get("images_extracted_count", 0),
                "cache_hit": cache_hit,
                "workbook_sha256": result.get("workbook_sha256", ""),
                "drawing_dir_signature": result.get("drawing_dir_signature", ""),
                "reused_result": bool(result.get("reused_result")),
                "cache_saved": bool(result.get("cache_saved")),
                "cache_miss_reason": result.get("cache_miss_reason", ""),
            },
        )
        if result.get("cache_write_error"):
            self.ledger_status_lbl.setText(self.ledger_status_lbl.text() + " 缓存保存失败，下次将重新解析。")
            self.ctx.emit_event(
                "LEDGER_CACHE_WRITE_FAILED", "索引导入已完成，但缓存未保存",
                level="WARNING", extra={"error": result["cache_write_error"]},
            )
        self._load_saved_ledger_info()
        from apps.desktop.html_catalog_sync import schedule_html_catalog_publish
        schedule_html_catalog_publish(self.ctx)
        if self.on_data_changed:
            self.on_data_changed()
        self.ledger_finished.emit(result)

    def _on_ledger_failed(self, err: str) -> None:
        self._is_ledger_importing = False
        self.update_ledger_btn.setEnabled(True)
        self.ledger_progress.setVisible(False)
        err_cn = friendly_error(err) or "请检查当前总账文件与图纸目录后重试"
        self.ledger_status_lbl.setText(f"✖ 历史索引更新失败: {err_cn}")
        self.ctx.emit_event(
            "LEDGER_IMPORT_FAILED",
            f"历史索引更新失败：{err}",
            level="ERROR",
            extra={"error": err},
        )
        if self.isVisible():
            QMessageBox.critical(self, "更新历史索引失败", err_cn)
        self.ledger_finished.emit({"error": err})

    def _clear_ledger_worker(self) -> None:
        sender = self.sender()
        w = sender if isinstance(sender, LedgerImportWorker) else self._ledger_worker
        if w is None:
            return
        if w is self._ledger_worker:
            self._ledger_worker = None
        if w.isRunning():
            w.wait(5000)
        w.deleteLater()

    def _handle_view_ledger_query(self) -> None:
        if self.on_view_ledger_in_query is not None:
            self.on_view_ledger_in_query()

    # ------------------------------------------------------------------
    # 生命周期与刷新
    # ------------------------------------------------------------------

    def clear_current_results(self) -> None:
        """清空当前页签展示的本批处理结果（不删库、不删文件，仅重置视图状态）。"""
        self._current_run_id = ""
        self._last_batch_source_paths = []
        self._batch_level_failures = []
        self._batch_failures = []
        self._last_agent_report = None
        self._last_ui_report_path = None
        self._last_completion_status = ""
        try:
            self.ctx.db.set_state(self.STATE_KEY_LAST_RUN_ID, "")
        except Exception:
            pass
        if not self._is_splitting:
            self.process_status_lbl.setText(
                "待处理队列为空：添加图纸文件后点击「开始拆分识别与审校」。"
                if not self._queued_paths
                else f"队列已就绪（{len(self._queued_paths)} 个文件）：点击「开始拆分识别与审校」。"
            )
        self._refresh_results_tree()

    def refresh(self) -> None:
        # 不在冷启动或常规刷新时自动回显历史会话遗留批次，避免“未导入新文件却常驻上次结果”。
        self._refresh_queue_table()
        self._refresh_results_tree()
        self._load_saved_ledger_info()

    def wait_for_background(self, timeout_ms: int = 30000) -> bool:
        ok = True
        for w in (self._split_worker, self._ledger_worker):
            if w is not None and w.isRunning():
                if not w.wait(timeout_ms):
                    ok = False
        return ok
