# -*- coding: utf-8 -*-
"""红章抑制截面定位与竖排 OCR 宽高提取的定向单元测试。

覆盖三大验收场景：
1. 红章压在黑色型材轮廓线与尺寸数字上 → profile_mask 轮廓不断裂、OCR 正常读数、
   最终截图保留原图红章；
2. 仅能通过 90° 竖排识别的高度标注 → 端到端产出 width_mm/height_mm；
3. 四边墨迹覆盖率不足 0.55 的异形单一大截面 → 命中粗线形态学兜底路径。
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageDraw, ImageFont

from modules.pdf_section_geometry import (
    clear_analysis_mask,
    explicit_pair_profile,
    profile_mask,
    scan_lines,
)
from modules.section_preview import (
    _normalize_dimension_text,
    _recover_height_from_rotated,
    pdf_section,
)

FONT_PATH = "C:/Windows/Fonts/arial.ttf"
HAS_FONT = os.path.exists(FONT_PATH)

pytest.importorskip("pymupdf")


def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT_PATH, size=size)


def _blend_red_stamp(base: Image.Image, box: tuple, width: int) -> Image.Image:
    """以半透明红章混合叠加（模拟真实扫描件：印章压黑字形成暗红混合墨迹）。"""
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(overlay).ellipse(box, outline=(200, 20, 30, 170), width=width)
    return Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")


def _paste_vertical_text(img: Image.Image, x: int, y: int, text: str, size: int) -> None:
    """在图上叠加竖排尺寸文本（逆时针旋转 90°，符合图纸自下而上的标准读法）。

    使用透明背景贴片：仅叠加字形墨迹，不遮挡/擦除下方的尺寸线。
    大字号使 OCR 映射回的竖排 bbox 宽高比 > 1.2（满足竖排文本判定）。
    """
    patch = Image.new("RGBA", (140, 110), (0, 0, 0, 0))
    ImageDraw.Draw(patch).text((6, 8), text, font=_font(size), fill=(20, 20, 20, 255))
    patch = patch.transpose(Image.Transpose.ROTATE_90)
    img.paste(patch, (x, y), patch)


def _save_as_scan_pdf(image: Image.Image, path: Path, workdir: Path) -> Path:
    """把合成栅格图包装成 1 页扫描 PDF（触发 raster_backed 扫描链路）。"""
    png = workdir / "_raster_probe.png"
    image.save(png, "PNG")
    pix = pymupdf.Pixmap(str(png))
    doc = pymupdf.open()
    page = doc.new_page(width=420, height=300)
    page.insert_image(page.rect, pixmap=pix)
    doc.save(path)
    doc.close()
    png.unlink(missing_ok=True)
    return path


def _stamp_e2e_image() -> Image.Image:
    """含红章压轮廓线 + 横排宽标注 + 竖排高标注的合成扫描图 (1400x1000)。"""
    img = Image.new("RGB", (1400, 1000), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((400, 400, 1000, 750), outline="black", width=4)
    # 宽标注：水平尺寸线 + 横排文本 "120"
    draw.line((400, 400, 400, 340), fill="black", width=2)
    draw.line((1000, 400, 1000, 340), fill="black", width=2)
    draw.line((400, 340, 1000, 340), fill="black", width=2)
    if HAS_FONT:
        draw.text((620, 308), "120", font=_font(40), fill="black")
    # 高标注：竖向尺寸线 + 竖排文本 "80"（文字中心距线约 30px，透明贴片不擦线）
    draw.line((300, 400, 400, 400), fill="black", width=2)
    draw.line((300, 750, 400, 750), fill="black", width=2)
    draw.line((300, 400, 300, 750), fill="black", width=2)
    if HAS_FONT:
        # 字形完整位于尺寸线左侧（右缘距线约 5px），cx=268 → 距线 32px
        _paste_vertical_text(img, 231, 470, "80", 56)
    # 红章：半透明，直接压在主体顶边轮廓线上（墨迹占比需 >= 0.0018 阈值）
    return _blend_red_stamp(img, (480, 370, 680, 480), 8)


# ---------------------------------------------------------------------------
# 场景 1：红章压轮廓线 → profile_mask 轮廓不断裂
# ---------------------------------------------------------------------------
def test_profile_mask_keeps_outline_continuous_under_red_stamp() -> None:
    img = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((100, 100, 700, 500), outline="black", width=5)
    # 半透明红章竖跨右边缘轮廓线（x=700 处 y≈180 与 y≈420 两处交越）
    img = _blend_red_stamp(img, (620, 180, 780, 420), 8)

    mask = profile_mask(img)
    # 右边缘轮廓线所在列（x 696..700）的墨迹必须全程连续（交叠黑字被去饱和保护）
    window = mask[100:500, 696:701]
    coverage = float(np.count_nonzero(window)) / window.size
    assert coverage >= 0.95, f"去红章后轮廓覆盖异常中断: {coverage:.2f}"

    # 对照：旧逻辑（简单丢弃红偏色）会在交越处把轮廓咬断
    rgb = np.asarray(img)
    red, green, blue = (rgb[:, :, i].astype("int16") for i in range(3))
    grey = np.asarray(img.convert("L"))
    legacy = ((grey < 175) & ~((red - green > 28) & (red - blue > 28))).astype("uint8") * 255
    legacy_window = legacy[100:500, 696:701]
    legacy_cov = float(np.count_nonzero(legacy_window)) / legacy_window.size
    assert legacy_cov < coverage, "去红章保护未生效（新旧覆盖率无差异）"


def test_clear_analysis_mask_zeroes_border_and_title_roi() -> None:
    mask = np.zeros((400, 600), dtype="uint8")
    mask[10:390, 10:590] = 255
    mask[300:360, 400:580] = 255  # 标题栏区墨迹
    cleared = clear_analysis_mask(mask, title_roi=(400, 300, 580, 360))
    assert np.count_nonzero(cleared[:6, :]) == 0  # 外缘噪边条带
    assert np.count_nonzero(cleared[297:363, 397:583]) == 0  # 标题栏（含外扩）
    assert np.count_nonzero(cleared[100:200, 100:300]) > 0  # 主体区域保留


# ---------------------------------------------------------------------------
# 场景 1：红章压尺寸数字 → 抑制后 OCR 正常读数
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not HAS_FONT, reason="缺少 arial.ttf 测试字体")
def test_suppress_red_stamps_allows_ocr_to_read_digits() -> None:
    from modules.ocr_engine import LocalOcrEngine, suppress_red_stamps

    img = Image.new("RGB", (420, 170), "white")
    draw = ImageDraw.Draw(img)
    draw.text((40, 40), "128", font=_font(64), fill="black")
    img = _blend_red_stamp(img, (60, 20, 370, 145), 6)

    clean_np, stats = suppress_red_stamps(img)
    assert stats.get("stamp_detected") is True
    clean = Image.fromarray(clean_np)
    lines = LocalOcrEngine().recognize_image(clean)
    texts = " ".join(line.text for line in lines)
    assert "128" in texts, f"去红章后 OCR 未能读出被压尺寸数字: {texts!r}"


# ---------------------------------------------------------------------------
# 场景 1 + 2：端到端——红章压轮廓、宽横排 + 高竖排 → 宽高齐全且截图保留红章
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not HAS_FONT, reason="缺少 arial.ttf 测试字体")
def test_pdf_section_stamp_overlap_rotated_height_and_stamp_kept(tmp_path: Path) -> None:
    from modules.ocr_engine import LocalOcrEngine

    source = _save_as_scan_pdf(_stamp_e2e_image(), tmp_path / "scan.pdf", tmp_path)
    out = tmp_path / "out.png"
    result, dims = pdf_section(str(source), str(out), ocr_engine=LocalOcrEngine())

    assert result.get("verified"), f"截面定位失败: {dims.get('reason')!r}"
    assert dims.get("subject_basis") == "verified_scan_outline"
    assert dims.get("width_mm") == 120, f"宽度读取异常: {dims.get('width_mm')!r}"
    assert dims.get("height_mm") == 80, f"竖排高度读取异常: {dims.get('height_mm')!r}"
    # 红章被识别并在证据中记录
    assert dims.get("red_stamp_suppression", {}).get("stamp_detected") is True
    # 最终截图必须从原始图裁剪：红章信息完整保留
    section = np.asarray(Image.open(out).convert("RGB"))
    red_pixels = int(
        ((section[:, :, 0] > 140) & (section[:, :, 0].astype("int16") - section[:, :, 1] > 60)).sum()
    )
    assert red_pixels >= 200, f"输出截图丢失红章（红像素 {red_pixels}）"
    # 截图未被误判为整页
    assert section.shape[0] < 0.78 * 1000 and section.shape[1] < 0.78 * 1400


# ---------------------------------------------------------------------------
# 场景 2（新分支单元）：宽已核实但高缺失 → 竖排恢复补全；被守护值不得复活
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not HAS_FONT, reason="缺少 arial.ttf 测试字体")
def test_recover_height_from_rotated_recovers_and_respects_guard() -> None:
    from modules.ocr_engine import LocalOcrEngine

    img = Image.new("RGB", (1000, 720), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((400, 300, 850, 600), outline="black", width=4)
    draw.line((310, 300, 310, 600), fill="black", width=2)
    # 字形完整位于尺寸线左侧（右缘距线约 5px），cx=278 → 距线 32px
    _paste_vertical_text(img, 241, 370, "80", 56)

    engine = LocalOcrEngine()
    binary = profile_mask(img)
    lines = scan_lines(binary)
    body = [400, 300, 850, 600]

    recovered = _recover_height_from_rotated(img, binary, [], lines, body, engine, {})
    assert recovered is not None, "竖排高恢复失败"
    assert recovered.get("trusted") is True
    assert recovered.get("value_mm") == 80, f"竖排高数值异常: {recovered.get('value_mm')!r}"

    # 已被局部尺寸守护降级的值不得被竖排恢复复活（宁缺毋滥）
    blocked = _recover_height_from_rotated(img, binary, [], lines, body, engine, {"height_mm": {"value_mm": 80.0}})
    assert blocked is None, "被守护降级的局部值被错误复活"


# ---------------------------------------------------------------------------
# 场景 3：四边墨迹覆盖率不足的异形单一大截面 → 粗线形态学兜底
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not HAS_FONT, reason="缺少 arial.ttf 测试字体")
def test_thick_line_fallback_for_irregular_single_section(tmp_path: Path) -> None:
    img = Image.new("RGB", (1400, 1000), "white")
    draw = ImageDraw.Draw(img)
    # L 形异形截面（粗实线轮廓），无尺寸标注：四边闭环/开口/圆形路径均无法定位
    points = [(350, 300), (800, 300), (800, 450), (550, 450), (550, 650), (350, 650), (350, 300)]
    draw.line(points, fill="black", width=5, joint="curve")
    # 干扰细线（细标注线）与孤立文字块
    draw.line((200, 250, 900, 250), fill="black", width=1)
    draw.text((1000, 200), "NOTE", font=_font(24), fill="black")

    source = _save_as_scan_pdf(img, tmp_path / "odd.pdf", tmp_path)
    out = tmp_path / "odd_section.png"
    result, dims = pdf_section(str(source), str(out), ocr_engine=None)

    assert result.get("verified"), f"粗线兜底定位失败: {dims.get('reason')!r}"
    assert dims.get("subject_basis") == "verified_thick_line_fallback"
    # 无标注 → 宽高留空待核对（宁缺毋滥）
    assert dims.get("width_mm") is None and dims.get("height_mm") is None
    # 截图应以异形主体为中心（不收整页、不被细线带偏）
    crop = result["crop_bbox"]
    body_center_x = (350 + 800) / 2
    section = Image.open(out)
    assert section.width < 0.78 * 1400
    assert abs(crop[0] + (crop[2] - crop[0]) / 2 - body_center_x) < 350


# ---------------------------------------------------------------------------
# 场景 4：explicit_pair_profile 像素跨度/数值比例一致性守卫（DK2406-02 回归）
# ---------------------------------------------------------------------------


def _dim_entry(text: str, bbox: tuple) -> dict:
    return {"text": text, "bbox": bbox, "trusted": True}


def _inject_matches(monkeypatch, width_matches, height_matches):
    """把构造的尺寸标注匹配注入 collect_dimension_matches，隔离 OCR/几何依赖。"""
    import modules.pdf_section_geometry as geo

    matches = {"width_mm": width_matches, "height_mm": height_matches}
    monkeypatch.setattr(geo, "collect_dimension_matches", lambda *a, **k: matches)


def test_explicit_pair_profile_rejects_skewed_ratio(monkeypatch) -> None:
    """DK2406-02: 水平 22mm/100px + 竖直 3mm/317px 严重失调，必须拒绝拼合。"""
    mask = np.zeros((1000, 1400), dtype=np.uint8)
    # pixel_ratio = 317/100 = 3.17, val_ratio = 3/22 = 0.136 → skew ≈ 23.3 > 2.2
    horizontal = (200, 300, 250, 0, _dim_entry("22", (240, 240, 260, 260)), (200, 250, 300, 250), 22.0)
    vertical = (100, 417, 200, 0, _dim_entry("3", (190, 250, 210, 270)), (200, 100, 200, 417), 3.0)
    _inject_matches(monkeypatch, [horizontal], [vertical])

    result = explicit_pair_profile(mask, [], [], None, lambda x: x)
    assert result is None, "像素跨度与数值比例严重失调的标注绝不能拼成矩形（会误报 22×3）"


def test_explicit_pair_profile_accepts_consistent_ratio(monkeypatch) -> None:
    """比例一致的正常标注（120×80）仍可正常拼合，守卫不得误伤。"""
    mask = np.zeros((1000, 1400), dtype=np.uint8)
    # pixel_ratio = 400/600 = 0.667, val_ratio = 80/120 = 0.667 → skew = 1.0
    horizontal = (100, 700, 400, 0, _dim_entry("120", (390, 390, 410, 410)), (100, 400, 700, 400), 120.0)
    vertical = (100, 500, 400, 0, _dim_entry("80", (390, 290, 410, 310)), (400, 100, 400, 500), 80.0)
    _inject_matches(monkeypatch, [horizontal], [vertical])

    result = explicit_pair_profile(mask, [], [], None, lambda x: x)
    assert result is not None, "比例一致的标注应正常拼合"
    assert result[3] == "verified_explicit_pair"
    assert result[0] == [100, 100, 700, 500]


def test_explicit_pair_profile_accepts_moderate_skew(monkeypatch) -> None:
    """偏差处于 2.2 阈值内（skew≈1.67）的标注应放行，验证阈值边界不过严。"""
    mask = np.zeros((1000, 1400), dtype=np.uint8)
    # pixel_ratio = 200/400 = 0.5, val_ratio = 30/100 = 0.3 → skew = 1.667 < 2.2
    horizontal = (100, 500, 300, 0, _dim_entry("100", (290, 290, 310, 310)), (100, 300, 500, 300), 100.0)
    vertical = (100, 300, 300, 0, _dim_entry("30", (290, 190, 310, 210)), (300, 100, 300, 300), 30.0)
    _inject_matches(monkeypatch, [horizontal], [vertical])

    result = explicit_pair_profile(mask, [], [], None, lambda x: x)
    assert result is not None and result[3] == "verified_explicit_pair"


# ---------------------------------------------------------------------------
# 场景 5：异常 title_roi 守卫——超大/覆盖主体中心/图外的 ROI 不得清场
# ---------------------------------------------------------------------------

def test_explicit_pair_profile_rejects_detached_roughness_even_with_matching_scale(monkeypatch) -> None:
    mask = np.zeros((1000, 1400), dtype=np.uint8)
    horizontal = (1120, 1176, 200, 18, _dim_entry("3.2", (1122, 160, 1164, 188)),
                  (1120, 200, 1176, 200), 3.2)
    vertical = (360, 745, 520, 18, _dim_entry("22", (480, 490, 507, 570)),
                (520, 360, 520, 745), 22.0)
    _inject_matches(monkeypatch, [horizontal], [vertical])
    assert explicit_pair_profile(mask, [], [], None, lambda text: text) is None


def test_open_profile_recovers_one_sided_tolerance_from_supported_width_strip():
    from types import SimpleNamespace
    from modules.section_preview import _recover_open_profile_width

    mask = np.zeros((600, 900), dtype=np.uint8)
    mask[205:241, [300, 490]] = 255
    entries = [_dim_entry("22±0.2", (209, 315, 225, 365))]
    lines = [('height_mm', (225, 240, 225, 460)),
             ('width_mm', (300, 205, 490, 205)),
             ('width_mm', (300, 205, 460, 205)),
             ('width_mm', (300, 240, 490, 240)),
             ('height_mm', (300, 240, 300, 460))]

    class OCR:
        def recognize_image(self, crop):
            w, h = crop.size
            return [SimpleNamespace(text='19-0. 3', confidence=.94,
                                    bbox=[w*.37, h*.35, w*.63, h*.87])]

    image = Image.new('RGB', (900, 600))
    body, crop, annotations, _ = _recover_open_profile_width(image, mask, entries, lines, OCR())
    assert body == [300, 240, 490, 460]
    assert crop[2] == 490
    assert {axis: ann['value_mm'] for axis, ann in annotations.items()} == {'width_mm': 19, 'height_mm': 22}

def test_clear_analysis_mask_rejects_anomalous_title_roi() -> None:
    mask = np.zeros((400, 600), dtype="uint8")
    mask[20:380, 20:580] = 255  # 主体墨迹铺满，任何误清场都可被计数发现
    baseline = int(np.count_nonzero(mask))

    warnings: list[str] = []
    oversized = clear_analysis_mask(mask, title_roi=(0, 0, 600, 400), warnings=warnings)
    assert "title_roi_too_large" in warnings
    assert int(np.count_nonzero(oversized)) == baseline

    warnings.clear()
    centered = clear_analysis_mask(mask, title_roi=(150, 100, 450, 300), warnings=warnings)
    assert "title_roi_covers_subject_center" in warnings
    assert int(np.count_nonzero(centered)) == baseline

    warnings.clear()
    offscreen = clear_analysis_mask(mask, title_roi=(-500, -500, -100, -100), warnings=warnings)
    assert "title_roi_out_of_image" in warnings
    assert int(np.count_nonzero(offscreen)) == baseline


# ---------------------------------------------------------------------------
# 场景 6：小数+公差粘连归一化（DK2406 "274.50.3"）
# ---------------------------------------------------------------------------
def test_normalize_dimension_text_glued_decimal_tolerance() -> None:
    assert _normalize_dimension_text("274.50.3") == "274.5±0.3"
    assert _normalize_dimension_text("274. 50. 3") == "274.5±0.3"
    # 单段小数与既有 200. 2 规则不得被误伤
    assert _normalize_dimension_text("274.5") == "274.5"
    assert _normalize_dimension_text("274. 5") == "274.5"
    assert _normalize_dimension_text("200. 2") == "20±0.2"


# ---------------------------------------------------------------------------
# 场景 7：双尺度一致 + 位置重合时 conf=0.90 即 trusted
# ---------------------------------------------------------------------------
def test_dual_scale_consistent_entry_trusted_at_090(monkeypatch, tmp_path: Path) -> None:
    import modules.pdf_section_geometry as geo
    from modules.section_preview import pdf_section

    class _Line:
        def __init__(self, text, bbox, confidence):
            self.text = text
            self.bbox = bbox
            self.confidence = confidence

    class _Engine:
        def __init__(self):
            self.calls = 0

        def recognize_image(self, image):
            self.calls += 1
            if self.calls == 1:
                return [_Line("120", (100.0, 100.0, 200.0, 130.0), 0.90)]
            if self.calls == 2:
                # 1.3x 图上 bbox；除以 1.3 后与首次完全重合
                return [_Line("120", (130.0, 130.0, 260.0, 169.0), 0.90)]
            return []

    captured = {}

    def _capture(mask, entries, lines, number, normalizer):
        captured["entries"] = list(entries)
        return None

    monkeypatch.setattr(geo, "overall_scan_profile", _capture)
    monkeypatch.setattr(geo, "explicit_pair_profile", lambda *a, **k: None)
    monkeypatch.setattr(geo, "round_scan_profile", lambda *a, **k: None)
    monkeypatch.setattr(geo, "thick_line_profile", lambda *a, **k: None)

    source = _save_as_scan_pdf(
        Image.new("RGB", (420, 300), "white"), tmp_path / "dual.pdf", tmp_path
    )
    pdf_section(str(source), str(tmp_path / "dual_section.png"), ocr_engine=_Engine())

    matches = [e for e in captured.get("entries", []) if e["text"] == "120"]
    assert matches, "双尺度 OCR 条目未被采集"
    assert matches[0]["trusted"] is True, "conf=0.90 的双尺度一致条目应判为 trusted"


# ---------------------------------------------------------------------------
# 场景 8：横版长尺寸线、小尺寸紧凑截面、局部小腔防截胡与国标/边框守护（DT2372 回归）
# ---------------------------------------------------------------------------
def test_collect_dimension_matches_accepts_wide_landscape_span() -> None:
    import re
    from modules.pdf_section_geometry import collect_dimension_matches

    mask = np.zeros((1984, 2806), dtype=np.uint8)
    entries = [{"text": "218±0.5", "bbox": [1310.0, 430.0, 1450.0, 465.0], "trusted": True, "locatable": True}]
    # 1940 px 位于横版页面 69% 宽处（超过旧阈值 0.66*1984=1309，但小于 0.76*2806=2132）
    lines = [("width_mm", (400.0, 470.0, 2340.0, 470.0))]
    num_re = re.compile(r"([0-9]+(?:\.[0-9]+)?)(?:\s*±\s*[0-9]+(?:\.[0-9]+)?)?", re.I)

    matches = collect_dimension_matches(mask, entries, lines, num_re, lambda s: s)
    assert len(matches["width_mm"]) == 1
    assert matches["width_mm"][0][6] == 218.0


def test_overall_scan_profile_rejects_tolerance_frame_and_subcavity_hijack(monkeypatch) -> None:
    import re
    import modules.pdf_section_geometry as geo

    # 构造 1000×1400 画布：整件宽 900px(200..1100)，高 300px(300..600)，但四边仅左半边闭合
    mask = np.zeros((1000, 1400), dtype=np.uint8)
    # 整件粗框（L 型连通，顶边右半缺失导致整体四边不过，但左子腔 200..450 闭合）
    cv2_ok = True
    try:
        import cv2
    except ImportError:
        cv2_ok = False
    assert cv2_ok
    cv2.rectangle(mask, (200, 300), (1100, 600), 255, 5)
    # 清空右上角水平边形成台阶缺口，同时保留左子腔竖隔墙
    mask[294:308, 460:1110] = 0
    cv2.line(mask, (450, 300), (450, 600), 255, 5)

    num_re = re.compile(r"([0-9]+(?:\.[0-9]+)?)", re.I)
    # 场景 A：仅匹配公差 0.5mm × 64mm → 必须被 <1.0mm / 比例失调守卫拦截
    tol_h = (200.0, 450.0, 290.0, 10.0, _dim_entry("0.5", (300.0, 260.0, 340.0, 282.0)), (200.0, 290.0, 450.0, 290.0), 0.5)
    vert = (300.0, 600.0, 180.0, 10.0, _dim_entry("64", (150.0, 420.0, 174.0, 480.0)), (180.0, 300.0, 180.0, 600.0), 64.0)
    monkeypatch.setattr(geo, "collect_dimension_matches", lambda *a, **k: {"width_mm": [tol_h], "height_mm": [vert]})
    monkeypatch.setattr(geo, "thick_line_profile", lambda *a, **k: None)
    assert geo.overall_scan_profile(mask, [], [], num_re, lambda s: s) is None

    # 场景 B：左子腔 27mm 闭合通过四边校验，但真实粗线连通主体宽 900px >> 250px → 由粗线全身接管
    sub_h = (200.0, 450.0, 290.0, 10.0, _dim_entry("27", (300.0, 260.0, 340.0, 282.0)), (200.0, 290.0, 450.0, 290.0), 27.0)
    monkeypatch.setattr(geo, "collect_dimension_matches", lambda *a, **k: {"width_mm": [sub_h], "height_mm": [vert]})
    monkeypatch.undo()
    # 重新注入 matches，但不屏蔽 thick_line_profile，验证真实 thick_line_profile 接管整件
    monkeypatch.setattr(geo, "collect_dimension_matches", lambda *a, **k: {"width_mm": [sub_h], "height_mm": [vert]})
    res = geo.overall_scan_profile(mask, [], [], num_re, lambda s: s)
    assert res is not None and res[3] == "verified_thick_line_fallback"
    assert res[0][2] - res[0][0] >= 880


def test_thick_line_profile_accepts_compact_centered_section() -> None:
    import cv2
    from modules.pdf_section_geometry import thick_line_profile

    mask = np.zeros((1000, 1400), dtype=np.uint8)
    # 居中小型实心开口 C 形截面（约 100×180 px），周围带细标注线（模拟紧凑型材占比）
    cv2.line(mask, (650, 350), (750, 350), 255, 6)
    cv2.line(mask, (650, 350), (650, 530), 255, 6)
    cv2.line(mask, (650, 530), (750, 530), 255, 6)
    # 细干扰线
    cv2.line(mask, (590, 350), (590, 530), 255, 2)

    res = thick_line_profile(mask)
    assert res is not None and res[3] == "verified_thick_line_fallback"
    body = res[0]
    assert 640 <= body[0] <= 660 and 740 <= body[2] <= 760
    assert 340 <= body[1] <= 360 and 520 <= body[3] <= 540


def test_read_thick_line_dimensions_skips_border_and_uses_entries_fallback() -> None:
    from modules.section_preview import _read_thick_line_dimensions

    class _NoopEngine:
        def recognize_image(self, _img):
            return []

    image = Image.new("RGB", (2806, 1984), "white")
    body = [332, 685, 2341, 969]
    lines = [
        # 左侧页面外框（1536px 仅 overlap 284px < 45% span），必须过滤
        ("height_mm", (218.0, 327.0, 218.0, 1863.0)),
        # 真实高标注线 43±0.5（251px，overlap=100% span）
        ("height_mm", (2484.0, 692.0, 2484.0, 943.0)),
        # 真实宽标注线 324±0.8（1909px）
        ("width_mm", (415.0, 597.0, 2324.0, 597.0)),
    ]
    entries = [
        {"text": "324±0.8", "bbox": [1307.0, 537.0, 1434.0, 595.0], "trusted": True},
        {"text": "43±0.5", "bbox": [2434.0, 738.0, 2480.0, 896.0], "trusted": True},
    ]
    res = _read_thick_line_dimensions(image, body, lines, _NoopEngine(), entries=entries)
    assert res["width_mm"]["value_mm"] == 324.0
    assert res["height_mm"]["value_mm"] == 43.0


def test_normalize_unilateral_negative_tolerance_and_preserves_ranges() -> None:
    assert _normalize_dimension_text("78-0. 4") == "78±0.4"
    assert _normalize_dimension_text("11-0.3") == "11±0.3"
    assert _normalize_dimension_text("0-3") == "0-3"
    assert _normalize_dimension_text("120-400") == "120-400"
    assert _normalize_dimension_text("2-2.05") == "2-2.05"


def test_match_trusted_entry_prefers_multichar_over_stray_digit() -> None:
    from modules.section_preview import _match_trusted_entry_on_line

    entries = [
        {"text": "19±0.2", "bbox": [1236.0, 655.0, 1275.0, 782.0], "trusted": True},
        {"text": "2", "bbox": [1238.0, 745.0, 1272.0, 775.0], "trusted": True},
    ]
    res = _match_trusted_entry_on_line(entries, (1276.0, 553.0, 1276.0, 886.0), "height_mm", 1984)
    assert res is not None and res["value_mm"] == 19.0


def test_overall_scan_profile_rejects_wall_thickness_on_wide_span(monkeypatch) -> None:
    import re
    import cv2
    import modules.pdf_section_geometry as geo

    mask = np.zeros((1000, 1400), dtype=np.uint8)
    cv2.rectangle(mask, (400, 350), (740, 500), 255, 4)
    num_re = re.compile(r"([0-9]+(?:\.[0-9]+)?)", re.I)
    # 2mm 跨 340px (170 px/mm > 75) 只能是壁厚，不能充当截面总宽
    wall_h = (400.0, 740.0, 330.0, 10.0, _dim_entry("2", (560.0, 305.0, 580.0, 326.0)), (400.0, 330.0, 740.0, 330.0), 2.0)
    wall_v = (350.0, 500.0, 760.0, 10.0, _dim_entry("2.5", (768.0, 410.0, 795.0, 445.0)), (760.0, 350.0, 760.0, 500.0), 2.5)
    monkeypatch.setattr(geo, "collect_dimension_matches", lambda *a, **k: {"width_mm": [wall_h], "height_mm": [wall_v]})
    monkeypatch.setattr(geo, "thick_line_profile", lambda *a, **k: None)
    assert geo.overall_scan_profile(mask, [], [], num_re, lambda s: s) is None


def test_is_covered_by_thick_and_rotated_wall_guard(monkeypatch) -> None:
    import modules.pdf_section_geometry as geo
    import modules.section_preview as sp

    assert sp._is_covered_by_thick([920, 658, 1273, 900], [771, 585, 2135, 993]) is True
    assert sp._is_covered_by_thick([771, 585, 2135, 993], [771, 585, 2135, 993]) is False

    # _recover_height_from_rotated 必须拒绝局部壁厚 3.0mm（同向存在 150.0mm）
    small_h = (1129.0, 1316.0, 1040.0, 12.0, _dim_entry("3", (1000.0, 1210.0, 1030.0, 1240.0)), (1040.0, 1129.0, 1040.0, 1316.0), 3.0)
    full_h = (285.0, 1185.0, 761.0, 14.0, _dim_entry("150±0.3", (732.0, 672.0, 760.0, 800.0)), (761.0, 285.0, 761.0, 1185.0), 150.0)
    monkeypatch.setattr(sp, "_rotated_dimension_entries", lambda *_a, **_k: [_dim_entry("3", (1000.0, 1210.0, 1030.0, 1240.0))])
    monkeypatch.setattr(geo, "collect_dimension_matches", lambda *a, **k: {"width_mm": [], "height_mm": [small_h, full_h]})
    monkeypatch.setattr(sp, "_read_overall_dimension_strip", lambda *_a, **_k: {"value_mm": 3.0, "bbox": [1000, 1210, 1030, 1240]})
    body = [1055, 1129, 1847, 1316]
    assert sp._recover_height_from_rotated(Image.new("RGB", (2806, 1984), "white"), np.zeros((1984, 2806), dtype=np.uint8), [], [], body, object(), {}) is None


def test_read_thick_line_dimensions_rejects_smaller_partial_flange() -> None:
    from types import SimpleNamespace
    from modules.section_preview import _read_thick_line_dimensions

    class _StripOnlyEngine:
        def recognize_image(self, img):
            if max(img.size) >= 2000:
                raise AssertionError("has_rotated_entries=True 时不应重复执行整页旋转 OCR")
            return [SimpleNamespace(text="24.4±0.3", bbox=[150.0, 10.0, 300.0, 42.0], confidence=0.99)]

    image = Image.new("RGB", (2806, 1984), "white")
    body = [1074, 682, 1784, 1109]
    lines = [("width_mm", (1294.0, 684.0, 1782.0, 684.0))]
    entries = [
        {"text": "40±0.3", "bbox": [1477.0, 1072.0, 1603.0, 1110.0], "trusted": True, "locatable": True},
        {"text": "24.4±0.3", "bbox": [1463.0, 591.0, 1617.0, 625.0], "trusted": True, "locatable": True},
    ]
    res = _read_thick_line_dimensions(image, body, lines, _StripOnlyEngine(), entries=entries, has_rotated_entries=True)
    assert "width_mm" not in res
    res2 = _read_thick_line_dimensions(image, body, [], _StripOnlyEngine(), entries=entries, has_rotated_entries=True)
    assert res2 == {}


def test_thick_line_profile_recovers_wide_thin_plate_and_ignores_thin_borders() -> None:
    import cv2
    import modules.pdf_section_geometry as geo

    mask = np.zeros((1984, 2806), dtype=np.uint8)
    # 4px 页面图框线（必须被 Tier 3 的 min_thickness_px 剔除）
    cv2.rectangle(mask, (140, 72), (2670, 1885), 255, 3)
    # 中央超宽薄壁底板 [278..2563, 696..750]（壁厚 4px -> 擦除 5x5 后仅剩 4x4 层级 3 可检出）
    cv2.rectangle(mask, (278, 696), (2563, 750), 255, 4)
    res = geo.thick_line_profile(mask)
    assert res is not None
    body, _, _, basis = res
    assert basis == "verified_thick_line_fallback"
    assert 270 <= body[0] <= 285 and 2555 <= body[2] <= 2570
    assert 690 <= body[1] <= 702 and 744 <= body[3] <= 756
