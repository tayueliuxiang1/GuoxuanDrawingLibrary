"""桌面端 PySide6 4+1 工作台启动、导航、导入分组树与全局搜索联动测试。"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import ezdxf
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent

from apps.desktop.main import create_application


def _make_dxf(path: Path, *, drawing_no: str, title: str, material: str = "6063-T6") -> Path:
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp.add_lwpolyline([(240, 0), (420, 0), (420, 80), (240, 80)], close=True)
    msp.add_line((240, 40), (420, 40))
    msp.add_line((320, 0), (320, 80))
    if drawing_no:
        msp.add_text("图号", dxfattribs={"insert": (250, 52), "height": 4.5})
        msp.add_text(drawing_no, dxfattribs={"insert": (330, 52), "height": 4.5})
    msp.add_text("名称", dxfattribs={"insert": (250, 16), "height": 4.5})
    msp.add_text(title, dxfattribs={"insert": (330, 16), "height": 4.5})
    if material:
        msp.add_text(f"材料: {material}", dxfattribs={"insert": (250, 4), "height": 3.5})
    doc.saveas(path)
    return path


