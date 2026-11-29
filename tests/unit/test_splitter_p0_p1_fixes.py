"""拆图链路 P0/P1 修复单元测试：

1. P0：PaperSpace 单布局多图框全量产出并带 multi_frame_paperspace 标记；
2. P1：双层图框面积占比校验（88% 内框正常合并）；
3. P1：A3 外框内 4 个 20% 小零件框不静默吞并（nested_subframes_uncertain）；
4. P1：明细表（BOM）与局部详图语义过滤进入 filtered，不产出独立图纸。
"""

from __future__ import annotations

from pathlib import Path

import ezdxf

from modules.cad_parser import (
    ExtractedCadText,
    detect_frames_in_layout,
    filter_non_drawing_frames,
)
from modules.dxf_splitter import DxfSplitter
from modules.split_models import FrameBox


def _add_rect(target, x1: float, y1: float, x2: float, y2: float) -> None:
    target.add_lwpolyline([(x1, y1), (x2, y1), (x2, y2), (x1, y2)], dxfattribs={"closed": True})


def _text(text: str, x: float, y: float, height: float = 4.0) -> ExtractedCadText:
    return ExtractedCadText(
        text=text,
        source_type="cad_text",
        x=x,
        y=y,
        bbox=[x, y, x + len(text) * height, y + height],
        entity_type="TEXT",
        entity_role="annotation",
    )


# ---------------------------------------------------------------------------
# 场景 1：PaperSpace 单布局存在 2 个独立图框 → 全部产出且带 multi_frame_paperspace
# ---------------------------------------------------------------------------
def test_paperspace_single_layout_two_frames_all_produced(tmp_path: Path) -> None:
    doc = ezdxf.new("R2018")
    lay = doc.layouts.new("P1")
    _add_rect(lay, 0.0, 0.0, 420.0, 297.0)
    _add_rect(lay, 500.0, 0.0, 920.0, 297.0)
    lay.add_text("图号 GX-P0-001", dxfattribs={"insert": (10.0, 275.0), "height": 5.0})
    lay.add_text("图号 GX-P0-002", dxfattribs={"insert": (510.0, 275.0), "height": 5.0})

    src = tmp_path / "paperspace_two_frames.dxf"
    doc.saveas(src)

    units, filtered = DxfSplitter().split_file(src, tmp_path / "staging")

    assert len(units) == 2, f"PaperSpace 单布局 2 个图框应全部产出，实际 {len(units)}"
    locations = {u.split_location for u in units}
    assert any(loc.startswith("Layout:P1#") for loc in locations)
    for u in units:
        assert "multi_frame_paperspace" in u.anomaly_flags
        assert u.recognition_evidence.get("paperspace_frame_total") == 2
    # 两个图框均未因多图框问题被静默丢弃
    assert not any(r.get("reason") == "multi_frame_dropped" for r in filtered)


# ---------------------------------------------------------------------------
# 场景 2：外框包含面积占比 88% 的内框 → 正常合并为 1 个外框
# ---------------------------------------------------------------------------
def test_double_frame_with_88_percent_inner_merged() -> None:
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    # 外框 [0,0,420,297]，内框留边 5（面积占比约 0.94 >= 0.78 → 双层图框合并）
    _add_rect(msp, 0.0, 0.0, 420.0, 297.0)
    _add_rect(msp, 5.0, 5.0, 415.0, 292.0)

    frames = detect_frames_in_layout(msp, "Model")
    assert len(frames) == 1
    outer = frames[0]
    assert (outer.x1, outer.y1) <= (0.0, 0.0) and (outer.x2, outer.y2) >= (415.0, 292.0)
    # 合并的是双层图框而非拼图：不应触发不确定标记
    assert not getattr(outer, "nested_subframes_uncertain", False)


def test_double_frame_via_binding_edge_feature_merged() -> None:
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    # 装订边特征：左侧留边 25（装订边 a），其余留边 10，面积占比约 0.84
    _add_rect(msp, 0.0, 0.0, 420.0, 297.0)
    _add_rect(msp, 25.0, 10.0, 410.0, 287.0)

    frames = detect_frames_in_layout(msp, "Model")
    assert len(frames) == 1


# ---------------------------------------------------------------------------
# 场景 3：A3 外框内 4 个面积占比约 20% 的小零件框 → 不静默吞并，触发标记
# ---------------------------------------------------------------------------
def test_a3_outer_with_four_subframes_marked_uncertain() -> None:
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    _add_rect(msp, 0.0, 0.0, 420.0, 297.0)  # A3 外框
    # 2x2 四个小零件框，面积占比约 0.19（处于 0.08~0.45 保护带），彼此零重叠
    _add_rect(msp, 10.0, 10.0, 190.0, 140.0)
    _add_rect(msp, 210.0, 10.0, 390.0, 140.0)
    _add_rect(msp, 10.0, 150.0, 190.0, 280.0)
    _add_rect(msp, 210.0, 150.0, 390.0, 280.0)

    frames = detect_frames_in_layout(msp, "Model")
    assert len(frames) >= 1
    outer = frames[0]
    assert getattr(outer, "nested_subframes_uncertain", False) is True
    meta = getattr(outer, "nested_subframe_meta", {}) or {}
    protected = [c for c in meta.get("nested_candidates", []) if c.get("kind") == "protected_subframe"]
    assert len(protected) == 4
    assert all(0.08 <= c["area_ratio"] <= 0.45 for c in protected)
    # 4 个子框坐标完整保留在元数据中（不静默吞并丢信息）
    assert all("bbox" in c and len(c["bbox"]) == 4 for c in protected)


# ---------------------------------------------------------------------------
# 场景 3b：内框占比 ~0.49 落入 0.45~0.78 模糊地带 → 子框严禁独立出图，仅外框打标待审
# ---------------------------------------------------------------------------
def test_ambiguous_nested_subframe_never_exported_as_unit(tmp_path: Path) -> None:
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    # A3 外框 [0,0,420,297]，内框 [10,10,290,230]（280x220，面积占比约 0.494，落入模糊地带）
    _add_rect(msp, 0.0, 0.0, 420.0, 297.0)
    _add_rect(msp, 10.0, 10.0, 290.0, 230.0)
    msp.add_text("图号 GX-AMB-01", dxfattribs={"insert": (150.0, 240.0), "height": 5.0})

    # 解析层：仅保留外框 1 个 frame，子框绝不作为独立 frame 放行
    frames = detect_frames_in_layout(msp, "Model")
    assert len(frames) == 1, f"模糊地带子框不得独立成 frame，实际 {len(frames)}"
    outer = frames[0]
    assert getattr(outer, "nested_subframes_uncertain", False) is True
    meta = getattr(outer, "nested_subframe_meta", {}) or {}
    ambiguous = [c for c in meta.get("nested_candidates", []) if c.get("kind") == "ambiguous_nested"]
    assert len(ambiguous) == 1 and ambiguous[0]["bbox"] == [10.0, 10.0, 290.0, 230.0]

    # 拆分层：端到端仅产出 1 个 unit 且强制待人工核对
    src = tmp_path / "ambiguous_nested.dxf"
    doc.saveas(src)
    units, _ = DxfSplitter().split_file(src, tmp_path / "staging")
    assert len(units) == 1, f"单图框严禁被切分成多份出图，实际 {len(units)}"
    assert "nested_subframes_uncertain" in units[0].anomaly_flags
    assert units[0].review_status == "pending_review"


# ---------------------------------------------------------------------------
# 场景 4a：明细表（BOM）与局部详图框正确拦截进入 filtered
# ---------------------------------------------------------------------------
def test_bom_and_detail_view_frames_filtered() -> None:
    main = FrameBox(x1=0.0, y1=0.0, x2=420.0, y2=297.0, source_space="Model")
    bom = FrameBox(x1=440.0, y1=0.0, x2=620.0, y2=120.0, source_space="Model")
    detail = FrameBox(x1=640.0, y1=0.0, x2=720.0, y2=80.0, source_space="Model")
    frames = [main, bom, detail]

    texts = [
        _text("序号", 450.0, 100.0),
        _text("名称", 500.0, 100.0),
        _text("数量", 550.0, 100.0),
        _text("材料", 600.0, 100.0),
        _text("局部放大 2:1", 650.0, 70.0),
    ]

    # 无标题栏锚点提示（title_block_hints=None）
    kept, filtered = filter_non_drawing_frames(frames, texts, None)

    kept_ids = {id(f) for f in kept}
    assert id(main) in kept_ids
    assert id(bom) not in kept_ids
    assert id(detail) not in kept_ids

    by_reason = {r["reason"]: r for r in filtered}
    assert "bom_table_frame" in by_reason
    assert "detail_view_frame" in by_reason
    assert set(by_reason["bom_table_frame"]["evidence"]["bom_keywords_hit"]) >= {"序号", "名称", "数量", "材料"}
    # 过滤记录保留完整坐标便于追溯
    bom_rec = by_reason["bom_table_frame"]
    assert bom_rec["bbox"] == [440.0, 0.0, 620.0, 120.0]
    assert bom_rec["x1"] == 440.0 and bom_rec["y2"] == 120.0
    detail_rec = by_reason["detail_view_frame"]
    assert detail_rec["evidence"]["scale_marker_hit"] is True
    assert detail_rec["evidence"]["detail_keywords_hit"] == ["局部放大"]


# ---------------------------------------------------------------------------
# 场景 4b：命中标准标题栏锚点的候选框不被语义过滤误杀
# ---------------------------------------------------------------------------
def test_title_anchor_frames_not_filtered() -> None:
    main = FrameBox(x1=0.0, y1=0.0, x2=420.0, y2=297.0, source_space="Model")
    small = FrameBox(x1=440.0, y1=0.0, x2=520.0, y2=60.0, source_space="Model")
    texts = [
        _text("局部放大 2:1", 450.0, 40.0),
        _text("图号 GX-ANCHOR-01", 100.0, 30.0),
    ]
    # 两框均命中标准标题栏锚点 → 不触发过滤
    hints = [
        {"grid_found": True, "has_code_label": True, "keywords_matched": ["图号"]},
        {"grid_found": True, "has_code_label": True, "keywords_matched": ["图号"]},
    ]
    kept, filtered = filter_non_drawing_frames([main, small], texts, hints)
    assert len(kept) == 2 and filtered == []


# ---------------------------------------------------------------------------
# 场景 4c：端到端——模型空间 BOM 表框不产出独立图纸，只进 filtered
# ---------------------------------------------------------------------------
def test_bom_frame_not_exported_as_unit(tmp_path: Path) -> None:
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    _add_rect(msp, 0.0, 0.0, 420.0, 297.0)
    msp.add_text("图号 GX-E2E-001", dxfattribs={"insert": (300.0, 25.0), "height": 5.0})
    _add_rect(msp, 440.0, 0.0, 620.0, 120.0)
    for i, kw in enumerate(("序号", "名称", "数量", "材料")):
        msp.add_text(kw, dxfattribs={"insert": (450.0 + i * 40.0, 100.0), "height": 4.0})

    src = tmp_path / "model_with_bom.dxf"
    doc.saveas(src)

    units, filtered = DxfSplitter().split_file(src, tmp_path / "staging")
    assert len(units) == 1, "明细表框不应产出独立图纸单元"
    assert units[0].frame_bbox is not None
    assert (units[0].frame_bbox.x1, units[0].frame_bbox.y1) <= (0.0, 0.0)
    reasons = [r["reason"] for r in filtered]
    assert "bom_table_frame" in reasons
    bom_rec = next(r for r in filtered if r["reason"] == "bom_table_frame")
    assert bom_rec["bbox"] == [440.0, 0.0, 620.0, 120.0]


# ---------------------------------------------------------------------------
# 场景 5：DWG 拆分器语义过滤包装函数不得因漏导入抛 NameError（回归防护）
# ---------------------------------------------------------------------------
def test_dwg_splitter_semantic_filter_wrapper_has_imported_symbol() -> None:
    """dwg_splitter 的包装函数直接裸调 cad_parser.filter_non_drawing_frames，
    必须从 cad_parser 正确导入该符号；历史遗漏曾导致整批导入 32 张图审校阻断。"""
    import modules.dwg_splitter as dwg_splitter

    # 模块命名空间必须存在该符号
    assert hasattr(dwg_splitter, "filter_non_drawing_frames"), (
        "dwg_splitter 缺失 filter_non_drawing_frames 导入：出图前语义过滤会抛 NameError"
    )
    # 包装函数空输入可安全调用，不再抛 NameError
    kept, filtered = dwg_splitter._filter_non_drawing_frames([], [], None)
    assert kept == [] and filtered == []
