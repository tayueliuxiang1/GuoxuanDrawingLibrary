"""DXF 智能拆分与图号识别引擎（Milestone 2 沙箱版本）。

Milestone 2 增强：
- 接入二维矢量线段提取（含嵌套块展开）与 2D 标题栏格网重建（彻底摆脱句柄顺序依赖）。
- 补齐 DXF `detect_frameless_clusters` 与簇间最小空白间距判定，对齐 DWG 无框拆分能力。
- 优化 PaperSpace vs ModelSpace 共存与视口过滤（识别纯注释 PaperSpace 布局，不误跳 ModelSpace）。
"""

from __future__ import annotations

import logging
import shutil
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import ezdxf

from core.ai.base import AIProvider
from core.hashing import sha256_file
from modules.cad_parser import (
    ATTRIBUTE_SHEET_METHOD,
    ExtractedCadText,
    compute_cluster_min_gap,
    detect_frames_in_layout,
    detect_model_sheet_regions,
    extract_texts_from_layout,
    extract_vector_segments,
    filter_non_drawing_frames,
    render_dxf_preview,
    safe_entity_bbox,
)
from modules.drawing_identity import (
    LABEL_PATTERNS,
    extract_candidate_from_filename,
    extract_candidates_from_text_items,
    ocr_fallback_title_block,
    resolve_drawing_identity,
)
from modules.spatial_index import reconstruct_title_block_grid
from modules.split_models import FrameBox, SplitDrawingUnit
from modules.void_detector import apply_void_detection_to_unit_fields, detect_cad_void


def _point_in_bbox(x: float, y: float, box: Tuple[float, float, float, float], tol: float = 2.0) -> bool:
    return (box[0] - tol) <= x <= (box[2] + tol) and (box[1] - tol) <= y <= (box[3] + tol)


logger = logging.getLogger("guoxuan")


def _filter_non_drawing_frames(frames, texts, title_block_hints=None):
    """物理出图前的轻量级语义过滤（BOM 明细表 / 局部详图），复用 cad_parser 共享实现，不新增外部依赖。"""
    return filter_non_drawing_frames(frames, texts, title_block_hints)


def _apply_uncertain_review_downgrade(flags: List[str], review_status: str, confirmed_no: str) -> Tuple[str, str]:
    """uncertain_overlap / nested_subframes_uncertain 单元强制标黄转人工核对，禁止自动确认入库。"""
    if ("uncertain_overlap" in flags or "nested_subframes_uncertain" in flags) and review_status == "auto_confirmed":
        return "pending_review", ""
    return review_status, confirmed_no


def _build_title_hints_for_frames(segs, texts, frames):
    """为每个候选图框构建标准标题栏锚点提示（复用 reconstruct_title_block_grid）。"""
    pre_items = [_to_pre_text_item(t) for t in texts]
    hints = []
    for f in frames:
        hints.append(
            reconstruct_title_block_grid(
                segs,
                pre_items,
                frame_bbox=(f.x1, f.y1, f.x2, f.y2),
                label_pattern=LABEL_PATTERNS,
                y_axis_up=True,
            )
        )
    return hints


def _append_semantic_filtered(filtered: List[Dict[str, Any]], src: Path, records: List[Dict[str, Any]]) -> None:
    """把语义过滤记录完整写入 filtered 列表（保留坐标与原因，便于追溯）。"""
    for rec in records:
        entry = {"source_file": str(src), "location": rec.get("source_space", ""), "reason": rec.get("reason", "")}
        entry.update(rec)
        filtered.append(entry)


def _bbox_intersects(bb: Optional[List[float]], box: Tuple[float, float, float, float], tol: float = 0.5) -> bool:
    if not bb or len(bb) != 4:
        return False
    return not (
        bb[2] < box[0] - tol
        or bb[0] > box[2] + tol
        or bb[3] < box[1] - tol
        or bb[1] > box[3] + tol
    )


def _entity_belongs_to_frame(entity, frame_box: Tuple[float, float, float, float]) -> bool:
    bb = safe_entity_bbox(entity)
    if bb is None:
        return True
    cx = (bb[0] + bb[2]) / 2.0
    cy = (bb[1] + bb[3]) / 2.0
    return _point_in_bbox(cx, cy, frame_box, tol=3.0)


def _serialize_cad_text(t: ExtractedCadText) -> Dict[str, Any]:
    return {
        "text": t.text,
        "source_type": t.source_type,
        "tag": t.tag,
        "entity_type": t.entity_type,
        "entity_role": t.entity_role,
        "layer": t.layer,
        "is_visible": t.is_visible,
        "block_path": t.block_path,
        "handle": t.handle,
        "x": round(t.x, 3),
        "y": round(t.y, 3),
        "bbox": [round(v, 3) for v in t.bbox] if t.bbox else None,
    }


def _to_pre_text_item(t: ExtractedCadText) -> Dict[str, Any]:
    return {
        "text": t.text,
        "source_type": t.source_type,
        "tag": t.tag,
        "x": t.x,
        "y": t.y,
        "bbox": t.bbox,
        "in_title_block": False,
        "entity_type": t.entity_type,
        "entity_role": t.entity_role,
        "layer": t.layer,
        "is_visible": t.is_visible,
        "block_path": t.block_path,
        "handle": t.handle,
    }


def _is_real_sheet_paper_layout(
    lay,
    frames: List[FrameBox],
    texts: List[ExtractedCadText],
    segs: List[Tuple[float, float, float, float]],
) -> Tuple[bool, bool, Any]:
    """区分真正的图纸 PaperSpace Layout 与仅放注释/默认视口的非图纸 Layout。"""
    active_vps = [
        e for e in lay if e.dxftype() == "VIEWPORT" and int(getattr(e.dxf, "id", 0) or 0) > 1
    ]
    has_active_vp = len(active_vps) > 0
    fbox = (frames[0].x1, frames[0].y1, frames[0].x2, frames[0].y2) if frames else None
    pre_items = [_to_pre_text_item(t) for t in texts]
    grid = reconstruct_title_block_grid(
        segs, pre_items, frame_bbox=fbox, label_pattern=LABEL_PATTERNS, y_axis_up=True
    )
    if len(frames) >= 1:
        return True, has_active_vp, grid
    if has_active_vp and (grid.grid_found or len(texts) >= 3):
        return True, has_active_vp, grid
    if grid.grid_found and (grid.has_code_label or len(texts) >= 4):
        return True, has_active_vp, grid
    blob = " ".join(t.text for t in texts).upper()
    if len(texts) >= 5 and any(k in blob for k in ("图号", "图纸编号", "DWG NO", "DRAWING NO")):
        return True, has_active_vp, grid
    return False, has_active_vp, grid


def _export_dxf_by_layout(src_dxf: Path, target_layout: str, out_dxf: Path) -> int:
    """保留指定 Layout 与 Model 实体、全部图层样式，删除其他无关 Layout。"""
    doc = ezdxf.readfile(str(src_dxf))
    for name in [lay.name for lay in doc.layouts]:
        if name not in {"Model", target_layout}:
            try:
                doc.layouts.delete(name)
            except Exception:
                pass
    out_dxf.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(str(out_dxf))
    verify_doc = ezdxf.readfile(str(out_dxf))
    lay = verify_doc.modelspace() if target_layout == "Model" else verify_doc.layouts.get(target_layout)
    return len(lay)


def _export_dxf_by_layout_frame(src_dxf: Path, target_layout: str, frame: FrameBox, out_dxf: Path) -> int:
    """保留指定 Layout 与 Model、剔除目标 Layout 中图框外实体（PaperSpace 多图框逐框导出）。"""
    doc = ezdxf.readfile(str(src_dxf))
    for name in [lay.name for lay in doc.layouts]:
        if name not in {"Model", target_layout}:
            try:
                doc.layouts.delete(name)
            except Exception:
                pass
    lay = doc.modelspace() if target_layout == "Model" else doc.layouts.get(target_layout)
    fbox = (frame.x1, frame.y1, frame.x2, frame.y2)
    to_remove = [ent for ent in list(lay) if not _entity_belongs_to_frame(ent, fbox)]
    for ent in to_remove:
        try:
            lay.delete_entity(ent)
        except Exception:
            pass
    out_dxf.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(str(out_dxf))
    verify_doc = ezdxf.readfile(str(out_dxf))
    lay_v = verify_doc.modelspace() if target_layout == "Model" else verify_doc.layouts.get(target_layout)
    return len(lay_v)


def _export_dxf_by_frame(src_dxf: Path, frame: FrameBox, out_dxf: Path) -> int:
    """克隆母本 DXF 并精确剔除图框包围盒外部实体，无损保留图框内所有实体、图层与标注。"""
    doc = ezdxf.readfile(str(src_dxf))
    for name in [lay.name for lay in doc.layouts]:
        if name != "Model":
            try:
                doc.layouts.delete(name)
            except Exception:
                pass

    msp = doc.modelspace()
    fbox = (frame.x1, frame.y1, frame.x2, frame.y2)
    to_remove = [ent for ent in list(msp) if not _entity_belongs_to_frame(ent, fbox)]
    for ent in to_remove:
        try:
            msp.delete_entity(ent)
        except Exception:
            pass

    out_dxf.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(str(out_dxf))
    verify_doc = ezdxf.readfile(str(out_dxf))
    return len(verify_doc.modelspace())


class DxfSplitter:
    """纯矢量无损 DXF 拆分器。"""

    def split_file(
        self,
        src_path: str | Path,
        staging_dir: str | Path,
        *,
        ai_provider: Optional[AIProvider] = None,
        task_id: Optional[str] = None,
        file_format_label: str = "dxf",
    ) -> Tuple[List[SplitDrawingUnit], List[Dict[str, Any]]]:
        """拆分单个 DXF 文件，返回 (拆分图纸单元列表, 过滤掉的空白/非图纸布局记录)。"""
        src = Path(src_path).resolve()
        out_root = Path(staging_dir)
        raw_out_dir = out_root / "raw_units"
        thumb_dir = out_root / "thumbnails"
        raw_out_dir.mkdir(parents=True, exist_ok=True)
        thumb_dir.mkdir(parents=True, exist_ok=True)

        source_sha = sha256_file(src)
        filtered: List[Dict[str, Any]] = []
        units: List[SplitDrawingUnit] = []

        try:
            doc = ezdxf.readfile(str(src))
        except Exception as exc:
            unit = SplitDrawingUnit(
                unit_id=f"u_{uuid.uuid4().hex[:10]}",
                original_filename=src.name,
                source_file=str(src),
                source_sha256=source_sha,
                split_location="FILE_OPEN",
                file_format=file_format_label,
                anomaly_flags=["corrupted_file"],
                review_status="pending_review",
                integrity_ok=False,
                error_message=f"DXF 文件解析损坏: {type(exc).__name__}: {exc}",
            )
            return [unit], filtered

        # 1. 先检查 PaperSpace Layouts（区分空白、纯附注非图纸 Layout 与真实图纸 Layout）
        paper_layouts = [lay for lay in doc.layouts if lay.name != "Model"]
        real_paper_entries: List[Tuple[Any, List[FrameBox], List[ExtractedCadText], List[Tuple[float, float, float, float]], bool]] = []
        any_paper_active_vp = False

        for lay in paper_layouts:
            if len(lay) == 0:
                filtered.append(
                    {
                        "source_file": str(src),
                        "location": f"Layout:{lay.name}",
                        "reason": "blank_layout",
                    }
                )
                continue
            lay_frames = detect_frames_in_layout(lay, f"Layout:{lay.name}")
            lay_texts = extract_texts_from_layout(lay, doc=doc, include_dimensions=True, include_hidden=True)
            lay_segs = extract_vector_segments(lay, doc=doc, include_hidden=True)
            is_sheet, has_vp, _ = _is_real_sheet_paper_layout(lay, lay_frames, lay_texts, lay_segs)
            if is_sheet:
                any_paper_active_vp = any_paper_active_vp or has_vp
                real_paper_entries.append((lay, lay_frames, lay_texts, lay_segs, has_vp))
            else:
                filtered.append(
                    {
                        "source_file": str(src),
                        "location": f"Layout:{lay.name}",
                        "reason": "non_sheet_paper_layout",
                    }
                )

        fn_cand = extract_candidate_from_filename(src)

        # 预查 ModelSpace 以判断 PaperSpace/ModelSpace 是否需要共存拆分
        msp = doc.modelspace()
        msp_non_empty = len(msp) > 0
        msp_frames, msp_clusters = detect_model_sheet_regions(msp) if msp_non_empty else ([], [])
        msp_texts: Optional[List[ExtractedCadText]] = None
        msp_segs: Optional[List[Tuple[float, float, float, float]]] = None
        msp_grid = None
        if msp_non_empty and real_paper_entries and not msp_frames and not msp_clusters and not any_paper_active_vp:
            msp_texts = extract_texts_from_layout(msp, doc=doc, include_dimensions=True, include_hidden=True)
            msp_segs = extract_vector_segments(msp, doc=doc, include_hidden=True)
            msp_grid = reconstruct_title_block_grid(
                msp_segs,
                [_to_pre_text_item(t) for t in msp_texts],
                frame_bbox=None,
                label_pattern=LABEL_PATTERNS,
                y_axis_up=True,
            )

        process_model = False
        if msp_non_empty:
            if not real_paper_entries:
                process_model = True
            elif len(msp_frames) >= 2 or len(msp_clusters) >= 2:
                process_model = True
            elif not any_paper_active_vp and (
                len(msp_frames) >= 1 or (msp_grid is not None and msp_grid.grid_found)
            ):
                process_model = True

        for lay, lay_frames, lay_texts, lay_segs, _ in real_paper_entries:
            # P0：遍历全量图框，杜绝 PaperSpace 单布局多图框静默丢弃
            multi_frame_paper = len(lay_frames) > 1
            if multi_frame_paper:
                logger.info(
                    "multi_frame_paperspace source=%s layout=%s frame_count=%d",
                    src.name,
                    lay.name,
                    len(lay_frames),
                    extra={
                        "event_type": "multi_frame_paperspace",
                        "source_file": str(src),
                        "layout": lay.name,
                        "frame_count": len(lay_frames),
                        "frame_bboxes": [
                            [round(f.x1, 1), round(f.y1, 1), round(f.x2, 1), round(f.y2, 1)] for f in lay_frames
                        ],
                    },
                )
            kept_frames, sem_filtered = _filter_non_drawing_frames(
                lay_frames, lay_texts, _build_title_hints_for_frames(lay_segs, lay_texts, lay_frames)
            )
            if not kept_frames and lay_frames:
                # 兜底：语义过滤不得清空整个 Layout 的图框产出
                kept_frames = lay_frames
            _append_semantic_filtered(filtered, src, sem_filtered)
            kept_ids = {id(f) for f in kept_frames}

            for frame_idx, frame in enumerate(lay_frames, start=1):
                if id(frame) not in kept_ids:
                    continue
                unit_id = f"u_{uuid.uuid4().hex[:10]}"
                if frame is not None:
                    fbox = (frame.x1, frame.y1, frame.x2, frame.y2)
                    texts = [
                        t
                        for t in lay_texts
                        if _point_in_bbox(t.x, t.y, fbox, tol=3.0) or _bbox_intersects(t.bbox, fbox, tol=0.5)
                    ]
                else:
                    texts = lay_texts
                eff_segs = lay_segs
                vis_segs = extract_vector_segments(lay, doc=doc, include_hidden=False)
                if not lay_texts and not texts:
                    texts = extract_texts_from_layout(
                        doc.modelspace(), doc=doc, include_dimensions=True, include_hidden=True
                    )
                    eff_segs = extract_vector_segments(doc.modelspace(), doc=doc, include_hidden=True)
                    vis_segs = extract_vector_segments(doc.modelspace(), doc=doc, include_hidden=False)

                unit_file = raw_out_dir / f"{unit_id}.dxf"
                if multi_frame_paper and frame is not None:
                    entity_cnt = _export_dxf_by_layout_frame(src, lay.name, frame, unit_file)
                else:
                    entity_cnt = _export_dxf_by_layout(src, lay.name, unit_file)
                thumb_file = thumb_dir / f"{unit_id}.png"
                clip = (frame.x1, frame.y1, frame.x2, frame.y2) if frame else None

                extra_ev = {"entity_count": entity_cnt, "layout": lay.name}
                if multi_frame_paper:
                    extra_ev["paperspace_frame_index"] = frame_idx
                    extra_ev["paperspace_frame_total"] = len(lay_frames)
                unit = self._build_unit_from_texts(
                    unit_id=unit_id,
                    src=src,
                    source_sha=source_sha,
                    split_location=(
                        f"Layout:{lay.name}#{frame_idx}" if multi_frame_paper else f"Layout:{lay.name}"
                    ),
                    file_format=file_format_label,
                    derived_file=unit_file,
                    thumb_file=thumb_file,
                    preview_layout_name=lay.name,
                    clip_bbox=clip,
                    frame=frame,
                    texts=texts,
                    layout_segs=eff_segs,
                    visible_segs=vis_segs,
                    fn_cand=fn_cand if (len(real_paper_entries) == 1 and not process_model and not multi_frame_paper) else None,
                    extra_evidence=extra_ev,
                    ai_provider=ai_provider,
                    task_id=task_id,
                    extra_flags=["multi_frame_paperspace"] if multi_frame_paper else None,
                )
                units.append(unit)

        if not process_model:
            if not msp_non_empty and not real_paper_entries:
                filtered.append({"source_file": str(src), "location": "Model", "reason": "blank_layout"})
            return units, filtered

        # 2. 处理 ModelSpace
        all_texts = (
            msp_texts
            if msp_texts is not None
            else extract_texts_from_layout(msp, doc=doc, include_dimensions=True, include_hidden=True)
        )
        all_segs = (
            msp_segs
            if msp_segs is not None
            else extract_vector_segments(msp, doc=doc, include_hidden=True)
        )
        all_vis_segs = extract_vector_segments(msp, doc=doc, include_hidden=False)

        if msp_frames:
            # P1：出图前语义过滤（明细表 BOM / 局部详图），仅在未命中标准标题栏锚点时触发
            kept_msp, sem_filtered = _filter_non_drawing_frames(
                msp_frames, all_texts, _build_title_hints_for_frames(all_segs, all_texts, msp_frames)
            )
            if not kept_msp and msp_frames:
                kept_msp = msp_frames
            _append_semantic_filtered(filtered, src, sem_filtered)
            kept_ids = {id(f) for f in kept_msp}
            for idx, frame in enumerate(msp_frames, start=1):
                if id(frame) not in kept_ids:
                    continue
                unit_id = f"u_{uuid.uuid4().hex[:10]}"
                fbox = (frame.x1, frame.y1, frame.x2, frame.y2)
                scoped_texts = [
                    t
                    for t in all_texts
                    if _point_in_bbox(t.x, t.y, fbox, tol=3.0) or _bbox_intersects(t.bbox, fbox, tol=0.5)
                ]

                unit_file = raw_out_dir / f"{unit_id}.dxf"
                entity_cnt = _export_dxf_by_frame(src, frame, unit_file)
                thumb_file = thumb_dir / f"{unit_id}.png"
                loc = f"ModelSpace#Frame{idx}[{frame.x1:.0f},{frame.y1:.0f},{frame.x2:.0f},{frame.y2:.0f}]"
                unit = self._build_unit_from_texts(
                    unit_id=unit_id,
                    src=src,
                    source_sha=source_sha,
                    split_location=loc,
                    file_format=file_format_label,
                    derived_file=unit_file,
                    thumb_file=thumb_file,
                    preview_layout_name="Model",
                    clip_bbox=fbox,
                    frame=frame,
                    texts=scoped_texts,
                    layout_segs=all_segs,
                    visible_segs=all_vis_segs,
                    fn_cand=fn_cand if (len(msp_frames) == 1 and not real_paper_entries) else None,
                    extra_evidence={"entity_count": entity_cnt, "frame_index": idx, "total_frames": len(msp_frames)},
                    ai_provider=ai_provider,
                    task_id=task_id,
                )
                units.append(unit)
        elif len(msp_clusters) >= 2:
            min_gap = compute_cluster_min_gap(msp_clusters)
            gap_ok = min_gap is None or min_gap >= 15.0
            for idx, cluster in enumerate(msp_clusters, start=1):
                unit_id = f"u_{uuid.uuid4().hex[:10]}"
                cbox = (cluster.x1, cluster.y1, cluster.x2, cluster.y2)
                scoped_texts = [
                    t
                    for t in all_texts
                    if _point_in_bbox(t.x, t.y, cbox, tol=5.0) or _bbox_intersects(t.bbox, cbox, tol=0.5)
                ]

                unit_file = raw_out_dir / f"{unit_id}.dxf"
                entity_cnt = _export_dxf_by_frame(src, cluster, unit_file)
                thumb_file = thumb_dir / f"{unit_id}.png"
                loc = f"ModelSpace#FramelessCluster{idx}[{cluster.x1:.0f},{cluster.y1:.0f},{cluster.x2:.0f},{cluster.y2:.0f}]"
                unit = self._build_unit_from_texts(
                    unit_id=unit_id,
                    src=src,
                    source_sha=source_sha,
                    split_location=loc,
                    file_format=file_format_label,
                    derived_file=unit_file,
                    thumb_file=thumb_file,
                    preview_layout_name="Model",
                    clip_bbox=cbox,
                    frame=cluster,
                    texts=scoped_texts,
                    layout_segs=all_segs,
                    visible_segs=all_vis_segs,
                    fn_cand=None,
                    extra_evidence={
                        "entity_count": entity_cnt,
                        "total_frameless_clusters": len(msp_clusters),
                        "frameless_min_cluster_gap": min_gap,
                    },
                    is_frameless=True,
                    frameless_cluster_gap_ok=gap_ok,
                    ai_provider=ai_provider,
                    task_id=task_id,
                )
                units.append(unit)
        else:
            unit_id = f"u_{uuid.uuid4().hex[:10]}"
            unit_file = raw_out_dir / f"{unit_id}.dxf"
            shutil.copy2(src, unit_file)
            thumb_file = thumb_dir / f"{unit_id}.png"

            unit = self._build_unit_from_texts(
                unit_id=unit_id,
                src=src,
                source_sha=source_sha,
                split_location="ModelSpace(无标准图框)",
                file_format=file_format_label,
                derived_file=unit_file,
                thumb_file=thumb_file,
                preview_layout_name="Model",
                clip_bbox=None,
                frame=None,
                texts=all_texts,
                layout_segs=all_segs,
                visible_segs=all_vis_segs,
                fn_cand=fn_cand if not real_paper_entries else None,
                extra_evidence={"entity_count": len(msp), "frameless_fallback": True},
                is_frameless=True,
                frameless_cluster_gap_ok=True,
                ai_provider=ai_provider,
                task_id=task_id,
            )
            units.append(unit)

        return units, filtered

    def _build_unit_from_texts(
        self,
        *,
        unit_id: str,
        src: Path,
        source_sha: str,
        split_location: str,
        file_format: str,
        derived_file: Path,
        thumb_file: Path,
        preview_layout_name: str,
        clip_bbox: Optional[Tuple[float, float, float, float]],
        frame: Optional[FrameBox],
        texts: List[ExtractedCadText],
        layout_segs: List[Tuple[float, float, float, float]],
        visible_segs: Optional[List[Tuple[float, float, float, float]]] = None,
        fn_cand,
        extra_evidence: Dict[str, Any],
        is_frameless: bool = False,
        extra_flags: Optional[List[str]] = None,
        frameless_cluster_gap_ok: bool = True,
        ai_provider: Optional[AIProvider] = None,
        task_id: Optional[str] = None,
    ) -> SplitDrawingUnit:
        text_items = [_to_pre_text_item(t) for t in texts]
        raw_strings = [t.text for t in texts]
        visible_strings = [t.text for t in texts if t.is_visible]
        dimension_strings = [t.text for t in texts if t.entity_role == "dimension"]

        fbox = (frame.x1, frame.y1, frame.x2, frame.y2) if frame else None
        grid_res = reconstruct_title_block_grid(
            layout_segs,
            text_items,
            frame_bbox=fbox,
            label_pattern=LABEL_PATTERNS,
            y_axis_up=True,
        )
        grid_summary = grid_res.to_summary_dict()
        grid_indices = set(grid_res.in_grid_item_indices)

        if grid_res.grid_found and grid_res.grid_bbox:
            roi = list(grid_res.grid_bbox)
            if frame is not None:
                frame.title_block_roi = list(roi)
        else:
            roi = frame.title_block_roi if frame else None

        for idx, t in enumerate(texts):
            in_title = idx in grid_indices
            if not in_title and roi:
                if (roi[0] - 2.0) <= t.x <= (roi[2] + 2.0) and (roi[1] - 2.0) <= t.y <= (roi[3] + 2.0):
                    in_title = True
                elif _bbox_intersects(t.bbox, (roi[0], roi[1], roi[2], roi[3]), tol=2.0):
                    in_title = True
            text_items[idx]["in_title_block"] = in_title

        render_meta = render_dxf_preview(
            derived_file,
            thumb_file,
            layout_name=preview_layout_name,
            clip_bbox=clip_bbox,
            title_roi=roi,
        )

        candidates = extract_candidates_from_text_items(
            text_items,
            default_source_type="cad_text",
            title_block_grid=grid_summary,
            attribute_sheet=bool(frame and frame.detection_method == ATTRIBUTE_SHEET_METHOD),
        )
        if fn_cand is not None:
            candidates.append(fn_cand)

        decision = resolve_drawing_identity(
            candidates,
            all_texts=raw_strings,
            visible_texts=visible_strings,
            text_items=text_items,
            dimension_texts=dimension_strings,
            is_frameless=is_frameless,
            title_block_grid=grid_summary,
            frameless_cluster_gap_ok=frameless_cluster_gap_ok,
            ai_provider=ai_provider,
            task_id=task_id,
        )
        flags_pre: List[str] = list(decision.anomaly_flags)
        if extra_flags:
            flags_pre.extend(extra_flags)
        if frame is not None and getattr(frame, "nested_subframes_uncertain", False):
            if "nested_subframes_uncertain" not in flags_pre:
                flags_pre.append("nested_subframes_uncertain")
        if frame is not None and getattr(frame, "uncertain_overlap", False):
            if "uncertain_overlap" not in flags_pre:
                flags_pre.append("uncertain_overlap")

        type_counts = Counter(t.entity_type for t in texts)
        evidence = dict(decision.evidence)
        evidence.update(extra_evidence)

        # 任务 4：CAD 炸碎文字标题栏 ROI OCR 兜底（当原生 CAD 文本提取材质或图号为空且预览图存在时）
        eff_confirmed_no = decision.confirmed_drawing_no
        if thumb_file and Path(thumb_file).is_file() and (not evidence.get("extracted_material") or not eff_confirmed_no):
            fallback_res = ocr_fallback_title_block(thumb_file, frame=frame, clip_bbox=clip_bbox)
            if fallback_res.get("extracted_material") and not evidence.get("extracted_material"):
                fb_mat = fallback_res["extracted_material"]
                evidence["extracted_material"] = fb_mat
                evidence["material_source"] = "cad_title_block_ocr_fallback"
                evidence["cad_title_block_ocr_fallback"] = True
                evidence["cad_ocr_texts"] = fallback_res.get("ocr_texts", [])
                m_vars = evidence.setdefault("material_variants", [])
                if fb_mat not in m_vars:
                    m_vars.append(fb_mat)
            elif fallback_res.get("attempted"):
                evidence["cad_title_block_ocr_fallback_attempted"] = True

            if not eff_confirmed_no and fallback_res.get("ocr_texts"):
                fb_cands = extract_candidates_from_text_items(
                    [{"text": t} for t in fallback_res["ocr_texts"]],
                    default_source_type="ocr",
                )
                if fb_cands:
                    fb_best = max(fb_cands, key=lambda c: c.confidence)
                    if fb_best.confidence >= 0.75:
                        eff_confirmed_no = fb_best.normalized_value
                        evidence["drawing_no_ocr_fallback"] = fb_best.normalized_value

        if frame is not None and getattr(frame, "nested_subframes_uncertain", False):
            evidence["nested_subframes_uncertain"] = True
            evidence["nested_subframe_meta"] = getattr(frame, "nested_subframe_meta", None)
        if frame is not None and getattr(frame, "uncertain_overlap", False):
            evidence["uncertain_overlap"] = True
            evidence["uncertain_overlap_meta"] = getattr(frame, "uncertain_overlap_meta", None)
        from modules.profile_dimensions import analyze
        from modules.profile_subject import confirmed_title_grid
        evidence["profile_dimensions"] = analyze(
            derived_file, preview_layout_name, clip_bbox, fbox, roi,
            title_is_hint=not confirmed_title_grid(grid_summary))
        from modules.section_preview import cad_section
        evidence['section_preview']=cad_section(evidence['profile_dimensions'],derived_file,
            thumb_file.with_name(thumb_file.stem+'_section.png'),render_dxf_preview,preview_layout_name)
        evidence["extracted_text_count"] = len(texts)
        evidence["raw_native_texts"] = [_serialize_cad_text(t) for t in texts]
        evidence["semantic_candidates"] = [c.to_dict() for c in decision.candidates if c.track == "semantic"]
        evidence["extraction_stats"] = {
            "total": len(texts),
            "annotation_count": sum(1 for t in texts if t.entity_role != "dimension"),
            "dimension_count": len(dimension_strings),
            "hidden_count": sum(1 for t in texts if not t.is_visible),
            "block_text_count": sum(1 for t in texts if t.block_path),
            "by_entity_type": dict(type_counts),
        }

        vis_seg_list = visible_segs if visible_segs is not None else layout_segs
        void_res = detect_cad_void(
            visible_segments=vis_seg_list,
            text_entries=texts,
            frame_bbox=fbox,
            title_block_roi=roi,
        )
        flags, eff_review_status, eff_confirmed_no, eff_is_void, void_status, void_evidence = (
            apply_void_detection_to_unit_fields(
                decision=decision,
                void_res=void_res,
                evidence=evidence,
                base_flags=flags_pre,
                default_source="cad_text",
            )
        )
        eff_review_status, eff_confirmed_no = _apply_uncertain_review_downgrade(
            flags, eff_review_status, eff_confirmed_no
        )
        if not eff_confirmed_no and evidence.get("drawing_no_ocr_fallback"):
            eff_confirmed_no = evidence["drawing_no_ocr_fallback"]

        if Path(thumb_file).is_file():
            evidence['preview_sha256']=sha256_file(thumb_file)

        return SplitDrawingUnit(
            unit_id=unit_id,
            original_filename=src.name,
            source_file=str(src),
            source_sha256=source_sha,
            split_location=split_location,
            file_format=file_format,
            output_file_path=str(derived_file),
            output_sha256=sha256_file(derived_file),
            thumbnail_path=str(thumb_file),
            drawing_title=decision.evidence.get("extracted_title", ""),
            frame_bbox=frame,
            title_block_bbox=roi,
            preview_size=render_meta.get("preview_size"),
            frame_norm_bbox=(render_meta.get("frame_norm_bbox") if not is_frameless
                             or (frame and frame.detection_method == ATTRIBUTE_SHEET_METHOD) else None),
            title_norm_bbox=render_meta.get("title_norm_bbox"),
            candidates=decision.candidates,
            recognition_evidence=evidence,
            confidence=decision.confidence,
            recognition_method=decision.method,
            confirmed_drawing_no=eff_confirmed_no,
            is_void=eff_is_void,
            void_status=void_status,
            void_evidence=void_evidence,
            is_frameless=is_frameless,
            anomaly_flags=flags,
            review_status=eff_review_status,
            integrity_ok=True,
        )
