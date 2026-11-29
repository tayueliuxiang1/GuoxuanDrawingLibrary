"""二维空间索引与 CAD/PDF 矢量标题栏格网重建引擎（Milestone 2 核心模块）。

核心能力：
1. SpatialTextIndex：基于 2D 网格哈希的空间索引，摆脱对 DXF 实体句柄遍历顺序的依赖。
2. reconstruct_title_block_grid：递归展开后的全量二维正交线段拓扑重组，自动定位真正标题栏区域
   （兼容右下角、左下角、全底窄条带如 DJ2015、右上角以及无外框独立图纸如 Drawing1/DJ2319）。
3. 基于重建单元格矩形拓扑执行精确邻格寻值（同格标签、同格编码+零件名拆分、正右格、正下格），
   替代脆弱的全局半径估算与硬编码 0.52w × 0.28h ROI 切割，并阻断跨越空白区向公差表等噪点误合并。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


TITLE_GRID_KEYWORDS = (
    "图号", "图纸编号", "图纸名称", "图样代号", "代号", "名称",
    "材料", "材质", "牌号", "合金", "比例", "重量", "米重", "日期", "制图", "设计",
    "校对", "审核", "批准", "审定", "阶段", "版次", "共", "页", "国轩",
    "DWG", "DRAWING", "TITLE", "SCALE", "MATERIAL", "MAT", "ALLOY",
)
TOLERANCE_TABLE_HINTS = (
    "未注壁厚", "未注公差", "未注圆角", "直线度", "平面度", "垂直度",
    "弯曲度", "扭拧度", "允许偏差", "尺寸范围", "高精级", "超高精级",
)
_GRID_HEADER_STOPWORDS = frozenset({
    "图号", "图纸编号", "图纸编号名称", "图样代号", "代号", "名称", "图名", "图纸名称",
    "材料", "材质", "牌号", "合金", "材料牌号", "合金牌号", "规格材质", "比例", "重量", "米重", "日期", "制图", "设计", "校对", "审核",
    "批准", "审定", "阶段", "阶段标记", "版次", "共", "页", "第", "数量", "单位",
    "备注", "备注信息", "周长", "面积", "外接圆", "执行标准", "表面处理", "精度等级",
    "出材壁厚", "签名", "签字", "客户签字", "厂长签字", "工艺", "标准化",
    "DWG", "DWGNO", "DRAWING", "DRAWINGNO", "TITLE", "NAME", "SCALE", "MATERIAL", "MAT", "ALLOY", "DATE", "NO",
})


def _is_grid_header_only(text: str) -> bool:
    comp = re.sub(r"[\s:：/|]+", "", (text or "").strip()).upper()
    return (not comp) or (comp in _GRID_HEADER_STOPWORDS)

CODE_OR_MIXED_HINT_RE = re.compile(r"(?:[A-Z]{1,6}[-_][A-Z0-9]{1,8}|[A-Z]{1,6}\d{2,6}[\u4e00-\u9fff]{2,})")


def _norm_compact(text: str) -> str:
    return re.sub(r"[\s:：]+", "", (text or "").strip())


def _item_xy_bbox(item: Dict[str, Any]) -> Tuple[Optional[Tuple[float, float]], Optional[Tuple[float, float, float, float]]]:
    bb = item.get("bbox")
    norm_bb: Optional[Tuple[float, float, float, float]] = None
    if isinstance(bb, (list, tuple)) and len(bb) == 4:
        norm_bb = (
            min(float(bb[0]), float(bb[2])),
            min(float(bb[1]), float(bb[3])),
            max(float(bb[0]), float(bb[2])),
            max(float(bb[1]), float(bb[3])),
        )
    if item.get("x") is not None and item.get("y") is not None:
        pt = (float(item["x"]), float(item["y"]))
        if norm_bb is None:
            norm_bb = (pt[0], pt[1], pt[0], pt[1])
        return pt, norm_bb
    if norm_bb is not None:
        return ((norm_bb[0] + norm_bb[2]) / 2.0, (norm_bb[1] + norm_bb[3]) / 2.0), norm_bb
    return None, None


class SpatialTextIndex:
    """基于均匀二维栅格划分的高效空间文本查询索引。"""

    def __init__(self, items: Iterable[Dict[str, Any]], *, cell_size: float = 25.0) -> None:
        self.cell_size = max(5.0, float(cell_size))
        self.records: List[Tuple[int, Dict[str, Any], Tuple[float, float], Tuple[float, float, float, float]]] = []
        self._buckets: Dict[Tuple[int, int], List[int]] = {}

        for idx, it in enumerate(items):
            pt, bb = _item_xy_bbox(it)
            if pt is None or bb is None:
                continue
            rec_idx = len(self.records)
            self.records.append((idx, it, pt, bb))
            cx1 = int(math.floor(bb[0] / self.cell_size))
            cx2 = int(math.floor(bb[2] / self.cell_size))
            cy1 = int(math.floor(bb[1] / self.cell_size))
            cy2 = int(math.floor(bb[3] / self.cell_size))
            # 防止异常超大文本框铺满过多桶，限制单实体覆盖桶数上限
            if (cx2 - cx1 + 1) * (cy2 - cy1 + 1) <= 120:
                for gx in range(cx1, cx2 + 1):
                    for gy in range(cy1, cy2 + 1):
                        self._buckets.setdefault((gx, gy), []).append(rec_idx)
            else:
                gx = int(math.floor(pt[0] / self.cell_size))
                gy = int(math.floor(pt[1] / self.cell_size))
                self._buckets.setdefault((gx, gy), []).append(rec_idx)

    @property
    def is_populated(self) -> bool:
        return len(self.records) > 0

    def query_bbox(self, box: Tuple[float, float, float, float], *, tol: float = 2.0) -> List[Tuple[int, Dict[str, Any], Tuple[float, float], Tuple[float, float, float, float]]]:
        x1, y1, x2, y2 = box[0] - tol, box[1] - tol, box[2] + tol, box[3] + tol
        gx1, gx2 = int(math.floor(x1 / self.cell_size)), int(math.floor(x2 / self.cell_size))
        gy1, gy2 = int(math.floor(y1 / self.cell_size)), int(math.floor(y2 / self.cell_size))
        seen: set[int] = set()
        hits: List[Tuple[int, Dict[str, Any], Tuple[float, float], Tuple[float, float, float, float]]] = []
        for gx in range(gx1, gx2 + 1):
            for gy in range(gy1, gy2 + 1):
                for r_idx in self._buckets.get((gx, gy), ()):
                    if r_idx in seen:
                        continue
                    seen.add(r_idx)
                    orig_idx, item, pt, bb = self.records[r_idx]
                    in_pt = x1 <= pt[0] <= x2 and y1 <= pt[1] <= y2
                    inter_bb = not (bb[2] < x1 or bb[0] > x2 or bb[3] < y1 or bb[1] > y2)
                    if in_pt or inter_bb:
                        hits.append((orig_idx, item, pt, bb))
        return hits

    def query_radius(
        self,
        cx: float,
        cy: float,
        radius_x: float = 150.0,
        radius_y: float = 60.0,
    ) -> List[Tuple[int, Dict[str, Any], Tuple[float, float], Tuple[float, float, float, float]]]:
        return self.query_bbox((cx - radius_x, cy - radius_y, cx + radius_x, cy + radius_y), tol=0.0)


@dataclass
class TitleBlockGridResult:
    grid_found: bool = False
    grid_bbox: Optional[List[float]] = None
    h_line_count: int = 0
    v_line_count: int = 0
    intersection_count: int = 0
    estimated_cells: int = 0
    unique_x_levels: List[float] = field(default_factory=list)
    unique_y_levels: List[float] = field(default_factory=list)
    keywords_matched: List[str] = field(default_factory=list)
    has_code_label: bool = False
    has_material_label: bool = False
    has_title_or_part: bool = False
    cell_pairs: List[Dict[str, Any]] = field(default_factory=list)
    in_grid_item_indices: List[int] = field(default_factory=list)

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "grid_found": self.grid_found,
            "grid_bbox": [round(v, 3) for v in self.grid_bbox] if self.grid_bbox else None,
            "h_line_count": self.h_line_count,
            "v_line_count": self.v_line_count,
            "intersection_count": self.intersection_count,
            "estimated_cells": self.estimated_cells,
            "keywords_matched": self.keywords_matched,
            "has_code_label": self.has_code_label,
            "has_material_label": self.has_material_label,
            "has_title_or_part": self.has_title_or_part,
            "cell_pairs_count": len(self.cell_pairs),
            "cell_pairs": self.cell_pairs[:25],
        }


def _cluster_1d(vals: List[float], tol: float = 1.2) -> List[float]:
    if not vals:
        return []
    sv = sorted(vals)
    clusters = [[sv[0]]]
    for v in sv[1:]:
        if v - clusters[-1][-1] <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def _break_spanning_outer_wall(
    seg: Tuple[float, float, float, float],
    orthogonal_coords: List[float],
    max_gap: float,
) -> List[Tuple[float, float, float, float]]:
    """防止外图框长边框线把底端标题栏与上方公差表粘成同一个连通分量：
    如果线段在相邻正交交点之间存在大于 max_gap 的巨大空白段，按空白段劈裂，仅保留密集网格交汇区间。"""
    x1, y1, x2, y2 = seg
    is_h = abs(y1 - y2) <= abs(x1 - x2)
    a0, a1 = (min(x1, x2), max(x1, x2)) if is_h else (min(y1, y2), max(y1, y2))
    length = a1 - a0
    if length <= max_gap or len(orthogonal_coords) < 2:
        return [seg]

    pts = sorted(c for c in orthogonal_coords if a0 - 1.5 <= c <= a1 + 1.5)
    if len(pts) < 2:
        return [seg]

    chunks: List[Tuple[float, float]] = []
    cur_start, cur_end = pts[0], pts[0]
    for p in pts[1:]:
        if p - cur_end <= max_gap:
            cur_end = p
        else:
            if cur_end - cur_start >= 4.0:
                chunks.append((cur_start, cur_end))
            cur_start, cur_end = p, p
    if cur_end - cur_start >= 4.0:
        chunks.append((cur_start, cur_end))

    if len(chunks) <= 1:
        if chunks and (length - (chunks[0][1] - chunks[0][0])) > max_gap * 0.8:
            c0, c1 = chunks[0]
            return [(c0, y1, c1, y2)] if is_h else [(x1, c0, x2, c1)]
        return [seg]

    out: List[Tuple[float, float, float, float]] = []
    for c0, c1 in chunks:
        if is_h:
            out.append((c0, y1, c1, y2))
        else:
            out.append((x1, c0, x2, c1))
    return out


def merge_collinear_segments(
    segments: List[Tuple[float, float, float, float]],
    align_tol: float = 2.0,
    max_bridge_gap: float = 30.0,
) -> List[Tuple[float, float, float, float]]:
    """通用共线正交线段合并（断线桥接）。

    仅合并同方向（水平/垂直）、对齐坐标差 <= align_tol、且沿走向间隙 <= max_bridge_gap 的
    共线正交线段（典型场景：图框边线被文字、尺寸线或剖面填充打断形成的短缺口）。
    对齐坐标不同的相邻图框边线不会被误连，从而避免把两个相邻独立图框桥接成一个大框。

    参数:
        segments: (x1, y1, x2, y2) 线段列表（应为正交线段，方向按 dx/dy 主导判定）。
        align_tol: 同一条共线边的对齐坐标容差。
        max_bridge_gap: 允许桥接的最大沿走向间隙（安全阈值，超过则视为两个独立图框不合并）。

    返回:
        合并后的 (x1, y1, x2, y2) 线段列表。
    """
    if not segments:
        return []

    # 1) 按方向拆分：水平 (coord=y, along=x)、垂直 (coord=x, along=y)
    h_items: List[Tuple[float, float, float]] = []  # (y, x1, x2)
    v_items: List[Tuple[float, float, float]] = []  # (x, y1, y2)
    for x1, y1, x2, y2 in segments:
        if abs(y1 - y2) <= abs(x1 - x2):
            h_items.append(((y1 + y2) / 2.0, min(x1, x2), max(x1, x2)))
        else:
            v_items.append(((x1 + x2) / 2.0, min(y1, y2), max(y1, y2)))

    def _merge_axis(items: List[Tuple[float, float, float]]) -> List[Tuple[float, float, float]]:
        out: List[Tuple[float, float, float]] = []
        ordered = sorted(items, key=lambda t: t[0])
        i, n = 0, len(ordered)
        while i < n:
            j = i
            coords = [ordered[i][0]]
            # 2) 对齐坐标聚类（相邻坐标差 <= align_tol 视为同一条共线边）
            while j + 1 < n and ordered[j + 1][0] - ordered[j][0] <= align_tol:
                j += 1
                coords.append(ordered[j][0])
            coord = sum(coords) / len(coords)
            # 3) 簇内沿走向桥接合并：间隙 <= max_bridge_gap 才连接
            runs = sorted((s, e) for _, s, e in ordered[i : j + 1])
            merged_runs: List[Tuple[float, float]] = []
            cur_s, cur_e = runs[0]
            for s, e in runs[1:]:
                if s - cur_e <= max_bridge_gap:
                    cur_e = max(cur_e, e)
                else:
                    merged_runs.append((cur_s, cur_e))
                    cur_s, cur_e = s, e
            merged_runs.append((cur_s, cur_e))
            for s, e in merged_runs:
                out.append((coord, s, e))
            i = j + 1
        return out

    result: List[Tuple[float, float, float, float]] = []
    for y, x1, x2 in _merge_axis(h_items):
        result.append((x1, y, x2, y))
    for x, y1, y2 in _merge_axis(v_items):
        result.append((x, y1, x, y2))
    return result


def _point_cell_bounds(
    px: float,
    py: float,
    h_segs: List[Tuple[float, float, float]],  # (y, x1, x2)
    v_segs: List[Tuple[float, float, float]],  # (x, y1, y2)
    grid_bbox: Tuple[float, float, float, float],
    tol: float = 2.0,
) -> Tuple[float, float, float, float]:
    """根据点 (px, py) 周围最近的正交栅格线反推其真实合并/未合并单元格外接矩形。"""
    y_below = [hy for hy, hx1, hx2 in h_segs if hx1 - tol <= px <= hx2 + tol and hy <= py + 0.5]
    y_above = [hy for hy, hx1, hx2 in h_segs if hx1 - tol <= px <= hx2 + tol and hy >= py - 0.5]
    # 避免 py 刚好踩在线上导致上下重合
    y_bot = max((y for y in y_below if py - y > 0.3), default=grid_bbox[1])
    y_top = min((y for y in y_above if y - py > 0.3), default=grid_bbox[3])

    x_left_cands = [vx for vx, vy1, vy2 in v_segs if vy1 - tol <= py <= vy2 + tol and vx <= px + 0.5]
    x_right_cands = [vx for vx, vy1, vy2 in v_segs if vy1 - tol <= py <= vy2 + tol and vx >= px - 0.5]
    x_left = max((x for x in x_left_cands if px - x > 0.3), default=grid_bbox[0])
    x_right = min((x for x in x_right_cands if x - px > 0.3), default=grid_bbox[2])

    return (x_left, y_bot, x_right, y_top)


def reconstruct_title_block_grid(
    segments: List[Tuple[float, float, float, float]],
    text_items: List[Dict[str, Any]],
    *,
    frame_bbox: Optional[Tuple[float, float, float, float]] = None,
    label_pattern: Optional[re.Pattern[str]] = None,
    y_axis_up: bool = True,
) -> TitleBlockGridResult:
    """从二维线段集合与文本项中自动定位标题栏表头格网，并按单元格拓扑配对字段。"""
    if not segments or not text_items:
        return TitleBlockGridResult(grid_found=False)

    # 1. 限定域与尺度的自适应容差
    if frame_bbox is not None:
        fx1, fy1, fx2, fy2 = frame_bbox
        fw = max(20.0, fx2 - fx1)
        fh = max(20.0, fy2 - fy1)
        margin = max(4.0, 0.02 * max(fw, fh))
        scoped_segs = [
            s for s in segments
            if (fx1 - margin <= (s[0] + s[2]) / 2.0 <= fx2 + margin)
            and (fy1 - margin <= (s[1] + s[3]) / 2.0 <= fy2 + margin)
        ]
    else:
        xs = [s[0] for s in segments] + [s[2] for s in segments]
        ys = [s[1] for s in segments] + [s[3] for s in segments]
        fx1, fx2 = min(xs), max(xs)
        fy1, fy2 = min(ys), max(ys)
        fw = max(20.0, fx2 - fx1)
        fh = max(20.0, fy2 - fy1)
        scoped_segs = segments

    ortho_tol = 1.5
    min_seg_len = 3.0
    max_bridge_gap_v = max(45.0, min(110.0, fh * 0.28))
    max_bridge_gap_h = max(75.0, min(260.0, fw * 0.65))

    raw_h: List[Tuple[float, float, float, float]] = []
    raw_v: List[Tuple[float, float, float, float]] = []
    for x1, y1, x2, y2 in scoped_segs:
        dx, dy = abs(x2 - x1), abs(y2 - y1)
        if dy <= ortho_tol and dx >= min_seg_len:
            raw_h.append((min(x1, x2), (y1 + y2) / 2.0, max(x1, x2), (y1 + y2) / 2.0))
        elif dx <= ortho_tol and dy >= min_seg_len:
            raw_v.append(((x1 + x2) / 2.0, min(y1, y2), (x1 + x2) / 2.0, max(y1, y2)))

    if len(raw_h) < 3 or len(raw_v) < 3:
        return TitleBlockGridResult(grid_found=False)

    # 先按正交交点劈裂跨大空白区的外框长墙（特别是 V 墙跨越主视图直达上方公差表）
    all_vx_hits: Dict[int, List[float]] = {i: [] for i in range(len(raw_h))}
    all_hy_hits: Dict[int, List[float]] = {j: [] for j in range(len(raw_v))}
    inter_tol = 1.8
    for hi, (hx1, hy, hx2, _) in enumerate(raw_h):
        for vj, (vx, vy1, _, vy2) in enumerate(raw_v):
            if (hx1 - inter_tol <= vx <= hx2 + inter_tol) and (vy1 - inter_tol <= hy <= vy2 + inter_tol):
                all_vx_hits[hi].append(vx)
                all_hy_hits[vj].append(hy)

    h_list: List[Tuple[float, float, float]] = []  # (y, x1, x2)
    for hi, seg in enumerate(raw_h):
        for bseg in _break_spanning_outer_wall(seg, all_vx_hits[hi], max_bridge_gap_h):
            h_list.append((bseg[1], min(bseg[0], bseg[2]), max(bseg[0], bseg[2])))

    v_list: List[Tuple[float, float, float]] = []  # (x, y1, y2)
    for vj, seg in enumerate(raw_v):
        for bseg in _break_spanning_outer_wall(seg, all_hy_hits[vj], max_bridge_gap_v):
            v_list.append((bseg[0], min(bseg[1], bseg[3]), max(bseg[1], bseg[3])))

    if len(h_list) < 3 or len(v_list) < 3:
        return TitleBlockGridResult(grid_found=False)

    # 2. Union-Find 聚类连通的正交表格网
    n_h = len(h_list)
    n_tot = n_h + len(v_list)
    parent = list(range(n_tot))

    def find(u: int) -> int:
        while parent[u] != u:
            parent[u] = parent[parent[u]]
            u = parent[u]
        return u

    def union(u: int, v: int) -> None:
        ru, rv = find(u), find(v)
        if ru != rv:
            parent[rv] = ru

    comp_intersections: List[Tuple[int, int]] = []
    for hi, (hy, hx1, hx2) in enumerate(h_list):
        for vj, (vx, vy1, vy2) in enumerate(v_list):
            if (hx1 - inter_tol <= vx <= hx2 + inter_tol) and (vy1 - inter_tol <= hy <= vy2 + inter_tol):
                union(hi, n_h + vj)
                comp_intersections.append((hi, vj))

    if len(comp_intersections) < 6:
        return TitleBlockGridResult(grid_found=False)

    # 聚合每个连通分量
    comp_h: Dict[int, List[Tuple[float, float, float]]] = {}
    comp_v: Dict[int, List[Tuple[float, float, float]]] = {}
    comp_inter_cnt: Dict[int, int] = {}
    for hi, hseg in enumerate(h_list):
        comp_h.setdefault(find(hi), []).append(hseg)
    for vj, vseg in enumerate(v_list):
        comp_v.setdefault(find(n_h + vj), []).append(vseg)
    for hi, _ in comp_intersections:
        root = find(hi)
        comp_inter_cnt[root] = comp_inter_cnt.get(root, 0) + 1

    spatial_idx = SpatialTextIndex(text_items, cell_size=max(15.0, min(40.0, fw * 0.08)))

    best_score = -1e9
    best_comp: Optional[Dict[str, Any]] = None

    for root, hs in comp_h.items():
        vs = comp_v.get(root, [])
        icnt = comp_inter_cnt.get(root, 0)
        if len(hs) < 3 or len(vs) < 3 or icnt < 6:
            continue

        gx1 = min(min(h[1] for h in hs), min(v[0] for v in vs))
        gx2 = max(max(h[2] for h in hs), max(v[0] for v in vs))
        gy1 = min(min(h[0] for h in hs), min(v[1] for v in vs))
        gy2 = max(max(h[0] for h in hs), max(v[2] for v in vs))
        gw, gh = gx2 - gx1, gy2 - gy1
        if gw < 15.0 or gh < 10.0:
            continue

        ux = _cluster_1d([v[0] for v in vs], tol=1.2)
        uy = _cluster_1d([h[0] for h in hs], tol=1.2)
        if len(ux) < 2 or len(uy) < 2:
            continue
        est_cells = (len(ux) - 1) * (len(uy) - 1)
        if est_cells < 3:
            continue

        hits = spatial_idx.query_bbox((gx1, gy1, gx2, gy2), tol=3.0)
        matched_kws: List[str] = []
        tol_hits = 0
        code_hint_hits = 0
        has_code_lbl = False
        has_mat_lbl = False
        has_title_part = False

        for _, it, _, _ in hits:
            if str(it.get("entity_role", "annotation")).lower() == "dimension":
                continue
            txt = str(it.get("text", "")).strip()
            comp = _norm_compact(txt)
            up = txt.upper()
            for kw in TITLE_GRID_KEYWORDS:
                if kw in comp or kw in up:
                    if kw not in matched_kws:
                        matched_kws.append(kw)
            if any(k in comp for k in ("图号", "图纸编号", "图样代号", "DWGNO")):
                has_code_lbl = True
            if any(k in comp or k in up for k in ("材料", "材质", "牌号", "合金", "MATERIAL", "ALLOY")):
                has_mat_lbl = True
            if any(k in comp for k in ("名称", "图名", "型材", "横梁", "纵梁", "边梁", "吊耳", "底板", "支架", "图纸编号名称")):
                has_title_part = True
            if any(th in comp for th in TOLERANCE_TABLE_HINTS):
                tol_hits += 1
            if CODE_OR_MIXED_HINT_RE.search(up):
                code_hint_hits += 1

        # 评分原则：标题栏关键词 + 编码线索 + 单元格结构密度 >> 公差表扣分
        score = (
            len(matched_kws) * 14.0
            + (22.0 if has_code_lbl else 0.0)
            + (12.0 if has_mat_lbl else 0.0)
            + (10.0 if has_title_part else 0.0)
            + min(30.0, code_hint_hits * 15.0)
            + min(20.0, est_cells * 0.5)
            - tol_hits * 16.0
        )
        # 温和角落倾向（右下、左下、全底优先于纯粹顶部空白表，但仍允许左上/右上标题栏反超）
        if frame_bbox is not None and len(matched_kws) > 0:
            rel_y = ((gy1 + gy2) / 2.0 - fy1) / fh
            if y_axis_up and rel_y <= 0.40:
                score += 6.0
            elif not y_axis_up and rel_y >= 0.60:
                score += 6.0

        # 至少需要命中 1 个标题栏词或代码线索，或者网格够大 (>= 6 格) 作为兜底表格
        if len(matched_kws) == 0 and code_hint_hits == 0 and est_cells < 6:
            continue

        if score > best_score:
            best_score = score
            best_comp = {
                "hs": hs,
                "vs": vs,
                "ux": ux,
                "uy": uy,
                "icnt": icnt,
                "est_cells": est_cells,
                "bbox": [gx1, gy1, gx2, gy2],
                "hits": hits,
                "matched_kws": matched_kws,
                "has_code_lbl": has_code_lbl,
                "has_mat_lbl": has_mat_lbl,
                "has_title_part": has_title_part,
            }

    if best_comp is None or best_score <= 0.0:
        return TitleBlockGridResult(grid_found=False)

    gbox_t = (best_comp["bbox"][0], best_comp["bbox"][1], best_comp["bbox"][2], best_comp["bbox"][3])
    hits = best_comp["hits"]
    hs = best_comp["hs"]
    vs = best_comp["vs"]

    # 3. 为格网内每个文本项计算精确单元格，并建立无句柄依赖的单元格双向寻值配对
    cell_records: List[Dict[str, Any]] = []
    in_grid_indices: List[int] = []
    for orig_idx, it, pt, bb in hits:
        in_grid_indices.append(orig_idx)
        if str(it.get("entity_role", "annotation")).lower() == "dimension":
            continue
        cbox = _point_cell_bounds(pt[0], pt[1], hs, vs, gbox_t, tol=2.2)
        cell_records.append(
            {
                "orig_idx": orig_idx,
                "item": it,
                "text": str(it.get("text", "")).strip(),
                "pt": pt,
                "bbox": bb,
                "cell": cbox,
            }
        )

    cell_pairs: List[Dict[str, Any]] = []
    lbl_re = label_pattern or re.compile(
        r"(?:图\s*号|图\s*纸\s*编\s*号(?:\s*名\s*称)?|图\s*样\s*代\s*号|代\s*号|DWG[\s._-]*NO\.?|DRAWING[\s._-]*NO\.?)\s*[:：]?\s*",
        re.IGNORECASE,
    )

    for rec in cell_records:
        raw_txt = rec["text"]
        m_lbl = lbl_re.search(raw_txt)
        if not m_lbl:
            continue
        remainder = raw_txt[m_lbl.end() :].strip()
        if remainder:
            # 同格内带分隔或同行拼接
            cell_pairs.append(
                {
                    "relation": "grid_same_cell",
                    "label": raw_txt[: m_lbl.end()].strip(),
                    "label_idx": rec["orig_idx"],
                    "value": remainder,
                    "value_idx": rec["orig_idx"],
                    "cell_bbox": [round(v, 2) for v in rec["cell"]],
                }
            )
            continue

        lc = rec["cell"]
        lpt = rec["pt"]
        l_w = max(5.0, lc[2] - lc[0])
        l_h = max(3.0, lc[3] - lc[1])

        best_val: Optional[Tuple[float, str, Dict[str, Any]]] = None
        for other in cell_records:
            if other["orig_idx"] == rec["orig_idx"]:
                continue
            otxt = other["text"]
            if not otxt or lbl_re.fullmatch(otxt.strip()) or _is_grid_header_only(otxt):
                continue
            oc = other["cell"]
            opt = other["pt"]
            code_bonus = -2.0 if CODE_OR_MIXED_HINT_RE.search(otxt.upper()) else 0.0
            # 同一合并格内的另一项文本（例如模板标签与填入值共处同一个格子中）
            same_cell_overlap_x = min(lc[2], oc[2]) - max(lc[0], oc[0])
            same_cell_overlap_y = min(lc[3], oc[3]) - max(lc[1], oc[1])
            if (
                abs(lc[0] - oc[0]) <= 3.0
                and abs(lc[2] - oc[2]) <= 3.0
                and abs(lc[1] - oc[1]) <= 3.0
                and abs(lc[3] - oc[3]) <= 3.0
            ):
                cand_score = 1.0 + math.hypot(opt[0] - lpt[0], opt[1] - lpt[1]) * 0.05 + code_bonus
                if best_val is None or cand_score < best_val[0]:
                    best_val = (cand_score, "grid_same_cell", other)
                continue

            # 正右侧相邻单元格：X 从 lc[2] 开始向右紧接，Y 投影与标签格明显重叠
            if same_cell_overlap_y > min(l_h, oc[3] - oc[1]) * 0.35 and (lc[2] - 3.5 <= opt[0] <= lc[2] + max(130.0, l_w * 3.5)):
                gap_x = max(0.0, oc[0] - lc[2])
                if gap_x <= 12.0:
                    cand_score = 5.0 + gap_x + abs(opt[1] - lpt[1]) * 0.3 + code_bonus
                    if best_val is None or cand_score < best_val[0]:
                        best_val = (cand_score, "grid_right_cell", other)
                    continue

            # 正下方相邻单元格（兼容 CAD Y 向上 y_axis_up=True 及 PDF Y 向下）
            below_ok = (opt[1] < lc[1] + 2.5 and oc[3] >= lc[1] - max(35.0, l_h * 2.5)) if y_axis_up else (opt[1] > lc[3] - 2.5 and oc[1] <= lc[3] + max(35.0, l_h * 2.5))
            if below_ok and same_cell_overlap_x > min(l_w, oc[2] - oc[0]) * 0.30:
                gap_y = max(0.0, lc[1] - oc[3]) if y_axis_up else max(0.0, oc[1] - lc[3])
                if gap_y <= 12.0:
                    cand_score = 6.0 + gap_y + abs(opt[0] - lpt[0]) * 0.15 + code_bonus
                    if best_val is None or cand_score < best_val[0]:
                        best_val = (cand_score, "grid_below_cell", other)

        if best_val is not None:
            _, rel_name, v_rec = best_val
            cell_pairs.append(
                {
                    "relation": rel_name,
                    "label": raw_txt,
                    "label_idx": rec["orig_idx"],
                    "value": v_rec["text"],
                    "value_idx": v_rec["orig_idx"],
                    "value_bbox": [round(v, 2) for v in v_rec["bbox"]],
                    "cell_bbox": [round(v, 2) for v in v_rec["cell"]],
                }
            )

    return TitleBlockGridResult(
        grid_found=True,
        grid_bbox=best_comp["bbox"],
        h_line_count=len(hs),
        v_line_count=len(vs),
        intersection_count=best_comp["icnt"],
        estimated_cells=best_comp["est_cells"],
        unique_x_levels=[round(v, 3) for v in best_comp["ux"]],
        unique_y_levels=[round(v, 3) for v in best_comp["uy"]],
        keywords_matched=best_comp["matched_kws"],
        has_code_label=best_comp["has_code_lbl"],
        has_material_label=best_comp["has_mat_lbl"],
        has_title_or_part=best_comp["has_title_part"],
        cell_pairs=cell_pairs,
        in_grid_item_indices=sorted(set(in_grid_indices)),
    )
