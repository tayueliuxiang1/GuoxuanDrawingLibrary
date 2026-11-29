import math
import ezdxf
import pytest
from modules.profile_dimensions import analyze, for_ledger


def drawing(tmp_path, units=4, width="200mm", height="100mm", block=False):
    doc = ezdxf.new()
    doc.header["$INSUNITS"] = units
    doc.header["$MEASUREMENT"] = 0 if units in (1, 2) else 1
    m = doc.modelspace()
    m.add_lwpolyline([(0, 0), (100, 0), (100, 50), (0, 50)], close=True)
    if width is not None:
        m.add_linear_dim(base=(0, -10), p1=(0, 0), p2=(100, 0), angle=0, text=width)
    if height is not None:
        m.add_linear_dim(base=(-10, 0), p1=(0, 0), p2=(0, 50), angle=90, text=height)
    p = tmp_path / "profile.dxf"
    doc.saveas(p)
    return p


def test_explicit_mm_dimensions_use_displayed_values(tmp_path):
    ev = analyze(drawing(tmp_path))
    assert ev["width_mm"] == 200 and ev["height_mm"] == 100
    assert "最大值" in ev["source"]


def test_geometrically_closed_polyline_beats_inner_hole_without_closed_flag(tmp_path):
    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_lwpolyline([(0, 0), (92.3, 0), (92.3, 59), (0, 59), (0, 0.00000008)])
    model.add_lwpolyline([(2, 15), (28, 15), (28, 38), (2, 38)], close=True)
    model.add_linear_dim(base=(0, -12), p1=(0, 4), p2=(92.3, 20), angle=0).render()
    model.add_linear_dim(base=(-10, 0), p1=(1, 0), p2=(3, 59), angle=90).render()
    model.add_linear_dim(base=(-3, 15), p1=(2, 15), p2=(2, 38), angle=90).render()
    path = tmp_path / "profile.dxf"
    doc.saveas(path)

    evidence = analyze(path, frame=(-20, -25, 120, 80), title=(0, 12, 91, 44), title_is_hint=True)
    assert (evidence["width_mm"], evidence["height_mm"]) == (92.3, 59)
    assert evidence["subject_bbox"] == [0, 0, 92.3, 59]
    assert evidence["profile_image_verified"] and evidence["section_preview_ready"]


def test_shared_source_dimensions_are_scoped_to_each_split_drawing(tmp_path):
    path = drawing(tmp_path, width="200mm", height="100mm")
    doc = ezdxf.readfile(path)
    model = doc.modelspace()
    model.add_lwpolyline([(500,0),(600,0),(600,50),(500,50)],close=True)
    model.add_linear_dim(base=(500, -10), p1=(500, 0), p2=(600, 0), angle=0, text="900mm")
    model.add_linear_dim(base=(490, 0), p1=(500, 0), p2=(500, 50), angle=90, text="300mm")
    doc.saveas(path)

    first = analyze(path, clip=(-30, -30, 130, 80))
    second = analyze(path, clip=(470, -30, 630, 80))
    assert (first['width_mm'], first['height_mm']) == (200, 100)
    assert (second['width_mm'], second['height_mm']) == (900, 300)
    assert first['selected_annotations']['width_mm']['p1'] == [0, 0]
    assert second['selected_annotations']['width_mm']['p1'] == [500, 0]
    note = for_ledger({'recognition_evidence': {'profile_dimensions': first}})['note']
    assert '总宽 200.0 mm' in note and '已按图面标注核实' in note
    assert '端点' not in note  # 展示层不输出超长端点坐标


@pytest.mark.parametrize("units", [0, 1, 4, 6])
def test_native_annotations_are_always_mm(tmp_path, units):
    ev = analyze(drawing(tmp_path, units, "<>", "<>"))
    # 硬规则：数值不随 $INSUNITS 换算；原生量测 100/50 直接按 mm 记录。
    assert ev["width_mm"] == 100 and ev["height_mm"] == 50
    assert ev.get("unit_policy") == "all_mm_v1"


def test_unknown_units_numeric_annotations_are_mm(tmp_path):
    ev = analyze(drawing(tmp_path, 0, "200", "100"))
    assert ev["width_mm"] == 200 and ev["height_mm"] == 100
    assert not ev.get("assumed_mm_axes")


def test_non_mm_suffix_is_not_converted(tmp_path):
    ev = analyze(drawing(tmp_path, 1, "2in", "3cm"))
    assert ev["width_mm"] == 2 and ev["height_mm"] == 3
    assert not ev.get("assumed_mm_axes")


def test_one_annotation_does_not_invent_other_dimension(tmp_path):
    ev = analyze(drawing(tmp_path, width="200mm", height=None))
    assert ev["width_mm"] == 200 and ev["height_mm"] is None


def test_paperspace_is_not_model_size(tmp_path):
    ev = analyze(drawing(tmp_path), "Layout1")
    assert ev["width_mm"] is None and "视口" in ev["reason"]


def test_unmeasured_decoration_does_not_hide_unique_dimensioned_profile(tmp_path):
    p = drawing(tmp_path)
    doc = ezdxf.readfile(p)
    doc.modelspace().add_circle((300, 300), 20)
    doc.saveas(p)
    ev = analyze(p)
    assert ev['width_mm']==200 and ev['height_mm']==100
    assert ev['subject_verified']


def test_missing_evidence_stays_blank():
    result = for_ledger({})
    assert result["width_mm"] is None and "待核对" in result["note"]


def test_explicit_axis_annotations_do_not_require_shared_contour_scale(tmp_path):
    ev = analyze(drawing(tmp_path, width="200mm", height="50mm"))
    assert ev["width_mm"] == 200 and ev["height_mm"] == 50


def test_each_axis_uses_largest_valid_annotation_only(tmp_path):
    p = drawing(tmp_path, width="200mm", height="100mm")
    doc = ezdxf.readfile(p)
    m = doc.modelspace()
    m.add_linear_dim(base=(0, -20), p1=(10, 10), p2=(80, 10), angle=0, text="350mm")
    m.add_linear_dim(base=(-20, 0), p1=(20, 5), p2=(20, 40), angle=90, text="150mm")
    m.add_linear_dim(base=(0, -30), p1=(-100, 0), p2=(200, 0), angle=0, text="9000mm")
    m.add_linear_dim(base=(0, -40), p1=(10, 10), p2=(80, 40), angle=45, text="8000mm")
    m.add_text("999999", dxfattribs={"insert": (50, 25)})
    hidden = doc.layers.new("hidden-dims")
    hidden.off()
    m.add_linear_dim(
        base=(0, -50),
        p1=(0, 0),
        p2=(100, 0),
        angle=0,
        text="7000mm",
        dxfattribs={"layer": "hidden-dims"},
    )
    doc.saveas(p)
    ev = analyze(p)
    assert ev["width_mm"] == 350 and ev["height_mm"] == 150


def test_old_contour_cache_is_not_used_without_dimension_rule():
    assert for_ledger(
        {
            "recognition_evidence": {
                "profile_dimensions": {
                    "schema": 1,
                    "width_mm": 999,
                    "height_mm": 888,
                }
            }
        }
    )["width_mm"] is None


def test_native_section_region_keeps_holes_and_line_geometry(tmp_path):
    from modules.profile_dimensions import render_section

    p = drawing(tmp_path)
    doc = ezdxf.readfile(p)
    doc.modelspace().add_circle((50, 25), 10)
    doc.saveas(p)
    evidence = analyze(p, frame=[-100, -100, 200, 150], title=[150, -100, 200, -50])
    assert evidence["profile_image_verified"] is True
    assert evidence['profile_bbox']==[0,0,100,50]
    image_path = tmp_path / "section.png"
    assert render_section({"recognition_evidence": {"profile_dimensions": evidence}}, image_path) is None
    doc.modelspace().add_line((10, 10), (80, 40))
    doc.saveas(p)
    evidence = analyze(p, frame=[-100, -100, 200, 150], title=[150, -100, 200, -50])
    assert evidence["profile_image_verified"] is True
    assert render_section({"recognition_evidence": {"profile_dimensions": evidence}}, tmp_path / "unsafe.png") is None


def test_open_profile_uses_largest_valid_annotations_without_inventing_section(tmp_path):
    doc = ezdxf.new()
    doc.units = 4
    m = doc.modelspace()
    m.add_line((10, 30), (110, 30))
    m.add_line((110, 30), (110, 90))
    m.add_linear_dim(base=(0, 15), p1=(10, 30), p2=(110, 30), angle=0, text="<>%%P0.3")
    m.add_linear_dim(base=(0, 10), p1=(10, 35), p2=(60, 35), angle=0, text="50mm")
    m.add_linear_dim(base=(0, 0), p1=(110, 30), p2=(110, 90), angle=90, text="60mm")
    m.add_linear_dim(base=(0, 0), p1=(10, 2), p2=(180, 2), angle=0, text="999mm")
    p = tmp_path / "open.dxf"
    doc.saveas(p)
    ev = analyze(p, frame=(0, 0, 200, 120), clip=(0, 0, 200, 120), title=(0, 0, 200, 20))
    assert ev["width_mm"] == 100 and ev["height_mm"] == 60
    assert not ev.get("profile_image_verified")


def test_annotation_maxima_are_raw_mm_values(tmp_path):
    ev = analyze(drawing(tmp_path, units=0, width="200", height="100"))
    assert ev["annotation_maxima"] == {"width_mm": 200, "height_mm": 100}
    assert not ev.get("assumed_mm_axes")


def test_for_ledger_preserves_old_maxima_as_reference_only():
    ev = {
        "schema": 1,
        "dimension_rule": "max_valid_distances_mm_v1",
        "width_mm": 27,
        "height_mm": 76,
        "source": "有效水平/竖直距离最大值（mm）",
    }
    result = for_ledger({"recognition_evidence": {"profile_dimensions": ev}})
    assert result['width_mm'] is None and result['height_mm'] is None
    assert result['reference_values']=={'width_mm':27,'height_mm':76}
    assert '不自动填入' in result['note']


def test_explicit_units_do_not_change_values(tmp_path):
    ev = analyze(drawing(tmp_path, units=1, width="2in", height="3cm"))
    assert ev["width_mm"] == 2 and ev["height_mm"] == 3
    assert not ev.get("assumed_mm_axes")


def test_inner_drawing_border_line_loop_is_excluded(tmp_path):
    doc = ezdxf.new()
    m = doc.modelspace()
    # Outer frame (0..220, 0..150) and inner sheet border 93%x95% inside it
    for x1, y1, x2, y2 in [
        (8, 4, 212, 4), (212, 4, 212, 146), (212, 146, 8, 146), (8, 146, 8, 4),
    ]:
        m.add_line((x1, y1), (x2, y2))
    # Actual profile inside upper canvas
    m.add_lwpolyline([(80, 90), (126.5, 90), (126.5, 110), (80, 110)], close=True)
    m.add_linear_dim(base=(80, 82), p1=(80, 90), p2=(126.5, 90), angle=0, text="46.5").render()
    m.add_linear_dim(base=(74, 90), p1=(80, 90), p2=(80, 110), angle=90, text="20").render()
    p = tmp_path / "inner_border.dxf"
    doc.saveas(p)
    ev = analyze(p, frame=(0, 0, 220, 150), clip=(0, 0, 220, 150), title=(8, 4, 212, 75))
    assert ev["subject_verified"] is True
    assert ev["subject_bbox"] == pytest.approx([80, 90, 126.5, 110])
    assert (ev["width_mm"], ev["height_mm"]) == (46.5, 20.0)


def test_cad_arc_line_micro_jitter_closes_profile(tmp_path):
    doc = ezdxf.new()
    m = doc.modelspace()
    # Simulate 3e-5 ARC trig rounding offset between ARC endpoints and vertical LINEs
    m.add_line((1.0, 0.00003), (84.0, 0.00003))
    m.add_arc(center=(84.0, 1.0), radius=1.0, start_angle=270, end_angle=360)
    m.add_line((85.0, 1.00003), (85.0, 95.0))
    m.add_line((85.0, 95.0), (0.0, 95.0))
    m.add_line((0.0, 95.0), (0.0, 1.00003))
    m.add_arc(center=(1.0, 1.0), radius=1.0, start_angle=180, end_angle=270)
    m.add_linear_dim(base=(0, -5), p1=(0, 1.0), p2=(85, 1.0), angle=0, text="85").render()
    m.add_linear_dim(base=(-6, 0), p1=(0, 0.00003), p2=(0, 95.0), angle=90, text="95").render()
    p = tmp_path / "jitter_arc.dxf"
    doc.saveas(p)
    ev = analyze(p, frame=(-50, -50, 200, 200), clip=(-50, -50, 200, 200))
    assert ev["subject_verified"] is True
    assert ev["profile_image_verified"] is True
    assert (ev["width_mm"], ev["height_mm"]) == (85.0, 95.0)


def test_radial_and_partial_anchor_tiebreaker_beats_decoration(tmp_path):
    doc = ezdxf.new()
    m = doc.modelspace()
    # Unmeasured title-block cell + unmeasured 6mm projection triangle
    m.add_lwpolyline([(10, 5), (90, 5), (90, 30), (10, 30)], close=True)
    m.add_lwpolyline([(120, 100), (126, 100), (123, 106)], close=True)
    # Truncated circular body anchored by radial + partial centerline linear dim
    m.add_arc(center=(60, 75), radius=12.5, start_angle=40.5, end_angle=319.5)
    c_sp = (60 + 12.5 * math.cos(math.radians(40.5)), 75 + 12.5 * math.sin(math.radians(40.5)))
    c_ep = (60 + 12.5 * math.cos(math.radians(319.5)), 75 + 12.5 * math.sin(math.radians(319.5)))
    m.add_line(c_ep, c_sp)
    m.add_circle((60, 75), 7.0)
    m.add_linear_dim(base=(60, 58), p1=(60, 59), p2=(c_ep[0], c_ep[1]), angle=0, text="9.5").render()
    p = tmp_path / "radial_partial.dxf"
    doc.saveas(p)
    ev = analyze(p, frame=(0, 0, 140, 120), clip=(0, 0, 140, 120), title=(5, 2, 130, 45))
    assert ev["section_preview_ready"] is True
    assert ev["subject_bbox"][1] >= 60 and ev["subject_bbox"][2] <= 75
