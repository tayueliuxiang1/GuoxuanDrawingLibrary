"""PDF 矢量结构、扫描件判定、四角开放密度标题栏定位与缩略图渲染模块（Milestone 3 沙箱版本）。

Milestone 3 增强要点：
1. 新增 `detect_pdf_title_block_candidates`：基于低分率正交短线/交点密度探测（过滤 >58% 跨幅长边框），
   打破原硬编码右下角盲区，同时兼容左下（如 DK2406 竖排扫描）、右下、左上、右上与底栏布局，
   并返回紧凑精准裁剪区域与首选试探角度建议。
2. 保持 `detect_pdf_vector_frames` 与 `detect_pdf_raster_frames` 完整兼容，零回归支持一页多框与重叠界定。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
import pymupdf
from PIL import Image

from modules.split_models import FrameBox


@dataclass
class PdfSummary:
    file_path: str
    page_count: int
    has_extractable_text: bool


def inspect_pdf_summary(pdf_path: str | Path) -> PdfSummary:
    """使用 PyMuPDF 快速探测 PDF 页数及是否含矢量文本层。"""
    p = Path(pdf_path)
    if not p.is_file():
        raise FileNotFoundError(f"PDF 文件不存在: {p}")
    doc = pymupdf.open(str(p))
    try:
        page_count = doc.page_count
        has_text = False
        if page_count > 0:
            sample = doc[0].get_text("text") or ""
            has_text = bool(sample.strip())
        return PdfSummary(
            file_path=str(p),
            page_count=page_count,
            has_extractable_text=has_text,
        )
    finally:
        doc.close()


def _rect_iou(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(1e-6, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-6, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


def _contains(outer: Tuple[float, float, float, float], inner: Tuple[float, float, float, float], tol: float = 4.0) -> bool:
    return (
        outer[0] - tol <= inner[0]
        and outer[1] - tol <= inner[1]
        and outer[2] + tol >= inner[2]
        and outer[3] + tol >= inner[3]
    )


def _merge_pdf_rects(
    raw_rects: List[Tuple[float, float, float, float, str]],
    page_w: float,
    page_h: float,
    space_name: str,
) -> Tuple[List[FrameBox], bool]:
    """合并双线内外套框并检查是否存在不确定的重叠分割边界。"""
    if not raw_rects:
        return [], False

    page_area = max(1.0, page_w * page_h)
    valid = []
    for x1, y1, x2, y2, method in raw_rects:
        w, h = abs(x2 - x1), abs(y2 - y1)
        if w < page_w * 0.18 or h < page_h * 0.18:
            continue
        if w * h < page_area * 0.08:
            continue
        aspect = max(w / max(1.0, h), h / max(1.0, w))
        if aspect > 6.0:
            continue
        valid.append((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2), method))

    if not valid:
        return [], False

    valid.sort(key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), reverse=True)
    kept: List[Tuple[float, float, float, float, str]] = []
    uncertain_overlap = False

    for cand in valid:
        c_box = cand[:4]
        skip = False
        for k in kept:
            k_box = k[:4]
            iou = _rect_iou(c_box, k_box)
            if iou > 0.72 or _contains(k_box, c_box):
                skip = True
                break
            if cand[4] == k[4] == "opencv_raster_rect":
                outer_area = (k[2]-k[0]) * (k[3]-k[1])
                cand_area = (cand[2]-cand[0]) * (cand[3]-cand[1])
                overlap = (max(0.0, min(k[2], cand[2])-max(k[0], cand[0]))
                           * max(0.0, min(k[3], cand[3])-max(k[1], cand[1])))
                if (outer_area >= .55*page_area and cand_area <= outer_area*.35
                        and overlap >= .85*cand_area):
                    # A scan can join the title grid to ink just outside the
                    # border. Keep the evidence, but force whole-page review.
                    uncertain_overlap = True
                    break
            if 0.25 < iou <= 0.72:
                uncertain_overlap = True
                skip = True
                break
        if not skip:
            kept.append(cand)

    kept.sort(key=lambda r: (round(r[1], 1), round(r[0], 1)))

    frames: List[FrameBox] = []
    for x1, y1, x2, y2, method in kept:
        w, h = x2 - x1, y2 - y1
        roi = [x2 - 0.45 * w, y2 - 0.28 * h, x2, y2]
        frames.append(
            FrameBox(
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                source_space=space_name,
                detection_method=method,
                title_block_roi=roi,
            )
        )
    return frames, uncertain_overlap


def detect_pdf_vector_frames(page: pymupdf.Page, page_no: int) -> Tuple[List[FrameBox], bool]:
    """从 PDF 矢量绘图指令中提取大型图框矩形。"""
    raw_rects: List[Tuple[float, float, float, float, str]] = []
    drawings = page.get_drawings()
    for d in drawings:
        rect = d.get("rect")
        if rect is None:
            continue
        items = d.get("items", [])
        has_re = any(it[0] == "re" for it in items)
        line_cnt = sum(1 for it in items if it[0] == "l")
        if has_re or line_cnt >= 3:
            raw_rects.append((float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1), "pdf_vector_rect"))

    h_lines: List[Tuple[float, float, float]] = []
    v_lines: List[Tuple[float, float, float]] = []
    pw, ph = float(page.rect.width), float(page.rect.height)
    for d in drawings:
        for it in d.get("items", []):
            if it[0] == "l":
                p1, p2 = it[1], it[2]
                dx, dy = abs(p1.x - p2.x), abs(p1.y - p2.y)
                if dy <= 1.5 and dx >= pw * 0.22:
                    h_lines.append(((p1.y + p2.y) / 2.0, min(p1.x, p2.x), max(p1.x, p2.x)))
                elif dx <= 1.5 and dy >= ph * 0.22:
                    v_lines.append(((p1.x + p2.x) / 2.0, min(p1.y, p2.y), max(p1.y, p2.y)))

    for i in range(min(40, len(h_lines))):
        y1, hx1, hx2 = h_lines[i]
        for j in range(i + 1, min(40, len(h_lines))):
            y2, h2x1, h2x2 = h_lines[j]
            if abs(y1 - y2) < ph * 0.18:
                continue
            tol = max(3.0, 0.02 * pw)
            if abs(hx1 - h2x1) <= tol and abs(hx2 - h2x2) <= tol:
                xmin, xmax = (hx1 + h2x1) / 2.0, (hx2 + h2x2) / 2.0
                ymin, ymax = min(y1, y2), max(y1, y2)
                has_l = any(abs(vx - xmin) <= tol and vy1 <= ymin + tol and vy2 >= ymax - tol for vx, vy1, vy2 in v_lines)
                has_r = any(abs(vx - xmax) <= tol and vy1 <= ymin + tol and vy2 >= ymax - tol for vx, vy1, vy2 in v_lines)
                if has_l and has_r:
                    raw_rects.append((xmin, ymin, xmax, ymax, "pdf_4line_rect"))

    return _merge_pdf_rects(raw_rects, pw, ph, f"PDF:P{page_no}")


def detect_pdf_raster_frames(page_img_rgb: np.ndarray, page_w: float, page_h: float, page_no: int) -> Tuple[List[FrameBox], bool]:
    """从扫描件渲染图像中使用 OpenCV 轮廓检测外图框边界并映射回 PDF 点坐标。"""
    ih, iw = page_img_rgb.shape[:2]
    gray = cv2.cvtColor(page_img_rgb, cv2.COLOR_RGB2GRAY)
    blur = cv2.GaussianBlur(gray, (3, 3), 0)
    edges = cv2.Canny(blur, 50, 150)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(closed, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

    sx = page_w / max(1, iw)
    sy = page_h / max(1, ih)
    raw_rects: List[Tuple[float, float, float, float, str]] = []
    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < iw * 0.18 or h < ih * 0.18:
            continue
        peri = cv2.arcLength(cnt, True)
        approx = cv2.approxPolyDP(cnt, 0.03 * peri, True)
        if 4 <= len(approx) <= 8:
            raw_rects.append((x * sx, y * sy, (x + w) * sx, (y + h) * sy, "opencv_raster_rect"))

    return _merge_pdf_rects(raw_rects, page_w, page_h, f"PDF:P{page_no}")


def preferred_ocr_rotation_for_pdf_page(page_rotation: int, corner_name: str = "") -> int:
    """结合 PDF `page.rotation` 元数据与命中的标题栏角落位置推算最可能的首选 CCW 旋正角度。"""
    pr = page_rotation % 360
    if pr == 270:
        return 90
    if pr == 90:
        return 270
    if pr == 180:
        return 180
    if corner_name == "top_left":
        return 180
    return 0


def detect_pdf_title_block_candidates(
    page_img_rgb: np.ndarray,
    page_w: float,
    page_h: float,
    *,
    frame: Optional[FrameBox] = None,
    page_rotation: int = 0,
    max_candidates: int = 2,
) -> List[Dict[str, Any]]:
    """无偏四角开放式正交表格密度检测，自动定位工程图纸真正标题栏裁剪区域 (PDF 点坐标)。

    原理：
    - 提取横向与纵向黑线并剥除跨度 >58% 的外图框长墙，消除“外框把标题栏与零件图粘在一起”的问题；
    - 计算局部格网正交交点（`dilate(hl) & dilate(vl)`）与短表格线段密集度；
    - 同时评估左上/右上/左下/右下 4 个角落（及紧邻边缘），并在胜出角落内收缩出紧密格网外包矩形，
      绝不写死右下角，兼容横向、竖排、倒置与全边栏扫描件。
    """
    ih, iw = page_img_rgb.shape[:2]
    if ih < 20 or iw < 20:
        return []

    sx = page_w / iw
    sy = page_h / ih

    if frame is not None:
        fx1_px = max(0, min(iw - 1, int(frame.x1 / sx)))
        fy1_px = max(0, min(ih - 1, int(frame.y1 / sy)))
        fx2_px = max(fx1_px + 10, min(iw, int(frame.x2 / sx)))
        fy2_px = max(fy1_px + 10, min(ih, int(frame.y2 / sy)))
    else:
        fx1_px, fy1_px, fx2_px, fy2_px = 0, 0, iw, ih

    fw_px = max(20, fx2_px - fx1_px)
    fh_px = max(20, fy2_px - fy1_px)
    roi_gray = cv2.cvtColor(page_img_rgb[fy1_px:fy2_px, fx1_px:fx2_px], cv2.COLOR_RGB2GRAY)

    # 先将大块红章稍微抑制，避免鲜红会签印章框干扰线段检测（但极深红章不影响）
    sub_rgb = page_img_rgb[fy1_px:fy2_px, fx1_px:fx2_px]
    r_ch = sub_rgb[:, :, 0].astype(np.int16)
    g_ch = sub_rgb[:, :, 1].astype(np.int16)
    b_ch = sub_rgb[:, :, 2].astype(np.int16)
    bright_red = ((r_ch - (g_ch + b_ch) // 2) > 30) & (r_ch > 120) & (((r_ch + g_ch + b_ch) // 3) > 95)
    roi_gray = roi_gray.copy()
    roi_gray[bright_red] = 245

    _, bw = cv2.threshold(roi_gray, 198, 255, cv2.THRESH_BINARY_INV)
    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(10, fw_px // 58), 1))
    vk = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(10, fh_px // 58)))
    hl = cv2.morphologyEx(bw, cv2.MORPH_OPEN, hk)
    vl = cv2.morphologyEx(bw, cv2.MORPH_OPEN, vk)

    # 剥除外框长边框线，避免把大框和角落表格粘成一个大连通域
    nh, lbh, sth, _ = cv2.connectedComponentsWithStats(hl)
    for k in range(1, nh):
        if sth[k, cv2.CC_STAT_WIDTH] > fw_px * 0.58:
            hl[lbh == k] = 0
    nv, lbv, stv, _ = cv2.connectedComponentsWithStats(vl)
    for k in range(1, nv):
        if stv[k, cv2.CC_STAT_HEIGHT] > fh_px * 0.58:
            vl[lbv == k] = 0

    inter = cv2.bitwise_and(
        cv2.dilate(hl, np.ones((3, 3), np.uint8)),
        cv2.dilate(vl, np.ones((3, 3), np.uint8)),
    )

    corner_specs = [
        ("bottom_right", 0.50, 0.50, 1.00, 1.00),
        ("bottom_left", 0.00, 0.50, 0.50, 1.00),
        ("top_left", 0.00, 0.00, 0.50, 0.50),
        ("top_right", 0.50, 0.00, 1.00, 0.50),
    ]
    pr = page_rotation % 360
    rot_corner_pref = {270: "bottom_left", 90: "top_right", 180: "top_left", 0: "bottom_right"}.get(pr, "bottom_right")

    raw_cands: List[Dict[str, Any]] = []
    for cname, nx1, ny1, nx2, ny2 in corner_specs:
        cx1 = int(nx1 * fw_px)
        cy1 = int(ny1 * fh_px)
        cx2 = max(cx1 + 4, int(nx2 * fw_px))
        cy2 = max(cy1 + 4, int(ny2 * fh_px))

        sub_inter = inter[cy1:cy2, cx1:cx2]
        sub_h = hl[cy1:cy2, cx1:cx2]
        sub_v = vl[cy1:cy2, cx1:cx2]
        inter_cnt = int(np.count_nonzero(sub_inter))
        line_cnt = int(np.count_nonzero(sub_h) + np.count_nonzero(sub_v))
        if inter_cnt < 12 and line_cnt < 180:
            continue

        # 温和收缩窗口到密集表格簇外接框，剔除多余大片空白以加快 OCR
        table_mask = cv2.dilate(sub_inter, np.ones((max(9, fw_px // 45), max(9, fh_px // 45)), np.uint8))
        pts = cv2.findNonZero(table_mask)
        if pts is not None and len(pts) >= 8:
            tx, ty, tw_box, th_box = cv2.boundingRect(pts)
            # 若紧密格网范围合理，适度外扩 3.5% 防边缘文字裁切
            pad_x = max(12, int(fw_px * 0.035))
            pad_y = max(12, int(fh_px * 0.035))
            lx1 = max(cx1, cx1 + tx - pad_x)
            ly1 = max(cy1, cy1 + ty - pad_y)
            lx2 = min(cx2, cx1 + tx + tw_box + pad_x)
            ly2 = min(cy2, cy1 + ty + th_box + pad_y)
            if (lx2 - lx1) >= fw_px * 0.10 and (ly2 - ly1) >= fh_px * 0.08:
                rx1, ry1, rx2, ry2 = lx1, ly1, lx2, ly2
            else:
                rx1, ry1, rx2, ry2 = cx1, cy1, cx2, cy2
        else:
            rx1, ry1, rx2, ry2 = cx1, cy1, cx2, cy2

        # 映射回 PDF 点坐标
        pdf_roi = [
            round((fx1_px + rx1) * sx, 2),
            round((fy1_px + ry1) * sy, 2),
            round((fx1_px + rx2) * sx, 2),
            round((fy1_px + ry2) * sy, 2),
        ]
        raw_score = inter_cnt * 12.0 + line_cnt
        if cname == rot_corner_pref:
            raw_score *= 1.18
        raw_cands.append(
            {
                "corner": cname,
                "roi": pdf_roi,
                "score": round(raw_score, 2),
                "intersections": inter_cnt,
                "line_pixels": line_cnt,
                "preferred_rotation": preferred_ocr_rotation_for_pdf_page(page_rotation, cname),
            }
        )

    raw_cands.sort(key=lambda d: d["score"], reverse=True)
    if not raw_cands:
        return []

    top_score = raw_cands[0]["score"]
    kept = [raw_cands[0]]
    for c in raw_cands[1:]:
        if len(kept) >= max_candidates:
            break
        if c["score"] >= top_score * 0.65:
            kept.append(c)
    return kept


def render_pdf_page_image(page: pymupdf.Page, dpi: int = 160) -> Image.Image:
    """将 PDF 页面渲染为 PIL RGB 图像。"""
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    return Image.frombytes("RGB", [pix.width, pix.height], pix.samples)


def compute_pdf_norm_boxes(
    page_rect: pymupdf.Rect,
    frame: Optional[FrameBox],
    title_roi: Optional[List[float]],
) -> Tuple[Optional[List[float]], Optional[List[float]]]:
    """将 PDF 页面局部或全页坐标归一化到 [0, 1] 图像叠加空间。"""
    pw = max(1e-3, float(page_rect.width))
    ph = max(1e-3, float(page_rect.height))
    ox = float(page_rect.x0)
    oy = float(page_rect.y0)

    def norm_r(r: List[float]) -> List[float]:
        return [
            round(max(0.0, min(1.0, (r[0] - ox) / pw)), 5),
            round(max(0.0, min(1.0, (r[1] - oy) / ph)), 5),
            round(max(0.0, min(1.0, (r[2] - ox) / pw)), 5),
            round(max(0.0, min(1.0, (r[3] - oy) / ph)), 5),
        ]

    f_norm = norm_r([frame.x1, frame.y1, frame.x2, frame.y2]) if frame else None
    t_norm = norm_r(title_roi) if title_roi else None
    return f_norm, t_norm
