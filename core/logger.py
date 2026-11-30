"""结构化日志系统。

同时支持：
1. 控制台可读日志输出
2. 按大小轮转的文本运行日志（logs/gdl_app.log）
3. 结构化 JSONL 审计事件日志（logs/gdl_events.jsonl）
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, Optional


class JsonLineLogger:
    """将结构化事件追加写入 JSONL 日志，并同步镜像可读摘要到文本运行日志。"""

    def __init__(self, jsonl_path: Path, *, text_logger_name: str = "guoxuan") -> None:
        self.jsonl_path = Path(jsonl_path)
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self._text_logger_name = text_logger_name

    def emit(
        self,
        event_type: str,
        message: str,
        *,
        level: str = "INFO",
        task_id: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        record = {
            "timestamp": datetime.now(timezone.utc).astimezone().isoformat(),
            "level": level,
            "event_type": event_type,
            "task_id": task_id,
            "message": message,
            "extra": extra or {},
        }
        with self.jsonl_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        if self._text_logger_name:
            text_logger = logging.getLogger(self._text_logger_name)
            if text_logger.handlers:
                numeric_level = getattr(logging, str(level or "INFO").upper(), logging.INFO)
                prefix = f"[{event_type}]" + (f"[task={task_id}]" if task_id else "")
                text_logger.log(numeric_level, "%s %s", prefix, message)


def setup_logging(
    logs_dir: str | Path,
    *,
    level: int = logging.INFO,
    logger_name: str = "guoxuan",
) -> logging.Logger:
    """初始化并返回系统核心 Logger。"""
    log_path = Path(logs_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False

    # 避免重复挂载处理器
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_path / "gdl_app.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger
