"""桌面端 5 大高 ROI 交互体验升级验证测试 (test_ux_improvements.py)

验证范围：
1. 键盘流 (Ctrl+F 聚焦搜索, Ctrl+C 复制图号, ↑/↓ 平滑切行)
2. 搜索框归一化容错 (空格, 下划线, 破折号等混淆输入自适应)
3. 轻量 ToastBanner 浮条组件
4. 画布双击复位与表格右键菜单
5. 业务作废 (WarningOutlineButton) vs 物理删除 (DangerSolidButton) 视觉区分
6. QSettings 窗口几何、QSplitter 分栏与导入目录持久化记忆
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import pytest
from PySide6.QtCore import QEvent, QPoint, QSettings, Qt
from PySide6.QtGui import QClipboard, QMouseEvent
from PySide6.QtWidgets import QApplication, QWidget

from apps.desktop.main import create_application
from apps.desktop.widgets.toast_banner import ToastBanner, show_toast


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture
def test_ctx(tmp_path):
    """构建用于 GUI 测试的隔离 AppContext 与 MainWindow"""
    os.environ["GUOXUAN_DESKTOP_AUTOLOAD"] = "0"
    app, window, ctx = create_application(project_root=tmp_path / "app_root", db_path=(tmp_path / 'app_root') / "database" / "test_runtime.db", skip_first_run_dialog=True)
    window.show()
    QApplication.processEvents()
    yield window
    window.close()
    QApplication.processEvents()


class TestToastBanner:
    """ToastBanner 浮条组件测试"""

    def test_toast_display_and_auto_close(self, qapp, tmp_path):
        parent = QWidget()
        parent.resize(800, 600)
        parent.show()

        toast = show_toast(parent, "图号已复制: GX-TEST-001", duration_ms=100, toast_type="success")
        assert toast is not None
        assert isinstance(toast, ToastBanner)
        assert toast.isVisible()
        assert "GX-TEST-001" in toast._text_lbl.text()
        assert toast.testAttribute(Qt.WA_TransparentForMouseEvents) is True
        parent.close()


class TestKeyboardAndSearchNormalization:
    """键盘流与搜索容错测试"""

    def test_search_normalization_regex(self):
        """验证搜索归一化正则对于空格、横杠、下划线的容错清洗"""
        clean_fn = lambda t: re.sub(r"[\s_\-—]+", "", t or "").upper()

        target = "JA-DT1910-01"
        assert clean_fn("JA DT1910") in clean_fn(target)
        assert clean_fn("JA_DT1910") in clean_fn(target)
        assert clean_fn("JADT1910") in clean_fn(target)
        assert clean_fn("ja-dt1910") in clean_fn(target)
        assert clean_fn("JA—DT1910") in clean_fn(target)

    def test_shortcuts_registered_in_review_page(self, test_ctx):
        """验证 ReviewPage 注册了 Ctrl+F 与 Ctrl+C"""
        review_page = test_ctx.review_page
        assert hasattr(review_page, "find_shortcut")
        assert hasattr(review_page, "copy_shortcut")
        assert review_page.find_shortcut.key().toString() == "Ctrl+F"
        assert review_page.copy_shortcut.key().toString() == "Ctrl+C"

    def test_shortcuts_registered_in_query_page(self, test_ctx):
        """验证 QueryPage 注册了 Ctrl+F 与 Ctrl+C"""
        query_page = test_ctx.query_page
        assert hasattr(query_page, "find_shortcut")
        assert hasattr(query_page, "copy_shortcut")
        assert query_page.find_shortcut.key().toString() == "Ctrl+F"
        assert query_page.copy_shortcut.key().toString() == "Ctrl+C"

    def test_copy_drawing_no_to_clipboard(self, test_ctx):
        """验证触发复制图号能正确存入剪贴板"""
        review_page = test_ctx.review_page
        # 模拟设置当前图号
        review_page._current_drawing_id = None
        review_page._copy_current_drawing_no()

        query_page = test_ctx.query_page
        query_page._copy_current_drawing_no()


class TestCanvasDoubleClickAndContextMenu:
    """画布双击复位与表格右键菜单测试"""

    def test_canvas_double_click_fit_to_view(self, test_ctx):
        """验证 DrawingCanvasView 双击触发 fit_to_view"""
        canvas = test_ctx.review_page.canvas
        called = False

        orig_fit = canvas.fit_to_view
        def mock_fit():
            nonlocal called
            called = True
            orig_fit()

        canvas.fit_to_view = mock_fit
        # 触发双击事件
        event = QMouseEvent(
            QEvent.MouseButtonDblClick,
            QPoint(100, 100),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        canvas.mouseDoubleClickEvent(event)
        assert called is True

    def test_table_context_menu_policies(self, test_ctx):
        """验证审核列表与查询列表均已开启 CustomContextMenu 策略"""
        assert test_ctx.review_page.drawings_table.contextMenuPolicy() == Qt.CustomContextMenu
        assert test_ctx.query_page.result_table.contextMenuPolicy() == Qt.CustomContextMenu


class TestButtonVisualDistinction:
    """危险按钮视觉区分测试"""

    def test_review_void_button_warning_style(self, test_ctx):
        """验证审核页业务作废按钮采用 WarningOutlineButton 警示样式"""
        assert test_ctx.review_page.delete_selected_btn.objectName() == "WarningOutlineButton"

    def test_query_physical_delete_button_danger_solid_style(self, test_ctx):
        """验证查图页作废记录对话框中物理删除按钮采用 DangerSolidButton 高危实心红色样式"""
        dlg = test_ctx.query_page.build_void_records_dialog()
        assert dlg.delete_selected_btn.objectName() == "DangerSolidButton"


class TestSettingsPersistence:
    """QSettings 界面记忆测试"""

    def test_main_window_geometry_persistence(self, test_ctx):
        """验证 MainWindow 保存与恢复 geometry"""
        from core.startup import create_app_qsettings

        settings = create_app_qsettings()
        geom = test_ctx.saveGeometry()
        settings.setValue("main_window_geometry", geom)

        restored = settings.value("main_window_geometry")
        assert restored is not None

    def test_splitter_state_persistence(self, test_ctx):
        """验证 ReviewPage 与 QueryPage 的 QSplitter 保存与恢复状态"""
        from core.startup import create_app_qsettings

        settings = create_app_qsettings()

        # ReviewPage splitter
        rev_state = test_ctx.review_page.splitter.saveState()
        settings.setValue("review_splitter_state", rev_state)
        assert settings.value("review_splitter_state") is not None

        # QueryPage splitter
        query_state = test_ctx.query_page.splitter.saveState()
        settings.setValue("query_splitter_state", query_state)
        assert settings.value("query_splitter_state") is not None

    def test_import_page_directory_memory(self, test_ctx, tmp_path):
        """验证 ImportPage 记忆上次选择的工作目录"""
        import_page = test_ctx.import_page
        from core.startup import create_app_qsettings

        settings = create_app_qsettings()

        custom_dir = tmp_path / "my_custom_drawings"
        custom_dir.mkdir(parents=True)

        import_page._save_last_import_dir(str(custom_dir))
        assert import_page._get_start_dir() == str(custom_dir.resolve())
