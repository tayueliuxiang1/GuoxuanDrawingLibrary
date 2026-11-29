"""首次启动选择数据根目录引导对话框。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
)


class FirstRunDialog(QDialog):
    """首次启动工作台引导选择工程图库数据根目录，并展示本机外部软件自检结果。"""

    def __init__(
        self,
        default_root: str,
        parent=None,
        autocad_warning: str = "",
        env_probe_lines: list[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("国轩图库管理系统 — 首次启动数据根目录设置")
        self.setMinimumWidth(560)
        self.selected_root: str = default_root

        layout = QVBoxLayout(self)
        layout.setSpacing(14)
        layout.setContentsMargins(24, 24, 24, 24)

        title = QLabel("欢迎使用国轩图库管理系统")
        title.setObjectName("PageTitle")
        layout.addWidget(title)

        desc = QLabel(
            "请选择本机用于存放工程图库工作区与归档索引的数据根目录。\n"
            "系统将严格遵守只读保护原则，不会覆盖原始 DWG、PDF 与原始 Excel。"
        )
        desc.setWordWrap(True)
        desc.setObjectName("MutedText")
        layout.addWidget(desc)

        # 外部环境自检清单：安装/首次启动时自动扫描后展示，让使用者一眼看到找到哪些外部软件
        if env_probe_lines:
            probe_title = QLabel("外部环境自检（首次启动自动扫描）")
            probe_title.setObjectName("PageTitle")
            layout.addWidget(probe_title)
            probe_view = QTextEdit()
            probe_view.setReadOnly(True)
            probe_view.setPlainText("\n".join(env_probe_lines))
            probe_view.setMinimumHeight(260)
            layout.addWidget(probe_view)
        elif autocad_warning:
            warning = QLabel(f"⚠ 环境提示：{autocad_warning}")
            warning.setWordWrap(True)
            warning.setObjectName("WarningText")
            layout.addWidget(warning)

        row = QHBoxLayout()
        self.path_edit = QLineEdit(default_root)
        browse_btn = QPushButton("浏览目录...")
        browse_btn.clicked.connect(self._browse)
        row.addWidget(self.path_edit, 1)
        row.addWidget(browse_btn)
        layout.addLayout(row)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        confirm_btn = QPushButton("确认并进入工作台")
        confirm_btn.setObjectName("PrimaryButton")
        confirm_btn.clicked.connect(self._confirm)
        btn_row.addWidget(confirm_btn)
        layout.addLayout(btn_row)

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择数据根目录", self.path_edit.text() or str(Path.home())
        )
        if chosen:
            self.path_edit.setText(chosen)

    def _confirm(self) -> None:
        text = self.path_edit.text().strip()
        if text:
            self.selected_root = text
            Path(self.selected_root).mkdir(parents=True, exist_ok=True)
            self.accept()
