"""轻量非阻断 Toast 浮条组件 (apps/desktop/widgets/toast_banner.py)

特点：
1. 贴合国轩图库现代浅色专业 QSS 风格，悬浮于窗口顶部中央。
2. 2 秒后自动渐隐或关闭，完全不抢焦点，绝不阻断用户连续操作心流。
3. 提供全局便捷调用函数 show_toast(parent, message, duration_ms, toast_type)。
"""

from __future__ import annotations

from typing import Optional
from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QRect, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QWidget,
)


class ToastBanner(QFrame):
    """轻量悬浮提示条"""

    STYLE_MAP = {
        "success": {
            "bg": "rgba(22, 101, 52, 0.92)",  # 沉稳深绿
            "border": "#15803D",
            "text": "#FFFFFF",
            "icon": "✓",
        },
        "info": {
            "bg": "rgba(30, 41, 59, 0.92)",  # 沉稳深蓝灰
            "border": "#475569",
            "text": "#FFFFFF",
            "icon": "ℹ",
        },
        "warning": {
            "bg": "rgba(180, 83, 9, 0.92)",  # 琥珀深橙
            "border": "#D97706",
            "text": "#FFFFFF",
            "icon": "⚠",
        },
    }

    def __init__(
        self,
        parent: QWidget,
        message: str,
        duration_ms: int = 2000,
        toast_type: str = "success",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ToastBanner")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)  # 鼠标穿透，不阻断点击

        cfg = self.STYLE_MAP.get(toast_type, self.STYLE_MAP["success"])

        self.setStyleSheet(
            f"""
            QFrame#ToastBanner {{
                background-color: {cfg['bg']};
                border: 1px solid {cfg['border']};
                border-radius: 6px;
                padding: 6px 14px;
            }}
            QLabel {{
                color: {cfg['text']};
                font-family: "Microsoft YaHei UI", sans-serif;
                font-size: 13px;
                font-weight: 500;
                background: transparent;
            }}
            """
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 12, 6)
        layout.setSpacing(8)

        self._icon_lbl = QLabel(cfg["icon"], self)
        self._icon_lbl.setStyleSheet("font-weight: bold; font-size: 14px;")
        layout.addWidget(self._icon_lbl)

        self._text_lbl = QLabel(message, self)
        layout.addWidget(self._text_lbl)

        self.adjustSize()

        # 透明度特效
        self._opacity_effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._opacity_effect)
        self._opacity_effect.setOpacity(1.0)

        # 居中定位
        self._reposition()

        # 自动淡出动画
        self._anim = QPropertyAnimation(self._opacity_effect, b"opacity", self)
        self._anim.setDuration(350)
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.finished.connect(self.deleteLater)

        # 定时器触发淡出
        QTimer.singleShot(duration_ms, self._start_fade_out)

    def _start_fade_out(self) -> None:
        try:
            self._anim.start()
        except Exception:
            self.deleteLater()

    def _reposition(self) -> None:
        p = self.parentWidget()
        if not p:
            return
        w = max(self.sizeHint().width(), 160)
        h = max(self.sizeHint().height(), 34)
        x = (p.width() - w) // 2
        y = 36  # 距离父窗口顶部 36px
        self.setGeometry(QRect(x, y, w, h))


def show_toast(
    parent: Optional[QWidget],
    message: str,
    duration_ms: int = 2000,
    toast_type: str = "success",
) -> Optional[ToastBanner]:
    """全局浮条便捷呼出入口。

    :param parent: 宿主部件，若为 None 则尝试定位当前活跃窗口
    :param message: 提示消息
    :param duration_ms: 显示持续时长 (默认 2000ms)
    :param toast_type: 'success' | 'info' | 'warning'
    """
    if parent is None:
        parent = QApplication.activeWindow()
    if parent is None:
        return None

    # 若 parent 并非最顶层窗口，寻找顶层主窗口，保证悬浮居中展示
    host_window = parent.window() if hasattr(parent, "window") else parent
    toast = ToastBanner(
        parent=host_window,
        message=message,
        duration_ms=duration_ms,
        toast_type=toast_type,
    )
    toast.show()
    toast.raise_()
    return toast
