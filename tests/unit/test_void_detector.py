"""图纸作废状态识别模块 (`modules/void_detector.py`) 与三态作废工作流单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import ezdxf
import numpy as np
import pymupdf
from PIL import Image, ImageDraw, ImageFont

from core.database import DatabaseManager
from modules.cad_parser import (
    ExtractedCadText,
    detect_frames_in_layout,
    extract_texts_from_layout,
    extract_vector_segments,
)
from modules.drawing_organizer import organize_library_drawings
from modules.ocr_engine import LocalOcrEngine
from modules.void_detector import (
    VOID_STATUS_CONFIRMED,
    VOID_STATUS_SUSPECTED,
    VOID_STATUS_VALID,
    detect_cad_void,
    detect_pdf_void,
    format_void_evidence_summary,
    format_void_status_label,
)


def _font_path() -> str:
    for cand in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simsun.ttc", r"C:\Windows\Fonts\arial.ttf"):
        if Path(cand).is_file():
            return cand
    return ""


def test_cad_void_text_and_hidden_layer_exclusion(tmp_path: Path) -> None:
    dxf_vis = tmp_path / "void_text_vis.dxf"
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp.add_text("图号: GX-V-001", dxfattribs={"insert": (310, 22), "height": 5})
    msp.add_text("OBSOLETE - 已废止", dxfattribs={"insert": (160, 150), "height": 12})
    doc.saveas(dxf_vis)

    doc_r = ezdxf.readfile(str(dxf_vis))
    lay = doc_r.modelspace()
    frames = detect_frames_in_layout(lay, "Model")
    fbox = (frames[0].x1, frames[0].y1, frames[0].x2, frames[0].y2) if frames else None
    texts = extract_texts_from_layout(lay, doc=doc_r, include_dimensions=True, include_hidden=True)
    vis_segs = extract_vector_segments(lay, doc=doc_r, include_hidden=False)
    res = detect_cad_void(visible_segments=vis_segs, text_entries=texts, frame_bbox=fbox)
    assert res["detected"] is True
    assert res["void_status"] == VOID_STATUS_SUSPECTED
    assert "作废文字" in res["reasons"]
    assert any(k in res["keywords"] for k in ("OBSOLETE", "废止"))

    # 隐藏图层上的「作废」与贯穿斜线不应触发误判
    dxf_hid = tmp_path / "hidden_void.dxf"
    doc_h = ezdxf.new("R2018")
    hid_layer = doc_h.layers.add("HIDDEN_VOID")
    hid_layer.off()
    mh = doc_h.modelspace()
    mh.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    mh.add_text("图号: GX-OK-002", dxfattribs={"insert": (310, 22), "height": 5})
    mh.add_text("已作废 VOID CANCELLED", dxfattribs={"insert": (140, 140), "height": 12, "layer": "HIDDEN_VOID"})
    mh.add_line((10, 10), (410, 285), dxfattribs={"layer": "HIDDEN_VOID"})
    doc_h.saveas(dxf_hid)

    doc_hr = ezdxf.readfile(str(dxf_hid))
    mhr = doc_hr.modelspace()
    fr_h = detect_frames_in_layout(mhr, "Model")
    fbox_h = (fr_h[0].x1, fr_h[0].y1, fr_h[0].x2, fr_h[0].y2) if fr_h else None
    texts_h = extract_texts_from_layout(mhr, doc=doc_hr, include_dimensions=True, include_hidden=True)
    vis_segs_h = extract_vector_segments(mhr, doc=doc_hr, include_hidden=False)
    res_h = detect_cad_void(visible_segments=vis_segs_h, text_entries=texts_h, frame_bbox=fbox_h)
    assert res_h["detected"] is False
    assert res_h["void_status"] == VOID_STATUS_VALID


def test_cad_void_lines_slash_horizontal_cross_and_flat_profile_non_fp() -> None:
    fbox = (0.0, 0.0, 420.0, 297.0)
    roi = [290.0, 0.0, 420.0, 60.0]

    # 1) 贯穿斜线
    res_slash = detect_cad_void(
        visible_segments=[
            (0, 0, 420, 0), (420, 0, 420, 297), (420, 297, 0, 297), (0, 297, 0, 0),
            (100, 100, 240, 100), (240, 100, 240, 190), (240, 190, 100, 190), (100, 190, 100, 100),
            (25, 25, 390, 270),
        ],
        text_entries=[ExtractedCadText(text="GX-101", source_type="text", x=340, y=30, bbox=[310, 20, 380, 38])],
        frame_bbox=fbox,
        title_block_roi=roi,
    )
    assert res_slash["detected"] is True
    assert "贯穿斜线" in res_slash["reasons"]

    # 2) 交叉线作废标记 (X)
    res_cross = detect_cad_void(
        visible_segments=[
            (0, 0, 420, 0), (420, 0, 420, 297), (420, 297, 0, 297), (0, 297, 0, 0),
            (110, 90, 310, 90), (310, 90, 310, 220), (310, 220, 110, 220), (110, 220, 110, 90),
            (100, 80, 320, 230), (100, 230, 320, 80),
        ],
        text_entries=[],
        frame_bbox=fbox,
        title_block_roi=roi,
    )
    assert res_cross["detected"] is True
    assert "交叉线作废标记" in res_cross["reasons"]

    # 3) 贯穿横线（横穿主体纵向壁与核心文字）
    res_horiz = detect_cad_void(
        visible_segments=[
            (0, 0, 420, 0), (420, 0, 420, 297), (420, 297, 0, 297), (0, 297, 0, 0),
            (120, 90, 120, 230), (210, 90, 210, 230), (300, 90, 300, 230),
            (30, 160, 390, 160),
        ],
        text_entries=[ExtractedCadText(text="主视图截面", source_type="text", x=210, y=160, bbox=[170, 152, 250, 168])],
        frame_bbox=fbox,
        title_block_roi=roi,
    )
    assert res_horiz["detected"] is True
    assert "贯穿横线" in res_horiz["reasons"]

    # 4) 正常扁平宽型材（上下长水平封闭壁 + 内部斜剖面填充线 + 长水平尺寸线）不能误判！
    flat_segs = [
        (0, 0, 420, 0), (420, 0, 420, 297), (420, 297, 0, 297), (0, 297, 0, 0),
        # 封闭扁平型材上下壁与左右端壁
        (40, 165, 380, 165), (40, 195, 380, 195), (40, 165, 40, 195), (380, 165, 380, 195),
        # 内部腹板（刚好在上下壁之间终止，非被贯穿）
        (160, 165, 160, 195), (260, 165, 260, 195),
        # 长水平尺寸线（靠近型材且两端无实体被劈穿）
        (40, 118, 380, 118),
        # 45度剖面斜线簇
        (50, 165, 80, 195), (70, 165, 100, 195), (90, 165, 120, 195), (110, 165, 140, 195), (130, 165, 160, 195),
    ]
    res_valid = detect_cad_void(
        visible_segments=flat_segs,
        text_entries=[ExtractedCadText(text="310±0.35", source_type="dimension", x=210, y=122, bbox=[192, 118, 228, 127])],
        frame_bbox=fbox,
        title_block_roi=roi,
    )
    assert res_valid["detected"] is False
    assert res_valid["void_status"] == VOID_STATUS_VALID


def test_pdf_red_void_stamp_vs_normal_countersign_stamp(tmp_path: Path) -> None:
    ocr = LocalOcrEngine()
    font_p = _font_path()
    font_big = ImageFont.truetype(font_p, 48) if font_p else ImageFont.load_default()
    font_sm = ImageFont.truetype(font_p, 28) if font_p else ImageFont.load_default()

    # 1) 红色「作废专用章」叠加黑线扫描页 -> 识别为「作废印章」且 void_stamp_exclusive=True
    img_void = Image.new("RGB", (1200, 850), (255, 255, 255))
    drw = ImageDraw.Draw(img_void)
    drw.rectangle([40, 40, 1160, 810], outline=(20, 20, 20), width=4)
    drw.rectangle([240, 250, 620, 460], outline=(20, 20, 20), width=3)
    # 红色作废印章框与红字（故意让一条黑线压盖穿过印章测试红像素提纯 OCR）
    drw.rectangle([430, 320, 740, 460], outline=(215, 25, 25), width=6)
    drw.text((465, 360), "已作废", fill=(215, 25, 25), font=font_big)
    drw.line((420, 390, 750, 390), fill=(25, 25, 25), width=3)

    void_pdf = tmp_path / "scanned_void_stamp.pdf"
    d_v = pymupdf.open()
    p_v = d_v.new_page(width=842, height=595)
    void_png = tmp_path / "void_stamp.png"
    img_void.save(void_png)
    p_v.insert_image(p_v.rect, filename=str(void_png))
    d_v.save(str(void_pdf))
    d_v.close()

    doc_v = pymupdf.open(str(void_pdf))
    res_v = detect_pdf_void(
        page=doc_v[0],
        page_img_rgb=np.array(img_void),
        frame_bbox=(28.0, 28.0, 814.0, 567.0),
        is_scanned=True,
        ocr_engine=ocr,
        allow_full_page_ocr_fallback=False,
    )
    doc_v.close()
    assert res_v["detected"] is True
    assert "作废印章" in res_v["reasons"]
    assert res_v["void_stamp_detected"] is True
    assert res_v["void_stamp_exclusive"] is True

    # 2) 红色「技术部 会签专用章」正常图 -> 不能误报作废，且识别到非作废红章
    img_ok = Image.new("RGB", (1200, 850), (255, 255, 255))
    drw2 = ImageDraw.Draw(img_ok)
    drw2.rectangle([40, 40, 1160, 810], outline=(20, 20, 20), width=4)
    drw2.rectangle([240, 250, 620, 460], outline=(20, 20, 20), width=3)
    drw2.rectangle([760, 610, 1080, 740], outline=(215, 25, 25), width=5)
    drw2.text((790, 635), "技术部 会签专用章", fill=(215, 25, 25), font=font_sm)
    ok_png = tmp_path / "ok_stamp.png"
    img_ok.save(ok_png)

    res_ok = detect_pdf_void(
        page=None,
        page_img_rgb=np.array(img_ok),
        frame_bbox=(40.0, 40.0, 1160.0, 810.0),
        is_scanned=True,
        ocr_engine=ocr,
        allow_full_page_ocr_fallback=False,
    )
    assert res_ok["detected"] is False
    assert res_ok["void_stamp_detected"] is False
    assert res_ok["has_non_void_red_stamp"] is True


def test_db_void_lifecycle_confirm_restore_and_organizer_guard(test_db: DatabaseManager, tmp_path: Path) -> None:
    lib_id = test_db.create_library("GX-VOID", "作废测试库", str(tmp_path))
    derived = tmp_path / "sample.pdf"
    derived.write_bytes(b"%PDF-1.4\n%%EOF\n")

    void_meta = {
        "anomaly_flags": ["void_drawing"],
        "integrity_ok": True,
        "recognition_evidence": {
            "void_hits": ["已作废"],
            "void_detection": {
                "detected": True,
                "void_status": VOID_STATUS_SUSPECTED,
                "reasons": ["贯穿斜线", "作废文字"],
                "keywords": ["斜线跨度68%", "已作废"],
                "matches": [
                    {"reason": "贯穿斜线", "keyword": "斜线跨度68%", "source": "pdf_vector"},
                    {"reason": "作废文字", "keyword": "已作废", "source": "pdf_text_or_ocr"},
                ],
                "void_stamp_exclusive": True,
            },
        },
        "is_countersigned": False,
        "countersign_source": "suppressed_by_void_stamp",
    }
    did = test_db.add_drawing_record(
        library_id=lib_id,
        unit_id="u_void_01",
        source_name=derived.name,
        source_file_path=str(derived),
        source_sha256="sha_src_01",
        derived_file_path=str(derived),
        derived_sha256="sha_der_01",
        file_format="pdf",
        layout_or_page="PDF:P1",
        drawing_no="GX-TEST-777",
        recognition_confidence=0.95,
        recognition_method="rule",
        review_status="void",
        metadata_json=json.dumps(void_meta, ensure_ascii=False),
    )

    rec = test_db.get_drawing(did)
    assert rec is not None
    assert rec["void_status"] == VOID_STATUS_SUSPECTED
    assert format_void_status_label(rec["void_status"]) == "疑似作废"
    assert "贯穿斜线" in format_void_evidence_summary(rec["void_evidence_json"])

    # 自动检出的疑似作废禁止直接确认入库与整理
    assert test_db.promote_auto_confirmed(lib_id) == []
    try:
        test_db.update_drawing_review(
            did, new_drawing_no="GX-TEST-777", new_status="confirmed", action="confirm"
        )
        raise AssertionError("疑似作废记录不应允许直接 confirm")
    except PermissionError:
        pass

    org_root = tmp_path / "整理输出"
    summary_skip = organize_library_drawings(test_db, lib_id, org_root)
    assert summary_skip["organized_count"] == 0

    # 人工确认作废 -> void
    assert test_db.confirm_drawing_void(did, comment="现场核实废止", expected_version=rec["version"]) == VOID_STATUS_CONFIRMED
    rec2 = test_db.get_drawing(did)
    assert rec2 is not None
    assert rec2["void_status"] == VOID_STATUS_CONFIRMED
    assert rec2["review_status"] == "void"

    # 人工误判恢复有效 -> valid，且恢复被作废章误抑制的会签状态后允许正常确认与整理
    next_st = test_db.restore_drawing_valid(did, comment="误判恢复", expected_version=rec2["version"])
    assert next_st in ("pending_review", "auto_confirmed")
    rec3 = test_db.get_drawing(did)
    assert rec3 is not None
    assert rec3["void_status"] == VOID_STATUS_VALID
    assert rec3["is_countersigned"] == 1
    assert rec3["countersign_source"] == "auto_red_stamp_restored"

    test_db.update_drawing_review(
        did,
        new_drawing_no="GX-TEST-777",
        new_status="confirmed",
        action="confirm",
        expected_version=rec3["version"],
    )
    summary_ok = organize_library_drawings(test_db, lib_id, org_root)
    assert summary_ok["organized_count"] == 1
    assert (org_root / "GX-TEST-777" / "GX-TEST-777_会签.pdf").is_file()
