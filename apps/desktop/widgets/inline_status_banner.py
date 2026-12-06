"""状态横幅：保留三段式结构、自动换行，超长内容才进详情。"""
from __future__ import annotations

import html
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QSizePolicy, QToolButton, QVBoxLayout,
)

_TAG_RE = re.compile(r"<[^>]+>")
_PART_SPLIT_RE = re.compile(r"<br\s*/?>|\n", re.IGNORECASE)
_MAX_PART_CHARS = 110


class InlineStatusBanner(QFrame):
    """对外兼容 QLabel 的 text/setText/setVisible 接口。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        super().setObjectName("InlineAlertWarn")
        self._full_text = ""
        self._plain_text = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        row = QFrame(self)
        row.setObjectName("InlineAlertRow")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(8, 6, 8, 6)
        row_layout.setSpacing(8)

        self._label = QLabel(row)
        self._label.setObjectName("InlineAlertWarn")
        self._label.setTextFormat(Qt.PlainText)
        self._label.setWordWrap(True)
        self._label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        row_layout.addWidget(self._label, 1)

        self._details_btn = QToolButton(row)
        self._details_btn.setText("详情")
        self._details_btn.setCheckable(True)
        self._details_btn.setVisible(False)
        row_layout.addWidget(self._details_btn)

        outer.addWidget(row)

        self._detail_view = QPlainTextEdit(self)
        self._detail_view.setObjectName("InlineAlertDetail")
        self._detail_view.setReadOnly(True)
        self._detail_view.setMaximumHeight(140)
        self._detail_view.setVisible(False)
        outer.addWidget(self._detail_view)

        self._details_btn.toggled.connect(self._detail_view.setVisible)

    def setLevel(self, level: str) -> None:
        name = {
            "error": "InlineAlertError",
            "success": "InlineAlertSuccess",
            "warn": "InlineAlertWarn",
        }.get(str(level), "InlineAlertWarn")
        self._label.setObjectName(name)
        style = self._label.style()
        style.unpolish(self._label)
        style.polish(self._label)

    def setObjectName(self, name: str) -> None:
        # 兼容旧代码直接给横幅设置 QSS objectName。
        self._label.setObjectName(name)
        super().setObjectName(name)

    def setWordWrap(self, enabled: bool) -> None:
        # 状态横幅必须换行，否则窄面板下三段式提示会被裁掉。
        self._label.setWordWrap(True)

    def setText(self, text: str) -> None:
        self._full_text = str(text or "")
        raw_parts = _PART_SPLIT_RE.split(self._full_text)
        parts = []
        for part in raw_parts:
            clean = html.unescape(_TAG_RE.sub("", part)).strip()
            if clean:
                parts.append(clean)
        self._plain_text = "\n".join(parts)

        shown = []
        truncated = False
        for part in parts[:3]:
            if len(part) > _MAX_PART_CHARS:
                shown.append(part[:_MAX_PART_CHARS - 1] + "…")
                truncated = True
            else:
                shown.append(part)
        if len(parts) > 3:
            truncated = True
        summary = "\n".join(shown)
        self._label.setText(summary)
        self._label.setToolTip(self._plain_text)

        has_more = bool(self._full_text) and (truncated or len(parts) > 3)
        self._details_btn.setVisible(has_more)
        if not has_more:
            self._details_btn.setChecked(False)
        self._detail_view.setPlainText(self._plain_text)

    def text(self) -> str:
        return self._plain_text
