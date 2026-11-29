"""截面图宽松出图判据回归：档1（免闭合面域）+ 档2（多候选取端点覆盖最多）。

核心契约：section_preview_ready 只放宽出图；严格填表链路（subject_verified /
selected_annotations / 宽高）必须保持原样。
"""
from __future__ import annotations

from pathlib import Path

import ezdxf

from modules.profile_dimensions import analyze, for_ledger
from modules.section_preview import _section_crop_evidence, crop_cached_cad_preview


def _two_profiles(tmp_path, *, dimension_on_second=True):
    """图框内两个独立闭合轮廓，尺寸端点只落在第二个上。"""
    doc = ezdxf.new()
    doc.header["$INSUNITS"] = 4
    m = doc.modelspace()
    m.add_lwpolyline([(0, 0), (40, 0), (40, 20), (0, 20)], close=True)
    m.add_lwpolyline([(100, 0), (200, 0), (200, 50), (100, 50)], close=True)
    if dimension_on_second:
        m.add_linear_dim(base=(100, -10), p1=(100, 0), p2=(200, 0), angle=0, text="100mm")
        m.add_linear_dim(base=(90, 0), p1=(100, 0), p2=(100, 50), angle=90, text="50mm")
    path = tmp_path / "two.dxf"
    doc.saveas(path)
    return path


def test_relaxed_ready_is_true_when_subject_unique_even_without_closed_region(tmp_path):
    """档1：主体唯一即可出图，不再要求闭合面域吻合。"""
    doc = ezdxf.new()
    doc.header["$INSUNITS"] = 4
    m = doc.modelspace()
    # 只有 LINE 拼的连通轮廓，没有 LWPOLYLINE/HATCH 闭合面域
    pts = [(0, 0), (100, 0), (100, 50)]
    for a, b in zip(pts, pts[1:]):
        m.add_line(a, b)
    m.add_linear_dim(base=(50, -10), p1=(0, 0), p2=(100, 0), angle=0, text="100mm")
    path = tmp_path / "open_profile.dxf"
    doc.saveas(path)
    ev = analyze(str(path))
    assert ev.get("subject_verified") is True
    assert ev.get("section_preview_ready") is True
    assert ev.get("section_preview_bbox")
    assert ev.get("section_subject_basis") == "唯一主体"


def test_two_candidates_pick_the_one_covered_by_dimension_endpoints(tmp_path):
    """档2：尺寸端点落在第二个轮廓上，宽松主体应选第二个。"""
    path = _two_profiles(tmp_path)
    ev = analyze(str(path))
    # 严格链路此时可能已用端点支撑收敛到唯一主体（这是合理行为）。
    # 档2 要验证的是：即便有多个候选，择主函数也按端点覆盖选，而不随机。
    from modules.profile_dimensions import select_preview_subject
    import ezdxf
    doc = ezdxf.readfile(str(path))
    candidates = [[0, 0, 40, 20], [100, 0, 200, 50]]
    chosen, basis = select_preview_subject(candidates, list(doc.modelspace()))
    assert basis == "尺寸端点择主"
    assert chosen and chosen[0] >= 90  # 选第二个轮廓，端点覆盖更多
    assert ev.get("section_preview_ready") is True


def test_multiple_unresolved_profiles_do_not_produce_an_arbitrary_section(tmp_path):
    path = _two_profiles(tmp_path, dimension_on_second=False)
    evidence = analyze(path)
    assert not evidence['subject_verified']
    assert not evidence['section_preview_ready']
    assert _section_crop_evidence(evidence) == (None, None)


def test_outer_dimensions_and_crop_come_from_filled_profile_not_its_cells(tmp_path):
    from modules.section_preview import section_matches_dimensions

    doc = ezdxf.new()
    model = doc.modelspace()
    outer = [(0, 0), (149, 0), (149, 15.7), (0, 15.7)]
    hatch = model.add_hatch()
    hatch.paths.add_polyline_path(outer, is_closed=True, flags=1)
    for x in (10, 30, 50):
        hole = [(x, 2), (x+11, 2), (x+11, 13.5), (x, 13.5)]
        hatch.paths.add_polyline_path(hole, is_closed=True, flags=0)
        model.add_lwpolyline(hole, close=True)
        model.add_linear_dim(base=(x, 18), p1=(x, 2), p2=(x+11, 2), angle=0, text='11').render()
        model.add_linear_dim(base=(x-2, 2), p1=(x, 2), p2=(x, 13.5), angle=90, text='11.5').render()
    model.add_linear_dim(base=(0, -10), p1=(0, 1), p2=(149, 1), angle=0, text='149%%p0.3').render()
    model.add_linear_dim(base=(-8, 0), p1=(1, 0), p2=(1, 15.7), angle=90, text='15.7%%p0.1').render()
    path = tmp_path / 'multi-cavity.dxf'
    doc.saveas(path)
    evidence = analyze(path)
    assert evidence['subject_bbox'] == [0, 0, 149, 15.7]
    assert (evidence['width_mm'], evidence['height_mm']) == (149, 15.7)
    crop, _ = _section_crop_evidence(evidence)
    assert crop[0] < 0 and crop[2] > 149 and crop[1] < -10
    assert not section_matches_dimensions({'crop_bbox':[10, 2, 21, 13.5]}, evidence)
    assert section_matches_dimensions({'crop_bbox':crop}, evidence)


def test_section_crop_evidence_prefers_relaxed_then_falls_back():
    """消费端优先读宽松字段；旧证据无新字段时回退严格判据。"""
    relaxed = {
        "section_preview_ready": True,
        "section_preview_bbox": [1, 2, 3, 4],
        "profile_image_verified": False,
        "annotation_bbox": [10, 20, 30, 40],
    }
    crop, source = _section_crop_evidence(relaxed)
    assert crop == [1, 2, 3, 4] and source == "section_preview_bbox"

    legacy = {"profile_image_verified": True, "annotation_bbox": [10, 20, 30, 40]}
    crop, source = _section_crop_evidence(legacy)
    assert crop == [10, 20, 30, 40] and source == "annotation_bbox"

    none = {"profile_image_verified": False}
    assert _section_crop_evidence(none) == (None, None)


def test_crop_cached_preview_uses_relaxed_bbox(tmp_path):
    """实际裁剪路径也走宽松 bbox，且保留 crop_source 证据。"""
    from PIL import Image
    from core.hashing import sha256_file

    dwg = tmp_path / "part.dwg"
    dwg.write_bytes(b"SYNTHETIC DWG")
    preview = tmp_path / "preview.png"
    from PIL import ImageDraw
    image = Image.new("RGB", (400, 400), "white")
    draw = ImageDraw.Draw(image)
    for x in range(20, 400, 40):
        draw.line((x, 0, x, 400), fill="black", width=2)
    draw.rectangle((120, 120, 200, 200), outline="black", width=2)
    image.save(preview)
    # 宽松 bbox 指向右下角小区域，严格 bbox 指向左上角；应裁右下
    dims = {
        "section_preview_ready": True,
        "section_preview_bbox": [120, 120, 200, 200],
        "profile_image_verified": True,
        "annotation_bbox": [0, 0, 80, 80],
    }
    row = {
        "official_file_path": str(dwg),
        "derived_sha256": sha256_file(dwg),
        "section_image_path": str(preview),
    }
    meta = {
        "frame_bbox": [0, 0, 200, 200],
        "frame_norm_bbox": [0, 0, 1, 1],
        "recognition_evidence": {"preview_sha256": sha256_file(preview), "profile_dimensions": dims},
    }
    descriptor = crop_cached_cad_preview(row, meta, tmp_path / "section.png")
    assert descriptor and descriptor["crop_source"] == "section_preview_bbox"
    assert descriptor["crop_bbox"] == [120, 120, 200, 200]

def test_outer_outline_with_two_overall_dimensions_supersedes_annotated_hole(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (160, 0), (160, 100), (0, 100)], close=True)
    model.add_lwpolyline([(25, 20), (75, 20), (75, 40), (25, 40)], close=True)
    for length, height, x, y in ((160, 100, 0, 0), (50, 20, 25, 20)):
        model.add_linear_dim(base=(x, y-5), p1=(x, y), p2=(x+length,y), angle=0).render()
        model.add_linear_dim(base=(x-5, y), p1=(x, y), p2=(x,y+height), angle=90).render()
    path = tmp_path / 'outer-and-hole.dxf'
    doc.saveas(path)
    result = analyze(path)
    assert result['subject_bbox'] == [0, 0, 160, 100]
    assert (result['width_mm'], result['height_mm']) == (160, 100)
