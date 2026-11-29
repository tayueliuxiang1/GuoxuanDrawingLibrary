"""任务列表与执行监控页。

设计要求：
- 默认简洁显示任务进度。
- 可展开查看 Agent 分工、工具调用、识别证据、执行日志与 API 消耗。
"""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import (
    friendly_error,
    friendly_status,
    friendly_task_stage,
    friendly_task_title,
)

_TASK_TYPE_CN = {
    "drawing_import": "图纸导入",
    "import": "图纸导入",
    "split_recognition": "图纸拆分与识别",
    "ledger_import": "总账导入",
    "cross_fill": "跨表补数",
    "audit": "图库核对",
    "review_cleanup": "异常清理",
}

_ROLE_CN = {
    "Coordinator": "流程调度",
    "Planner": "任务规划",
    "Executor": "执行处理",
    "Parser": "图纸解析",
    "Extractor": "信息提取",
    "Reviewer": "独立校验",
    "IndependentDrawingReviewer": "独立校验",
    "S2 Reviewer": "独立校验",
    "S2 独立审校": "独立校验",
    "Auditor": "核对检查",
}

_REQUEST_TYPE_CN = {
    "text": "文本解析",
    "vision": "图像识别",
    "ocr": "OCR 识别",
    "classify": "分类判断",
}

_SKILL_CN = {
    "autocad-automation": "CAD 自动化处理",
    "drawing-library-pipeline": "图库全流程调度",
    "drawing-split": "图纸拆分与识别",
    "excel-file-match": "表格目录匹配",
    "library-audit": "图库完整性核对",
}

_TOOL_CN = {
    "run_acad_split": "CAD 拆分执行",
    "IndependentDrawingReviewer": "独立校验引擎",
    "AcCoreConsoleRunner": "CAD 批处理工具",
}


def _sanitize_evidence_value(value):
    if isinstance(value, dict):
        return {str(k): _sanitize_evidence_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_evidence_value(v) for v in value]
    if isinstance(value, str):
        return friendly_error(value, max_len=0) or value
    return value


class TasksPage(QWidget):
    """任务中心与可展开执行详情面板。"""

    def __init__(self, ctx: AppContext, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        head = QHBoxLayout()
        t_box = QVBoxLayout()
        title = QLabel("任务列表与执行监控")
        title.setObjectName("PageTitle")
        sub = QLabel("默认简洁展示任务状态与进度，点击任务并展开下方详情查看执行步骤与输出")
        sub.setObjectName("MutedText")
        t_box.addWidget(title)
        t_box.addWidget(sub)
        head.addLayout(t_box)
        head.addStretch()

        self.toggle_detail_btn = QPushButton("展开执行详情")
        self.toggle_detail_btn.setCheckable(True)
        self.toggle_detail_btn.setChecked(True)
        self.toggle_detail_btn.clicked.connect(self._toggle_details)
        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self.refresh)
        head.addWidget(self.toggle_detail_btn)
        head.addWidget(refresh_btn)
        root.addLayout(head)

        # 智能服务月度预算总览条
        budget_card = QFrame()
        budget_card.setObjectName("Card")
        b_lay = QHBoxLayout(budget_card)
        b_lay.setContentsMargins(16, 10, 16, 10)
        self.budget_label = QLabel("智能服务本月费用：0.0000 美元 / 10.00 美元")
        self.budget_bar = QProgressBar()
        self.budget_bar.setMaximum(100)
        self.budget_bar.setFixedWidth(220)
        b_lay.addWidget(self.budget_label)
        b_lay.addStretch()
        b_lay.addWidget(self.budget_bar)
        root.addWidget(budget_card)

        splitter = QSplitter(Qt.Vertical)

        # 任务列表卡片
        list_card = QFrame()
        list_card.setObjectName("Card")
        l_lay = QVBoxLayout(list_card)
        l_lay.setContentsMargins(12, 12, 12, 12)
        self.tasks_table = QTableWidget(0, 6)
        self.tasks_table.setHorizontalHeaderLabels(
            ["任务序号", "任务名称", "类型", "状态", "当前阶段", "进度"]
        )
        self.tasks_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.tasks_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.tasks_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tasks_table.verticalHeader().setVisible(False)
        self.tasks_table.itemSelectionChanged.connect(self._load_selected_task_detail)
        l_lay.addWidget(self.tasks_table)
        splitter.addWidget(list_card)

        # 可展开详情区域
        self.detail_card = QFrame()
        self.detail_card.setObjectName("Card")
        d_lay = QVBoxLayout(self.detail_card)
        d_lay.setContentsMargins(12, 12, 12, 12)
        self.detail_tabs = QTabWidget()

        self.steps_table = QTableWidget(0, 5)
        self.steps_table.setHorizontalHeaderLabels(
            ["序号", "执行角色", "调用能力", "执行操作", "输出摘要"]
        )
        self.steps_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.steps_table.verticalHeader().setVisible(False)
        self.steps_table.setEditTriggers(QTableWidget.NoEditTriggers)

        self.evidence_view = QTextEdit()
        self.evidence_view.setReadOnly(True)
        self.logs_view = QTextEdit()
        self.logs_view.setReadOnly(True)
        self.api_usage_table = QTableWidget(0, 6)
        self.api_usage_table.setHorizontalHeaderLabels(
            ["时间", "模型", "类型", "输入/输出词元", "估算费用（美元）", "状态"]
        )
        self.api_usage_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.api_usage_table.verticalHeader().setVisible(False)
        self.api_usage_table.setEditTriggers(QTableWidget.NoEditTriggers)

        self.detail_tabs.addTab(self.steps_table, "执行步骤与操作明细")
        self.detail_tabs.addTab(self.evidence_view, "识别证据详情")
        self.detail_tabs.addTab(self.logs_view, "执行日志")
        self.detail_tabs.addTab(self.api_usage_table, "费用明细")
        d_lay.addWidget(self.detail_tabs)

        splitter.addWidget(self.detail_card)
        splitter.setSizes([280, 260])
        root.addWidget(splitter, 1)

    def _toggle_details(self) -> None:
        visible = self.toggle_detail_btn.isChecked()
        self.detail_card.setVisible(visible)
        self.toggle_detail_btn.setText("收起执行详情" if visible else "展开执行详情")

    def refresh(self) -> None:
        spend = self.ctx.cost_tracker.get_monthly_spend()
        budget = self.ctx.settings.ai.monthly_budget_usd
        pct = min(100, int((spend / budget) * 100)) if budget > 0 else 0
        self.budget_label.setText(f"智能服务本月费用：{spend:.4f} 美元 / {budget:.2f} 美元")
        self.budget_bar.setValue(pct)

        tasks = self.ctx.task_manager.list_tasks()
        self.tasks_table.setRowCount(len(tasks))
        for r, t in enumerate(tasks):
            id_item = QTableWidgetItem(f"任务 #{r + 1}")
            id_item.setData(Qt.UserRole, t["id"])
            raw_type = str(t.get("task_type") or "")
            type_cn = _TASK_TYPE_CN.get(raw_type, friendly_error(raw_type) or "-")
            self.tasks_table.setItem(r, 0, id_item)
            self.tasks_table.setItem(r, 1, QTableWidgetItem(friendly_task_title(t["title"])))
            self.tasks_table.setItem(r, 2, QTableWidgetItem(type_cn))
            self.tasks_table.setItem(r, 3, QTableWidgetItem(friendly_status(t["status"])))
            self.tasks_table.setItem(r, 4, QTableWidgetItem(friendly_task_stage(t["current_stage"])))
            self.tasks_table.setItem(r, 5, QTableWidgetItem(f"{t['progress']:.0f}%"))
        for col in (0, 2, 3, 4, 5):
            self.tasks_table.resizeColumnToContents(col)

        if tasks and self.tasks_table.currentRow() < 0:
            self.tasks_table.selectRow(0)
        else:
            self._load_selected_task_detail()
        self._load_logs_and_api()

    def _load_selected_task_detail(self) -> None:
        row = self.tasks_table.currentRow()
        if row < 0:
            self.steps_table.setRowCount(0)
            self.evidence_view.clear()
            return
        id_item = self.tasks_table.item(row, 0)
        task_id = str(id_item.data(Qt.UserRole) or id_item.text())
        detail = self.ctx.task_manager.get_task_detail(task_id)
        if not detail:
            return
        steps = detail.get("steps", [])
        self.steps_table.setRowCount(len(steps))
        evidences = []
        for r, st in enumerate(steps):
            raw_role = str(st.get("agent_role") or "")
            role_cn = _ROLE_CN.get(raw_role, friendly_error(raw_role) or "-")
            raw_skill = str(st.get("skill_name") or "")
            skill_cn = _SKILL_CN.get(raw_skill, friendly_error(raw_skill) or "-")
            raw_tool = str(st.get("tool_name") or "")
            tool_cn = _TOOL_CN.get(raw_tool, friendly_error(raw_tool) or "-")
            summary_cn = friendly_error(str(st.get("output_summary") or ""), max_len=0) or "-"
            self.steps_table.setItem(r, 0, QTableWidgetItem(str(st["step_order"])))
            self.steps_table.setItem(r, 1, QTableWidgetItem(role_cn))
            self.steps_table.setItem(r, 2, QTableWidgetItem(skill_cn))
            self.steps_table.setItem(r, 3, QTableWidgetItem(tool_cn))
            self.steps_table.setItem(r, 4, QTableWidgetItem(summary_cn))
            try:
                ev = json.loads(st.get("evidence_json") or "{}")
            except Exception:
                ev = st.get("evidence_json")
            evidences.append(
                {
                    "步骤": st["step_order"],
                    "角色": role_cn,
                    "证据": _sanitize_evidence_value(ev),
                }
            )
        for col in (0, 1, 2, 3):
            self.steps_table.resizeColumnToContents(col)
        self.evidence_view.setPlainText(json.dumps(evidences, ensure_ascii=False, indent=2))

    def _load_logs_and_api(self) -> None:
        log_file = Path(self.ctx.logs_dir) / "gdl_app.log"
        if log_file.is_file():
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
            self.logs_view.setPlainText("\n".join(lines))
        else:
            self.logs_view.setPlainText("暂无运行日志。")

        with self.ctx.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ai_usage_logs ORDER BY id DESC LIMIT 50"
            ).fetchall()
        self.api_usage_table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            req_raw = str(row["request_type"] or "")
            self.api_usage_table.setItem(r, 0, QTableWidgetItem(row["created_at"][:19]))
            self.api_usage_table.setItem(r, 1, QTableWidgetItem(row["model"]))
            self.api_usage_table.setItem(r, 2, QTableWidgetItem(_REQUEST_TYPE_CN.get(req_raw, req_raw)))
            self.api_usage_table.setItem(
                r, 3, QTableWidgetItem(f"{row['prompt_tokens']} / {row['completion_tokens']}")
            )
            self.api_usage_table.setItem(r, 4, QTableWidgetItem(f"{row['estimated_cost_usd']:.6f}"))
            self.api_usage_table.setItem(r, 5, QTableWidgetItem(friendly_status(row["status"])))
