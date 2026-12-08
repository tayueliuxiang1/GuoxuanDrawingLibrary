import json
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from modules.ocr_engine import OcrLine
from modules.section_ocr_candidates import _nominal, recognize_candidates


@pytest.mark.parametrize("label", ["R4", "Φ25", "Ø22", "30°", "M8", "XL-150", "6061-T6",
                                      "1:1", "120-400", "+0.2", "±0.2", "1/2"])
def test_non_linear_or_standalone_tolerance_is_filtered(label):
    assert _nominal(label) is None


def test_rotated_ocr_boxes_and_maximum_candidates():
    image = Image.new("RGB", (500, 400), "white")
    draw = ImageDraw.Draw(image)
    draw.line((75, 100, 400, 100), fill="black", width=2)
    draw.line((180, 165, 350, 165), fill="black", width=2)
    draw.line((60, 125, 60, 335), fill="black", width=2)

    class Engine:
        def recognize_image(self, image, *, rotation, **_):
            if rotation == 0:
                return [OcrLine("150±0.3", .99, [205, 81, 268, 95]),
                        OcrLine("80", .96, [234, 143, 258, 156]),
                        OcrLine("999", .95, [210, 260, 245, 277]),
                        OcrLine("R300", .98, [100, 80, 141, 95])]
            if rotation == 90:
                return [OcrLine("100.5", .98, [180, 445, 225, 459])]
            return []

    items = recognize_candidates(image, Engine())
    assert [item["value"] for item in items if item["axis"] == "width_mm"] == [150, 80]
    height = next(item for item in items if item["axis"] == "height_mm")
    assert height["value"] == 100.5
    assert height["bbox"] == [41, 180, 55, 225]
    assert [(item["value"], item["axis"]) for item in items if not item["axis"]] == [(999, None)]


def test_reloaded_manual_crop_uses_the_current_display(isolated_workspace, tmp_path, monkeypatch):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QCheckBox, QComboBox, QPushButton
    from apps.desktop.main import create_application
    from apps.desktop.views import section_ocr_dialog
    from core.hashing import sha256_file
    from tests.conftest import pump_until, wait_review_ready

    app, win, ctx = create_application(project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db", skip_first_run_dialog=True)
    page = win.review_page
    try:
        image_path = tmp_path / "source.png"
        image = Image.new("RGB", (320, 220), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((62, 58, 170, 130), fill="red")
        draw.rectangle((125, 90, 153, 117), fill="black")
        image.save(image_path)
        digest = sha256_file(image_path)
        did = ctx.db.add_drawing_record(
            library_id=ctx.active_library_id, source_name=image_path.name, source_file_path=str(image_path),
            source_sha256=digest, derived_file_path=str(image_path), derived_sha256=digest, file_format="dxf",
            layout_or_page="Model", drawing_no="TEST-OCR-01", unit_id="test-ocr",
            section_image_path=str(image_path), review_status="pending_review",
            metadata_json=json.dumps({"recognition_evidence": {"preview_sha256": digest}}),
        )
        page.refresh(preferred_drawing_id=did)
        wait_review_ready(page, app=app)
        page._on_crop_rect_selected(QRect(85, 70, 135, 100))
        page.refresh(preferred_drawing_id=did)
        wait_review_ready(page, app=app)
        assert page.canvas.displayed_image().width() == 135
        page.canvas.zoom_by(1.8)
        page._on_crop_rect_selected(QRect(42, 23, 22, 22))
        row = ctx.db.get_drawing(did)
        with Image.open(row["section_image_path"]) as crop:
            assert crop.size == (22, 22)
            assert crop.getpixel((0, 0)) == (0, 0, 0)
        assert page._section_ocr_key()

        width = page._section_fields["width_mm"]
        height = page._section_fields["height_mm"]
        width.setText("91")

        action = "取消"

        def respond_to_dialog(dialog):
            boxes = dialog.findChildren(QCheckBox)
            assert not boxes[0].isChecked()
            assert boxes[1].isChecked()
            combos = dialog.findChildren(QComboBox)
            assert combos[1].currentText() == "20"
            if action == "覆盖总宽":
                boxes[0].setChecked(True)
                boxes[1].setChecked(False)
                combos[0].setEditText("130.25")
            button = "取消" if action == "取消" else "确认并回填"
            next(b for b in dialog.findChildren(QPushButton) if b.text() == button).click()

        from PySide6.QtCore import QTimer
        original = section_ocr_dialog.review_candidates
        payload = (Path(row["section_image_path"]).read_bytes(), [
            dict(value=120, text="120", bbox=[1, 1, 6, 5], axis="width_mm", confidence=.97),
            dict(value=20, text="20", bbox=[10, 5, 15, 9], axis="height_mm", confidence=.97),
        ])
        def accept(parent, png, candidates, existing):
            from PySide6.QtWidgets import QApplication
            errors = []
            def respond():
                dialog = next((w for w in QApplication.topLevelWidgets()
                               if w.isVisible() and w.windowTitle() == "截面宽高候选"), None)
                try:
                    respond_to_dialog(dialog)
                except Exception as exc:
                    errors.append(exc)
                    if dialog is not None:
                        dialog.reject()
            QTimer.singleShot(80, respond)
            result = original(parent, png, candidates, existing)
            assert not errors, errors
            return result

        monkeypatch.setattr(section_ocr_dialog, "review_candidates", accept)
        stale = page._section_ocr_key()
        width.setText("92")
        width.setText("91")
        page._section_ocr_completed(stale, payload, 0)
        assert not height.text()

        # Cutting another area writes a different PNG under the same path/version.
        # A previously captured completion must never open a candidate dialog.
        stale = page._section_ocr_key()
        page._on_crop_rect_selected(QRect(42, 23, 23, 22))
        assert stale.version == page._section_ocr_key().version
        page._section_ocr_completed(stale, payload, 0)
        assert not height.text()
        row = ctx.db.get_drawing(did)
        payload = (Path(row["section_image_path"]).read_bytes(), payload[1])

        page._section_ocr_completed(page._section_ocr_key(), payload, 0)
        assert (width.text(), height.text()) == ("91", "")
        action = "覆盖总宽"
        page._section_ocr_completed(page._section_ocr_key(), payload, 0)
        assert (width.text(), height.text()) == ("130.25", "")
        action = "回填总高"
        page._section_ocr_completed(page._section_ocr_key(), payload, 0)
        assert (width.text(), height.text()) == ("130.25", "20.0")
        assert ctx.db.get_drawing(did)["metadata_json"] == row["metadata_json"]
        assert page.save_information()
        assert pump_until(lambda: "ledger_draft_fields" in ctx.db.get_drawing(did)["metadata_json"], app=app)
        from modules.ledger_admission import HEADERS
        saved = json.loads(ctx.db.get_drawing(did)["metadata_json"])["ledger_draft_fields"]
        assert saved[next(h for h in HEADERS if h.startswith("总宽"))] == 130.25
        assert saved[next(h for h in HEADERS if h.startswith("总高"))] == 20
        wait_review_ready(page, app=app)
        # 保存草稿后重新加载，人工框选截面图必须继续显示，不能退回「尚无可靠截面图」。
        assert not page.business_panel.section_image.source_pixmap().isNull()
    finally:
        win.close()
