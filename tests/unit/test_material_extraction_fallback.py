"""定向单元测试：验证图纸材质识别全链路补盲（标题栏同义词、定向 OCR 纠偏、钢件识别、技术要求兜底、CAD 标题栏 ROI OCR 兜底）。

覆盖需求：
1. 标题栏同义词与定向 OCR 纠偏（AL 6063 T6 / 6O63-T5 -> 6063-T6 / 6063-T5）；
2. 混用钢件牌号（B340LA / DP780 / Q235B / SUS304 / 45#）正常识别；
3. 标题栏留空时，「技术要求」区兜底提取材质并标记 technical_notes_fallback；
4. CAD 原生文本为空时，预览图标题栏 ROI OCR 兜底补扫与回填；
5. 定向 OCR 纠偏仅在命中牌号模式时触发，严禁全局误改普通英文。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from modules.drawing_identity import (
    extract_title_block_metadata,
    normalize_industrial_material,
    ocr_fallback_title_block,
    resolve_drawing_identity,
)
from modules.ocr_engine import OcrLine
from modules.split_models import DrawingNoCandidate, FrameBox


# ---------------------------------------------------------------------------
# 1. 标题栏表头同义词与定向 OCR 纠偏测试
# ---------------------------------------------------------------------------


def test_title_block_synonyms_and_ocr_correction():
    # 场景 A：表头为「合金牌号」，内容为 "AL 6063 T6"
    items_a = [{"text": "合金牌号: AL 6063 T6", "in_title_block": True}]
    meta_a = extract_title_block_metadata(items_a)
    assert meta_a["extracted_material"] == "6063-T6"
    assert meta_a["material_source"] == "title_block_labeled"

    # 场景 B：表头为「合金」，内容含 OCR 误识 "6O63-T5"（数字0误为字母O）
    items_b = [{"text": "合金: 6O63-T5", "in_title_block": True}]
    meta_b = extract_title_block_metadata(items_b)
    assert meta_b["extracted_material"] == "6063-T5"

    # 场景 C：表头为「规格/材质」，独立单元格
    items_c = [
        {"text": "规格/材质", "in_title_block": True},
        {"text": "6082-T6", "in_title_block": True},
    ]
    meta_c = extract_title_block_metadata(items_c)
    assert meta_c["extracted_material"] == "6082-T6"

    # 场景 D：英文表头「Material」与斜杠分隔 "6061/T6"
    items_d = [{"text": "Material: 6061/T6", "in_title_block": True}]
    meta_d = extract_title_block_metadata(items_d)
    assert meta_d["extracted_material"] == "6061-T6"

    # 场景 E：欧洲标准前缀 "EN AW-6063 T6"
    items_e = [{"text": "材质: EN AW-6063 T6", "in_title_block": True}]
    meta_e = extract_title_block_metadata(items_e)
    assert meta_e["extracted_material"] == "6063-T6"

    # 场景 F：字母l误识为数字1 "606l-T5"
    res_f = normalize_industrial_material("606l-T5")
    assert res_f is not None
    assert res_f[0] == "6061-T5"


# ---------------------------------------------------------------------------
# 2. 混用钢件牌号识别测试
# ---------------------------------------------------------------------------


def test_mixed_steel_grades_recognition():
    steels = [
        ("材料: B340LA", "B340LA"),
        ("牌号: DP780", "DP780"),
        ("材质: Q235B", "Q235B"),
        ("材料: SUS304", "SUS304"),
        ("材质: 45#", "45#"),
        ("材料: 45号钢", "45#"),
    ]
    for text_in, expected_mat in steels:
        meta = extract_title_block_metadata([{"text": text_in, "in_title_block": True}])
        assert meta["extracted_material"] == expected_mat, f"输入 {text_in} 应识别为 {expected_mat}，实际为 {meta['extracted_material']}"


# ---------------------------------------------------------------------------
# 3. 标题栏留空时「技术要求」区兜底提取测试
# ---------------------------------------------------------------------------


def test_technical_notes_fallback_material_extraction():
    # 标题栏无材料信息（仅有图号和图名），但技术要求明确指出材质
    items = [
        {"text": "图号: GX-2026-001", "in_title_block": True},
        {"text": "图名: 电池箱上盖型材", "in_title_block": True},
        {"text": "技术要求", "in_title_block": False},
        {"text": "1. 型材材质采用6005A-T6；", "in_title_block": False},
        {"text": "2. 未注公差按GB/T 1804-m级执行；", "in_title_block": False},
        {"text": "3. 表面本色阳极氧化，膜厚不小于10um。", "in_title_block": False},
    ]

    meta = extract_title_block_metadata(items)
    assert meta["extracted_material"] == "6005A-T6"
    assert meta["material_source"] == "technical_notes_fallback"

    # 验证 resolve_drawing_identity 证据透传
    candidates = [DrawingNoCandidate(raw_value="GX-2026-001", normalized_value="GX-2026-001", track="structured", code_level="full_drawing_no", source_type="cad_text", confidence=0.9)]
    decision = resolve_drawing_identity(
        candidates,
        text_items=items,
        is_frameless=False,
    )
    assert decision.evidence["extracted_material"] == "6005A-T6"
    assert decision.evidence["material_source"] == "technical_notes_fallback"


def test_technical_notes_fallback_with_choose_context():
    items = [
        {"text": "图名: 边框梁", "in_title_block": True},
        {"text": "说明：1. 零件材质选用6063-T5；2. 锐角倒钝。", "in_title_block": False},
    ]
    meta = extract_title_block_metadata(items)
    assert meta["extracted_material"] == "6063-T5"
    assert meta["material_source"] == "technical_notes_fallback"


# ---------------------------------------------------------------------------
# 4. CAD 炸碎文字标题栏 ROI OCR 兜底测试（mock LocalOcrEngine）
# ---------------------------------------------------------------------------


def test_cad_broken_text_roi_ocr_fallback(tmp_path: Path):
    # 创建一个模拟的 1000x800 PNG 预览图
    png_path = tmp_path / "mock_thumb.png"
    img = Image.new("RGB", (1000, 800), color=(255, 255, 255))
    img.save(png_path)

    frame = FrameBox(
        x1=0.0, y1=0.0, x2=420.0, y2=297.0,
        source_space="Model",
        title_block_roi=[300.0, 0.0, 420.0, 80.0],
    )
    clip_bbox = (0.0, 0.0, 420.0, 297.0)

    # 模拟 LocalOcrEngine 返回标题栏 OCR 行
    mock_ocr_lines = [
        OcrLine(text="图号: DT2229-01", confidence=0.98, bbox=[10, 10, 150, 30]),
        OcrLine(text="合金牌号: AL 6063 T6", confidence=0.96, bbox=[10, 40, 150, 60]),
        OcrLine(text="图名: 前横梁", confidence=0.95, bbox=[10, 70, 150, 90]),
    ]

    mock_engine = MagicMock()
    mock_engine.recognize_image.return_value = mock_ocr_lines

    with patch("modules.ocr_engine.LocalOcrEngine", return_value=mock_engine):
        fallback_res = ocr_fallback_title_block(png_path, frame=frame, clip_bbox=clip_bbox)

        assert fallback_res["attempted"] is True
        assert fallback_res["extracted_material"] == "6063-T6"
        assert fallback_res["material_source"] == "cad_title_block_ocr_fallback"
        assert fallback_res["extracted_title"] == "前横梁"


def test_cad_roi_ocr_fallback_empty_on_unrecognized(tmp_path: Path):
    png_path = tmp_path / "blank_thumb.png"
    img = Image.new("RGB", (800, 600), color=(255, 255, 255))
    img.save(png_path)

    mock_engine = MagicMock()
    mock_engine.recognize_image.return_value = []

    with patch("modules.ocr_engine.LocalOcrEngine", return_value=mock_engine):
        fallback_res = ocr_fallback_title_block(png_path)

        assert fallback_res["attempted"] is True
        assert fallback_res["extracted_material"] == ""
        # 严禁猜测默认值
        assert fallback_res["material_source"] == ""


# ---------------------------------------------------------------------------
# 5. 定向 OCR 纠偏防误伤测试：严禁全局替换普通英文
# ---------------------------------------------------------------------------


def test_ocr_correction_avoids_global_english_corruption():
    # 非牌号的普通英文字符绝不能被误替换
    words = ["TOOL", "HELLO", "VOID", "MODEL", "TITLE", "AUTOCAD", "FAIL"]
    for w in words:
        res = normalize_industrial_material(w)
        assert res is None, f"普通英文 {w} 绝不能被误识别为材质牌号"


# ---------------------------------------------------------------------------
# 6. 签名年份 2024 不得误入材质候选（DK2406-02 回归）
# ---------------------------------------------------------------------------


def test_signature_year_not_mistaken_for_alloy_grade():
    """与年份重合的 2020~2029 牌号：日期上下文/孤立数字拦截，合法牌号保留。"""
    # 日期上下文与孤立数字：一律拒绝
    for text in ("2024.8.8", "2024-08-08", "2024/8/8", "2024年8月", "2024", "2025.1.1"):
        assert normalize_industrial_material(text) is None, f"{text!r} 是日期/孤立年份，不得识别为材质"

    # 合法 2024 牌号：带状态后缀、AL 前缀或显式材料标签时仍可识别
    legal = {
        "2024-T4": "2024-T4",
        "AL2024": "2024",
        "AL2024-T351": "2024-T351",
        "材料：2024": "2024",
    }
    for text, expected in legal.items():
        res = normalize_industrial_material(text)
        assert res is not None and res[0] == expected, f"{text!r} 应识别为 {expected}，实际 {res}"


def test_signature_date_plus_material_yields_single_variant():
    """签名日期 2024.8.8 + 材料 AL6061-T6 → 仅产出 6061-T6，不混入 2024（假冲突）。"""
    items = [
        {"text": "2024.8.8", "in_title_block": True, "is_visible": True},
        {"text": "材料：AL6061-T6", "in_title_block": True, "is_visible": True},
    ]
    meta = extract_title_block_metadata(items)
    assert meta["material_variants"] == ["6061-T6"]
    assert meta["extracted_material"] == "6061-T6"
    assert meta["material_conflict"] is False

    # 同行 OCR 合并为一格时同样只产出单一牌号
    meta_inline = extract_title_block_metadata(
        [{"text": "签名 2024.8.8  材料：AL6061-T6", "in_title_block": True, "is_visible": True}]
    )
    assert meta_inline["material_variants"] == ["6061-T6"]
    assert meta_inline["material_conflict"] is False
