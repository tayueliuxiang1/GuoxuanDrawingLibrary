"""预览显示反例：截图使用合成 PNG，不连接 CAD 或真实图库。"""
from pathlib import Path
import time

import pytest
from PIL import Image, ImageDraw
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from apps.desktop.main import create_application
from apps.desktop.views.review_page import DrawingCanvasView


def _pump_until(predicate, timeout=3.0):
    """预览读取已改为 LatestRead 后台线程；驱动事件循环直到回调落地或超时。"""
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


def picture(path, color="blue", transparent=False, size=(1000, 600)):
    im = Image.new("RGBA" if transparent else "RGB", size,
                   (0, 0, 0, 0) if transparent else "white")
    draw = ImageDraw.Draw(im)
    draw.rectangle((20, 20, size[0]-20, size[1]-20), outline=color, width=8)
    draw.line((30, 40, size[0]-30, size[1]-40), fill=color, width=8)
    im.save(path)
    return path


@pytest.fixture
def page(isolated_workspace):
    app, win, ctx = create_application(project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db",
                                       skip_first_run_dialog=True, argv=["preview-test"])
    win.show()
    win.navigate_to("query")
    # 导航会触发异步查询；先等待读取线程完全空闲，
    # 避免测试随后触发的异步预览加载被延迟落地的 _accept_query/_clear_detail 覆盖。
    assert _pump_until(
        lambda: not win.query_page._query_reads.busy
        and not win.query_page._preview_reads.busy
        and not win.query_page._thumb_reads.busy,
        timeout=5.0,
    )
    yield win.query_page
    win.close()
    app.processEvents()


def test_query_image_resizes_without_forcing_horizontal_overflow(page, tmp_path):
    from PySide6.QtWidgets import QScrollArea
    path = picture(tmp_path / "wide.png", size=(1600, 600))
    page._set_preview_image(str(path))
    assert _pump_until(lambda: not page.detail_image_lbl.pixmap().isNull())
    area = next(w for w in page.findChildren(QScrollArea) if w.widget().isAncestorOf(page.detail_image_lbl))
    splitter = area.parentWidget()
    splitter.setSizes([splitter.width()-330, 330])
    app = QApplication.instance()
    for _ in range(4):
        app.processEvents()
    pix = page.detail_image_lbl.pixmap()
    assert not pix.isNull()
    assert pix.width() <= page.detail_image_lbl.contentsRect().width()
    assert page.detail_image_lbl.width() <= area.viewport().width()


def test_thumbnail_reloads_replaced_file_at_same_path(page, tmp_path):
    # 缩略图改由 ReviewReadCache.image() 按文件签名缓存；文件被替换后
    # 签名变化必须自动重读，不再是已删除的 _get_thumb_icon 同步接口。
    cache = page._preview_cache
    path = picture(tmp_path / "same.png", color="blue")
    before, _ = cache.image(str(path), (124, 82))
    picture(path, color="red")
    after, _ = cache.image(str(path), (124, 82))
    assert not before.isNull() and not after.isNull()
    assert before != after


def test_query_missing_or_corrupt_image_clears_previous_picture(page, tmp_path):
    path = picture(tmp_path / "good.png")
    page._set_preview_image(str(path))
    assert _pump_until(lambda: not page.detail_image_lbl.pixmap().isNull())
    assert page.open_preview_img_btn.isEnabled()
    path.write_bytes(b"BROKEN IMAGE")
    page._set_preview_image(str(path))
    assert _pump_until(lambda: page.detail_image_lbl.text() == '预览不可用')
    assert page.detail_image_lbl.pixmap().isNull()
    assert not page.open_preview_img_btn.isEnabled()
    assert page._current_preview_img_path == ""


def test_query_large_preview_uses_loaded_full_image_inside_app(page, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog, QPushButton

    path = picture(tmp_path / "full.png", size=(1800, 1100))
    page._set_preview_image(str(path))
    assert _pump_until(page.open_preview_img_btn.isEnabled)
    assert page.detail_image_lbl.pixmap().width() < 1800
    monkeypatch.setattr(page, "open_local_file", lambda *_args, **_kwargs: pytest.fail("external viewer called"))
    page.open_preview_img_btn.click()
    dialog = next(d for d in page.findChildren(QDialog) if d.isVisible())
    try:
        canvas = dialog.findChild(DrawingCanvasView)
        assert canvas.scene().sceneRect().width() == 1800
        assert canvas.scene().sceneRect().height() == 1100
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        initial = canvas.transform().m11()
        buttons["放大"].click()
        assert canvas.transform().m11() > initial
        buttons["1:1"].click()
        assert canvas.transform().m11() == 1
        buttons["适应窗口"].click()
        assert canvas.transform().m11() < 1
    finally:
        dialog.close()


def test_review_high_dpi_png_uses_same_coordinates_as_overlays(tmp_path):
    app = QApplication.instance() or QApplication(["preview-canvas"])
    canvas = DrawingCanvasView()
    canvas.resize(700, 500)
    canvas.show()
    path = picture(tmp_path / "drawing@2x.png")
    assert canvas.load_preview(str(path), frame_norm_bbox=[0, 0, 1, 1])
    app.processEvents()
    assert canvas._pixmap_item.boundingRect() == canvas.scene().sceneRect()
    canvas.close()


def test_review_transparent_black_line_drawing_is_not_blank(tmp_path):
    app = QApplication.instance() or QApplication(["preview-canvas"])
    canvas = DrawingCanvasView()
    try:
        path = picture(tmp_path / "transparent.png", color="black", transparent=True)
        assert canvas.load_preview(str(path))
        assert canvas.has_valid_preview()
    finally:
        canvas.close()
        app.processEvents()


@pytest.mark.parametrize("box", [[None, 0, 1, 1], ["bad", 0, 1, 1], [0, 0, float("nan"), 1]])
def test_review_invalid_roi_does_not_break_valid_image(tmp_path, box):
    app = QApplication.instance() or QApplication(["preview-canvas"])
    canvas = DrawingCanvasView()
    try:
        path = picture(tmp_path / "valid.png")
        assert canvas.load_preview(str(path), frame_norm_bbox=box, title_norm_bbox=box)
        assert canvas.has_valid_preview()
        assert not canvas._overlay_items
    finally:
        canvas.close()
        app.processEvents()


def test_review_zoom_resize_and_switch_missing_clear_old_image(tmp_path):
    app = QApplication.instance() or QApplication(["preview-canvas"])
    canvas = DrawingCanvasView()
    canvas.resize(600, 450)
    canvas.show()
    try:
        assert canvas.load_preview(str(picture(tmp_path / "valid.png")))
        app.processEvents()
        canvas.zoom_by(1.5)
        zoom = canvas.transform().m11()
        canvas.resize(850, 600)
        app.processEvents()
        assert canvas.transform().m11() == pytest.approx(zoom)
        canvas.fit_to_view()
        assert canvas.has_valid_preview()
        assert not canvas.load_preview(str(tmp_path / "missing.png"))
        assert not canvas.has_valid_preview()
        assert canvas._pixmap_item is None
    finally:
        canvas.close()
        app.processEvents()
