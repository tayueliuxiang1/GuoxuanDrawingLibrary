"""首次启动选择数据根目录引导对话框。"""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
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
        default_official_library: str = "",
        default_ledger_xls: str = "",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("国轩图库管理系统 — 首次启动设置")
        self.setMinimumWidth(600)
        self.selected_root: str = default_root
        self.selected_official_library: str = default_official_library
        self.selected_ledger_xls: str = default_ledger_xls
        self._official_manually_edited: bool = False
        self.auto_publish_html_catalog: bool = True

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

        # 正式入库目录：图纸审核通过后归档的目标文件夹，默认桌面
        official_hint = QLabel(
            "正式入库目录（图纸审核通过后归档到这里；与数据根目录同盘可瞬间完成，跨盘将自动校验迁移）："
        )
        official_hint.setObjectName("MutedText")
        layout.addWidget(official_hint)
        official_row = QHBoxLayout()
        self.official_edit = QLineEdit(default_official_library)
        self.official_edit.textEdited.connect(self._mark_official_edited)
        official_browse = QPushButton("浏览目录...")
        official_browse.clicked.connect(self._browse_official)
        official_row.addWidget(self.official_edit, 1)
        official_row.addWidget(official_browse)
        layout.addLayout(official_row)

        # 历史总账 XLS：入库回写用，默认桌面（可留空，之后在导入页选择）
        ledger_hint = QLabel("历史总账 Excel（.xls，用于入库回写；可稍后在导入页选择）：")
        ledger_hint.setObjectName("MutedText")
        layout.addWidget(ledger_hint)
        ledger_row = QHBoxLayout()
        self.ledger_edit = QLineEdit(default_ledger_xls)
        ledger_browse = QPushButton("浏览文件...")
        ledger_browse.clicked.connect(self._browse_ledger)
        ledger_row.addWidget(self.ledger_edit, 1)
        ledger_row.addWidget(ledger_browse)
        layout.addLayout(ledger_row)

        self.html_catalog_chk = QCheckBox(
            "选中正式入库目录与总账后，自动在总账同目录形成标准查询格局（型材图库/正式入库、_同步工具 与 型材图库查询.html）"
        )
        self.html_catalog_chk.setChecked(True)
        layout.addWidget(self.html_catalog_chk)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        confirm_btn = QPushButton("确认并进入工作台")
        confirm_btn.setObjectName("PrimaryButton")
        confirm_btn.clicked.connect(self._confirm)
        btn_row.addWidget(confirm_btn)
        layout.addLayout(btn_row)

    @staticmethod
    def _desktop_path() -> str:
        """返回桌面路径（兼容 OneDrive 重定向），找不到时退回用户主目录。"""
        desktop = Path.home() / "Desktop"
        if desktop.is_dir():
            return str(desktop)
        onedrive = os.environ.get("OneDrive", "").strip()
        if onedrive:
            od = Path(onedrive) / "Desktop"
            if od.is_dir():
                return str(od)
        return str(Path.home())

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择数据根目录", self.path_edit.text() or str(Path.home())
        )
        if chosen:
            self.path_edit.setText(chosen)

    def _mark_official_edited(self) -> None:
        self._official_manually_edited = True

    def _browse_official(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "选择正式入库目录", self.official_edit.text() or self._desktop_path()
        )
        if chosen:
            self._official_manually_edited = True
            self.official_edit.setText(chosen)

    def _browse_ledger(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "选择历史总账 Excel",
            self.ledger_edit.text() or self._desktop_path(),
            "Excel 文件 (*.xls *.xlsx *.xlsm)",
        )
        if chosen:
            self.ledger_edit.setText(chosen)
            if not self._official_manually_edited:
                self.official_edit.setText(str(Path(chosen).resolve().parent / "型材图库" / "正式入库"))

    def _confirm(self) -> None:
        text = self.path_edit.text().strip()
        if text:
            self.selected_root = text
            Path(self.selected_root).mkdir(parents=True, exist_ok=True)
        self.selected_official_library = self.official_edit.text().strip()
        if self.selected_official_library:
            try:
                Path(self.selected_official_library).mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
        self.selected_ledger_xls = self.ledger_edit.text().strip()
        self.auto_publish_html_catalog = bool(self.html_catalog_chk.isChecked())
        self.accept()
