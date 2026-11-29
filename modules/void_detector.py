"""工程图纸作废状态智能识别模块（V1.0）。

功能范围：
1. 三类作废特征识别：
   - 贯穿线识别：贯穿斜线、贯穿横线、交叉线作废标记（结合长度、角度、主图形/文字空间穿插关系，避免误伤尺寸线、引线、图框边、表格分隔线与型材宽壁）。
   - 作废文字识别：作废、已作废、废止、VOID、CANCELLED/CANCELED、OBSOLETE（排除隐藏/关闭/冻结 CAD 图层文字）。
   - 作废印章识别：复用 LocalOcrEngine 与红色印章像素分离技术，仅在红章区域内明确检出作废字样时判定，合理区分普通会签章/公司公章。
2. 三态作废模型管理：
   - 有效 (valid) / 疑似作废 (suspected_void) / 已作废 (void)
   - 自动检出一律先落为「疑似作废」(suspected_void) 并保留明确依据，人工「确认作废」或「恢复有效」。
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import cv2
import numpy as np
from PIL import Image
import pymupdf
from ezdxf.tools.text import plain_mtext

# 三态作废状态枚举
VOID_STATUS_VALID = "valid"
VOID_STATUS_SUSPECTED = "suspected_void"
VOID_STATUS_CONFIRMED = "void"

VOID_STATUS_LABELS: Dict[str, str] = {
    VOID_STATUS_VALID: "有效",
    VOID_STATUS_SUSPECTED: "疑似作废",
    VOID_STATUS_CONFIRMED: "已作废",
}

# 作废文字匹配规则（普通文本兼容历史 VOID_KEYWORDS，印章 OCR 严格匹配核心作废词）
_ZH_TEXT_VOID_WORDS = ("作图作废", "已作废", "作废", "废止", "取消")
_ZH_STAMP_VOID_WORDS = ("已作废", "作废", "废止")
_EN_VOID_RE = re.compile(r"(?<![A-Z0-9\-_])(VOID(?:ED)?|CANCELLED|CANCELED|OBSOLETE)(?![A-Z0-9\-_])")
_COUNTERSIGN_OR_ORG_HINT_RE = re.compile(
    r"(会签|审批|专用章|技[木术]部|技术中心|有限公司|股份有限公司|试制|发行|受控|研发|品质|质量|工程部|承认)"
)
_PURE_NUMERIC_DIM_RE = re.compile(r"^[\s\d.+±\-°′″RΦØφXx×/()~]+$")

Segment = Tuple[float, float, float, float]


def normalize_void_status(raw: Optional[str]) -> str:
    val = str(raw or "").strip().lower()
    if val in (VOID_STATUS_VALID, VOID_STATUS_SUSPECTED, VOID_STATUS_CONFIRMED):
        return val
    return VOID_STATUS_VALID


def format_void_status_label(void_status: Optional[str]) -> str:
    norm = normalize_void_status(void_status)
    return VOID_STATUS_LABELS.get(norm, "有效")


def parse_void_evidence(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def format_void_evidence_summary(void_evidence: Any) -> str:
    ev = parse_void_evidence(void_evidence)
    reasons = [str(r).strip() for r in (ev.get("reasons") or []) if str(r).strip()]
    matches = ev.get("matches") or []
    detail_parts: List[str] = []
    seen: set[str] = set()
    for m in matches:
        if not isinstance(m, dict):
            continue
        r = str(m.get("reason") or "").strip()
        kw = str(m.get("keyword") or "").strip()
        label = f"{r}({kw})" if (r and kw) else (r or kw)
        if label and label not in seen:
            seen.add(label)
            detail_parts.append(label)
    if detail_parts:
        return "; ".join(detail_parts[:4])
    if reasons:
        return "; ".join(reasons[:4])
    if ev.get("false_positive_restored"):
        prev_r = [str(r).strip() for r in (ev.get("restored_from_reasons") or []) if str(r).strip()]
        if prev_r:
            return f"已人工恢复有效(原触发: {'; '.join(prev_r[:2])})"
        return "已人工恢复有效"
    return "-"


def _extract_visible_text_string(entry: Any) -> Tuple[Optional[str], Optional[List[float]]]:
    if isinstance(entry, dict):
        if entry.get("is_visible") is False:
            return None, None
        txt = str(entry.get("text") or "").strip()
        bx = entry.get("bbox")
        bbox = [float(v) for v in bx] if isinstance(bx, (list, tuple)) and len(bx) == 4 else None
        return txt, bbox
    if hasattr(entry, "is_visible") and not bool(getattr(entry, "is_visible")):
        return None, None
    if hasattr(entry, "text"):
        txt = str(getattr(entry, "text") or "").strip()
        bx = getattr(entry, "bbox", None)
        bbox = [float(v) for v in bx] if isinstance(bx, (list, tuple)) and len(bx) == 4 else None
        return txt, bbox
    return str(entry or "").strip(), None


def _clean_void_text(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if "\\" in s or "{" in s:
        try:
            s = plain_mtext(s, split=False)
        except Exception:
            pass
    return re.sub(r"[ \t]+", " ", s).strip()


def _match_void_keyword(raw_text: str, *, in_stamp: bool = False) -> Optional[str]:
    """在单段可见文字中精确匹配作废关键词，兼容 CAD 导出的分散空白。"""
    cleaned = _clean_void_text(raw_text or "")
    if not cleaned:
        return None
    up = cleaned.upper()
    zh_words = _ZH_STAMP_VOID_WORDS if in_stamp else _ZH_TEXT_VOID_WORDS

    for w in zh_words:
        if w in up:
            return w

    # 兼容 CAD 转 PDF 时汉字间夹杂空格（如 "已 作 废" / "作   废"）
    compact_zh = re.sub(r"\s+", "", up)
    for w in _ZH_STAMP_VOID_WORDS:
        if w in compact_zh:
            return w

    m = _EN_VOID_RE.search(up)
    if m:
        return m.group(1)

    # 若字符串本身很短且仅由拉丁字符+空白组成（如 "V O I D" 印章）
    stripped_alpha = re.sub(r"\s+", "", up)
    if len(stripped_alpha) <= 12 and stripped_alpha in {"VOID", "VOIDED", "CANCELLED", "CANCELED", "OBSOLETE"}:
        return stripped_alpha

    return None


def detect_void_texts(
    text_entries: Iterable[Any],
    *,
    in_stamp: bool = False,
    source_label: str = "text",
) -> List[Dict[str, Any]]:
    """从可见文字序列中识别作废文字（作废 / 已作废 / 废止 / VOID / CANCELLED / OBSOLETE）。"""
    matches: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()
    for entry in text_entries or []:
        txt, bbox = _extract_visible_text_string(entry)
        if not txt:
            continue
        kw = _match_void_keyword(txt, in_stamp=in_stamp)
        if not kw:
            continue
        reason = "作废印章" if in_stamp else "作废文字"
        key = (reason, kw)
        if key in seen:
            continue
        seen.add(key)
        matches.append(
            {
                "reason": reason,
                "keyword": kw,
                "text": txt[:80],
                "source": source_label,
                "bbox": [round(float(v), 2) for v in bbox] if bbox else None,
            }
        )
    return matches


# ---------------------------------------------------------------------------
# 几何分析工具：共线合并、交叉求解、贯穿斜线/横线/交叉线识别
# ---------------------------------------------------------------------------


def _seg_len(seg: Segment) -> float:
    return math.hypot(seg[2] - seg[0], seg[3] - seg[1])


def _seg_angle_deg(seg: Segment) -> float:
    """归一化方向角到 [0, 180)。"""
    dx = seg[2] - seg[0]
    dy = seg[3] - seg[1]
    ang = math.degrees(math.atan2(dy, dx)) % 180.0
    if ang >= 180.0:
        ang -= 180.0
    return ang


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs(a - b) % 180.0
    return min(d, 180.0 - d)


def _point_line_dist(px: float, py: float, x1: float, y1: float, ux: float, uy: float) -> float:
    return abs((px - x1) * uy - (py - y1) * ux)


def _interval_union_length(intervals: Sequence[Tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted((min(a, b), max(a, b)) for a, b in intervals)
    total = 0.0
    cur_s, cur_e = ordered[0]
    for s, e in ordered[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total += max(0.0, cur_e - cur_s)
            cur_s, cur_e = s, e
    total += max(0.0, cur_e - cur_s)
    return total


def _merge_collinear_segments(
    segments: Sequence[Segment],
    *,
    perp_tol: float,
    gap_tol: float,
    min_input_len: float,
    angle_tol_deg: float = 3.2,
) -> List[Tuple[Segment, int, float]]:
    """合并共线且间隙合理的同向线段，返回 [(merged_seg, piece_count, max_single_len), ...]。"""
    filtered = [s for s in segments if _seg_len(s) >= min_input_len]
    if not filtered:
        return []

    filtered.sort(key=_seg_len, reverse=True)
    used = [False] * len(filtered)
    merged_out: List[Tuple[Segment, int, float]] = []

    for i, base in enumerate(filtered):
        if used[i]:
            continue
        used[i] = True
        ang_base = _seg_angle_deg(base)
        L0 = _seg_len(base)
        ux = (base[2] - base[0]) / L0
        uy = (base[3] - base[1]) / L0
        ox, oy = base[0], base[1]

        intervals: List[Tuple[float, float]] = [(0.0, L0)]
        max_single = L0
        changed = True
        t_min, t_max = 0.0, L0

        while changed:
            changed = False
            for j, cand in enumerate(filtered):
                if used[j]:
                    continue
                if _angle_diff_deg(ang_base, _seg_angle_deg(cand)) > angle_tol_deg:
                    continue
                d1 = _point_line_dist(cand[0], cand[1], ox, oy, ux, uy)
                d2 = _point_line_dist(cand[2], cand[3], ox, oy, ux, uy)
                if max(d1, d2) > perp_tol:
                    continue
                p1 = (cand[0] - ox) * ux + (cand[1] - oy) * uy
                p2 = (cand[2] - ox) * ux + (cand[3] - oy) * uy
                c_min, c_max = min(p1, p2), max(p1, p2)
                c_len = c_max - c_min
                if c_len <= 1e-6:
                    continue
                gap = max(0.0, c_min - t_max, t_min - c_max)
                overlap = max(0.0, min(t_max, c_max) - max(t_min, c_min))
                # 排除大比例重叠的共线引线/基准尺寸分枝
                if overlap > 0.45 * c_len and gap <= 0.0:
                    continue
                if gap <= gap_tol:
                    cand_intervals = intervals + [(c_min, c_max)]
                    new_min = min(t_min, c_min)
                    new_max = max(t_max, c_max)
                    union_len = _interval_union_length(cand_intervals)
                    if union_len / max(1e-6, new_max - new_min) >= 0.80:
                        used[j] = True
                        intervals = cand_intervals
                        t_min, t_max = new_min, new_max
                        if c_len > max_single:
                            max_single = c_len
                        changed = True

        sx = ox + ux * t_min
        sy = oy + uy * t_min
        ex = ox + ux * t_max
        ey = oy + uy * t_max
        merged_out.append(((sx, sy, ex, ey), len(intervals), max_single))

    return merged_out


def _segment_intersection(
    s1: Segment, s2: Segment
) -> Optional[Tuple[float, float, float, float]]:
    """计算两线段实交点及参数 (ix, iy, t1, t2)，t1,t2 in [0,1]。"""
    x1, y1, x2, y2 = s1
    x3, y3, x4, y4 = s2
    dx1, dy1 = x2 - x1, y2 - y1
    dx2, dy2 = x4 - x3, y4 - y3
    denom = dx1 * dy2 - dy1 * dx2
    if abs(denom) < 1e-9:
        return None
    rx, ry = x3 - x1, y3 - y1
    t1 = (rx * dy2 - ry * dx2) / denom
    t2 = (rx * dy1 - ry * dx1) / denom
    if 0.0 <= t1 <= 1.0 and 0.0 <= t2 <= 1.0:
        return (x1 + t1 * dx1, y1 + t1 * dy1, t1, t2)
    return None


def _point_in_rect(px: float, py: float, rect: Tuple[float, float, float, float], pad: float = 0.0) -> bool:
    return (
        rect[0] - pad <= px <= rect[2] + pad
        and rect[1] - pad <= py <= rect[3] + pad
    )


def _segment_inside_rect_ratio(seg: Segment, rect: Tuple[float, float, float, float]) -> float:
    """采样线段落在矩形内部的比例（0..1）。"""
    samples = 9
    hits = 0
    for k in range(samples):
        t = k / (samples - 1)
        px = seg[0] + (seg[2] - seg[0]) * t
        py = seg[1] + (seg[3] - seg[1]) * t
        if _point_in_rect(px, py, rect, pad=1e-3):
            hits += 1
    return hits / samples


def _is_valid_sub_title_block(
    ref_bbox: Tuple[float, float, float, float],
    title_block_roi: Optional[Sequence[float]],
) -> Optional[Tuple[float, float, float, float]]:
    if not title_block_roi or len(title_block_roi) != 4:
        return None
    bx1, by1, bx2, by2 = ref_bbox
    rw = max(1e-3, bx2 - bx1)
    rh = max(1e-3, by2 - by1)
    tx1, ty1, tx2, ty2 = [float(v) for v in title_block_roi]
    tb_rect = (min(tx1, tx2), min(ty1, ty2), max(tx1, tx2), max(ty1, ty2))
    tb_w = max(0.0, tb_rect[2] - tb_rect[0])
    tb_h = max(0.0, tb_rect[3] - tb_rect[1])
    if tb_w <= 1e-3 or tb_h <= 1e-3:
        return None
    # 若标题栏 ROI 错误扩大为整张图框本身，不能将图框内部图纸实体误判为标题栏分隔线
    if (tb_w * tb_h) > 0.45 * (rw * rh) or (tb_w >= 0.72 * rw and tb_h >= 0.72 * rh):
        return None
    return tb_rect


def _is_frame_or_table_boundary_seg(
    seg: Segment,
    ref_bbox: Tuple[float, float, float, float],
    title_block_roi: Optional[Sequence[float]],
) -> bool:
    """排除图框边框线、贴边分割线与标题栏内部/边缘分隔线。"""
    bx1, by1, bx2, by2 = ref_bbox
    rw = max(1e-3, bx2 - bx1)
    rh = max(1e-3, by2 - by1)
    x1, y1, x2, y2 = seg
    dx = abs(x2 - x1)
    dy = abs(y2 - y1)

    edge_tol_x = max(1.0, 0.028 * rw)
    edge_tol_y = max(1.0, 0.028 * rh)

    # 图框水平/垂直边框或紧贴边框线
    if dy <= max(2.0, 0.03 * max(1.0, dx)):
        ym = 0.5 * (y1 + y2)
        if abs(ym - by1) <= edge_tol_y or abs(ym - by2) <= edge_tol_y:
            return True
    if dx <= max(2.0, 0.03 * max(1.0, dy)):
        xm = 0.5 * (x1 + x2)
        if abs(xm - bx1) <= edge_tol_x or abs(xm - bx2) <= edge_tol_x:
            return True

    # 标题栏框及紧密边线
    tb_rect = _is_valid_sub_title_block(ref_bbox, title_block_roi)
    if tb_rect is not None:
        tb_pad_x = max(2.0, 0.02 * rw)
        tb_pad_y = max(2.0, 0.02 * rh)
        if _segment_inside_rect_ratio(seg, (tb_rect[0] - tb_pad_x, tb_rect[1] - tb_pad_y, tb_rect[2] + tb_pad_x, tb_rect[3] + tb_pad_y)) >= 0.85:
            return True
        # 图框全通分隔线刚好沿着标题栏某一边界延伸出去（如竖向转90°图纸的长标题栏顶/底边界）
        if dy <= max(2.0, 0.03 * max(1.0, dx)):
            ym = 0.5 * (y1 + y2)
            if abs(ym - tb_rect[1]) <= tb_pad_y or abs(ym - tb_rect[3]) <= tb_pad_y:
                return True

    return False


def _filter_hatch_cluster_flags(merged_segs: Sequence[Tuple[Segment, int, float]], ref_diag: float) -> List[bool]:
    """识别均匀平行的剖面填充/阵列斜线集群（避免把型材剖面阴影线当成作废斜线）。"""
    n = len(merged_segs)
    is_hatch = [False] * n
    if n < 4:
        return is_hatch

    angs = [_seg_angle_deg(item[0]) for item in merged_segs]
    lens = [_seg_len(item[0]) for item in merged_segs]

    for i in range(n):
        a_i = angs[i]
        # 仅关注倾斜线段
        if not (10.0 <= a_i <= 80.0 or 100.0 <= a_i <= 170.0):
            continue
        # 若该斜线自身长度已大于图框 0.45*diag，极大概率超过局部剖面长度，保留长度对比判断
        rad = math.radians(a_i)
        nx, ny = -math.sin(rad), math.cos(rad)
        s_i = merged_segs[i][0]
        cx_i, cy_i = 0.5 * (s_i[0] + s_i[2]), 0.5 * (s_i[1] + s_i[3])
        normal_pos_i = cx_i * nx + cy_i * ny

        cluster_lens: List[float] = [lens[i]]
        cluster_indices: List[int] = [i]
        for j in range(n):
            if i == j:
                continue
            if _angle_diff_deg(a_i, angs[j]) > 4.0:
                continue
            s_j = merged_segs[j][0]
            cx_j, cy_j = 0.5 * (s_j[0] + s_j[2]), 0.5 * (s_j[1] + s_j[3])
            if abs((cx_j * nx + cy_j * ny) - normal_pos_i) <= 0.14 * ref_diag:
                cluster_lens.append(lens[j])
                cluster_indices.append(j)

        if len(cluster_indices) >= 4:
            med_len = float(np.median(cluster_lens))
            if lens[i] <= max(0.32 * ref_diag, med_len * 1.65):
                is_hatch[i] = True

    return is_hatch


def _compute_drawing_body_bbox(
    segments: Sequence[Segment],
    text_boxes: Sequence[Dict[str, Any]],
    ref_bbox: Tuple[float, float, float, float],
    title_block_roi: Optional[Sequence[float]],
) -> Optional[Tuple[float, float, float, float]]:
    """计算扣除图框边框与标题栏后的绘图主体边界框。"""
    pts_x: List[float] = []
    pts_y: List[float] = []
    rw = max(1e-3, ref_bbox[2] - ref_bbox[0])
    rh = max(1e-3, ref_bbox[3] - ref_bbox[1])
    inner = (ref_bbox[0] + 0.03 * rw, ref_bbox[1] + 0.03 * rh, ref_bbox[2] - 0.03 * rw, ref_bbox[3] - 0.03 * rh)

    for seg in segments:
        if _is_frame_or_table_boundary_seg(seg, ref_bbox, title_block_roi):
            continue
        if _point_in_rect(seg[0], seg[1], inner, pad=1e-2) and _point_in_rect(seg[2], seg[3], inner, pad=1e-2):
            pts_x.extend([seg[0], seg[2]])
            pts_y.extend([seg[1], seg[3]])

    tb_rect = _is_valid_sub_title_block(ref_bbox, title_block_roi)
    for tb in text_boxes:
        bx = tb.get("bbox")
        if not bx or len(bx) != 4:
            continue
        cx, cy = 0.5 * (bx[0] + bx[2]), 0.5 * (bx[1] + bx[3])
        if tb_rect is not None:
            if tb_rect[0] - 2 <= cx <= tb_rect[2] + 2 and tb_rect[1] - 2 <= cy <= tb_rect[3] + 2:
                continue
        if _point_in_rect(cx, cy, inner, pad=1e-2):
            pts_x.extend([bx[0], bx[2]])
            pts_y.extend([bx[1], bx[3]])

    if len(pts_x) < 4:
        return None
    return (min(pts_x), min(pts_y), max(pts_x), max(pts_y))


def analyze_void_lines(
    raw_segments: Sequence[Segment],
    *,
    frame_bbox: Optional[Tuple[float, float, float, float]] = None,
    title_block_roi: Optional[Sequence[float]] = None,
    text_boxes: Optional[Sequence[Dict[str, Any]]] = None,
    source_tag: str = "cad_vector",
    non_candidate_segments: Sequence[Segment] = (),
) -> List[Dict[str, Any]]:
    """识别贯穿斜线、贯穿横线与交叉线作废标记，并返回明确几何依据列表。"""
    tboxes = list(text_boxes or [])
    all_raw = list(raw_segments or []) + list(non_candidate_segments or [])
    if not raw_segments and not non_candidate_segments:
        return []

    # 仅保留位于目标图框内的线段，防止同图多框时邻近图框的线段串扰
    if frame_bbox is not None:
        fx1, fy1, fx2, fy2 = min(frame_bbox[0], frame_bbox[2]), min(frame_bbox[1], frame_bbox[3]), max(frame_bbox[0], frame_bbox[2]), max(frame_bbox[1], frame_bbox[3])
        rw = max(1e-3, fx2 - fx1)
        rh = max(1e-3, fy2 - fy1)
        pad = 0.03 * max(rw, rh)
        clip_rect = (fx1 - pad, fy1 - pad, fx2 + pad, fy2 + pad)
        scoped = [
            s for s in raw_segments
            if _point_in_rect(0.5 * (s[0] + s[2]), 0.5 * (s[1] + s[3]), clip_rect)
            or (_point_in_rect(s[0], s[1], clip_rect) and _point_in_rect(s[2], s[3], clip_rect))
        ]
        scoped_non_cand = [
            s for s in non_candidate_segments
            if _point_in_rect(0.5 * (s[0] + s[2]), 0.5 * (s[1] + s[3]), clip_rect)
            or (_point_in_rect(s[0], s[1], clip_rect) and _point_in_rect(s[2], s[3], clip_rect))
        ]
        ref_bbox = (fx1, fy1, fx2, fy2)
    else:
        xs: List[float] = []
        ys: List[float] = []
        for s in all_raw:
            xs.extend([s[0], s[2]])
            ys.extend([s[1], s[3]])
        for tb in tboxes:
            bx = tb.get("bbox")
            if bx and len(bx) == 4:
                xs.extend([float(bx[0]), float(bx[2])])
                ys.extend([float(bx[1]), float(bx[3])])
        if len(xs) < 2:
            return []
        ref_bbox = (min(xs), min(ys), max(xs), max(ys))
        scoped = list(raw_segments)
        scoped_non_cand = list(non_candidate_segments)

    rw = abs(ref_bbox[2] - ref_bbox[0])
    rh = abs(ref_bbox[3] - ref_bbox[1])
    ref_diag = math.hypot(rw, rh)
    if rw < 25.0 or rh < 25.0 or ref_diag < 40.0 or len(scoped) < 1:
        return []

    perp_tol = max(0.8, 0.0028 * min(rw, rh))
    gap_tol = min(max(3.0, 0.015 * ref_diag), 15.0)
    min_inp = max(1.5, 0.015 * ref_diag)

    merged = _merge_collinear_segments(
        scoped,
        perp_tol=perp_tol,
        gap_tol=gap_tol,
        min_input_len=min_inp,
    )
    if not merged:
        return []

    merged_obstacles = (
        _merge_collinear_segments(scoped_non_cand, perp_tol=perp_tol, gap_tol=gap_tol, min_input_len=min_inp)
        if scoped_non_cand
        else []
    )
    all_scoped = scoped + scoped_non_cand

    is_hatch = _filter_hatch_cluster_flags(merged, ref_diag)
    body_bbox = _compute_drawing_body_bbox(all_scoped, tboxes, ref_bbox, title_block_roi)
    body_diag = math.hypot(body_bbox[2] - body_bbox[0], body_bbox[3] - body_bbox[1]) if body_bbox else ref_diag * 0.6
    inner_ref = (
        ref_bbox[0] + 0.025 * rw,
        ref_bbox[1] + 0.025 * rh,
        ref_bbox[2] - 0.025 * rw,
        ref_bbox[3] - 0.025 * rh,
    )

    # 非边框有效主体线段（用于验证「穿透主体实体中间」而非孤立尺寸线/外形壁）
    body_segs: List[Segment] = [
        s
        for s, _, _ in (merged + merged_obstacles)
        if not _is_frame_or_table_boundary_seg(s, ref_bbox, title_block_roi)
        and _seg_len(s) >= 0.025 * ref_diag
    ]

    matches: List[Dict[str, Any]] = []
    diagonal_cands: List[Tuple[int, Segment, float, float]] = []  # (idx, seg, len, ang)
    slash_recorded = False

    # 1. 收集所有显著倾斜线段并识别「贯穿斜线」（不提前 break，完整收集供交叉 X 检测）
    for idx, (seg, _pieces, _max_single) in enumerate(merged):
        if _is_frame_or_table_boundary_seg(seg, ref_bbox, title_block_roi):
            continue
        if is_hatch[idx]:
            continue
        ang = _seg_angle_deg(seg)
        if not (13.0 <= ang <= 77.0 or 103.0 <= ang <= 167.0):
            continue
        slen = _seg_len(seg)
        dx = abs(seg[2] - seg[0])
        dy = abs(seg[3] - seg[1])
        inside_ratio = _segment_inside_rect_ratio(seg, inner_ref)
        if inside_ratio < 0.45:
            continue

        diagonal_cands.append((idx, seg, slen, ang))
        if slash_recorded:
            continue

        len_ratio = slen / ref_diag
        # 条件 S1: 大跨度贯穿整个图框/绘制区对角
        is_full_slash = len_ratio >= 0.48 or (dx >= 0.42 * rw and dy >= 0.35 * rh and len_ratio >= 0.44)
        # 单条线会同时定义无框草图的绘制范围，跨度比例不能成为独立作废证据。
        if len(merged) + len(merged_obstacles) <= 1:
            is_full_slash = False

        # 条件 S2: 虽未占满全图框对角，但明确大斜线横切穿过中心主图形/多条实体边或主要文字
        is_body_slash = False
        if not is_full_slash and body_bbox is not None and body_diag >= 0.20 * ref_diag:
            b_ratio = slen / max(1e-3, body_diag)
            if len_ratio >= 0.34 and b_ratio >= 0.65 and _segment_inside_rect_ratio(seg, body_bbox) >= 0.45:
                interior_cuts = 0
                for other in body_segs:
                    if other == seg:
                        continue
                    if _angle_diff_deg(ang, _seg_angle_deg(other)) < 15.0:
                        continue
                    inter = _segment_intersection(seg, other)
                    if inter is not None and 0.08 <= inter[2] <= 0.92 and 0.08 <= inter[3] <= 0.92:
                        interior_cuts += 1
                if interior_cuts >= 2:
                    is_body_slash = True

        if is_full_slash or is_body_slash:
            matches.append(
                {
                    "reason": "贯穿斜线",
                    "keyword": f"斜线跨度{len_ratio:.0%}",
                    "source": source_tag,
                    "length_ratio": round(len_ratio, 3),
                    "angle_deg": round(ang, 1),
                    "segment": [round(v, 2) for v in seg],
                }
            )
            slash_recorded = True

    # 2. 识别「交叉线作废标记」(如 X 形大叉)
    cross_found = False
    for a_i in range(len(diagonal_cands)):
        if cross_found:
            break
        _, seg1, l1, ang1 = diagonal_cands[a_i]
        for b_i in range(a_i + 1, len(diagonal_cands)):
            _, seg2, l2, ang2 = diagonal_cands[b_i]
            if _angle_diff_deg(ang1, ang2) < 22.0:
                continue
            # 通常成正反斜交叉（夹角较大）且长度有一定可比性
            len_bal = min(l1, l2) / max(1e-3, max(l1, l2))
            if len_bal < 0.38:
                continue
            inter = _segment_intersection(seg1, seg2)
            if inter is None:
                continue
            ix, iy, t1, t2 = inter
            if not (0.12 <= t1 <= 0.88 and 0.12 <= t2 <= 0.88):
                continue
            if not _point_in_rect(ix, iy, inner_ref):
                continue

            min_r = min(l1, l2) / ref_diag
            max_r = max(l1, l2) / ref_diag
            is_global_x = min_r >= 0.26 and max_r >= 0.32
            is_body_x = bool(
                body_bbox is not None
                and body_diag >= 0.18 * ref_diag
                and min(l1, l2) >= 0.50 * body_diag
                and min_r >= 0.18
                and _point_in_rect(ix, iy, body_bbox, pad=0.04 * ref_diag)
            )
            if is_global_x or is_body_x:
                matches.append(
                    {
                        "reason": "交叉线作废标记",
                        "keyword": f"交叉X({min_r:.0%}/{max_r:.0%})",
                        "source": source_tag,
                        "intersection": [round(ix, 2), round(iy, 2)],
                        "angle_pair": [round(ang1, 1), round(ang2, 1)],
                    }
                )
                cross_found = True
                break

    # 3. 识别「贯穿横线」（严格区分型材宽外壁、长水平尺寸线与图框表格分隔线）
    horiz_cands: List[Tuple[int, Segment, float, float, int, float]] = []  # (idx, seg, dx, ym, pieces, max_single)
    horiz_walls: List[Tuple[Segment, float, float]] = []  # 包含障碍物矩形边在内的全部水平线，供平行双壁判定
    for seg_w, _, _ in (merged + merged_obstacles):
        if _is_frame_or_table_boundary_seg(seg_w, ref_bbox, title_block_roi):
            continue
        dx_w = abs(seg_w[2] - seg_w[0])
        dy_w = abs(seg_w[3] - seg_w[1])
        if dx_w > 0.0 and dy_w <= max(2.2, 0.035 * dx_w) and dx_w / rw >= 0.25:
            horiz_walls.append((seg_w, dx_w, 0.5 * (seg_w[1] + seg_w[3])))

    for idx, (seg, pieces, max_single) in enumerate(merged):
        if _is_frame_or_table_boundary_seg(seg, ref_bbox, title_block_roi):
            continue
        dx = abs(seg[2] - seg[0])
        dy = abs(seg[3] - seg[1])
        if dx <= 0.0:
            continue
        if dy > max(2.2, 0.035 * dx):
            continue
        if dx / rw < 0.56:
            continue
        ym = 0.5 * (seg[1] + seg[3])
        horiz_cands.append((idx, seg, dx, ym, pieces, max_single))

    bx1, by1, bx2, by2 = ref_bbox
    for idx, seg, dx, ym, pieces, max_single in horiz_cands:
        x_lo, x_hi = min(seg[0], seg[2]), max(seg[0], seg[2])

        # 3a. 排除图框边缘区标题栏/会签栏通长横线（垂直表格列分割线通常锚定在同一框边并终止于表格边界带）
        in_bottom_strip = ym >= by2 - 0.16 * rh
        in_top_strip = ym <= by1 + 0.16 * rh
        table_vert_hits = 0
        anchored_band_verts = 0
        non_table_cuts = 0
        for other in all_scoped:
            if other == seg:
                continue
            ox1, oy1, ox2, oy2 = other
            odx, ody = abs(ox2 - ox1), abs(oy2 - oy1)
            inter = _segment_intersection(seg, other)
            if odx <= max(1.8, 0.04 * max(1.0, ody)) and ody >= 0.02 * rh:
                ox_m = 0.5 * (ox1 + ox2)
                y_lo_o, y_hi_o = min(oy1, oy2), max(oy1, oy2)
                if x_lo - 2.0 <= ox_m <= x_hi + 2.0 and y_lo_o - 2.0 <= ym <= y_hi_o + 2.0:
                    if abs(oy1 - ym) <= 0.015 * rh or abs(oy2 - ym) <= 0.015 * rh:
                        table_vert_hits += 1
                    is_bottom_col = in_bottom_strip and abs(y_hi_o - by2) <= 0.03 * rh and y_lo_o >= by2 - 0.26 * rh
                    is_top_col = in_top_strip and abs(y_lo_o - by1) <= 0.03 * rh and y_hi_o <= by1 + 0.26 * rh
                    if is_bottom_col or is_top_col:
                        anchored_band_verts += 1
                        continue
            if inter is not None and 0.05 <= inter[2] <= 0.95 and 0.14 <= inter[3] <= 0.86 and _seg_len(other) >= 0.025 * ref_diag:
                o_ang = _seg_angle_deg(other)
                if not (o_ang <= 8.0 or o_ang >= 172.0):
                    non_table_cuts += 1

        if table_vert_hits >= 4:
            continue
        if (in_bottom_strip or in_top_strip) and anchored_band_verts >= 2 and non_table_cuts < 2:
            continue

        # 3b. 排除平行双壁闭合宽型材轮廓 / 双壁内外壁厚线（如扁平宽底板：同起止 X、上下平行闭合或带剖面斜线）
        is_profile_wall = False
        end_match_tol = max(3.0, 0.022 * rw)
        for o_seg, o_dx, o_ym in horiz_walls:
            if o_seg == seg:
                continue
            v_gap = abs(o_ym - ym)
            if not (1.0 <= v_gap <= 0.18 * rh):
                continue
            ox_lo, ox_hi = min(o_seg[0], o_seg[2]), max(o_seg[0], o_seg[2])
            x_overlap = max(0.0, min(x_hi, ox_hi) - max(x_lo, ox_lo))
            if x_overlap < 0.35 * min(dx, o_dx):
                continue
            # 同起止 X 镜像双壁（扁平型材上/下壁）
            if abs(x_lo - ox_lo) <= end_match_tol and abs(x_hi - ox_hi) <= end_match_tol and x_overlap >= 0.85 * min(dx, o_dx):
                is_profile_wall = True
                break
            # 近距平行壁厚内壁边（铝型材空腔壁厚通常在 1..8.5pt 之间）
            if 1.0 <= v_gap <= max(7.5, 0.018 * rh) and x_overlap >= 0.35 * min(dx, o_dx):
                is_profile_wall = True
                break
            if x_overlap < 0.65 * min(dx, o_dx):
                continue
            # 检查两端是否有近似竖直封口线，或两水平壁夹层内存在斜向剖面填充线
            y_band_lo, y_band_hi = min(ym, o_ym), max(ym, o_ym)
            hatch_between = 0
            left_close = False
            right_close = False
            end_tol = max(3.0, 0.025 * rw)
            for b_idx, (b_s, _, _) in enumerate(merged):
                if b_s == seg or b_s == o_seg:
                    continue
                bx_m = 0.5 * (b_s[0] + b_s[2])
                by_m = 0.5 * (b_s[1] + b_s[3])
                if not (y_band_lo - end_tol <= by_m <= y_band_hi + end_tol):
                    continue
                if is_hatch[b_idx] and (x_lo <= bx_m <= x_hi):
                    hatch_between += 1
                if abs(bx_m - x_lo) <= end_tol and min(b_s[1], b_s[3]) <= y_band_lo + end_tol and max(b_s[1], b_s[3]) >= y_band_hi - end_tol:
                    left_close = True
                if abs(bx_m - x_hi) <= end_tol and min(b_s[1], b_s[3]) <= y_band_lo + end_tol and max(b_s[1], b_s[3]) >= y_band_hi - end_tol:
                    right_close = True
            if (left_close and right_close) or hatch_between >= 2:
                is_profile_wall = True
                break
        if is_profile_wall:
            continue

        # 3c. 验证真正的「贯穿（穿过主体图形中间或横划过主体文字行）」
        interior_cut_xs: List[float] = []
        for other in body_segs:
            if other == seg:
                continue
            o_ang = _seg_angle_deg(other)
            # 水平线段自身不互相算穿透
            if o_ang <= 8.0 or o_ang >= 172.0:
                continue
            ox1, oy1, ox2, oy2 = other
            odx, ody = abs(ox2 - ox1), abs(oy2 - oy1)
            # 排除贴近图框顶/底边距 26% 内的表格列 divider（非型材主体结构边线）
            if odx <= max(1.8, 0.04 * max(1.0, ody)):
                y_lo_o, y_hi_o = min(oy1, oy2), max(oy1, oy2)
                if (in_bottom_strip and abs(y_hi_o - by2) <= 0.03 * rh and y_lo_o >= by2 - 0.26 * rh) or (
                    in_top_strip and abs(y_lo_o - by1) <= 0.03 * rh and y_hi_o <= by1 + 0.26 * rh
                ):
                    continue
            inter = _segment_intersection(seg, other)
            if inter is None:
                continue
            ix, _iy, t_self, t_other = inter
            # 严格落入双方内部，排除 T 形腔室壁厚接缝（t_other 接近 0.1）与尺寸线端头
            if 0.05 <= t_self <= 0.95 and 0.16 <= t_other <= 0.84:
                interior_cut_xs.append(ix)

        # 横穿非纯数字型主体文本的纵向中部（划掉文字/图号/图名）
        text_strike_hits = 0
        for tb in tboxes:
            bx = tb.get("bbox")
            txt = str(tb.get("text") or "").strip()
            if not bx or len(bx) != 4 or not txt:
                continue
            if _PURE_NUMERIC_DIM_RE.match(txt) and len(txt) <= 10:
                continue
            tx1, ty1, tx2, ty2 = min(bx[0], bx[2]), min(bx[1], bx[3]), max(bx[0], bx[2]), max(bx[1], bx[3])
            tw, th = tx2 - tx1, ty2 - ty1
            if tw < 3.0 or th < 3.0:
                continue
            if (ty1 + 0.16 * th) <= ym <= (ty2 - 0.16 * th):
                ov_x = max(0.0, min(x_hi, tx2) - max(x_lo, tx1))
                if ov_x >= min(12.0, 0.45 * tw):
                    text_strike_hits += 1

        # 未划过文字时，要求主横线为单段长线（或规则多段虚线 >=5 段）且横切 >=3 条不同纵向实体形成宽跨度穿透
        is_coherent_stroke = (max_single / rw >= 0.48) or (pieces >= 5)
        cuts_body = (
            is_coherent_stroke
            and len(interior_cut_xs) >= 3
            and (max(interior_cut_xs) - min(interior_cut_xs)) >= 0.14 * dx
        )

        if cuts_body or text_strike_hits >= 1:
            span_ratio = dx / rw
            matches.append(
                {
                    "reason": "贯穿横线",
                    "keyword": f"横线跨度{span_ratio:.0%}",
                    "source": source_tag,
                    "span_ratio": round(span_ratio, 3),
                    "interior_cuts": len(interior_cut_xs),
                    "text_strikes": text_strike_hits,
                    "segment": [round(v, 2) for v in seg],
                }
            )
            break

    return matches


# ---------------------------------------------------------------------------
# PDF 矢量线条与扫描件光栅线条抽取 + 红色作废印章 OCR 识别
# ---------------------------------------------------------------------------


def extract_pdf_vector_primitives(page: pymupdf.Page) -> Tuple[List[Segment], List[Segment]]:
    """提取 PDF 页面可见矢量线段，区分独立划线 (`l`) 与矩形框线 (`re`)。"""
    line_segs: List[Segment] = []
    rect_segs: List[Segment] = []
    prect = page.rect
    mb = page.mediabox
    pw = max(float(prect.width), float(mb.width))
    ph = max(float(prect.height), float(mb.height))
    try:
        drawings = page.get_drawings() or []
    except Exception:
        return line_segs, rect_segs

    for dr in drawings:
        # 跳过纯全白背景大底块
        fill = dr.get("fill")
        stroke = dr.get("color")
        rect = dr.get("rect")
        if rect is not None and stroke is None and fill is not None:
            if rect.width >= 0.90 * min(float(prect.width), float(mb.width)) and rect.height >= 0.90 * min(float(prect.height), float(mb.height)):
                continue
        for item in dr.get("items") or []:
            op = item[0]
            if op == "l":
                p1, p2 = item[1], item[2]
                line_segs.append((float(p1.x), float(p1.y), float(p2.x), float(p2.y)))
            elif op == "re":
                r = item[1]
                x0, y0, x1, y1 = float(r.x0), float(r.y0), float(r.x1), float(r.y1)
                rw_r, rh_r = abs(x1 - x0), abs(y1 - y0)
                if rw_r >= 0.94 * pw and rh_r >= 0.94 * ph and stroke is None:
                    continue
                edges = [
                    (x0, y0, x1, y0),
                    (x1, y0, x1, y1),
                    (x1, y1, x0, y1),
                    (x0, y1, x0, y0),
                ]
                # 极扁平细针状填充条视为有效长线，普通矩形/表格框线作为障碍边保留而不作废线候选
                if min(rw_r, rh_r) <= 3.0 and max(rw_r, rh_r) >= 24.0:
                    line_segs.append(((x0 + x1) * 0.5, y0, (x0 + x1) * 0.5, y1) if rh_r > rw_r else (x0, (y0 + y1) * 0.5, x1, (y0 + y1) * 0.5))
                else:
                    rect_segs.extend(edges)
    return line_segs, rect_segs


def extract_pdf_vector_segments(page: pymupdf.Page) -> List[Segment]:
    """提取 PDF 页面可见矢量线段（兼容调用入口）。"""
    line_segs, rect_segs = extract_pdf_vector_primitives(page)
    return line_segs + rect_segs


def _extract_raster_void_segments(
    rgb_arr: np.ndarray,
    page_rect: Optional[Tuple[float, float, float, float]] = None,
    frame_bbox: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[List[Segment], Tuple[float, float, float, float]]:
    """当 PDF 为纯扫描图时，从页面像素提取长黑线/长红线映射到页坐标系进行贯穿线判定。"""
    h, w = rgb_arr.shape[:2]
    if h < 80 or w < 80:
        return [], (0.0, 0.0, float(w), float(h))

    if page_rect is not None:
        pw = max(1e-3, page_rect[2] - page_rect[0])
        ph = max(1e-3, page_rect[3] - page_rect[1])
        sx = pw / float(w)
        sy = ph / float(h)
        ox, oy = page_rect[0], page_rect[1]
    else:
        sx = sy = 1.0
        ox = oy = 0.0

    # 构建墨迹掩码（包含黑色/深灰墨迹以及亮红墨水批划斜线）
    r = rgb_arr[:, :, 0].astype(np.int16)
    g = rgb_arr[:, :, 1].astype(np.int16)
    b = rgb_arr[:, :, 2].astype(np.int16)
    gray = ((r + g + b) // 3).astype(np.uint8)
    red_ink = ((r - ((g + b) // 2)) > 26) & (r > 95)
    ink_mask = np.where((gray < 175) | red_ink, 255, 0).astype(np.uint8)

    diag_px = math.hypot(w, h)
    min_line = max(45, int(0.14 * diag_px))
    max_gap = max(8, int(0.015 * diag_px))
    lines = cv2.HoughLinesP(
        ink_mask,
        rho=1,
        theta=np.pi / 180.0,
        threshold=max(45, int(0.10 * diag_px)),
        minLineLength=min_line,
        maxLineGap=max_gap,
    )
    segs: List[Segment] = []
    if lines is not None:
        for row in np.reshape(lines, (-1, 4)):
            x1, y1, x2, y2 = [float(v) for v in row]
            segs.append((ox + x1 * sx, oy + y1 * sy, ox + x2 * sx, oy + y2 * sy))

    eff_frame = frame_bbox or page_rect or (0.0, 0.0, float(w), float(h))
    return segs, eff_frame


def extract_red_stamp_boxes(rgb_arr: np.ndarray, *, max_boxes: int = 6) -> List[Tuple[int, int, int, int]]:
    """定位图像中的紧凑红色印章候选区域边界框 [(x1, y1, x2, y2), ...]。"""
    if rgb_arr.ndim != 3:
        return []
    h, w = rgb_arr.shape[:2]
    r = rgb_arr[:, :, 0].astype(np.int16)
    g = rgb_arr[:, :, 1].astype(np.int16)
    b = rgb_arr[:, :, 2].astype(np.int16)
    red_mask = ((r - ((g + b) // 2)) > 26) & (r > 95)
    red_px = int(np.count_nonzero(red_mask))
    if red_px < 100:
        return []

    # 局部红像素密度筛选，避免孤立几像素红色线段触发印章识别
    ksize = max(25, min(65, min(w, h) // 18))
    density = cv2.boxFilter(red_mask.astype(np.float32), ddepth=-1, ksize=(ksize, ksize), normalize=True)
    seed_mask = (red_mask & (density >= 0.016)).astype(np.uint8) * 255
    if int(np.count_nonzero(seed_mask)) < 80:
        return []

    dil_k = max(15, min(29, min(w, h) // 35))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (dil_k, dil_k))
    grouped = cv2.dilate(seed_mask, kernel)
    num_lbl, _lbls, stats, _ = cv2.connectedComponentsWithStats(grouped)

    boxes: List[Tuple[int, int, int, int, int]] = []
    for lbl in range(1, num_lbl):
        bx = int(stats[lbl, cv2.CC_STAT_LEFT])
        by = int(stats[lbl, cv2.CC_STAT_TOP])
        bw = int(stats[lbl, cv2.CC_STAT_WIDTH])
        bh = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        area_fg = int(np.count_nonzero(red_mask[by : by + bh, bx : bx + bw]))
        if bw < 22 or bh < 18 or area_fg < 100:
            continue
        aspect = max(bw / max(1, bh), bh / max(1, bw))
        if aspect > 7.5:
            continue
        pad_x = max(8, int(bw * 0.16))
        pad_y = max(8, int(bh * 0.16))
        x1 = max(0, bx - pad_x)
        y1 = max(0, by - pad_y)
        x2 = min(w, bx + bw + pad_x)
        y2 = min(h, by + bh + pad_y)
        boxes.append((x1, y1, x2, y2, area_fg))

    boxes.sort(key=lambda t: t[4], reverse=True)
    return [(x1, y1, x2, y2) for x1, y1, x2, y2, _ in boxes[:max_boxes]]


def _isolate_red_stamp_contrast(rgb_crop: np.ndarray) -> Image.Image:
    """将红章墨迹高对比转换为白底纯黑文字图，消除压盖黑线/黑字干扰。"""
    r = rgb_crop[:, :, 0].astype(np.float32)
    g = rgb_crop[:, :, 1].astype(np.float32)
    b = rgb_crop[:, :, 2].astype(np.float32)
    red_excess = np.clip(r - 0.5 * (g + b), 0.0, 255.0)
    # 红色墨迹映射到暗黑 (0..40)，背景与黑线映射成浅白 (255)
    inv = np.clip(255.0 - red_excess * 2.4, 0.0, 255.0).astype(np.uint8)
    return Image.fromarray(inv).convert("RGB")


def _prepare_stamp_ocr_image(img: Image.Image) -> Image.Image:
    """将印章切片尺寸归一化到最适合快速高精度 OCR 的尺度，避免触发双倍放大。"""
    w, h = img.size
    max_side = max(w, h)
    if max_side <= 0:
        return img
    if max_side < 220:
        sc = min(2.4, 280.0 / float(max_side))
        return img.resize((max(32, int(w * sc)), max(32, int(h * sc))), Image.Resampling.LANCZOS)
    if max_side > 560:
        sc = 560.0 / float(max_side)
        return img.resize((max(32, int(w * sc)), max(32, int(h * sc))), Image.Resampling.BILINEAR)
    return img


def _detect_red_stamp_voids(
    rgb_arr: np.ndarray,
    *,
    ocr_engine: Any,
    page: Optional[pymupdf.Page] = None,
    page_rect: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[List[Dict[str, Any]], bool]:
    """检测红章区域是否含作废印章。返回 (matches, has_non_void_red_stamp)。"""
    boxes = extract_red_stamp_boxes(rgb_arr)
    if not boxes or ocr_engine is None:
        return [], bool(boxes)

    h, w = rgb_arr.shape[:2]
    matches: List[Dict[str, Any]] = []
    non_void_stamp_seen = False

    for (x1, y1, x2, y2) in boxes:
        if page is not None and page_rect is not None:
            pw = max(1e-3, page_rect[2] - page_rect[0])
            ph = max(1e-3, page_rect[3] - page_rect[1])
            clip = pymupdf.Rect(
                page_rect[0] + (x1 / w) * pw,
                page_rect[1] + (y1 / h) * ph,
                page_rect[0] + (x2 / w) * pw,
                page_rect[1] + (y2 / h) * ph,
            ) & page.rect
            if clip.width > 8 and clip.height > 8:
                pix = page.get_pixmap(dpi=210, clip=clip, alpha=False)
                crop_rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
                if pix.n == 4:
                    crop_rgb = crop_rgb[:, :, :3]
            else:
                crop_rgb = rgb_arr[y1:y2, x1:x2]
        else:
            crop_rgb = rgb_arr[y1:y2, x1:x2]

        red_isolated_img = _prepare_stamp_ocr_image(_isolate_red_stamp_contrast(crop_rgb))
        raw_crop_img = _prepare_stamp_ocr_image(Image.fromarray(crop_rgb).convert("RGB"))

        stamp_texts: List[str] = []
        hit_void_in_box = False

        # 先在红章前景分离图上快检（排除底层黑字与表格线，速度提升 >20x）
        for rot in (0, 90, 270, 180):
            img_iso = red_isolated_img.rotate(rot, expand=True) if rot else red_isolated_img
            lines_iso = ocr_engine.recognize_image(img_iso, upscale_if_small=False, rotation=rot)
            cand_txts = [ln.text for ln in lines_iso if ln.text.strip()]
            stamp_texts.extend(cand_txts)

            v_hits = detect_void_texts(cand_txts, in_stamp=True, source_label="red_stamp_ocr")
            if v_hits:
                for vh in v_hits:
                    vh["stamp_box"] = [int(x1), int(y1), int(x2), int(y2)]
                    vh["rotation"] = rot
                    matches.append(vh)
                hit_void_in_box = True
                break

            joined = " ".join(cand_txts)
            if rot == 0 and cand_txts and _COUNTERSIGN_OR_ORG_HINT_RE.search(joined):
                break

        # 仅当红章隔离图完全未识别出任何有效文字时，对归一化小尺寸原彩切片补测 0°/90°
        if not hit_void_in_box and not stamp_texts:
            for rot in (0, 90):
                img_raw = raw_crop_img.rotate(rot, expand=True) if rot else raw_crop_img
                lines_raw = ocr_engine.recognize_image(img_raw, upscale_if_small=False, rotation=rot)
                cand_txts = [ln.text for ln in lines_raw if ln.text.strip()]
                stamp_texts.extend(cand_txts)
                v_hits = detect_void_texts(cand_txts, in_stamp=True, source_label="red_stamp_ocr")
                if v_hits:
                    for vh in v_hits:
                        vh["stamp_box"] = [int(x1), int(y1), int(x2), int(y2)]
                        vh["rotation"] = rot
                        matches.append(vh)
                    hit_void_in_box = True
                    break

        if not hit_void_in_box:
            # 确认这是一个普通（非作废）红色印章/会签章
            non_void_stamp_seen = True

    return matches, non_void_stamp_seen


# ---------------------------------------------------------------------------
# 统一对外检测入口：CAD (DWG/DXF) 与 PDF
# ---------------------------------------------------------------------------


def _build_void_result(
    matches: List[Dict[str, Any]],
    *,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    reasons: List[str] = []
    seen_r: set[str] = set()
    keywords: List[str] = []
    seen_kw: set[str] = set()
    for m in matches:
        r = str(m.get("reason") or "").strip()
        if r and r not in seen_r:
            seen_r.add(r)
            reasons.append(r)
        kw = str(m.get("keyword") or "").strip()
        if kw and kw not in seen_kw:
            seen_kw.add(kw)
            keywords.append(kw)

    detected = len(matches) > 0
    payload: Dict[str, Any] = {
        "detected": detected,
        "void_status": VOID_STATUS_SUSPECTED if detected else VOID_STATUS_VALID,
        "void_status_label": VOID_STATUS_LABELS[VOID_STATUS_SUSPECTED] if detected else VOID_STATUS_LABELS[VOID_STATUS_VALID],
        "reasons": reasons,
        "keywords": keywords,
        "matches": matches,
        "source": "auto" if detected else "none",
    }
    if extra:
        payload.update(extra)
    return payload


def detect_cad_void(
    *,
    visible_segments: Sequence[Segment],
    text_entries: Sequence[Any],
    frame_bbox: Optional[Tuple[float, float, float, float]] = None,
    title_block_roi: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """检测 CAD (DWG/DXF) 单张图纸单元的作废标记（作废文字 + 贯穿斜线/横线/交叉线）。"""
    matches: List[Dict[str, Any]] = []

    # 1. 可见文字作废词检测（自动过滤隐藏/关闭/冻结图层）
    matches.extend(detect_void_texts(text_entries, in_stamp=False, source_label="cad_text"))

    # 2. 可见几何实体贯穿线识别
    tboxes: List[Dict[str, Any]] = []
    for entry in text_entries or []:
        txt, bbox = _extract_visible_text_string(entry)
        if txt and bbox is not None:
            tboxes.append({"text": txt, "bbox": bbox})

    line_matches = analyze_void_lines(
        visible_segments,
        frame_bbox=frame_bbox,
        title_block_roi=title_block_roi,
        text_boxes=tboxes,
        source_tag="cad_vector",
    )
    matches.extend(line_matches)
    return _build_void_result(matches)


def detect_pdf_void(
    *,
    page: Optional[pymupdf.Page] = None,
    page_img_rgb: Optional[np.ndarray] = None,
    vector_text_items: Sequence[Dict[str, Any]] = (),
    ocr_items: Sequence[Dict[str, Any]] = (),
    frame_bbox: Optional[Tuple[float, float, float, float]] = None,
    title_block_roi: Optional[Sequence[float]] = None,
    is_scanned: bool = False,
    ocr_engine: Any = None,
    allow_full_page_ocr_fallback: bool = True,
) -> Dict[str, Any]:
    """检测 PDF 单页/单图框单元的作废标记（文字 + 贯穿线 + 红色作废印章）。"""
    matches: List[Dict[str, Any]] = []

    # 1. 已有矢量文字与已提取 OCR 文字的作废关键词识别
    text_pool = list(vector_text_items) + list(ocr_items)
    matches.extend(detect_void_texts(text_pool, in_stamp=False, source_label="pdf_text_or_ocr"))

    page_rect_tuple: Optional[Tuple[float, float, float, float]] = None
    mediabox_tuple: Optional[Tuple[float, float, float, float]] = None
    if page is not None:
        pr = page.rect
        page_rect_tuple = (float(pr.x0), float(pr.y0), float(pr.x1), float(pr.y1))
        mb = page.mediabox
        mediabox_tuple = (float(mb.x0), float(mb.y0), float(mb.x1), float(mb.y1))

    # 2. PDF 矢量线条检测（区分划线实体与矩形表格线，防止误缩小参考图框导致虚高占比）
    vec_line_segs, vec_rect_segs = extract_pdf_vector_primitives(page) if page is not None else ([], [])
    vec_all_segs = vec_line_segs + vec_rect_segs
    if len(vec_all_segs) >= 4:
        vec_frame = frame_bbox
        if mediabox_tuple is not None:
            if vec_frame is None:
                vec_frame = mediabox_tuple
            else:
                fx1, fy1, fx2, fy2 = (
                    min(vec_frame[0], vec_frame[2]),
                    min(vec_frame[1], vec_frame[3]),
                    max(vec_frame[0], vec_frame[2]),
                    max(vec_frame[1], vec_frame[3]),
                )
                fw, fh = max(1.0, fx2 - fx1), max(1.0, fy2 - fy1)
                check_rect = (fx1 - 0.03 * fw, fy1 - 0.03 * fh, fx2 + 0.03 * fw, fy2 + 0.03 * fh)
                inside_cnt = sum(
                    1
                    for s in vec_all_segs
                    if _point_in_rect(0.5 * (s[0] + s[2]), 0.5 * (s[1] + s[3]), check_rect)
                )
                if (inside_cnt / max(1, len(vec_all_segs))) < 0.78:
                    # 仅命中局部内框/子轮廓（如旋转页标题栏旁局部闭合框）时回退完整页框
                    vec_frame = mediabox_tuple

        matches.extend(
            analyze_void_lines(
                vec_line_segs,
                frame_bbox=vec_frame,
                title_block_roi=title_block_roi,
                text_boxes=text_pool,
                source_tag="pdf_vector",
                non_candidate_segments=vec_rect_segs,
            )
        )

    # 3. 如需光栅图像检测（扫描件线条补充 或 红章检测），确保拥有 RGB 图像
    rgb_arr = page_img_rgb
    if rgb_arr is None and page is not None:
        pix = page.get_pixmap(dpi=150, alpha=False)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        rgb_arr = arr[:, :, :3].copy() if pix.n == 4 else arr.copy()

    # 若页面几乎无矢量线条（纯扫描件或矢量线段极少），执行光栅直线兜底检测
    if rgb_arr is not None and len(vec_all_segs) < 12:
        raster_segs, eff_frame = _extract_raster_void_segments(
            rgb_arr,
            page_rect=page_rect_tuple,
            frame_bbox=frame_bbox,
        )
        if raster_segs:
            raster_matches = analyze_void_lines(
                raster_segs,
                frame_bbox=eff_frame,
                title_block_roi=title_block_roi,
                text_boxes=text_pool,
                source_tag="pdf_raster",
            )
            existing_reasons = {m.get("reason") for m in matches}
            for rm in raster_matches:
                if rm.get("reason") not in existing_reasons:
                    matches.append(rm)
                    existing_reasons.add(rm.get("reason"))

    # 4. 红色印章定位与印章 OCR 作废识别
    has_non_void_red_stamp = False
    stamp_void_detected = False
    if rgb_arr is not None and ocr_engine is not None:
        stamp_matches, has_non_void_red_stamp = _detect_red_stamp_voids(
            rgb_arr,
            ocr_engine=ocr_engine,
            page=page,
            page_rect=page_rect_tuple,
        )
        if stamp_matches:
            stamp_void_detected = True
            matches.extend(stamp_matches)

    # 5. 若为无矢量文字的扫描件/轮廓页，且尚未命中任何作废证据，补跑一次快速主体图像 OCR，防止漏掉图面大字“作废/VOID”
    if (
        allow_full_page_ocr_fallback
        and not matches
        and rgb_arr is not None
        and ocr_engine is not None
        and (is_scanned or len(vector_text_items) <= 2)
    ):
        fb_h, fb_w = rgb_arr.shape[:2]
        img_fb = Image.fromarray(rgb_arr).convert("RGB")
        if max(fb_w, fb_h) > 1280:
            sc = 1280.0 / float(max(fb_w, fb_h))
            img_fb = img_fb.resize((max(100, int(fb_w * sc)), max(100, int(fb_h * sc))), Image.Resampling.BILINEAR)
        fb_lines = ocr_engine.recognize_image(img_fb, upscale_if_small=False, rotation=0)
        fb_txts = [ln.text for ln in fb_lines if ln.text.strip()]
        matches.extend(detect_void_texts(fb_txts, in_stamp=False, source_label="pdf_full_ocr"))

    void_stamp_exclusive = bool(stamp_void_detected and not has_non_void_red_stamp)
    return _build_void_result(
        matches,
        extra={
            "void_stamp_detected": stamp_void_detected,
            "has_non_void_red_stamp": has_non_void_red_stamp,
            "void_stamp_exclusive": void_stamp_exclusive,
        },
    )


def apply_void_detection_to_unit_fields(
    *,
    decision: Any,
    void_res: Dict[str, Any],
    evidence: Dict[str, Any],
    base_flags: Optional[List[str]] = None,
    base_review_status: Optional[str] = None,
    base_confirmed_no: Optional[str] = None,
    default_source: str = "text",
) -> Tuple[List[str], str, str, bool, str, Dict[str, Any]]:
    """统一将三类作废检测结果并入 SplitDrawingUnit 字段（自动检出一律设为疑似作废）。"""
    flags = list(base_flags if base_flags is not None else decision.anomaly_flags)
    review_status = str(base_review_status if base_review_status is not None else decision.review_status)
    confirmed_no = str(base_confirmed_no if base_confirmed_no is not None else decision.confirmed_drawing_no)
    is_void = "void_drawing" in flags

    if not void_res.get("detected") and not is_void:
        return flags, review_status, confirmed_no, False, VOID_STATUS_VALID, {}

    if "void_drawing" not in flags:
        flags.append("void_drawing")
    review_status = "void"
    # 仅文件名推断不得带出 confirmed_drawing_no，保持与 S2 独立重校契约严格一致
    if decision.review_status == "pending_review" or decision.evidence.get("only_filename_evidence"):
        confirmed_no = ""

    if void_res.get("detected"):
        void_evidence = dict(void_res)
    else:
        hits = [str(k) for k in (decision.evidence.get("void_hits") or []) if str(k).strip()]
        void_evidence = _build_void_result(
            [{"reason": "作废文字", "keyword": kw, "source": default_source} for kw in hits]
        )

    existing_hits = list(evidence.get("void_hits") or [])
    for kw in void_evidence.get("keywords") or []:
        if kw not in existing_hits:
            existing_hits.append(kw)
    evidence["void_hits"] = existing_hits
    evidence["void_detection"] = void_evidence
    return flags, review_status, confirmed_no, True, VOID_STATUS_SUSPECTED, void_evidence

