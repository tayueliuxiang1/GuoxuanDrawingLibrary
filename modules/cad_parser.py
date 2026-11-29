"""DXF 矢量结构分析、全量原生 CAD 文字与块实体递归提取及高清预览渲染模块（Milestone 3 沙箱版本）。

Milestone 3 增强点：
1. 升级 `render_dxf_preview`（1400x990 高清画布 + Windows 中文字体适配）：
   递归投影普通/嵌套 INSERT 块、LWPOLYLINE、POLYLINE、ARC、CIRCLE 以及真实缩放变换后的
   TEXT / MTEXT / ATTRIB / ATTDEF / MULTILEADER / DIMENSION 中文与字母数字文字（彻底解决 `fc_07` 纯线无字预览盲区）。
2. 完整保留 Milestone 1/2 递归展开、Matrix44 世界坐标与图框/线段抽取能力。
"""

from __future__ import annotations

import logging
import math
import re
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

import ezdxf
from ezdxf import bbox as ezdxf_bbox
from ezdxf.math import Matrix44, Vec3
from ezdxf.tools.text import plain_mtext
from PIL import Image, ImageDraw, ImageFont

from modules.spatial_index import merge_collinear_segments
from modules.split_models import FrameBox

ATTRIBUTE_SHEET_METHOD = "frameless_attribute_block"
CAD_SHEET_BOUNDARY_VERSION = 2

logger = logging.getLogger("guoxuan")

# P1：双层图框去重 —— 内框占外框面积占比达到该阈值才判定为“双线套框”并合并
DOUBLE_FRAME_MERGE_RATIO = 0.78
# P1：拼图子框保护 —— 处于该面积占比区间且彼此独立的子框不静默吞并
SUBFRAME_PROTECT_MIN_RATIO = 0.08
SUBFRAME_PROTECT_MAX_RATIO = 0.45
SUBFRAME_PROTECT_MAX_IOU = 0.10
# P1：局部详图/放大图面积阈值（小于同空间最大主图框面积该比例时拦截）
DETAIL_VIEW_MAX_AREA_RATIO = 0.35

BOM_HEADER_KEYWORDS: Tuple[str, ...] = ("序号", "代号", "图号", "名称", "数量", "材料", "单重", "备注")
DETAIL_VIEW_KEYWORDS: Tuple[str, ...] = ("局部放大", "详图", "大样", "放大图")
_TITLE_ANCHOR_KEYWORDS: Tuple[str, ...] = ("图号", "图纸编号", "图样代号", "代号", "DWG NO", "DRAWING NO")
_DETAIL_SCALE_RE = re.compile(r"(?:^|[^0-9])(\d{1,2})\s*[:：]\s*1(?![0-9])")
_DETAIL_VIEW_LABEL_RE = re.compile(r"(?:^|[^A-Za-z])([A-Z])\s*[-–]\s*([A-Z])(?![A-Za-z])")

@dataclass
class DxfSummary:
    file_path: str
    dxf_version: str
    layouts: List[str]
    block_count: int
    entity_count: int


@dataclass
class ExtractedCadText:
    text: str
    source_type: str  # cad_attribute | cad_attdef | cad_text | cad_block_text | cad_mleader | cad_dimension | cad_tolerance
    tag: str = ""
    x: float = 0.0
    y: float = 0.0
    bbox: Optional[List[float]] = None
    entity_type: str = "TEXT"
    entity_role: str = "annotation"  # annotation | dimension
    layer: str = "0"
    is_visible: bool = True
    block_path: str = ""
    handle: str = ""


def _decode_dxf_special_chars(raw: str) -> str:
    """解码 DXF 常见特殊符号（%%c -> Ø，%%p -> ±，%%d -> °，%%v -> 空格）并剥除 MTEXT 内联格式。"""
    s = (raw or "").strip()
    if not s:
        return ""
    if "\\" in s or "{" in s:
        try:
            s = plain_mtext(s, split=False)
        except Exception:
            pass
    s = (
        s.replace("%%c", "Ø")
        .replace("%%C", "Ø")
        .replace("%%p", "±")
        .replace("%%P", "±")
        .replace("%%d", "°")
        .replace("%%D", "°")
        .replace("%%v", " ")
        .replace("%%V", " ")
        .replace("%%u", "")
        .replace("%%U", "")
    )
    return re.sub(r"[ \t]+", " ", s).strip()


def _resolve_text_local_point(ent) -> Tuple[float, float, float]:
    """针对 DXF TEXT/ATTRIB/ATTDEF 解析真实局部定位点（考虑 halign/valign 与 align_point）。"""
    ins = getattr(ent.dxf, "insert", None)
    ix = float(ins.x) if ins is not None else 0.0
    iy = float(ins.y) if ins is not None else 0.0
    iz = float(ins.z) if ins is not None else 0.0

    halign = int(getattr(ent.dxf, "halign", 0) or 0)
    valign = int(getattr(ent.dxf, "valign", 0) or 0)
    ap = getattr(ent.dxf, "align_point", None)
    if (halign != 0 or valign != 0) and ap is not None:
        ax, ay, az = float(ap.x), float(ap.y), float(ap.z)
        # 若组码 11 为有效非零点，或组码 10 本身也在原点，采用组码 11 align_point
        ap_is_zero = abs(ax) < 1e-9 and abs(ay) < 1e-9 and abs(az) < 1e-9
        ins_is_zero = abs(ix) < 1e-9 and abs(iy) < 1e-9 and abs(iz) < 1e-9
        if not ap_is_zero or ins_is_zero:
            return (ax, ay, az)
    return (ix, iy, iz)


def _transform_point(pt: Tuple[float, float, float], matrix: Optional[Matrix44]) -> Tuple[float, float]:
    if matrix is None:
        return (float(pt[0]), float(pt[1]))
    res = matrix.transform(Vec3(pt[0], pt[1], pt[2]))
    return (float(res.x), float(res.y))


def _transform_bbox(
    bb: Optional[Tuple[float, float, float, float]],
    matrix: Optional[Matrix44],
    fallback_xy: Tuple[float, float],
) -> List[float]:
    if bb is None:
        return [fallback_xy[0], fallback_xy[1], fallback_xy[0], fallback_xy[1]]
    if matrix is None:
        return [float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])]
    corners = [
        Vec3(bb[0], bb[1], 0.0),
        Vec3(bb[2], bb[1], 0.0),
        Vec3(bb[2], bb[3], 0.0),
        Vec3(bb[0], bb[3], 0.0),
    ]
    t_pts = [matrix.transform(c) for c in corners]
    xs = [p.x for p in t_pts]
    ys = [p.y for p in t_pts]
    return [float(min(xs)), float(min(ys)), float(max(xs)), float(max(ys))]


def inspect_dxf_summary(dxf_path: str | Path) -> DxfSummary:
    """使用 ezdxf 只读读取 DXF 基础结构信息。"""
    p = Path(dxf_path)
    if not p.is_file():
        raise FileNotFoundError(f"DXF 文件不存在: {p}")
    doc = ezdxf.readfile(str(p))
    layouts = [layout.name for layout in doc.layouts]
    block_count = len(doc.blocks)
    entity_count = len(doc.modelspace())
    return DxfSummary(
        file_path=str(p),
        dxf_version=doc.dxfversion,
        layouts=layouts,
        block_count=block_count,
        entity_count=entity_count,
    )


def safe_entity_bbox(entity) -> Optional[Tuple[float, float, float, float]]:
    """安全计算单个 DXF 实体的二维包围盒 (min_x, min_y, max_x, max_y)。"""
    try:
        box = ezdxf_bbox.extents([entity], fast=True)
        if box.has_data:
            return (float(box.extmin.x), float(box.extmin.y), float(box.extmax.x), float(box.extmax.y))
    except Exception:
        pass
    try:
        etype = entity.dxftype()
        if etype in {"TEXT", "ATTRIB", "ATTDEF"}:
            px, py, _ = _resolve_text_local_point(entity)
            return (px, py, px, py)
        if etype in {"MTEXT", "INSERT", "TOLERANCE", "POINT"}:
            pt = entity.dxf.insert if etype != "POINT" else entity.dxf.location
            return (float(pt.x), float(pt.y), float(pt.x), float(pt.y))
        if etype == "LINE":
            s, e = entity.dxf.start, entity.dxf.end
            return (min(s.x, e.x), min(s.y, e.y), max(s.x, e.x), max(s.y, e.y))
        if etype in {"CIRCLE", "ARC"}:
            c = entity.dxf.center
            r = float(getattr(entity.dxf, "radius", 0.0) or 0.0)
            return (float(c.x - r), float(c.y - r), float(c.x + r), float(c.y + r))
        if etype == "DIMENSION":
            pts = []
            for attr in ("defpoint", "defpoint2", "defpoint3", "text_midpoint"):
                v = getattr(entity.dxf, attr, None)
                if v is not None:
                    pts.append((float(v.x), float(v.y)))
            if pts:
                return (
                    min(p[0] for p in pts),
                    min(p[1] for p in pts),
                    max(p[0] for p in pts),
                    max(p[1] for p in pts),
                )
        if etype == "MULTILEADER":
            ctx = getattr(entity, "context", None)
            mt = getattr(ctx, "mtext", None) if ctx else None
            ins = getattr(mt, "insert", None) if mt else None
            if ins is not None:
                return (float(ins.x), float(ins.y), float(ins.x), float(ins.y))
        if etype == "LEADER":
            verts = list(getattr(entity, "vertices", []) or [])
            if verts:
                return (
                    min(float(v.x) for v in verts),
                    min(float(v.y) for v in verts),
                    max(float(v.x) for v in verts),
                    max(float(v.y) for v in verts),
                )
    except Exception:
        pass
    return None


def _is_approx_rect_points(pts: List[Tuple[float, float]]) -> Optional[Tuple[float, float, float, float]]:
    if len(pts) < 4:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    w, h = max_x - min_x, max_y - min_y
    if w < 20.0 or h < 20.0:
        return None
    tol = max(1e-2, 0.015 * max(w, h))
    for x, y in pts:
        on_x = abs(x - min_x) <= tol or abs(x - max_x) <= tol
        on_y = abs(y - min_y) <= tol or abs(y - max_y) <= tol
        if not (on_x and on_y):
            return None
    aspect = max(w / h, h / w)
    if aspect > 6.0:
        return None
    return (min_x, min_y, max_x, max_y)


def _polygon_area(pts: List[Tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    area2 = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
    return abs(area2) * 0.5


def _is_irregular_closed_frame(pts: List[Tuple[float, float]]) -> Optional[Tuple[float, float, float, float]]:
    """支持缺角、L 形多边形或斜置矩形等不规则工程闭合图框（排除细长异形零件断面）。"""
    if len(pts) < 4:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    w, h = max_x - min_x, max_y - min_y
    if w < 90.0 or h < 65.0:
        return None
    aspect = max(w / max(1e-3, h), h / max(1e-3, w))
    if aspect > 5.5:
        return None
    bbox_area = w * h
    poly_area = _polygon_area(pts)
    if bbox_area <= 0 or poly_area < 5500.0:
        return None
    fill_ratio = poly_area / bbox_area
    if fill_ratio < 0.45:
        return None
    return (min_x, min_y, max_x, max_y)


def _detect_4line_rectangles(layout, *, repair=True) -> List[Tuple[float, float, float, float, str]]:
    """从独立 LINE 实体中识别水平/垂直线段围成的矩形框。"""
    h_lines: List[Tuple[float, float, float, float]] = []
    v_lines: List[Tuple[float, float, float, float]] = []
    for ent in layout:
        if ent.dxftype() != "LINE":
            continue
        s, e = ent.dxf.start, ent.dxf.end
        dx, dy = abs(s.x - e.x), abs(s.y - e.y)
        if dy <= 0.5 and dx >= 60.0:
            h_lines.append((dx, (s.y + e.y) / 2.0, min(s.x, e.x), max(s.x, e.x)))
        elif dx <= 0.5 and dy >= 50.0:
            v_lines.append((dy, (s.x + e.x) / 2.0, min(s.y, e.y), max(s.y, e.y)))

    # 断线桥接（复用 spatial_index 共线合并能力）：先合并被文字/尺寸线/剖面填充打断的
    # 共线正交边线（仅短缺口桥接），再执行原有的四线矩形配对与尺寸/长宽比过滤。
    # 桥接阈值按图形范围自适应，且严格小于相邻独立图框间距，避免把两个相邻独立图框误连。
    if repair and (h_lines or v_lines):
        xs_all: List[float] = []
        ys_all: List[float] = []
        for _, y, hx1, hx2 in h_lines:
            xs_all.extend((hx1, hx2))
            ys_all.append(y)
        for _, x, vy1, vy2 in v_lines:
            ys_all.extend((vy1, vy2))
            xs_all.append(x)
        extent = max(
            1.0,
            (max(xs_all) - min(xs_all)) if xs_all else 1.0,
            (max(ys_all) - min(ys_all)) if ys_all else 1.0,
        )
        bridge_gap = max(16.0, min(30.0, 0.02 * extent))
        align_tol = max(2.0, 0.01 * extent)
        h_canon = [(hx1, y, hx2, y) for _, y, hx1, hx2 in h_lines]
        v_canon = [(x, vy1, x, vy2) for _, x, vy1, vy2 in v_lines]
        merged = merge_collinear_segments(h_canon + v_canon, align_tol=align_tol, max_bridge_gap=bridge_gap)
        h_lines = []
        v_lines = []
        for x1, y1, x2, y2 in merged:
            if abs(y2 - y1) <= abs(x2 - x1):
                h_lines.append((abs(x2 - x1), (y1 + y2) / 2.0, min(x1, x2), max(x1, x2)))
            else:
                v_lines.append((abs(y2 - y1), (x1 + x2) / 2.0, min(y1, y2), max(y1, y2)))

    rects: List[Tuple[float, float, float, float, str]] = []
    if len(h_lines) < 2 or len(v_lines) < 2:
        return rects

    h_lines.sort(key=lambda t: t[0])
    v_list = [(x, y1, y2) for _, x, y1, y2 in v_lines]
    anchors = None
    n_h = len(h_lines)
    for i in range(n_h):
        l1, y1, hx1, hx2 = h_lines[i]
        tol = max(1.0, 0.02 * l1)
        for j in range(i + 1, n_h):
            l2, y2, h2x1, h2x2 = h_lines[j]
            if l2 - l1 > 2.0 * tol:
                break
            if abs(y1 - y2) < 50.0:
                continue
            if abs(hx1 - h2x1) > tol or abs(hx2 - h2x2) > tol:
                continue
            ymin, ymax = min(y1, y2), max(y1, y2)
            xmin, xmax = (hx1 + h2x1) / 2.0, (hx2 + h2x2) / 2.0
            has_left = any(abs(vx - xmin) <= tol and vy1 <= ymin + tol and vy2 >= ymax - tol for vx, vy1, vy2 in v_list)
            has_right = any(abs(vx - xmax) <= tol and vy1 <= ymin + tol and vy2 >= ymax - tol for vx, vy1, vy2 in v_list)
            if has_left and has_right:
                aspect = max((xmax - xmin) / (ymax - ymin), (ymax - ymin) / (xmax - xmin))
                if aspect <= 5.5:
                    parent_rect = (xmin, ymin, xmax, ymax, "four_lines_rect")
                    if not repair:
                        separators = sorted({
                            vx for vx, vy1, vy2 in v_list
                            if xmin + 65 <= vx <= xmax - 65
                            and vy1 <= ymin + 1 and vy2 >= ymax - 1
                        })
                        boundaries = [xmin, *separators, xmax]
                        if separators and all(b - a >= 65 for a, b in zip(boundaries, boundaries[1:])):
                            if anchors is None:
                                anchors = _native_drawing_anchors(layout)
                            slots = [(a, b) for a, b in zip(boundaries, boundaries[1:])]
                            if all(any(a < x < b and ymin < y < ymin + (ymax - ymin) * .35
                                       for x, y in anchors) for a, b in slots):
                                rects.extend((a, ymin, b, ymax, "four_lines_rect") for a, b in slots)
                                continue
                    rects.append(parent_rect)
    return rects


def _native_drawing_anchors(layout):
    """Use standalone native drawing numbers as spatial evidence, not file names."""
    from modules.drawing_identity import (
        STRICT_DRAWING_NO_RE, TITLE_PROJECT_REVISION_NO_RE, is_noise_code, normalize_drawing_no,
    )

    anchors = []
    for text in extract_texts_from_layout(layout, doc=layout.doc):
        if not text.is_visible or text.entity_role == "dimension":
            continue
        code = normalize_drawing_no(text.text)
        if ("-" in code and any(ch.isdigit() for ch in code)
                and (STRICT_DRAWING_NO_RE.fullmatch(code) or TITLE_PROJECT_REVISION_NO_RE.fullmatch(code))
                and not is_noise_code(code)):
            anchors.append((text.x, text.y))
    return anchors


def _rect_iou(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


def _contains(outer: Tuple[float, float, float, float], inner: Tuple[float, float, float, float], tol: float = 2.0) -> bool:
    return (
        outer[0] - tol <= inner[0]
        and outer[1] - tol <= inner[1]
        and outer[2] + tol >= inner[2]
        and outer[3] + tol >= inner[3]
    )


def _binding_edge_feature(outer: Tuple[float, float, float, float], inner: Tuple[float, float, float, float]) -> bool:
    """判定是否符合国标装订边/内外框间距特征：内框四周留边均匀（装订边 a≈25、其余 c≈5~10 的量级）。"""
    left = inner[0] - outer[0]
    bottom = inner[1] - outer[1]
    right = outer[2] - inner[2]
    top = outer[3] - inner[3]
    margins = [left, bottom, right, top]
    if min(margins) < 2.0:
        return False
    return max(margins) / max(1e-6, min(margins)) <= 2.4


def _nested_area_ratio(cand_box: Tuple[float, float, float, float], kept_box: Tuple[float, float, float, float]) -> float:
    """内层候选框面积 / 外层保留框面积（用于双层图框与拼图子框区分）。"""
    cand_area = max(1e-6, (cand_box[2] - cand_box[0]) * (cand_box[3] - cand_box[1]))
    kept_area = max(1e-6, (kept_box[2] - kept_box[0]) * (kept_box[3] - kept_box[1]))
    return cand_area / kept_area


def detect_frames_in_layout(layout, space_name: str) -> List[FrameBox]:
    """从 DXF 空间中识别标准矩形及不规则闭合工程图框（去重及合并双线套框）。"""
    raw_rects: List[Tuple[float, float, float, float, str]] = []

    for ent in layout:
        etype = ent.dxftype()
        if etype == "LWPOLYLINE":
            pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
            is_closed = bool(ent.closed) or (
                len(pts) >= 4 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1.0
            )
            if is_closed:
                rect = _is_approx_rect_points(pts)
                if rect:
                    raw_rects.append((*rect, "lwpolyline_rect"))
                else:
                    irreg = _is_irregular_closed_frame(pts)
                    if irreg:
                        raw_rects.append((*irreg, "lwpolyline_irregular_poly"))
        elif etype == "POLYLINE" and ent.is_2d_polyline:
            pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
            if ent.is_closed or (
                len(pts) >= 4 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1.0
            ):
                rect = _is_approx_rect_points(pts)
                if rect:
                    raw_rects.append((*rect, "polyline_rect"))
                else:
                    irreg = _is_irregular_closed_frame(pts)
                    if irreg:
                        raw_rects.append((*irreg, "polyline_irregular_poly"))
        elif etype == "INSERT":
            bname = str(ent.dxf.name).upper()
            if any(k in bname for k in ("FRAME", "BORDER", "TITLE", "TK", "图框", "A0", "A1", "A2", "A3", "A4")):
                bb = safe_entity_bbox(ent)
                if bb and (bb[2] - bb[0]) >= 50.0 and (bb[3] - bb[1]) >= 50.0:
                    raw_rects.append((*bb, "insert_frame_block"))

    intact = _detect_4line_rectangles(layout, repair=False)
    raw_rects.extend(intact)
    for repaired in _detect_4line_rectangles(layout):
        # A repaired perimeter can fill a gap, but cannot replace an
        # overlapping perimeter already supported by actual line endpoints.
        if not any(_rect_iou(repaired[:4], border[:4]) > 0.10 for border in intact):
            raw_rects.append(repaired)
    if not raw_rects:
        return []

    raw_rects.sort(key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), reverse=True)
    max_area = (raw_rects[0][2] - raw_rects[0][0]) * (raw_rects[0][3] - raw_rects[0][1])

    kept: List[Tuple[float, float, float, float, str]] = []
    # 记录每个保留外框下的嵌套子框候选（含模糊地带），用于拼图子框保护与追溯
    # 记录以“保留候选元组”为键（而非索引），保证 kept.sort() 重排后标记仍落到正确图框
    nested_records: Dict[Tuple[float, float, float, float, str], List[Dict[str, Any]]] = {}
    uncertain_kept: set = set()
    # 中度重叠（移植 PDF uncertain_overlap 语义）：0.25 < iou <= 0.72 的候选记录在保留框上，禁止静默丢弃
    uncertain_overlap_records: Dict[Tuple[float, float, float, float, str], List[Dict[str, Any]]] = {}
    for cand in raw_rects:
        c_box = cand[:4]
        cw, ch = c_box[2] - c_box[0], c_box[3] - c_box[1]
        if cw < 65.0 or ch < 50.0:
            continue
        c_area = cw * ch
        if c_area < max_area * 0.015:
            continue
        merged_into_existing = False
        for k in kept:
            k_box = k[:4]
            if _contains(k_box, c_box):
                # 嵌套关系：一律先做面积占比校验，区分“双层图框/装订边”与“一张大图拼多个小零件”
                area_ratio = _nested_area_ratio(c_box, k_box)
                if area_ratio >= DOUBLE_FRAME_MERGE_RATIO or _binding_edge_feature(k_box, c_box):
                    # 双层图框/装订边：判定为内框并吞并，debug 日志记录被合并的内框坐标
                    logger.debug(
                        "double_frame_merged outer=%s inner=%s area_ratio=%.3f",
                        [round(v, 1) for v in k_box],
                        [round(v, 1) for v in c_box],
                        area_ratio,
                        extra={
                            "event_type": "double_frame_merged",
                            "outer_bbox": [round(v, 1) for v in k_box],
                            "inner_bbox": [round(v, 1) for v in c_box],
                            "area_ratio": round(area_ratio, 4),
                        },
                    )
                    merged_into_existing = True
                    break
                if area_ratio < SUBFRAME_PROTECT_MIN_RATIO:
                    # 微小嵌套构件（标题栏表格/公差表/标注框等，< 8% 外框面积）：
                    # 恢复原有吞并行为，绝不作为独立图纸产出
                    merged_into_existing = True
                    break
                if SUBFRAME_PROTECT_MIN_RATIO <= area_ratio <= SUBFRAME_PROTECT_MAX_RATIO:
                    # 拼图子框候选：先记录，不吞并，待“≥2 个彼此独立”判定后再决定是否标黄
                    nested_records.setdefault(k, []).append(
                        {"bbox": [round(v, 1) for v in c_box], "area_ratio": round(area_ratio, 4), "kind": "protected_subframe"}
                    )
                    merged_into_existing = True
                    break
                # 0.45~0.78 的嵌套属于模糊地带：子框严禁静默吞并也严禁独立成框出图——
                # 仅在外框元数据打标（nested_subframes_uncertain → 下游强制 pending_review），
                # 候选坐标完整保留在 nested_subframe_meta 中供人工核对，绝不作为独立 unit 放行。
                uncertain_kept.add(k)
                nested_records.setdefault(k, []).append(
                    {"bbox": [round(v, 1) for v in c_box], "area_ratio": round(area_ratio, 4), "kind": "ambiguous_nested"}
                )
                merged_into_existing = True
                break
            cand_iou = _rect_iou(c_box, k_box)
            if cand_iou > 0.72:
                # 非包含的部分重叠近似重合框：按原规则合并
                merged_into_existing = True
                break
            if 0.25 < cand_iou <= 0.72:
                # 中度重叠（对齐 PDF uncertain_overlap 语义）：严禁静默丢弃或强行合并；
                # 候选不再独立成框（避免重叠垃圾单元），但在保留框上标记 uncertain_overlap
                # 并完整记录重叠对象坐标与 IoU 数值，供下游强制 pending_review 人工核对。
                uncertain_overlap_records.setdefault(k, []).append(
                    {"bbox": [round(v, 1) for v in c_box], "iou": round(cand_iou, 4)}
                )
                merged_into_existing = True
                break
        if not merged_into_existing:
            kept.append(cand)

    # 拼图子框保护：外框内部包含 ≥2 个面积占比 0.08~0.45 且彼此不重叠（iou<0.1）的独立子框时，
    # 严禁静默吞并，在候选框元数据标记 nested_subframes_uncertain=True（供下游标黄转人工核对）
    for key, subs in nested_records.items():
        band_boxes = [
            tuple(s["bbox"])
            for s in subs
            if SUBFRAME_PROTECT_MIN_RATIO <= float(s["area_ratio"]) <= SUBFRAME_PROTECT_MAX_RATIO
        ]
        independent_count = 0
        for i, b in enumerate(band_boxes):
            if all(_rect_iou(b, other) < SUBFRAME_PROTECT_MAX_IOU for j, other in enumerate(band_boxes) if j != i):
                independent_count += 1
        if independent_count >= 2:
            uncertain_kept.add(key)

    kept.sort(key=lambda r: (-round(r[3], 1), round(r[0], 1)))

    frames: List[FrameBox] = []
    for x1, y1, x2, y2, method in kept:
        key = (x1, y1, x2, y2, method)
        w, h = x2 - x1, y2 - y1
        if h > w:
            default_roi = [x1, y1, x2, y1 + 0.28 * h]
        else:
            default_roi = [x2 - 0.52 * w, y1, x2, y1 + 0.28 * h]
        frame = FrameBox(
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            source_space=space_name,
            detection_method=method,
            title_block_roi=default_roi,
        )
        if key in uncertain_kept:
            # 动态元数据（FrameBox 无 slots）：下游据此标黄转人工核对
            frame.nested_subframes_uncertain = True
            frame.nested_subframe_meta = {
                "nested_candidates": nested_records.get(key, []),
                "protect_rule": ">=2 independent subframes with area_ratio in [0.08, 0.45] and pairwise iou < 0.1",
            }
            logger.info(
                "nested_subframes_uncertain space=%s bbox=%s candidates=%d",
                space_name,
                [round(v, 1) for v in (x1, y1, x2, y2)],
                len(nested_records.get(key, [])),
                extra={
                    "event_type": "nested_subframes_uncertain",
                    "source_space": space_name,
                    "bbox": [round(v, 1) for v in (x1, y1, x2, y2)],
                    "nested_candidates": nested_records.get(key, []),
                },
            )
        if key in uncertain_overlap_records:
            # 动态元数据：中度重叠标记与证据（重叠对象坐标 + IoU），下游透传 pending_review
            frame.uncertain_overlap = True
            frame.uncertain_overlap_meta = {
                "overlaps": uncertain_overlap_records[key],
                "rule": "0.25 < iou <= 0.72 partial overlap, manual review required",
            }
            logger.info(
                "uncertain_overlap space=%s bbox=%s overlaps=%d",
                space_name,
                [round(v, 1) for v in (x1, y1, x2, y2)],
                len(uncertain_overlap_records[key]),
                extra={
                    "event_type": "uncertain_overlap",
                    "source_space": space_name,
                    "bbox": [round(v, 1) for v in (x1, y1, x2, y2)],
                    "overlaps": uncertain_overlap_records[key],
                },
            )
        frames.append(frame)
    return frames


def _text_point_in_bbox(x: float, y: float, box: Tuple[float, float, float, float], tol: float = 3.0) -> bool:
    return box[0] - tol <= x <= box[2] + tol and box[1] - tol <= y <= box[3] + tol


def _text_bbox_intersects(tb: Optional[List[float]], box: Tuple[float, float, float, float], tol: float = 0.5) -> bool:
    if not tb or len(tb) < 4:
        return False
    return not (tb[2] < box[0] - tol or tb[0] > box[2] + tol or tb[3] < box[1] - tol or tb[1] > box[3] + tol)


def _hint_has_title_anchor(hint: Any) -> bool:
    """判断标题栏提示是否命中“标准标题栏锚点”（网格存在且有图号/代号类锚定标识）。"""
    if hint is None:
        return False
    if isinstance(hint, dict):
        grid_found = bool(hint.get("grid_found"))
        has_code = bool(hint.get("has_code_label"))
        keywords = list(hint.get("keywords_matched") or [])
    else:
        grid_found = bool(getattr(hint, "grid_found", False))
        has_code = bool(getattr(hint, "has_code_label", False))
        keywords = list(getattr(hint, "keywords_matched", []) or [])
    if not grid_found:
        return False
    if has_code:
        return True
    for kw in keywords:
        kw_text = str(kw)
        for key in _TITLE_ANCHOR_KEYWORDS:
            if key in kw_text or kw_text in key:
                return True
    return False


def _classify_non_drawing_frame(
    frame: FrameBox,
    scoped_texts: List[ExtractedCadText],
    max_frame_area: float,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """对未命中标题栏锚点的候选框做反向验证，返回 (过滤原因, 证据)。"""
    blob_texts = [str(t.text or "").strip() for t in scoped_texts if str(t.text or "").strip()]

    # 明细表（BOM）拦截：高频命中 ≥3 个表头关键词
    bom_hits = [kw for kw in BOM_HEADER_KEYWORDS if any(kw in txt for txt in blob_texts)]
    if len(bom_hits) >= 3:
        return "bom_table_frame", {
            "bom_keywords_hit": bom_hits,
            "text_count": len(blob_texts),
        }

    # 局部详图/放大图拦截：语义关键词或放大比例/视图标记，且面积明显小于同空间最大主图框
    detail_hits = [kw for kw in DETAIL_VIEW_KEYWORDS if any(kw in txt for txt in blob_texts)]
    scale_hit = False
    view_label_hit = False
    scale_markers: List[str] = []
    for txt in blob_texts:
        m = _DETAIL_SCALE_RE.search(txt)
        if m and int(m.group(1)) >= 2:
            scale_hit = True
            scale_markers.append(txt)
        if _DETAIL_VIEW_LABEL_RE.search(txt):
            view_label_hit = True
    if detail_hits or scale_hit or view_label_hit:
        area = max(1e-6, (frame.x2 - frame.x1) * (frame.y2 - frame.y1))
        area_ratio = area / max(1e-6, max_frame_area)
        if max_frame_area > 0 and area < DETAIL_VIEW_MAX_AREA_RATIO * max_frame_area:
            return "detail_view_frame", {
                "detail_keywords_hit": detail_hits,
                "scale_marker_hit": scale_hit,
                "scale_markers": scale_markers[:5],
                "view_label_hit": view_label_hit,
                "area_ratio_to_max_frame": round(area_ratio, 4),
            }
    return None, {}


def filter_non_drawing_frames(
    frames: List[FrameBox],
    texts: List[ExtractedCadText],
    title_block_hints: Any = None,
) -> Tuple[List[FrameBox], List[Dict[str, Any]]]:
    """物理出图前的轻量级语义过滤（明细表 BOM / 局部详图）。

    仅对未命中标准标题栏锚点的候选框触发反向验证，避免误杀正式图纸；
    被过滤框完整记录坐标与过滤原因，保证可追溯。
    title_block_hints 支持逐框提示列表 / {"per_frame": [...]} / 单一提示（应用于所有框）。
    返回 (保留图框列表, 过滤记录列表)。
    """
    if not frames:
        return [], []

    if isinstance(title_block_hints, dict) and "per_frame" in title_block_hints:
        hints: List[Any] = list(title_block_hints.get("per_frame") or [])
    elif isinstance(title_block_hints, (list, tuple)):
        hints = list(title_block_hints)
    else:
        hints = [title_block_hints] * len(frames)
    while len(hints) < len(frames):
        hints.append(None)

    max_area_by_space: Dict[str, float] = {}
    for f in frames:
        area = max(1e-6, (f.x2 - f.x1) * (f.y2 - f.y1))
        if area > max_area_by_space.get(f.source_space, 0.0):
            max_area_by_space[f.source_space] = area

    kept: List[FrameBox] = []
    filtered_records: List[Dict[str, Any]] = []
    for idx, frame in enumerate(frames):
        fbox = (frame.x1, frame.y1, frame.x2, frame.y2)
        if _hint_has_title_anchor(hints[idx] if idx < len(hints) else None):
            kept.append(frame)
            continue
        scoped = [
            t
            for t in texts
            if _text_point_in_bbox(t.x, t.y, fbox, tol=3.0) or _text_bbox_intersects(t.bbox, fbox, tol=0.5)
        ]
        reason, evidence = _classify_non_drawing_frame(frame, scoped, max_area_by_space.get(frame.source_space, 0.0))
        if reason is None:
            kept.append(frame)
            continue
        record = {
            "source_space": frame.source_space,
            "detection_method": frame.detection_method,
            "reason": reason,
            "bbox": [frame.x1, frame.y1, frame.x2, frame.y2],
            "x1": frame.x1,
            "y1": frame.y1,
            "x2": frame.x2,
            "y2": frame.y2,
            "evidence": evidence,
        }
        filtered_records.append(record)
        logger.info(
            "non_drawing_frame_filtered reason=%s space=%s bbox=%s",
            reason,
            frame.source_space,
            [round(v, 1) for v in fbox],
            extra={"event_type": "non_drawing_frame_filtered", **record},
        )
    return kept, filtered_records


def _split_elongated_cluster(
    boxes: List[Tuple[float, float, float, float]],
    space_name: str,
    *,
    min_sub_entities: int = 15,
) -> List[FrameBox]:
    """把一个长条巨型簇沿长轴二次切分为多个独立截面簇。

    紧密排布的系列截面（如 DT2229 整版 14 个断面）在 gap_tol 偏大时会被
    连成一整条，且贯穿性长线/大文本进一步把它锁成单簇。本函数：
      1. 临时剔除跨度超过短边 2.5 倍的贯穿性实体（整行外框线、长中心线）；
      2. 沿长轴做一维区间投影，用自适应 gap 合并连通区间寻找明显空白间隙；
      3. 每个有效子簇实体数 >= min_sub_entities 且满足最小尺寸门槛才保留。
    切不出 >= 2 个有效子簇时返回空列表，交由调用方维持原逻辑。
    """
    if len(boxes) < 200:
        return []
    bx1 = min(b[0] for b in boxes)
    by1 = min(b[1] for b in boxes)
    bx2 = max(b[2] for b in boxes)
    by2 = max(b[3] for b in boxes)
    width, height = bx2 - bx1, by2 - by1
    if width <= 0 or height <= 0:
        return []
    if max(width / height, height / width) < 3.5:
        return []

    horizontal = width >= height
    short_side = min(width, height)
    gap_tol = min(8.0, short_side * 0.03)
    max_span = short_side * 2.5

    # ① 剔除贯穿性长实体（跨度沿长轴超过短边 2.5 倍）
    keyed: List[Tuple[float, float, Tuple[float, float, float, float]]] = []
    for bb in boxes:
        span = (bb[2] - bb[0]) if horizontal else (bb[3] - bb[1])
        if span > max_span:
            continue
        lo, hi = (bb[0], bb[2]) if horizontal else (bb[1], bb[3])
        keyed.append((lo, hi, bb))
    if len(keyed) < min_sub_entities * 2:
        return []

    # ② 一维区间投影 + 连通合并，寻找沿长轴的空白间隙
    keyed.sort(key=lambda item: (item[0], item[1]))
    groups: List[List[Tuple[float, float, float, float]]] = []
    cur_hi = keyed[0][1]
    cur_boxes = [keyed[0][2]]
    for lo, hi, bb in keyed[1:]:
        if lo <= cur_hi + gap_tol:
            cur_hi = max(cur_hi, hi)
            cur_boxes.append(bb)
        else:
            groups.append(cur_boxes)
            cur_hi, cur_boxes = hi, [bb]
    groups.append(cur_boxes)

    # ③ 逐子簇做实体数与最小尺寸门槛校验
    result: List[FrameBox] = []
    for sub in groups:
        if len(sub) < min_sub_entities:
            continue
        x1 = min(b[0] for b in sub) - 2.0
        y1 = min(b[1] for b in sub) - 2.0
        x2 = max(b[2] for b in sub) + 2.0
        y2 = max(b[3] for b in sub) + 2.0
        sw, sh = x2 - x1, y2 - y1
        if sw < 65.0 or sh < 50.0:
            continue
        roi = [x1, y1, x2, y1 + 0.35 * sh]
        result.append(
            FrameBox(
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                source_space=space_name,
                detection_method="frameless_long_cluster_resplit",
                title_block_roi=roi,
            )
        )

    if len(result) >= 2:
        logger.info(
            "frameless_long_cluster_resplit base_bbox=%s short_side=%.1f gap=%.2f "
            "dropped_long=%d sub_clusters=%d",
            [round(v, 1) for v in (bx1, by1, bx2, by2)],
            short_side,
            gap_tol,
            len(boxes) - len(keyed),
            len(result),
        )
        return result
    return []


def detect_frameless_clusters(
    layout,
    space_name: str,
    *,
    gap_tol: float = 25.0,
    min_total_entities: int = 20,
    min_cluster_entities: int = 10,
) -> List[FrameBox]:
    """当未检测到标准封闭图框时，按空间空白间隙聚类检测多张并排无框图纸区域。"""
    entities = list(layout)
    if len(entities) < min_total_entities:
        return []

    boxes: List[Tuple[float, float, float, float]] = []
    for ent in entities:
        bb = safe_entity_bbox(ent)
        if bb is None:
            continue
        w, h = bb[2] - bb[0], bb[3] - bb[1]
        if w > 8000.0 or h > 8000.0:
            continue
        boxes.append(bb)

    n = len(boxes)
    if n < min_total_entities:
        return []

    indexed = sorted(enumerate(boxes), key=lambda item: item[1][0])
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    pad = gap_tol
    for pos_i in range(n):
        idx_i, bi = indexed[pos_i]
        reach_x = bi[2] + pad
        for pos_j in range(pos_i + 1, n):
            idx_j, bj = indexed[pos_j]
            if bj[0] > reach_x:
                break
            if not (bi[3] + pad < bj[1] or bj[3] + pad < bi[1]):
                union(idx_i, idx_j)

    comps: Dict[int, List[Tuple[float, float, float, float]]] = {}
    for i, bb in enumerate(boxes):
        comps.setdefault(find(i), []).append(bb)

    clusters: List[FrameBox] = []
    # 保留每个簇的源实体框（按对象 id 索引，去重合并时同步 extend），供长条簇二次切分使用
    source_by_id: Dict[int, List[Tuple[float, float, float, float]]] = {}
    for comp_boxes in comps.values():
        if len(comp_boxes) < min_cluster_entities:
            continue
        x1 = min(b[0] for b in comp_boxes) - 2.0
        y1 = min(b[1] for b in comp_boxes) - 2.0
        x2 = max(b[2] for b in comp_boxes) + 2.0
        y2 = max(b[3] for b in comp_boxes) + 2.0
        w, h = x2 - x1, y2 - y1
        if w < 65.0 or h < 50.0:
            continue
        roi = [x1, y1, x2, y1 + 0.35 * h]
        cluster = FrameBox(
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            source_space=space_name,
            detection_method="frameless_spatial_cluster",
            title_block_roi=roi,
        )
        clusters.append(cluster)
        source_by_id[id(cluster)] = list(comp_boxes)

    if len(clusters) >= 2:
        # 嵌套去重过滤：若小簇被另一大簇完全包含，或交集占小簇面积 >= 0.85，
        # 则将小簇吞并进大簇，不再作为独立的 FramelessCluster 重复输出
        clusters.sort(
            key=lambda c: (c.x2 - c.x1) * (c.y2 - c.y1),
            reverse=True,
        )
        kept_clusters: List[FrameBox] = []
        for cand in clusters:
            cand_box = (cand.x1, cand.y1, cand.x2, cand.y2)
            cand_w = max(0.0, cand.x2 - cand.x1)
            cand_h = max(0.0, cand.y2 - cand.y1)
            cand_area = max(1e-6, cand_w * cand_h)
            merged = False
            for parent in kept_clusters:
                p_box = (parent.x1, parent.y1, parent.x2, parent.y2)
                ix1 = max(cand.x1, parent.x1)
                iy1 = max(cand.y1, parent.y1)
                ix2 = min(cand.x2, parent.x2)
                iy2 = min(cand.y2, parent.y2)
                inter_area = (
                    max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
                    if (ix2 > ix1 and iy2 > iy1)
                    else 0.0
                )
                inter_ratio = inter_area / cand_area
                if _contains(p_box, cand_box, tol=2.0) or inter_ratio >= 0.85:
                    parent.x1 = min(parent.x1, cand.x1)
                    parent.y1 = min(parent.y1, cand.y1)
                    parent.x2 = max(parent.x2, cand.x2)
                    parent.y2 = max(parent.y2, cand.y2)
                    pw, ph = parent.x2 - parent.x1, parent.y2 - parent.y1
                    parent.title_block_roi = [parent.x1, parent.y1, parent.x2, parent.y1 + 0.35 * ph]
                    # 同步合并源实体框，保证二次切分能拿到去重后大簇的完整实体集合
                    source_by_id.setdefault(id(parent), []).extend(source_by_id.get(id(cand), []))
                    merged = True
                    logger.debug(
                        "frameless_cluster_nested_merged outer=%s inner=%s inter_ratio=%.3f",
                        [round(v, 1) for v in p_box],
                        [round(v, 1) for v in cand_box],
                        inter_ratio,
                    )
                    break
            if not merged:
                kept_clusters.append(cand)
        clusters = kept_clusters

    if len(clusters) >= 2:
        # A long subgroup may need verification even when the model has
        # other, completely separate groups.
        anchors = None
        resolved = []
        for cluster in clusters:
            subclusters = _split_elongated_cluster(source_by_id[id(cluster)], space_name)
            if subclusters:
                if anchors is None:
                    anchors = _native_drawing_anchors(layout)
                if all(sum(c.x1 < x < c.x2 and c.y1 < y < c.y1 + .35 * c.height
                           for x, y in anchors) == 1 for c in subclusters):
                    resolved.extend(subclusters)
                    continue
            resolved.append(cluster)
        clusters = resolved

    if len(clusters) < 2:
        # 紧密排布的系列截面可能整体连成 1 个巨型长条簇（如 DT2229 整版 14 断面），
        # 直接返回 [] 会退化为整版兜底。此处对最大的那个簇做长轴二次切分，
        # 成功切出 >= 2 个有效子簇则返回，否则维持原逻辑返回 []。
        if clusters and source_by_id:
            largest = max(
                clusters,
                key=lambda c: (c.x2 - c.x1) * (c.y2 - c.y1),
            )
            resplit = _split_elongated_cluster(source_by_id.get(id(largest), []), space_name)
            if len(resplit) >= 2:
                resplit.sort(key=lambda f: (-round(f.y2, 1), round(f.x1, 1)))
                return resplit
        return []
    clusters.sort(key=lambda f: (-round(f.y2, 1), round(f.x1, 1)))
    return clusters


def _attribute_sheet_regions(layout, frames: List[FrameBox]) -> List[FrameBox]:
    """Use repeated drawing data blocks and empty strips to infer sheet extents."""
    from modules.drawing_identity import LABEL_PATTERNS, LABELED_DRAWING_NO_RE, is_noise_code, normalize_drawing_no

    blocks = {}
    for entity in layout.query("INSERT"):
        if not _is_entity_visible(layout.doc, entity)[0]:
            continue
        identifiers = []
        for attr in entity.attribs:
            tag = attr.dxf.tag.strip()
            value = normalize_drawing_no(attr.dxf.text)
            if (LABEL_PATTERNS.fullmatch(tag) or tag in {"模具编号", "产品型号"}) and (
                LABELED_DRAWING_NO_RE.fullmatch(value) and any(ch.isdigit() for ch in value)
                and not is_noise_code(value, allow_short_labeled=True, has_explicit_label=True)
            ) and not (attr.dxf.get("flags", 0) & 1) and _is_entity_visible(
                layout.doc, attr, inherited_layer=entity.dxf.layer
            )[0]:
                identifiers.append(value)
        if identifiers:
            blocks.setdefault(entity.dxf.name.casefold(), []).append((entity, identifiers[0]))

    families = [family for family in blocks.values() if len(family) >= 2]
    if len(families) != 1:
        return []
    family = families[0]
    if len({code for _, code in family}) != len(family):
        return []

    anchors = [safe_entity_bbox(entity) for entity, _ in family]
    if any(box is None or box[2] <= box[0] or box[3] <= box[1] for box in anchors):
        return []
    if any(_contains((frame.x1, frame.y1, frame.x2, frame.y2), box)
           for frame in frames for box in anchors):
        return []

    entities = [(safe_entity_bbox(entity), entity.dxftype()) for entity in layout]
    if any(box is None or not all(map(math.isfinite, box)) for box, _ in entities):
        return []
    for axis in (1, 0):
        anchor_order = sorted(anchors, key=lambda box: box[axis])
        if any(a[axis + 2] >= b[axis] for a, b in zip(anchor_order, anchor_order[1:])):
            continue
        across = 1 - axis
        if max(box[across] for box in anchors) >= min(box[across + 2] for box in anchors):
            continue

        occupied = []
        for low, high in sorted((box[axis], box[axis + 2]) for box, _ in entities):
            if occupied and low <= occupied[-1][1]:
                occupied[-1][1] = max(occupied[-1][1], high)
            else:
                occupied.append([low, high])
        cuts = []
        padding = 2.0
        for left, right in zip(anchor_order, anchor_order[1:]):
            gaps = [(a[1], b[0]) for a, b in zip(occupied, occupied[1:])
                    if left[axis + 2] <= a[1] < b[0] <= right[axis]
                    and b[0] - a[1] >= 0.03 * min(
                        left[axis + 2] - left[axis], right[axis + 2] - right[axis])]
            if len(gaps) != 1:
                break
            low, high = gaps[0]
            cuts.append((low + high) / 2)
            padding = min(padding, (high - low) / 4)
        if len(cuts) != len(anchors) - 1:
            continue

        bands = [[] for _ in anchors]
        for box, kind in entities:
            bands[bisect_right(cuts, box[axis])].append((box, kind))
        geometry = {"LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE", "HATCH", "DIMENSION"}
        if any(not any(kind in geometry for _, kind in band) for band in bands):
            continue
        regions = []
        for band, anchor in zip(bands, anchor_order):
            boxes = [box for box, _ in band]
            x1, y1 = (min(box[index] for box in boxes) - padding for index in (0, 1))
            x2, y2 = (max(box[index] for box in boxes) + padding for index in (2, 3))
            regions.append(FrameBox(x1, y1, x2, y2, "Model", ATTRIBUTE_SHEET_METHOD, list(anchor)))
        if compute_cluster_min_gap(regions) > 0:
            return sorted(regions, key=lambda region: (-round(region.y2, 1), region.x1))
    return []


def _insert_sheet_regions(layout) -> List[FrameBox]:
    """Find disjoint complete sheets represented by top-level block references."""
    inserts = list(layout.query("INSERT"))
    if len(inserts) < 2:
        return []
    # Construction infinite lines do not have finite sheet bounds.
    if len(inserts) < len(layout) / 2:
        return []

    texts = extract_texts_from_layout(layout, doc=layout.doc, include_dimensions=True)
    regions = []
    for entity in inserts:
        if not _is_entity_visible(layout.doc, entity)[0]:
            continue
        box = safe_entity_bbox(entity)
        if not box or not all(map(math.isfinite, box)) or box[2]-box[0] < 65 or box[3]-box[1] < 50:
            continue
        tree = entity.dxf.name
        within = [t for t in texts if t.is_visible and
                  (t.block_path == tree or t.block_path.startswith(tree + ">")) and
                  _text_point_in_bbox(t.x, t.y, box, tol=1)]
        labels = {re.sub(r"\s+", "", t.text) for t in within if t.entity_role != "dimension"}
        if (not labels.intersection({"客户图号", "图号", "图纸编号", "图纸编号名称"})
                or len(labels.intersection({"比例", "图纸版本", "制图/日期", "日期", "材质", "材料"})) < 2
                or not any(t.entity_role == "dimension" for t in within)):
            continue
        regions.append(FrameBox(*box, "Model", "top_level_sheet_insert"))

    if len(regions) != len(inserts):
        return []
    if any(_rect_iou((a.x1,a.y1,a.x2,a.y2), (b.x1,b.y1,b.x2,b.y2)) > 0
           for i, a in enumerate(regions) for b in regions[i+1:]):
        return []
    return sorted(regions, key=lambda region: (-round(region.y2,1), region.x1))


def detect_model_sheet_regions(layout) -> Tuple[List[FrameBox], List[FrameBox]]:
    """Select conventional borders or verified frameless regions for ModelSpace."""
    frames = detect_frames_in_layout(layout, "Model")
    inferred = _attribute_sheet_regions(layout, frames)
    if inferred:
        return [], inferred
    if frames:
        return frames, []
    return [], _insert_sheet_regions(layout) or detect_frameless_clusters(layout, "Model")


def compute_cluster_min_gap(clusters: List[FrameBox]) -> Optional[float]:
    """计算同一布局中多个无框簇之间的最小空白间距，判定边界分离清晰度。"""
    if len(clusters) < 2:
        return None
    min_g = float("inf")
    for i in range(len(clusters)):
        a = clusters[i]
        for j in range(i + 1, len(clusters)):
            b = clusters[j]
            dx = max(0.0, a.x1 - b.x2, b.x1 - a.x2)
            dy = max(0.0, a.y1 - b.y2, b.y1 - a.y2)
            gap = math.hypot(dx, dy)
            if gap < min_g:
                min_g = gap
    return None if min_g == float("inf") else round(min_g, 2)


def _collect_segments_recursive(
    entities,
    *,
    doc,
    segments: List[Tuple[float, float, float, float]],
    include_hidden: bool = True,
    matrix: Optional[Matrix44] = None,
    parent_visible: bool = True,
    visited_blocks: FrozenSet[str] = frozenset(),
    depth: int = 0,
    max_depth: int = 8,
) -> None:
    for ent in entities:
        etype = ent.dxftype()
        vis, _ = _is_entity_visible(doc, ent, parent_visible=parent_visible)
        if not vis and not include_hidden:
            continue
        if etype == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            p1 = (float(s.x), float(s.y), float(s.z))
            p2 = (float(e.x), float(e.y), float(e.z))
            w1 = _transform_point(p1, matrix)
            w2 = _transform_point(p2, matrix)
            segments.append((w1[0], w1[1], w2[0], w2[1]))
        elif etype == "LWPOLYLINE":
            pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
            if len(pts) >= 2:
                n = len(pts)
                pairs = [(pts[i], pts[(i + 1) % n]) for i in range(n if ent.closed else n - 1)]
                for a, b in pairs:
                    w1 = _transform_point((a[0], a[1], 0.0), matrix)
                    w2 = _transform_point((b[0], b[1], 0.0), matrix)
                    segments.append((w1[0], w1[1], w2[0], w2[1]))
        elif etype == "POLYLINE" and ent.is_2d_polyline:
            pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
            if len(pts) >= 2:
                n = len(pts)
                pairs = [(pts[i], pts[(i + 1) % n]) for i in range(n if ent.is_closed else n - 1)]
                for a, b in pairs:
                    w1 = _transform_point((a[0], a[1], 0.0), matrix)
                    w2 = _transform_point((b[0], b[1], 0.0), matrix)
                    segments.append((w1[0], w1[1], w2[0], w2[1]))
        elif etype == "INSERT" and doc is not None and depth < max_depth:
            bname = str(getattr(ent.dxf, "name", "") or "")
            b_up = bname.upper()
            if not bname or bname in visited_blocks or b_up.startswith(("*MODEL_SPACE", "*PAPER_SPACE", "*D")):
                continue
            blk = doc.blocks.get(bname)
            if blk is None:
                continue
            try:
                child_m = ent.matrix44()
                next_m = child_m if matrix is None else (child_m @ matrix)
            except Exception:
                next_m = matrix
            _collect_segments_recursive(
                blk,
                doc=doc,
                segments=segments,
                include_hidden=include_hidden,
                matrix=next_m,
                parent_visible=vis,
                visited_blocks=visited_blocks | {bname},
                depth=depth + 1,
                max_depth=max_depth,
            )


def extract_vector_segments(
    layout,
    *,
    doc=None,
    include_hidden: bool = True,
) -> List[Tuple[float, float, float, float]]:
    """递归展开块并提取空间中全部 LINE / LWPOLYLINE / POLYLINE 二维世界坐标线段（用于标题栏格网重建）。"""
    owner_doc = doc or getattr(layout, "doc", None)
    segs: List[Tuple[float, float, float, float]] = []
    _collect_segments_recursive(
        layout,
        doc=owner_doc,
        segments=segs,
        include_hidden=include_hidden,
    )
    return segs


def _is_entity_visible(doc, ent, inherited_layer: Optional[str] = None, parent_visible: bool = True) -> Tuple[bool, str]:
    layer_name = str(getattr(ent.dxf, "layer", "0") or "0")
    if layer_name == "0" and inherited_layer:
        eff_layer = inherited_layer
    else:
        eff_layer = layer_name
    vis = parent_visible and not bool(getattr(ent.dxf, "invisible", 0))
    if doc is not None and eff_layer in doc.layers:
        try:
            lay_obj = doc.layers.get(eff_layer)
            if lay_obj.is_off() or lay_obj.is_frozen():
                vis = False
        except Exception:
            pass
    return vis, eff_layer


def _format_dimension_text(ent) -> str:
    """将 DIMENSION 实体的重写文字与实测几何数值融合为可读尺寸文本。"""
    raw = str(getattr(ent.dxf, "text", "") or "").strip()
    meas_str = ""
    try:
        mval = ent.get_measurement()
        if isinstance(mval, (int, float)):
            # 清理 IEEE 浮点毛刺（如 83.700012207 -> 83.7）
            rounded = round(float(mval), 3)
            if abs(rounded - round(rounded)) < 1e-6:
                meas_str = f"{int(round(rounded))}" if "." not in f"{rounded:.1f}" else f"{rounded:.1f}".rstrip("0").rstrip(".")
            else:
                meas_str = f"{rounded:.2f}".rstrip("0").rstrip(".")
        elif mval is not None:
            meas_str = str(mval)
    except Exception:
        meas_str = ""

    if not raw:
        return meas_str
    clean = _decode_dxf_special_chars(raw)
    if "<>" in clean and meas_str:
        return clean.replace("<>", meas_str).strip()
    return clean or meas_str


def _collect_entities_recursive(
    entities,
    *,
    doc,
    results: List[ExtractedCadText],
    include_dimensions: bool,
    include_hidden: bool,
    matrix: Optional[Matrix44] = None,
    block_path: str = "",
    inherited_layer: Optional[str] = None,
    parent_visible: bool = True,
    visited_blocks: FrozenSet[str] = frozenset(),
    depth: int = 0,
    max_depth: int = 8,
) -> None:
    for ent in entities:
        etype = ent.dxftype()
        vis, eff_layer = _is_entity_visible(
            doc, ent, inherited_layer=inherited_layer, parent_visible=parent_visible
        )
        if not vis and not include_hidden:
            continue
        handle = str(getattr(ent.dxf, "handle", "") or "")
        in_block = bool(block_path)

        if etype == "TEXT":
            txt = _decode_dxf_special_chars(getattr(ent.dxf, "text", "") or "")
            if txt:
                lpt = _resolve_text_local_point(ent)
                wx, wy = _transform_point(lpt, matrix)
                lbb = safe_entity_bbox(ent)
                wbb = _transform_bbox(lbb, matrix, (wx, wy))
                results.append(
                    ExtractedCadText(
                        text=txt,
                        source_type="cad_block_text" if in_block else "cad_text",
                        x=wx,
                        y=wy,
                        bbox=wbb,
                        entity_type="TEXT",
                        entity_role="annotation",
                        layer=eff_layer,
                        is_visible=vis,
                        block_path=block_path,
                        handle=handle,
                    )
                )
        elif etype == "MTEXT":
            try:
                raw_mt = ent.plain_text() or ""
            except Exception:
                raw_mt = getattr(ent, "text", "") or ""
            txt = _decode_dxf_special_chars(raw_mt)
            if txt:
                ins = ent.dxf.insert
                wx, wy = _transform_point((float(ins.x), float(ins.y), float(ins.z)), matrix)
                lbb = safe_entity_bbox(ent)
                wbb = _transform_bbox(lbb, matrix, (wx, wy))
                results.append(
                    ExtractedCadText(
                        text=txt,
                        source_type="cad_block_text" if in_block else "cad_text",
                        x=wx,
                        y=wy,
                        bbox=wbb,
                        entity_type="MTEXT",
                        entity_role="annotation",
                        layer=eff_layer,
                        is_visible=vis,
                        block_path=block_path,
                        handle=handle,
                    )
                )
        elif etype == "ATTDEF":
            txt = _decode_dxf_special_chars(getattr(ent.dxf, "text", "") or "")
            tag = str(getattr(ent.dxf, "tag", "") or "").strip()
            if txt:
                lpt = _resolve_text_local_point(ent)
                wx, wy = _transform_point(lpt, matrix)
                lbb = safe_entity_bbox(ent)
                wbb = _transform_bbox(lbb, matrix, (wx, wy))
                results.append(
                    ExtractedCadText(
                        text=txt,
                        source_type="cad_attdef",
                        tag=tag,
                        x=wx,
                        y=wy,
                        bbox=wbb,
                        entity_type="ATTDEF",
                        entity_role="annotation",
                        layer=eff_layer,
                        is_visible=vis,
                        block_path=block_path,
                        handle=handle,
                    )
                )
        elif etype == "MULTILEADER":
            ctx = getattr(ent, "context", None)
            mt = getattr(ctx, "mtext", None) if ctx else None
            txt = _decode_dxf_special_chars(getattr(mt, "default_content", "") or "") if mt else ""
            if txt:
                ins = getattr(mt, "insert", None)
                lpt = (float(ins.x), float(ins.y), float(ins.z)) if ins is not None else (0.0, 0.0, 0.0)
                wx, wy = _transform_point(lpt, matrix)
                lbb = safe_entity_bbox(ent)
                wbb = _transform_bbox(lbb, matrix, (wx, wy))
                results.append(
                    ExtractedCadText(
                        text=txt,
                        source_type="cad_mleader",
                        x=wx,
                        y=wy,
                        bbox=wbb,
                        entity_type="MULTILEADER",
                        entity_role="annotation",
                        layer=eff_layer,
                        is_visible=vis,
                        block_path=block_path,
                        handle=handle,
                    )
                )
        elif etype == "DIMENSION" and include_dimensions:
            txt = _format_dimension_text(ent)
            if txt:
                mp = getattr(ent.dxf, "text_midpoint", None) or getattr(ent.dxf, "defpoint", None)
                lpt = (float(mp.x), float(mp.y), float(mp.z)) if mp is not None else (0.0, 0.0, 0.0)
                wx, wy = _transform_point(lpt, matrix)
                lbb = safe_entity_bbox(ent)
                wbb = _transform_bbox(lbb, matrix, (wx, wy))
                results.append(
                    ExtractedCadText(
                        text=txt,
                        source_type="cad_dimension",
                        x=wx,
                        y=wy,
                        bbox=wbb,
                        entity_type="DIMENSION",
                        entity_role="dimension",
                        layer=eff_layer,
                        is_visible=vis,
                        block_path=block_path,
                        handle=handle,
                    )
                )
        elif etype == "TOLERANCE" and include_dimensions:
            txt = _decode_dxf_special_chars(getattr(ent.dxf, "content", "") or "")
            if txt:
                ins = getattr(ent.dxf, "insert", None)
                lpt = (float(ins.x), float(ins.y), float(ins.z)) if ins is not None else (0.0, 0.0, 0.0)
                wx, wy = _transform_point(lpt, matrix)
                lbb = safe_entity_bbox(ent)
                wbb = _transform_bbox(lbb, matrix, (wx, wy))
                results.append(
                    ExtractedCadText(
                        text=txt,
                        source_type="cad_tolerance",
                        x=wx,
                        y=wy,
                        bbox=wbb,
                        entity_type="TOLERANCE",
                        entity_role="dimension",
                        layer=eff_layer,
                        is_visible=vis,
                        block_path=block_path,
                        handle=handle,
                    )
                )
        elif etype == "INSERT":
            bname = str(getattr(ent.dxf, "name", "") or "")
            # 1) 提取外层显式 ATTRIB（注意 ATTRIB 在 DXF 中本身已是插入时刻的父坐标系实体，不再二次乘子块矩阵，除非外层又被 INSERT 包裹）
            supplied_tags: set[str] = set()
            for attrib in getattr(ent, "attribs", []):
                val = _decode_dxf_special_chars(getattr(attrib.dxf, "text", "") or "")
                tag = str(getattr(attrib.dxf, "tag", "") or "").strip()
                if tag:
                    supplied_tags.add(tag.upper())
                if val:
                    apt = _resolve_text_local_point(attrib)
                    wx, wy = _transform_point(apt, matrix)
                    abb = safe_entity_bbox(attrib)
                    wbb = _transform_bbox(abb, matrix, (wx, wy))
                    avis, alayer = _is_entity_visible(doc, attrib, inherited_layer=eff_layer, parent_visible=vis)
                    if avis or include_hidden:
                        results.append(
                            ExtractedCadText(
                                text=val,
                                source_type="cad_attribute",
                                tag=tag,
                                x=wx,
                                y=wy,
                                bbox=wbb,
                                entity_type="ATTRIB",
                                entity_role="annotation",
                                layer=alayer,
                                is_visible=avis,
                                block_path=f"{block_path}>{bname}" if block_path else bname,
                                handle=str(getattr(attrib.dxf, "handle", "") or handle),
                            )
                        )

            # 2) 递归展开 BLOCK 内部非属性文字、未覆盖 ATTDEF 及深层嵌套 INSERT
            if doc is None or not bname or depth >= max_depth:
                continue
            b_up = bname.upper()
            if bname in visited_blocks or b_up.startswith("*MODEL_SPACE") or b_up.startswith("*PAPER_SPACE") or b_up.startswith("*D"):
                continue
            blk = doc.blocks.get(bname)
            if blk is None:
                continue
            try:
                child_m = ent.matrix44()
                next_m = child_m if matrix is None else (child_m @ matrix)
            except Exception:
                next_m = matrix
            next_path = f"{block_path}>{bname}" if block_path else bname

            # 对块定义内部筛选：若外层已有 ATTRIB 覆盖该 tag，则跳过同 tag 的默认 ATTDEF 避免重复
            inner_entities = []
            for be in blk:
                if be.dxftype() == "ATTDEF":
                    btag = str(getattr(be.dxf, "tag", "") or "").strip().upper()
                    if btag and btag in supplied_tags:
                        continue
                inner_entities.append(be)

            _collect_entities_recursive(
                inner_entities,
                doc=doc,
                results=results,
                include_dimensions=include_dimensions,
                include_hidden=include_hidden,
                matrix=next_m,
                block_path=next_path,
                inherited_layer=eff_layer,
                parent_visible=vis,
                visited_blocks=visited_blocks | {bname},
                depth=depth + 1,
                max_depth=max_depth,
            )


def extract_texts_from_layout(
    layout,
    *,
    doc=None,
    include_dimensions: bool = True,
    include_hidden: bool = True,
) -> List[ExtractedCadText]:
    """从 DXF 空间全量提取原生文字：顶层/块内 TEXT/MTEXT、ATTRIB/ATTDEF、MULTILEADER、DIMENSION 与 TOLERANCE。"""
    owner_doc = doc or getattr(layout, "doc", None)
    results: List[ExtractedCadText] = []
    _collect_entities_recursive(
        layout,
        doc=owner_doc,
        results=results,
        include_dimensions=include_dimensions,
        include_hidden=include_hidden,
    )
    return results


_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\ARIALUNI.ttf",
)
_RESOLVED_FONT_PATH: Optional[str] = None
_FONT_CACHE: Dict[int, Any] = {}


def _get_preview_font(size_px: int):
    """按像素高度缓存并加载支持简体中文的 TrueType 字体，失败时平滑降级为默认字体。"""
    global _RESOLVED_FONT_PATH
    sz = max(9, min(30, int(size_px)))
    if sz in _FONT_CACHE:
        return _FONT_CACHE[sz]

    if _RESOLVED_FONT_PATH is None:
        chosen = ""
        for cand in _FONT_CANDIDATES:
            if Path(cand).is_file():
                chosen = cand
                break
        _RESOLVED_FONT_PATH = chosen

    font_obj = None
    if _RESOLVED_FONT_PATH:
        try:
            font_obj = ImageFont.truetype(_RESOLVED_FONT_PATH, sz)
        except Exception:
            font_obj = None
    if font_obj is None:
        font_obj = ImageFont.load_default()
    _FONT_CACHE[sz] = font_obj
    return font_obj


def _matrix_scale(matrix: Optional[Matrix44]) -> float:
    if matrix is None:
        return 1.0
    try:
        origin = matrix.transform(Vec3(0.0, 0.0, 0.0))
        vx = matrix.transform(Vec3(1.0, 0.0, 0.0)) - origin
        vy = matrix.transform(Vec3(0.0, 1.0, 0.0)) - origin
        s = (vx.magnitude + vy.magnitude) * 0.5
        return max(0.05, float(s))
    except Exception:
        return 1.0


def render_dxf_preview(
    dxf_path: str | Path,
    out_png_path: str | Path,
    *,
    layout_name: str = "Model",
    clip_bbox: Optional[Tuple[float, float, float, float]] = None,
    title_roi: Optional[List[float]] = None,
    canvas_w: int = 1400,
    canvas_h: int = 990,
) -> Dict[str, Any]:
    """将 DXF 矢量几何、嵌套块及原生中文/字母文字与尺寸高精度渲染为浅底高清预览 PNG。"""
    doc = ezdxf.readfile(str(dxf_path))
    layout = doc.modelspace() if layout_name == "Model" else doc.layouts.get(layout_name)

    if clip_bbox is None:
        try:
            box = ezdxf_bbox.extents(layout, fast=True)
            if box.has_data:
                clip_bbox = (
                    float(box.extmin.x),
                    float(box.extmin.y),
                    float(box.extmax.x),
                    float(box.extmax.y),
                )
        except Exception:
            clip_bbox = None

    if clip_bbox is None:
        clip_bbox = (0.0, 0.0, 100.0, 70.0)

    min_x, min_y, max_x, max_y = clip_bbox
    span_x = max(1e-3, max_x - min_x)
    span_y = max(1e-3, max_y - min_y)
    pad = 0.06
    view_min_x = min_x - span_x * pad
    view_max_x = max_x + span_x * pad
    view_min_y = min_y - span_y * pad
    view_max_y = max_y + span_y * pad

    vx = max(1e-3, view_max_x - view_min_x)
    vy = max(1e-3, view_max_y - view_min_y)
    scale = min((canvas_w - 40) / vx, (canvas_h - 40) / vy)
    off_x = (canvas_w - vx * scale) / 2.0
    off_y = (canvas_h - vy * scale) / 2.0

    def in_view(wx: float, wy: float) -> bool:
        return (view_min_x <= wx <= view_max_x) and (view_min_y <= wy <= view_max_y)

    def to_px(wx: float, wy: float) -> Tuple[float, float]:
        px = off_x + (wx - view_min_x) * scale
        py = canvas_h - (off_y + (wy - view_min_y) * scale)
        return px, py

    def to_norm_rect(rx1: float, ry1: float, rx2: float, ry2: float) -> List[float]:
        p1x, p1y = to_px(rx1, ry2)
        p2x, p2y = to_px(rx2, ry1)
        return [
            round(max(0.0, min(1.0, p1x / canvas_w)), 5),
            round(max(0.0, min(1.0, p1y / canvas_h)), 5),
            round(max(0.0, min(1.0, p2x / canvas_w)), 5),
            round(max(0.0, min(1.0, p2y / canvas_h)), 5),
        ]

    img = Image.new("RGB", (canvas_w, canvas_h), (252, 253, 255))
    draw = ImageDraw.Draw(img)

    def _draw_text_at(
        wx: float,
        wy: float,
        txt: str,
        *,
        world_h: float,
        fill: Tuple[int, int, int] = (15, 23, 42),
        halign: int = 0,
        max_lines: int = 6,
    ) -> None:
        if not txt or not in_view(wx, wy):
            return
        lines = [ln.strip() for ln in str(txt).splitlines() if ln.strip()][:max_lines]
        if not lines:
            return
        px, py = to_px(wx, wy)
        px_sz = max(9, min(28, int(round(max(1.5, world_h) * scale * 1.15))))
        font_obj = _get_preview_font(px_sz)
        is_ttf = hasattr(font_obj, "path") or _RESOLVED_FONT_PATH != ""
        anchor = None
        if is_ttf:
            if halign in (1, 4):
                anchor = "ms"
            elif halign == 2:
                anchor = "rs"
            else:
                anchor = "ls"
        line_step = max(10.0, px_sz * 1.18)
        for idx_ln, ln_str in enumerate(lines):
            cy_px = py + idx_ln * line_step
            if cy_px < -30 or cy_px > canvas_h + 30:
                continue
            try:
                if anchor:
                    draw.text((px, cy_px), ln_str, fill=fill, font=font_obj, anchor=anchor)
                else:
                    draw.text((px, cy_px - px_sz * 0.8), ln_str, fill=fill, font=font_obj)
            except Exception:
                try:
                    draw.text((px, cy_px - px_sz * 0.8), ln_str, fill=fill, font=font_obj)
                except Exception:
                    pass

    def _draw_entities_recursive(
        ents,
        *,
        matrix: Optional[Matrix44] = None,
        inherited_layer: Optional[str] = None,
        parent_visible: bool = True,
        visited_blocks: FrozenSet[str] = frozenset(),
        depth: int = 0,
        max_depth: int = 8,
    ) -> None:
        m_scale = _matrix_scale(matrix)
        for ent in ents:
            et = ent.dxftype()
            vis, eff_layer = _is_entity_visible(
                doc, ent, inherited_layer=inherited_layer, parent_visible=parent_visible
            )
            if not vis:
                continue
            try:
                if et == "LINE":
                    s, e = ent.dxf.start, ent.dxf.end
                    w1 = _transform_point((float(s.x), float(s.y), float(s.z)), matrix)
                    w2 = _transform_point((float(e.x), float(e.y), float(e.z)), matrix)
                    if in_view(*w1) or in_view(*w2):
                        draw.line([to_px(*w1), to_px(*w2)], fill=(30, 41, 59), width=2)
                elif et == "LWPOLYLINE":
                    raw_pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
                    if len(raw_pts) >= 2:
                        w_pts = [_transform_point((px_w, py_w, 0.0), matrix) for px_w, py_w in raw_pts]
                        if any(in_view(*wp) for wp in w_pts):
                            pts = [to_px(*wp) for wp in w_pts]
                            if ent.closed and len(pts) >= 2:
                                pts.append(pts[0])
                            draw.line(pts, fill=(30, 41, 59), width=2)
                elif et == "POLYLINE" and ent.is_2d_polyline:
                    raw_pts = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
                    if len(raw_pts) >= 2:
                        w_pts = [_transform_point((px_w, py_w, 0.0), matrix) for px_w, py_w in raw_pts]
                        if any(in_view(*wp) for wp in w_pts):
                            pts = [to_px(*wp) for wp in w_pts]
                            if ent.is_closed and len(pts) >= 2:
                                pts.append(pts[0])
                            draw.line(pts, fill=(30, 41, 59), width=2)
                elif et == "CIRCLE":
                    c = ent.dxf.center
                    r = float(getattr(ent.dxf, "radius", 0.0) or 0.0)
                    if r > 1e-6:
                        segs_n = 28
                        pts = []
                        any_in = False
                        for step in range(segs_n + 1):
                            ang = 2.0 * math.pi * step / segs_n
                            wp = _transform_point((float(c.x) + r * math.cos(ang), float(c.y) + r * math.sin(ang), float(c.z)), matrix)
                            if in_view(*wp):
                                any_in = True
                            pts.append(to_px(*wp))
                        if any_in:
                            draw.line(pts, fill=(30, 41, 59), width=2)
                elif et == "ARC":
                    c = ent.dxf.center
                    r = float(getattr(ent.dxf, "radius", 0.0) or 0.0)
                    sa = float(getattr(ent.dxf, "start_angle", 0.0) or 0.0)
                    ea = float(getattr(ent.dxf, "end_angle", 360.0) or 360.0)
                    if ea <= sa:
                        ea += 360.0
                    if r > 1e-6:
                        segs_n = max(8, min(28, int((ea - sa) / 12.0) + 1))
                        pts = []
                        any_in = False
                        for step in range(segs_n + 1):
                            ang = math.radians(sa + (ea - sa) * step / segs_n)
                            wp = _transform_point((float(c.x) + r * math.cos(ang), float(c.y) + r * math.sin(ang), float(c.z)), matrix)
                            if in_view(*wp):
                                any_in = True
                            pts.append(to_px(*wp))
                        if any_in and len(pts) >= 2:
                            draw.line(pts, fill=(30, 41, 59), width=2)
                elif et in {"TEXT", "ATTDEF"}:
                    txt = _decode_dxf_special_chars(getattr(ent.dxf, "text", "") or "")
                    if txt:
                        lpt = _resolve_text_local_point(ent)
                        wx, wy = _transform_point(lpt, matrix)
                        h_val = float(getattr(ent.dxf, "height", 3.5) or 3.5) * m_scale
                        halign = int(getattr(ent.dxf, "halign", 0) or 0)
                        _draw_text_at(wx, wy, txt, world_h=h_val, fill=(15, 23, 42), halign=halign)
                elif et == "MTEXT":
                    try:
                        raw_mt = ent.plain_text() or ""
                    except Exception:
                        raw_mt = getattr(ent, "text", "") or ""
                    txt = _decode_dxf_special_chars(raw_mt)
                    if txt:
                        ins = ent.dxf.insert
                        wx, wy = _transform_point((float(ins.x), float(ins.y), float(ins.z)), matrix)
                        h_val = float(getattr(ent.dxf, "char_height", 3.5) or 3.5) * m_scale
                        _draw_text_at(wx, wy, txt, world_h=h_val, fill=(15, 23, 42), max_lines=5)
                elif et == "MULTILEADER":
                    ctx = getattr(ent, "context", None)
                    mt = getattr(ctx, "mtext", None) if ctx else None
                    txt = _decode_dxf_special_chars(getattr(mt, "default_content", "") or "") if mt else ""
                    if txt:
                        ins = getattr(mt, "insert", None)
                        lpt = (float(ins.x), float(ins.y), float(ins.z)) if ins is not None else (0.0, 0.0, 0.0)
                        wx, wy = _transform_point(lpt, matrix)
                        h_val = float(getattr(mt, "char_height", 3.5) or 3.5) * m_scale
                        _draw_text_at(wx, wy, txt, world_h=h_val, fill=(30, 64, 175), max_lines=4)
                elif et == "DIMENSION":
                    txt = _format_dimension_text(ent)
                    if txt:
                        mp = getattr(ent.dxf, "text_midpoint", None) or getattr(ent.dxf, "defpoint", None)
                        if mp is not None:
                            wx, wy = _transform_point((float(mp.x), float(mp.y), float(mp.z)), matrix)
                            _draw_text_at(wx, wy, txt, world_h=3.2 * m_scale, fill=(100, 116, 139), halign=1, max_lines=1)
                elif et == "INSERT":
                    bname = str(getattr(ent.dxf, "name", "") or "")
                    supplied_tags: set[str] = set()
                    for attrib in getattr(ent, "attribs", []):
                        val = _decode_dxf_special_chars(getattr(attrib.dxf, "text", "") or "")
                        tag = str(getattr(attrib.dxf, "tag", "") or "").strip()
                        if tag:
                            supplied_tags.add(tag.upper())
                        avis, _ = _is_entity_visible(doc, attrib, inherited_layer=eff_layer, parent_visible=vis)
                        if val and avis:
                            apt = _resolve_text_local_point(attrib)
                            wx, wy = _transform_point(apt, matrix)
                            h_val = float(getattr(attrib.dxf, "height", 3.5) or 3.5) * m_scale
                            halign = int(getattr(attrib.dxf, "halign", 0) or 0)
                            _draw_text_at(wx, wy, val, world_h=h_val, fill=(15, 23, 42), halign=halign)

                    b_up = bname.upper()
                    if not bname or depth >= max_depth or bname in visited_blocks or b_up.startswith(("*MODEL_SPACE", "*PAPER_SPACE", "*D")):
                        continue
                    blk = doc.blocks.get(bname)
                    if blk is None:
                        continue
                    try:
                        child_m = ent.matrix44()
                        next_m = child_m if matrix is None else (child_m @ matrix)
                    except Exception:
                        next_m = matrix
                    inner_ents = []
                    for be in blk:
                        if be.dxftype() == "ATTDEF":
                            btag = str(getattr(be.dxf, "tag", "") or "").strip().upper()
                            if btag and btag in supplied_tags:
                                continue
                        inner_ents.append(be)
                    _draw_entities_recursive(
                        inner_ents,
                        matrix=next_m,
                        inherited_layer=eff_layer,
                        parent_visible=vis,
                        visited_blocks=visited_blocks | {bname},
                        depth=depth + 1,
                        max_depth=max_depth,
                    )
            except Exception:
                continue

    _draw_entities_recursive(layout)

    out_p = Path(out_png_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_p, "PNG")

    return {
        "preview_size": [canvas_w, canvas_h],
        "frame_norm_bbox": to_norm_rect(min_x, min_y, max_x, max_y),
        "title_norm_bbox": (
            to_norm_rect(title_roi[0], title_roi[1], title_roi[2], title_roi[3])
            if title_roi
            else None
        ),
    }
