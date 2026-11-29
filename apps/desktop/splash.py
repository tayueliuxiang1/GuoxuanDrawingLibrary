"""启动画面与品牌资源（应用图标）定位。

设计原则：
- **资源缺失绝不阻断启动**：任何异常都退化为"没有启动画面/没有自定义图标"，
  主流程照常进行，绝不让一个 png 缺失变成启动失败。
- 路径按源码相对结构解析（`assets/` 与 `splash.py` 同级），冻结版下
  `__file__` 指向 `<_MEIPASS>/apps/desktop/splash.py`，因此只要 spec 把
  `apps/desktop/assets` 打到 `apps/desktop/assets`，源码态与安装态都能命中。
- 启动画面只在"确实存在 splash.png"时显示；开发机删掉该文件即完全退回
  原来的直开主界面行为，便于排查"是不是启动画面导致的问题"。
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

ASSET_DIR = Path(__file__).resolve().parent / "assets"
APP_ICON_PATH = ASSET_DIR / "app.ico"
SPLASH_IMAGE_PATH = ASSET_DIR / "splash.png"

# 进度文字颜色：与 app.ico/splash.png 配套的页脚（深海军蓝 #0B1B2B）对比度足够。
# 如果以后把 splash.png 换成浅色底图，这里要同步改成深色文字。
PROGRESS_TEXT_COLOR = "#F2F7FB"


def apply_window_icon(app: object) -> bool:
    """给应用设置窗口/任务栏图标；没有图标资源时静默跳过。

    返回是否成功设置（仅用于日志与测试，调用方可忽略）。
    """
    try:
        if not APP_ICON_PATH.is_file():
            return False
        from PySide6.QtGui import QIcon

        icon = QIcon(str(APP_ICON_PATH))
        if icon.isNull():
            return False
        app.setWindowIcon(icon)  # type: ignore[attr-defined]
        return True
    except Exception:
        return False


class StartupSplash:
    """启动画面的薄封装：更新文字时顺手泵一次事件循环。

    初始化是同步阻塞的，不泵事件循环的话窗口会变成"未响应"白块，
    比没有启动画面更糟；因此每次 message() 都调用 processEvents。
    """

    def __init__(self, splash: object, app: object) -> None:
        self._splash = splash
        self._app = app
        self._finished = False

    def message(self, text: str) -> None:
        if self._finished or not text:
            return
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtGui import QColor

            self._splash.showMessage(  # type: ignore[attr-defined]
                text,
                int(Qt.AlignBottom) | int(Qt.AlignHCenter),
                QColor(PROGRESS_TEXT_COLOR),
            )
            self._app.processEvents()  # type: ignore[attr-defined]
        except Exception:
            pass

    def finish(self, window: object) -> None:
        """主窗口准备好后交棒：finish 会等窗口真正显示再撤掉启动画面。"""
        if self._finished:
            return
        self._finished = True
        try:
            self._splash.finish(window)  # type: ignore[attr-defined]
            self._app.processEvents()  # type: ignore[attr-defined]
        except Exception:
            try:
                self._splash.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    def hide(self) -> None:
        """临时隐藏（不结束）。

        首次启动的「选择数据根目录」是模态对话框，必须让启动画面先让位，
        否则会盖在对话框上面，用户看到的顺序是反的。
        """
        try:
            self._splash.hide()  # type: ignore[attr-defined]
            self._app.processEvents()  # type: ignore[attr-defined]
        except Exception:
            pass


def show_startup_splash(app: object) -> Optional[StartupSplash]:
    """按需显示启动画面；任何条件下失败都返回 None，不抛异常。"""
    try:
        if not SPLASH_IMAGE_PATH.is_file():
            return None
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QSplashScreen

        pixmap = QPixmap(str(SPLASH_IMAGE_PATH))
        if pixmap.isNull():
            return None

        # 注意：不能写 int(Qt.WindowStaysOnTopHint) | int(...)，PySide6 的
        # QSplashScreen 只接受 Qt.WindowFlags，传 int 会直接 TypeError。
        # 也**不要**加 WindowStaysOnTopHint：首次启动的模态向导会被它盖住，
        # 用户看到的顺序变成"先启动画面、后选目录"，与真实流程相反。
        splash = QSplashScreen(pixmap, Qt.FramelessWindowHint)
        # 不可交互，避免用户在初始化期间点击出奇怪状态
        splash.setEnabled(False)
        # 启动画面显示早于 create_application 里的字体设置，默认字体在部分环境下
        # 没有中文字形，进度文字会渲染成"□□□"。这里显式指定中文字体。
        try:
            from PySide6.QtGui import QFont

            splash.setFont(QFont("Microsoft YaHei", 11))
        except Exception:
            pass
        splash.show()
        app.processEvents()  # type: ignore[attr-defined]
        return StartupSplash(splash, app)
    except Exception:
        return None


def make_progress_reporter(
    splash: Optional[StartupSplash],
) -> Callable[[str], None]:
    """生成可安全忽略的进度回调，供 create_application 内部各阶段调用。"""

    def _report(text: str) -> None:
        if splash is not None:
            splash.message(text)

    return _report
