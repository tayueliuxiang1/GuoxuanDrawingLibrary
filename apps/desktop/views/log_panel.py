"""运行日志面板。

以“工作台运行流水”的形式展示结构化事件日志：
- 顶部：事件总数、错误、警告、最近更新时间；
- 左侧：事件流（最新在前，可按级别与关键字过滤）；
- 右侧：事件详情（原始事件类型、任务号、消息与附加数据）。

底层数据仍为 logs/gdl_events.jsonl，本面板只做只读展示，不改写日志。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import friendly_error, friendly_run_id

MAX_VISIBLE_EVENTS = 3000

_LEVEL_LABELS: Dict[str, str] = {
    "INFO": "信息",
    "DEBUG": "调试",
    "WARN": "警告",
    "WARNING": "警告",
    "ERROR": "错误",
    "CRITICAL": "严重",
}

_LEVEL_COLORS: Dict[str, QColor] = {
    "INFO": QColor("#2F6FEB"),
    "DEBUG": QColor("#6B7280"),
    "WARN": QColor("#B7791F"),
    "WARNING": QColor("#B7791F"),
    "ERROR": QColor("#C53030"),
    "CRITICAL": QColor("#9B2C2C"),
}

_EVENT_LABELS: Dict[str, str] = {
    "APP_START": "应用启动",
    "PERFORMANCE": "操作耗时",
    "DRAWINGS_VOIDED": "图纸作废",
    "IMPORT_STARTED": "导入开始",
    "IMPORT_FINISHED": "导入完成",
    "IMPORT_FAILED": "导入失败",
    "LEDGER_IMPORT_STARTED": "总账导入开始",
    "LEDGER_IMPORT_FINISHED": "总账导入完成",
    "LEDGER_IMPORT_FAILED": "总账导入失败",
    "LEDGER_CACHE_WRITE_FAILED": "总账缓存保存失败",
    "REVIEW_CONFIRMED": "审核确认",
    "ADMISSION_STARTED": "入库开始",
    "ADMISSION_FINISHED": "入库完成",
    "ADMISSION_BLOCKED": "入库阻断",
    "ADMISSION_REPLACED": "图纸版本替换",
    "ADMISSION_RESTORED": "图纸版本恢复",
    "BACKUP_FAILED": "备份或恢复未完成",
    "BACKUP_FINISHED": "备份或恢复完成",
}

_EXTRA_KEY_CN: Dict[str, str] = {
    "database_ms": "数据库耗时(毫秒)",
    "metadata_ms": "属性读取耗时(毫秒)",
    "image_ms": "预览加载耗时(毫秒)",
    "image_cache_hit": "命中预览缓存",
    "background_ms": "后台处理耗时(毫秒)",
    "ui_ms": "界面渲染耗时(毫秒)",
    "drawing_id": "图纸编号",
    "runtime_id": "运行实例",
    "runtime_mode": "运行模式",
    "db_path": "数据库位置",
    "sandbox_dir": "隔离工作目录",
    "logs_dir": "日志目录",
    "isolated_db": "隔离库模式",
}


class LogPanel(QWidget):
    """结构化运行日志只读面板。"""

    def __init__(self, ctx: AppContext, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._events: List[Dict[str, Any]] = []
        self._visible_events: List[Dict[str, Any]] = []
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        head = QHBoxLayout()
        t_box = QVBoxLayout()
        t_box.setSpacing(2)
        title = QLabel("运行日志")
        title.setObjectName("PageTitle")
        sub = QLabel("记录启动、导入、审核、入库等关键事件；底层日志保存在程序运行目录中")
        sub.setObjectName("MutedText")
        t_box.addWidget(title)
        t_box.addWidget(sub)
        head.addLayout(t_box, 1)
        refresh_btn = QPushButton("刷新日志")
        refresh_btn.clicked.connect(self.refresh)
        head.addWidget(refresh_btn)
        root.addLayout(head)

        stats_row = QHBoxLayout()
        stats_row.setSpacing(10)
        self.total_card, self.total_lbl = self._make_stat_card("事件总数", "0")
        self.error_card, self.error_lbl = self._make_stat_card("错误", "0")
        self.warn_card, self.warn_lbl = self._make_stat_card("警告", "0")
        self.recent_card, self.recent_lbl = self._make_stat_card("最近更新", "无")
        for card in (self.total_card, self.error_card, self.warn_card, self.recent_card):
            stats_row.addWidget(card, 1)
        root.addLayout(stats_row)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.level_combo = QComboBox()
        self.level_combo.addItems(["全部级别", "信息", "警告", "错误"])
        self.level_combo.currentTextChanged.connect(self._apply_filter)
        self.keyword_edit = QLineEdit()
        self.keyword_edit.setPlaceholderText("搜索事件类型、消息、任务号或附加数据")
        self.keyword_edit.textChanged.connect(self._apply_filter)
        filter_row.addWidget(QLabel("筛选"))
        filter_row.addWidget(self.level_combo)
        filter_row.addWidget(self.keyword_edit, 1)
        root.addLayout(filter_row)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)
        left_title = QLabel("事件流（最新在前）")
        left_title.setObjectName("SectionTitle")
        left_lay.addWidget(left_title)
        self.event_list = QListWidget()
        self.event_list.setAlternatingRowColors(True)
        self.event_list.currentRowChanged.connect(self._on_current_row_changed)
        left_lay.addWidget(self.event_list, 1)

        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(6)
        right_title = QLabel("事件详情")
        right_title.setObjectName("SectionTitle")
        right_lay.addWidget(right_title)
        self.detail_text = QTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setPlainText("请选择左侧事件查看详情。")
        right_lay.addWidget(self.detail_text, 1)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

    def _make_stat_card(self, title: str, initial: str) -> Tuple[QFrame, QLabel]:
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(4)
        caption = QLabel(title)
        caption.setObjectName("MutedText")
        value = QLabel(initial)
        value.setObjectName("SectionTitle")
        lay.addWidget(caption)
        lay.addWidget(value)
        return card, value

    def refresh(self) -> None:
        path = Path(self.ctx.logs_dir) / "gdl_events.jsonl"
        events: List[Dict[str, Any]] = []
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(record, dict):
                            events.append(record)
            except OSError:
                events = []

        self._events = events[-MAX_VISIBLE_EVENTS:]
        self.total_lbl.setText(str(len(self._events)))
        self.error_lbl.setText(str(self._count_levels(("ERROR", "CRITICAL"))))
        self.warn_lbl.setText(str(self._count_levels(("WARN", "WARNING"))))
        self.recent_lbl.setText(self._format_timestamp(self._events[-1].get("timestamp")) if self._events else "无")
        self._apply_filter()

    def _count_levels(self, levels: Tuple[str, ...]) -> int:
        wanted = set(levels)
        return sum(1 for ev in self._events if str(ev.get("level") or "").strip().upper() in wanted)

    def _apply_filter(self, *_args: Any) -> None:
        level_text = self.level_combo.currentText() if hasattr(self, "level_combo") else "全部级别"
        keyword = self.keyword_edit.text().strip().lower() if hasattr(self, "keyword_edit") else ""

        filtered: List[Dict[str, Any]] = []
        for ev in reversed(self._events):
            level = str(ev.get("level") or "INFO").strip().upper()
            if level_text == "信息" and level not in {"INFO", "DEBUG"}:
                continue
            if level_text == "警告" and level not in {"WARN", "WARNING"}:
                continue
            if level_text == "错误" and level not in {"ERROR", "CRITICAL"}:
                continue
            if keyword and keyword not in self._search_blob(ev):
                continue
            filtered.append(ev)

        self._visible_events = filtered
        self.event_list.blockSignals(True)
        self.event_list.clear()
        for ev in filtered:
            item = QListWidgetItem(self._format_row(ev))
            item.setData(Qt.UserRole, ev)
            level = str(ev.get("level") or "INFO").strip().upper()
            item.setForeground(QBrush(_LEVEL_COLORS.get(level, QColor("#1F2937"))))
            item.setToolTip(str(ev.get("message") or ""))
            self.event_list.addItem(item)
        self.event_list.blockSignals(False)

        if filtered:
            self.event_list.setCurrentRow(0)
            self._show_detail(filtered[0])
        else:
            self.detail_text.setPlainText("当前筛选条件下没有事件。")

    @staticmethod
    def _search_blob(ev: Dict[str, Any]) -> str:
        return " ".join(
            str(ev.get(key) or "")
            for key in ("event_type", "message", "task_id", "level", "extra")
        ).lower()

    @staticmethod
    def _format_timestamp(raw: Any) -> str:
        text = str(raw or "")
        return text.replace("T", " ")[:19]

    @classmethod
    def _event_label(cls, event_type: str) -> str:
        return _EVENT_LABELS.get(event_type, event_type or "未知事件")

    @classmethod
    def _format_row(cls, ev: Dict[str, Any]) -> str:
        event_type = str(ev.get("event_type") or "")
        level = str(ev.get("level") or "INFO").strip().upper()
        level_cn = _LEVEL_LABELS.get(level, level)
        timestamp = cls._format_timestamp(ev.get("timestamp"))
        message = friendly_error(str(ev.get("message") or "").strip())
        head = f"{timestamp}  [{level_cn}]  {cls._event_label(event_type)}"
        return f"{head}\n{message}" if message else head

    def _on_current_row_changed(self, row: int) -> None:
        if 0 <= row < len(self._visible_events):
            self._show_detail(self._visible_events[row])

    def _show_detail(self, ev: Dict[str, Any]) -> None:
        event_type = str(ev.get("event_type") or "")
        level = str(ev.get("level") or "INFO").strip().upper()
        level_cn = _LEVEL_LABELS.get(level, level)
        extra = ev.get("extra")
        if isinstance(extra, dict) and extra:
            extra_lines = []
            for k, v in extra.items():
                k_cn = _EXTRA_KEY_CN.get(str(k), str(k))
                if isinstance(v, bool):
                    v_cn = "是" if v else "否"
                elif isinstance(v, str):
                    v_cn = friendly_error(v, max_len=0) or v
                else:
                    v_cn = str(v)
                extra_lines.append(f"  {k_cn}：{v_cn}")
            extra_text = "\n".join(extra_lines)
        elif extra:
            extra_text = friendly_error(str(extra), max_len=0) or str(extra)
        else:
            extra_text = "无"
        lines = [
            f"事件：{self._event_label(event_type)}",
            f"级别：{level_cn}",
            f"时间：{self._format_timestamp(ev.get('timestamp')) or '-'}",
            f"任务：{friendly_run_id(ev.get('task_id')) or '-'}",
            "",
            "消息：",
            friendly_error(str(ev.get("message") or "-"), max_len=0),
            "",
            "附加信息：",
            extra_text,
        ]
        self.detail_text.setPlainText("\n".join(lines))
