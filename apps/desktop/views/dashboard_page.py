"""工作首页（DashboardPage）视图。

面向日常工程图纸管理：
1. 顶部：软件欢迎信息 + 全局图纸搜索框（直达图纸查询页面）
2. 中间：两个核心快捷入口（导入图纸 / 待审核图纸）
3. 底部：「近期工作」仅展示真实数据库与任务记录（待审核数、最近一次导入/处理结果、必要异常提醒）
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import (
    friendly_status,
    friendly_task_stage,
    friendly_task_summary,
    friendly_task_title,
)
from core.issue_labels import format_alert_line


def _status_cn(status: str) -> str:
    return friendly_status(status, default="-")


class DashboardPage(QWidget):
    """工程图纸工作首页。"""

    def __init__(
        self,
        ctx: AppContext,
        on_navigate: Callable[[str], None],
        *,
        on_search: Callable[[str], None],
        on_tasks_changed: Optional[Callable[[], None]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("DashboardPage")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.ctx = ctx
        self.on_navigate = on_navigate
        self.on_search = on_search
        self.on_tasks_changed = on_tasks_changed
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        # 1. 顶部欢迎区 + 全局搜索卡片
        hero_card = QFrame()
        hero_card.setObjectName("Card")
        hero_lay = QVBoxLayout(hero_card)
        hero_lay.setContentsMargins(16, 16, 16, 16)
        hero_lay.setSpacing(12)

        top_row = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(4)
        hero_title = QLabel("工作首页")
        hero_title.setObjectName("HeroTitle")
        self.welcome_label = QLabel(
            "欢迎使用国轩图库管理系统 — 快速检索当前总账与已归档工程图纸，或开始新的导入与审核工作。"
        )
        self.welcome_label.setObjectName("MutedText")
        title_box.addWidget(hero_title)
        title_box.addWidget(self.welcome_label)
        top_row.addLayout(title_box, 1)

        refresh_btn = QPushButton("刷新状态")
        refresh_btn.setCursor(Qt.PointingHandCursor)
        refresh_btn.clicked.connect(self.refresh)
        top_row.addWidget(refresh_btn, 0, Qt.AlignTop)
        hero_lay.addLayout(top_row)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName("HeroSearchEdit")
        self.search_edit.setPlaceholderText("搜索图号或图名")
        self.search_edit.setAccessibleName("搜索图号或图名")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMaximumWidth(420)
        self.search_edit.returnPressed.connect(self._search_drawings)
        self.search_btn = QPushButton("图纸查询")
        self.search_btn.clicked.connect(self._search_drawings)
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.search_btn)
        search_row.addStretch(1)
        hero_lay.addLayout(search_row)

        root.addWidget(hero_card)

        # 2. 中间两个快捷入口卡片
        quick_row = QHBoxLayout()
        quick_row.setSpacing(14)

        self.card_import, self.btn_goto_import, self.import_badge = self._make_shortcut_card(
            icon_char="⇧",
            title="导入图纸",
            desc="拖拽或选择新图纸自动拆分与按图号整理，或更新历史 Excel 只读索引。",
            btn_text="导入新图纸",
            badge_text="批量处理",
            badge_obj="BadgeGray",
            on_click=lambda: self.on_navigate("import"),
        )
        self.card_review, self.btn_goto_review, self.review_badge = self._make_shortcut_card(
            icon_char="✓",
            title="待审核图纸",
            desc="集中校对未识别图号、材质冲突与疑似作废图纸，连续确认并保存入库。",
            btn_text="前往图纸审核",
            badge_text="0 项待审",
            badge_obj="BadgeGreen",
            on_click=lambda: self.on_navigate("review"),
        )

        self.btn_goto_import.setObjectName("PrimaryButton")
        quick_row.addWidget(self.card_import, 1)
        quick_row.addWidget(self.card_review, 1)
        root.addLayout(quick_row)

        # 3. 底部「近期工作」各独立卡片区块（直接置于柔和浅灰蓝画布上，层次分明）
        recent_head = QHBoxLayout()
        recent_head.setContentsMargins(2, 4, 2, 0)
        r_title = QLabel("近期工作")
        r_title.setObjectName("SectionTitle")
        self.recent_hint_lbl = QLabel("基于当前工作库与历史索引的实时状态")
        self.recent_hint_lbl.setObjectName("MutedText")
        recent_head.addWidget(r_title)
        recent_head.addSpacing(10)
        recent_head.addWidget(self.recent_hint_lbl)
        recent_head.addStretch()
        root.addLayout(recent_head)

        # 两栏信息摘要（左右并排等高卡片）
        info_row = QHBoxLayout()
        info_row.setSpacing(14)

        # 左块：待审核数量与状态
        pending_box = QFrame()
        pending_box.setObjectName("SubCard")
        pending_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        pending_box.setMinimumHeight(132)
        p_lay = QVBoxLayout(pending_box)
        p_lay.setContentsMargins(16, 16, 16, 16)
        p_lay.setSpacing(8)
        p_head = QHBoxLayout()
        p_title = QLabel("待审核事项")
        p_title.setObjectName("SectionTitle")
        p_head.addWidget(p_title)
        p_head.addStretch()
        p_lay.addLayout(p_head)

        self.pending_value_lbl = QLabel("0 张")
        self.pending_value_lbl.setObjectName("MetricValue")
        self.pending_detail_lbl = QLabel("当前暂无待审核图纸")
        self.pending_detail_lbl.setObjectName("MutedText")
        self.pending_detail_lbl.setWordWrap(True)
        self.pending_detail_lbl.setMinimumHeight(46)
        p_lay.addWidget(self.pending_value_lbl)
        p_lay.addWidget(self.pending_detail_lbl)
        p_lay.addStretch()

        # 右块：最近一次导入或处理结果
        last_box = QFrame()
        last_box.setObjectName("SubCard")
        last_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        last_box.setMinimumHeight(132)
        l_lay = QVBoxLayout(last_box)
        l_lay.setContentsMargins(16, 16, 16, 16)
        l_lay.setSpacing(8)
        l_head = QHBoxLayout()
        l_title = QLabel("最近一次导入 / 处理结果")
        l_title.setObjectName("SectionTitle")
        l_head.addWidget(l_title)
        l_head.addStretch()
        l_lay.addLayout(l_head)

        self.latest_task_lbl = QLabel("暂无导入或处理记录")
        self.latest_task_lbl.setStyleSheet("font-size: 14px; font-weight: 600; color: #0F172A;")
        self.latest_task_lbl.setWordWrap(True)
        self.latest_task_lbl.setMinimumHeight(24)
        self.latest_task_sub_lbl = QLabel("可前往「图纸导入」添加图纸或更新当前图库索引")
        self.latest_task_sub_lbl.setObjectName("MutedText")
        self.latest_task_sub_lbl.setWordWrap(True)
        self.latest_task_sub_lbl.setMinimumHeight(48)
        l_lay.addWidget(self.latest_task_lbl)
        l_lay.addWidget(self.latest_task_sub_lbl)
        l_lay.addStretch()

        info_row.addWidget(pending_box, 1)
        info_row.addWidget(last_box, 1)
        root.addLayout(info_row)

        # 独立卡片：需要关注的异常提醒
        alerts_card = QFrame()
        alerts_card.setObjectName("Card")
        alerts_lay = QVBoxLayout(alerts_card)
        alerts_lay.setContentsMargins(16, 16, 16, 16)
        alerts_lay.setSpacing(10)

        alert_head = QHBoxLayout()
        alert_lbl = QLabel("需要关注的异常提醒")
        alert_lbl.setObjectName("SectionTitle")
        alert_head.addWidget(alert_lbl)
        alert_head.addStretch()
        alerts_lay.addLayout(alert_head)

        self.alerts_list = QListWidget()
        self.alerts_list.setMinimumHeight(104)
        self.alerts_list.setMaximumHeight(160)
        self.alerts_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.alerts_list.customContextMenuRequested.connect(self._on_alerts_context_menu)
        self.alerts_list.itemDoubleClicked.connect(self._on_alert_activated)
        self.alerts_list.setToolTip("双击查看详情；右键可忽略此条/全部，也可恢复已忽略的提醒")
        alerts_lay.addWidget(self.alerts_list, 1)

        root.addWidget(alerts_card, 1)

    def _search_drawings(self) -> None:
        self.on_search(self.search_edit.text().strip())

    @staticmethod
    def _make_shortcut_card(
        *,
        icon_char: str,
        title: str,
        desc: str,
        btn_text: str,
        badge_text: str,
        badge_obj: str,
        on_click: Callable[[], None],
    ) -> tuple[QFrame, QPushButton, QLabel]:
        card = QFrame()
        card.setObjectName("ActionCard")
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(8)

        head = QHBoxLayout()
        ico = QLabel(icon_char)
        ico.setStyleSheet("font-size: 18px; font-weight: 700; color: #2563EB;")
        t_lbl = QLabel(title)
        t_lbl.setObjectName("SectionTitle")
        badge = QLabel(badge_text)
        badge.setObjectName(badge_obj)
        head.addWidget(ico)
        head.addSpacing(6)
        head.addWidget(t_lbl)
        head.addStretch()
        head.addWidget(badge)
        lay.addLayout(head)

        d_lbl = QLabel(desc)
        d_lbl.setObjectName("MutedText")
        d_lbl.setWordWrap(True)
        lay.addWidget(d_lbl, 1)

        btn = QPushButton(btn_text)
        btn.setCursor(Qt.PointingHandCursor)
        btn.clicked.connect(on_click)
        lay.addWidget(btn)
        return card, btn, badge

    def _on_alert_activated(self, item: QListWidgetItem) -> None:
        target = item.data(Qt.UserRole)
        if isinstance(target, str) and target:
            self.on_navigate(target)

    def _on_alerts_context_menu(self, pos) -> None:
        """异常提醒右键菜单：忽略此条 / 忽略全部 / 恢复全部已忽略。"""
        from apps.desktop.views.workflow_actions import confirm_action

        item = self.alerts_list.itemAt(pos)
        issue_id = item.data(Qt.UserRole + 1) if item is not None else None
        menu = QMenu(self)
        act_one = act_all = act_restore = None
        if issue_id is not None:
            act_one = menu.addAction(f"忽略此条提醒（#{issue_id}）")
        act_all = menu.addAction("忽略全部异常提醒")
        ignored = self.ctx.db.list_ignored_issues(self.ctx.active_library_id, limit=50)
        if ignored:
            act_restore = menu.addAction(f"恢复全部已忽略提醒（{len(ignored)} 条）")
        chosen = menu.exec(self.alerts_list.mapToGlobal(pos))
        if chosen is not None and chosen == act_one:
            self.ignore_alert(issue_id=issue_id)
        elif chosen is not None and chosen == act_all:
            # 批量忽略不可逆感强，需二次确认（单条忽略可随时恢复，不强制确认）
            if confirm_action(self, "忽略全部异常提醒", "将当前图库所有异常提醒标记为已忽略。",
                              "此操作可通过右键「恢复全部已忽略提醒」撤销。", "忽略全部"):
                self.ignore_alert(ignore_all=True)
        elif chosen is not None and chosen == act_restore:
            self.restore_alert(restore_all=True)

    def ignore_alert(self, *, issue_id: Optional[int] = None, ignore_all: bool = False) -> int:
        """关闭异常提醒（供右键菜单与测试调用）：单条或按当前图库全部，返回关闭条数。"""
        lib_id = self.ctx.active_library_id
        if ignore_all:
            closed = self.ctx.db.ignore_all_open_issues(lib_id)
        elif issue_id is not None:
            closed = 1 if self.ctx.db.ignore_audit_issue(int(issue_id)) else 0
        else:
            closed = 0
        if closed:
            self.refresh()
        return closed

    def restore_alert(self, *, issue_id: Optional[int] = None, restore_all: bool = False) -> int:
        """撤销忽略（供右键菜单与测试调用）：单条或按当前图库全部恢复，返回恢复条数。"""
        lib_id = self.ctx.active_library_id
        if restore_all:
            restored = self.ctx.db.restore_all_ignored_issues(lib_id)
        elif issue_id is not None:
            restored = 1 if self.ctx.db.restore_audit_issue(int(issue_id)) else 0
        else:
            restored = 0
        if restored:
            self.refresh()
        return restored

    def refresh(self) -> None:
        lib_id = self.ctx.active_library_id
        stats = self.ctx.db.get_dashboard_stats(lib_id)
        active_lib: Optional[Dict[str, Any]] = (
            self.ctx.db.get_library(lib_id) if lib_id is not None else None
        )
        lib_name = active_lib["name"] if active_lib else "未选择"
        latest_ledger = self.ctx.db.get_current_ledger_import(
            self.ctx.active_library_id, self.ctx.official_library_dir)

        drawings_cnt = int(stats.get("drawings_count") or 0)
        ledger_cnt = int(latest_ledger.get("total_records") or 0) if latest_ledger else 0
        self.welcome_label.setText(
            f"当前工作图库：{lib_name}  |  已入库图纸 {drawings_cnt} 份"
            + (f"  |  当前总账索引 {ledger_cnt} 条" if ledger_cnt else "")
        )

        pending_reviews = int(stats.get("pending_reviews_count") or 0)
        self.btn_goto_review.setText(f"处理待审核（{pending_reviews}）")
        self.btn_goto_review.setToolTip("进入待审核图纸" if pending_reviews else "当前无待审核图纸")
        suspected_voids = int(stats.get("suspected_void_count") or 0)
        open_issues = int(stats.get("open_issues_count") or 0)

        self.pending_value_lbl.setText(f"{pending_reviews} 张")
        if pending_reviews > 0:
            self.pending_value_lbl.setObjectName("MetricValueWarn")
            self.review_badge.setText(f"{pending_reviews} 项待审")
            self.review_badge.setObjectName("BadgeAmber")
            self.btn_goto_review.setEnabled(True)
        else:
            self.pending_value_lbl.setObjectName("MetricValue")
            self.review_badge.setText("已清空" if drawings_cnt > 0 else "暂无待审")
            self.review_badge.setObjectName("BadgeGreen" if drawings_cnt > 0 else "BadgeGray")
            self.btn_goto_review.setEnabled(False)
        for w in (self.pending_value_lbl, self.review_badge):
            w.style().unpolish(w)
            w.style().polish(w)

        detail_parts: List[str] = []
        if pending_reviews > 0:
            detail_parts.append(f"待人工审核/处理 {pending_reviews} 张")
        if suspected_voids > 0:
            detail_parts.append(f"疑似作废待核 {suspected_voids} 张")
        if open_issues > 0:
            detail_parts.append(f"未关闭审计提示 {open_issues} 条")
        self.pending_detail_lbl.setText(
            "；".join(detail_parts) if detail_parts else "当前工作库暂无待审核图纸，已正式入库图纸可前往查询。"
        )

        # 最近一次真实处理 / 历史更新摘要
        recent_tasks = [
            t
            for t in (stats.get("recent_tasks") or [])
            if str(t.get("task_type") or "") not in ("init", "pipeline_plan")
        ] or (stats.get("recent_tasks") or [])
        latest_task = recent_tasks[0] if recent_tasks else None
        task_ts = str((latest_task or {}).get("updated_at") or (latest_task or {}).get("created_at") or "")
        ledger_ts = str((latest_ledger or {}).get("updated_at") or "")

        if latest_ledger and ledger_ts >= task_ts:
            self.latest_task_lbl.setText(
                f"当前图库只读索引：{latest_ledger.get('total_records', 0)} 条总账（已匹配 {latest_ledger.get('matched_records', 0)}）"
            )
            self.latest_task_sub_lbl.setText(
                f"更新时间：{ledger_ts[:19].replace('T', ' ')}\n"
                f"待确认 {latest_ledger.get('manual_confirm_records', 0)} · "
                f"材质冲突 {latest_ledger.get('material_conflict_records', 0)} · "
                f"未找到图纸 {latest_ledger.get('unmatched_records', 0)}"
            )
        elif latest_task:
            st_cn = _status_cn(str(latest_task.get("status") or ""))
            title_cn = friendly_task_title(latest_task.get("title") or "图纸处理任务")
            self.latest_task_lbl.setText(f"{title_cn}（{st_cn}）")
            ts_disp = task_ts[:19].replace("T", " ") or "-"
            raw_summary = str(latest_task.get("result_summary") or "").strip()
            if raw_summary:
                summary_disp = friendly_task_summary(raw_summary)
                sub_line = f"处理结果：{summary_disp}"
            else:
                stage_disp = friendly_task_stage(str(latest_task.get("current_stage") or ""))
                sub_line = f"当前阶段：{stage_disp}"
            self.latest_task_sub_lbl.setText(f"更新时间：{ts_disp}\n{sub_line}")
        else:
            self.latest_task_lbl.setText("暂无近期导入或处理记录")
            self.latest_task_sub_lbl.setText("可前往「图纸导入」添加图纸进行自动拆分，或只读更新当前图库索引")

        # 真实异常提醒列表（无空洞占位文案）
        self.alerts_list.clear()
        if pending_reviews > 0:
            it = QListWidgetItem(
                f"[待审核] 当前共有 {pending_reviews} 张图纸需要人工确认图号或核实异常（双击前往审核）"
            )
            it.setData(Qt.UserRole, "review")
            self.alerts_list.addItem(it)
        if suspected_voids > 0:
            it = QListWidgetItem(
                f"[作废核查] 发现 {suspected_voids} 张疑似作废图纸，请人工确认作废或恢复有效（双击前往审核）"
            )
            it.setData(Qt.UserRole, "review")
            self.alerts_list.addItem(it)

        for issue in stats.get("recent_issues") or []:
            created = str(issue.get("created_at") or "")
            date_part = created[:10].replace("T", " ") if created else "日期未知"
            it = QListWidgetItem(f"[提醒 · {date_part}] {format_alert_line(issue)}")
            it.setData(Qt.UserRole, "review")
            it.setData(Qt.UserRole + 1, int(issue["id"]))
            self.alerts_list.addItem(it)

        if latest_ledger:
            mc = int(latest_ledger.get("material_conflict_records") or 0)
            dup = int(latest_ledger.get("duplicate_no_records") or 0)
            unm = int(latest_ledger.get("unmatched_records") or 0)
            if mc > 0 or dup > 0 or unm > 0:
                it = QListWidgetItem(
                    f"[当前总账] 存在材质冲突 {mc} 条、重号 {dup} 条、未找到图纸 {unm} 条（双击前往图纸查询）"
                )
                it.setData(Qt.UserRole, "query")
                self.alerts_list.addItem(it)

        if self.alerts_list.count() == 0:
            empty_it = QListWidgetItem("当前暂无待处理异常提醒。")
            empty_it.setFlags(Qt.NoItemFlags)
            self.alerts_list.addItem(empty_it)
