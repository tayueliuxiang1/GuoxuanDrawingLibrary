"""Skills 加载校验、Golden Dataset 保护与自主研发 Sandbox 监控页。"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import friendly_error, friendly_status

_SKILL_NAME_CN = {
    "autocad-automation": "CAD 自动化处理",
    "drawing-library-pipeline": "图库全流程调度",
    "drawing-split": "图纸拆分与识别",
    "excel-file-match": "表格目录匹配与回写",
    "library-audit": "图库完整性核对",
}


class GovernancePage(QWidget):
    """系统治理页：查看五个专业 Skills、Golden Dataset 契约状态与 Sandbox 实验。"""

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
        title = QLabel("专业能力、验收基准与隔离区治理")
        title.setObjectName("PageTitle")
        sub = QLabel("查看核心专业能力加载状态、验收基准契约及沙箱隔离运行状态")
        sub.setObjectName("MutedText")
        t_box.addWidget(title)
        t_box.addWidget(sub)
        head.addLayout(t_box)
        head.addStretch()
        refresh_btn = QPushButton("重新校验")
        refresh_btn.clicked.connect(self.refresh)
        head.addWidget(refresh_btn)
        root.addLayout(head)
        self.check_summary_lbl=QLabel("校验结果将在此显示")
        self.check_summary_lbl.setWordWrap(True)
        root.addWidget(self.check_summary_lbl)

        # Golden Dataset 状态卡
        golden_card = QFrame()
        golden_card.setObjectName("Card")
        g_lay = QVBoxLayout(golden_card)
        g_lay.setContentsMargins(16, 14, 16, 14)
        g_title = QLabel("生产验收基准契约（只读校验）")
        g_title.setObjectName("SectionTitle")
        self.golden_label = QLabel("")
        self.golden_label.setWordWrap(True)
        g_lay.addWidget(g_title)
        g_lay.addWidget(self.golden_label)
        root.addWidget(golden_card)

        # Skills 列表卡
        skills_card = QFrame()
        skills_card.setObjectName("Card")
        s_lay = QVBoxLayout(skills_card)
        s_lay.setContentsMargins(16, 14, 16, 14)
        s_title = QLabel("专业能力加载状态")
        s_title.setObjectName("SectionTitle")
        s_lay.addWidget(s_title)

        self.skills_table = QTableWidget(0, 5)
        self.skills_table.setHorizontalHeaderLabels(
            ["能力名称", "校验状态", "参考规范数", "脚本工具数", "职责描述"]
        )
        self.skills_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.skills_table.verticalHeader().setVisible(False)
        self.skills_table.setEditTriggers(QTableWidget.NoEditTriggers)
        s_lay.addWidget(self.skills_table)
        root.addWidget(skills_card, 1)

    def refresh(self) -> None:
        gs = self.ctx.golden_validator.check_status()
        c = gs.contract.get("immutable_constraints", {})
        self.golden_label.setText(
            f"状态：{friendly_status(str(gs.status))}  |  契约完整性：{'完整' if gs.contract_valid else '异常'}  |  "
            f"真实数据集已导入：{'是' if gs.is_real_dataset_imported else '否'}\n"
            f"不可变基准：{c.get('expected_drawings_count', '?')} 张图纸 / "
            f"{c.get('expected_sources_count', '?')} 个来源 / "
            f"{c.get('expected_excel_records_count', '?')} 条记录 / "
            f"{c.get('expected_mismatch_tolerance', '?')} 错配"
        )

        skills = self.ctx.skills_loader.discover()
        self.skills_table.setRowCount(len(skills))
        valid=sum(bool(meta.is_valid) for meta in skills.values())
        self.check_summary_lbl.setText(f"可用能力 {valid}/{len(skills)}；异常 {len(skills)-valid}。具体原因见下表。")
        for r, (name, meta) in enumerate(skills.items()):
            name_cn = _SKILL_NAME_CN.get(name, name)
            desc_cn = friendly_error(
                str(meta.description or "").replace("专业 Skill", "专业能力").replace("Skill", "专业能力"),
                max_len=0,
            ) or str(meta.description or "")
            status_str = "通过" if meta.is_valid else friendly_error("; ".join(meta.validation_errors))
            self.skills_table.setItem(r, 0, QTableWidgetItem(name_cn))
            self.skills_table.setItem(r, 1, QTableWidgetItem(status_str))
            self.skills_table.setItem(r, 2, QTableWidgetItem(str(len(meta.references))))
            self.skills_table.setItem(r, 3, QTableWidgetItem(str(len(meta.scripts))))
            self.skills_table.setItem(r, 4, QTableWidgetItem(desc_cn))
        self.skills_table.setColumnWidth(0, 175)
        self.skills_table.setColumnWidth(1, 75)
        self.skills_table.setColumnWidth(2, 90)
        self.skills_table.setColumnWidth(3, 90)
