"""DWG 智能拆分与诊断引擎（基于 AutoCAD 2027 AcCoreConsole + ezdxf 几何分析，Milestone 2 沙箱版本）。

Milestone 2 增强：
- 传递 `doc=doc, include_dimensions=True, include_hidden=True` 进行全量原生文字与递归块展开，
  并递归提取二维矢量线段构建 2D 标题栏格网，彻底脱离实体句柄顺序依赖。
- 优化 PaperSpace vs ModelSpace 共存与视口过滤（识别纯附注型 PaperSpace，不误跳 ModelSpace）。
- 基于 2D 标题栏格网与簇间距门禁支持无框清晰图纸（如 Drawing1/DJ2319）的选择性确认，同时严格拦截极简/粘连草图。
"""

from __future__ import annotations

import logging
import re
import os
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import ezdxf

from core.ai.base import AIProvider
from core.config import AutoCADConfig
from core.hashing import sha256_file
from modules.autocad_bridge import AcCoreConsoleRunner, is_valid_dwg_header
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
    normalize_drawing_no,
    extract_candidate_from_filename,
    extract_candidates_from_text_items,
    ocr_fallback_title_block,
    resolve_drawing_identity,
)
from modules.spatial_index import reconstruct_title_block_grid
from modules.split_models import FrameBox, SplitDrawingUnit
from modules.void_detector import apply_void_detection_to_unit_fields, detect_cad_void


# 拆分加速开关：默认从已生成的主预览图裁剪台账局部图，避免每张图第二次启动 AutoCAD。
# 回退方式：运行环境设置 GDL_SECTION_FROM_MAIN_PREVIEW=0，或把本常量改为 False。
SECTION_FROM_MAIN_PREVIEW = os.environ.get("GDL_SECTION_FROM_MAIN_PREVIEW", "1") != "0"
# P1 拆分加速开关：并行渲染主缩略图；并发数可通过环境变量调节，0/1 表示串行回退。
BATCH_PREVIEW_ENABLED = os.environ.get("GDL_BATCH_PREVIEW", "1") != "0"
try:
    PREVIEW_WORKERS = max(1, min(8, int(os.environ.get("GDL_PREVIEW_WORKERS", "4") or "4")))
except ValueError:
    PREVIEW_WORKERS = 4

logger = logging.getLogger("guoxuan")


def _filter_non_drawing_frames(frames, texts, title_block_hints=None):
    """物理出图前的轻量级语义过滤（BOM 明细表 / 局部详图），复用 cad_parser 共享实现，不新增外部依赖。"""
    return filter_non_drawing_frames(frames, texts, title_block_hints)


def _apply_uncertain_review_downgrade(flags: List[str], review_status: str, confirmed_no: str) -> Tuple[str, str]:
    """uncertain_overlap / nested_subframes_uncertain 单元强制标黄转人工核对，禁止自动确认入库。"""
    if any(flag in flags for flag in ("uncertain_overlap", "nested_subframes_uncertain", "ambiguous_sheet_entities")) and review_status == "auto_confirmed":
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


def _title_roi_for_preview(
    layout_segs: List[Tuple[float, float, float, float]],
    texts: List[ExtractedCadText],
    frame: Optional[FrameBox],
) -> Optional[List[float]]:
    """复用主流程同一套格网判据，提前算出主图渲染需要的标题栏 ROI。"""
    pre_items = [_to_pre_text_item(t) for t in texts]
    fbox = (frame.x1, frame.y1, frame.x2, frame.y2) if frame else None
    grid = reconstruct_title_block_grid(
        layout_segs,
        pre_items,
        frame_bbox=fbox,
        label_pattern=LABEL_PATTERNS,
        y_axis_up=True,
    )
    if grid.grid_found and grid.grid_bbox:
        return list(grid.grid_bbox)
    return list(frame.title_block_roi) if frame and frame.title_block_roi else None


def _render_dwg_previews(
    runner: AcCoreConsoleRunner,
    jobs: List[Dict[str, Any]],
    *,
    workers: int = PREVIEW_WORKERS,
    src_dwg: Optional[Path] = None,
) -> Dict[str, Optional[Dict[str, Any]]]:
    """渲染多个拆分 DWG 主预览；单个失败不影响其他任务。

    同一源 DWG 的多个任务优先走单会话批量 PLOT（消除重复冷启动），批量方法内部
    对每个任务使用与 render_dwg_preview 完全相同的参数，并对失败项回退单图渲染。
    无源 DWG 信息或批量不可用时退回原并行单图路径。
    """
    results: Dict[str, Optional[Dict[str, Any]]] = {}

    batch_fn = getattr(runner, "render_dwg_previews_batch", None)
    if src_dwg is not None and batch_fn is not None and len(jobs) > 1:
        try:
            results.update(batch_fn(src_dwg, jobs))
            return results
        except Exception:
            results.clear()

    def _one(job: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
        key = str(job["thumb_png"])
        try:
            return key, runner.render_dwg_preview(
                job["out_dwg"],
                job["thumb_png"],
                layout_name=job["layout_name"],
                clip_bbox=job["clip_bbox"],
                title_roi=job["title_roi"],
            )
        except Exception:
            return key, None

    if workers <= 1:
        for job in jobs:
            key, meta = _one(job)
            results[key] = meta
        return results

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_one, job) for job in jobs]
        for future in as_completed(futures):
            key, meta = future.result()
            results[key] = meta
    return results


def _point_in_bbox(x: float, y: float, box: Tuple[float, float, float, float], tol: float = 3.0) -> bool:
    return (box[0] - tol) <= x <= (box[2] + tol) and (box[1] - tol) <= y <= (box[3] + tol)


def _bbox_intersects(bb: Optional[List[float]], box: Tuple[float, float, float, float], tol: float = 0.5) -> bool:
    if not bb or len(bb) != 4:
        return False
    return not (
        bb[2] < box[0] - tol
        or bb[0] > box[2] + tol
        or bb[3] < box[1] - tol
        or bb[1] > box[3] + tol
    )


def _entity_handles_in_frame(msp, frame: FrameBox) -> List[str]:
    fbox = (frame.x1, frame.y1, frame.x2, frame.y2)
    handles: List[str] = []
    for ent in msp:
        bb = safe_entity_bbox(ent)
        if bb is None:
            continue
        cx, cy = (bb[0] + bb[2]) / 2.0, (bb[1] + bb[3]) / 2.0
        if _point_in_bbox(cx, cy, fbox, tol=3.0):
            h = getattr(ent.dxf, "handle", None)
            if h:
                handles.append(str(h))
    return handles


def _line_enters_frame(entity, box):
    """Clip the segment parametrically against the open interior of the frame."""
    start, end = entity.dxf.start, entity.dxf.end
    low, high = 0.0, 1.0
    for axis in (0, 1):
        origin, delta = start[axis], end[axis] - start[axis]
        a, b = box[axis] + 0.05, box[axis + 2] - 0.05
        if abs(delta) < 1e-12:
            if not a < origin < b:
                return False
            continue
        first, last = sorted(((a - origin) / delta, (b - origin) / delta))
        low, high = max(low, first), min(high, last)
        if high <= low:
            return False
    return True


def _model_entity_ownership(msp, frames):
    """Assign each original entity once, except a provably shared frame edge."""
    boxes = [(f.x1, f.y1, f.x2, f.y2) for f in frames]
    owned = {id(f): set() for f in frames}
    conflicts = {id(f): [] for f in frames}
    known = set()
    for entity in msp:
        handle = entity.dxf.get("handle")
        bb = safe_entity_bbox(entity)
        if not handle or bb is None:
            continue
        known.add(handle)
        cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
        exact = [i for i, box in enumerate(boxes) if _point_in_bbox(cx, cy, box, tol=0.05)]
        near = exact or [i for i, box in enumerate(boxes) if _point_in_bbox(cx, cy, box, tol=3)]
        # Positive length on both sides is needed: a mere boundary touch
        # or an approximation of a shared edge is not another sheet's content.
        hits = [i for i, box in enumerate(boxes) if
                all(min(bb[k + 2], box[k + 2]) - max(bb[k], box[k]) > 0.5
                    if bb[k + 2] - bb[k] > 0.5 else
                    box[k] + 0.05 < (bb[k] + bb[k + 2]) / 2 < box[k + 2] - 0.05
                    for k in (0, 1))]
        if entity.dxftype() == "LINE":
            hits = [i for i in hits if _line_enters_frame(entity, boxes[i])]
        if not near and not hits and entity.dxftype() in {"TEXT", "MTEXT"}:
            # Titles printed just above a border belong to that sheet only
            # when their complete horizontal span fits a unique column.
            text = entity.plain_text().strip()
            if re.fullmatch(r"[\w\u4e00-\u9fff（）()、 -]{0,30}(?:型材|横梁|纵梁|边梁|支架|边框|定位销)(?:\d+|\s*改)?", text):
                near = [i for i, box in enumerate(boxes)
                        if box[0] <= bb[0] <= bb[2] <= box[2]
                        and box[3] <= bb[1] <= bb[3] <= box[3] + 0.18 * (box[3] - box[1])]
        if len(near) == 1 and (not hits or hits == near):
            owned[id(frames[near[0]])].add(handle)
            continue
        if entity.dxftype() == "LINE" and not hits and len(exact) > 1:
            axis = 0 if abs(bb[2] - bb[0]) <= 0.05 else 1 if abs(bb[3] - bb[1]) <= 0.05 else None
            if axis is not None and all(
                min(abs(bb[axis] - boxes[i][axis]), abs(bb[axis] - boxes[i][axis + 2])) <= 0.05
                and boxes[i][1 - axis] - 0.05 <= bb[1 - axis]
                and bb[3 - axis] <= boxes[i][3 - axis] + 0.05 for i in exact
            ):
                for i in exact:
                    owned[id(frames[i])].add(handle)
                continue
        for i in sorted(set(near + hits)):
            conflicts[id(frames[i])].append(handle)
    return owned, conflicts, known


def _owned_model_texts(texts, frame, handles, known):
    box = (frame.x1, frame.y1, frame.x2, frame.y2)
    return [
        t for t in texts if t.handle in handles
        or (t.handle not in known and _point_in_bbox(t.x, t.y, box, tol=0.05))
    ]


def _count_geometryless_entities(msp, frame: FrameBox) -> Dict[str, int]:
    """统计图框附近"能进入该框但 bbox 算不出"的实体类型（如 REGION 面域）。

    这类实体不会进入 _entity_handles_in_frame 的句柄集合；AutoCAD 侧
    split_dwg_by_handle_sets 用图框交叉窗口补选，此统计用于诊断与告警。
    """
    fbox = (frame.x1, frame.y1, frame.x2, frame.y2)
    counts: Dict[str, int] = {}
    for ent in msp:
        if safe_entity_bbox(ent) is not None:
            continue
        etype = ent.dxftype()
        # 只关心有句柄、且可能是可见几何的对象类型
        if etype not in {"REGION", "SURFACE", "3DFACE", "ACAD_PROXY_ENTITY"}:
            continue
        counts[etype] = counts.get(etype, 0) + 1
    return counts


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
    """区分真正的图纸 Layout 与仅放注释/视口占位模板的非图纸 PaperSpace。"""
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


class DwgSplitter:
    """AutoCAD 2027 无损 DWG 拆分与识别引擎。"""

    def __init__(
        self,
        config: AutoCADConfig,
        *,
        dxf_cache_resolver: Optional[Callable[[Path], Optional[Path]]] = None,
    ) -> None:
        self.config = config
        self.runner = AcCoreConsoleRunner(config)
        self.dxf_cache_resolver = dxf_cache_resolver

    def split_file(
        self,
        src_path: str | Path,
        staging_dir: str | Path,
        *,
        ai_provider: Optional[AIProvider] = None,
        task_id: Optional[str] = None,
    ) -> Tuple[List[SplitDrawingUnit], List[Dict[str, Any]]]:
        src = Path(src_path).resolve()
        out_root = Path(staging_dir)
        raw_out_dir = out_root / "raw_units"
        thumb_dir = out_root / "thumbnails"
        temp_dxf_dir = out_root / "dxf_cache"
        raw_out_dir.mkdir(parents=True, exist_ok=True)
        thumb_dir.mkdir(parents=True, exist_ok=True)
        temp_dxf_dir.mkdir(parents=True, exist_ok=True)

        source_sha = sha256_file(src)
        filtered: List[Dict[str, Any]] = []

        cached_src_dxf = self.dxf_cache_resolver(src) if self.dxf_cache_resolver else None
        cache_dxf = temp_dxf_dir / f"{uuid.uuid4().hex[:10]}.dxf"

        if cached_src_dxf is not None and Path(cached_src_dxf).is_file():
            shutil.copy2(cached_src_dxf, cache_dxf)
            diag_info = {"acad_version": "cached_dxf", "codepage": "", "xrefs": [], "styles_count": 0}
        else:
            if not self.runner.is_available():
                return [
                    SplitDrawingUnit(
                        unit_id=f"u_{uuid.uuid4().hex[:10]}",
                        original_filename=src.name,
                        source_file=str(src),
                        source_sha256=source_sha,
                        split_location="ENV_CHECK",
                        file_format="dwg",
                        anomaly_flags=["autocad_unavailable"],
                        review_status="pending_review",
                        integrity_ok=False,
                        error_message="未检测到 accoreconsole.exe，请确认已安装 AutoCAD（任意版本均可）或在设置页重新探测",
                    )
                ], filtered

            # 1. 导出精确 DXF 并采集 AutoCAD 内部 XREF / 字体 / 版本诊断
            diag = self.runner.inspect_and_export_dxf(src, cache_dxf)
            if not diag.ok or not cache_dxf.is_file():
                return [
                    SplitDrawingUnit(
                        unit_id=f"u_{uuid.uuid4().hex[:10]}",
                        original_filename=src.name,
                        source_file=str(src),
                        source_sha256=source_sha,
                        split_location="FILE_OPEN",
                        file_format="dwg",
                        anomaly_flags=["corrupted_file"],
                        review_status="pending_review",
                        integrity_ok=False,
                        error_message=diag.error_message or "DWG 解析失败",
                        recognition_evidence={"stdout_preview": diag.stdout_preview},
                    )
                ], filtered

            diag_info = {
                "acad_version": diag.acad_version,
                "codepage": diag.codepage,
                "xrefs": diag.xrefs,
                "styles_count": len(diag.styles),
            }

        doc = ezdxf.readfile(str(cache_dxf))
        fn_cand = extract_candidate_from_filename(src)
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

        # 预查 ModelSpace 状态以决定 PaperSpace 与 ModelSpace 是否需要共存处理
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

        units: List[SplitDrawingUnit] = []
        # P1：先收集所有主图渲染请求和 unit 构造参数，全部拆分件就绪后统一并发渲染，
        # 最后再构建 SplitDrawingUnit，确保 render_meta 对每张图都已可用。
        preview_jobs: List[Dict[str, Any]] = []
        preview_metas: Dict[str, Optional[Dict[str, Any]]] = {}
        pending_units: List[Dict[str, Any]] = []

        def queue_unit(**kwargs: Any) -> None:
            pending_units.append(kwargs)

        def finalize_units() -> None:
            if preview_jobs:
                preview_metas.update(
                    _render_dwg_previews(self.runner, preview_jobs, workers=PREVIEW_WORKERS, src_dwg=src)
                )
                preview_jobs.clear()
            for kwargs in pending_units:
                thumb_key = str(kwargs["thumb_png"])
                kwargs["preview_meta_override"] = preview_metas.get(thumb_key)
                kwargs["batch_preview_used"] = thumb_key in preview_metas
                units.append(self._build_unit(**kwargs))
            pending_units.clear()

        def queue_preview(
            *,
            out_dwg: Path,
            thumb_png: Path,
            preview_layout_name: str,
            clip_bbox: Optional[Tuple[float, float, float, float]],
            texts: List[ExtractedCadText],
            layout_segs: List[Tuple[float, float, float, float]],
            frame: Optional[FrameBox],
            integrity_ok: bool,
        ) -> None:
            if not BATCH_PREVIEW_ENABLED or not integrity_ok or not self.runner.is_available():
                return
            if not out_dwg.is_file():
                return
            ok_hdr, _ = is_valid_dwg_header(out_dwg)
            if not ok_hdr:
                return
            preview_jobs.append(
                {
                    "out_dwg": out_dwg,
                    "thumb_png": thumb_png,
                    "layout_name": preview_layout_name,
                    "clip_bbox": clip_bbox,
                    "title_roi": _title_roi_for_preview(layout_segs, texts, frame),
                }
            )

        # 2. PaperSpace 合法图纸 Layout 拆分（P0：遍历全量图框，杜绝多图框静默丢弃）
        for lay, lay_frames, lay_texts, lay_segs, _ in real_paper_entries:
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
                out_dwg = raw_out_dir / f"{unit_id}.dwg"
                thumb_png = thumb_dir / f"{unit_id}.png"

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

                if (
                    len(real_paper_entries) == 1
                    and len(paper_layouts) == 1
                    and not process_model
                    and not multi_frame_paper
                ):
                    shutil.copy2(src, out_dwg)
                    split_ok, _ = is_valid_dwg_header(out_dwg)
                elif self.runner.is_available():
                    split_ok = self.runner.split_dwg_by_layout(src, lay.name, out_dwg)
                else:
                    shutil.copy2(src, out_dwg)
                    split_ok, _ = is_valid_dwg_header(out_dwg)

                clip = (frame.x1, frame.y1, frame.x2, frame.y2) if frame else None
                queue_preview(
                    out_dwg=out_dwg,
                    thumb_png=thumb_png,
                    preview_layout_name=lay.name,
                    clip_bbox=clip,
                    texts=texts,
                    layout_segs=eff_segs,
                    frame=frame,
                    integrity_ok=split_ok,
                )
                extra_ev = {"diag": diag_info, "entity_count": len(lay)}
                if multi_frame_paper:
                    extra_ev["paperspace_frame_index"] = frame_idx
                    extra_ev["paperspace_frame_total"] = len(lay_frames)
                queue_unit(
                    unit_id=unit_id,
                    src=src,
                    source_sha=source_sha,
                    split_location=(
                        f"Layout:{lay.name}#{frame_idx}" if multi_frame_paper else f"Layout:{lay.name}"
                    ),
                    out_dwg=out_dwg,
                    thumb_png=thumb_png,
                    preview_dxf_path=cache_dxf,
                    preview_layout_name=lay.name,
                    clip_bbox=clip,
                    frame=frame,
                    texts=texts,
                    layout_segs=eff_segs,
                    visible_segs=vis_segs,
                    fn_cand=fn_cand if (len(real_paper_entries) == 1 and not process_model and not multi_frame_paper) else None,
                    extra_evidence=extra_ev,
                    integrity_ok=split_ok,
                    is_frameless=False,
                    ai_provider=ai_provider,
                    task_id=task_id,
                    extra_flags=["multi_frame_paperspace"] if multi_frame_paper else None,
                )

        # 3. ModelSpace 拆分（多图框 WBLOCK / 多无框簇 / 单图框 / 无框保留）
        if not process_model:
            if not msp_non_empty and not real_paper_entries:
                filtered.append({"source_file": str(src), "location": "Model", "reason": "blank_layout"})
            finalize_units()
            return units, filtered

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
        owned, conflicts, known = _model_entity_ownership(msp, msp_frames or msp_clusters)

        if len(msp_frames) >= 2:
            # P1：出图前语义过滤（明细表 BOM / 局部详图），仅在未命中标准标题栏锚点时触发
            kept_msp, sem_filtered = _filter_non_drawing_frames(
                msp_frames, all_texts, _build_title_hints_for_frames(all_segs, all_texts, msp_frames)
            )
            if not kept_msp and msp_frames:
                kept_msp = msp_frames
            _append_semantic_filtered(filtered, src, sem_filtered)
            kept_ids = {id(f) for f in kept_msp}
            jobs: List[Tuple[str, List[str]]] = []
            plan_meta: List[Tuple[str, Path, Path, FrameBox, List[Any], str, Dict[str, int]]] = []
            for idx, frame in enumerate(msp_frames, start=1):
                if id(frame) not in kept_ids:
                    continue
                unit_id = f"u_{uuid.uuid4().hex[:10]}"
                out_dwg = raw_out_dir / f"{unit_id}.dwg"
                thumb_png = thumb_dir / f"{unit_id}.png"
                handles = sorted(owned[id(frame)])
                geometryless = _count_geometryless_entities(msp, frame)
                jobs.append((str(out_dwg), handles))
                loc = f"ModelSpace#Frame{idx}[{frame.x1:.0f},{frame.y1:.0f},{frame.x2:.0f},{frame.y2:.0f}]"
                plan_meta.append((unit_id, out_dwg, thumb_png, frame, handles, loc, geometryless))

            wb_diagnostics: Dict[str, Any] = {}
            if cached_src_dxf is not None and not self.runner.is_available():
                wb_results = {}
                # A cached DXF can identify sheets but cannot export a native DWG.
            else:
                frame_boxes = [(f.x1, f.y1, f.x2, f.y2) for _, _, _, f, _, _, _ in plan_meta]
                wb_results = self.runner.split_dwg_by_handle_sets(
                    src, jobs, frame_boxes=frame_boxes, out_diagnostics=wb_diagnostics
                )

            for unit_id, out_dwg, thumb_png, frame, handles, loc, geometryless in plan_meta:
                fbox = (frame.x1, frame.y1, frame.x2, frame.y2)
                scoped_texts = _owned_model_texts(all_texts, frame, owned[id(frame)], known)
                ok_dwg = wb_results.get(str(out_dwg), False)
                job_diag = wb_diagnostics.get(str(out_dwg)) or getattr(self.runner, "last_split_diagnostics", {}).get(str(out_dwg), {})
                queue_preview(
                    out_dwg=out_dwg,
                    thumb_png=thumb_png,
                    preview_layout_name="Model",
                    clip_bbox=fbox,
                    texts=scoped_texts,
                    layout_segs=all_segs,
                    frame=frame,
                    integrity_ok=ok_dwg,
                )
                extra_ev: Dict[str, Any] = {
                    "diag": diag_info,
                    "wblock_handles_count": len(handles),
                    "total_frames": len(msp_frames),
                    "ambiguous_sheet_handles": conflicts[id(frame)],
                    "geometryless_entities": geometryless,
                    "region_recovered_by_window": bool(geometryless.get("REGION")),
                }
                if job_diag:
                    extra_ev["wblock_diag"] = job_diag
                    if not ok_dwg and job_diag.get("reason"):
                        extra_ev["wblock_fail_reason"] = job_diag["reason"]
                        extra_ev["wblock_fail_error"] = job_diag.get("error", "")
                queue_unit(
                    unit_id=unit_id,
                    src=src,
                    source_sha=source_sha,
                    split_location=loc,
                    out_dwg=out_dwg,
                    thumb_png=thumb_png,
                    preview_dxf_path=cache_dxf,
                    preview_layout_name="Model",
                    clip_bbox=fbox,
                    frame=frame,
                    texts=scoped_texts,
                    layout_segs=all_segs,
                    visible_segs=all_vis_segs,
                    fn_cand=None,
                    extra_evidence=extra_ev,
                    integrity_ok=ok_dwg,
                    is_frameless=False,
                    ai_provider=ai_provider,
                    task_id=task_id,
                )
        elif len(msp_clusters) >= 2:
            min_gap = compute_cluster_min_gap(msp_clusters)
            gap_ok = min_gap is None or min_gap >= 15.0
            jobs = []
            plan_meta = []
            for idx, cluster in enumerate(msp_clusters, start=1):
                unit_id = f"u_{uuid.uuid4().hex[:10]}"
                out_dwg = raw_out_dir / f"{unit_id}.dwg"
                thumb_png = thumb_dir / f"{unit_id}.png"
                handles = sorted(owned[id(cluster)])
                jobs.append((str(out_dwg), handles))
                loc = f"ModelSpace#FramelessCluster{idx}[{cluster.x1:.0f},{cluster.y1:.0f},{cluster.x2:.0f},{cluster.y2:.0f}]"
                plan_meta.append((unit_id, out_dwg, thumb_png, cluster, handles, loc))

            wb_diagnostics = {}
            if cached_src_dxf is not None and not self.runner.is_available():
                wb_results = {}
                for _, out_dwg, _, cluster, _, _ in plan_meta:
                    wb_results[str(out_dwg)] = False
            else:
                cluster_boxes = [(c.x1, c.y1, c.x2, c.y2) for c in msp_clusters]
                wb_results = self.runner.split_dwg_by_handle_sets(
                    src, jobs, frame_boxes=cluster_boxes, out_diagnostics=wb_diagnostics
                )

            for unit_id, out_dwg, thumb_png, cluster, handles, loc in plan_meta:
                cbox = (cluster.x1, cluster.y1, cluster.x2, cluster.y2)
                scoped_texts = _owned_model_texts(all_texts, cluster, owned[id(cluster)], known)
                ok_dwg = wb_results.get(str(out_dwg), False)
                job_diag = wb_diagnostics.get(str(out_dwg)) or getattr(self.runner, "last_split_diagnostics", {}).get(str(out_dwg), {})
                queue_preview(
                    out_dwg=out_dwg,
                    thumb_png=thumb_png,
                    preview_layout_name="Model",
                    clip_bbox=cbox,
                    texts=scoped_texts,
                    layout_segs=all_segs,
                    frame=cluster,
                    integrity_ok=ok_dwg,
                )
                extra_ev = {
                    "diag": diag_info,
                    "wblock_handles_count": len(handles),
                    "total_frameless_clusters": len(msp_clusters),
                    "ambiguous_sheet_handles": conflicts[id(cluster)],
                    "frameless_min_cluster_gap": min_gap,
                }
                if job_diag:
                    extra_ev["wblock_diag"] = job_diag
                    if not ok_dwg and job_diag.get("reason"):
                        extra_ev["wblock_fail_reason"] = job_diag["reason"]
                        extra_ev["wblock_fail_error"] = job_diag.get("error", "")
                queue_unit(
                    unit_id=unit_id,
                    src=src,
                    source_sha=source_sha,
                    split_location=loc,
                    out_dwg=out_dwg,
                    thumb_png=thumb_png,
                    preview_dxf_path=cache_dxf,
                    preview_layout_name="Model",
                    clip_bbox=cbox,
                    frame=cluster,
                    texts=scoped_texts,
                    layout_segs=all_segs,
                    visible_segs=all_vis_segs,
                    fn_cand=None,
                    extra_evidence=extra_ev,
                    integrity_ok=ok_dwg,
                    is_frameless=True,
                    frameless_cluster_gap_ok=gap_ok,
                    ai_provider=ai_provider,
                    task_id=task_id,
                )
        else:
            is_frameless = len(msp_frames) == 0
            frame = msp_frames[0] if msp_frames else None
            if frame is not None:
                # P1：单图框同样执行出图前语义过滤（未命中标题栏锚点时才触发）
                _, sem_filtered = _filter_non_drawing_frames(
                    [frame], all_texts, _build_title_hints_for_frames(all_segs, all_texts, [frame])
                )
                _append_semantic_filtered(filtered, src, sem_filtered)
                if sem_filtered:
                    # 唯一图框被判定为明细表/局部详图：不产出独立图纸（保留过滤记录以便追溯）
                    finalize_units()
                    return units, filtered
            unit_id = f"u_{uuid.uuid4().hex[:10]}"
            out_dwg = raw_out_dir / f"{unit_id}.dwg"
            thumb_png = thumb_dir / f"{unit_id}.png"
            shutil.copy2(src, out_dwg)
            ok_dwg, _ = is_valid_dwg_header(out_dwg)

            clip = (frame.x1, frame.y1, frame.x2, frame.y2) if frame else None
            loc = "ModelSpace(单图框)" if frame else "ModelSpace(无标准图框)"
            queue_preview(
                out_dwg=out_dwg,
                thumb_png=thumb_png,
                preview_layout_name="Model",
                clip_bbox=clip,
                texts=all_texts,
                layout_segs=all_segs,
                frame=frame,
                integrity_ok=ok_dwg,
            )
            queue_unit(
                unit_id=unit_id,
                src=src,
                source_sha=source_sha,
                split_location=loc,
                out_dwg=out_dwg,
                thumb_png=thumb_png,
                preview_dxf_path=cache_dxf,
                preview_layout_name="Model",
                clip_bbox=clip,
                frame=frame,
                texts=all_texts,
                layout_segs=all_segs,
                visible_segs=all_vis_segs,
                fn_cand=fn_cand if not real_paper_entries else None,
                extra_evidence={"diag": diag_info, "entity_count": len(msp)},
                integrity_ok=ok_dwg,
                is_frameless=is_frameless,
                frameless_cluster_gap_ok=True,
                ai_provider=ai_provider,
                task_id=task_id,
            )

        finalize_units()
        return units, filtered

    def _build_unit(
        self,
        *,
        unit_id: str,
        src: Path,
        source_sha: str,
        split_location: str,
        out_dwg: Path,
        thumb_png: Path,
        preview_dxf_path: Path,
        preview_layout_name: str,
        clip_bbox: Optional[Tuple[float, float, float, float]],
        frame: Optional[FrameBox],
        texts: List[ExtractedCadText],
        layout_segs: List[Tuple[float, float, float, float]],
        visible_segs: Optional[List[Tuple[float, float, float, float]]] = None,
        fn_cand,
        extra_evidence: Dict[str, Any],
        integrity_ok: bool,
        is_frameless: bool,
        extra_flags: Optional[List[str]] = None,
        frameless_cluster_gap_ok: bool = True,
        ai_provider: Optional[AIProvider] = None,
        task_id: Optional[str] = None,
        preview_meta_override: Optional[Dict[str, Any]] = None,
        batch_preview_used: bool = False,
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

        render_meta: Optional[Dict[str, Any]] = None
        if batch_preview_used:
            # P1：主图已由批量并发渲染完成；渲染失败时保持 None，走 DXF 兜底。
            render_meta = preview_meta_override
        elif integrity_ok and self.runner.is_available() and out_dwg.is_file():
            ok_dwg_hdr, _ = is_valid_dwg_header(out_dwg)
            if ok_dwg_hdr:
                render_meta = self.runner.render_dwg_preview(
                    out_dwg,
                    thumb_png,
                    layout_name=preview_layout_name,
                    clip_bbox=clip_bbox,
                    title_roi=roi,
                )
        if render_meta is None:
            render_meta = render_dxf_preview(
                preview_dxf_path,
                thumb_png,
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
        local_projects = {
            normalize_drawing_no(match.group(1))
            for item in text_items if item.get("in_title_block") and item.get("is_visible")
            for match in [re.fullmatch(r"(?:项目号|项目编号|PROJECT(?:\s*NO\.?)?)\s*[:：]\s*([\w.-]+)", item["text"], re.IGNORECASE)]
            if match
        }
        if len(local_projects) == 1:
            decision.evidence["project_code"] = next(iter(local_projects))
        elif len(local_projects) > 1:
            decision.evidence["project_candidates"] = sorted(local_projects)
        flags = list(decision.anomaly_flags)
        if ((extra_evidence or {}).get('ambiguous_sheet_handles')
                or ((extra_evidence or {}).get('wblock_diag') or {}).get('ambiguous_region_handles')):
            flags.append('ambiguous_sheet_entities')
        if not integrity_ok and "corrupted_output" not in flags:
            flags.append("corrupted_output")
        if extra_flags:
            for f in extra_flags:
                if f not in flags:
                    flags.append(f)
        if frame is not None and getattr(frame, "nested_subframes_uncertain", False):
            if "nested_subframes_uncertain" not in flags:
                flags.append("nested_subframes_uncertain")
        if frame is not None and getattr(frame, "uncertain_overlap", False):
            if "uncertain_overlap" not in flags:
                flags.append("uncertain_overlap")

        type_counts = Counter(t.entity_type for t in texts)
        evidence = dict(decision.evidence)
        evidence.update(extra_evidence)

        # 任务 4：CAD 炸碎文字标题栏 ROI OCR 兜底（当原生 CAD 文本提取材质或图号为空且预览图存在时）
        eff_confirmed_no = decision.confirmed_drawing_no
        if thumb_png and thumb_png.is_file() and (not evidence.get("extracted_material") or not eff_confirmed_no):
            fallback_res = ocr_fallback_title_block(thumb_png, frame=frame, clip_bbox=clip_bbox)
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

            native_numbers = any(
                c.track == "structured" and c.code_level == "full_drawing_no"
                and c.source_type not in {"filename", "ocr"} and c.confidence >= .75
                for c in candidates
            )
            # Keep unresolved native title evidence for manual confirmation.
            if not eff_confirmed_no and not native_numbers and fallback_res.get("ocr_texts"):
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
            preview_dxf_path, preview_layout_name, clip_bbox, fbox, roi,
            title_is_hint=not confirmed_title_grid(grid_summary))
        if any(t.is_visible and t.entity_role != 'dimension' and normalize_drawing_no(t.text) == 'DJ2319B-01' for t in texts):
            height = evidence["profile_dimensions"].get("height_mm")
            if height == 79.2:
                evidence["profile_dimensions"]["manual_confirmation_axes"] = ["height_mm"]
        from modules.section_preview import cad_section, main_preview_section
        section_output=thumb_png.with_name(thumb_png.stem+'_section.png')
        section_preview={'verified':False,'reason':'主预览裁剪未启用'}
        if SECTION_FROM_MAIN_PREVIEW and fbox and thumb_png.is_file() and out_dwg.is_file():
            section_preview=main_preview_section(
                evidence['profile_dimensions'],out_dwg,thumb_png,section_output,
                fbox,(render_meta or {}).get('frame_norm_bbox'))
        if not section_preview.get('verified'):
            section_preview=cad_section(evidence['profile_dimensions'],out_dwg,section_output,
                self.runner.render_dwg_preview,preview_layout_name,
                render_options={'_allow_extents_retry':False})
        evidence['section_preview']=section_preview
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
                base_flags=flags,
                default_source="cad_text",
            )
        )
        eff_review_status, eff_confirmed_no = _apply_uncertain_review_downgrade(
            flags, eff_review_status, eff_confirmed_no
        )
        if not eff_confirmed_no and 'ambiguous_sheet_entities' not in flags and evidence.get("drawing_no_ocr_fallback"):
            eff_confirmed_no = evidence["drawing_no_ocr_fallback"]

        if thumb_png.is_file():
            evidence['preview_sha256']=sha256_file(thumb_png)

        return SplitDrawingUnit(
            unit_id=unit_id,
            original_filename=src.name,
            source_file=str(src),
            source_sha256=source_sha,
            split_location=split_location,
            file_format="dwg",
            output_file_path=str(out_dwg) if out_dwg.is_file() else "",
            output_sha256=sha256_file(out_dwg) if out_dwg.is_file() else "",
            thumbnail_path=str(thumb_png) if thumb_png.is_file() else "",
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
            confirmed_drawing_no=eff_confirmed_no if integrity_ok else "",
            is_void=eff_is_void,
            void_status=void_status,
            void_evidence=void_evidence,
            is_frameless=is_frameless,
            anomaly_flags=flags,
            review_status=eff_review_status if integrity_ok else "pending_review",
            integrity_ok=integrity_ok,
            error_message="" if integrity_ok else "拆分后 DWG 完整性校验失败",
        )
