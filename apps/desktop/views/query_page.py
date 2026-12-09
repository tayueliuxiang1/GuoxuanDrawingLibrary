"""统一图纸查询工作区（QueryPage）。

合并原「图库列表与管理（按图号关联/单件检索）」与「Excel 当前总账只读查询」：
1. 左侧（~60%）：统一搜索/筛选 + 简洁列表（图号/名称/材质/审核与有效状态/CAD·PDF·会签关联情况），可选轻量卡片视图切换
2. 右侧（~40%）：默认仅显示已提取的 Excel 截面图或已有静态缓存预览图（选中行绝不启动 AutoCAD），
   完整展示材质冲突来源、Excel 原始字段、关联文件（主动点击 CAD 时优先找已有预览缓存，否则走受支持查看方式）及「前往审核」定位联动。
"""

from __future__ import annotations

import json
import ntpath
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QSettings, QSize, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QDoubleValidator, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import friendly_error, friendly_exception
from core.issue_labels import origin_zone_cn, split_location_brief
from core.user_facing_error import UserFacingError
from apps.desktop.views.read_jobs import LatestRead
from apps.desktop.views.review_reads import ReviewReadCache
from apps.desktop.widgets.toast_banner import show_toast
from core.file_cache import file_signature
from time import perf_counter
from apps.desktop.views.file_actions import open_or_locate_local_file
from apps.desktop.views.preview_image import PreviewImageLabel
from core.database import ADMISSION_STATUS_APPROVED
from modules.drawing_identity import normalize_drawing_no
from modules.drawing_organizer import (
    format_organize_status_label,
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

_ROLE_LABELS = {
    "cad": "CAD",
    "pdf": "PDF",
    "countersign": "会签",
    "dwg": "CAD",
    "dxf": "CAD",
}

_REVIEW_CN = {
    "confirmed": "已确认",
    "auto_confirmed": "自动预确认",
    "pending_review": "待审核",
    "reviewing": "审校中",
    "review_blocked": "审校阻断",
    "needs_reconcile": "待人工核对",
    "rejected": "已驳回",
    "void": "已作废",
}


def _parse_meta(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _ledger_row_key(workbook, sheet, row, drawing_no):
    number = normalize_drawing_no(drawing_no or "")
    if not isinstance(workbook, str) or not ntpath.isabs(workbook) or not number:
        return None
    if not isinstance(sheet, str) or not sheet or type(row) is not int or row < 1:
        return None
    return ntpath.normcase(ntpath.normpath(workbook)), sheet, row, number


def _library_ledger_key(entry):
    keys = set()
    for drawing in entry["items"]:
        binding = _parse_meta(drawing.get("metadata_json")).get("ledger_admission")
        if not isinstance(binding, dict):
            return None
        key = _ledger_row_key(binding.get("workbook"), binding.get("sheet"),
                              binding.get("row"), drawing.get("drawing_no"))
        if key is None:
            return None
        keys.add(key)
    return next(iter(keys)) if len(keys) == 1 else None


def _entry_official_paths(entry):
    paths = set()
    for drawing in entry.get("items") or ():
        for col in ("official_file_path", "organized_path", "derived_file_path"):
            raw = str(drawing.get(col) or "").strip()
            if raw:
                paths.add(ntpath.normcase(ntpath.normpath(raw)))
    return paths


def _merge_file_types(*values) -> str:
    """合并图库记录与总账行的文件类别，避免替换后只剩被替换的那一种。

    输出口径与总账「图纸类别」列一致（cad / pdf / 会签版），不要出现 dwg，
    否则同一个图组在查询页和当前总账里会显示成两套叫法。
    """
    roles = set()
    for value in values:
        for token in re.split(r"[+/,，、;；\s]+", str(value or "").lower().strip()):
            if not token:
                continue
            if token in {"dwg", "dxf", "cad"}:
                roles.add("cad")
            elif token == "pdf":
                roles.add("pdf")
            elif "会签" in token or token == "countersign":
                roles.add("countersign")
    return "+".join(label for role, label in
                    (("cad", "cad"), ("pdf", "pdf"), ("countersign", "会签版")) if role in roles)



def _has_conflicting_ledger_binding(entry, workbook, sheet, row, norm_no):
    expected = _ledger_row_key(workbook, sheet, row, norm_no)
    for drawing in entry.get("items") or ():
        binding = _parse_meta(drawing.get("metadata_json")).get("ledger_admission")
        if isinstance(binding, dict) and binding:
            actual = _ledger_row_key(
                binding.get("workbook"), binding.get("sheet"), binding.get("row"), drawing.get("drawing_no")
            )
            if actual is None or expected is None or actual != expected:
                return True
    return False


class _LedgerAuxDialog(QDialog):
    """按需打开的辅助排查弹窗（未关联总账文件 / 嵌图锚点异常），不占用主界面空间。"""

    def __init__(
        self,
        db,
        import_id: int,
        initial_mode: str = "unlinked",
        *,
        file_opener: Optional[Callable[[Path], None]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.import_id = import_id
        self.file_opener = file_opener
        self.setWindowTitle(
            "图库中未关联总账的文件" if initial_mode == "unlinked" else "Excel 嵌图锚点异常明细"
        )
        self.resize(860, 500)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        if initial_mode == "unlinked":
            bar = QHBoxLayout()
            self.kw_edit = QLineEdit()
            self.kw_edit.setPlaceholderText("按文件名、解析图号或原因筛选...")
            self.kw_edit.textChanged.connect(self._reload_unlinked)
            bar.addWidget(self.kw_edit, 1)
            lay.addLayout(bar)

            self.tbl = QTableWidget(0, 6)
            self.tbl.setHorizontalHeaderLabels(
                ["原文件名", "类型", "解析图号", "提取材质", "未关联原因", "操作"]
            )
            self.tbl.verticalHeader().setVisible(False)
            self.tbl.verticalHeader().setDefaultSectionSize(38)
            self.tbl.setEditTriggers(QTableWidget.NoEditTriggers)
            self.tbl.setSelectionBehavior(QTableWidget.SelectRows)
            self.tbl.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
            self.tbl.setColumnWidth(0, 170)
            self.tbl.setColumnWidth(1, 60)
            self.tbl.setColumnWidth(2, 130)
            self.tbl.setColumnWidth(3, 90)
            self.tbl.setColumnWidth(5, 136)
            lay.addWidget(self.tbl, 1)
            self._reload_unlinked()
        else:
            hint = QLabel("以下列示跨多行、无锚点或同格碰撞而未盲目绑定的 Excel 截面图片：")
            hint.setObjectName("MutedText")
            lay.addWidget(hint)
            self.tbl = QTableWidget(0, 6)
            self.tbl.setHorizontalHeaderLabels(
                ["工作表", "嵌图机制", "对象/ID", "锚点行", "位置范围", "说明"]
            )
            self.tbl.verticalHeader().setVisible(False)
            self.tbl.setEditTriggers(QTableWidget.NoEditTriggers)
            self.tbl.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
            lay.addWidget(self.tbl, 1)
            rows = self.db.list_ledger_unmatched_images(self.import_id)
            self.tbl.setRowCount(len(rows))
            for r, it in enumerate(rows):
                img_src_map = {
                    "floating": "浮动嵌图",
                    "dispimg": "单元格嵌图",
                    "wps_dispimg": "单元格嵌图",
                }
                raw_src = str(it.get("image_source") or "")
                self.tbl.setItem(r, 0, QTableWidgetItem(str(it.get("sheet_name") or "")))
                self.tbl.setItem(r, 1, QTableWidgetItem(img_src_map.get(raw_src.lower(), raw_src)))
                self.tbl.setItem(r, 2, QTableWidgetItem(str(it.get("shape_name") or "")))
                self.tbl.setItem(r, 3, QTableWidgetItem(str(it.get("anchor_row") or 0)))
                self.tbl.setItem(r, 4, QTableWidgetItem(str(it.get("row_span") or "")))
                self.tbl.setItem(r, 5, QTableWidgetItem(str(it.get("bind_note") or "")))

    def _reload_unlinked(self) -> None:
        rows = self.db.list_ledger_unlinked_files(
            self.import_id,
            keyword=self.kw_edit.text().strip() if hasattr(self, "kw_edit") else "",
            limit=2000,
        )
        self.tbl.setRowCount(len(rows))
        for r, it in enumerate(rows):
            self.tbl.setItem(r, 0, QTableWidgetItem(str(it.get("file_name") or "")))
            self.tbl.setItem(r, 1, QTableWidgetItem(str(it.get("file_ext") or "")))
            self.tbl.setItem(r, 2, QTableWidgetItem(str(it.get("detected_drawing_no") or "-")))
            self.tbl.setItem(r, 3, QTableWidgetItem(str(it.get("extracted_material") or "-")))
            self.tbl.setItem(r, 4, QTableWidgetItem(str(it.get("reason") or "")))
            fp = str(it.get("file_path") or "")
            wrap = QWidget()
            hl = QHBoxLayout(wrap)
            hl.setContentsMargins(6, 2, 6, 2)
            hl.setSpacing(6)
            btn_style = "padding: 2px 8px; min-height: 0px;"
            b1 = QPushButton("打开")
            b1.setFixedHeight(26)
            b1.setStyleSheet(btn_style)
            b1.clicked.connect(
                lambda _c=False, p=fp: open_or_locate_local_file(
                    p, locate_in_explorer=False, file_opener=self.file_opener
                )
            )
            b2 = QPushButton("定位")
            b2.setFixedHeight(26)
            b2.setStyleSheet(btn_style)
            b2.clicked.connect(
                lambda _c=False, p=fp: open_or_locate_local_file(
                    p, locate_in_explorer=True, file_opener=self.file_opener
                )
            )
            hl.addWidget(b1)
            hl.addWidget(b2)
            self.tbl.setCellWidget(r, 5, wrap)


class _VoidRecordsDialog(QDialog):
    """独立作废图纸记录查看弹窗（仅展示未进入正式库的作废图纸及其暂存文件路径与证据）。"""

    def __init__(
        self,
        db,
        library_id: Optional[int],
        *,
        on_goto_review: Optional[Callable[[int], None]] = None,
        on_restored: Optional[Callable[[], None]] = None,
        file_opener: Optional[Callable[[Path], None]] = None,
        cleanup_service=None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.library_id = library_id
        self.on_goto_review = on_goto_review
        self.on_restored = on_restored
        self.file_opener = file_opener
        self.cleanup_service = cleanup_service
        self._delete_worker = None
        self._delete_result_message = ""
        self.setWindowTitle("作废图纸记录（已隔离于暂存区，未进入正式图库）")
        self.resize(980, 540)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        hint = QLabel(
            "说明：以下作废图纸均未进入正式图库，拆分文件仍保留在待审核暂存目录中并完整保存作废理由与自动识别依据。"
        )
        hint.setObjectName("MutedText")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.select_all_check = QCheckBox("全选")
        self.select_all_check.setVisible(self.cleanup_service is not None)
        self.select_all_check.setToolTip("勾选或取消勾选当前列表中可删除的作废记录")
        self.select_all_check.clicked.connect(self._toggle_all_void_records)
        bar.addWidget(self.select_all_check)
        self.kw_edit = QLineEdit()
        self.kw_edit.setPlaceholderText("按图号、原文件名、图纸名称、作废原因筛选...")
        self.kw_edit.textChanged.connect(self._reload)
        self.count_lbl = QLabel("共 0 条作废记录")
        self.count_lbl.setObjectName("MutedText")
        bar.addWidget(self.kw_edit, 1)
        bar.addWidget(self.count_lbl)
        self.delete_selected_btn = QPushButton("删除所选")
        self.delete_selected_btn.setObjectName("DangerSolidButton")
        self.delete_selected_btn.setToolTip("物理永久删除选中的作废记录与派生文件（不可逆操作）")
        self.delete_selected_btn.setVisible(self.cleanup_service is not None)
        self.delete_selected_btn.clicked.connect(self._delete_void_records)
        bar.addWidget(self.delete_selected_btn)
        lay.addLayout(bar)

        self.tbl = QTableWidget(0, 8)
        self.tbl.setHorizontalHeaderLabels(
            ["勾选", "图号", "拆分文件名", "图纸名称", "作废原因", "自动识别参考", "暂存目录路径", "操作"]
        )
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.verticalHeader().setDefaultSectionSize(38)
        self.tbl.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tbl.setSelectionBehavior(QTableWidget.SelectRows)
        self.tbl.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.tbl.setColumnWidth(0, 52)
        self.tbl.setColumnWidth(1, 120)
        self.tbl.setColumnWidth(2, 160)
        self.tbl.setColumnWidth(3, 130)
        self.tbl.setColumnWidth(5, 150)
        self.tbl.setColumnWidth(6, 180)
        self.tbl.setColumnWidth(7, 210)
        self.tbl.setColumnHidden(0, self.cleanup_service is None)
        self.tbl.itemChanged.connect(self._update_delete_button)
        lay.addWidget(self.tbl, 1)

        self._rows: List[Dict[str, Any]] = []
        self._reload()

    def _reload(self) -> None:
        kw = self.kw_edit.text().strip() if hasattr(self, "kw_edit") else ""
        rows = self.db.list_void_drawings(
            self.library_id,
            include_suspected=False,
            keyword=kw,
            limit=500,
        )
        self._rows = rows
        self.count_lbl.setText(f"共 {len(rows)} 条已作废记录")
        self.count_lbl.setToolTip("")
        # A new filter starts a new selection. Hidden rows must never be deleted.
        with QSignalBlocker(self.tbl):
            self.tbl.setRowCount(0)
            self.tbl.setRowCount(len(rows))
            self._populate_rows(rows)
        self._update_delete_button()

    def _populate_rows(self, rows):
        for r, it in enumerate(rows):
            did = int(it["id"])
            check = QTableWidgetItem()
            if self.cleanup_service is not None and self.cleanup_service.is_deletable_void(it):
                check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                check.setCheckState(Qt.Unchecked)
            else:
                check.setFlags(Qt.NoItemFlags)
            self.tbl.setItem(r, 0, check)
            meta = _parse_meta(it.get("metadata_json"))
            ev = meta.get("recognition_evidence") or {}
            if not isinstance(ev, dict):
                ev = {}
            v_ev = parse_void_evidence(it.get("void_evidence_json") or meta.get("void_evidence"))
            v_sum = format_void_evidence_summary(v_ev)
            cmt = str(v_ev.get("confirm_comment") or "").strip()
            reason_disp = f"{v_sum}（{cmt}）" if cmt and cmt not in v_sum else v_sum

            stg_p = (
                str(it.get("staging_file_path") or "").strip()
                or str(it.get("derived_file_path") or "").strip()
            )
            fname = Path(stg_p).name if stg_p else Path(str(it.get("source_file_path") or "")).name
            ai_mat = str(ev.get("extracted_material") or meta.get("extracted_material") or "-")
            ai_no = str(meta.get("proposed_drawing_no") or it.get("drawing_no") or "-")
            ai_ref = f"图号:{ai_no} | 材质:{ai_mat}"

            self.tbl.setItem(r, 1, QTableWidgetItem(str(it.get("drawing_no") or "(无图号)")))
            self.tbl.setItem(r, 2, QTableWidgetItem(fname or "-"))
            self.tbl.setItem(r, 3, QTableWidgetItem(str(it.get("drawing_title") or "-")))
            r_it = QTableWidgetItem(reason_disp or "已作废")
            r_it.setToolTip(reason_disp or "已作废")
            self.tbl.setItem(r, 4, r_it)
            self.tbl.setItem(r, 5, QTableWidgetItem(ai_ref))
            p_it = QTableWidgetItem(stg_p or "-")
            p_it.setToolTip(stg_p or "-")
            self.tbl.setItem(r, 6, p_it)

            wrap = QWidget()
            hl = QHBoxLayout(wrap)
            hl.setContentsMargins(4, 2, 4, 2)
            hl.setSpacing(4)
            b_open = QPushButton("打开")
            b_open.clicked.connect(
                lambda _c=False, p=stg_p: open_or_locate_local_file(
                    p, locate_in_explorer=False, file_opener=self.file_opener
                )
            )
            b_loc = QPushButton("定位")
            b_loc.clicked.connect(
                lambda _c=False, p=stg_p: open_or_locate_local_file(
                    p, locate_in_explorer=True, file_opener=self.file_opener
                )
            )
            b_rev = QPushButton("去审核")
            b_rev.clicked.connect(lambda _c=False, x=did: self._goto_review(x))
            hl.addWidget(b_open)
            hl.addWidget(b_loc)
            hl.addWidget(b_rev)
            self.tbl.setCellWidget(r, 7, wrap)

    def _checked_void_records(self):
        return [row for index, row in enumerate(self._rows)
                if self.tbl.item(index, 0).checkState() == Qt.Checked]

    def _checkable_void_items(self):
        return [item for index in range(self.tbl.rowCount())
                if (item := self.tbl.item(index, 0)) is not None and item.flags() & Qt.ItemIsUserCheckable]

    def _toggle_all_void_records(self):
        items = self._checkable_void_items()
        state = Qt.Unchecked if all(item.checkState() == Qt.Checked for item in items) else Qt.Checked
        with QSignalBlocker(self.tbl):
            for item in items:
                item.setCheckState(state)
        self._update_delete_button()

    def _update_delete_button(self):
        count = len(self._checked_void_records())
        eligible = len(self._checkable_void_items())
        state = Qt.Unchecked if not count else Qt.Checked if count == eligible else Qt.PartiallyChecked
        with QSignalBlocker(self.select_all_check):
            self.select_all_check.setTristate(state == Qt.PartiallyChecked)
            self.select_all_check.setCheckState(state)
            self.select_all_check.setEnabled(bool(eligible) and self._delete_worker is None)
        self.delete_selected_btn.setText(f"删除所选（{count}）" if count else "删除所选")
        self.delete_selected_btn.setEnabled(bool(count) and self._delete_worker is None
                                            and self.cleanup_service is not None)

    def _delete_void_records(self):
        selected = self._checked_void_records()
        if self._delete_worker is not None or self.cleanup_service is None or not selected:
            return
        try:
            versions = {row["id"]: row["version"] for row in selected}
            checked = set()
            for drawing_id in versions:
                if drawing_id in checked:
                    continue
                group = self.db.get_drawing_group(drawing_id)
                if not group or any(row["library_id"] != self.library_id
                                    or not self.cleanup_service.is_deletable_void(row) for row in group):
                    raise UserFacingError("图纸已变化，或图组里还有未作废成员。")
                if any(row["id"] not in versions for row in group):
                    raise UserFacingError("图组未勾选完整，请清空筛选并勾选全部关联图纸。")
                if any(row["version"] != versions[row["id"]] for row in group):
                    raise UserFacingError("图纸已更新，请重新勾选。")
                checked.update(row["id"] for row in group)
        except Exception as error:
            QMessageBox.warning(self, "无法删除", friendly_exception(error))
            return

        from apps.desktop.views.workflow_actions import confirm_action
        names = "\n".join(f"#{row['id']}  {row['drawing_no'] or '未编号'}" for row in selected)
        summary = (f"永久删除所选 {len(selected)} 条作废记录及其独有的拆分文件、预览缓存。"
                   "操作不可撤销。原始总图保留。")
        if not confirm_action(self, "永久删除作废图纸", summary, names, "永久删除"):
            return
        from apps.desktop.views.workers import FunctionWorker
        self.tbl.setEnabled(False)
        self.kw_edit.setEnabled(False)
        self.select_all_check.setEnabled(False)
        self.delete_selected_btn.setEnabled(False)
        self.count_lbl.setText("正在删除作废记录…")
        worker = FunctionWorker(lambda progress: self.cleanup_service.clear_void_groups(
            self.library_id, versions, progress_cb=lambda _pct, text: progress(text)), self)
        self._delete_worker = worker
        worker.progressed.connect(self.count_lbl.setText)
        worker.completed.connect(self._delete_finished)
        worker.failed.connect(self._delete_failed)
        worker.finished.connect(self._delete_thread_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _delete_finished(self, result):
        summary = f"已删除 {result['deleted_records']} 条记录、{result['deleted_files']} 份派生文件。"
        if result["skipped"]:
            failed = "\n".join(f"#{item['drawing_id']}  {item['reason']}" for item in result["skipped"])
            summary += f" {len(result['skipped'])} 组保留。\n" + failed
        if result["pending_files"]:
            summary = f"有 {result['pending_files']} 份隔离文件等待清理。 " + summary
        self._delete_result_message = summary

    def _delete_failed(self, message):
        self._delete_result_message = ""
        QMessageBox.warning(self, "删除未完成", friendly_error(message))

    def _delete_thread_finished(self):
        self._delete_worker = None
        self.tbl.setEnabled(True)
        self.kw_edit.setEnabled(True)
        self._reload()
        if self._delete_result_message:
            self.count_lbl.setToolTip(self._delete_result_message)
            self.count_lbl.setText(self.count_lbl.text() + f" · {self._delete_result_message.splitlines()[0]}")
        if self.on_restored:
            self.on_restored()

    def done(self, result):
        if self._delete_worker is None:
            super().done(result)

    def _goto_review(self, drawing_id: int) -> None:
        if self.on_goto_review is not None:
            self.accept()
            self.on_goto_review(int(drawing_id))


class QueryPage(QWidget):
    """融合图库检索与当前总账查询的工程图纸统一查询工作区。"""

    def __init__(
        self,
        ctx: AppContext,
        *,
        on_data_changed: Optional[Callable[[], None]] = None,
        on_goto_review: Optional[Callable[[int], None]] = None,
        file_opener: Optional[Callable[[Path], None]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.on_data_changed = on_data_changed
        self.on_goto_review = on_goto_review
        self.file_opener = file_opener

        self._rows_cache: List[Dict[str, Any]] = []
        self._query_page=0
        self._query_page_size=100
        self._query_identity=None
        self._selected_entry: Optional[Dict[str, Any]] = None
        self._active_batch_run_id: str = ""
        self._source_scope = "all"
        self._current_preview_img_path: str = ""
        self._latest_import_id: Optional[int] = None
        self._last_void_dialog: Optional[_VoidRecordsDialog] = None
        self._removal_worker = None

        self._query_entries = []
        self._query_pending = False
        self._refresh_context = True
        self._preview_cache = ReviewReadCache()
        self._preview_reads = LatestRead(self)
        self._thumb_reads = LatestRead(self)
        self._preview_reads.completed.connect(self._accept_preview)
        self._preview_reads.failed.connect(self._preview_failed)
        self._thumb_reads.completed.connect(self._accept_thumbnails)
        self._query_reads = LatestRead(self)
        self._query_reads.completed.connect(self._accept_query)
        self._query_reads.failed.connect(self._query_failed)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.apply_filters)
        self._build_ui()

        # 快捷键：Ctrl+F 聚焦搜索框并全选
        self.find_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        self.find_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.find_shortcut.activated.connect(self._focus_search)

        # 快捷键：Ctrl+C 复制当前选中图号
        self.copy_shortcut = QShortcut(QKeySequence.Copy, self)
        self.copy_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.copy_shortcut.activated.connect(self._copy_current_drawing_no)

        self.refresh()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)

        # 顶部标题与辅助操作
        head = QHBoxLayout()
        t_box = QVBoxLayout()
        t_box.setSpacing(2)
        title = QLabel("图纸查询")
        title.setObjectName("PageTitle")
        sub = QLabel(
            "仅检索已人工审核正式入库的有效图纸与当前总账只读索引；未审核、失败与作废图纸不混入主列表（点击不启动 AutoCAD）"
        )
        sub.setObjectName("MutedText")
        t_box.addWidget(title)
        t_box.addWidget(sub)
        head.addLayout(t_box, 1)

        self.void_records_btn = QPushButton("作废记录 (0)")
        self.void_records_btn.clicked.connect(self.open_void_records_dialog)
        self.remove_drawing_btn = QPushButton("作废 / 移出图库")
        self.remove_drawing_btn.clicked.connect(lambda: self._prepare_removal())
        self.scan_missing_btn = QPushButton("清理失效项")
        self.scan_missing_btn.clicked.connect(lambda: self._prepare_removal(scan=True))
        self.unlinked_btn = QPushButton("未关联文件 (0)")
        self.unlinked_btn.setVisible(False)
        self.unlinked_btn.clicked.connect(lambda: self._open_aux_dialog("unlinked"))
        self.ambiguous_img_btn = QPushButton("嵌图异常 (0)")
        self.ambiguous_img_btn.setVisible(False)
        self.ambiguous_img_btn.clicked.connect(lambda: self._open_aux_dialog("images"))
        self.open_official_dir_btn = QPushButton("打开正式图库")
        self.open_official_dir_btn.setToolTip("打开当前配置的正式入库目录")
        self.open_official_dir_btn.clicked.connect(self.open_official_directory)
        self.open_html_catalog_btn = QPushButton("网页图库查询")
        self.open_html_catalog_btn.setToolTip("根据当前正式入库目录与总账 Excel 生成/刷新型材图库查询.html 并打开")
        self.open_html_catalog_btn.clicked.connect(self.open_html_catalog_query)
        self.refresh_btn = QPushButton("刷新")
        self.refresh_btn.clicked.connect(self.refresh)

        head.addWidget(self.void_records_btn)
        head.addWidget(self.remove_drawing_btn)
        head.addWidget(self.scan_missing_btn)
        head.addWidget(self.unlinked_btn)
        head.addWidget(self.ambiguous_img_btn)
        head.addWidget(self.open_official_dir_btn)
        head.addWidget(self.open_html_catalog_btn)
        head.addWidget(self.refresh_btn)
        root.addLayout(head)

        # 搜索与核心筛选栏
        filter_card = QFrame()
        filter_card.setObjectName("Card")
        fc_lay = QVBoxLayout(filter_card)
        fc_lay.setContentsMargins(12, 10, 12, 10)
        fc_lay.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(8)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索图号 / 模具编号、图纸名称、材质、原文件名...")
        self.search_edit.textChanged.connect(self._schedule_search)
        self.search_edit.returnPressed.connect(self.apply_filters)

        self.status_filter = QComboBox()
        self.status_filter.setMinimumWidth(138)
        self.status_filter.addItem("全部有效状态", "all")
        self.status_filter.addItem("已正式入库 / 已匹配", "ready")
        self.status_filter.addItem("总账待人工确认", "pending")
        self.status_filter.addItem("材质冲突", "material_conflict")
        self.status_filter.addItem("重复编号", "duplicate_no")
        self.status_filter.addItem("未找到图纸 / 异常", "abnormal")
        self.status_filter.currentIndexChanged.connect(self.apply_filters)

        self.material_filter = QComboBox()
        self.material_filter.setMinimumWidth(115)
        self.material_filter.addItem("全部材质", "all")
        self.material_filter.currentIndexChanged.connect(self.apply_filters)

        # 尺寸区间过滤：宽/高 [最小] ~ [最大] mm
        size_validator = QDoubleValidator(0.0, 99999.0, 2, self)
        size_validator.setNotation(QDoubleValidator.StandardNotation)

        self.width_min_edit = QLineEdit()
        self.width_min_edit.setPlaceholderText("最小")
        self.width_min_edit.setFixedWidth(52)
        self.width_min_edit.setValidator(size_validator)
        self.width_min_edit.textChanged.connect(self._schedule_search)
        self.width_min_edit.returnPressed.connect(self.apply_filters)

        self.width_max_edit = QLineEdit()
        self.width_max_edit.setPlaceholderText("最大")
        self.width_max_edit.setFixedWidth(52)
        self.width_max_edit.setValidator(size_validator)
        self.width_max_edit.textChanged.connect(self._schedule_search)
        self.width_max_edit.returnPressed.connect(self.apply_filters)

        self.height_min_edit = QLineEdit()
        self.height_min_edit.setPlaceholderText("最小")
        self.height_min_edit.setFixedWidth(52)
        self.height_min_edit.setValidator(size_validator)
        self.height_min_edit.textChanged.connect(self._schedule_search)
        self.height_min_edit.returnPressed.connect(self.apply_filters)

        self.height_max_edit = QLineEdit()
        self.height_max_edit.setPlaceholderText("最大")
        self.height_max_edit.setFixedWidth(52)
        self.height_max_edit.setValidator(size_validator)
        self.height_max_edit.textChanged.connect(self._schedule_search)
        self.height_max_edit.returnPressed.connect(self.apply_filters)

        size_box = QHBoxLayout()
        size_box.setSpacing(4)
        size_box.addWidget(QLabel("宽:"))
        size_box.addWidget(self.width_min_edit)
        size_box.addWidget(QLabel("~"))
        size_box.addWidget(self.width_max_edit)
        size_box.addWidget(QLabel("高:"))
        size_box.addWidget(self.height_min_edit)
        size_box.addWidget(QLabel("~"))
        size_box.addWidget(self.height_max_edit)
        lbl_unit = QLabel("mm")
        lbl_unit.setObjectName("MutedText")
        size_box.addWidget(lbl_unit)

        self.view_toggle_btn = QPushButton("卡片视图")
        self.view_toggle_btn.setCheckable(True)
        self.view_toggle_btn.toggled.connect(self._toggle_list_mode)

        self.reset_btn = QPushButton("重置")
        self.reset_btn.clicked.connect(self.reset_filters)

        bar.addWidget(self.search_edit, 3)
        self.deep_search_chk=QCheckBox('完整字段搜索')
        self.deep_search_chk.setToolTip('普通搜索只查业务摘要；勾选后同时搜索详细业务字段和识别证据')
        self.deep_search_chk.toggled.connect(self.apply_filters)
        bar.addWidget(self.deep_search_chk)
        bar.addWidget(self.status_filter, 1)
        bar.addWidget(self.material_filter, 1)
        bar.addLayout(size_box)
        bar.addWidget(self.view_toggle_btn)
        bar.addWidget(self.reset_btn)
        fc_lay.addLayout(bar)

        # 从其他页面定向跳转时，显示当前范围和返回入口。
        self.batch_banner = QFrame()
        self.batch_banner.setObjectName("SubCard")
        self.batch_banner.setVisible(False)
        bb_lay = QHBoxLayout(self.batch_banner)
        bb_lay.setContentsMargins(10, 6, 10, 6)
        self.batch_banner_lbl = QLabel("")
        self.batch_banner_lbl.setStyleSheet("color: #1D4ED8; font-weight: 600;")
        clear_batch_btn = QPushButton("显示全部图库")
        clear_batch_btn.clicked.connect(self.clear_query_scope)
        bb_lay.addWidget(self.batch_banner_lbl, 1)
        bb_lay.addWidget(clear_batch_btn)
        fc_lay.addWidget(self.batch_banner)

        root.addWidget(filter_card)

        # 主体 60% 列表 : 40% 详情分栏
        splitter = QSplitter(Qt.Horizontal)

        # --- 左侧图纸列表 (~60%) ---
        left_card = QFrame()
        left_card.setObjectName("Card")
        l_lay = QVBoxLayout(left_card)
        l_lay.setContentsMargins(12, 10, 12, 10)
        l_lay.setSpacing(6)

        l_head = QHBoxLayout()
        self.count_label = QLabel("共命中0条图纸记录")
        self.count_label.setObjectName("MutedText")
        l_head.addWidget(self.count_label, 1)
        l_lay.addLayout(l_head)

        self.list_stack = QStackedWidget()

        self.result_table = QTableWidget(0, 4)
        self.result_table.setHorizontalHeaderLabels(
            ["图号 / 模具编号", "材质", "审核 / 有效状态", "CAD / PDF / 会签情况"]
        )
        self.result_table.verticalHeader().setVisible(False)
        self.result_table.verticalHeader().setDefaultSectionSize(44)
        self.result_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.result_table.setSelectionMode(QTableWidget.ExtendedSelection)
        self.result_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.result_table.setAlternatingRowColors(True)
        self.result_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.result_table.setColumnWidth(1, 105)
        self.result_table.setColumnWidth(2, 155)
        self.result_table.setColumnWidth(3, 150)
        self.result_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.result_table.customContextMenuRequested.connect(self._show_query_table_context_menu)
        self.result_table.itemSelectionChanged.connect(self._on_table_selection_changed)
        self.list_stack.addWidget(self.result_table)

        self.card_list = QListWidget()
        self.card_list.setViewMode(QListWidget.IconMode)
        self.card_list.setResizeMode(QListWidget.Adjust)
        self.card_list.setMovement(QListWidget.Static)
        self.card_list.setIconSize(QSize(136, 92))
        self.card_list.setGridSize(QSize(166, 152))
        self.card_list.setWordWrap(True)
        self.card_list.setSpacing(8)
        self.card_list.currentRowChanged.connect(self._on_card_row_changed)
        self.list_stack.addWidget(self.card_list)

        l_lay.addWidget(self.list_stack, 1)
        page_bar=QHBoxLayout()
        self.previous_page_btn=QPushButton('上一页')
        self.next_page_btn=QPushButton('下一页')
        self.page_label=QLabel('第 1 / 1 页')
        self.previous_page_btn.clicked.connect(lambda:self._change_query_page(-1))
        self.next_page_btn.clicked.connect(lambda:self._change_query_page(1))
        page_bar.addWidget(self.previous_page_btn);page_bar.addWidget(self.page_label);page_bar.addWidget(self.next_page_btn)
        l_lay.addLayout(page_bar)
        splitter.addWidget(left_card)

        # --- 右侧图纸详情面板 (~40%) ---
        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.NoFrame)

        detail_wrap = QWidget()
        detail_wrap.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        d_lay = QVBoxLayout(detail_wrap)
        d_lay.setContentsMargins(6, 0, 2, 0)
        d_lay.setSpacing(10)

        # 1. 头部基础信息与状态
        info_card = QFrame()
        info_card.setObjectName("Card")
        ic_lay = QVBoxLayout(info_card)
        ic_lay.setContentsMargins(14, 12, 14, 12)
        ic_lay.setSpacing(6)

        self.detail_title_lbl = QLabel("请在左侧选择一条图纸记录")
        self.detail_title_lbl.setObjectName("SectionTitle")
        self.detail_title_lbl.setWordWrap(True)
        self.detail_sub_lbl = QLabel("来源: -  |  状态: -")
        self.detail_sub_lbl.setObjectName("MutedText")
        self.detail_sub_lbl.setWordWrap(True)

        self.detail_alert_lbl = QLabel("")
        self.detail_alert_lbl.setObjectName("InlineAlertWarn")
        self.detail_alert_lbl.setWordWrap(True)
        self.detail_alert_lbl.setVisible(False)

        self.detail_mat_lbl = QLabel("材质信息：-")
        self.detail_mat_lbl.setWordWrap(True)

        ic_lay.addWidget(self.detail_title_lbl)
        ic_lay.addWidget(self.detail_sub_lbl)
        ic_lay.addWidget(self.detail_mat_lbl)
        ic_lay.addWidget(self.detail_alert_lbl)

        # 动作条（前往审核 / 整理归档 / 确认重号归属）
        act_row = QHBoxLayout()
        act_row.setSpacing(8)
        self.goto_review_btn = QPushButton("前往审核此图")
        self.goto_review_btn.setObjectName("PrimaryButton")
        self.goto_review_btn.setVisible(False)
        self.goto_review_btn.clicked.connect(self._handle_goto_review)

        self.organize_btn = QPushButton("导出此图整理副本…")
        self.organize_btn.setVisible(False)
        self.organize_btn.clicked.connect(self._organize_current_entry)

        self.confirm_dup_btn = QPushButton("确认此行归属 (仅索引)")
        self.confirm_dup_btn.setObjectName("PrimaryButton")
        self.confirm_dup_btn.setVisible(False)
        self.confirm_dup_btn.clicked.connect(self._confirm_duplicate_ledger_record)

        act_row.addWidget(self.goto_review_btn)
        self.edit_information_btn = QPushButton("编辑信息 / Excel")
        self.edit_information_btn.clicked.connect(self._edit_information)
        act_row.addWidget(self.edit_information_btn)
        act_row.addWidget(self.organize_btn)
        act_row.addWidget(self.confirm_dup_btn)
        act_row.addStretch()
        ic_lay.addLayout(act_row)
        d_lay.addWidget(info_card)

        # 2. 默认静态截面图预览卡（绝不自动启动 AutoCAD）
        preview_card = QFrame()
        preview_card.setObjectName("Card")
        pv_lay = QVBoxLayout(preview_card)
        pv_lay.setContentsMargins(14, 12, 14, 12)
        pv_lay.setSpacing(6)

        pv_head = QHBoxLayout()
        self.preview_title_lbl = QLabel("截面图 / 静态预览")
        self.preview_title_lbl.setWordWrap(True)
        self.preview_title_lbl.setObjectName("SectionTitle")
        self.open_preview_img_btn = QPushButton("查看大图")
        self.open_preview_img_btn.setEnabled(False)
        self.open_preview_img_btn.clicked.connect(self.open_current_preview_image)
        pv_head.addWidget(self.preview_title_lbl)
        pv_head.addStretch()
        pv_head.addWidget(self.open_preview_img_btn)
        pv_lay.addLayout(pv_head)

        self.detail_image_lbl = PreviewImageLabel("未选择图纸记录")
        self.detail_image_lbl.setAlignment(Qt.AlignCenter)
        self.detail_image_lbl.setMinimumHeight(190)
        self.detail_image_lbl.setStyleSheet(
            "background-color: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 6px; color: #64748B;"
        )
        self.detail_image_note_lbl = QLabel("")
        self.detail_image_note_lbl.setObjectName("MutedText")
        self.detail_image_note_lbl.setWordWrap(True)
        pv_lay.addWidget(self.detail_image_lbl)
        pv_lay.addWidget(self.detail_image_note_lbl)
        d_lay.addWidget(preview_card)

        # 3. 关联 CAD / PDF / 会签文件卡
        files_card = QFrame()
        files_card.setObjectName("Card")
        fl_lay = QVBoxLayout(files_card)
        fl_lay.setContentsMargins(14, 12, 14, 12)
        fl_lay.setSpacing(6)

        f_head = QHBoxLayout()
        f_title = QLabel("关联图纸文件 (CAD / PDF / 会签)")
        f_title.setObjectName("SectionTitle")
        f_hint = QLabel("点击 CAD 可优先加载静态预览缓存")
        f_hint.setObjectName("MutedText")
        f_head.addWidget(f_title)
        f_head.addStretch()
        f_head.addWidget(f_hint)
        fl_lay.addLayout(f_head)

        self.links_table = QTableWidget(0, 4)
        self.links_table.setHorizontalHeaderLabels(["类别", "文件名", "材质/备注", "操作"])
        self.links_table.verticalHeader().setVisible(False)
        self.links_table.verticalHeader().setDefaultSectionSize(36)
        self.links_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.links_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.links_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.links_table.setColumnWidth(0, 68)
        self.links_table.setColumnWidth(2, 110)
        self.links_table.setColumnWidth(3, 160)
        self.links_table.setMinimumHeight(130)
        self.links_table.cellDoubleClicked.connect(self._on_link_double_clicked)
        fl_lay.addWidget(self.links_table)

        self.action_feedback_lbl = QLabel("")
        self.action_feedback_lbl.setObjectName("MutedText")
        self.action_feedback_lbl.setWordWrap(True)
        fl_lay.addWidget(self.action_feedback_lbl)
        d_lay.addWidget(files_card)

        # 4. 详细字段 / 兄弟重号明细卡
        self.extra_card = QFrame()
        self.extra_card.setObjectName("Card")
        ex_lay = QVBoxLayout(self.extra_card)
        ex_lay.setContentsMargins(14, 12, 14, 12)
        ex_lay.setSpacing(6)
        self.extra_title_lbl = QLabel("Excel 总账业务字段 / 扩展信息")
        self.extra_title_lbl.setWordWrap(True)
        self.extra_title_lbl.setObjectName("SectionTitle")
        ex_lay.addWidget(self.extra_title_lbl)

        self.raw_fields_table = QTableWidget(0, 2)
        self.raw_fields_table.setHorizontalHeaderLabels(["字段", "取值"])
        self.raw_fields_table.verticalHeader().setVisible(False)
        self.raw_fields_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.raw_fields_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.raw_fields_table.setColumnWidth(0, 130)
        self.raw_fields_table.setMinimumHeight(165)
        ex_lay.addWidget(self.raw_fields_table)
        d_lay.addWidget(self.extra_card)
        d_lay.addStretch()

        right_scroll.setWidget(detail_wrap)
        splitter.addWidget(right_scroll)
        self.splitter = splitter
        self.splitter.setSizes([660, 440])
        from core.startup import create_app_qsettings

        settings = create_app_qsettings()
        saved_state = settings.value("query_splitter_state")
        if saved_state:
            self.splitter.restoreState(saved_state)
        root.addWidget(self.splitter, 1)

    # ------------------------------------------------------------------
    # 对外联动入口
    # ------------------------------------------------------------------

    def set_search_and_refresh(
        self,
        keyword: str = "",
        *,
        source_scope: Optional[str] = None,
        status_key: Optional[str] = None,
        agent_run_id: str = "",
        reset_existing_filters: bool = False,
    ) -> None:
        if reset_existing_filters:
            for widget in (self.status_filter, self.material_filter):
                was_blocked = widget.blockSignals(True)
                widget.setCurrentIndex(0)
                widget.blockSignals(was_blocked)
        self._active_batch_run_id = agent_run_id.strip()
        self._source_scope = source_scope if source_scope in ("library", "ledger") else "all"
        if self._active_batch_run_id:
            self.batch_banner_lbl.setText("当前正在查看最近一次导入批次的图纸结果")
        elif self._source_scope == "ledger":
            self.batch_banner_lbl.setText("正在查看当前总账")
        elif self._source_scope == "library":
            self.batch_banner_lbl.setText("正在查看正式图库")
        else:
            self.batch_banner_lbl.clear()
        self.batch_banner.setVisible(bool(self._active_batch_run_id) or self._source_scope != "all")

        self.search_edit.blockSignals(True)
        self.search_edit.setText(keyword)
        self.search_edit.blockSignals(False)

        if status_key is not None:
            idx = self.status_filter.findData(status_key)
            if idx >= 0:
                self.status_filter.blockSignals(True)
                self.status_filter.setCurrentIndex(idx)
                self.status_filter.blockSignals(False)

        self.refresh()

    def clear_query_scope(self) -> None:
        self._active_batch_run_id = ""
        self._source_scope = "all"
        self.batch_banner.setVisible(False)
        self.refresh()

    def reset_filters(self) -> None:
        self._active_batch_run_id = ""
        self._source_scope = "all"
        self.batch_banner.setVisible(False)
        for w in (
            self.search_edit,
            self.status_filter,
            self.material_filter,
            self.width_min_edit,
            self.width_max_edit,
            self.height_min_edit,
            self.height_max_edit,
        ):
            w.blockSignals(True)
        self.search_edit.clear()
        self.status_filter.setCurrentIndex(0)
        self.material_filter.setCurrentIndex(0)
        self.width_min_edit.clear()
        self.width_max_edit.clear()
        self.height_min_edit.clear()
        self.height_max_edit.clear()
        for w in (
            self.search_edit,
            self.status_filter,
            self.material_filter,
            self.width_min_edit,
            self.width_max_edit,
            self.height_min_edit,
            self.height_max_edit,
        ):
            w.blockSignals(False)
        self.apply_filters()

    def _toggle_list_mode(self, card_mode: bool) -> None:
        self.list_stack.setCurrentIndex(1 if card_mode else 0)
        self.view_toggle_btn.setText("表格视图" if card_mode else "卡片视图")
        if card_mode:
            self._load_thumbnails()
        else:
            self._thumb_reads.invalidate()

    # ------------------------------------------------------------------
    # 数据加载与统一聚合查询
    # ------------------------------------------------------------------

    def refresh(self) -> None:
        self._refresh_context = True
        self.apply_filters()

    def invalidate_reads(self):
        self._search_timer.stop()
        self._query_reads.invalidate()
        self._preview_reads.invalidate()
        self._thumb_reads.invalidate()
        self._clear_detail()
        self._set_query_pending()
        self._refresh_context = True
        self._query_entries = []

    def prepare_close(self):
        if hasattr(self, "splitter"):
            from core.startup import create_app_qsettings

            settings = create_app_qsettings()
            settings.setValue("query_splitter_state", self.splitter.saveState())
        self._search_timer.stop()
        self._query_reads.close()
        self._preview_reads.close()
        self._thumb_reads.close()

    def _schedule_search(self):
        self._set_query_pending()
        # Invalidate immediately, including the 250 ms before the new read starts.
        self._query_reads.invalidate()
        self._search_timer.start()

    def _set_query_pending(self):
        self._query_pending = True
        self.result_table.setEnabled(False)
        self.card_list.setEnabled(False)
        self.previous_page_btn.setEnabled(False)
        self.next_page_btn.setEnabled(False)

    def _query_request(self):
        def _parse_f(edit: QLineEdit) -> Optional[float]:
            t = edit.text().strip()
            if not t:
                return None
            try:
                return float(t)
            except ValueError:
                return None

        return dict(
            library_id=self.ctx.active_library_id,
            official_dir=self.ctx.official_library_dir,
            keyword=self.search_edit.text().strip(),
            source=self._source_scope,
            status=str(self.status_filter.currentData() or 'all'),
            material=str(self.material_filter.currentData() or 'all'),
            batch=self._active_batch_run_id,
            deep=self.deep_search_chk.isChecked(),
            width_min=_parse_f(self.width_min_edit),
            width_max=_parse_f(self.width_max_edit),
            height_min=_parse_f(self.height_min_edit),
            height_max=_parse_f(self.height_max_edit),
            refresh_context=self._refresh_context,
        )

    def _collect_query(self, request):
        from core.query_repository import drawing_overviews
        request = dict(request)
        db = self.ctx.db
        latest = db.get_current_ledger_import(request['library_id'], request['official_dir'])
        request['latest_id'] = int(latest['id']) if latest else None
        request['latest_workbook'] = str(latest.get('workbook_path') or '') if latest else ''
        context = None
        if request['refresh_context']:
            official = drawing_overviews(db, request['library_id'])
            request['official_snapshot'] = official
            mats = set(db.list_ledger_materials(request['latest_id'])) if latest else set()
            for row in official:
                meta = _parse_meta(row.get('metadata_json'))
                ev = meta.get('recognition_evidence') or {}
                material = str(meta.get('manual_confirmed_material',
                    (ev.get('extracted_material') if isinstance(ev, dict) else '')
                    or meta.get('extracted_material') or '')).strip()
                if material:
                    mats.add(material)
            if request['material'] != 'all' and request['material'] not in mats:
                request['material'] = 'all'
            void_count = len(db.list_void_drawings(request['library_id'], include_suspected=False, limit=500))
            context = (latest, sorted(mats), void_count)
        return dict(entries=self._build_unified_entries(request), context=context,
                    latest_id=request['latest_id'], request=request)

    def _accept_query(self, key, result, elapsed_ms):
        if key['library_id'] != self.ctx.active_library_id:
            return
        started = perf_counter()
        self._latest_import_id = result['latest_id']
        if result['context'] is not None:
            latest, mats, void_count = result['context']
            self._refresh_context = False
            for button, field, label in (
                (self.unlinked_btn, 'unlinked_files_count', '未关联文件'),
                (self.ambiguous_img_btn, 'ambiguous_images_count', '嵌图异常')):
                count = int((latest or {}).get(field) or 0)
                button.setText(f'{label} ({count})')
                button.setVisible(count > 0)
            self.void_records_btn.setText(f'作废记录 ({void_count})')
            self.material_filter.blockSignals(True)
            self.material_filter.clear()
            self.material_filter.addItem('全部材质', 'all')
            for material in mats:
                self.material_filter.addItem(material, material)
            index = self.material_filter.findData(result['request']['material'])
            self.material_filter.setCurrentIndex(max(0, index))
            self.material_filter.blockSignals(False)
        identity = tuple(
            result['request'][k]
            for k in (
                'library_id', 'keyword', 'source', 'status', 'material', 'batch', 'deep',
                'width_min', 'width_max', 'height_min', 'height_max'
            )
        )
        if identity != self._query_identity:
            self._query_page = 0
        self._query_identity = identity
        self._query_entries = result['entries']
        self._query_pending = False
        self.result_table.setEnabled(True)
        self.card_list.setEnabled(True)
        self._render_entries()
        self.ctx.emit_event('PERFORMANCE', '图纸查询完成', extra={
            'background_ms': elapsed_ms, 'ui_ms': round((perf_counter()-started)*1000,1),
            'record_count': len(self._query_entries)})

    def _query_failed(self, key, message):
        if key['library_id'] == self.ctx.active_library_id:
            self.count_label.setText(f'查询失败：{message}；可重新搜索或刷新')

    def _build_unified_entries(self, request) -> List[Dict[str, Any]]:
        from core.query_repository import drawing_overviews,ledger_overviews
        kw = request['keyword']
        kw_low = kw.lower()
        src_scope = request['source']
        st_key = request['status']
        mat_key = request['material']

        entries: List[Dict[str, Any]] = []

        # 1. 加载当前工作图库正式入库记录（严格门禁：仅限 admission_status='approved' 且 void_status='valid'）
        w_min = request.get('width_min')
        w_max = request.get('width_max')
        h_min = request.get('height_min')
        h_max = request.get('height_max')
        has_dim = any(v is not None for v in (w_min, w_max, h_min, h_max))

        all_official = request.get('official_snapshot')
        if all_official is None:
            all_official = drawing_overviews(
                self.ctx.db, request['library_id'],
                width_min=w_min, width_max=w_max, height_min=h_min, height_max=h_max
            )
        elif has_dim:
            from core.query_repository import matches_dimension_filter
            all_official = [r for r in all_official if matches_dimension_filter(r, w_min, w_max, h_min, h_max)]

        if kw:
            lib_rows_all = drawing_overviews(
                self.ctx.db, request['library_id'], kw, request['deep'],
                width_min=w_min, width_max=w_max, height_min=h_min, height_max=h_max
            )
            matched_ids = {row['id'] for row in lib_rows_all}
            for row in lib_rows_all:
                matched_ids.update((_parse_meta(row.get('metadata_json')).get('admission_group') or {}).get('member_ids', []))
            lib_rows_all = [row for row in all_official if row['id'] in matched_ids]
        else:
            lib_rows_all = all_official

        if request['batch']:
            lib_rows_all = [row for row in lib_rows_all if row['agent_run_id'] == request['batch']]
        # 建立 图号 -> 正式/关联 drawings 映射，方便当前总账条目直达审核
        by_dno_drawings: Dict[str, List[Dict[str, Any]]] = {}
        for dr in all_official:
            dn = str(dr.get("drawing_no") or "").strip().upper()
            if dn:
                by_dno_drawings.setdefault(dn, []).append(dr)
        with self.ctx.db.connect() as conn:
            fallback=[dict(row) for row in conn.execute("SELECT id,drawing_no,void_status FROM drawings WHERE library_id=? AND admission_status!='superseded'",(request['library_id'],))]
        for dr in fallback:
            dn = str(dr.get("drawing_no") or "").strip().upper()
            if dn and dn not in by_dno_drawings and normalize_void_status(dr.get("void_status")) != VOID_STATUS_CONFIRMED:
                by_dno_drawings.setdefault(dn, []).append(dr)

        if src_scope in ("all", "library"):
            groups = group_drawings_by_no(lib_rows_all)
            rows_by_id = {int(r["id"]): r for r in lib_rows_all}

            for grp in groups:
                # 若 group 为 __UNCONFIRMED__ 且有多件不同未确认件，逐件列出避免混淆
                if grp["group_key"] == "__UNCONFIRMED__":
                    sub_lists = [[rows_by_id[did]] for did in grp["drawing_ids"] if did in rows_by_id]
                else:
                    sub_lists = [[rows_by_id[did] for did in grp["drawing_ids"] if did in rows_by_id]]

                for items in sub_lists:
                    if not items:
                        continue
                    rep = items[0]
                    is_single_unconf = grp["group_key"] == "__UNCONFIRMED__"
                    dno_disp = (
                        f"待确认 ({Path(str(rep.get('source_file_path') or '')).name or '未命名'})"
                        if is_single_unconf
                        else str(grp["drawing_no"])
                    )
                    title_disp = str(
                        (rep.get("drawing_title") or "-") if is_single_unconf else (grp["drawing_title"] or "-")
                    )

                    # 收集材质与冲突、作废、审核状态
                    mat_list: List[str] = []
                    has_mat_conflict = False
                    mat_conflict_detail = ""
                    mat_sources: List[str] = []
                    statuses: List[str] = []
                    v_statuses: List[str] = []
                    void_reasons: List[str] = []
                    preview_img = ""
                    files_payload: List[Dict[str, Any]] = []

                    for it in items:
                        meta = _parse_meta(it.get("metadata_json"))
                        ev = meta.get("recognition_evidence") or {}
                        if not isinstance(ev, dict):
                            ev = {}
                        ext_m = str(
                            meta.get("manual_confirmed_material", ev.get("extracted_material") or meta.get("extracted_material") or "")
                        ).strip()
                        if ext_m and ext_m not in mat_list:
                            mat_list.append(ext_m)
                        if ev.get("material_conflict") or meta.get("material_conflict"):
                            has_mat_conflict = True
                        vars_list = ev.get("material_variants") or meta.get("material_variants") or []
                        if len(vars_list) > 1:
                            has_mat_conflict = True
                            mat_conflict_detail = f"CAD/技术要求多处材质不一致: {', '.join(str(x) for x in vars_list)}"
                        for mo in meta.get("material_observations") or ev.get("material_observations") or []:
                            if isinstance(mo, dict):
                                zone_cn = origin_zone_cn(str(mo.get("origin_zone") or ""))
                                src_s = f"[{zone_cn}] {mo.get('raw_value', '')}"
                                if src_s not in mat_sources:
                                    mat_sources.append(src_s)

                        statuses.append(str(it.get("review_status") or "pending_review"))
                        v_st = normalize_void_status(it.get("void_status") or meta.get("void_status"))
                        v_statuses.append(v_st)
                        if v_st != VOID_STATUS_VALID:
                            v_ev = parse_void_evidence(it.get("void_evidence_json") or meta.get("void_evidence"))
                            v_sum = format_void_evidence_summary(v_ev)
                            if v_sum and v_sum != "-" and v_sum not in void_reasons:
                                void_reasons.append(v_sum)

                        sec_img = str(it.get("section_image_path") or "").strip()
                        if not preview_img and sec_img and Path(sec_img).is_file():
                            preview_img = sec_img

                        fmt = str(it.get("file_format") or "").lower()
                        is_cs = bool(it.get("is_countersigned"))
                        role = "会签" if (fmt == "pdf" and is_cs) else ("CAD" if fmt in ("dwg", "dxf") else "PDF")
                        fpath = ""
                        for cand_col in ("official_file_path", "organized_path", "derived_file_path", "source_file_path"):
                            cand_p = str(it.get(cand_col) or "").strip()
                            if cand_p and Path(cand_p).is_file():
                                fpath = cand_p
                                break
                        if not fpath:
                            fpath = (
                                str(it.get("official_file_path") or "").strip()
                                or str(it.get("organized_path") or "").strip()
                                or str(it.get("derived_file_path") or it.get("source_file_path") or "")
                            )
                        files_payload.append(
                            {
                                "role": role,
                                "file_name": Path(fpath).name if fpath else Path(str(it.get("source_file_path") or "")).name,
                                "file_path": fpath,
                                "official_file_path": str(it.get("official_file_path") or ""),
                                "source_path": str(it.get("source_file_path") or ""),
                                "file_format": fmt,
                                "material": ext_m or "-",
                                "conflict": has_mat_conflict,
                                "preview_png": sec_img,
                                "drawing_id": int(it["id"]),
                                "note": f"已正式入库 | 位置: {split_location_brief(str(it.get('layout_or_page') or '')) or '-'} | {format_organize_status_label(str(it.get('organized_status') or 'unorganized'))}",
                            }
                        )

                    mat_disp = ", ".join(mat_list) if mat_list else "-"
                    # 统一状态判定
                    is_pending = any(s in ("pending_review", "reviewing", "needs_reconcile") for s in statuses)
                    is_blocked = any(s == "review_blocked" for s in statuses)
                    if VOID_STATUS_CONFIRMED in v_statuses:
                        void_disp = "已作废"
                    elif VOID_STATUS_SUSPECTED in v_statuses:
                        void_disp = "疑似作废"
                    else:
                        void_disp = "有效"

                    if is_blocked:
                        rev_disp = "审校阻断"
                    elif is_pending:
                        rev_disp = "待审核"
                    elif all(s == "confirmed" for s in statuses):
                        rev_disp = "已确认"
                    elif all(s in ("confirmed", "auto_confirmed") for s in statuses):
                        rev_disp = "自动预确认"
                    elif any(s == "rejected" for s in statuses):
                        rev_disp = "已驳回"
                    else:
                        rev_disp = _REVIEW_CN.get(statuses[0], statuses[0])

                    status_combined = f"{rev_disp} · {void_disp}"
                    type_disp = (
                        files_payload[0]["role"].lower()
                        if is_single_unconf and files_payload
                        else str(grp.get("type_display") or "-")
                    )

                    # 过滤判定（批次模式保留搜索关键字筛选，支持归一化容错）
                    if kw:
                        norm_kw = re.sub(r"[\s_\-—]+", "", kw).upper()
                        raw_hay = f"{dno_disp} {title_disp} {mat_disp} {' '.join(f['file_name'] for f in files_payload)}"
                        norm_hay = re.sub(r"[\s_\-—]+", "", raw_hay).upper()
                        if norm_kw not in norm_hay and kw_low not in raw_hay.lower():
                            continue
                    if mat_key != "all" and mat_key not in mat_list:
                        continue
                    if st_key == "ready" and (is_pending or is_blocked or void_disp != "有效"):
                        continue
                    elif st_key == "pending" and not is_pending:
                        continue
                    elif st_key == "material_conflict" and not has_mat_conflict:
                        continue
                    elif st_key == "void_any" and void_disp == "有效":
                        continue
                    elif st_key == "duplicate_no":
                        continue
                    elif st_key == "abnormal" and not (is_blocked or is_single_unconf):
                        continue

                    # 优先跳转给审核的目标 drawing_id（优先待审/疑似作废件）
                    pref_id = int(items[0]["id"])
                    for it in items:
                        if str(it.get("review_status") or "") in ("pending_review", "review_blocked", "needs_reconcile") or normalize_void_status(it.get("void_status")) == VOID_STATUS_SUSPECTED:
                            pref_id = int(it["id"])
                            break

                    entries.append(
                        {
                            "entry_type": "library",
                            "entry_key": f"lib:{grp['group_key']}:{pref_id}",
                            "drawing_no": dno_disp,
                            "title": title_disp,
                            "material": mat_disp,
                            "has_material_conflict": has_mat_conflict,
                            "material_conflict_detail": mat_conflict_detail,
                            "material_sources": mat_sources,
                            "status_text": status_combined,
                            "status_severity": (
                                "danger"
                                if (void_disp != "有效" or has_mat_conflict or is_blocked)
                                else ("warn" if is_pending else "ok")
                            ),
                            "type_display": type_disp,
                            "preview_image_path": preview_img,
                            "preview_source_note": "本地静态缓存预览图（未调用 AutoCAD）" if preview_img else "",
                            "files": files_payload,
                            "drawing_ids": [int(x["id"]) for x in items],
                            "target_review_drawing_id": pref_id,
                            "organize_state": str(grp.get("organize_state") or ""),
                            "void_disp": void_disp,
                            "void_reasons": void_reasons,
                            "items": items,
                        }
                    )

        # 2. 加载当前总账只读记录（非批次聚焦时显示）
        if not request['batch'] and src_scope in ("all", "ledger") and request['latest_id'] is not None:
            bound_entries = {}
            path_to_entries: Dict[str, List[Dict[str, Any]]] = {}
            record_links: Dict[int, set[str]] = {}
            if src_scope == "all":
                for entry in entries:
                    key = _library_ledger_key(entry)
                    if key is not None:
                        bound_entries.setdefault(key, []).append(entry)
                    for fp in _entry_official_paths(entry):
                        path_to_entries.setdefault(fp, []).append(entry)
                if path_to_entries:
                    try:
                        with self.ctx.db.connect() as conn:
                            for rec_id, fp_raw in conn.execute(
                                "SELECT record_id, file_path FROM ledger_file_links WHERE import_id=?",
                                (request['latest_id'],),
                            ):
                                fp = str(fp_raw or "").strip()
                                if fp:
                                    record_links.setdefault(int(rec_id), set()).add(
                                        ntpath.normcase(ntpath.normpath(fp))
                                    )
                    except Exception:
                        record_links = {}
            led_rows = ledger_overviews(
                self.ctx.db, request['latest_id'], mat_key, request['deep'],
                width_min=w_min, width_max=w_max, height_min=h_min, height_max=h_max
            )
            for rec in led_rows:
                raw_no = str(rec.get("raw_drawing_no") or "").strip()
                norm_no = str(rec.get("normalized_drawing_no") or "").strip().upper()
                title_disp = str(rec.get("drawing_title") or rec.get("profile_type") or "-")
                mat_disp = str(rec.get("material") or "-")
                match_st = str(rec.get("match_status") or "未找到对应图纸")
                has_dup = bool(rec.get("has_duplicate_no"))
                has_mc = bool(rec.get("has_material_conflict"))

                if kw:
                    norm_kw = re.sub(r"[\s_\-—]+", "", kw).upper()
                    raw_hay = (
                        f"{raw_no} {norm_no} {title_disp} {mat_disp} "
                        f"{rec.get('project_no', '')} {rec.get('raw_fields_json', '')}"
                    )
                    norm_hay = re.sub(r"[\s_\-—]+", "", raw_hay).upper()
                    if norm_kw not in norm_hay and kw_low not in raw_hay.lower():
                        continue

                if st_key == "ready" and (match_st != "已匹配" or has_mc):
                    continue
                elif st_key == "pending" and match_st != "待人工确认":
                    continue
                elif st_key == "material_conflict" and not has_mc:
                    continue
                elif st_key == "void_any":
                    continue
                elif st_key == "duplicate_no" and not has_dup:
                    continue
                elif st_key == "abnormal" and match_st != "未找到对应图纸":
                    continue

                if match_st == "已匹配" and not has_dup and not has_mc and src_scope == "all":
                    key = _ledger_row_key(
                        request.get('latest_workbook'), rec.get('sheet_name'), rec.get('row_index'), norm_no,
                    )
                    linked = bound_entries.get(key, [])
                    target_entry = linked[0] if (len(linked) == 1 and "linked_ledger" not in linked[0]) else None
                    if target_entry is None and rec.get("id") is not None:
                        lpaths = record_links.get(int(rec["id"]), set())
                        if lpaths:
                            candidates: Dict[int, Dict[str, Any]] = {}
                            for lp in lpaths:
                                for cand in path_to_entries.get(lp, ()):
                                    candidates[id(cand)] = cand
                            if len(candidates) == 1:
                                cand = next(iter(candidates.values()))
                                cand_paths = _entry_official_paths(cand)
                                if (
                                    "linked_ledger" not in cand
                                    and normalize_drawing_no(cand.get("drawing_no") or "") == norm_no
                                    and lpaths.issubset(cand_paths)
                                    and not _has_conflicting_ledger_binding(
                                        cand, request.get('latest_workbook'), rec.get('sheet_name'), rec.get('row_index'), norm_no
                                    )
                                ):
                                    target_entry = cand
                    if target_entry is not None:
                        target_entry["linked_ledger"] = {
                            "sheet_name": rec["sheet_name"], "row_index": rec["row_index"],
                        }
                        target_entry["status_text"] += " · 总账已匹配"
                        merged_types = _merge_file_types(
                            target_entry.get("type_display"), rec.get("matched_file_types")
                        )
                        if merged_types:
                            target_entry["type_display"] = merged_types
                        continue

                tags: List[str] = [f"总账{match_st}"]
                if has_dup:
                    tags.append("重号")
                if has_mc:
                    tags.append("材质冲突")
                status_text = " · ".join(tags)

                matched_drawings = by_dno_drawings.get(norm_no, [])
                review_id = int(matched_drawings[0]["id"]) if matched_drawings else None

                entries.append(
                    {
                        "entry_type": "ledger",
                        "entry_key": f"ledger:{rec['id']}",
                        "ledger_record_id": int(rec["id"]),
                        "drawing_no": raw_no or norm_no or "-",
                        "normalized_drawing_no": norm_no,
                        "title": title_disp,
                        "material": mat_disp,
                        "has_material_conflict": has_mc,
                        "material_conflict_detail": str(rec.get("material_conflict_detail") or ""),
                        "status_text": status_text,
                        "status_severity": (
                            "danger"
                            if (has_mc or match_st == "未找到对应图纸")
                            else ("warn" if (has_dup or match_st == "待人工确认") else "ok")
                        ),
                        "type_display": str(rec.get("matched_file_types") or "-"),
                        "preview_image_path": str(rec.get("section_image_path") or ""),
                        "preview_source_note": "Excel 当前总账提取截面图（只读）",
                        "target_review_drawing_id": review_id,
                        "record": rec,
                    }
                )

        return entries

    def _load_thumbnails(self):
        self._thumb_reads.invalidate()
        if self.list_stack.currentIndex() != 1:
            return
        paths = tuple(ent.get('preview_image_path', '') for ent in self._rows_cache)
        cache = self._preview_cache
        def load():
            return [cache.image(path, (124, 82))[0] for path in paths]
        self._thumb_reads.submit(paths, load)

    def _accept_thumbnails(self, paths, images, elapsed_ms):
        for row, image in enumerate(images):
            item = self.card_list.item(row)
            if item is not None and not image.isNull():
                item.setIcon(QIcon(QPixmap.fromImage(image)))

    def _change_query_page(self,delta):
        if self._query_pending:
            return
        self._query_page=max(0,self._query_page+delta)
        self._render_entries()

    def apply_filters(self) -> None:
        self._search_timer.stop()
        request = self._query_request()
        self._set_query_pending()
        self.count_label.setText('正在查询…')
        self._query_reads.submit(request, lambda: self._collect_query(request))

    def _render_entries(self) -> None:
        prev_key = self._selected_entry['entry_key'] if self._selected_entry else None
        entries = self._query_entries
        self.count_label.setText(f"共命中{len(entries)}条图纸记录")
        pages=max(1,(len(entries)+self._query_page_size-1)//self._query_page_size)
        self._query_page=min(self._query_page,pages-1)
        self.page_label.setText(f'第 {self._query_page+1} / {pages} 页，每页 {self._query_page_size} 条')
        self.previous_page_btn.setEnabled(self._query_page>0)
        self.next_page_btn.setEnabled(self._query_page+1<pages)
        entries=entries[self._query_page*self._query_page_size:(self._query_page+1)*self._query_page_size]
        self._rows_cache=entries

        self.result_table.blockSignals(True)
        self.card_list.blockSignals(True)
        self.result_table.setRowCount(len(entries))
        self.card_list.clear()
        self._thumb_reads.invalidate()

        target_row = -1
        for r, ent in enumerate(entries):
            if prev_key and ent["entry_key"] == prev_key:
                target_row = r

            no_text = ent["drawing_no"]
            no_item = QTableWidgetItem(no_text)
            no_item.setToolTip(no_text)

            mat_txt = f"⚠ {ent['material']}" if ent["has_material_conflict"] else ent["material"]
            mat_item = QTableWidgetItem(mat_txt)
            mat_item.setToolTip(ent.get("material_conflict_detail") or ent["material"])
            if ent["has_material_conflict"]:
                mat_item.setForeground(QBrush(QColor("#DC2626")))

            st_item = QTableWidgetItem(ent["status_text"])
            if ent["status_severity"] == "danger":
                st_item.setForeground(QBrush(QColor("#B91C1C")))
            elif ent["status_severity"] == "warn":
                st_item.setForeground(QBrush(QColor("#B45309")))
            else:
                st_item.setForeground(QBrush(QColor("#15803D")))

            type_item = QTableWidgetItem(ent["type_display"])
            type_item.setTextAlignment(Qt.AlignCenter)

            self.result_table.setItem(r, 0, no_item)
            self.result_table.setItem(r, 1, mat_item)
            self.result_table.setItem(r, 2, st_item)
            self.result_table.setItem(r, 3, type_item)

            # 轻量卡片列表同步
            card_item = QListWidgetItem(f"{ent['drawing_no']}\n{ent['title'][:12]}\n[{ent['type_display']}]")
            self.card_list.addItem(card_item)

        if entries:
            sel = target_row if target_row >= 0 else 0
            self.result_table.selectRow(sel)
            self.card_list.setCurrentRow(sel)
        self.result_table.blockSignals(False)
        self.card_list.blockSignals(False)
        if entries:
            self._show_entry_detail(entries[sel])
        else:
            self._clear_detail()
        self._load_thumbnails()

    def _on_table_selection_changed(self) -> None:
        row = self.result_table.currentRow()
        if 0 <= row < len(self._rows_cache):
            self.card_list.blockSignals(True)
            self.card_list.setCurrentRow(row)
            self.card_list.blockSignals(False)
            self._show_entry_detail(self._rows_cache[row])

    def _on_card_row_changed(self, row: int) -> None:
        if 0 <= row < len(self._rows_cache):
            self.result_table.blockSignals(True)
            self.result_table.selectRow(row)
            self.result_table.blockSignals(False)
            self._show_entry_detail(self._rows_cache[row])

    # ------------------------------------------------------------------
    # 右侧详情展示与预览缓存规则（绝不选中行启动 AutoCAD）
    # ------------------------------------------------------------------

    def _clear_detail(self) -> None:
        self._preview_reads.invalidate()
        self._selected_entry = None
        self._current_preview_img_path = ""
        self.detail_title_lbl.setText("暂无匹配的图纸记录")
        self.detail_sub_lbl.setText("请调整搜索词或筛选条件，或前往「图纸导入」添加图纸 / 更新当前总账")
        self.detail_mat_lbl.setText("材质：-")
        self.detail_alert_lbl.setVisible(False)
        self.goto_review_btn.setVisible(False)
        self.organize_btn.setVisible(False)
        self.confirm_dup_btn.setVisible(False)
        self.detail_image_lbl.clear_preview("暂无图片预览")
        self.detail_image_note_lbl.setText("")
        self.open_preview_img_btn.setEnabled(False)
        self.links_table.setRowCount(0)
        self.raw_fields_table.setRowCount(0)
        self.action_feedback_lbl.setText("")

    def _set_preview_image(self, image_path: str, note: str = '', drawing_ids=None) -> None:
        self._preview_reads.invalidate()
        self._current_preview_img_path = ''
        self.open_preview_img_btn.setEnabled(False)
        self.detail_image_note_lbl.setText(note)
        if not image_path:
            self.detail_image_lbl.clear_preview('该记录暂无已提取的截面图或静态预览缓存')
            return
        self.detail_image_lbl.clear_preview('正在加载预览…')
        path, db, cache = str(image_path), self.ctx.db, self._preview_cache
        library_id = self.ctx.active_library_id
        ids = tuple(drawing_ids or ())
        def load():
            if ids:
                from apps.desktop.views.preview_image import verified_drawing_preview
                valid = False
                for did in ids:
                    row = db.get_drawing(did)
                    verified = verified_drawing_preview(db, did) if row and row['library_id'] == library_id else None
                    if verified is not None and verified.resolve() == Path(path).resolve():
                        valid = True
                        break
                if not valid:
                    raise ValueError('当前文件与预览未能确认匹配，请重新生成预览。')
            signature = file_signature(path)
            image, hit = cache.image(path)
            if file_signature(path) != signature:
                raise ValueError('读取期间预览文件发生变化，请重新选择')
            return image, signature, hit
        self._preview_reads.submit((library_id, path), load)

    def _accept_preview(self, key, payload, elapsed_ms):
        if key[0] != self.ctx.active_library_id:
            return
        image, signature, hit = payload
        try:
            if file_signature(key[1]) != signature:
                raise ValueError('预览已变化，请重新选择')
        except (OSError, ValueError) as exc:
            self._preview_failed(key, friendly_exception(exc))
            return
        if image.isNull():
            self._preview_failed(key, '预览图无法解码')
            return
        self.detail_image_lbl.set_preview_pixmap(QPixmap.fromImage(image))
        self._current_preview_img_path = key[1]
        self.open_preview_img_btn.setEnabled(True)
        self.ctx.emit_event('PERFORMANCE', '查询预览加载完成', extra={
            'background_ms': elapsed_ms, 'image_cache_hit': hit})

    def _preview_failed(self, key, message):
        if key[0] == self.ctx.active_library_id:
            self.detail_image_lbl.clear_preview('预览不可用')
            self.detail_image_note_lbl.setText(message)
            self._current_preview_img_path = ''
            self.open_preview_img_btn.setEnabled(False)

    def _find_cached_cad_preview(self, cad_path: str, norm_drawing_no: str = "") -> Optional[Path]:
        """按实际文件路径与版本查找；不按同名图号或 PNG 文件名猜缓存。"""
        if not cad_path:return None
        from apps.desktop.views.preview_image import verified_drawing_preview
        with self.ctx.db.connect() as conn:
            rows=conn.execute("SELECT id FROM drawings WHERE library_id=? AND "
                "(official_file_path=? COLLATE NOCASE OR derived_file_path=? COLLATE NOCASE OR staging_file_path=? COLLATE NOCASE)",
                (self.ctx.active_library_id,cad_path,cad_path,cad_path)).fetchall()
        for row in rows:
            preview=verified_drawing_preview(self.ctx.db,row['id'],cad_path)
            if preview:return preview
        return None

    def _show_entry_detail(self, ent: Dict[str, Any]) -> None:
        self._selected_entry = ent
        self.action_feedback_lbl.setText("")

        if ent["entry_type"] == "ledger":
            det = self.ctx.db.get_ledger_record_detail(int(ent["ledger_record_id"]))
            if not det:
                self._clear_detail()
                return

            self.detail_title_lbl.setText(
                f"{det.get('raw_drawing_no') or '-'}  —  {det.get('drawing_title') or det.get('profile_type') or '未命名'}"
            )
            self.detail_sub_lbl.setText(
                f"来源：当前总账（工作表 {det.get('sheet_name') or '-'} · 第 {det.get('row_index') or '-'} 行） | "
                f"状态：{ent['status_text']}"
            )
            self.detail_mat_lbl.setText(f"总账记录材质：{det.get('material') or '(未填)'}")

            alerts: List[str] = []
            if det.get("has_material_conflict") and det.get("material_conflict_detail"):
                alerts.append(f"材质冲突：{det['material_conflict_detail']}")
            if det.get("has_duplicate_no"):
                alerts.append("存在重复图号：请对照行号、材质与项目信息确认关联归属。")
            if det.get("image_bind_status") in ("ambiguous", "missing"):
                alerts.append(f"截面图绑定提示：{det.get('image_note') or '跨多行或无精确锚点'}")
            if alerts:
                self.detail_alert_lbl.setText("\n".join(alerts))
                self.detail_alert_lbl.setVisible(True)
            else:
                self.detail_alert_lbl.setVisible(False)

            self.preview_title_lbl.setText("Excel 截面图预览 (默认只读静态图)")
            self._set_preview_image(
                str(det.get("section_image_path") or ""),
                str(det.get("image_note") or "Excel 当前总账提取的截面图片"),
            )

            links = det.get("links") or []
            norm_no = str(det.get("normalized_drawing_no") or "")
            self.links_table.setRowCount(len(links))
            for r, lk in enumerate(links):
                role_key = str(lk.get("file_role") or "").lower()
                role_txt = _ROLE_LABELS.get(role_key, role_key.upper() or "文件")
                if lk.get("is_duplicate_copy"):
                    role_txt += " (副本)"
                fpath = str(lk.get("file_path") or "")
                fname = str(lk.get("file_name") or Path(fpath).name)
                mat_txt = str(lk.get("extracted_material") or "-")
                if lk.get("material_conflict") and lk.get("conflict_detail"):
                    mat_txt = f"⚠ {mat_txt} ({lk['conflict_detail']})"

                self.links_table.setItem(r, 0, QTableWidgetItem(role_txt))
                f_it = QTableWidgetItem(fname)
                f_it.setToolTip(fpath)
                self.links_table.setItem(r, 1, f_it)
                m_it = QTableWidgetItem(mat_txt)
                if lk.get("material_conflict"):
                    m_it.setForeground(QBrush(QColor("#DC2626")))
                self.links_table.setItem(r, 2, m_it)
                self.links_table.setCellWidget(
                    r,
                    3,
                    self._build_file_action_widget(
                        file_path=fpath,
                        file_ext=str(lk.get("file_ext") or ""),
                        preview_png="",
                        norm_drawing_no=norm_no,
                    ),
                )

            # Excel 原始字段只读表
            self.extra_title_lbl.setText("Excel 业务字段（通过编辑按钮修改）")
            try:
                raw_fields = json.loads(det.get("raw_fields_json") or "{}")
                if not isinstance(raw_fields, dict):
                    raw_fields = {}
            except Exception:
                raw_fields = {}
            f_items = list(raw_fields.items())
            self.raw_fields_table.setRowCount(len(f_items))
            for r, (k, v) in enumerate(f_items):
                self.raw_fields_table.setItem(r, 0, QTableWidgetItem(str(k)))
                self.raw_fields_table.setItem(r, 1, QTableWidgetItem('' if v is None else str(v)))

            can_dup_confirm = (
                bool(det.get("has_duplicate_no"))
                and det.get("match_status") == "待人工确认"
                and int(det.get("matched_file_count") or 0) > 0
            )
            self.confirm_dup_btn.setVisible(can_dup_confirm)
            self.organize_btn.setVisible(False)
            self.goto_review_btn.setVisible(ent.get("target_review_drawing_id") is not None)
            return

        # --- 图库正式入库记录详情 ---
        self.detail_title_lbl.setText(f"{ent['drawing_no']}  —  {ent['title']}")
        linked_ledger = ent.get("linked_ledger")
        source = "已正式入库有效图库"
        if linked_ledger:
            source += f"、Excel 总账（{linked_ledger['sheet_name']} 第 {linked_ledger['row_index']} 行）"
        self.detail_sub_lbl.setText(
            f"来源：{source}  |  状态：{ent['status_text']}  |  整理：{ent.get('organize_state') or '未整理'}"
        )
        mat_desc = f"识别材质：{ent['material']}"
        if ent.get("material_sources"):
            mat_desc += "（" + "；".join(ent["material_sources"]) + "）"
        self.detail_mat_lbl.setText(mat_desc)

        alerts = []
        if ent["has_material_conflict"]:
            alerts.append(ent.get("material_conflict_detail") or "存在多处材质来源不一致，建议人工核对后在审核页确认。")
        if ent.get("void_reasons"):
            alerts.append(f"作废提示：{'；'.join(ent['void_reasons'])}")
        if alerts:
            self.detail_alert_lbl.setText("\n".join(alerts))
            self.detail_alert_lbl.setVisible(True)
        else:
            self.detail_alert_lbl.setVisible(False)

        self.preview_title_lbl.setText("图纸静态预览 (已缓存缩略图)")
        self._set_preview_image(str(ent.get('preview_image_path') or ''),
            ent.get('preview_source_note', ''), drawing_ids=ent.get('drawing_ids', []))

        files = ent.get("files") or []
        self.links_table.setRowCount(len(files))
        for r, f in enumerate(files):
            self.links_table.setItem(r, 0, QTableWidgetItem(str(f["role"])))
            fn_item = QTableWidgetItem(str(f["file_name"]))
            fn_item.setToolTip(str(f["file_path"] or f["source_path"]))
            self.links_table.setItem(r, 1, fn_item)
            self.links_table.setItem(r, 2, QTableWidgetItem(str(f["material"])))
            self.links_table.setCellWidget(
                r,
                3,
                self._build_file_action_widget(
                    file_path=str(f["file_path"]),
                    file_ext=f".{f['file_format']}",
                    preview_png=str(f.get("preview_png") or ""),
                    norm_drawing_no=str(ent["drawing_no"]),
                ),
            )

        self.extra_title_lbl.setText("正式入库与归档文件路径明细")
        items = [row for item in (ent.get('items') or []) if (row:=self.ctx.db.get_drawing(item['id']))]
        self.raw_fields_table.setRowCount(len(items))
        for r, it in enumerate(items):
            loc_str = split_location_brief(str(it.get("layout_or_page") or "")) or "-"
            loc = f"#{it['id']} {str(it.get('file_format') or '').upper()} ({loc_str})"
            org_p = (
                str(it.get("official_file_path") or "").strip()
                or str(it.get("organized_path") or "").strip()
                or str(it.get("derived_file_path") or "-")
            )
            self.raw_fields_table.setItem(r, 0, QTableWidgetItem(loc))
            val_it = QTableWidgetItem(org_p)
            val_it.setToolTip(org_p)
            self.raw_fields_table.setItem(r, 1, val_it)

        self.confirm_dup_btn.setVisible(False)
        self.goto_review_btn.setVisible(ent.get("target_review_drawing_id") is not None)
        self.organize_btn.setVisible(bool(ent.get("drawing_ids")))

    def _build_file_action_widget(
        self,
        *,
        file_path: str,
        file_ext: str,
        preview_png: str,
        norm_drawing_no: str,
    ) -> QWidget:
        wrap = QWidget()
        lay = QHBoxLayout(wrap)
        lay.setContentsMargins(3, 2, 3, 2)
        lay.setSpacing(4)

        is_cad = file_ext.lower().lstrip(".") in ("dwg", "dxf")
        btn_open = QPushButton("预览/打开" if is_cad else "打开")
        btn_open.setFixedHeight(26)
        btn_open.clicked.connect(
            lambda _c=False, p=file_path, ext=file_ext, png=preview_png, dn=norm_drawing_no: self.activate_linked_file(
                p, file_ext=ext, preview_png=png, norm_drawing_no=dn
            )
        )
        btn_loc = QPushButton("定位")
        btn_loc.setFixedHeight(26)
        btn_loc.clicked.connect(lambda _c=False, p=file_path: self.open_local_file(p, locate=True))
        lay.addWidget(btn_open)
        lay.addWidget(btn_loc)
        return wrap

    def _on_link_double_clicked(self, row: int, _col: int) -> None:
        ent = self._selected_entry
        if not ent:
            return
        if ent["entry_type"] == "ledger":
            det = self.ctx.db.get_ledger_record_detail(int(ent["ledger_record_id"]))
            links = (det or {}).get("links") or []
            if 0 <= row < len(links):
                lk = links[row]
                self.activate_linked_file(
                    str(lk.get("file_path") or ""),
                    file_ext=str(lk.get("file_ext") or ""),
                    norm_drawing_no=str(ent.get("normalized_drawing_no") or ""),
                )
        else:
            files = ent.get("files") or []
            if 0 <= row < len(files):
                f = files[row]
                self.activate_linked_file(
                    str(f.get("file_path") or ""),
                    file_ext=f".{f.get('file_format', '')}",
                    preview_png=str(f.get("preview_png") or ""),
                    norm_drawing_no=str(ent.get("drawing_no") or ""),
                )

    def activate_linked_file(
        self,
        file_path: str,
        *,
        file_ext: str = "",
        preview_png: str = "",
        norm_drawing_no: str = "",
    ) -> Tuple[bool, str]:
        """用户主动点击关联文件时处理逻辑：CAD 优先查找现成预览图缓存，否则走现成打开方式。"""
        ext = (file_ext or Path(file_path).suffix).lower().lstrip(".")
        if ext in ("dwg", "dxf"):
            cached: Optional[Path] = None
            cached = self._find_cached_cad_preview(file_path, norm_drawing_no)
            if cached is not None:
                self.preview_title_lbl.setText("DWG / CAD 静态预览缓存")
                self._set_preview_image(str(cached), f"已加载本地静态预览图缓存：{cached.name}（未启动 AutoCAD）")
                msg = f"已从静态缓存加载 CAD 预览图：{cached.name}"
                self.action_feedback_lbl.setText(f"✔ {msg}")
                return True, msg

        return self.open_local_file(file_path, locate=False)

    def open_local_file(self, path_str: str, *, locate: bool = False) -> Tuple[bool, str]:
        ok, msg = open_or_locate_local_file(
            path_str,
            locate_in_explorer=locate,
            file_opener=self.file_opener,
        )
        self.action_feedback_lbl.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def open_current_preview_image(self) -> Tuple[bool, str]:
        preview = self.detail_image_lbl.source_pixmap()
        if not self._current_preview_img_path or preview.isNull():
            return False, "当前暂无可打开的预览图片"
        from apps.desktop.views.review_page import DrawingCanvasView

        dialog = QDialog(self)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.setWindowFlag(Qt.WindowMaximizeButtonHint)
        drawing_no = (self._selected_entry or {}).get("drawing_no")
        dialog.setWindowTitle(f"图纸大图 · {drawing_no}" if drawing_no else "图纸大图")
        dialog.resize(1050, 730)
        layout = QVBoxLayout(dialog)
        toolbar = QHBoxLayout()
        canvas = DrawingCanvasView(dialog)
        canvas.set_preview_pixmap(preview)
        for text, action in (
            ("放大", lambda: canvas.zoom_by(1.25)),
            ("缩小", lambda: canvas.zoom_by(0.8)),
            ("适应窗口", canvas.fit_to_view),
            ("1:1", canvas.reset_zoom_1to1),
        ):
            button = QPushButton(text)
            button.clicked.connect(action)
            toolbar.addWidget(button)
        toolbar.addStretch()
        close_button = QPushButton("关闭")
        close_button.clicked.connect(dialog.reject)
        toolbar.addWidget(close_button)
        layout.addLayout(toolbar)
        layout.addWidget(canvas, 1)
        dialog.open()
        return True, "已在软件内打开预览"

    def _handle_goto_review(self) -> None:
        if not self._selected_entry:
            return
        did = self._selected_entry.get("target_review_drawing_id")
        if did is not None and self.on_goto_review is not None:
            self.on_goto_review(int(did))

    def _edit_information(self):
        entry=self._selected_entry
        if not entry:
            return
        from apps.desktop.views.ledger_editor import edit_information
        kwargs=({'record_id':int(entry['ledger_record_id'])} if entry['entry_type']=='ledger' else
                {'drawing_id':entry.get('target_review_drawing_id') or next(iter(entry.get('drawing_ids') or []),None)})
        if edit_information(self.ctx,self,**kwargs):
            self.refresh()
            if self.on_data_changed:
                self.on_data_changed()

    def _organize_current_entry(self) -> None:
        if not self._selected_entry or self.ctx.active_library_id is None:
            return
        ids = [int(x) for x in (self._selected_entry.get("drawing_ids") or [])]
        if not ids:
            return
        out_root = (self.ctx.sandbox_dir / "整理输出").resolve()
        from apps.desktop.views.workflow_actions import organize_with_preview
        summary=organize_with_preview(self.ctx,self,ids,out_root)
        if summary is None:return
        self.action_feedback_lbl.setText(
            f"✔ 整理完成：归档 {summary['organized_count']} 份，待核对 {summary['pending_check_count']} 份"
        )
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()

    def _confirm_duplicate_ledger_record(self) -> None:
        if not self._selected_entry or self._selected_entry["entry_type"] != "ledger":
            return
        rid = int(self._selected_entry["ledger_record_id"])
        try:
            self.ctx.db.confirm_ledger_duplicate_record(rid)
        except Exception as exc:
            self.action_feedback_lbl.setText(f"⚠ 确认失败: {friendly_exception(exc)}")
            return
        self.refresh()
        self.action_feedback_lbl.setText(f"✔ 已在本地索引中确认重号记录 ID={rid} 的归属（原文件未修改）。")
        if self.on_data_changed:
            self.on_data_changed()

    def open_official_directory(self) -> Tuple[bool, str]:
        return self.open_local_file(str(self.ctx.official_library_dir), locate=False)

    def open_html_catalog_query(self) -> Tuple[bool, str]:
        from apps.desktop.html_catalog_sync import publish_html_catalog_from_ctx

        try:
            result = publish_html_catalog_from_ctx(self.ctx)
        except Exception as exc:
            QMessageBox.warning(self, "生成网页查询页失败", friendly_exception(exc))
            return False, str(exc)
        if not result:
            QMessageBox.information(
                self,
                "尚未关联总账 Excel",
                "请先在「图纸导入」或「数据回填 / 当前总账」中选中当前总账 Excel，系统将自动在总账同目录生成「型材图库查询.html」与 _同步工具。",
            )
            return False, "未配置总账 Excel"
        self.action_feedback_lbl.setText(
            f"✔ 已同步网页图库查询：{result['html_path']}（{result['item_count']} 条，嵌图 {result['image_count']} 张）"
        )
        return self.open_local_file(result["html_path"], locate=False)

    def _open_aux_dialog(self, mode: str) -> None:
        if self._latest_import_id is None:
            return
        dlg = _LedgerAuxDialog(
            self.ctx.db,
            self._latest_import_id,
            initial_mode=mode,
            file_opener=self.file_opener,
            parent=self,
        )
        dlg.exec()

    def build_void_records_dialog(self) -> _VoidRecordsDialog:
        dlg = _VoidRecordsDialog(
            self.ctx.db,
            self.ctx.active_library_id,
            on_goto_review=self.on_goto_review,
            on_restored=self._after_void_restored,
            file_opener=self.file_opener,
            cleanup_service=self.ctx.rejected_cleanup,
            parent=self,
        )
        self._last_void_dialog = dlg
        return dlg

    def _after_void_restored(self) -> None:
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()

    def open_void_records_dialog(self) -> None:
        dlg = self.build_void_records_dialog()
        dlg.exec()

    def _prepare_removal(self, *, scan=False):
        if self._removal_worker is not None:
            return
        if self._query_pending and not scan:
            show_toast(self, "查询结果还在更新")
            return
        ctx = self.ctx
        library, official, pending = ctx.active_library_id, ctx.official_library_dir, ctx.pending_review_dir
        selected = None
        if not scan:
            entries = [self._selected_entry or {}]
            if self.list_stack.currentWidget() is self.result_table:
                entries = [self._rows_cache[index.row()] for index in self.result_table.selectionModel().selectedRows()]
            selected = {int(row['id']): int(row['version']) for entry in entries
                        if entry.get('entry_type') == 'library' for row in entry['items']
                        if row['admission_status'] == 'approved'}
            if not selected:
                show_toast(self, "请选择当前图库中已正式入库的图纸")
                return
        from core.drawing_void import plan_removal, remove_groups
        def confirm(result):
            groups, clear = self._confirm_removal(result, scan=scan)
            if not groups:
                return
            if (library, official, pending) != (ctx.active_library_id, ctx.official_library_dir, ctx.pending_review_dir):
                QMessageBox.warning(self, "请重新选择", "当前图库或目录已变化。")
                return
            cleanup, guard = ctx.rejected_cleanup, ctx.safety_guard
            backup_root = ctx.backups_dir if clear else None
            self._run_removal_worker(lambda progress: remove_groups(
                ctx.db, library, groups, cleanup=cleanup, official=official, pending=pending,
                guard=guard, backup_root=backup_root, require_missing=scan, progress=progress),
                self._removal_finished)
        self._run_removal_worker(lambda _progress: plan_removal(
            ctx.db, library, ctx.safety_guard, selected_versions=selected), confirm)

    def _run_removal_worker(self, operation, callback):
        from apps.desktop.views.workers import FunctionWorker
        worker = FunctionWorker(operation, self)
        self._removal_worker = worker
        self.remove_drawing_btn.setEnabled(False)
        self.scan_missing_btn.setEnabled(False)
        self.scan_missing_btn.setText("正在核对…")
        worker.removal_callback = callback
        worker.progressed.connect(self.scan_missing_btn.setToolTip)
        worker.completed.connect(self._removal_worker_completed)
        worker.failed.connect(self._removal_worker_failed)
        worker.finished.connect(self._removal_worker_finished)
        worker.start()

    def _removal_worker_completed(self, result):
        self.sender().removal_callback(result)

    def _removal_worker_failed(self, message):
        QMessageBox.warning(self, "操作未完成", message)

    def _removal_worker_finished(self):
        worker = self.sender()
        if self._removal_worker is worker:
            self._removal_worker = None
            self.remove_drawing_btn.setEnabled(True)
            self.scan_missing_btn.setEnabled(True)
            self.scan_missing_btn.setText("清理失效项")
            self.scan_missing_btn.setToolTip("")
        worker.deleteLater()

    def _confirm_removal(self, result, *, scan):
        dialog = QDialog(self)
        dialog.setWindowTitle("清理失效项" if scan else "作废 / 移出图库")
        layout = QVBoxLayout(dialog)
        summary = QLabel(f"{len(result['groups'])} 组可处理 · {len(result['blocked'])} 组需核对\n"
                         "退库后可在「作废记录」中查看。已核实缺失的文件或总账行会跳过。\n"
                         "注意：勾选「退库并清除」后，点击下方红色按钮会立即清除记录与独有文件；"
                         "操作前已生成备份，可在「作废记录」中追溯。")
        summary.setWordWrap(True)
        layout.addWidget(summary)
        listing = QListWidget(dialog)
        listing.setWordWrap(True)
        layout.addWidget(listing)
        items = []
        for group in result['groups']:
            status = []
            if group['missing_files']:
                status.append("已缺文件 " + "、".join(group['missing_files'].values()))
            if group['missing_ledger']:
                status.append("原总账已无该图号")
            label = f"{group['drawing_no']} · " + "、".join(group['filenames'])
            if status:
                label += "\n" + "；".join(status)
            item = QListWidgetItem(label, listing)
            item.setCheckState(Qt.Unchecked if scan else Qt.Checked)
            items.append((item, group))
        for reason in result['blocked']:
            item = QListWidgetItem("需核对 · " + reason, listing)
            item.setFlags(Qt.ItemIsEnabled)
        clear = QCheckBox("同时清除系统记录、总账原件及独有缓存，以便重新导入（保留备份）")
        layout.addWidget(clear)
        buttons = QDialogButtonBox(dialog)
        execute = buttons.addButton("确认退库", QDialogButtonBox.AcceptRole)
        cancel = buttons.addButton("取消" if items else "关闭", QDialogButtonBox.RejectRole)
        execute.setAutoDefault(False)
        cancel.setDefault(True)
        layout.addWidget(buttons)
        buttons.rejected.connect(dialog.reject)
        checked = lambda: [group for item, group in items if item.checkState() == Qt.Checked]
        def update():
            selected = checked()
            count = sum(len(group['versions']) for group in selected)
            execute.setEnabled(bool(selected))
            execute.setText(f"退库并清除（{count} 份）" if clear.isChecked() else f"确认退库（{count} 份）")
            execute.setToolTip(
                "立即执行，已生成备份，可在作废记录中追溯" if clear.isChecked()
                else "只退库，不清除系统记录与独有文件"
            )
            execute.setObjectName("DangerButton" if clear.isChecked() else "")
            execute.style().unpolish(execute)
            execute.style().polish(execute)
        def confirm():
            # 清单勾选 + 红色按钮本身就是一次明确确认，不再要求手输「确认删除」。
            dialog.accept()
        clear.setEnabled(bool(items))
        listing.itemChanged.connect(update)
        clear.toggled.connect(update)
        buttons.accepted.connect(confirm)
        update()
        dialog.resize(620, 410)
        return (checked(), clear.isChecked()) if dialog.exec() == QDialog.Accepted else ([], False)

    def _removal_finished(self, result):
        from apps.desktop.views.workflow_actions import action_report, _show_action_list
        from apps.desktop.html_catalog_sync import schedule_html_catalog_publish
        action_report(self.ctx, "query_drawing_removal", result)
        if result['voided'] or result['recovery_error']:
            self._after_void_restored()
            schedule_html_catalog_publish(self.ctx)
        details = result['skipped'] + ([result['recovery_error']] if result['recovery_error'] else [])
        details += [f"备份 · {path}" for path in result['backups']]
        _show_action_list(self, "退库结果",
                          f"已退库 {result['voided']} 份 · 已清除 {result['deleted']} 条记录",
                          "\n".join(details))

    def keyPressEvent(self, event) -> None:
        """查图键盘流：↑/↓ 切行，输入框有焦点时不拦截"""
        key = event.key()
        focus = QApplication.focusWidget()
        editing = isinstance(focus, (QLineEdit, QComboBox))
        if not editing:
            if key == Qt.Key_Up:
                self._navigate_table(-1)
                return
            if key == Qt.Key_Down:
                self._navigate_table(1)
                return
        super().keyPressEvent(event)

    def _navigate_table(self, delta: int) -> None:
        """上下方向键平滑切换当前选中行并联动右侧预览"""
        if self.result_table.rowCount() == 0:
            return
        cur = self.result_table.currentRow()
        nxt = max(0, min(self.result_table.rowCount() - 1, cur + delta))
        if nxt != cur:
            self.result_table.selectRow(nxt)

    def _focus_search(self) -> None:
        """快捷键聚焦搜索框并全选已有文本"""
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def _get_selected_drawing_no(self) -> str:
        """获取当前选中行的图号"""
        row_idx = self.result_table.currentRow()
        if row_idx >= 0:
            item = self.result_table.item(row_idx, 0)
            if item and item.text().strip():
                return item.text().strip()
        return ""

    def _copy_current_drawing_no(self) -> None:
        """一键复制当前图号到剪贴板并触发轻量 Toast"""
        dno = self._get_selected_drawing_no()
        if dno:
            QApplication.clipboard().setText(dno)
            show_toast(self, f"已复制图号: {dno}")
        else:
            show_toast(self, "当前未选中有效图纸记录", toast_type="info")

    def _show_query_table_context_menu(self, pos) -> None:
        """查询结果列表右键高频直达菜单"""
        row_idx = self.result_table.rowAt(pos.y())
        if row_idx < 0:
            return
        if not self.result_table.selectionModel().isRowSelected(row_idx):
            self.result_table.selectRow(row_idx)

        entry = self._rows_cache[row_idx]
        menu = QMenu(self)

        act_copy = menu.addAction("复制图号 (&C)")
        act_copy.triggered.connect(self._copy_current_drawing_no)
        if entry.get('entry_type') == 'library':
            remove = menu.addAction("作废 / 移出图库")
            remove.triggered.connect(lambda: self._prepare_removal())

        file_path = ""
        if entry:
            file_path = entry.get("file_path") or entry.get("official_path") or ""
            if not file_path:
                files = entry.get("files") or []
                if files and isinstance(files[0], dict):
                    file_path = files[0].get("file_path") or ""

        if file_path:
            act_locate = menu.addAction("打开所在文件夹 (&F)")
            act_locate.triggered.connect(
                lambda: open_or_locate_local_file(self, file_path, locate=True)
            )

            act_open = menu.addAction("用默认程序/CAD 打开原图 (&O)")
            act_open.triggered.connect(
                lambda: open_or_locate_local_file(self, file_path, locate=False)
            )

        menu.exec(self.result_table.viewport().mapToGlobal(pos))
