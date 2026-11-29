"""PySide6 图纸审核工作台 (ReviewPage) 端到端交互测试（含精简面板、连续审核与材质保留）。"""

from __future__ import annotations

import json
from pathlib import Path

import ezdxf
from PySide6.QtCore import Qt

from apps.desktop.main import create_application


def _make_review_dxf(
    path: Path,
    *,
    drawing_no: str,
    title: str = "测试型材",
    material: str = "",
    note_material: str = "",
) -> Path:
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
    if note_material:
        msp.add_text(
            f"技术要求: 材质采用 {note_material}",
            dxfattribs={"insert": (40, 220), "height": 4.0},
        )
    doc.saveas(path)
    return path


def test_review_canvas_blank_guard_and_overlay_toggle(tmp_path: Path) -> None:
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PIL import Image, ImageDraw
    from PySide6.QtWidgets import QApplication, QGraphicsPixmapItem

    from apps.desktop.views.review_page import DrawingCanvasView
    from modules.autocad_bridge import AcCoreConsoleRunner

    app = QApplication.instance() or QApplication(["test_canvas_guard"])
    canvas = DrawingCanvasView()
    canvas.resize(800, 600)
    canvas.show()
    app.processEvents()

    # 1. 纯白空白 PNG 不得伪装加载成功，也不得绘制叠加 ROI 框
    blank_png = tmp_path / "blank_preview.png"
    Image.new("RGB", (1000, 700), (255, 255, 255)).save(blank_png)
    loaded_blank = canvas.load_preview(
        str(blank_png),
        frame_norm_bbox=[0.04, 0.04, 0.96, 0.96],
        title_norm_bbox=[0.5, 0.6, 0.94, 0.94],
    )
    assert loaded_blank is False
    assert canvas.has_valid_preview() is False
    assert not any(isinstance(it, QGraphicsPixmapItem) for it in canvas.scene().items())
    assert len(canvas._overlay_items) == 0

    # 2. 校验 AcCoreConsoleRunner 像素级空白防伪检测
    class _DummyPix:
        def __init__(self, arr_img: Image.Image) -> None:
            self.width, self.height = arr_img.size
            self.n = 3
            self.samples = arr_img.tobytes()

    assert AcCoreConsoleRunner._is_rendered_pixmap_blank(_DummyPix(Image.new("RGB", (400, 300), (255, 255, 255)))) is True

    # 3. 含真实几何线条的有效 PNG 可正确加载，隐藏叠加框仅隐藏绿/蓝框，切换回空白或缺失文件时彻底清理旧图
    valid_png = tmp_path / "valid_preview.png"
    img = Image.new("RGB", (1000, 700), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 960, 660], outline=(0, 0, 0), width=4)
    draw.text((700, 600), "CN2306-05", fill=(0, 0, 0))
    img.save(valid_png)
    assert AcCoreConsoleRunner._is_rendered_pixmap_blank(_DummyPix(img)) is False

    loaded_valid = canvas.load_preview(
        str(valid_png),
        frame_norm_bbox=[0.04, 0.04, 0.96, 0.96],
        title_norm_bbox=[0.5, 0.6, 0.94, 0.94],
    )
    assert loaded_valid is True
    assert canvas.has_valid_preview() is True
    pix_items = [it for it in canvas.scene().items() if isinstance(it, QGraphicsPixmapItem)]
    assert len(pix_items) == 1
    assert len(canvas._overlay_items) == 4

    canvas.set_overlays_visible(False)
    assert pix_items[0].isVisible() is True
    assert all(not ov.isVisible() for ov in canvas._overlay_items)

    # 切到缺失路径时彻底清理旧图像素项
    loaded_missing = canvas.load_preview(str(tmp_path / "missing.png"))
    assert loaded_missing is False
    assert canvas.has_valid_preview() is False
    assert not any(isinstance(it, QGraphicsPixmapItem) for it in canvas.scene().items())
    canvas.close()
    app.processEvents()

