"""系统设置与高级工具页面（SettingsPage）。

结构：
- Tab 0（常规与环境设置）：数据根目录、AutoCAD 2027 自动化路径、Excel COM、DeepSeek API 配置、运行环境探测
- Tab 1（高级工具）：收编低频与开发治理入口，使主侧栏保持严格简洁的 4 个核心工作页面
  · 多图库管理与切换
  · 后台任务监控（TasksPage）
  · Skills 与基准治理（GovernancePage）
  · 整理输出目录快捷管理
  · 运行日志（LogPanel）
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import friendly_error, friendly_exception, friendly_status
from apps.desktop.views.file_actions import open_or_locate_local_file
from apps.desktop.views.governance_page import GovernancePage
from apps.desktop.views.log_panel import LogPanel
from apps.desktop.views.tasks_page import TasksPage
from modules.env_probe import EnvironmentReport, collect_environment_report


def format_probe_lines(report: EnvironmentReport, root_path: Path, root_rw: bool) -> list[str]:
    """把环境探测结果格式化为界面文本行（纯函数，便于独立测试）。"""
    acad_ok = any(
        c.available and ("autocad" in c.name.lower() or "accoreconsole" in c.name.lower())
        for c in report.components
    )
    excel_comp = next((c for c in report.components if "excel" in c.name.lower()), None)
    excel_ok = bool(excel_comp and excel_comp.available)
    excel_is_wps = bool(
        excel_comp
        and (
            "wps" in excel_comp.version.lower()
            or "wps" in excel_comp.detail.lower()
            or Path(excel_comp.path).name.lower() in {"et.exe", "wps.exe"}
        )
    )
    if excel_ok and excel_is_wps:
        excel_line = (
            f"⚠ Excel：WPS 兼容模式（{excel_comp.path or 'et.exe'}）；"
            "真 Microsoft Excel 优先，回写后建议复核格式"
        )
    elif excel_ok:
        excel_line = "✔ Excel：已就绪（Microsoft Excel 支持表格读写与数据回填）"
    else:
        excel_line = "✘ Excel：未就绪（表格回填功能需安装 Microsoft Excel）"
    lines = [
        f"{'✔' if acad_ok else '✘'} AutoCAD：{'已就绪（支持图纸拆分与预览）' if acad_ok else '未就绪（请确认本机已安装 AutoCAD）'}",
        excel_line,
        f"{'✔' if root_rw else '✘'} 数据根目录：{'可正常读写' if root_rw else '目录不存在或无读写权限'}（{root_path}）",
    ]
    compat = report.autocad_compatibility
    if compat is not None:
        year_text = str(compat.detected_year) if compat.detected_year is not None else "未确认版本"
        lines.append(
            f"{'✔' if compat.is_validated else '⚠'} CAD 版本自检："
            f"检测到 AutoCAD {year_text}，已验证基准 AutoCAD {compat.validated_year}"
        )
        lines.append(f"   安装路径：{compat.path or '未检测到'}")
        lines.append(f"   COM 接口：{compat.com_prog_id or '未注册'}")
        if compat.warning:
            lines.append(f"   {compat.warning}")
    return lines


class SettingsPage(QWidget):
    """系统设置与低频高级工具集合页。"""

    def __init__(
        self,
        ctx: AppContext,
        on_settings_saved: Callable[[], None],
        *,
        on_library_changed: Optional[Callable[[], None]] = None,
        file_opener: Optional[Callable[[Path], None]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.on_settings_saved = on_settings_saved
        self.on_library_changed = on_library_changed
        self.file_opener = file_opener
        self._separate_data_directory = False
        self._build_ui()
        self.load_from_settings()
        self.refresh_advanced_tools()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)

        head = QHBoxLayout()
        t_box = QVBoxLayout()
        t_box.setSpacing(2)
        title = QLabel("系统设置")
        title.setObjectName("PageTitle")
        sub = QLabel("管理数据根目录、图库数据备份与本机环境自检，或进入「高级工具」管理多图库与日志")
        sub.setObjectName("MutedText")
        t_box.addWidget(title)
        t_box.addWidget(sub)
        head.addLayout(t_box, 1)
        root.addLayout(head)

        self.settings_tabs = QTabWidget()

        # ================= Tab 0: 常规与环境设置 =================
        tab_general = QWidget()
        tg_root = QVBoxLayout(tab_general)
        tg_root.setContentsMargins(0, 6, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll_inner = QWidget()
        si_lay = QVBoxLayout(scroll_inner)
        si_lay.setContentsMargins(4, 4, 4, 4)
        si_lay.setSpacing(10)

        btn_bar = QHBoxLayout()
        self.settings_status_lbl = QLabel("")
        self.settings_status_lbl.setObjectName("MutedText")
        self.settings_status_lbl.setWordWrap(True)
        self.probe_btn = QPushButton("立即环境探测")
        self.probe_btn.setToolTip("检测本机 AutoCAD、Excel 与数据目录读写状态（只读探测，不修改配置）。")
        self.probe_btn.clicked.connect(self.run_probe)
        self.save_btn = QPushButton("保存配置")
        self.save_btn.setToolTip("保存数据根目录设置到本地配置文件。")
        self.save_btn.setObjectName("PrimaryButton")
        self.save_btn.clicked.connect(self.save_settings)
        btn_bar.addWidget(self.settings_status_lbl, 1)
        btn_bar.addWidget(self.probe_btn)
        btn_bar.addWidget(self.save_btn)
        si_lay.addLayout(btn_bar)

        form_card = QFrame()
        form_card.setObjectName("Card")
        form_lay = QFormLayout(form_card)
        form_lay.setContentsMargins(16, 12, 16, 12)
        form_lay.setSpacing(8)

        root_row = QHBoxLayout()
        self.data_root_edit = QLineEdit()
        browse_root = QPushButton("浏览...")
        browse_root.clicked.connect(self._browse_data_root)
        root_row.addWidget(self.data_root_edit, 1)
        root_row.addWidget(browse_root)
        form_lay.addRow("数据根目录:", root_row)

        official_row = QHBoxLayout()
        self.official_library_edit = QLineEdit()
        browse_official = QPushButton("浏览...")
        browse_official.clicked.connect(self._browse_official_library)
        official_row.addWidget(self.official_library_edit, 1)
        official_row.addWidget(browse_official)
        form_lay.addRow("正式入库目录:", official_row)

        si_lay.addWidget(form_card)

        # 图库数据备份上移至数据根目录下方，打开即完整可见
        backup_card = QFrame()
        backup_card.setObjectName("Card")
        b_lay = QVBoxLayout(backup_card)
        b_lay.setContentsMargins(16, 12, 16, 12)
        b_lay.setSpacing(8)
        b_title = QLabel("图库数据备份")
        b_title.setObjectName("SectionTitle")
        b_lay.addWidget(b_title)
        self.backup_status_lbl = QLabel("备份包含数据库、正式图纸、待审核、归档、关联历史文件和源总账。")
        self.backup_status_lbl.setObjectName("MutedText")
        self.backup_status_lbl.setWordWrap(True)
        b_lay.addWidget(self.backup_status_lbl)

        backup_bar = QHBoxLayout()
        backup_bar.setSpacing(10)
        self.backup_btn = QPushButton("创建图库完整备份…")
        self.backup_btn.setToolTip("创建当前图库的完整备份（含数据库与文件）；备份过程只读原库。")
        self.verify_backup_btn = QPushButton("校验备份…")
        self.verify_backup_btn.setToolTip("校验已有备份的完整性与哈希，只读操作，不恢复数据。")
        self.restore_backup_btn = QPushButton("恢复到新空目录…")
        self.restore_backup_btn.setToolTip("从备份恢复到新的空目录；不会覆盖当前图库，需先选择目标目录。")
        for button in (self.backup_btn, self.verify_backup_btn, self.restore_backup_btn):
            backup_bar.addWidget(button)
        backup_bar.addStretch(1)
        b_lay.addLayout(backup_bar)
        si_lay.addWidget(backup_card)

        self.backup_btn.clicked.connect(lambda: self._backup_action("create"))
        self.verify_backup_btn.clicked.connect(lambda: self._backup_action("verify"))
        self.restore_backup_btn.clicked.connect(lambda: self._backup_action("restore"))

        probe_card = QFrame()
        probe_card.setObjectName("Card")
        p_lay = QVBoxLayout(probe_card)
        p_lay.setContentsMargins(16, 12, 16, 12)
        p_lay.setSpacing(6)
        p_title = QLabel("本机运行环境自检")
        p_title.setObjectName("SectionTitle")
        p_lay.addWidget(p_title)
        self.probe_output = QTextEdit()
        self.probe_output.setReadOnly(True)
        self.probe_output.setMinimumHeight(110)
        p_lay.addWidget(self.probe_output)
        si_lay.addWidget(probe_card, 1)

        scroll.setWidget(scroll_inner)
        tg_root.addWidget(scroll)
        self.settings_tabs.addTab(tab_general, "常规与环境设置")

        # ================= Tab 1: 高级工具 =================
        tab_adv = QWidget()
        ta_lay = QVBoxLayout(tab_adv)
        ta_lay.setContentsMargins(4, 8, 4, 4)

        self.advanced_tabs = QTabWidget()

        # Subtab 0: 多图库管理与切换
        lib_tab = QWidget()
        lt_lay = QVBoxLayout(lib_tab)
        lt_lay.setContentsMargins(8, 10, 8, 8)
        lt_lay.setSpacing(10)

        create_card = QFrame()
        create_card.setObjectName("Card")
        c_lay = QVBoxLayout(create_card)
        c_lay.setContentsMargins(14, 12, 14, 12)
        c_title = QLabel("新建工作图库")
        c_title.setObjectName("SectionTitle")
        c_lay.addWidget(c_title)

        form_row = QHBoxLayout()
        self.code_edit = QLineEdit()
        self.code_edit.setPlaceholderText("图库编码 (如 GX-BATT-02)")
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("图库名称 (如 电池结构二期图库)")
        self.path_edit = QLineEdit(str(self.ctx.settings.app.data_root or self.ctx.project_root))
        self.path_edit.setPlaceholderText("图库本地路径")
        browse_lib_btn = QPushButton("选择目录")
        browse_lib_btn.clicked.connect(self._browse_lib_dir)
        self.create_lib_btn = QPushButton("创建图库")
        self.create_lib_btn.setToolTip("按填写的目录创建新图库；目录必须为空或不存在，避免覆盖既有文件。")
        self.create_lib_btn.setObjectName("PrimaryButton")
        self.create_lib_btn.clicked.connect(self._create_library)

        form_row.addWidget(self.code_edit, 1)
        form_row.addWidget(self.name_edit, 2)
        form_row.addWidget(self.path_edit, 2)
        form_row.addWidget(browse_lib_btn)
        form_row.addWidget(self.create_lib_btn)
        c_lay.addLayout(form_row)

        self.lib_msg_lbl = QLabel("")
        self.lib_msg_lbl.setObjectName("MutedText")
        c_lay.addWidget(self.lib_msg_lbl)
        lt_lay.addWidget(create_card)

        list_card = QFrame()
        list_card.setObjectName("Card")
        l_lay = QVBoxLayout(list_card)
        l_lay.setContentsMargins(14, 12, 14, 12)
        l_head = QHBoxLayout()
        l_title = QLabel("已注册图库列表")
        l_title.setObjectName("SectionTitle")
        self.switch_lib_btn = QPushButton("切换为当前激活图库")
        self.switch_lib_btn.setToolTip("把所选图库切换为当前激活图库；只改激活状态，不移动任何文件。")
        self.switch_lib_btn.clicked.connect(self._activate_selected_library)
        l_head.addWidget(l_title)
        l_head.addStretch()
        l_head.addWidget(self.switch_lib_btn)
        l_lay.addLayout(l_head)

        self.libs_table = QTableWidget(0, 6)
        self.libs_table.setHorizontalHeaderLabels(
            ["ID", "图库编码", "图库名称", "根目录路径", "状态", "创建时间"]
        )
        self.libs_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.libs_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.libs_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.libs_table.verticalHeader().setVisible(False)
        l_lay.addWidget(self.libs_table, 1)
        lt_lay.addWidget(list_card, 1)

        self.advanced_tabs.addTab(lib_tab, "多图库管理与切换")

        # Subtab 1: 后台任务监控（保留实例与属性兼容主窗口及回归测试，默认不在界面展示）
        self.tasks_page = TasksPage(self.ctx)
        self._tasks_tab_idx = self.advanced_tabs.addTab(self.tasks_page, "后台任务监控")

        # Subtab 2: 专业能力与基准治理（保留实例与属性兼容主窗口及回归测试，默认不在界面展示）
        self.governance_page = GovernancePage(self.ctx)
        self._governance_tab_idx = self.advanced_tabs.addTab(self.governance_page, "专业能力与基准治理")

        # Subtab 3: 整理输出目录查看
        org_tab = QWidget()
        ot_lay = QVBoxLayout(org_tab)
        ot_lay.setContentsMargins(12, 14, 12, 14)
        ot_lay.setSpacing(10)
        org_card = QFrame()
        org_card.setObjectName("Card")
        oc_lay = QVBoxLayout(org_card)
        oc_lay.setContentsMargins(16, 14, 16, 14)
        oc_lay.setSpacing(8)
        oc_title = QLabel("按图号整理输出目录")
        oc_title.setObjectName("SectionTitle")
        self.org_root_lbl = QLabel(f"当前整理归档路径：{(self.ctx.sandbox_dir / '整理输出').resolve()}")
        self.org_root_lbl.setWordWrap(True)
        org_desc = QLabel(
            "按图号整理后的图纸会保存在该目录的子文件夹中（已确认图纸按 <图号> 归档，未确认图号图纸放入「待核对」文件夹；绝不覆盖原始文件）。"
        )
        org_desc.setObjectName("MutedText")
        org_desc.setWordWrap(True)
        org_btn_row = QHBoxLayout()
        self.open_org_folder_btn = QPushButton("打开整理副本目录")
        self.open_org_folder_btn.setObjectName("PrimaryButton")
        self.open_org_folder_btn.clicked.connect(self.open_organize_directory)
        self.open_org_folder_btn.setToolTip("仅打开已有目录，不创建目录、不整理或修改文件")
        self.org_feedback_lbl = QLabel("")
        self.org_feedback_lbl.setObjectName("MutedText")
        org_btn_row.addWidget(self.open_org_folder_btn)
        org_btn_row.addWidget(self.org_feedback_lbl, 1)

        oc_lay.addWidget(oc_title)
        oc_lay.addWidget(self.org_root_lbl)
        oc_lay.addWidget(org_desc)
        oc_lay.addLayout(org_btn_row)
        ot_lay.addWidget(org_card)
        ot_lay.addStretch(1)
        self.advanced_tabs.addTab(org_tab, "整理副本目录")

        # Subtab 4: 运行日志
        self.log_panel = LogPanel(self.ctx)
        self.advanced_tabs.addTab(self.log_panel, "运行日志")

        self.advanced_tabs.setTabVisible(self._tasks_tab_idx, False)
        self.advanced_tabs.setTabVisible(self._governance_tab_idx, False)

        ta_lay.addWidget(self.advanced_tabs)
        self.settings_tabs.addTab(tab_adv, "高级工具")
        root.addWidget(self.settings_tabs, 1)

        self.support_contact_lbl = QLabel("有问题联系 超超 QQ 1513239404")
        self.support_contact_lbl.setObjectName("MutedText")
        self.support_contact_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(self.support_contact_lbl)

    # ------------------------------------------------------------------
    # 常规设置与环境探测
    # ------------------------------------------------------------------

    def _browse_data_root(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择数据根目录", self.data_root_edit.text())
        if d:
            self.data_root_edit.setText(d)

    def _browse_official_library(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择正式入库目录", self.official_library_edit.text())
        if d:
            self.official_library_edit.setText(d)

    def load_from_settings(self) -> None:
        s = self.ctx.settings
        self.data_root_edit.setText(str(self.ctx.config_manager.data_root) if self.ctx.config_manager.explicit_data_root
                                   else s.app.data_root or str(self.ctx.config_manager.data_root))
        self.official_library_edit.setText(str(self.ctx.official_library_dir))
        self._separate_data_directory = bool(
            s.app.separate_data_directory or self.ctx.config_manager.explicit_data_root
        )
        self.run_probe()

    def save_settings(self) -> None:
        s = self.ctx.settings
        raw_root = self.data_root_edit.text().strip()
        if not raw_root:
            self.settings_status_lbl.setText("请选择数据根目录，配置未保存。")
            return
        resolved_root = Path(raw_root).expanduser().resolve()
        separate = self._separate_data_directory or (resolved_root != self.ctx.project_root.resolve())
        if separate and resolved_root.parent == resolved_root:
            self.settings_status_lbl.setText("不能将磁盘根目录作为图库数据目录。")
            return
        selected_root = resolved_root if separate else self.ctx.project_root
        if selected_root != self.ctx.config_manager.data_root:
            with self.ctx.db.connect() as conn:
                used = conn.execute(
                    "SELECT (SELECT COUNT(*) FROM drawings)+(SELECT COUNT(*) FROM ledger_imports)"
                ).fetchone()[0]
            if used or self.ctx.config_manager.explicit_data_root:
                self.settings_status_lbl.setText(
                    "当前图库已有数据或由启动环境指定目录，不能直接切换；请单独迁移或从隔离恢复目录启动。配置未保存。"
                )
                return
        # 更新正式入库目录（即使已有数据也允许立即切换正式库输出目录）
        raw_official = self.official_library_edit.text().strip()
        if raw_official:
            resolved_official = Path(raw_official).expanduser().resolve()
            if resolved_official != self.ctx.official_library_dir:
                try:
                    resolved_official.mkdir(parents=True, exist_ok=True)
                    self.ctx.official_library_dir = resolved_official
                    s.paths.official_library = str(resolved_official)
                except Exception as exc:
                    self.settings_status_lbl.setText(f"正式入库目录无效或受限：{friendly_exception(exc)}，配置未保存。")
                    return

        # 仅更新数据根目录；其余未展示字段（AutoCAD / Excel / AI 等）保持原配置不变
        s.app.separate_data_directory = separate
        s.app.data_root = raw_root
        s.app.first_run_completed = True

        if self.ctx.is_isolated_db:
            from core.config import get_project_root

            repo_local = (get_project_root() / "config" / "local_settings.yaml").resolve()
            if self.ctx.config_manager.local_config_path.resolve() == repo_local:
                self.settings_status_lbl.setText("安全拦截：隔离模式下禁止将配置写入仓库主配置文件。")
                return

        saved_path = self.ctx.config_manager.save_local(s)
        self.ctx.db.set_state("data_root", s.app.data_root)
        self.ctx.reload_ai_provider()
        from apps.desktop.html_catalog_sync import schedule_html_catalog_publish
        schedule_html_catalog_publish(self.ctx)
        self.run_probe()
        self.on_settings_saved()
        self.settings_status_lbl.setText(f"✔ 配置已保存至：{saved_path}；正式入库目录已立即生效。")
        self.settings_status_lbl.setStyleSheet("color: #15803D; font-weight: 600;")

    def _backup_action(self,kind):
        from core.library_backup import LibraryBackupService
        from apps.desktop.views.workers import FunctionWorker
        if getattr(self,'_backup_worker',None) is not None:return
        source=QFileDialog.getExistingDirectory(self,'选择独立备份目录（建议另一块磁盘）' if kind=='create' else '选择包含 manifest.json 的备份目录')
        if not source:return
        destination=QFileDialog.getExistingDirectory(self,'选择用于恢复的新空目录') if kind=='restore' else None
        if kind=='restore' and not destination:return
        service=LibraryBackupService(self.ctx.db,official=self.ctx.official_library_dir,pending=self.ctx.pending_review_dir,
            sandbox=self.ctx.sandbox_dir,logs=self.ctx.logs_dir,guard=self.ctx.safety_guard)
        def operation(progress):
            if kind=='create':
                if hasattr(self.ctx, 'path_policy'):
                    from core.path_policy import AccessMode, PathScope

                    self.ctx.path_policy.authorize(source, scope=PathScope.BACKUP, access=AccessMode.WRITE)
                return service.create(source,progress)
            if kind=='restore':
                self.ctx.safety_guard.assert_writable(destination,operation='restore_backup')
                if hasattr(self.ctx, 'path_policy'):
                    from core.path_policy import AccessMode, PathScope

                    self.ctx.path_policy.authorize(destination, scope=PathScope.RESTORE, access=AccessMode.WRITE)
                extra_protected = list(self.ctx.runtime.config.denied_roots) if hasattr(self.ctx, 'runtime') else []
                return service.restore_to(source,destination,progress,protected_roots=[self.ctx.sandbox_dir,
                    self.ctx.official_library_dir,self.ctx.pending_review_dir,self.ctx.db.db_path.parent, *extra_protected])
            manifest=service.verify(source,progress)
            return {'verified_backup':source,'files':len(manifest['files'])}
        worker=FunctionWorker(operation,self);self._backup_worker=worker;box={}
        for button in (self.backup_btn,self.verify_backup_btn,self.restore_backup_btn):button.setEnabled(False)
        worker.progressed.connect(self.backup_status_lbl.setText)
        worker.completed.connect(lambda result:box.update(result=result))
        worker.failed.connect(lambda error:box.update(error=error))
        def finished():
            self._backup_worker=None;worker.deleteLater()
            for button in (self.backup_btn,self.verify_backup_btn,self.restore_backup_btn):button.setEnabled(True)
            if 'error' in box:
                self.backup_status_lbl.setText('备份操作未完成：' + friendly_error(str(box['error'])))
                self.ctx.emit_event('BACKUP_FAILED',box['error'],level='WARNING')
            else:
                result=box.get('result',{})
                self.backup_status_lbl.setText('操作完成：'+str(result.get('backup_dir') or result.get('restored_dir') or source)+
                    ('；当前图库未切换，请按恢复目录中的说明单独启用。' if kind=='restore' else ''))
                self.ctx.emit_event('BACKUP_FINISHED',{'create':'图库备份完成','verify':'备份校验完成','restore':'隔离恢复完成'}[kind],extra={'operation':kind,**result})
        worker.finished.connect(finished);worker.start()

    def wait_for_backup(self,timeout_ms=30000):
        worker=getattr(self,'_backup_worker',None)
        return worker is None or not worker.isRunning() or worker.wait(timeout_ms)

    def run_probe(self) -> None:
        report = collect_environment_report(self.ctx.settings)
        root_text = (self.data_root_edit.text().strip() or str(self.ctx.config_manager.data_root))
        root_path = Path(root_text).expanduser()
        root_rw = root_path.is_dir() and os.access(root_path, os.R_OK | os.W_OK)
        self.probe_output.setPlainText(
            "\n".join(format_probe_lines(report, root_path, root_rw))
        )

    # ------------------------------------------------------------------
    # 高级工具：多图库 / 任务监控 / 治理 / 整理目录
    # ------------------------------------------------------------------

    def _browse_lib_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择图库目录", self.path_edit.text())
        if d:
            self.path_edit.setText(d)

    def _create_library(self) -> None:
        code = self.code_edit.text().strip()
        name = self.name_edit.text().strip()
        root_path = self.path_edit.text().strip()
        if not code or not name or not root_path:
            self.lib_msg_lbl.setText("⚠ 请填写图库编码、图库名称和目录路径。")
            return
        try:
            new_id = self.ctx.db.create_library(code=code, name=name, root_path=root_path)
            self.ctx.active_library_id = new_id
            self.code_edit.clear()
            self.name_edit.clear()
            self.lib_msg_lbl.setText(f"✔ 已创建并切换至新图库：{name} ({code})")
            self.refresh_libraries()
            if self.on_library_changed:
                self.on_library_changed()
        except Exception as exc:
            self.lib_msg_lbl.setText(f"✖ 创建图库失败：{friendly_exception(exc)}")

    def _activate_selected_library(self) -> None:
        row = self.libs_table.currentRow()
        if row < 0:
            return
        lib_id = int(self.libs_table.item(row, 0).text())
        self.ctx.active_library_id = lib_id
        self.refresh_libraries()
        if self.on_library_changed:
            self.on_library_changed()

    def refresh_libraries(self) -> None:
        libs = self.ctx.db.list_libraries()
        self.libs_table.setRowCount(len(libs))
        for r, lib in enumerate(libs):
            is_active = lib["id"] == self.ctx.active_library_id
            status_text = "当前激活" if is_active else friendly_status(str(lib["status"]))
            self.libs_table.setItem(r, 0, QTableWidgetItem(str(lib["id"])))
            self.libs_table.setItem(r, 1, QTableWidgetItem(lib["code"]))
            self.libs_table.setItem(r, 2, QTableWidgetItem(lib["name"]))
            self.libs_table.setItem(r, 3, QTableWidgetItem(lib["root_path"]))
            self.libs_table.setItem(r, 4, QTableWidgetItem(status_text))
            self.libs_table.setItem(r, 5, QTableWidgetItem(lib["created_at"][:19]))

    def open_organize_directory(self) -> tuple[bool, str]:
        out_dir = (self.ctx.sandbox_dir / "整理输出").resolve()
        self.ctx.safety_guard.assert_writable(out_dir, operation="open_organize_directory")
        ok, msg = open_or_locate_local_file(
            out_dir,
            locate_in_explorer=False,
            file_opener=self.file_opener,
        )
        self.org_feedback_lbl.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def switch_to_advanced_tool(self, tool_key: str) -> None:
        self.settings_tabs.setCurrentIndex(1)
        idx_map = {
            "libraries": 0,
            "tasks": 1,
            "governance": 2,
            "organize": 3,
            "logs": 4,
        }
        if tool_key in idx_map:
            self.advanced_tabs.setCurrentIndex(idx_map[tool_key])
        self.refresh_advanced_tools()

    def refresh_advanced_tools(self) -> None:
        self.refresh_libraries()
        self.tasks_page.refresh()
        self.governance_page.refresh()
        self.org_root_lbl.setText(f"当前整理归档路径：{(self.ctx.sandbox_dir / '整理输出').resolve()}")
        self.log_panel.refresh()

    def refresh(self) -> None:
        self.refresh_advanced_tools()
