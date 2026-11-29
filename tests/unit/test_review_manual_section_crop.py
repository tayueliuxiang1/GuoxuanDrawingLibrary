"""审核页「手动框选截面图」定向单元测试。

覆盖：原图像素坐标/clamp/误触过滤、无损裁剪落盘与元数据备份、
自动截面还原，以及入库/Excel 复用人工框选截面图的链路。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from PySide6.QtCore import QEvent, QPointF, QRect, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QGraphicsView

from apps.desktop.views.review_page import (
    DrawingCanvasView,
    apply_manual_section_crop,
    clamp_crop_bbox,
    restore_auto_section_crop,
)


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _picture(path: Path, size=(600, 400), color=(0, 0, 0)) -> Path:
    image = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 25, size[0] - 30, size[1] - 25), outline=color, width=5)
    draw.line((40, 40, size[0] - 40, size[1] - 40), fill=color, width=4)
    image.save(path)
    return path


def _make_drawing(db, library_id: int, source: Path, *, meta: dict):
    from core.hashing import sha256_file

    return db.add_drawing_record(
        library_id=library_id,
        source_name=source.name,
        source_file_path=str(source),
        source_sha256=sha256_file(source),
        derived_file_path=str(source),
        derived_sha256=sha256_file(source),
        file_format="dxf",
        layout_or_page="Model",
        drawing_no="TEST-MANUAL-01",
        drawing_title="人工框选测试",
        unit_id="unit-manual-01",
        section_image_path=str(source),
        metadata_json=json.dumps(meta, ensure_ascii=False),
    )


def _meta_for(source: Path, auto_section: Path, *, pdf=False):
    from core.hashing import sha256_file
    from modules.profile_dimensions import DIMENSION_RULE
    from modules.section_preview import RULE, PDF_SECTION_RULE

    dimensions = {
        "schema": 1,
        "dimension_rule": DIMENSION_RULE,
        "subject_verified": True,
        "section_preview_ready": True,
        "section_preview_bbox": [50, 40, 550, 360],
        "width_mm": 100.0,
        "height_mm": 60.0,
        "source_sha256": sha256_file(source),
    }
    section = {
        "rule": RULE,
        "verified": True,
        "path": str(auto_section),
        "sha256": sha256_file(auto_section),
        "source_sha256": sha256_file(source),
        "crop_bbox": [50, 40, 550, 360],
    }
    if pdf:
        dimensions["coordinate_space"] = "preview_pixels"
        dimensions["pdf_section_rule"] = PDF_SECTION_RULE
        section.update(source_kind="pdf_scan", pdf_section_rule=PDF_SECTION_RULE)
    return {
        "recognition_evidence": {
            "preview_sha256": sha256_file(source),
            "profile_dimensions": dimensions,
            "section_preview": section,
        }
    }


def test_clamp_crop_bbox_filters_tiny_and_out_of_bounds():
    assert clamp_crop_bbox(-80, -60, 5000, 4000, 600, 400) == [0, 0, 600, 400]
    assert clamp_crop_bbox(580, 380, 900, 700, 600, 400) == [580, 380, 600, 400]
    assert clamp_crop_bbox(10, 10, 25, 30, 600, 400) is None
    assert clamp_crop_bbox(100, 100, 200, 115, 600, 400) is None
    assert clamp_crop_bbox("bad", 0, 100, 100, 600, 400) is None


def test_canvas_crop_signal_maps_scene_to_source_pixels(qapp, tmp_path: Path):
    source = _picture(tmp_path / "canvas_source.png")
    canvas = DrawingCanvasView()
    canvas.resize(800, 600)
    canvas.show()
    qapp.processEvents()
    try:
        assert canvas.load_preview(str(source))
        assert canvas.source_image_path() == str(source.resolve())
        canvas.set_crop_mode(True)
        assert canvas.is_crop_mode() is True
        assert canvas.dragMode() == QGraphicsView.NoDrag

        received = []
        canvas.crop_rect_selected.connect(received.append)
        p1 = canvas.mapFromScene(QPointF(100, 80))
        p2 = canvas.mapFromScene(QPointF(300, 200))
        canvas.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, QPointF(p1), QPointF(p1),
                                           Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        canvas.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, QPointF(p2), QPointF(p2),
                                          Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        canvas.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, QPointF(p2), QPointF(p2),
                                             Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        assert len(received) == 1
        rect = received[0]
        assert (rect.x(), rect.y()) == pytest.approx((100, 80), abs=2)
        assert rect.width() == pytest.approx(200, abs=2)
        assert rect.height() == pytest.approx(120, abs=2)
        assert canvas.is_crop_mode() is False
        assert canvas.dragMode() == QGraphicsView.ScrollHandDrag

        # <16px 误触不触发信号
        canvas.set_crop_mode(True)
        t1 = canvas.mapFromScene(QPointF(20, 20))
        t2 = canvas.mapFromScene(QPointF(28, 28))
        canvas.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, QPointF(t1), QPointF(t1),
                                           Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        canvas.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, QPointF(t2), QPointF(t2),
                                          Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        canvas.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, QPointF(t2), QPointF(t2),
                                             Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        assert len(received) == 1

        # Esc 与右键均立即取消
        canvas.set_crop_mode(True)
        canvas.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        assert canvas.is_crop_mode() is False
        canvas.set_crop_mode(True)
        canvas.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, QPointF(20, 20), QPointF(20, 20),
                                           Qt.RightButton, Qt.RightButton, Qt.NoModifier))
        assert canvas.is_crop_mode() is False
    finally:
        canvas.close()
        qapp.processEvents()


def test_manual_crop_loses_nothing_and_feeds_excel_section(test_db, tmp_path: Path):
    from core.hashing import sha256_file
    from modules.section_preview import copy_verified, prepare_ledger_section

    library_id = test_db.create_library(code="MANUAL", name="人工框选库", root_path=str(tmp_path))
    source = _picture(tmp_path / "source.png", color=(20, 20, 20))
    auto_section = tmp_path / "auto_section.png"
    Image.new("RGB", (500, 320), (120, 120, 120)).save(auto_section)
    meta = _meta_for(source, auto_section)
    drawing_id = _make_drawing(test_db, library_id, source, meta=meta)

    result = apply_manual_section_crop(
        test_db, drawing_id, QRect(100, 80, 200, 120), source_path=source
    )
    output = Path(result["path"])
    assert output.is_file() and output.suffix.lower() == ".png"
    with Image.open(output) as image:
        assert image.size == (200, 120)

    row = test_db.get_drawing(drawing_id)
    saved_meta = json.loads(row["metadata_json"])
    assert row["section_image_path"] == str(output)
    assert saved_meta["manual_section_crop"] is True
    assert saved_meta["manual_section_bbox"] == [100, 80, 300, 200]
    assert saved_meta["auto_section_image_path"] == str(source)
    assert saved_meta["manual_section_backup"]["section_image_path"] == str(source)
    assert saved_meta["recognition_evidence"]["preview_sha256"] == sha256_file(output)

    # 入库/Excel 使用的 descriptor 必须通过 copy_verified 的来源+尺寸校验，
    # 且 save_ledger_section 最终产出与人工框选图尺寸一致。
    verified_out = tmp_path / "verified_section.png"
    assert copy_verified(saved_meta, verified_out) == str(verified_out)
    with Image.open(verified_out) as image:
        assert image.size == (200, 120)

    ledger_out = tmp_path / "ledger_section.png"
    descriptor = prepare_ledger_section(test_db, row, saved_meta, ledger_out)
    assert descriptor is not None
    assert Path(descriptor["path"]).is_file()
    with Image.open(descriptor["path"]) as image:
        assert image.size == (200, 120)
    assert descriptor["sha256"] == sha256_file(descriptor["path"])


def test_restore_auto_section_restores_path_and_flags(test_db, tmp_path: Path):
    from core.hashing import sha256_file

    library_id = test_db.create_library(code="RESTORE", name="还原测试库", root_path=str(tmp_path))
    source = _picture(tmp_path / "source.png", color=(30, 30, 30))
    auto_section = tmp_path / "auto_section.png"
    Image.new("RGB", (500, 320), (90, 90, 90)).save(auto_section)
    meta = _meta_for(source, auto_section)
    drawing_id = _make_drawing(test_db, library_id, source, meta=meta)
    original_sha = sha256_file(source)

    apply_manual_section_crop(test_db, drawing_id, (100, 80, 300, 200), source_path=source)
    restored = restore_auto_section_crop(test_db, drawing_id)
    assert restored is not None
    row = test_db.get_drawing(drawing_id)
    saved_meta = json.loads(row["metadata_json"])
    assert row["section_image_path"] == str(source)
    assert "manual_section_crop" not in saved_meta
    assert "manual_section_bbox" not in saved_meta
    assert "auto_section_image_path" not in saved_meta
    assert "manual_section_backup" not in saved_meta
    assert saved_meta["recognition_evidence"]["preview_sha256"] == original_sha
    assert saved_meta["recognition_evidence"]["section_preview"]["path"] == str(auto_section)
    assert restore_auto_section_crop(test_db, drawing_id) is None
