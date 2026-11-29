"""Milestone 2 单元测试与 DXF/Exporter 集成测试：空间格网重建、不规则图框、Paper/Model 共存、无框互证与同源去重。"""

from __future__ import annotations

from pathlib import Path

import ezdxf
import pytest

from modules.cad_parser import (
    ATTRIBUTE_SHEET_METHOD,
    compute_cluster_min_gap,
    detect_frameless_clusters,
    detect_frames_in_layout,
    detect_model_sheet_regions,
)
from modules.drawing_identity import extract_candidates_from_text_items, resolve_drawing_identity
from modules.dxf_splitter import DxfSplitter
from modules.split_exporter import finalize_and_export_batch


@pytest.mark.parametrize("horizontal", [False, True])
def test_attribute_sheet_boundaries_ignore_profile_rectangles(tmp_path, horizontal):
    doc = ezdxf.new("R2018")
    model = doc.modelspace()
    data_block = doc.blocks.new("Drawing data")
    data_block.add_attdef("产品型号", (8, 3), height=3)
    data_block.add_attdef("客户型号", (110, 118), height=3)
    for i in range(3):
        x, y = (i * 160, 0) if horizontal else (0, i * 135)
        model.add_blockref(data_block.name, (x, y)).add_auto_attribs(
            {"产品型号": f"GX-P{i + 1}", "客户型号": f"CT100{i + 1}"}
        )
        model.add_lwpolyline([(x+20, y+30), (x+110, y+30), (x+110, y+90), (x+20, y+90)], close=True)
        model.add_text("技术要求", dxfattribs={"insert": (x+5, y+100), "height": 3})
    assert len(detect_frames_in_layout(model, "Model")) == 3
    frames, regions = detect_model_sheet_regions(model)
    assert not frames and len(regions) == 3
    assert {region.detection_method for region in regions} == {ATTRIBUTE_SHEET_METHOD}

    path = tmp_path / "batch.dxf"
    doc.saveas(path)
    units, _ = DxfSplitter().split_file(path, tmp_path / "staging")
    assert {unit.recognition_evidence["top_candidate_no"] for unit in units} == {"GX-P1", "GX-P2", "GX-P3"}
    for unit in units:
        exported = ezdxf.readfile(unit.output_file_path).modelspace()
        assert len(exported.query("INSERT")) == 1
        assert len(exported.query("LWPOLYLINE")) == 1
        assert len(exported.query("TEXT")) == 1
        assert any(c.source_type == "cad_attribute" and "产品型号" in c.evidence_text for c in unit.candidates)
        assert all(not c.normalized_value.startswith("CT100") for c in unit.candidates)

    from core.agent.reviewer import IndependentDrawingReviewer
    reviewer = IndependentDrawingReviewer(None, None)
    audit = dict(dxf_path=path, display_name=path.name, src_filtered=[])
    assert not reviewer._inspect_dxf_coverage(src_units=units, **audit)[0]
    assert reviewer._inspect_dxf_coverage(src_units=units[:-1], **audit)[0]

    # Without whitespace, the inference must not cut through a connecting entity.
    end = (len(regions) * 160, 10) if horizontal else (10, len(regions) * 135)
    model.add_line((10, 10), end)
    assert not any(region.detection_method == ATTRIBUTE_SHEET_METHOD
                   for region in detect_model_sheet_regions(model)[1])


def test_attribute_sheet_keeps_real_outer_frames():
    doc = ezdxf.new("R2018")
    model = doc.modelspace()
    data_block = doc.blocks.new("Drawing data")
    data_block.add_attdef("产品型号", (15, 15), height=3)
    data_block.add_attdef("客户型号", (110, 118), height=3)
    for i, y in enumerate((0, 175)):
        model.add_blockref(data_block.name, (0, y)).add_auto_attribs(
            {"产品型号": f"GX-P{i + 1}", "客户型号": f"CT100{i + 1}"}
        )
        model.add_lwpolyline([(0,y), (150,y), (150,y+145), (0,y+145)], close=True)
    frames, inferred = detect_model_sheet_regions(model)
    assert len(frames) == 2 and not inferred


def _add_grid_table(
    target,
    *,
    x0: float,
    y0: float,
    col_widths: list[float],
    row_heights: list[float],
) -> None:
    """在指定空间或块中绘制正交格网线段。"""
    xs = [x0]
    for cw in col_widths:
        xs.append(xs[-1] + cw)
    ys = [y0]
    for rh in row_heights:
        ys.append(ys[-1] + rh)

    for y in ys:
        target.add_line((xs[0], y), (xs[-1], y))
    for x in xs:
        target.add_line((x, ys[0]), (x, ys[-1]))


def test_m2_bottom_left_grid_ignores_tolerance_table_and_handle_order(tmp_path: Path) -> None:
    """验证左下角非默认位置标题栏 2D 格网精确重建，隔离顶部公差表且完全无视句柄倒序。"""
    def _build_dxf(reverse_handles: bool, path: Path):
        doc = ezdxf.new("R2018")
        msp = doc.modelspace()
        # 外框 [0, 0, 500, 350]
        msp.add_lwpolyline([(0, 0), (500, 0), (500, 350), (0, 350)], close=True)

        # 底部左侧真正标题栏格网 [10, 10, 190, 70] (远离默认右下 ROI [240..500])
        _add_grid_table(msp, x0=10.0, y0=10.0, col_widths=[60.0, 60.0, 60.0], row_heights=[20.0, 20.0, 20.0])
        # 右上角公差干扰表 [320, 260, 490, 340]
        _add_grid_table(msp, x0=320.0, y0=260.0, col_widths=[55.0, 55.0, 60.0], row_heights=[25.0, 25.0, 30.0])

        texts = [
            ("未注公差", (345.0, 325.0)),
            ("未注壁厚±0.2", (400.0, 295.0)),
            ("图    号", (35.0, 58.0)),
            ("材    料", (95.0, 58.0)),
            ("图    名", (155.0, 58.0)),
            ("GX-BL-501", (35.0, 38.0)),
            ("6061-T6", (95.0, 38.0)),
            ("电池托盘左纵梁型材", (155.0, 38.0)),
            ("比例 1:1", (35.0, 18.0)),
            ("制图 张三", (95.0, 18.0)),
        ]
        if reverse_handles:
            # 倒序且在标签与真值间插入干扰文字，测试完全免疫句柄序
            texts = [
                ("比例 1:1", (35.0, 18.0)),
                ("GX-BL-501", (35.0, 38.0)),
                ("图    名", (155.0, 58.0)),
                ("6061-T6", (95.0, 38.0)),
                ("图    号", (35.0, 58.0)),
                ("材    料", (95.0, 58.0)),
                ("电池托盘左纵梁型材", (155.0, 38.0)),
                ("未注公差", (345.0, 325.0)),
                ("未注壁厚±0.2", (400.0, 295.0)),
                ("制图 张三", (95.0, 18.0)),
            ]
        for txt, pt in texts:
            msp.add_text(txt, dxfattribs={"insert": pt, "height": 4.0})
        doc.saveas(path)
        units, _ = DxfSplitter().split_file(path, path.parent / f"st_{path.stem}")
        assert len(units) == 1
        return units[0]

    u_fwd = _build_dxf(False, tmp_path / "bl_fwd.dxf")
    u_rev = _build_dxf(True, tmp_path / "bl_rev.dxf")

    for u in (u_fwd, u_rev):
        assert u.confirmed_drawing_no == "GX-BL-501"
        assert u.review_status == "auto_confirmed"
        grid = u.recognition_evidence["title_block_grid"]
        assert grid["grid_found"] is True
        assert grid["grid_bbox"][2] < 210.0  # 精确定位左下角，未选右下或公差表
        assert grid["cell_pairs_count"] >= 1
        assert any("空间格网邻格" in c.evidence_text for c in u.candidates)


def test_m2_irregular_closed_frames_detected_and_small_profiles_excluded() -> None:
    """验证缺角斜切闭环图框与 L 形闭合外框可被识别，且小型零件封闭断面不会被误判为图框。"""
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

    # 1. L 形多边形闭合图框（6 顶点，包围盒 420x300，面积比 ~0.68 >= 0.45）
    msp.add_lwpolyline(
        [(0, 0), (420, 0), (420, 180), (260, 180), (260, 300), (0, 300)],
        close=True,
    )
    # 2. 切角八边形闭合图框（包围盒 300x210）
    msp.add_lwpolyline(
        [(520, 15), (790, 0), (805, 195), (535, 210)],
        close=True,
    )
    # 3. 干扰型材封闭小断面（30x25，太小不应视为图框）
    msp.add_lwpolyline([(120, 100), (150, 100), (150, 125), (120, 125)], close=True)

    frames = detect_frames_in_layout(msp, "Model")
    assert len(frames) == 2
    methods = {f.detection_method for f in frames}
    assert "lwpolyline_irregular_poly" in methods


def test_m2_same_row_part_split_and_reference_suppression() -> None:
    """验证同行“图号+零件名称”拆分，参考/借用图号降权避免误判冲突，以及真正双强竞争保持待审。"""
    items_ref = [
        {"text": "图号: GX-MAIN-301 固定支架", "in_title_block": True, "source_type": "cad_text"},
        {"text": "参考图号: GX-REF-100", "in_title_block": False, "source_type": "cad_text"},
        {"text": "借用件: GX-BORROW-200", "in_title_block": True, "source_type": "cad_text"},
    ]
    cands = extract_candidates_from_text_items(items_ref, default_source_type="cad_text")
    dec = resolve_drawing_identity(cands, all_texts=[it["text"] for it in items_ref], text_items=items_ref)
    assert dec.confirmed_drawing_no == "GX-MAIN-301"
    assert dec.review_status == "auto_confirmed"
    assert "conflict_candidates" not in dec.anomaly_flags
    assert dec.evidence["extracted_title"] == "固定支架"

    main_c = next(c for c in dec.candidates if c.normalized_value == "GX-MAIN-301")
    assert main_c.part_name == "固定支架"
    ref_c = next(c for c in dec.candidates if c.normalized_value == "GX-REF-100")
    borrow_c = next(c for c in dec.candidates if c.normalized_value == "GX-BORROW-200")
    assert ref_c.confidence <= 0.45 and "参考/借用降权" in ref_c.evidence_text
    assert borrow_c.confidence <= 0.45 and "参考/借用降权" in borrow_c.evidence_text

    # 同等权重真正冲突必须拦截进人工审核
    items_conf = [
        {"text": "图号: GX-A-101", "in_title_block": True, "source_type": "cad_text"},
        {"text": "图号: GX-B-202", "in_title_block": True, "source_type": "cad_text"},
    ]
    dec_conf = resolve_drawing_identity(
        extract_candidates_from_text_items(items_conf, default_source_type="cad_text"),
        all_texts=[it["text"] for it in items_conf],
        text_items=items_conf,
    )
    assert dec_conf.review_status == "pending_review"
    assert "conflict_candidates" in dec_conf.anomaly_flags


def test_m2_paperspace_note_filtering_and_coexistence(tmp_path: Path) -> None:
    """验证纯附注型 PaperSpace 自动过滤不误跳 ModelSpace，且真实独立图纸可在两空间共存拆分。"""
    # A. PaperSpace 仅放 2 条附注说明 + ModelSpace 有 2 个真图框
    doc_a = ezdxf.new("R2018")
    note_lay = doc_a.layouts.new("NoteOnlyLayout")
    note_lay.add_text("注：表面氧化膜厚>=15um", dxfattribs={"insert": (10, 10), "height": 4})
    note_lay.add_text("未注公差按GB/T1804-m", dxfattribs={"insert": (10, 20), "height": 4})
    msp_a = doc_a.modelspace()
    msp_a.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp_a.add_text("图号: GX-MS-101", dxfattribs={"insert": (300, 25), "height": 5})
    msp_a.add_lwpolyline([(500, 0), (920, 0), (920, 297), (500, 297)], close=True)
    msp_a.add_text("图号: GX-MS-102", dxfattribs={"insert": (800, 25), "height": 5})

    pa = tmp_path / "ps_note_only.dxf"
    doc_a.saveas(pa)
    units_a, filt_a = DxfSplitter().split_file(pa, tmp_path / "st_a")
    assert {u.confirmed_drawing_no for u in units_a} == {"GX-MS-101", "GX-MS-102"}
    assert any(f["location"] == "Layout:NoteOnlyLayout" and f["reason"] == "non_sheet_paper_layout" for f in filt_a)

    # B. PaperSpace 有真实独立图纸 GX-PS-201 + ModelSpace 也有独立图纸 GX-MS-202 共存
    doc_b = ezdxf.new("R2018")
    sheet_lay = doc_b.layouts.new("Sheet_PS")
    sheet_lay.add_lwpolyline([(0, 0), (297, 0), (297, 210), (0, 210)], close=True)
    sheet_lay.add_text("图号: GX-PS-201", dxfattribs={"insert": (180, 25), "height": 5})
    msp_b = doc_b.modelspace()
    msp_b.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    msp_b.add_text("图号: GX-MS-202", dxfattribs={"insert": (300, 25), "height": 5})

    pb = tmp_path / "ps_ms_coexist.dxf"
    doc_b.saveas(pb)
    units_b, _ = DxfSplitter().split_file(pb, tmp_path / "st_b")
    assert {u.confirmed_drawing_no for u in units_b} == {"GX-PS-201", "GX-MS-202"}


def test_m2_dxf_frameless_grid_confirmation_vs_overlap_and_sketch_blocking(tmp_path: Path) -> None:
    """验证 DXF 无框多簇基于 2D 标题栏格网与簇间距选择性确认，交错重叠簇与极简草图均拦截。"""
    # 1. 清晰分离的 2 个无框图纸簇（各带嵌套块 2D 标题栏表格）
    doc_ok = ezdxf.new("R2018")
    blk_tb = doc_ok.blocks.new(name="COMPACT_TB")
    _add_grid_table(blk_tb, x0=0.0, y0=0.0, col_widths=[45.0, 55.0], row_heights=[16.0, 16.0])
    blk_tb.add_text("名称", dxfattribs={"insert": (8.0, 20.0), "height": 3.5})
    blk_tb.add_text("图号", dxfattribs={"insert": (8.0, 5.0), "height": 3.5})

    msp_ok = doc_ok.modelspace()
    for offset_x, code, part in [(0.0, "GX-FL-01", "左护板型材"), (320.0, "GX-FL-02", "右护板型材")]:
        # 非闭合零件轮廓线段 + 密集尺寸线（位于标题栏上方 13mm 内，形成完整单张无框图纸簇）
        for dy in (65.0, 80.0, 95.0, 110.0):
            msp_ok.add_line((offset_x + 15.0, dy), (offset_x + 125.0, dy))
        for dx in (20.0, 50.0, 80.0):
            msp_ok.add_line((offset_x + dx, 55.0), (offset_x + dx, 115.0))
        msp_ok.add_blockref("COMPACT_TB", (offset_x + 10.0, 10.0))
        msp_ok.add_text(part, dxfattribs={"insert": (offset_x + 62.0, 30.0), "height": 3.5})
        msp_ok.add_text(code, dxfattribs={"insert": (offset_x + 62.0, 15.0), "height": 3.5})

    p_ok = tmp_path / "fl_clusters_ok.dxf"
    doc_ok.saveas(p_ok)
    u_ok, _ = DxfSplitter().split_file(p_ok, tmp_path / "st_fl_ok")
    assert len(u_ok) == 2
    assert {u.confirmed_drawing_no for u in u_ok} == {"GX-FL-01", "GX-FL-02"}
    assert all(u.is_frameless is True and u.review_status == "auto_confirmed" for u in u_ok)
    assert all(u.recognition_evidence["frameless_grid_verified"] is True for u in u_ok)

    # 2. 交错重叠的无框两簇：实体局部间距 >25mm 被分开成 2 簇，但外包矩形明显重叠 (min_gap == 0 < 15)
    doc_ov = ezdxf.new("R2018")
    msp_ov = doc_ov.modelspace()
    # L 形簇 A：底边 [0..220, 0..35] + 左侧竖臂 [0..40, 50..220]
    _add_grid_table(msp_ov, x0=0.0, y0=0.0, col_widths=[50.0, 60.0, 60.0], row_heights=[15.0, 15.0])
    msp_ov.add_text("图号", dxfattribs={"insert": (10.0, 5.0), "height": 3.5})
    msp_ov.add_text("GX-OV-01", dxfattribs={"insert": (60.0, 5.0), "height": 3.5})
    for k in range(8):
        msp_ov.add_line((10.0, 42.0 + k * 20.0), (35.0, 52.0 + k * 20.0))
    # 嵌入 L 形右上凹槽的簇 B：[85..260, 75..230]（与 A 的边最近距离 45mm > 25mm）
    _add_grid_table(msp_ov, x0=90.0, y0=80.0, col_widths=[50.0, 60.0, 60.0], row_heights=[15.0, 15.0])
    msp_ov.add_text("图号", dxfattribs={"insert": (100.0, 85.0), "height": 3.5})
    msp_ov.add_text("GX-OV-02", dxfattribs={"insert": (150.0, 85.0), "height": 3.5})
    for k in range(6):
        msp_ov.add_line((95.0, 120.0 + k * 15.0), (240.0, 120.0 + k * 15.0))

    clusters_ov = detect_frameless_clusters(doc_ov.modelspace(), "Model")
    assert len(clusters_ov) == 2
    assert (compute_cluster_min_gap(clusters_ov) or 0.0) < 15.0

    p_ov = tmp_path / "fl_clusters_overlap.dxf"
    doc_ov.saveas(p_ov)
    u_ov, _ = DxfSplitter().split_file(p_ov, tmp_path / "st_fl_ov")
    assert len(u_ov) == 2
    assert all(u.review_status == "pending_review" and "frameless_uncertain" in u.anomaly_flags for u in u_ov)

    # 3. 极简无框草图（仅 1 条线段 + 1 段文字）绝不放行自动确认
    doc_sk = ezdxf.new("R2018")
    msp_sk = doc_sk.modelspace()
    msp_sk.add_line((0.0, 0.0), (120.0, 80.0))
    msp_sk.add_text("GX-DRAFT-901", dxfattribs={"insert": (20.0, 30.0), "height": 5.0})
    p_sk = tmp_path / "fl_sketch.dxf"
    doc_sk.saveas(p_sk)
    u_sk, _ = DxfSplitter().split_file(p_sk, tmp_path / "st_fl_sk")
    assert len(u_sk) == 1
    assert u_sk[0].is_frameless is True
    assert "frameless" in u_sk[0].anomaly_flags
    assert u_sk[0].review_status == "pending_review"


def test_m2_duplicate_same_source_twin_vs_cross_source_and_diff_content(tmp_path: Path) -> None:
    """验证同源近同孪生重号保主图确认+影子留痕，与跨源/异内容冲突全进待审并保留预选图号。"""
    splitter = DxfSplitter()
    st = tmp_path / "staging"

    # A. 同一源 DXF 内两个近同孪生图框 GX-TWIN-01，右侧 Frame2 多了 2 条实体标注
    d_twin = ezdxf.new("R2018")
    m = d_twin.modelspace()
    for ox, extra_dims in [(0.0, 0), (520.0, 2)]:
        m.add_lwpolyline([(ox, 0), (ox + 420, 0), (ox + 420, 297), (ox, 297)], close=True)
        _add_grid_table(m, x0=ox + 260.0, y0=0.0, col_widths=[70.0, 90.0], row_heights=[25.0, 25.0])
        m.add_text("图号", dxfattribs={"insert": (ox + 280.0, 12.0), "height": 4.0})
        m.add_text("GX-TWIN-01", dxfattribs={"insert": (ox + 350.0, 12.0), "height": 4.0})
        m.add_text("材料 6061-T6", dxfattribs={"insert": (ox + 350.0, 36.0), "height": 4.0})
        for k in range(extra_dims):
            dim = m.add_linear_dim(base=(ox + 100.0, 160.0 + k * 20.0), p1=(ox + 60.0, 120.0), p2=(ox + 160.0, 120.0))
            dim.render()
    p_twin = tmp_path / "same_source_twin.dxf"
    d_twin.saveas(p_twin)

    # B. 同源但实质内容完全不同（text_jaccard < 0.85）的双版本竞争 GX-VER-03
    d_diff = ezdxf.new("R2018")
    md = d_diff.modelspace()
    md.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    md.add_text("图号: GX-VER-03", dxfattribs={"insert": (300, 25), "height": 4.0})
    md.add_text("旧版结构 6063-T5 右门框", dxfattribs={"insert": (80, 150), "height": 4.0})
    md.add_lwpolyline([(500, 0), (920, 0), (920, 297), (500, 297)], close=True)
    md.add_text("图号: GX-VER-03", dxfattribs={"insert": (800, 25), "height": 4.0})
    md.add_text("新版加强筋 6005-T6 前纵梁总成 V2.0 表面喷涂", dxfattribs={"insert": (580, 150), "height": 4.0})
    p_diff = tmp_path / "same_source_diff_content.dxf"
    d_diff.saveas(p_diff)

    u_twin, _ = splitter.split_file(p_twin, st)
    u_diff, _ = splitter.split_file(p_diff, st)
    batch = finalize_and_export_batch("m2_dup_test", tmp_path / "run_dup", u_twin + u_diff, [])

    twins = [u for u in batch.units if u.original_filename == "same_source_twin.dxf"]
    assert len(twins) == 2
    prim = [u for u in twins if u.recognition_evidence.get("duplicate_role") == "primary_canonical"]
    shad = [u for u in twins if u.recognition_evidence.get("duplicate_role") == "shadow_duplicate"]
    assert len(prim) == 1 and len(shad) == 1
    assert prim[0].confirmed_drawing_no == "GX-TWIN-01"
    assert prim[0].review_status == "auto_confirmed"
    assert Path(prim[0].output_file_path).parent.name == "confirmed"
    assert shad[0].review_status == "pending_review"
    assert "duplicate_no" in shad[0].anomaly_flags
    assert shad[0].recognition_evidence["pre_dedup_drawing_no"] == "GX-TWIN-01"
    assert shad[0].recognition_evidence["duplicate_diff"]["dim_count_delta"] == 2

    diffs = [u for u in batch.units if u.original_filename == "same_source_diff_content.dxf"]
    assert len(diffs) == 2
    assert all(u.review_status == "pending_review" and "duplicate_no" in u.anomaly_flags for u in diffs)
    assert all(u.recognition_evidence["pre_dedup_drawing_no"] == "GX-VER-03" for u in diffs)
    assert all(len(u.candidates) >= 1 for u in diffs)
