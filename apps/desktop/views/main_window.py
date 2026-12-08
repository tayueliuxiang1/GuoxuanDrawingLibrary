"""主窗口框架（5+1 工程图纸日常工作台导航 + 跨页上下文联动）。

导航结构：
- 主导航保留 5 个日常工作页面：
  1. 工作首页 (dashboard)
  2. 图纸查询 (query)
  3. 图纸导入 (import)
  4. 图纸审核 (review)
  5. 跨表补数 (cross_fill)
- 侧栏左下角固定放置 1 个设置入口：
  ⚙ 系统设置 (settings -> 内含常规设置与「高级工具」)
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, Optional, Set

from PySide6.QtCore import QSize, Qt, QTimer
from core import __version__
from core.startup import create_app_qsettings
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.views.cross_fill_page import CrossFillPage
from apps.desktop.views.dashboard_page import DashboardPage
from apps.desktop.views.import_page import ImportPage
from apps.desktop.views.query_page import QueryPage
from apps.desktop.views.review_page import ReviewPage
from apps.desktop.views.settings_page import SettingsPage
from modules.void_detector import (
    VOID_STATUS_CONFIRMED,
    VOID_STATUS_SUSPECTED,
    normalize_void_status,
)


_NAV_ICON_DIR = Path(__file__).resolve().parents[1] / "assets"


class MainWindow(QMainWindow):
    """国轩图库管理系统桌面工作台主窗口。"""

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.setWindowTitle(
            f"{ctx.settings.app.name} - v{__version__}"
        )
        self.setMinimumSize(1060, 680)
        settings = create_app_qsettings()
        geom = settings.value("main_window_geometry")
        if geom:
            self.restoreGeometry(geom)
        else:
            self.resize(1320, 840)

        self._nav_buttons: Dict[str, QPushButton] = {}
        self._pages: Dict[str, QWidget] = {}
        self._dirty_pages: Set[str] = {"query", "import", "review", "cross_fill", "settings"}
        self._last_refresh_at: Dict[str, float] = {}
        self._refresh_throttle_seconds: float = 8.0
        self._nav_seq: int = 0
        self._build_ui()
        self._last_refresh_at["dashboard"] = time.monotonic()
        self._refresh_library_selector()
        self.navigate_to("dashboard")
        self.refresh_pending_badge()

    def _build_ui(self) -> None:
        root_container = QWidget()
        root_container.setObjectName("RootContainer")
        self.setCentralWidget(root_container)

        main_layout = QHBoxLayout(root_container)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # ================= 左侧导航栏 (5 个主导航 + 左下角设置) =================
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(204)
        side_lay = QVBoxLayout(sidebar)
        side_lay.setContentsMargins(12, 18, 12, 12)
        side_lay.setSpacing(4)

        brand = QLabel("国轩图库")
        brand.setObjectName("BrandTitle")
        brand_sub = QLabel("工程图纸管理系统")
        brand_sub.setObjectName("BrandSub")
        side_lay.addWidget(brand)
        side_lay.addWidget(brand_sub)
        side_lay.addSpacing(18)

        main_nav_items = [
            ("dashboard", "工作首页"),
            ("query", "图纸查询"),
            ("import", "图纸导入"),
            ("review", "图纸审核"),
            ("cross_fill", "数据回填"),
        ]
        for nav_item in main_nav_items:
            key, text = nav_item[:2]
            icon_key = nav_item[2] if len(nav_item) > 2 else key
            btn = QPushButton(text)
            btn.setObjectName("NavButton")
            btn.setIcon(QIcon(str(_NAV_ICON_DIR / f"{icon_key}.svg")))
            btn.setIconSize(QSize(16, 16))
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=key: self.navigate_to(k))
            side_lay.addWidget(btn)
            self._nav_buttons[key] = btn

        side_lay.addStretch(1)

        divider = QFrame()
        divider.setObjectName("SidebarDivider")
        divider.setFixedHeight(1)
        side_lay.addWidget(divider)
        side_lay.addSpacing(4)

        settings_btn = QPushButton("系统设置")
        settings_btn.setObjectName("NavSettingsButton")
        settings_btn.setIcon(QIcon(str(_NAV_ICON_DIR / "settings.svg")))
        settings_btn.setIconSize(QSize(16, 16))
        settings_btn.setCursor(Qt.PointingHandCursor)
        settings_btn.clicked.connect(lambda _checked=False: self.navigate_to("settings"))
        side_lay.addWidget(settings_btn)
        self._nav_buttons["settings"] = settings_btn

        main_layout.addWidget(sidebar)

        # ================= 右侧主内容区（简洁顶部栏 + 页面堆栈） =================
        right_wrap = QWidget()
        right_lay = QVBoxLayout(right_wrap)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(0)

        topbar = QFrame()
        topbar.setObjectName("TopBar")
        topbar.setFixedHeight(52)
        top_lay = QHBoxLayout(topbar)
        top_lay.setContentsMargins(20, 8, 20, 8)
        top_lay.setSpacing(10)
        top_lay.addWidget(QLabel("当前工作图库"))

        self.library_combo = QComboBox()
        self.library_combo.setMinimumWidth(230)
        self.library_combo.currentIndexChanged.connect(self._on_combo_library_changed)
        top_lay.addWidget(self.library_combo)

        # 全局搜索：任意页面可直接跳查询页，不必回首页。
        self.global_search_edit = QLineEdit()
        self.global_search_edit.setObjectName("TopSearchEdit")
        self.global_search_edit.setPlaceholderText("搜索图号或图名")
        self.global_search_edit.setToolTip("输入图号或图名，按 Enter 查询")
        self.global_search_edit.setClearButtonEnabled(True)
        self.global_search_edit.setMaximumWidth(340)
        self.global_search_edit.returnPressed.connect(self._on_top_search)
        top_lay.addWidget(self.global_search_edit, 1)

        top_lay.addStretch()

        # 待审核计数徽标：点击直达审核页。
        self.pending_badge = QPushButton("待审核 0")
        self.pending_badge.setObjectName("InfoBadge")
        self.pending_badge.setCursor(Qt.PointingHandCursor)
        self.pending_badge.setToolTip("当前图库待人工审核的图纸数；点击前往审核页")
        self.pending_badge.clicked.connect(lambda _c=False: self.navigate_to("review"))
        top_lay.addWidget(self.pending_badge)

        db_mode = (
            f"隔离库: {self.ctx.db_path.name}"
            if getattr(self.ctx, "is_isolated_db", False)
            else f"工作库: {self.ctx.db_path.name}"
        )
        right_lay.addWidget(topbar)

        self.stack = QStackedWidget()
        self.stack.setObjectName("MainWorkspace")

        self.dashboard_page = DashboardPage(
            self.ctx,
            on_navigate=self.navigate_to,
            on_search=self._open_drawing_query,
            on_tasks_changed=self._on_tasks_changed,
        )
        self.query_page = QueryPage(
            self.ctx,
            on_data_changed=self._on_query_data_changed,
            on_goto_review=self._handle_goto_review_drawing,
        )
        self.import_page = ImportPage(
            self.ctx,
            on_data_changed=self._on_import_data_changed,
            on_view_completed=self._handle_view_import_batch,
            on_goto_review_batch=self._handle_goto_review_batch,
            on_view_ledger_in_query=self._handle_view_ledger_query,
            on_configure_official_directory=self._configure_official_directory,
        )
        self.review_page = ReviewPage(
            self.ctx,
            on_data_changed=self._on_review_data_changed,
            on_view_official=self._handle_view_review_result,
            on_goto_ledger=self._handle_goto_ledger,
        )
        self.cross_fill_page = CrossFillPage(self.ctx)
        self.settings_page = SettingsPage(
            self.ctx,
            on_settings_saved=self._on_settings_saved,
            on_library_changed=self._on_library_changed,
        )

        # 低频工具引用（收编于系统设置 -> 高级工具）
        self.tasks_page = self.settings_page.tasks_page
        self.governance_page = self.settings_page.governance_page

        self._pages = {
            "dashboard": self.dashboard_page,
            "query": self.query_page,
            "import": self.import_page,
            "review": self.review_page,
            "cross_fill": self.cross_fill_page,
            "settings": self.settings_page,
        }
        for page in self._pages.values():
            self.stack.addWidget(page)

        right_lay.addWidget(self.stack, 1)
        main_layout.addWidget(right_wrap, 1)

        status_bar = self.statusBar()
        status_bar.setObjectName("WorkbenchStatusBar")
        status_bar.setSizeGripEnabled(False)
        database_label = QLabel(db_mode)
        database_font = QFont(database_label.font())
        database_font.setFamilies(["Consolas", "JetBrains Mono", "Microsoft YaHei"])
        database_label.setFont(database_font)
        status_bar.addWidget(database_label)
        self.support_status_lbl = QLabel("有问题联系 超超 QQ 1513239404")
        self.support_status_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        status_bar.addPermanentWidget(self.support_status_lbl)
        self.status_pill = QLabel("本地就绪")
        status_bar.addPermanentWidget(self.status_pill)

    # ------------------------------------------------------------------
    # 导航与跨页上下文切换
    # ------------------------------------------------------------------

    def navigate_to(self, page_key: str, *, refresh: bool = True) -> None:
        # 兼容历史内部跳转键（不在侧栏增加多余按钮）
        adv_tool = ""
        if page_key in ("libraries", "tasks", "governance", "organize", "logs"):
            adv_tool = page_key
            page_key = "settings"
        elif page_key == "ledger":
            page_key = "query"
        elif page_key == "home":
            page_key = "dashboard"

        if page_key not in self._pages:
            return

        self.stack.setCurrentWidget(self._pages[page_key])
        for key, btn in self._nav_buttons.items():
            btn.setProperty("active", "true" if key == page_key else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        self._nav_seq += 1
        seq = self._nav_seq

        if not refresh:
            self._dirty_pages.discard(page_key)
            self._last_refresh_at[page_key] = time.monotonic()
            return

        # 从导航栏或待审核徽标常规切回「图纸审核」时，自动退出由导入/查询跳转带来的临时批次筛选，
        # 避免跨页面来回切换后审核页一直停留在旧批次/只看已确认列表。
        if page_key == "review" and self.review_page.has_temporary_scope():
            self.review_page.clear_batch_scope(refresh=False)
            self._dirty_pages.add("review")

        now = time.monotonic()
        is_dirty = page_key in self._dirty_pages
        within_throttle = (
            now - self._last_refresh_at.get(page_key, 0.0)
        ) < self._refresh_throttle_seconds
        if not adv_tool and not is_dirty and within_throttle:
            return

        QTimer.singleShot(
            0,
            lambda k=page_key, tool=adv_tool, s=seq: self._run_deferred_refresh(k, tool, s),
        )

    def _run_deferred_refresh(self, page_key: str, adv_tool: str, seq: int) -> None:
        if seq != self._nav_seq:
            return
        target_page = self._pages.get(page_key)
        if target_page is None or self.stack.currentWidget() is not target_page:
            return
        if page_key == "dashboard":
            self.dashboard_page.refresh()
        elif page_key == "query":
            self.query_page.clear_query_scope()
        elif page_key == "import":
            self.import_page.refresh()
        elif page_key == "review":
            self.review_page.refresh()
        elif page_key == "cross_fill":
            self.cross_fill_page.refresh()
        elif page_key == "settings":
            if adv_tool:
                self.settings_page.switch_to_advanced_tool(adv_tool)
            else:
                self.settings_page.refresh()
        self._dirty_pages.discard(page_key)
        self._last_refresh_at[page_key] = time.monotonic()

    def _configure_official_directory(self, folder: Path) -> None:
        self.navigate_to("settings", refresh=False)
        self.settings_page.settings_tabs.setCurrentIndex(0)
        self.settings_page.load_from_settings()
        self.settings_page.official_library_edit.setText(str(folder))
        self.settings_page.settings_status_lbl.setText("核对正式入库目录后，请点击保存。")

    def _on_top_search(self) -> None:
        keyword = self.global_search_edit.text().strip()
        if keyword:
            self._open_drawing_query(keyword)

    def _open_drawing_query(self, keyword: str) -> None:
        self.navigate_to("query", refresh=False)
        self.query_page.set_search_and_refresh(keyword=keyword, reset_existing_filters=True)

    def refresh_pending_badge(self) -> None:
        """刷新顶栏待审核计数；查询失败时保持静默，不影响主流程。"""
        try:
            with self.ctx.db.connect() as conn:
                count = conn.execute(
                    "SELECT COUNT(*) FROM drawings WHERE library_id=? "
                    "AND COALESCE(admission_status,'pending_review')!='approved' "
                    "AND COALESCE(void_status,'valid')!='void' "
                    "AND review_status NOT IN ('rejected','superseded')",
                    (self.ctx.active_library_id,),
                ).fetchone()[0]
            self.pending_badge.setText(f"待审核 {int(count)}")
        except Exception:
            pass

    def _handle_view_review_result(self, drawing_id):
        row=self.ctx.db.get_drawing(drawing_id)
        if not row or row['library_id']!=self.ctx.active_library_id or row['admission_status']!='approved':
            return
        self.navigate_to('query', refresh=False)
        self.query_page.set_search_and_refresh(keyword=row['drawing_no'],source_scope='library',agent_run_id='',
                                               reset_existing_filters=True)

    def _handle_view_import_batch(self, run_id: str) -> None:
        self.navigate_to("query", refresh=False)
        self.query_page.set_search_and_refresh(
            keyword="",
            source_scope="library",
            agent_run_id=run_id,
            reset_existing_filters=True,
        )

    def _handle_view_ledger_query(self) -> None:
        self.navigate_to("query", refresh=False)
        self.query_page.set_search_and_refresh(
            keyword="",
            source_scope="ledger",
            agent_run_id="",
            reset_existing_filters=True,
        )

    def _handle_goto_ledger(self) -> None:
        """从审核页入库引导跳转到导入页的「导入当前图库」页签。"""
        self.navigate_to("import", refresh=False)
        try:
            # 当前图库是第二个页签（见 ImportPage.mode_tabs）
            self.import_page.mode_tabs.setCurrentIndex(1)
        except Exception:
            pass

    def _handle_goto_review_batch(
        self, run_id: str, target_drawing_id: Optional[int] = None
    ) -> None:
        self.navigate_to("review", refresh=False)
        preferred_id = target_drawing_id
        preferred_filter = "pending_queue"
        if target_drawing_id is not None:
            rec = self.ctx.db.get_drawing(int(target_drawing_id))
            adm = str((rec or {}).get("admission_status") or "")
            if adm == "void":
                preferred_filter = "void_confirmed"
            elif adm == "approved":
                preferred_filter = "approved"
        elif run_id:
            rows = self.ctx.db.list_drawings_by_run(run_id)
            queue_rows = [
                r
                for r in rows
                if str(r.get("admission_status") or "pending_review") != "approved"
                and normalize_void_status(r.get("void_status")) != "void"
                and str(r.get("review_status") or "") != "rejected"
            ]
            if queue_rows:
                actionable = [
                    r
                    for r in queue_rows
                    if str(r.get("review_status") or "") in ("pending_review", "review_blocked", "needs_reconcile")
                    or normalize_void_status(r.get("void_status")) == VOID_STATUS_SUSPECTED
                ]
                preferred_id = int((actionable or queue_rows)[0]["id"])
            elif rows:
                first = rows[0]
                preferred_filter = (
                    "void_confirmed"
                    if normalize_void_status(first.get("void_status")) == VOID_STATUS_CONFIRMED
                    else "approved"
                )
                preferred_id = int(first["id"])
        self.review_page.set_batch_scope(
            run_id,
            target_drawing_id=preferred_id,
            status_filter=preferred_filter,
        )

    def _handle_goto_review_drawing(self, drawing_id: int) -> None:
        drawing = self.ctx.db.get_drawing(int(drawing_id))
        only_target = bool(drawing and normalize_void_status(drawing.get("void_status")) == "void")
        self.navigate_to("review", refresh=False)
        self.review_page.set_batch_scope(
            "",
            target_drawing_id=int(drawing_id),
            status_filter="void_confirmed" if only_target else "approved",
            only_target=only_target,
        )

    # ------------------------------------------------------------------
    # 图库切换与联动刷新
    # ------------------------------------------------------------------

    def _refresh_library_selector(self) -> None:
        self.library_combo.blockSignals(True)
        self.library_combo.clear()
        libs = self.ctx.db.list_libraries(active_only=True)
        selected_idx = 0
        for idx, lib in enumerate(libs):
            self.library_combo.addItem(f"{lib['name']} ({lib['code']})", lib["id"])
            if lib["id"] == self.ctx.active_library_id:
                selected_idx = idx
        if libs:
            self.library_combo.setCurrentIndex(selected_idx)
        self.library_combo.blockSignals(False)

    def _refresh_visible(self, *keys: str) -> None:
        # Hidden pages are marked dirty and refresh on navigation, rather than after every save.
        for key in keys:
            page = self._pages.get(key)
            if page is None:
                continue
            self._dirty_pages.add(key)
            if hasattr(page, 'invalidate_reads'):
                page.invalidate_reads()
            if self.stack.currentWidget() is page:
                page.refresh()
                self._dirty_pages.discard(key)
                self._last_refresh_at[key] = time.monotonic()

    def _on_combo_library_changed(self, index: int) -> None:
        lib_id = self.library_combo.itemData(index)
        if self.review_page.business_panel.busy:
            self.library_combo.blockSignals(True)
            self.library_combo.setCurrentIndex(self.library_combo.findData(self.ctx.active_library_id))
            self.library_combo.blockSignals(False)
            self.statusBar().showMessage('正在保存审核信息，请完成后再切换图库。',6000)
            return
        if lib_id is not None:
            self.ctx.active_library_id = int(lib_id)
            self._refresh_visible('dashboard', 'query', 'review', 'import', 'cross_fill', 'settings')
            self.refresh_pending_badge()

    def _on_library_changed(self) -> None:
        self._refresh_library_selector()
        self._refresh_visible('dashboard', 'query', 'review', 'import', 'cross_fill')
        self.refresh_pending_badge()

    def _on_review_data_changed(self) -> None:
        self._refresh_visible('dashboard', 'query', 'import', 'cross_fill', 'settings')
        self.refresh_pending_badge()

    def _on_import_data_changed(self) -> None:
        self._refresh_visible('dashboard', 'query', 'review', 'cross_fill', 'settings')
        self.refresh_pending_badge()

    def _on_query_data_changed(self) -> None:
        self._refresh_visible('dashboard', 'import', 'review', 'cross_fill', 'settings')
        self.refresh_pending_badge()

    def _on_tasks_changed(self) -> None:
        self._dirty_pages.add("settings")
        if self.stack.currentWidget() is self.settings_page:
            self.settings_page.tasks_page.refresh()
            self._dirty_pages.discard("settings")
            self._last_refresh_at["settings"] = time.monotonic()
        self.refresh_pending_badge()

    def _on_settings_saved(self) -> None:
        self._refresh_visible('dashboard')

    def closeEvent(self, event) -> None:  # noqa: N802
        workers=[getattr(page,name,None) for page,names in (
            (self.review_page,('_worker','_version_worker','_cleanup_worker')),
            (self.import_page,('_worker','_ledger_worker')),
            (self.cross_fill_page,('_worker',)),
            (self.settings_page,('_backup_worker',)),
            (self.review_page.business_panel,('_save_worker',))) for name in names]
        workers.append(getattr(self.query_page._last_void_dialog, '_delete_worker', None))
        readers = (self.query_page._query_reads, self.query_page._preview_reads,
                   self.query_page._thumb_reads, self.review_page._selection_reads,
                   self.review_page._prefetch_reads, self.review_page._section_ocr, self.review_page.business_panel._reader)
        if (self.query_page._removal_worker is not None
                or any(worker is not None and worker.isRunning() for worker in workers)
                or any(reader.busy for reader in readers)):
            self.statusBar().showMessage('后台操作仍在执行，请完成后再关闭窗口。',10000)
            event.ignore()
            return
        self.query_page.prepare_close()
        self.review_page.prepare_close()
        self.review_page._closing=True
        settings = create_app_qsettings()
        settings.setValue("main_window_geometry", self.saveGeometry())
        super().closeEvent(event)
