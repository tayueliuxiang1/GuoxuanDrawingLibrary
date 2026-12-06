"""PDF 智能拆分与图号识别引擎（Milestone 3 沙箱版本）。

结合 PyMuPDF (矢量切割与渲染)、pdfplumber (结构化文字抽取)、OpenCV 四角开放正交格网定位与
RapidOCR (红章抑制 + 清晰度评估 + 多方向旋正裁剪识别)：
- 一页一图、一页多图框无损矢量切割
- 多页连续图纸自动识别并合并输出
- 无文本层/旋转/带红章扫描 PDF 快速高精度 OCR（默认仅扫紧凑裁剪标题栏 ROI，支持跨页方向记忆）
- 模糊低质扫描件自动标记 `low_image_quality` 阻断自动确认
- 空白页 / 纯非图纸说明页过滤，边界不确定交人工审核，损坏文件捕获并保留样本
"""

from __future__ import annotations

import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pdfplumber
import pymupdf
from PIL import Image

from core.ai.base import AIProvider
from core.hashing import sha256_file
from modules.drawing_identity import (
    extract_candidate_from_filename,
    extract_candidates_from_text_items,
    extract_title_block_metadata,
    resolve_drawing_identity,
)
from modules.drawing_organizer import inspect_pdf_countersign
from modules.ocr_engine import (
    TITLE_ORIENTATION_KEYWORDS,
    LocalOcrEngine,
    compute_image_quality,
)
from modules.pdf_parser import (
    compute_pdf_norm_boxes,
    detect_pdf_raster_frames,
    detect_pdf_title_block_candidates,
    detect_pdf_vector_frames,
    preferred_ocr_rotation_for_pdf_page,
    render_pdf_page_image,
)
from modules.split_models import FrameBox, SplitDrawingUnit
from modules.void_detector import apply_void_detection_to_unit_fields, detect_pdf_void

CONTINUATION_RE = re.compile(
    r"(?:共\s*\d+\s*页\s*第\s*\d+\s*页|第\s*\d+\s*页\s*/?\s*共\s*\d+\s*页|续\s*前\s*页|续\s*表|\(\s*\d+\s*/\s*\d+\s*\))",
    re.IGNORECASE,
)


def _is_non_drawing_page(
    page: pymupdf.Page,
    page_text: str,
    frames: List[FrameBox],
    has_images: bool,
) -> Optional[str]:
    """识别空白页或明显纯说明/目录非图纸页。"""
    drawings_cnt = len(page.get_drawings())
    stripped = page_text.strip()
    if not stripped and not has_images and drawings_cnt <= 2:
        return "blank_page"

    # 若既无图框又几乎无绘图矢量且无扫描大图，但有大量连续文本且不含图号/图名关键词，过滤为非图纸页
    if not frames and not has_images and drawings_cnt <= 8 and len(stripped) > 40:
        if not any(k in stripped.upper() for k in ("图号", "图名", "DWG", "DRAWING", "比例", "SCALE")):
            return "non_drawing_page"
    return None


class PdfSplitter:
    """结合矢量切割、正交格网角落定位与多方向 OCR 的工程 PDF 智能拆分器。"""

    def __init__(self, ocr_engine: Optional[LocalOcrEngine] = None) -> None:
        self.ocr_engine = ocr_engine or LocalOcrEngine()

    def _plan_one_page(
        self,
        *,
        src: Path,
        page_idx: int,
        fn_cand: Optional[Any],
        page_count: int,
        prefer_rot_hint: Optional[int],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """独立规划单页，线程内自行打开/关闭 PyMuPDF 与 pdfplumber 文档（线程安全）。"""
        plans: List[Dict[str, Any]] = []
        filtered_page: List[Dict[str, Any]] = []
        doc = pymupdf.open(str(src))
        plumber = None
        try:
            page = doc[page_idx]
            page_no = page_idx + 1
            page_rect = page.rect
            # 先走零成本的 PyMuPDF 文本抽取；只有确实抽不到文字时才打开
            # pdfplumber 整本 PDF 做兜底，避免每个 worker 都重复解析整本文件。
            words_blocks = self._extract_vector_text_items(page, None, page_idx)
            if not words_blocks:
                try:
                    plumber = pdfplumber.open(str(src))
                except Exception:
                    plumber = None
                if plumber is not None:
                    words_blocks = self._extract_vector_text_items(page, plumber, page_idx)
            full_text = "\n".join(w["text"] for w in words_blocks)
            has_images = len(page.get_images(full=False)) > 0
            raster_backed = any(
                pymupdf.Rect(it["bbox"]).get_area() > .5 * page_rect.get_area()
                for it in page.get_image_info()
            )
            is_scanned = has_images and (len(full_text.strip()) < 12 or raster_backed)
            vec_frames, uncertain_vec = detect_pdf_vector_frames(page, page_no)
            frames = vec_frames
            uncertain_boundary = uncertain_vec
            page_img: Optional[Image.Image] = None
            page_arr: Optional[np.ndarray] = None
            # 仅扫描件（或找不到图框）才需要整页栅格化；普通矢量页即使嵌了
            # 小图片也不再无条件渲染 150 DPI，标题栏 OCR 会按需渲染局部。
            if is_scanned or not frames:
                if is_scanned or has_images:
                    page_img = render_pdf_page_image(page, dpi=150)
                    page_arr = np.array(page_img)
            if not frames and page_arr is not None:
                ras_frames, uncertain_ras = detect_pdf_raster_frames(
                    page_arr, float(page_rect.width), float(page_rect.height), page_no
                )
                if ras_frames:
                    frames = ras_frames
                uncertain_boundary = uncertain_boundary or uncertain_ras
            if page_arr is not None and float(np.std(page_arr)) < 2.0 and not full_text.strip():
                filtered_page.append({"source_file": str(src), "location": f"PDF:P{page_no}", "reason": "blank_page"})
                return plans, filtered_page
            non_drawing_reason = _is_non_drawing_page(page, full_text, frames, has_images)
            if non_drawing_reason:
                filtered_page.append({"source_file": str(src), "location": f"PDF:P{page_no}", "reason": non_drawing_reason})
                return plans, filtered_page

            if uncertain_boundary and len(frames) > 1:
                frames_to_emit: List[Optional[FrameBox]] = [None]
                force_uncertain = True
            elif len(frames) >= 2:
                frames_to_emit, force_uncertain = list(frames), False
            elif len(frames) == 1:
                frames_to_emit, force_uncertain = [frames[0]], False
            else:
                frames_to_emit, force_uncertain = [None], False
            is_single_page_unit = len(frames_to_emit) == 1
            local_rot_hint = prefer_rot_hint
            for f_idx, frame in enumerate(frames_to_emit, start=1):
                roi = (
                    list(frame.title_block_roi)
                    if (frame is not None and frame.title_block_roi)
                    else [float(page_rect.width) * .55, float(page_rect.height) * .70,
                          float(page_rect.width), float(page_rect.height)]
                )
                scoped_items: List[Dict[str, Any]] = []
                scoped_strings: List[str] = []
                for w in words_blocks:
                    bx = w.get("bbox")
                    if frame is not None and bx is not None:
                        cx, cy = (bx[0] + bx[2]) / 2.0, (bx[1] + bx[3]) / 2.0
                        if not (frame.x1 - 5 <= cx <= frame.x2 + 5 and frame.y1 - 5 <= cy <= frame.y2 + 5):
                            continue
                    in_roi = False
                    if bx is not None:
                        cx, cy = (bx[0] + bx[2]) / 2.0, (bx[1] + bx[3]) / 2.0
                        in_roi = (roi[0] - 5) <= cx <= (roi[2] + 5) and (roi[1] - 5) <= cy <= (roi[3] + 5)
                    scoped_items.append({
                        "text": w["text"],
                        "source_type": "title_block" if in_roi else "pdf_text",
                        "bbox": bx, "in_title_block": in_roi,
                    })
                    scoped_strings.append(w["text"])
                ocr_meta: Dict[str, Any] = {}
                need_ocr = is_scanned or (
                    (has_images or is_scanned)
                    and not extract_candidates_from_text_items(scoped_items, default_source_type="pdf_text")
                )
                if need_ocr:
                    tb_cands: List[Dict[str, Any]] = []
                    if page_arr is not None:
                        tb_cands = detect_pdf_title_block_candidates(
                            page_arr, float(page_rect.width), float(page_rect.height),
                            frame=frame, page_rotation=page.rotation, max_candidates=2,
                        )
                        if tb_cands:
                            roi = list(tb_cands[0]["roi"])
                            if frame is not None:
                                frame.title_block_roi = list(roi)
                    ocr_items, ocr_strings, ocr_meta = self._ocr_region(
                        page, frame, roi, tb_cands=tb_cands, prefer_rot_hint=local_rot_hint,
                    )
                    scoped_items.extend(ocr_items)
                    scoped_strings.extend(ocr_strings)
                    if ocr_meta.get("chosen_roi"):
                        roi = list(ocr_meta["chosen_roi"])
                        if frame is not None:
                            frame.title_block_roi = list(roi)
                    if ocr_meta.get("doc_rot_hint") is not None:
                        local_rot_hint = int(ocr_meta["doc_rot_hint"])
                cands = extract_candidates_from_text_items(scoped_items, default_source_type="pdf_text")
                if fn_cand is not None and page_count == 1 and len(frames_to_emit) == 1:
                    cands.append(fn_cand)
                plans.append({
                    "page_idx": page_idx, "page_no": page_no,
                    "page_rotation": int(page.rotation % 360),
                    "frame_idx": f_idx, "total_frames_on_page": len(frames_to_emit),
                    "frame": frame, "roi": roi, "candidates": cands,
                    "items": scoped_items, "strings": scoped_strings,
                    "has_continuation": bool(CONTINUATION_RE.search("\n".join(scoped_strings))),
                    "is_scanned": is_scanned, "is_frameless": frame is None,
                    "uncertain_boundary": force_uncertain,
                    "can_merge_multipage": is_single_page_unit and not force_uncertain,
                    "cached_page_img": page_img if (is_single_page_unit and len(frames_to_emit) == 1) else None,
                    "ocr_meta": ocr_meta,
                    "prefer_rot_hint_used": prefer_rot_hint,
                })
        finally:
            if plumber is not None:
                try:
                    plumber.close()
                except Exception:
                    pass
            doc.close()
        return plans, filtered_page

    def split_file(
        self,
        src_path: str | Path,
        staging_dir: str | Path,
        *,
        ai_provider: Optional[AIProvider] = None,
        task_id: Optional[str] = None,
        progress_cb: Optional[Any] = None,
    ) -> Tuple[List[SplitDrawingUnit], List[Dict[str, Any]]]:
        src = Path(src_path).resolve()

        def report(pct: int, text: str) -> None:
            # 进度回调只做展示，不能影响拆分结果。
            if progress_cb is None:
                return
            try:
                progress_cb(int(pct), str(text))
            except Exception:
                pass

        out_root = Path(staging_dir)
        raw_out_dir = out_root / "raw_units"
        thumb_dir = out_root / "thumbnails"
        raw_out_dir.mkdir(parents=True, exist_ok=True)
        thumb_dir.mkdir(parents=True, exist_ok=True)

        source_sha = sha256_file(src)
        filtered: List[Dict[str, Any]] = []

        try:
            src_doc = pymupdf.open(str(src))
            if src_doc.page_count == 0:
                raise ValueError("PDF 页面数为 0")
        except Exception as exc:
            return [
                SplitDrawingUnit(
                    unit_id=f"u_{uuid.uuid4().hex[:10]}",
                    original_filename=src.name,
                    source_file=str(src),
                    source_sha256=source_sha,
                    split_location="FILE_OPEN",
                    file_format="pdf",
                    anomaly_flags=["corrupted_file"],
                    review_status="pending_review",
                    integrity_ok=False,
                    error_message=f"PDF 文件解析损坏: {type(exc).__name__}: {exc}",
                )
            ], filtered

        # pdfplumber 只在单页 PyMuPDF 提取不到文本时按需打开；
        # 旧实现在这里再开一次整本 PDF，却没有传给任何 worker，纯属重复解析。
        fn_cand = extract_candidate_from_filename(src)
        page_plans: List[Dict[str, Any]] = []

        try:
            page_count = int(src_doc.page_count)
            max_workers = min(3, max(1, (os.cpu_count() or 2) // 2))

            def _hint_of(plans_for_page: List[Dict[str, Any]]) -> Optional[int]:
                for p in plans_for_page:
                    hint = (p.get("ocr_meta") or {}).get("doc_rot_hint")
                    if hint is not None:
                        return int(hint)
                return None

            # 首页串行规划以确定跨页方向记忆的初始值；其余页在受控线程池中规划，
            # 每个 worker 自行打开/关闭 PyMuPDF 与 pdfplumber 句柄，绝不跨线程共享文档。
            first_plans, first_filtered = self._plan_one_page(
                src=src,
                page_idx=0,
                fn_cand=fn_cand,
                page_count=page_count,
                prefer_rot_hint=None,
            )
            effective_hint = _hint_of(first_plans)
            page_plans.extend(first_plans)
            filtered.extend(first_filtered)
            report(60 // max(1, page_count), f"PDF 第 1/{page_count} 页识别完成")

            pending_idx = list(range(1, page_count))
            results: Dict[int, Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]] = {}
            if pending_idx:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    future_map = {
                        pool.submit(
                            self._plan_one_page,
                            src=src,
                            page_idx=i,
                            fn_cand=fn_cand,
                            page_count=page_count,
                            prefer_rot_hint=effective_hint,
                        ): i
                        for i in pending_idx
                    }
                    for future, page_idx in future_map.items():
                        results[page_idx] = future.result()

            # 严格按原始页码升序合并；若某页产出新的方向提示，则串行重跑其后续页，
            # 完整复刻逐页串行处理的方向记忆语义，避免并发带来识别口径漂移。
            for i in pending_idx:
                plans_i, filtered_i = results[i]
                used_hint = plans_i[0].get("prefer_rot_hint_used") if plans_i else None
                if effective_hint is not None and (
                    used_hint is None or int(used_hint) != int(effective_hint)
                ):
                    plans_i, filtered_i = self._plan_one_page(
                        src=src,
                        page_idx=i,
                        fn_cand=fn_cand,
                        page_count=page_count,
                        prefer_rot_hint=effective_hint,
                    )
                new_hint = _hint_of(plans_i)
                if new_hint is not None:
                    effective_hint = new_hint
                page_plans.extend(plans_i)
                filtered.extend(filtered_i)
                report(60 * (i + 1) // max(1, page_count),
                       f"PDF 第 {i + 1}/{page_count} 页识别完成")

            report(60, f"PDF 第 {page_count}/{page_count} 页识别完成，正在归并图纸")
            # 4. 多页连续图纸智能归并
            grouped_plans = self._group_multipage_plans(page_plans)

            # 5. 生成最终矢量/合并 PDF 文件与缩略图
            units: List[SplitDrawingUnit] = []
            for out_idx, grp in enumerate(grouped_plans, start=1):
                report(65 + 35 * out_idx // max(1, len(grouped_plans)),
                       f"正在导出第 {out_idx}/{len(grouped_plans)} 张图纸")
                unit = self._materialize_group(
                    src_doc=src_doc,
                    src=src,
                    source_sha=source_sha,
                    grp=grp,
                    raw_out_dir=raw_out_dir,
                    thumb_dir=thumb_dir,
                    ai_provider=ai_provider,
                    task_id=task_id,
                )
                units.append(unit)
            return units, filtered
        finally:
            src_doc.close()

    def _extract_vector_text_items(
        self, page: pymupdf.Page, plumber_doc, page_idx: int
    ) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        # 使用 PyMuPDF dict 按精确 line/span 包围盒抽取，避免横向对齐的左右图框文字被 block 合并
        text_dict = page.get_text("dict")
        for blk in text_dict.get("blocks", []):
            if blk.get("type") != 0:
                continue
            for line in blk.get("lines", []):
                spans = [s for s in line.get("spans", []) if str(s.get("text", "")).strip()]
                if not spans:
                    continue
                segments: List[Dict[str, Any]] = []
                for sp in spans:
                    txt = str(sp.get("text", "")).strip()
                    bx = [float(v) for v in sp.get("bbox", line.get("bbox", [0, 0, 0, 0]))]
                    size = float(sp.get("size", 10.0) or 10.0)
                    if not segments:
                        segments.append({"text": txt, "bbox": bx, "size": size})
                        continue
                    prev = segments[-1]
                    pb = prev["bbox"]
                    gap = max(0.0, bx[0] - pb[2], pb[0] - bx[2], bx[1] - pb[3], pb[1] - bx[3])
                    split_thresh = max(35.0, max(size, prev["size"]) * 2.5)
                    if gap <= split_thresh:
                        joiner = "" if gap <= max(1.0, size * 0.12) else " "
                        prev["text"] = f"{prev['text']}{joiner}{txt}".strip()
                        prev["bbox"] = [
                            min(pb[0], bx[0]),
                            min(pb[1], bx[1]),
                            max(pb[2], bx[2]),
                            max(pb[3], bx[3]),
                        ]
                        prev["size"] = max(prev["size"], size)
                    else:
                        segments.append({"text": txt, "bbox": bx, "size": size})

                for seg in segments:
                    clean = seg["text"].strip()
                    if clean:
                        items.append({"text": clean, "bbox": seg["bbox"]})

        if not items and plumber_doc is not None:
            try:
                p_page = plumber_doc.pages[page_idx]
                for w in p_page.extract_words():
                    items.append(
                        {
                            "text": w["text"],
                            "bbox": [float(w["x0"]), float(w["top"]), float(w["x1"]), float(w["bottom"])],
                        }
                    )
            except Exception:
                pass
        return items

    def _ocr_region(
        self,
        page: pymupdf.Page,
        frame: Optional[FrameBox],
        roi: List[float],
        *,
        tb_cands: Optional[List[Dict[str, Any]]] = None,
        prefer_rot_hint: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any]]:
        dpi = 260
        scale = 72.0 / dpi

        probe_list = (
            list(tb_cands[:2])
            if tb_cands
            else [
                {
                    "corner": "default_roi",
                    "roi": list(roi),
                    "score": 0.0,
                    "intersections": 0,
                    "preferred_rotation": preferred_ocr_rotation_for_pdf_page(page.rotation),
                }
            ]
        )

        all_items: List[Dict[str, Any]] = []
        all_strings: List[str] = []
        ocr_regions_log: List[Dict[str, Any]] = []
        best_roi = list(roi)
        best_quality: Optional[Dict[str, Any]] = None
        best_grid_cand: Optional[Dict[str, Any]] = None
        best_tb_meta: Dict[str, Any] = {}
        best_kw_hits = 0
        best_cand_score = -1.0
        doc_rot_hint_out: Optional[int] = None
        found_full_code = False
        any_low_quality = False

        for cand in probe_list:
            cand_roi = list(cand["roi"])
            clip_rect = pymupdf.Rect(cand_roi[0], cand_roi[1], cand_roi[2], cand_roi[3]) & page.rect
            if clip_rect.width <= 20 or clip_rect.height <= 20:
                continue

            pix = page.get_pixmap(dpi=dpi, clip=clip_rect, alpha=False)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)

            pref_rot = (
                int(prefer_rot_hint % 360)
                if prefer_rot_hint is not None
                else int(cand.get("preferred_rotation", preferred_ocr_rotation_for_pdf_page(page.rotation, cand.get("corner", ""))))
            )
            ocr_lines, meta = self.ocr_engine.recognize_crop_multiorientation(
                img,
                prefer_rotation=pref_rot,
                early_exit=True,
                suppress_red=True,
                enhance_contrast=True,
            )

            quality = dict(meta["image_quality"])
            chosen_rot = int(meta["chosen_rotation"])
            stats = dict(meta["orientation_stats"])
            cand_strings = [ln.text for ln in ocr_lines if ln.text.strip()]
            tb_meta = extract_title_block_metadata(cand_strings)

            kw_hits = int(stats.get("kw_hits", 0) or 0)
            ocr_grid_verified = bool(tb_cands) and (not quality["is_low_quality"]) and (
                kw_hits >= 1
                or bool(tb_meta.get("extracted_title"))
                or bool(tb_meta.get("extracted_material"))
                or any(kw in s for s in cand_strings for kw in TITLE_ORIENTATION_KEYWORDS)
            )
            if quality["is_low_quality"]:
                any_low_quality = True

            cand_items: List[Dict[str, Any]] = []
            for ln in ocr_lines:
                bx = [
                    clip_rect.x0 + ln.bbox[0] * scale,
                    clip_rect.y0 + ln.bbox[1] * scale,
                    clip_rect.x0 + ln.bbox[2] * scale,
                    clip_rect.y0 + ln.bbox[3] * scale,
                ]
                cand_items.append(
                    {
                        "text": ln.text,
                        "source_type": "ocr",
                        "bbox": bx,
                        "in_title_block": True,
                        "ocr_conf": ln.confidence,
                        "ocr_grid_verified": ocr_grid_verified,
                        "low_image_quality": quality["is_low_quality"],
                        "ocr_rotation": chosen_rot,
                        "ocr_grid_score": cand.get("score", 0.0),
                    }
                )

            cands_found = extract_candidates_from_text_items(cand_items, default_source_type="ocr")
            has_full = any(
                c.code_level == "full_drawing_no" and c.confidence >= 0.78 for c in cands_found
            )
            probe_rank = (1000.0 if has_full else 0.0) + max((c.confidence for c in cands_found), default=0.0) * 100.0 + stats.get("score", 0.0)

            ocr_regions_log.append(
                {
                    "corner": cand.get("corner", "default_roi"),
                    "roi": [round(float(v), 2) for v in cand_roi],
                    "grid_score": cand.get("score", 0.0),
                    "intersections": cand.get("intersections", 0),
                    "chosen_rotation": chosen_rot,
                    "rotations_tried": meta.get("rotations_tried", []),
                    "orientation_stats": stats,
                    "stamp_detected": bool(meta.get("stamp_info", {}).get("stamp_detected", False)),
                    "red_area_ratio": meta.get("stamp_info", {}).get("red_area_ratio", 0.0),
                    "image_quality": quality,
                    "ocr_grid_verified": ocr_grid_verified,
                    "lines_count": len(ocr_lines),
                    "angle_classifier_disabled": bool(meta.get('angle_classifier_disabled')),
                    "company_bboxes": [item['bbox'] for item in cand_items
                        if float(item.get('ocr_conf',0))>=.90
                        and any(word in item['text'] for word in ('国轩','象铝'))],
                }
            )

            all_items.extend(cand_items)
            all_strings.extend(cand_strings)

            if probe_rank > best_cand_score or best_quality is None:
                best_cand_score = probe_rank
                best_roi = cand_roi
                best_quality = quality
                best_grid_cand = cand
                best_tb_meta = tb_meta
                best_kw_hits = kw_hits

            if has_full:
                found_full_code = True
                if float(stats.get("avg_conf", 0.0)) >= 0.90:
                    doc_rot_hint_out = chosen_rot
                break

        # 仅当标题栏裁剪未找出结构化图号且图像本身非严重模糊退审时，退回整框/整页兜底
        if not found_full_code and not any_low_quality:
            if not extract_candidates_from_text_items(all_items, default_source_type="ocr"):
                full_clip = (
                    pymupdf.Rect(frame.x1, frame.y1, frame.x2, frame.y2) & page.rect
                    if frame is not None
                    else page.rect
                )
                pix = page.get_pixmap(dpi=180, clip=full_clip, alpha=False)
                img_fb = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                fb_quality = compute_image_quality(img_fb)
                if best_quality is None:
                    best_quality = fb_quality
                s2 = 72.0 / 180.0
                for line in self.ocr_engine.recognize_image(img_fb):
                    bx = [
                        full_clip.x0 + line.bbox[0] * s2,
                        full_clip.y0 + line.bbox[1] * s2,
                        full_clip.x0 + line.bbox[2] * s2,
                        full_clip.y0 + line.bbox[3] * s2,
                    ]
                    all_items.append(
                        {
                            "text": line.text,
                            "source_type": "ocr",
                            "bbox": bx,
                            "in_title_block": False,
                            "ocr_conf": line.confidence,
                            "ocr_grid_verified": False,
                            "low_image_quality": fb_quality["is_low_quality"],
                            "ocr_rotation": 0,
                        }
                    )
                    all_strings.append(line.text)

        pdf_grid_summary: Optional[Dict[str, Any]] = None
        if best_grid_cand and int(best_grid_cand.get("intersections", 0) or 0) >= 12:
            pdf_grid_summary = {
                "grid_found": True,
                "corner": best_grid_cand.get("corner", ""),
                "grid_bbox": best_roi,
                "intersections": int(best_grid_cand.get("intersections", 0)),
                "estimated_cells": max(4, min(24, int(best_grid_cand.get("intersections", 0)) // 4)),
                "has_code_label": best_kw_hits >= 1 or found_full_code,
                "has_material_label": bool(best_tb_meta.get("extracted_material")),
                "has_title_or_part": bool(best_tb_meta.get("extracted_title")),
                "grid_source": "pdf_orthogonal_morphology",
            }

        return all_items, all_strings, {
            "chosen_roi": best_roi,
            "image_quality": best_quality,
            "ocr_regions": ocr_regions_log,
            "ocr_raw_texts": list(all_strings),
            # S1 页面级结构化 OCR 证据：S2 独立审校可直接复用，避免同页重复推理。
            "ocr_items": list(all_items),
            "pdf_grid": pdf_grid_summary,
            "doc_rot_hint": doc_rot_hint_out,
        }

    def _group_multipage_plans(self, plans: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
        """判断相邻页面是否属于同一张多页连续图纸（同主图号或明确续页标识）。"""
        groups: List[List[Dict[str, Any]]] = []
        for plan in plans:
            if not groups:
                groups.append([plan])
                continue
            prev_group = groups[-1]
            prev = prev_group[-1]
            # 只有连续单框整页才参与跨页合并
            if (
                prev["can_merge_multipage"]
                and plan["can_merge_multipage"]
                and plan["page_idx"] == prev["page_idx"] + 1
            ):
                prev_nos = {c.normalized_value for c in prev["candidates"] if c.source_type != "filename"}
                curr_nos = {c.normalized_value for c in plan["candidates"] if c.source_type != "filename"}
                shared_no = bool(prev_nos & curr_nos)
                # 如果连续页都带分页标记且同号，或本页含“续前页/续表”且无新主图号，则合并
                if (shared_no and (prev["has_continuation"] or plan["has_continuation"])) or (
                    plan["has_continuation"] and not curr_nos and prev_nos
                ):
                    prev_group.append(plan)
                    continue
            groups.append([plan])
        return groups

    def _materialize_group(
        self,
        *,
        src_doc: pymupdf.Document,
        src: Path,
        source_sha: str,
        grp: List[Dict[str, Any]],
        raw_out_dir: Path,
        thumb_dir: Path,
        ai_provider: Optional[AIProvider],
        task_id: Optional[str],
    ) -> SplitDrawingUnit:
        unit_id = f"u_{uuid.uuid4().hex[:10]}"
        out_pdf = raw_out_dir / f"{unit_id}.pdf"
        thumb_png = thumb_dir / f"{unit_id}.png"

        first = grp[0]
        last = grp[-1]
        is_multipage = len(grp) > 1
        frame: Optional[FrameBox] = first["frame"]
        roi: Optional[List[float]] = first["roi"]

        out_doc = pymupdf.open()
        is_clipped_multiframe = not is_multipage and first["total_frames_on_page"] >= 2 and frame is not None
        try:
            if is_clipped_multiframe:
                # 一页多图框：使用 clip 无损矢量裁剪输出独立单图 PDF
                clip = pymupdf.Rect(frame.x1, frame.y1, frame.x2, frame.y2)
                new_p = out_doc.new_page(width=clip.width, height=clip.height)
                new_p.show_pdf_page(new_p.rect, src_doc, first["page_idx"], clip=clip)
                split_loc = f"PDF:P{first['page_no']}#Frame{first['frame_idx']}"
                shifted_frame = FrameBox(
                    x1=0.0,
                    y1=0.0,
                    x2=float(clip.width),
                    y2=float(clip.height),
                    source_space=split_loc,
                    detection_method=frame.detection_method,
                    title_block_roi=[
                        roi[0] - clip.x0,
                        roi[1] - clip.y0,
                        roi[2] - clip.x0,
                        roi[3] - clip.y0,
                    ]
                    if roi
                    else None,
                )
                frame_for_norm = shifted_frame
                roi_for_norm = shifted_frame.title_block_roi
            else:
                for item in grp:
                    out_doc.insert_pdf(src_doc, from_page=item["page_idx"], to_page=item["page_idx"])
                if is_multipage:
                    split_loc = f"PDF:P{first['page_no']}-P{last['page_no']}"
                else:
                    split_loc = f"PDF:P{first['page_no']}"
                frame_for_norm = frame
                roi_for_norm = roi

            out_doc.save(str(out_pdf))
        finally:
            out_doc.close()

        # 完整性校验：重读输出 PDF 验证页数、保存缩略图，并在同一次打开周期内完成作废标识检测
        integrity_ok = True
        err_msg = ""
        preview_size = None
        f_norm, t_norm = None, None
        # 方向校正后 pdf_section 必须拿到显示坐标系里的标题栏 ROI；
        # 未校正或校正失败时仍使用拆分前的 roi_for_norm。
        display_frame = frame_for_norm
        display_roi = roi_for_norm
        void_matches: List[Dict[str, Any]] = []
        any_stamp_void = False
        any_non_void_red_stamp = False
        try:
            verify_doc = pymupdf.open(str(out_pdf))
            if verify_doc.page_count == 0:
                raise ValueError("拆分后 PDF 页数为 0")
            p0 = verify_doc[0]
            cached_img: Optional[Image.Image] = None if is_clipped_multiframe else first.get("cached_page_img")
            img = cached_img if cached_img is not None else render_pdf_page_image(p0, dpi=150)
            img.save(thumb_png, "PNG")
            preview_size = [img.width, img.height]
            f_norm, t_norm = compute_pdf_norm_boxes(p0.rect, frame_for_norm, roi_for_norm)

            clip_shift_x = float(frame.x1) if is_clipped_multiframe and frame is not None else 0.0
            clip_shift_y = float(frame.y1) if is_clipped_multiframe and frame is not None else 0.0
            for pi, vpage in enumerate(verify_doc):
                g_pi = grp[min(pi, len(grp) - 1)]
                if pi == 0:
                    p_img = img
                    p_frame = frame_for_norm
                    p_roi = roi_for_norm
                else:
                    c_pi: Optional[Image.Image] = g_pi.get("cached_page_img")
                    p_img = c_pi if c_pi is not None else render_pdf_page_image(vpage, dpi=150)
                    pf = g_pi.get("frame")
                    p_frame = pf
                    p_roi = g_pi.get("roi")

                p_arr = np.array(p_img.convert("RGB"))
                vpage_items = self._extract_vector_text_items(vpage, None, 0)
                p_ocr_items: List[Dict[str, Any]] = []
                for it in g_pi.get("items") or []:
                    if it.get("source_type") != "ocr":
                        continue
                    it_copy = dict(it)
                    bx = it_copy.get("bbox")
                    if is_clipped_multiframe and bx and len(bx) == 4:
                        it_copy["bbox"] = [
                            float(bx[0]) - clip_shift_x,
                            float(bx[1]) - clip_shift_y,
                            float(bx[2]) - clip_shift_x,
                            float(bx[3]) - clip_shift_y,
                        ]
                    p_ocr_items.append(it_copy)

                pf_box = (
                    (float(p_frame.x1), float(p_frame.y1), float(p_frame.x2), float(p_frame.y2))
                    if p_frame is not None
                    else None
                )
                pv_res = detect_pdf_void(
                    page=vpage,
                    page_img_rgb=p_arr,
                    vector_text_items=vpage_items,
                    ocr_items=p_ocr_items,
                    frame_bbox=pf_box,
                    title_block_roi=p_roi,
                    is_scanned=bool(g_pi.get("is_scanned", False)),
                    ocr_engine=self.ocr_engine,
                )
                if pv_res.get("void_stamp_detected"):
                    any_stamp_void = True
                if pv_res.get("has_non_void_red_stamp"):
                    any_non_void_red_stamp = True
                for m in pv_res.get("matches") or []:
                    m_copy = dict(m)
                    m_copy["page_no"] = g_pi.get("page_no", pi + 1)
                    void_matches.append(m_copy)

            verify_doc.close()
        except Exception as exc:
            integrity_ok = False
            err_msg = f"输出 PDF 校验失败: {exc}"

        output_orientation=[]
        if integrity_ok:
            try:
                from modules.pdf_orientation import normalize_output
                output_orientation=normalize_output(out_pdf,grp,clipped=is_clipped_multiframe)
                # PDF 实际方向确定后重建预览，不复用原方向的缓存。
                with pymupdf.open(out_pdf) as normalized:
                    page=normalized[0]
                    img=render_pdf_page_image(page,dpi=150);img.save(thumb_png,'PNG')
                    preview_size=[img.width,img.height]
                    transform=page.rotation_matrix
                    if first.get('is_scanned'):
                        new_rotation=page.rotation
                        page.set_rotation(output_orientation[0]['original_rotation'])
                        old_derotation=page.derotation_matrix
                        page.set_rotation(new_rotation)
                        transform=old_derotation*page.rotation_matrix
                    if frame_for_norm:
                        r=pymupdf.Rect(frame_for_norm.x1,frame_for_norm.y1,frame_for_norm.x2,frame_for_norm.y2)*transform
                        display_frame=FrameBox(r.x0,r.y0,r.x1,r.y1,source_space=frame_for_norm.source_space,
                                               detection_method=frame_for_norm.detection_method)
                    display_roi=list(pymupdf.Rect(roi_for_norm)*transform) if roi_for_norm else None
                    f_norm,t_norm=compute_pdf_norm_boxes(page.rect,display_frame,display_roi)
            except Exception as exc:
                integrity_ok=False;err_msg=f'导出 PDF 方向校正失败: {exc}'

        all_cands = []
        all_strings = []
        all_items = []
        all_ocr_regions = []
        all_ocr_raw_texts = []
        chosen_quality = None
        chosen_pdf_grid = None
        for g in grp:
            all_cands.extend(g["candidates"])
            all_strings.extend(g["strings"])
            for item in g.get("items", []):
                item_copy = dict(item)
                item_copy.setdefault("page_no", g.get("page_no"))
                all_items.append(item_copy)
            om = g.get("ocr_meta") or {}
            all_ocr_regions.extend(om.get("ocr_regions") or [])
            all_ocr_raw_texts.extend(om.get("ocr_raw_texts") or [])
            if chosen_quality is None and om.get("image_quality"):
                chosen_quality = om["image_quality"]
            if chosen_pdf_grid is None and om.get("pdf_grid"):
                chosen_pdf_grid = om["pdf_grid"]

        is_frameless = any(g["is_frameless"] for g in grp)
        uncertain_boundary = any(g["uncertain_boundary"] for g in grp)

        decision = resolve_drawing_identity(
            all_cands,
            all_texts=all_strings,
            text_items=all_items if all_items else None,
            is_frameless=is_frameless,
            title_block_grid=chosen_pdf_grid,
            frameless_cluster_gap_ok=True,
            image_quality=chosen_quality,
            ocr_regions=all_ocr_regions,
            ai_provider=ai_provider,
            task_id=task_id,
        )

        flags = list(decision.anomaly_flags)
        if uncertain_boundary and "uncertain_split_boundary" not in flags:
            flags.append("uncertain_split_boundary")

        review_status = decision.review_status
        confirmed_no = decision.confirmed_drawing_no
        if uncertain_boundary:
            review_status = "pending_review"
            confirmed_no = ""

        evidence = dict(decision.evidence)
        evidence.update(
            {
                "pages": [g["page_no"] for g in grp],
                "page_rotation": first.get("page_rotation", 0),
                "is_multipage": is_multipage,
                "is_scanned": any(g["is_scanned"] for g in grp),
                "uncertain_boundary": uncertain_boundary,
                "ocr_raw_texts": all_ocr_raw_texts,
                "ocr_regions": all_ocr_regions,
                # S1 页面级 OCR 证据（含 text/confidence/bbox），S2 复用避免重复推理。
                "s1_ocr_items": all_items,
                "image_quality": chosen_quality,
                "output_orientation": output_orientation,
            }
        )
        if integrity_ok:
            from modules.section_preview import pdf_section
            evidence['section_preview'],evidence['profile_dimensions']=pdf_section(
                out_pdf,thumb_png.with_name(thumb_png.stem+'_section.png'),
                title_roi=display_roi,title_roi_space='display',ocr_engine=self.ocr_engine)
        is_countersigned, countersign_source = inspect_pdf_countersign(
            out_pdf if integrity_ok else None,
            thumbnail_path=thumb_png if thumb_png.is_file() else None,
            evidence=evidence,
        )

        # 构建跨页归并后的作废识别结果
        void_reasons: List[str] = []
        void_keywords: List[str] = []
        for m in void_matches:
            r = str(m.get("reason") or "").strip()
            if r and r not in void_reasons:
                void_reasons.append(r)
            kw = str(m.get("keyword") or "").strip()
            if kw and kw not in void_keywords:
                void_keywords.append(kw)
        void_stamp_exclusive = bool(any_stamp_void and not any_non_void_red_stamp)
        if void_stamp_exclusive and is_countersigned and countersign_source not in (
            "auto_pdf_signature_widget",
            "auto_explicit_stamp_text",
        ):
            is_countersigned = False
            countersign_source = "suppressed_by_void_stamp"

        evidence["is_countersigned"] = is_countersigned
        evidence["countersign_source"] = countersign_source

        pdf_void_res: Dict[str, Any] = {
            "detected": len(void_matches) > 0,
            "reasons": void_reasons,
            "keywords": void_keywords,
            "matches": void_matches,
            "void_stamp_detected": any_stamp_void,
            "has_non_void_red_stamp": any_non_void_red_stamp,
            "void_stamp_exclusive": void_stamp_exclusive,
            "source": "auto" if void_matches else "none",
        }
        flags, review_status, confirmed_no, eff_is_void, void_status, void_evidence = (
            apply_void_detection_to_unit_fields(
                decision=decision,
                void_res=pdf_void_res,
                evidence=evidence,
                base_flags=flags,
                base_review_status=review_status,
                base_confirmed_no=confirmed_no,
                default_source="pdf_text_or_ocr",
            )
        )
        if output_orientation and not all(item['verified'] for item in output_orientation):
            if 'orientation_uncertain' not in flags:flags.append('orientation_uncertain')
            if review_status=='auto_confirmed':
                review_status='pending_review';confirmed_no=''

        if thumb_png.is_file():
            evidence['preview_sha256']=sha256_file(thumb_png)

        return SplitDrawingUnit(
            unit_id=unit_id,
            original_filename=src.name,
            source_file=str(src),
            source_sha256=source_sha,
            split_location=split_loc,
            file_format="pdf",
            output_file_path=str(out_pdf),
            output_sha256=sha256_file(out_pdf),
            thumbnail_path=str(thumb_png) if thumb_png.is_file() else "",
            drawing_title=decision.evidence.get("extracted_title", ""),
            frame_bbox=frame,
            title_block_bbox=roi,
            preview_size=preview_size,
            frame_norm_bbox=f_norm,
            title_norm_bbox=t_norm,
            candidates=decision.candidates,
            recognition_evidence=evidence,
            confidence=decision.confidence,
            recognition_method=decision.method,
            confirmed_drawing_no=confirmed_no,
            is_void=eff_is_void,
            void_status=void_status,
            void_evidence=void_evidence,
            is_frameless=is_frameless,
            anomaly_flags=flags,
            review_status=review_status,
            integrity_ok=integrity_ok,
            error_message=err_msg,
        )
