"""Milestone 1 单元测试与 DXF 集成测试：覆盖 CAD 深度原生提取与双轨图号规则。"""

from __future__ import annotations

import math
from pathlib import Path

import ezdxf
from ezdxf.enums import TextEntityAlignment
from ezdxf.math import Vec2
from ezdxf.render.mleader import ConnectionSide

from modules.cad_parser import extract_texts_from_layout
from modules.drawing_identity import (
    extract_candidates_from_text_items,
    normalize_drawing_no,
    resolve_drawing_identity,
)
from modules.dxf_splitter import DxfSplitter


def test_m1_unicode_boundary_en_dash_and_tracks() -> None:
    # 1. EN-DASH 与连字符两侧空格修复（不影响跨行数字）
    assert normalize_drawing_no("CN2337 – 09") == "CN2337-09"
    assert normalize_drawing_no("DK2406 -0 1") == "DK2406-01"

    # 2. 中文粘连组合图号：CN2337-01型材、前横梁DJ2332-01、图号CN2337-01
    c1 = extract_candidates_from_text_items(
        [{"text": "CN2337-01型材", "in_title_block": True}], default_source_type="cad_text"
    )
    assert any(c.normalized_value == "CN2337-01" and c.track == "structured" and c.part_name == "型材" for c in c1)

    c2 = extract_candidates_from_text_items(
        [{"text": "前横梁DJ2332-01", "in_title_block": True}], default_source_type="cad_text"
    )
    assert any(c.normalized_value == "DJ2332-01" and c.track == "structured" and c.part_name == "前横梁" for c in c2)

    c3 = extract_candidates_from_text_items(
        [{"text": "图号CN2337-01", "in_title_block": True}], default_source_type="cad_text"
    )
    assert any(c.normalized_value == "CN2337-01" and c.track == "structured" for c in c3)

    # 3. 混合语义（Track B）：DJ2332前横梁型材 不应误判为 missing_no，也不得臆造 -01/-02 自动确认
    items_dj = [
        {"text": "图       号", "in_title_block": True, "x": 200.0, "y": 40.0},
        {"text": "DJ2332前横梁型材", "in_title_block": True, "x": 120.0, "y": 40.0},
    ]
    c_dj = extract_candidates_from_text_items(items_dj, default_source_type="cad_text")
    norms_dj = {c.normalized_value: c for c in c_dj}
    assert "DJ2332前横梁型材" in norms_dj
    assert norms_dj["DJ2332前横梁型材"].track == "semantic"
    assert norms_dj["DJ2332前横梁型材"].code_level == "project_plus_part_name"
    assert norms_dj["DJ2332前横梁型材"].project_code == "DJ2332"
    assert norms_dj["DJ2332前横梁型材"].part_name == "前横梁型材"
    assert "DJ2332" in norms_dj and norms_dj["DJ2332"].code_level == "project_prefix_only"

    dec_dj = resolve_drawing_identity(
        c_dj,
        all_texts=[it["text"] for it in items_dj],
        text_items=items_dj,
    )
    assert dec_dj.confirmed_drawing_no == ""
    assert dec_dj.review_status == "pending_review"
    assert "missing_no" not in dec_dj.anomaly_flags
    assert "semantic_incomplete_no" in dec_dj.anomaly_flags
    assert dec_dj.evidence["top_candidate_no"] == "DJ2332前横梁型材"
    assert dec_dj.evidence["semantic_identity"]["project_code"] == "DJ2332"

    # 4. 显式标签放宽 >=3 字符短号 + 中文前缀编号（国轩-01）+ 跨换行不粘连 T62
    c_short = extract_candidates_from_text_items(
        [
            {"text": "图号: A-1", "in_title_block": True},
            {"text": "国轩-01", "in_title_block": True},
            {"text": "1.材质：6061-T6\n2.满足GB/T1804-2000m"},
            {"text": "R20", "in_title_block": False},
        ],
        default_source_type="cad_text",
    )
    n_short = {c.normalized_value for c in c_short}
    assert "A-1" in n_short
    assert "国轩-01" in n_short
    assert "T62" not in n_short
    assert "T1804-2000M" not in n_short
    assert "R20" not in n_short


def test_m1_raw_texts_preserved_never_dropped() -> None:
    raw_pool = ["图号：GX-999-01", "非标注释ABC", "表面阳极氧化", "19.0±0.3"]
    cands = extract_candidates_from_text_items(
        [{"text": r, "in_title_block": True} for r in raw_pool],
        default_source_type="cad_text",
    )
    dec = resolve_drawing_identity(cands, all_texts=raw_pool)
    assert dec.evidence["raw_texts_preserved"] == raw_pool


def test_m1_nested_block_attdef_align_point_mleader_dimension(tmp_path: Path) -> None:
    doc = ezdxf.new("R2018")
    doc.layers.add("HIDDEN_OBSOLETE")
    doc.layers.get("HIDDEN_OBSOLETE").off()
    msp = doc.modelspace()

    # 外图框 [0, 0, 420, 297]，标题栏 ROI 位于 [201.6, 0, 420, 83.16]
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)

    # 1. 深层嵌套块 INNER -> OUTER（含 MTEXT + 常量非图号冲突 ATTDEF 说明项）
    inner = doc.blocks.new(name="INNER_TB")
    inner.add_mtext("图号: GX-NEST-202", dxfattribs={"insert": (5, 5), "char_height": 4})
    inner.add_attdef("产品名称", text="ATTDEF默认底座", insert=(5, 12), dxfattribs={"height": 4})

    outer = doc.blocks.new(name="OUTER_TB")
    outer.add_blockref("INNER_TB", (10, 4))

    msp.add_blockref("OUTER_TB", (260, 20), dxfattribs={"xscale": 2.0, "yscale": 1.5})

    # 2. 另一个带显式 ATTRIB 覆盖 ATTDEF 的块，校验不会被 ATTDEF 重复抽出
    ovr_blk = doc.blocks.new(name="OVR_BLK")
    ovr_blk.add_attdef("图号", text="WRONG-DEFAULT-NO", insert=(0, 0), dxfattribs={"height": 4})
    ins_ovr = msp.add_blockref("OVR_BLK", (280, 12))
    ins_ovr.add_auto_attribs({"图号": "GX-NEST-202"})

    # 3. halign=4 居中 TEXT：故意将 dxf.insert 放在 (0,0)，align_point 放在 (320, 45)
    t_center = msp.add_text("GX-NEST-202", dxfattribs={"height": 5})
    t_center.set_placement((320, 45), align=TextEntityAlignment.MIDDLE_CENTER)
    t_center.dxf.insert = (0.0, 0.0)

    # 4. 真实几何尺寸 DIMENSION（meas=83.7, "<>±0.3"）-> 必须进 dimension_texts 而不污染图号候选
    dim = msp.add_linear_dim(base=(100, 180), p1=(100, 150), p2=(183.7, 150), dxfattribs={"text": "<>±0.3"})
    dim.render()

    # 5. MULTILEADER（如 R25 引线标注）-> 原文保留在 raw_native_texts
    ml_builder = msp.add_multileader_mtext("Standard")
    ml_builder.set_content("R25", style="Standard")
    ml_builder.add_leader_line(ConnectionSide.left, [Vec2(120, 120), Vec2(140, 140)])
    ml_builder.build(insert=Vec2(145, 142))

    # 6. 隐藏图层上的“作废 VOID”与干扰图号 -> 不得误杀真图为 void！
    msp.add_text("作废 VOID", dxfattribs={"insert": (150, 200), "height": 15, "layer": "HIDDEN_OBSOLETE"})

    dxf_path = tmp_path / "m1_nested_sample.dxf"
    doc.saveas(dxf_path)

    splitter = DxfSplitter()
    units, _ = splitter.split_file(dxf_path, tmp_path / "staging")
    assert len(units) == 1
    u = units[0]

    assert u.is_void is False
    assert u.confirmed_drawing_no == "GX-NEST-202"
    assert u.review_status == "auto_confirmed"

    raw_texts = u.recognition_evidence["raw_native_texts"]
    # 检查隐藏作废词仍被完整保留记录
    assert any("作废" in r["text"] and r["is_visible"] is False for r in raw_texts)
    # 检查未覆盖 ATTDEF 被递归提取、被 ATTRIB 覆盖的 WRONG-DEFAULT-NO 未泄露
    assert any(r["text"] == "ATTDEF默认底座" and r["source_type"] == "cad_attdef" for r in raw_texts)
    assert not any(r["text"] == "WRONG-DEFAULT-NO" for r in raw_texts)

    # 额外验证仅靠块内默认 ATTDEF（无 ATTRIB 实例覆盖）也能作为图号候选被识别
    doc_att = ezdxf.new("R2018")
    m_att = doc_att.modelspace()
    m_att.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    b_att = doc_att.blocks.new(name="ONLY_ATTDEF")
    b_att.add_attdef("图纸编号", text="GX-ATTDEF-301", insert=(300, 30), dxfattribs={"height": 4})
    m_att.add_blockref("ONLY_ATTDEF", (0, 0))
    att_p = tmp_path / "attdef_only.dxf"
    doc_att.saveas(att_p)
    u_att, _ = splitter.split_file(att_p, tmp_path / "staging_att")
    assert len(u_att) == 1
    assert u_att[0].confirmed_drawing_no == "GX-ATTDEF-301"
    # 检查嵌套块 MTEXT 坐标矩阵变换准确：insert=(260,20) + scale(2,1.5) * ((10,4) + (5,5)) = (290, 33.5)
    nested_mt = next(r for r in raw_texts if r["text"] == "图号: GX-NEST-202")
    assert math.isclose(nested_mt["x"], 290.0, abs_tol=1.0)
    assert math.isclose(nested_mt["y"], 33.5, abs_tol=1.0)
    # 检查 align_point 生效
    aligned_txt = next(r for r in raw_texts if r["entity_type"] == "TEXT" and r["text"] == "GX-NEST-202")
    assert math.isclose(aligned_txt["x"], 320.0, abs_tol=0.5)
    assert math.isclose(aligned_txt["y"], 45.0, abs_tol=0.5)
    # 检查 DIMENSION 与 MULTILEADER 提取
    assert any("83.7" in d for d in u.recognition_evidence["dimension_texts"])
    assert any(r["source_type"] == "cad_mleader" and "R25" in r["text"] for r in raw_texts)
    assert not any(c.normalized_value == "R25" for c in u.candidates)


def test_m1_case_d_independent_of_dxf_handle_order(tmp_path: Path) -> None:
    def _build(inverted: bool, out_p: Path) -> str:
        doc = ezdxf.new("R2018")
        msp = doc.modelspace()
        msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
        # 模拟 DJ2015：标签位于 (300, 50)，左侧紧接句柄噪声“米重”(236, 50)，正下方才是图号“99887701”(292, 42)
        ents_spec = [
            ("图 纸 编 号 名 称", (300, 50)),
            ("米重", (236, 50)),
            ("99887701", (292, 42)),
        ]
        if inverted:
            ents_spec = [ents_spec[2], ents_spec[1], ents_spec[0]]
        for txt, pt in ents_spec:
            msp.add_mtext(txt, dxfattribs={"insert": pt, "char_height": 3.5})
        doc.saveas(out_p)
        splitter = DxfSplitter()
        units, _ = splitter.split_file(out_p, out_p.parent / f"st_{out_p.stem}")
        assert len(units) == 1
        assert units[0].confirmed_drawing_no == "99887701"
        assert any("空间上下邻格" in c.evidence_text for c in units[0].candidates)
        return units[0].confirmed_drawing_no

    n1 = _build(False, tmp_path / "order_a.dxf")
    n2 = _build(True, tmp_path / "order_b.dxf")
    assert n1 == n2 == "99887701"


def test_m1_material_conflict_detection() -> None:
    items = [
        {"text": "JA-DJ1902A-12", "in_title_block": True, "source_type": "cad_text"},
        {"text": "6063-T6", "in_title_block": True, "source_type": "cad_text"},
        {"text": "技术要求:\n1.铝合金牌号及状态：6063-T5;", "in_title_block": False, "source_type": "cad_text"},
    ]
    cands = extract_candidates_from_text_items(items, default_source_type="cad_text")
    dec = resolve_drawing_identity(cands, all_texts=[i["text"] for i in items], text_items=items)
    assert dec.confirmed_drawing_no == "JA-DJ1902A-12"
    assert dec.evidence["extracted_material"] == "6063-T6"
    assert dec.evidence["material_conflict"] is True
    assert dec.evidence["material_variants"] == ["6063-T6", "6063-T5"]
    assert "material_conflict" in dec.anomaly_flags

    # 别名（AL6005-T6 vs 6005-T6）不应误报材质冲突
    items_alias = [
        {"text": "CN2337-01", "in_title_block": True, "source_type": "cad_text"},
        {"text": "材料：AL6005-T6", "in_title_block": True, "source_type": "cad_text"},
        {"text": "技术要求: 材质 6005-T6", "in_title_block": False, "source_type": "cad_text"},
    ]
    dec_alias = resolve_drawing_identity(
        extract_candidates_from_text_items(items_alias, default_source_type="cad_text"),
        all_texts=[i["text"] for i in items_alias],
        text_items=items_alias,
    )
    assert dec_alias.evidence["material_conflict"] is False
    assert "material_conflict" not in dec_alias.anomaly_flags
