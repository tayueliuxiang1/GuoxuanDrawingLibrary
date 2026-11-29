import json
from pathlib import Path

import pymupdf
import pytest
from PIL import Image

from apps.desktop.views.review_page import apply_manual_section_crop, restore_auto_section_crop
from core.hashing import sha256_file
from modules import section_regions
from modules.section_preview import pdf_section
from tests.integration.test_section_preview import drawing_pdf
from tests.unit.test_review_manual_section_crop import _make_drawing, _meta_for, _picture


def drawing(db, tmp_path):
    library = db.create_library("REGION", "截面区域", str(tmp_path))
    source = _picture(tmp_path / "source.png")
    auto = _picture(tmp_path / "auto.png")
    return source, _make_drawing(db, library, source, meta=_meta_for(source, auto))


def test_manual_and_correction_retain_assets_and_restore_auto(test_db, tmp_path):
    source, did = drawing(test_db, tmp_path)
    first = apply_manual_section_crop(test_db, did, (20, 20, 250, 200), source_path=source)
    second = apply_manual_section_crop(test_db, did, (40, 50, 120, 130), source_path=first["path"])
    regions = second["meta"][section_regions.KEY]
    auto, manual, correction = regions["regions"]
    assert [r["origin"] for r in regions["regions"]] == ["AUTO", "MANUAL", "CORRECTED"]
    assert [r["region_version"] for r in regions["regions"]] == [0, 1, 2]
    assert correction["parent_region_id"] == manual["region_id"]
    assert regions["active_region_id"] == correction["region_id"]
    assert len({auto["region_id"], manual["region_id"], correction["region_id"]}) == 3
    assert first["path"] != second["path"]
    assert sha256_file(first["path"]) == first["sha256"]
    assert sha256_file(second["path"]) == second["sha256"]
    assert correction["crop_bbox"] == {"bounds": [40, 50, 120, 130], "space": "DISPLAY_SOURCE_PIXELS"}
    assert correction["transforms"][0]["matrix"] == [[1, 0, -40], [0, 1, -50], [0, 0, 1]]
    assert correction["preview_sha256"] is None
    with Image.open(second["path"]) as im:
        assert im.size == (80, 80)
    restored = restore_auto_section_crop(test_db, did)
    state = restored["meta"][section_regions.KEY]
    assert state["active_region_id"] == auto["region_id"]
    assert state["regions"] == regions["regions"]
    assert test_db.get_drawing(did)["section_image_path"] == str(source)


def test_supplement_does_not_replace_active_or_mix_three_boxes(test_db, tmp_path):
    source, did = drawing(test_db, tmp_path)
    row = test_db.get_drawing(did)
    state = section_regions.read_regions(json.loads(row["metadata_json"]), row)
    active_id = state["active_region_id"]
    supplemental = section_regions.append_crop(
        state, row, bounds=[0, 0, 600, 400], path=source, crop_sha256=sha256_file(source),
        origin="SUPPLEMENTARY", subject_bbox={"bounds": [20, 20, 570, 360], "space": "DISPLAY_SOURCE_PIXELS"},
        context_bbox={"bounds": [10, 10, 580, 380], "space": "DISPLAY_SOURCE_PIXELS"},
    )
    assert state["active_region_id"] == active_id
    assert len({tuple(supplemental[name]["bounds"]) for name in ("subject_bbox", "context_bbox", "crop_bbox")}) == 3


def test_concurrent_section_write_keeps_existing_image_and_metadata(test_db, tmp_path, monkeypatch):
    source, did = drawing(test_db, tmp_path)
    first = apply_manual_section_crop(test_db, did, (20, 20, 250, 200), source_path=source)
    old_publish = section_regions.publish_section_image

    def competing_update(temporary, target):
        path = old_publish(temporary, target)
        with test_db.connect() as conn:
            conn.execute("UPDATE drawings SET metadata_json=? WHERE id=?",
                         (json.dumps({**first["meta"], "concurrent_edit": True}), did))
        return path

    monkeypatch.setattr(section_regions, "publish_section_image", competing_update)
    with pytest.raises(ValueError, match="已变化"):
        apply_manual_section_crop(test_db, did, (30, 30, 200, 160), source_path=source,
                                  output_path=Path(first["path"]))
    row = test_db.get_drawing(did)
    assert json.loads(row["metadata_json"])["concurrent_edit"] is True
    assert row["section_image_path"] == first["path"]
    assert sha256_file(first["path"]) == first["sha256"]


def test_native_pdf_auto_crop_keeps_old_asset_and_records_pixel_transform(tmp_path):
    original = drawing_pdf(tmp_path / "source.pdf")
    path = tmp_path / "rotated.pdf"
    with pymupdf.open(original) as doc:
        doc[0].set_rotation(90)
        doc.save(path)
    out = tmp_path / "section.png"
    target = [300, 230, 400, 280]
    first, old_dims = pdf_section(path, out, title_roi=target)
    assert first["verified"],first
    second, new_dims = pdf_section(path, out, title_roi=target)
    assert second["verified"],second
    assert old_dims == new_dims
    assert first["path"] != second["path"]
    assert sha256_file(first["path"]) == first["sha256"] == sha256_file(second["path"])
    projection = second["region_projection"]
    assert projection["status"] == "RESOLVED" and projection["pdf_rotation"] == 90
    native, crop = projection["transforms"]
    assert native["matrix"][0][0] == pytest.approx(0)
    assert native["matrix"][0][1] < 0 < native["matrix"][1][0]
    assert crop["matrix"][0][2] == -second["crop_bbox"][0]
    assert crop["matrix"][1][2] == -second["crop_bbox"][1]
    active = section_regions.read_regions(
        {"recognition_evidence": {"section_preview": second, "profile_dimensions": new_dims}},
        {"section_image_path": second["path"], "source_sha256": sha256_file(path)},
    )["regions"][0]
    assert active["crop_sha256"] == second["sha256"]
    assert active["preview_sha256"] is None
    assert active["pdf_rotation"] == 90

