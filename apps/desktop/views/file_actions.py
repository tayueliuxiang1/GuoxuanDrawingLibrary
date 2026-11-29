"""桌面端本地文件打开与目录定位辅助工具（支持 headless/offscreen 安全降级）。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Callable, Optional, Tuple

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from apps.desktop.error_display import friendly_exception


def open_or_locate_local_file(
    raw_path: str | Path,
    *,
    locate_in_explorer: bool = False,
    file_opener: Optional[Callable[[Path], None]] = None,
) -> Tuple[bool, str]:
    """打开本地输出图纸或在文件管理器中定位源文件。

    在 `QT_QPA_PLATFORM=offscreen` 测试模式下仅校验路径存在性并触发可选回调，
    不弹外部系统窗口，确保自动化回归稳定可执行。
    """
    raw_str = str(raw_path or "").strip()
    if not raw_str:
        return False, "当前记录暂无关联文件路径"
    target = Path(raw_str).expanduser()
    if not target.exists():
        return False, f"目标路径不存在: {target}"
    resolved = target.resolve()

    if file_opener is not None:
        file_opener(resolved)
        action_word = "已定位源文件" if locate_in_explorer else "已打开拆分图纸"
        return True, f"{action_word}: {resolved}"

    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        action_word = "已校验源文件路径(无头模式)" if locate_in_explorer else "已校验拆分文件路径(无头模式)"
        return True, f"{action_word}: {resolved}"

    try:
        if locate_in_explorer and os.name == "nt":
            if resolved.is_file():
                subprocess.Popen(["explorer", "/select,", str(resolved)])
            else:
                subprocess.Popen(["explorer", str(resolved)])
            return True, f"已在资源管理器中定位: {resolved}"

        open_target = resolved
        ok = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(open_target))))
        if ok:
            return True, f"已请求系统默认程序打开: {open_target}"
        return False, f"系统未能打开文件: {open_target}"
    except Exception as exc:
        return False, f"打开文件失败: {friendly_exception(exc)}"
