"""多图库管理、已入库图纸检索与本地文件查看页面。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import friendly_exception, friendly_status
from apps.desktop.views.file_actions import open_or_locate_local_file
from core.database import LOCKED_REVIEW_STATUSES
from modules.drawing_organizer import (
    format_organize_status_label,
    format_single_type_display,
    group_drawings_by_no,
    organize_library_drawings,
)
from modules.void_detector import (
    VOID_STATUS_CONFIRMED,
    VOID_STATUS_SUSPECTED,
    VOID_STATUS_VALID,
    format_void_evidence_summary,
    format_void_status_label,
    normalize_void_status,
    parse_void_evidence,
)


class LibrariesPage(QWidget):
    """支持多图库管理、当前激活图库切换、已入库图纸检索、图号关联分组与自动整理归档。"""

    def __init__(
        self,
        ctx: AppContext,
        on_library_changed: Callable[[], None],
        parent=None,
        *,
        on_data_changed: Optional[Callable[[], None]] = None,
        file_opener: Optional[Callable[[Path], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.on_library_changed = on_library_changed
        self.on_data_changed = on_data_changed
        self.file_opener = file_opener
        self._search_cache: List[Dict[str, Any]] = []
        self._group_cache: List[Dict[str, Any]] = []
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(12)

        title = QLabel("多图库管理与图纸检索")
        title.setObjectName("PageTitle")
        sub = QLabel("管理不同工程项目图库，并按图号、图名、材质与审核状态检索已入库图纸及查看本地文件")
        sub.setObjectName("MutedText")
        root.addWidget(title)
        root.addWidget(sub)

        # 新建图库表单卡片
        create_card = QFrame()
        create_card.setObjectName("Card")
        c_lay = QVBoxLayout(create_card)
        c_lay.setContentsMargins(16, 12, 16, 12)
        c_title = QLabel("新建工程图库")
        c_title.setObjectName("SectionTitle")
        c_lay.addWidget(c_title)

        form_row = QHBoxLayout()
        self.code_edit = QLineEdit()
        self.code_edit.setPlaceholderText("图库编码 (如 GX-BATT-02)")
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("图库名称 (如 电池结构一期图库)")
        self.path_edit = QLineEdit(str(self.ctx.settings.app.data_root or self.ctx.project_root))
        self.path_edit.setPlaceholderText("图库本地路径")
        browse_btn = QPushButton("选择目录")
        browse_btn.clicked.connect(self._browse_dir)
        add_btn = QPushButton("创建图库")
        add_btn.setToolTip("创建图库；目标目录须为空或不存在，防止覆盖既有图纸。")
        add_btn.setObjectName("PrimaryButton")
        add_btn.clicked.connect(self._create_library)

        form_row.addWidget(self.code_edit, 1)
        form_row.addWidget(self.name_edit, 2)
        form_row.addWidget(self.path_edit, 2)
        form_row.addWidget(browse_btn)
        form_row.addWidget(add_btn)
        c_lay.addLayout(form_row)
        root.addWidget(create_card)

        splitter = QSplitter(Qt.Vertical)

        # 图库列表卡片
        list_card = QFrame()
        list_card.setObjectName("Card")
        l_lay = QVBoxLayout(list_card)
        l_lay.setContentsMargins(16, 12, 16, 12)
        l_head = QHBoxLayout()
        l_title = QLabel("已注册图库列表")
        l_title.setObjectName("SectionTitle")
        switch_btn = QPushButton("切换为当前激活图库")
        switch_btn.setToolTip("切换为当前激活图库；只改激活状态，不移动文件。")
        switch_btn.clicked.connect(self._activate_selected)
        l_head.addWidget(l_title)
        l_head.addStretch()
        l_head.addWidget(switch_btn)
        l_lay.addLayout(l_head)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["ID", "图库编码", "图库名称", "根目录路径", "状态", "创建时间"]
        )
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        l_lay.addWidget(self.table)
        splitter.addWidget(list_card)

        # 图库检索与文件查看卡片
        search_card = QFrame()
        search_card.setObjectName("Card")
        s_lay = QVBoxLayout(search_card)
        s_lay.setContentsMargins(16, 12, 16, 12)
        s_lay.setSpacing(8)

        s_head = QHBoxLayout()
        s_title = QLabel("当前图库图纸检索与文件查看")
        s_title.setObjectName("SectionTitle")
        s_head.addWidget(s_title)
        s_head.addStretch()

        self.lib_open_derived_btn = QPushButton("打开拆分图纸")
        self.lib_open_derived_btn.clicked.connect(self.open_selected_derived_file)
        self.lib_locate_source_btn = QPushButton("定位源文件")
        self.lib_locate_source_btn.clicked.connect(self.locate_selected_source_file)
        s_head.addWidget(self.lib_open_derived_btn)
        s_head.addWidget(self.lib_locate_source_btn)
        s_lay.addLayout(s_head)

        s_org_bar = QHBoxLayout()
        s_org_bar.setSpacing(8)
        self.lib_organize_selected_btn = QPushButton("预览选中整理计划")
        self.lib_organize_selected_btn.clicked.connect(self.organize_selected_drawings)
        self.lib_organize_batch_btn = QPushButton("预览正式图纸整理计划")
        self.lib_organize_batch_btn.setObjectName("SecondaryButton")
        self.lib_organize_batch_btn.clicked.connect(self.organize_confirmed_batch)
        self.lib_open_organize_dir_btn = QPushButton("打开整理目录")
        self.lib_open_organize_dir_btn.clicked.connect(self.open_organize_directory)
        self.lib_organize_dir_label = QLabel(f"整理目录: {self.organize_output_root()}")
        self.lib_organize_dir_label.setObjectName("MutedText")
        s_org_bar.addWidget(self.lib_organize_selected_btn)
        s_org_bar.addWidget(self.lib_organize_batch_btn)
        s_org_bar.addWidget(self.lib_open_organize_dir_btn)
        s_org_bar.addWidget(self.lib_organize_dir_label, 1)
        s_lay.addLayout(s_org_bar)

        s_bar = QHBoxLayout()
        self.lib_search_edit = QLineEdit()
        self.lib_search_edit.setPlaceholderText("输入图号、图名、材质或原文件名检索...")
        self.lib_search_edit.returnPressed.connect(self.refresh_search)
        self.lib_search_edit.textChanged.connect(self.refresh_search)

        self.lib_status_filter = QComboBox()
        self.lib_status_filter.addItem("全部状态", "all")
        self.lib_status_filter.addItem("已确认入库", "usable")
        self.lib_status_filter.addItem("已人工确认", "confirmed")
        self.lib_status_filter.addItem("自动预确认", "auto_confirmed")
        self.lib_status_filter.addItem("待审核", "pending_review")
        self.lib_status_filter.addItem("独立校验阻断", "review_blocked")
        self.lib_status_filter.addItem("已作废", "void")
        self.lib_status_filter.currentIndexChanged.connect(self.refresh_search)

        self.lib_void_filter = QComboBox()
        self.lib_void_filter.addItem("全部作废状态", "all")
        self.lib_void_filter.addItem("有效图纸", "valid")
        self.lib_void_filter.addItem("疑似作废", "suspected_void")
        self.lib_void_filter.addItem("已作废（已确认）", "void")
        self.lib_void_filter.addItem("全部作废（疑似+已作废）", "void_any")
        self.lib_void_filter.currentIndexChanged.connect(self.refresh_search)

        self.lib_search_btn = QPushButton("检索")
        self.lib_search_btn.setObjectName("PrimaryButton")
        self.lib_search_btn.clicked.connect(self.refresh_search)

        s_bar.addWidget(self.lib_search_edit, 2)
        s_bar.addWidget(self.lib_status_filter, 1)
        s_bar.addWidget(self.lib_void_filter, 1)
        s_bar.addWidget(self.lib_search_btn)
        s_lay.addLayout(s_bar)

        self.lib_status_banner = QLabel("提示：支持按图号或关键词检索当前激活图库中的所有图纸记录，并与同图号 CAD / PDF / 会签件关联查看。")
        self.lib_status_banner.setObjectName("MutedText")
        s_lay.addWidget(self.lib_status_banner)

        self.view_tabs = QTabWidget()

        # Tab 0：同图号关联聚合视图（CAD / 普通 PDF / 会签 PDF 成组查看）
        group_tab = QWidget()
        g_lay = QVBoxLayout(group_tab)
        g_lay.setContentsMargins(4, 6, 4, 4)
        g_lay.setSpacing(6)

        self.group_table = QTableWidget(0, 9)
        self.group_table.setHorizontalHeaderLabels(
            ["图号", "图纸名称", "文件类型", "文件数量", "整理状态", "关联文件清单", "整理文件夹", "作废状态", "作废依据"]
        )
        self.group_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.group_table.setColumnWidth(0, 140)
        self.group_table.setColumnWidth(1, 140)
        self.group_table.setColumnWidth(2, 118)
        self.group_table.setColumnWidth(3, 68)
        self.group_table.setColumnWidth(4, 88)
        self.group_table.setColumnWidth(6, 200)
        self.group_table.setColumnWidth(7, 88)
        self.group_table.setColumnWidth(8, 160)
        self.group_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.group_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.group_table.verticalHeader().setVisible(False)
        self.group_table.itemSelectionChanged.connect(self._update_group_action_buttons)
        g_lay.addWidget(self.group_table, 1)

        g_act_row = QHBoxLayout()
        self.group_open_cad_btn = QPushButton("查看 CAD")
        self.group_open_cad_btn.clicked.connect(lambda: self.open_group_file("cad"))
        self.group_open_pdf_btn = QPushButton("查看 PDF")
        self.group_open_pdf_btn.clicked.connect(lambda: self.open_group_file("pdf"))
        self.group_open_countersign_btn = QPushButton("查看会签件")
        self.group_open_countersign_btn.clicked.connect(lambda: self.open_group_file("countersign"))
        self.group_open_folder_btn = QPushButton("打开文件夹")
        self.group_open_folder_btn.clicked.connect(self.open_group_folder)
        g_act_row.addWidget(self.group_open_cad_btn)
        g_act_row.addWidget(self.group_open_pdf_btn)
        g_act_row.addWidget(self.group_open_countersign_btn)
        g_act_row.addWidget(self.group_open_folder_btn)
        g_act_row.addStretch()
        g_lay.addLayout(g_act_row)
        self.view_tabs.addTab(group_tab, "按图号关联视图 (CAD/PDF/会签)")

        # Tab 1：单件图纸明细检索（严格保持 0~9 列向后兼容，扩展 10~11 作废列）
        detail_tab = QWidget()
        d_lay = QVBoxLayout(detail_tab)
        d_lay.setContentsMargins(4, 6, 4, 4)
        d_lay.setSpacing(6)

        self.search_table = QTableWidget(0, 12)
        self.search_table.setHorizontalHeaderLabels(
            ["ID", "图号", "图名/名称", "材质", "状态", "格式/位置", "拆分输出路径", "文件类型", "整理状态", "整理路径", "作废状态", "作废依据"]
        )
        self.search_table.horizontalHeader().setSectionResizeMode(9, QHeaderView.Stretch)
        self.search_table.setColumnWidth(0, 46)
        self.search_table.setColumnWidth(1, 120)
        self.search_table.setColumnWidth(2, 120)
        self.search_table.setColumnWidth(3, 88)
        self.search_table.setColumnWidth(4, 110)
        self.search_table.setColumnWidth(5, 104)
        self.search_table.setColumnWidth(6, 170)
        self.search_table.setColumnWidth(7, 78)
        self.search_table.setColumnWidth(8, 82)
        self.search_table.setColumnWidth(10, 84)
        self.search_table.setColumnWidth(11, 160)
        self.search_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.search_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.search_table.verticalHeader().setVisible(False)
        self.search_table.itemSelectionChanged.connect(self._update_search_action_buttons)
        d_lay.addWidget(self.search_table, 1)

        d_act_row = QHBoxLayout()
        self.lib_toggle_countersign_btn = QPushButton("标记/取消会签 PDF")
        self.lib_toggle_countersign_btn.setToolTip("标记或取消某份 PDF 的会签件角色；仅改元数据，不移动文件。")
        self.lib_toggle_countersign_btn.setEnabled(False)
        self.lib_toggle_countersign_btn.clicked.connect(self.toggle_selected_countersign)
        self.lib_confirm_void_btn = QPushButton("确认作废")
        self.lib_confirm_void_btn.setToolTip("确认当前图纸作废：只改业务状态，拆分文件与原始总图都保留。")
        self.lib_confirm_void_btn.setEnabled(False)
        self.lib_confirm_void_btn.clicked.connect(self.confirm_selected_void)
        self.lib_restore_valid_btn = QPushButton("恢复有效")
        self.lib_restore_valid_btn.setToolTip("把已作废图纸恢复为有效；需要重新走审核确认才会正式入库。")
        self.lib_restore_valid_btn.setEnabled(False)
        self.lib_restore_valid_btn.clicked.connect(self.restore_selected_valid)
        d_hint = QLabel("提示：选中单件图纸可切换会签标识，或对作废图纸执行「确认作废 / 恢复有效」。")
        d_hint.setObjectName("MutedText")
        d_act_row.addWidget(self.lib_toggle_countersign_btn)
        d_act_row.addWidget(self.lib_confirm_void_btn)
        d_act_row.addWidget(self.lib_restore_valid_btn)
        d_act_row.addWidget(d_hint, 1)
        d_lay.addLayout(d_act_row)
        self.view_tabs.addTab(detail_tab, "单件图纸明细检索")

        s_lay.addWidget(self.view_tabs, 1)

        splitter.addWidget(search_card)
        splitter.setSizes([190, 360])
        root.addWidget(splitter, 1)

    def _browse_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择图库目录", self.path_edit.text())
        if d:
            self.path_edit.setText(d)

    def _create_library(self) -> None:
        code = self.code_edit.text().strip()
        name = self.name_edit.text().strip()
        root_path = self.path_edit.text().strip()
        if not code or not name or not root_path:
            QMessageBox.warning(self, "输入不完整", "请填写图库编码、图库名称和目录路径。")
            return
        try:
            new_id = self.ctx.db.create_library(code=code, name=name, root_path=root_path)
            self.ctx.active_library_id = new_id
            self.code_edit.clear()
            self.name_edit.clear()
            self.refresh()
            self.on_library_changed()
        except Exception as exc:
            QMessageBox.critical(self, "创建图库失败", friendly_exception(exc))

    def _activate_selected(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        lib_id = int(self.table.item(row, 0).text())
        self.ctx.active_library_id = lib_id
        self.refresh()
        self.on_library_changed()

    def organize_output_root(self) -> Path:
        return (self.ctx.sandbox_dir / "整理输出").resolve()

    def _get_selected_search_record(self) -> Optional[Dict[str, Any]]:
        row = self.search_table.currentRow()
        if 0 <= row < len(self._search_cache):
            return self._search_cache[row]
        return None

    def _get_selected_group_record(self) -> Optional[Dict[str, Any]]:
        row = self.group_table.currentRow()
        if 0 <= row < len(self._group_cache):
            return self._group_cache[row]
        return None

    def _update_group_action_buttons(self) -> None:
        grp = self._get_selected_group_record()
        self.group_open_cad_btn.setEnabled(bool(grp and grp.get("cad_path")))
        self.group_open_pdf_btn.setEnabled(bool(grp and grp.get("pdf_path")))
        self.group_open_countersign_btn.setEnabled(bool(grp and grp.get("countersign_path")))
        self.group_open_folder_btn.setEnabled(bool(grp and grp.get("folder_path")))

    def _update_search_action_buttons(self) -> None:
        rec = self._get_selected_search_record()
        is_locked = bool(rec and str(rec.get("review_status") or "") in LOCKED_REVIEW_STATUSES)
        can_toggle = bool(
            rec
            and str(rec.get("file_format") or "").strip().lower() == "pdf"
            and not is_locked
        )
        self.lib_toggle_countersign_btn.setEnabled(can_toggle)
        if not rec or is_locked:
            self.lib_confirm_void_btn.setEnabled(False)
            self.lib_restore_valid_btn.setEnabled(False)
            return
        v_st = normalize_void_status(rec.get("void_status"))
        self.lib_confirm_void_btn.setEnabled(v_st != VOID_STATUS_CONFIRMED)
        self.lib_restore_valid_btn.setEnabled(v_st != VOID_STATUS_VALID)

    def open_selected_derived_file(self) -> tuple[bool, str]:
        rec = self._get_selected_search_record()
        if not rec:
            msg = "请先在检索结果中选择一条图纸记录"
            self.lib_status_banner.setText(f"⚠ {msg}")
            return False, msg
        ok, msg = open_or_locate_local_file(
            rec.get("derived_file_path", ""),
            locate_in_explorer=False,
            file_opener=self.file_opener,
        )
        self.lib_status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def locate_selected_source_file(self) -> tuple[bool, str]:
        rec = self._get_selected_search_record()
        if not rec:
            msg = "请先在检索结果中选择一条图纸记录"
            self.lib_status_banner.setText(f"⚠ {msg}")
            return False, msg
        ok, msg = open_or_locate_local_file(
            rec.get("source_file_path", ""),
            locate_in_explorer=True,
            file_opener=self.file_opener,
        )
        self.lib_status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def open_group_file(self, kind: str) -> tuple[bool, str]:
        grp = self._get_selected_group_record()
        if not grp:
            msg = "请先在关联视图中选择一组图号"
            self.lib_status_banner.setText(f"⚠ {msg}")
            return False, msg
        key_map = {
            "cad": ("cad_path", "CAD (DWG/DXF)"),
            "pdf": ("pdf_path", "普通 PDF"),
            "countersign": ("countersign_path", "会签件"),
        }
        field, label = key_map.get(kind, ("pdf_path", "文件"))
        target = str(grp.get(field) or "")
        if not target:
            msg = f"当前图号 {grp.get('drawing_no')} 暂未包含 {label}"
            self.lib_status_banner.setText(f"⚠ {msg}")
            return False, msg
        ok, msg = open_or_locate_local_file(
            target,
            locate_in_explorer=False,
            file_opener=self.file_opener,
        )
        self.lib_status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def open_group_folder(self) -> tuple[bool, str]:
        grp = self._get_selected_group_record()
        if not grp:
            msg = "请先在关联视图中选择一组图号"
            self.lib_status_banner.setText(f"⚠ {msg}")
            return False, msg
        folder = str(grp.get("folder_path") or "").strip()
        if not folder:
            msg = "当前图组尚未整理归档，请先点击「整理选中图纸」或「批量整理已确认图纸」"
            self.lib_status_banner.setText(f"⚠ {msg}")
            return False, msg
        ok, msg = open_or_locate_local_file(
            folder,
            locate_in_explorer=False,
            file_opener=self.file_opener,
        )
        self.lib_status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def _collect_organize_target_ids(self) -> List[int]:
        ids: List[int] = []
        if self.view_tabs.currentIndex() == 0:
            sel = self.group_table.selectionModel()
            if sel is not None:
                for idx in sel.selectedRows():
                    r = idx.row()
                    if 0 <= r < len(self._group_cache):
                        for did in self._group_cache[r].get("drawing_ids") or []:
                            if int(did) not in ids:
                                ids.append(int(did))
            if not ids:
                grp = self._get_selected_group_record()
                if grp:
                    ids.extend(int(did) for did in (grp.get("drawing_ids") or []))
            return ids

        sel = self.search_table.selectionModel()
        if sel is not None:
            for idx in sel.selectedRows():
                r = idx.row()
                if 0 <= r < len(self._search_cache):
                    did = int(self._search_cache[r]["id"])
                    if did not in ids:
                        ids.append(did)
        if not ids:
            rec = self._get_selected_search_record()
            if rec:
                ids.append(int(rec["id"]))
        return ids

    def organize_selected_drawings(self) -> Dict[str, Any]:
        if self.ctx.active_library_id is None:
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        target_ids = self._collect_organize_target_ids()
        if not target_ids:
            self.lib_status_banner.setText("⚠ 请先在列表中选择要整理的图号组或单件图纸。")
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        from apps.desktop.views.workflow_actions import organize_with_preview
        eligible=[r['id'] for did in target_ids if (r:=self.ctx.db.get_drawing(did))
                  and r.get('admission_status')=='approved']
        summary=organize_with_preview(self.ctx,self,eligible,self.organize_output_root())
        if summary is None:return {"total_targets":0,"organized_count":0,"pending_check_count":0}
        self.refresh_search()
        self.lib_status_banner.setText(
            f"✔ 整理选中完成：已归档 {summary['organized_count']} 份，"
            f"待核对 {summary['pending_check_count']} 份，"
            f"跳过 {summary['skipped_count']} 份 | 目录: {summary['output_root']}"
        )
        if self.on_data_changed:
            self.on_data_changed()
        return summary

    def organize_confirmed_batch(self) -> Dict[str, Any]:
        if self.ctx.active_library_id is None:
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        from apps.desktop.views.workflow_actions import organize_with_preview
        ids=[r['id'] for r in self.ctx.db.list_official_drawings(self.ctx.active_library_id,limit=5000)]
        summary=organize_with_preview(self.ctx,self,ids,self.organize_output_root())
        if summary is None:return {"total_targets":0,"organized_count":0,"pending_check_count":0}
        self.refresh_search()
        self.lib_status_banner.setText(
            f"✔ 批量整理完成：已归档 {summary['organized_count']} 份，"
            f"未确认入待核对 {summary['pending_check_count']} 份，"
            f"跳过 {summary['skipped_count']} 份 | 目录: {summary['output_root']}"
        )
        if self.on_data_changed:
            self.on_data_changed()
        return summary

    def open_organize_directory(self) -> tuple[bool, str]:
        out_dir = self.organize_output_root()
        self.ctx.safety_guard.assert_writable(out_dir, operation="open_organize_directory")
        ok, msg = open_or_locate_local_file(
            out_dir,
            locate_in_explorer=False,
            file_opener=self.file_opener,
        )
        self.lib_status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def toggle_selected_countersign(self) -> tuple[bool, bool]:
        rec = self._get_selected_search_record()
        if not rec:
            self.lib_status_banner.setText("⚠ 请先在「单件图纸明细检索」页签中选中一条 PDF 记录")
            return False, False
        if str(rec.get("file_format") or "").strip().lower() != "pdf":
            self.lib_status_banner.setText("⚠ 仅 PDF 图纸支持设置会签标识")
            return False, bool(rec.get("is_countersigned"))
        new_flag = not bool(rec.get("is_countersigned"))
        try:
            self.ctx.db.set_drawing_countersign(int(rec["id"]), new_flag)
        except Exception as exc:
            self.lib_status_banner.setText(f"⚠ 切换会签标识失败: {friendly_exception(exc)}")
            return False, bool(rec.get("is_countersigned"))
        self.refresh_search()
        self.lib_status_banner.setText(
            f"✔ 已将图纸 ID={rec['id']} {'标记为会签 PDF' if new_flag else '取消会签标记'}"
        )
        if self.on_data_changed:
            self.on_data_changed()
        return True, new_flag

    def confirm_selected_void(self) -> bool:
        rec = self._get_selected_search_record()
        if not rec:
            self.lib_status_banner.setText("⚠ 请先在「单件图纸明细检索」页签中选中一条图纸记录")
            return False
        try:
            self.ctx.db.confirm_drawing_void(
                int(rec["id"]),
                comment="图库管理页人工确认作废",
                expected_version=int(rec.get("version") or 1),
            )
        except Exception as exc:
            self.lib_status_banner.setText(f"⚠ 确认作废失败: {friendly_exception(exc)}")
            return False
        self.refresh_search()
        self.lib_status_banner.setText(f"✔ 已将图纸 ID={rec['id']} 确认标记为「已作废」")
        if self.on_data_changed:
            self.on_data_changed()
        return True

    def restore_selected_valid(self) -> bool:
        rec = self._get_selected_search_record()
        if not rec:
            self.lib_status_banner.setText("⚠ 请先在「单件图纸明细检索」页签中选中一条作废图纸记录")
            return False
        try:
            next_st = self.ctx.db.restore_drawing_valid(
                int(rec["id"]),
                comment="图库管理页人工恢复有效",
                expected_version=int(rec.get("version") or 1),
            )
        except Exception as exc:
            self.lib_status_banner.setText(f"⚠ 恢复有效失败: {friendly_exception(exc)}")
            return False
        self.refresh_search()
        self.lib_status_banner.setText(f"✔ 已将图纸恢复为「有效」（当前状态：{friendly_status(next_st)}）")
        if self.on_data_changed:
            self.on_data_changed()
        return True

    def refresh_search(self) -> None:
        prev_search_id = None
        prev_rec = self._get_selected_search_record()
        if prev_rec:
            prev_search_id = int(prev_rec["id"])
        prev_group_key = None
        prev_grp = self._get_selected_group_record()
        if prev_grp:
            prev_group_key = str(prev_grp.get("group_key") or "")

        kw = self.lib_search_edit.text().strip()
        st = self.lib_status_filter.currentData()
        v_filter = str(self.lib_void_filter.currentData() or "all") if hasattr(self, "lib_void_filter") else "all"
        statuses = ["confirmed", "auto_confirmed"] if st == "usable" else None
        review_status = None if st in ("all", "usable", None) else str(st)

        rows = self.ctx.db.search_drawings(
            self.ctx.active_library_id,
            keyword=kw,
            review_status=review_status,
            statuses=statuses,
            void_status=None if v_filter == "all" else v_filter,
            limit=500,
        )
        self._search_cache = rows
        self.search_table.blockSignals(True)
        self.search_table.setRowCount(len(rows))
        for r, item in enumerate(rows):
            try:
                meta = json.loads(item.get("metadata_json") or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}
            ev = meta.get("recognition_evidence") or {}
            if not isinstance(ev, dict):
                ev = {}
            mat = ev.get("extracted_material") or meta.get("extracted_material") or (
                "未提取(缺失提示)" if (ev.get("material_missing") or meta.get("material_missing")) else "-"
            )
            title = item.get("drawing_title") or ev.get("extracted_title") or "-"
            type_disp = format_single_type_display(
                str(item.get("file_format") or ""),
                bool(item.get("is_countersigned")),
            )
            org_disp = format_organize_status_label(
                str(item.get("organized_status") or "unorganized")
            )
            v_st = normalize_void_status(item.get("void_status") or meta.get("void_status"))
            v_ev = parse_void_evidence(item.get("void_evidence_json") or meta.get("void_evidence"))
            v_summary = format_void_evidence_summary(v_ev)

            self.search_table.setItem(r, 0, QTableWidgetItem(str(item["id"])))
            self.search_table.setItem(r, 1, QTableWidgetItem(item.get("drawing_no") or "(待确认)"))
            self.search_table.setItem(r, 2, QTableWidgetItem(str(title)))
            self.search_table.setItem(r, 3, QTableWidgetItem(str(mat)))
            self.search_table.setItem(
                r, 4, QTableWidgetItem(friendly_status(str(item.get("review_status") or "")))
            )
            self.search_table.setItem(
                r,
                5,
                QTableWidgetItem(f"{str(item.get('file_format', '')).upper()} | {item.get('layout_or_page', '')}"),
            )
            self.search_table.setItem(r, 6, QTableWidgetItem(str(item.get("derived_file_path") or "")))
            self.search_table.setItem(r, 7, QTableWidgetItem(type_disp))
            self.search_table.setItem(r, 8, QTableWidgetItem(org_disp))
            self.search_table.setItem(r, 9, QTableWidgetItem(str(item.get("organized_path") or "-")))

            v_item = QTableWidgetItem(format_void_status_label(v_st))
            if v_st == VOID_STATUS_SUSPECTED:
                v_item.setForeground(QBrush(QColor("#B45309")))
                v_item.setBackground(QBrush(QColor("#FEF3C7")))
            elif v_st == VOID_STATUS_CONFIRMED:
                v_item.setForeground(QBrush(QColor("#B91C1C")))
                v_item.setBackground(QBrush(QColor("#FEE2E2")))
            else:
                v_item.setForeground(QBrush(QColor("#15803D")))
            self.search_table.setItem(r, 10, v_item)

            v_reason_item = QTableWidgetItem(v_summary)
            if v_summary != "-":
                v_reason_item.setToolTip(v_summary)
            self.search_table.setItem(r, 11, v_reason_item)
        self.search_table.blockSignals(False)

        groups = group_drawings_by_no(rows)
        self._group_cache = groups
        self.group_table.blockSignals(True)
        self.group_table.setRowCount(len(groups))
        for r, grp in enumerate(groups):
            self.group_table.setItem(r, 0, QTableWidgetItem(str(grp["drawing_no"])))
            self.group_table.setItem(r, 1, QTableWidgetItem(str(grp["drawing_title"])))
            self.group_table.setItem(r, 2, QTableWidgetItem(str(grp["type_display"])))
            self.group_table.setItem(r, 3, QTableWidgetItem(str(grp["file_count"])))
            self.group_table.setItem(r, 4, QTableWidgetItem(str(grp["organize_state"])))
            self.group_table.setItem(r, 5, QTableWidgetItem(str(grp["files_summary"])))
            self.group_table.setItem(r, 6, QTableWidgetItem(str(grp["folder_path"] or "-")))

            gv_st = str(grp.get("void_status") or VOID_STATUS_VALID)
            gv_item = QTableWidgetItem(str(grp.get("void_status_label") or format_void_status_label(gv_st)))
            if gv_st == VOID_STATUS_SUSPECTED:
                gv_item.setForeground(QBrush(QColor("#B45309")))
                gv_item.setBackground(QBrush(QColor("#FEF3C7")))
            elif gv_st == VOID_STATUS_CONFIRMED:
                gv_item.setForeground(QBrush(QColor("#B91C1C")))
                gv_item.setBackground(QBrush(QColor("#FEE2E2")))
            else:
                gv_item.setForeground(QBrush(QColor("#15803D")))
            self.group_table.setItem(r, 7, gv_item)

            gr_sum = str(grp.get("void_reason_summary") or "-")
            gr_item = QTableWidgetItem(gr_sum)
            if gr_sum != "-":
                gr_item.setToolTip(gr_sum)
            self.group_table.setItem(r, 8, gr_item)
        self.group_table.blockSignals(False)

        if rows:
            target_s_row = 0
            if prev_search_id is not None:
                for idx, item in enumerate(rows):
                    if int(item["id"]) == prev_search_id:
                        target_s_row = idx
                        break
            self.search_table.selectRow(target_s_row)

        if groups:
            target_g_row = 0
            if prev_group_key is not None:
                for idx, grp in enumerate(groups):
                    if str(grp.get("group_key") or "") == prev_group_key:
                        target_g_row = idx
                        break
            self.group_table.selectRow(target_g_row)

        self._update_group_action_buttons()
        self._update_search_action_buttons()
        self.lib_status_banner.setText(
            f"检索完成：当前激活图库命中 {len(rows)} 条单件图纸，关联聚合 {len(groups)} 组图号。"
        )

    def refresh(self) -> None:
        libs = self.ctx.db.list_libraries()
        self.table.setRowCount(len(libs))
        for r, lib in enumerate(libs):
            is_active = lib["id"] == self.ctx.active_library_id
            status_text = "当前激活" if is_active else friendly_status(str(lib["status"]))
            self.table.setItem(r, 0, QTableWidgetItem(str(lib["id"])))
            self.table.setItem(r, 1, QTableWidgetItem(lib["code"]))
            self.table.setItem(r, 2, QTableWidgetItem(lib["name"]))
            self.table.setItem(r, 3, QTableWidgetItem(lib["root_path"]))
            self.table.setItem(r, 4, QTableWidgetItem(status_text))
            self.table.setItem(r, 5, QTableWidgetItem(lib["created_at"][:19]))
        self.refresh_search()
