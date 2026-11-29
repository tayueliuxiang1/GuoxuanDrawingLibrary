"""DK2406 真图扫描件截面/宽高回归。

这三件是从会签 PDF 拆出的真实扫描件，是 2026-11-20 架构重构倒退的见证：
当时合成测试全绿，真图上 unit0 失败、unit1 取到局部肋宽 11.9、unit2 把
20±0.2 读成 200.2。把真图纳入常驻回归，防止再次出现"测试全绿真图错"。

台账真值（ledger_records）：
- DK2406-01 底板型材：315.5 × 40 —— 总宽无单一标注，只能留空；40±0.3 可信
- DK2406-02 前模组梁：22 × 112.5 —— 开口槽钢，两轴均有明确标注
- DK2406-03 支架型材：20 × 20 —— 20±0.2 被 OCR 粘连成 "200. 2" 的坑

当前识别口径（双尺度一致 + 标题栏 display/source 对齐修复后）：
- DK2406-02 竖排 112.5 与局部壁厚 3 落在同一条尺寸线上，explicit_pair
  要求单轴唯一标注值，按「宁缺毋滥」保守留空（不 verified），不回退到混入
  无关材质/公差数字的伪读数；
- DK2406-03 已由旧口径留空升级为准确识别 20.0 × 20.0（verified_explicit_pair）。
"""
from pathlib import Path

import pytest

from modules.ocr_engine import LocalOcrEngine
from modules.profile_dimensions import for_ledger
from modules.section_preview import pdf_section

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "dk2406"

# title_roi 来自 DK2406 会签拆分时的实际坐标（旋转+裁切后的 out_pdf 坐标系）
# 每项：文件名 / ROI / 是否 verified / subject_basis / width_mm / height_mm
CASES = [
    (
        "DK2406-02.pdf",
        [10.08, 422.76, 204.0, 806.65],
        False,  # 总高与局部壁厚同线，保守留空，不臆测 22×112.5
        None,
        None,
        None,
    ),
    (
        "DK2406-01.pdf",
        [12.48, 423.24, 287.52, 807.13],
        True,
        "verified_scan_outline",
        None,  # 局部肋宽 11.9 必须被拦下，不臆测总宽
        40.0,
    ),
    (
        "DK2406-03.pdf",
        [12.96, 421.8, 262.56, 805.69],
        True,
        "verified_explicit_pair",  # 双尺度一致，20±0.2 不再读成 200.2
        20.0,
        20.0,
    ),
]


@pytest.fixture(scope="module")
def ocr_engine():
    return LocalOcrEngine()


@pytest.mark.parametrize(
    "filename,title_roi,verified,basis,width,height",
    CASES,
    ids=["DK2406-02_open_channel", "DK2406-01_local_segment", "DK2406-03_tolerance_glue"],
)
def test_dk2406_real_scans_keep_truthful_sizes(
    tmp_path, ocr_engine, filename, title_roi, verified, basis, width, height
):
    source = FIXTURES / filename
    assert source.is_file(), source
    section, dimensions = pdf_section(
        source,
        tmp_path / f"{source.stem}_section.png",
        title_roi=title_roi,
        ocr_engine=ocr_engine,
    )
    assert section["verified"] is verified, (filename, section)
    assert dimensions.get("subject_basis") == basis, (filename, dimensions)
    assert dimensions.get("width_mm") == width, (filename, dimensions)
    assert dimensions.get("height_mm") == height, (filename, dimensions)

    fields = for_ledger({"recognition_evidence": {"profile_dimensions": dimensions}})
    assert fields["width_mm"] == width
    assert fields["height_mm"] == height


def test_dk2406_local_segment_is_guarded_and_recorded(tmp_path, ocr_engine):
    """DK2406-01 的 11.9 必须留空并留下局部尺寸证据，不得静默填表。"""
    source = FIXTURES / "DK2406-01.pdf"
    section, dimensions = pdf_section(
        source,
        tmp_path / "DK2406-01_guard.png",
        title_roi=CASES[1][1],
        ocr_engine=ocr_engine,
    )
    assert section["verified"]
    assert dimensions["width_mm"] is None
    guard = dimensions.get("dimension_chains") or {}
    assert "width_mm" in guard
    assert guard["width_mm"]["value_mm"] == 11.9
    assert guard["width_mm"]["line_span"] < guard["width_mm"]["max_line_span"]


def test_dk2406_tolerance_glue_never_becomes_two_hundred(tmp_path, ocr_engine):
    """20±0.2 被 OCR 读成 '200. 2' 时不得当成 200.2mm 高度。"""
    source = FIXTURES / "DK2406-03.pdf"
    section, dimensions = pdf_section(
        source,
        tmp_path / "DK2406-03_glue.png",
        title_roi=CASES[2][1],
        ocr_engine=ocr_engine,
    )
    assert section["verified"]
    assert dimensions.get("height_mm") == 20.0
    assert dimensions.get("height_mm") != 200.2
