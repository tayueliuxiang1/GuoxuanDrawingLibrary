"""独立只读 Reviewer（IndependentDrawingReviewer）与受限修复循环（run_bounded_repair）。

阶段 1 独立审校加固要点：
1. 严格裁决契约：仅允许 `completed | needs_human_review | partial_blocked | failed | needs_reconcile`，
   按单元与源文件独立归因裁决（单单元/单文件异常仅阻断对应单元，不再对整批无辜图纸一票否决；仅当批次级致命异常或全部单元阻断时整批 `failed`）；
   `run_bounded_repair` 绝不把 `needs_human_review` 或 `partial_blocked` 误判为 `REVIEW_PASSED`。
2. 独立原件检查：直接通过 `ezdxf` / `pymupdf`（及可选 DWG->DXF 独立导出器）重核源文件 SHA-256、页数/布局数、
   图框覆盖、空白页判定与裁切框对齐，拦截漏拆页、虚假空白过滤（如 `PDF:P99`）、计划外源文件与 S1 后原件篡改；
   无独立可读源路径的 DWG 强制转 `pending_review`。
3. 先独立重提再比对：直接从原件重新提取图号双轨候选（分开记录 `fused_preferred_no`、`top_single_candidate_no`、
   `pre_dedup_confirmed_no`、`structured_full_nos`、`semantic_clues`）、每页/裁切框 OCR 清晰度与多处材质出处
   （`MaterialObservation`），免疫 M3 JSON 声明篡改并识别声明不一致。
4. 独立重复分组与规则 B 材质审校：按 Reviewer 独立核验图号重新分组（校验同源 SHA-256、内容相似度、唯一主图与
   `shadow_unit_ids` <-> `canonical_unit_id` 双向闭环）；材质冲突在图号充分时允许图号 `auto_confirmed` 并保留多处
   `MaterialObservation` 与 `material_conflict` 告警，等价写法（如 `AL6005-T6` 与 `6005-T6`）归为同一规范材质并保留双方原始拼写。
5. 导出与台账磁盘一致性核对：严格解析 4 类导出清单，核验任务归属、路径安全、扩展名、单元集合、状态、磁盘 SHA-256
   与 SQLite `drawings` 记录一致性。
"""

from __future__ import annotations

from collections import Counter
import csv
import json
from pathlib import Path
import re
import tempfile
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import ezdxf
import numpy as np
import pymupdf

from core.agent.contracts import (
    IndependentUnitObservation,
    MaterialObservation,
    ReviewVerdict,
)
from core.agent.ledger import LocalFirstAgentLedger, canonical_json_hash
from core.config import AutoCADConfig
from core.database import DatabaseManager
from core.hashing import sha256_file, sha256_text
from core.rules.engineering_rule_engine import (
    CLASSIFICATION_CONFLICT,
    CLASSIFICATION_MATCH,
    CLASSIFICATION_MISSING,
    CLASSIFICATION_PARTIAL,
    CLASSIFICATION_UNCERTAIN,
    classify_material_collection,
    classify_material_pair,
)
from modules.autocad_bridge import AcCoreConsoleRunner
from modules.cad_parser import (
    ATTRIBUTE_SHEET_METHOD,
    ExtractedCadText,
    compute_cluster_min_gap,
    detect_frames_in_layout,
    detect_model_sheet_regions,
    extract_texts_from_layout,
    extract_vector_segments,
    safe_entity_bbox,
)
from modules.drawing_identity import (
    ALLOY_EXTRACT_RE,
    ALLOY_GRADE_RE,
    LABELED_STEEL_RE,
    LABEL_PATTERNS,
    _canonical_material_key,
    detect_void_markers,
    extract_candidate_from_filename,
    extract_candidates_from_text_items,
    normalize_drawing_no,
    resolve_drawing_identity,
)
from modules.dxf_splitter import (
    _bbox_intersects,
    _is_real_sheet_paper_layout,
    _point_in_bbox,
    _to_pre_text_item,
)
from modules.ocr_engine import LocalOcrEngine, compute_image_quality
from modules.pdf_parser import (
    detect_pdf_raster_frames,
    detect_pdf_title_block_candidates,
    detect_pdf_vector_frames,
    render_pdf_page_image,
)
from modules.spatial_index import reconstruct_title_block_grid
from modules.split_models import FrameBox, SplitBatchResult, SplitDrawingUnit

_PDF_PAGE_LOC_RE = re.compile(r"^PDF:P(\d+)(?:-P(\d+))?(?:#(?:Frame|F)\d+)?$", re.IGNORECASE)
_VALID_OUTPUT_EXTS = {".dwg", ".dxf", ".pdf"}


def _bbox_iou(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> float:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def classify_material_evidence(
    independent_variants: Any,
    declared_variants: Any = None,
) -> Dict[str, Any]:
    """对独立提取与 M3 声明材质做五态分类，避免把缺失/部分识别误判为冲突。

    分类优先级：任一侧存在明确冲突 => CONFLICT；否则存在 PARTIAL/UNCERTAIN/MISSING
    时按该状态归类；全部一致才为 MATCH。``conflict_kind`` 用于区分高风险牌号冲突
    与需人工确认的热处理状态冲突，二者不应共用同一阻断等级。
    """
    ind_raw = [str(x).strip() for x in (independent_variants or []) if str(x or "").strip()]
    dec_raw = [str(x).strip() for x in (declared_variants or []) if str(x or "").strip()]
    ind_res = classify_material_collection(ind_raw)
    dec_res = classify_material_collection(dec_raw)
    ind_primary = str(ind_res.get("preferred_material") or "")
    dec_primary = str(dec_res.get("preferred_material") or "")

    if dec_primary and ind_primary:
        pair_res = classify_material_pair(dec_primary, ind_primary)
    else:
        pair_res = {
            "classification": CLASSIFICATION_MISSING,
            "conflict_kind": None,
            "has_conflict": False,
            "preferred_value": dec_primary or ind_primary,
        }

    order = {
        CLASSIFICATION_MATCH: 1,
        CLASSIFICATION_MISSING: 2,
        CLASSIFICATION_UNCERTAIN: 3,
        CLASSIFICATION_PARTIAL: 4,
        CLASSIFICATION_CONFLICT: 5,
    }
    candidates = [str(ind_res.get("classification") or CLASSIFICATION_MISSING)]
    if dec_raw:
        candidates.append(str(dec_res.get("classification") or CLASSIFICATION_MISSING))
        candidates.append(str(pair_res.get("classification") or CLASSIFICATION_MISSING))
    classification = max(candidates, key=lambda c: order.get(c, 0))
    # CONFLICT 优先：牌号冲突高于热处理冲突；PARTIAL 低于任一真实冲突。
    conflict_kind = (
        ind_res.get("conflict_kind")
        or dec_res.get("conflict_kind")
        or pair_res.get("conflict_kind")
    )
    if conflict_kind == "alloy_conflict" or any(
        (res.get("conflict_kind") == "alloy_conflict") for res in (ind_res, dec_res, pair_res)
    ):
        conflict_kind = "alloy_conflict"

    return {
        "classification": classification,
        "has_conflict": classification == CLASSIFICATION_CONFLICT,
        "conflict_kind": conflict_kind,
        "independent": ind_res,
        "declared": dec_res,
        "comparison": pair_res,
        "independent_primary": ind_primary,
        "declared_primary": dec_primary,
    }


def is_high_risk_m3_discrepancy(message: str) -> bool:
    """区分必须阻断的高风险声明差异与仅转人工核对的差异。"""
    text = str(message or "")
    return (
        "声明图号" in text
        or "候选列表" in text
        or "候选集合" in text
        or "材质牌号冲突" in text
    )


class IndependentDrawingReviewer:
    """独立只读质量与安全审校器（绝不猜测图号、绝不修改原始或导出文件）。"""

    reviewer_id = "independent-drawing-reviewer@1.1.0"

    def __init__(
        self,
        db: DatabaseManager,
        ledger: LocalFirstAgentLedger,
        *,
        ocr_engine: Optional[LocalOcrEngine] = None,
        autocad_config: Optional[AutoCADConfig] = None,
        dxf_cache_resolver: Optional[Callable[[Path], Optional[Path]]] = None,
    ) -> None:
        self.db = db
        self.ledger = ledger
        self.ocr_engine = ocr_engine or LocalOcrEngine()
        self.autocad_runner = AcCoreConsoleRunner(autocad_config) if autocad_config else None
        self.dxf_cache_resolver = dxf_cache_resolver

    def review_batch(
        self,
        *,
        agent_task_id: str,
        planned_files: List[Dict[str, Any]],
        batch_result: SplitBatchResult,
        staged_mode: bool = False,
    ) -> ReviewVerdict:
        """执行完整独立审校。任何读取异常或契约损坏均输出结构化失败裁决，绝不放行。"""
        try:
            return self._review_batch_impl(
                agent_task_id=agent_task_id,
                planned_files=planned_files,
                batch_result=batch_result,
                staged_mode=staged_mode,
            )
        except Exception as exc:
            err_msg = f"独立审校器执行异常: {type(exc).__name__}: {exc}"
            return ReviewVerdict(
                passed=False,
                outcome="failed",
                reviewer_id=self.reviewer_id,
                needs_human_review=True,
                findings=[err_msg],
                blocking_reasons=[err_msg],
                unit_audit_summary={"total_units": len(batch_result.units), "exception": True},
                artifact_checks={"reviewer_exception": err_msg},
                unit_verdicts={
                    u.unit_id: {
                        "final_status": "review_blocked",
                        "confirmed_drawing_no": "",
                        "anomaly_flags": list(u.anomaly_flags),
                    }
                    for u in batch_result.units
                },
            )

    def _review_batch_impl(
        self,
        *,
        agent_task_id: str,
        planned_files: List[Dict[str, Any]],
        batch_result: SplitBatchResult,
        staged_mode: bool,
    ) -> ReviewVerdict:
        findings: List[str] = []
        blocking_reasons: List[str] = []
        has_failure = False
        batch_fatal_failure = False
        needs_human = False
        unit_blocking_reasons: Dict[str, List[str]] = {}

        units_by_src_resolved: Dict[str, List[SplitDrawingUnit]] = {}
        for _u in batch_result.units:
            if _u.source_file:
                units_by_src_resolved.setdefault(str(Path(_u.source_file).resolve()), []).append(_u)

        def _block_unit(uid: str, msg: str) -> None:
            nonlocal has_failure
            has_failure = True
            if msg not in blocking_reasons:
                blocking_reasons.append(msg)
            lst = unit_blocking_reasons.setdefault(uid, [])
            if msg not in lst:
                lst.append(msg)

        def _block_source_units(src_resolved: str, msg: str, *, fatal_if_empty: bool = True) -> None:
            nonlocal has_failure, batch_fatal_failure
            has_failure = True
            if msg not in blocking_reasons:
                blocking_reasons.append(msg)
            matched = units_by_src_resolved.get(src_resolved) or []
            if matched:
                for _mu in matched:
                    lst = unit_blocking_reasons.setdefault(_mu.unit_id, [])
                    if msg not in lst:
                        lst.append(msg)
            elif fatal_if_empty:
                batch_fatal_failure = True

        # 1. 检查账本中是否存在任何 unknown 步骤或 unknown 副作用
        has_unk, unk_reasons = self.ledger.has_unknown_state(agent_task_id)
        if has_unk:
            blocking_reasons.extend(unk_reasons)
            return ReviewVerdict(
                passed=False,
                outcome="needs_reconcile",
                reviewer_id=self.reviewer_id,
                needs_human_review=True,
                findings=unk_reasons,
                blocking_reasons=blocking_reasons,
                unit_audit_summary={"total_units": len(batch_result.units)},
                artifact_checks={"unknown_state_detected": True},
                unit_verdicts={
                    u.unit_id: {
                        "final_status": "needs_reconcile",
                        "confirmed_drawing_no": "",
                        "anomaly_flags": list(u.anomaly_flags),
                        "blocking_reasons": list(unk_reasons),
                    }
                    for u in batch_result.units
                },
            )

        # 2. 计划输入文件完整性、防计划外源文件、S1 后防篡改复算 SHA-256
        planned_by_path: Dict[str, Dict[str, Any]] = {}
        for f in planned_files:
            rp = str(Path(f["path"]).resolve())
            planned_by_path[rp] = f

        for u in batch_result.units:
            if not u.source_file:
                _block_unit(u.unit_id, f"单元 {u.unit_id} 缺少 source_file 字段")
                continue
            rp = str(Path(u.source_file).resolve())
            if rp not in planned_by_path:
                msg = f"未计划源文件拦截: 单元 {u.unit_id} 引用了不在执行计划中的源文件 {u.source_file}"
                _block_unit(u.unit_id, msg)
                findings.append(msg)

        for it in batch_result.filtered_pages_or_layouts:
            sf = it.get("source_file")
            if sf:
                rp = str(Path(sf).resolve())
                if rp not in planned_by_path:
                    msg = f"未计划源文件拦截: 过滤项 {it.get('location')} 引用了计划外源文件 {sf}"
                    _block_source_units(rp, msg, fatal_if_empty=True)
                    findings.append(msg)

        seen_sources = {str(Path(u.source_file).resolve()) for u in batch_result.units if u.source_file}
        filtered_sources = {
            str(Path(it["source_file"]).resolve())
            for it in batch_result.filtered_pages_or_layouts
            if it.get("source_file")
        }
        accounted_sources = seen_sources | filtered_sources

        for p_str, f_meta in planned_by_path.items():
            src_p = Path(p_str)
            if not src_p.is_file():
                msg = f"计划源文件已消失: {f_meta.get('filename', src_p.name)}"
                _block_source_units(p_str, msg, fatal_if_empty=True)
                findings.append(msg)
                continue
            actual_disk_sha = sha256_file(src_p)
            if actual_disk_sha != f_meta.get("sha256", ""):
                msg = (
                    f"源文件在 S1 后已发生变化: {src_p.name} "
                    f"expected={str(f_meta.get('sha256', ''))[:16]} actual={actual_disk_sha[:16]}"
                )
                _block_source_units(p_str, msg, fatal_if_empty=True)
                findings.append(msg)
            if p_str not in accounted_sources:
                has_failure = True
                batch_fatal_failure = True
                msg = f"输入引用遗漏: 计划文件 {f_meta.get('filename', src_p.name)} 未在拆分单元或过滤清单中出现"
                if msg not in blocking_reasons:
                    blocking_reasons.append(msg)
                findings.append(msg)

        for u in batch_result.units:
            if not u.source_file:
                continue
            p_resolved = str(Path(u.source_file).resolve())
            if p_resolved in planned_by_path:
                exp_sha = planned_by_path[p_resolved].get("sha256", "")
                if u.source_sha256 and exp_sha and u.source_sha256 != exp_sha:
                    msg = f"单元声明源文件哈希漂移: {u.original_filename} expected={exp_sha[:16]} actual={u.source_sha256[:16]}"
                    _block_unit(u.unit_id, msg)
                    findings.append(msg)

        # 3. 独立检查原件（页数/布局数、图框覆盖、空白页判定、裁切框对齐）并逐单元重提证据
        observations: Dict[str, IndependentUnitObservation] = {}
        cov_unit_failures: Dict[str, List[str]] = {}
        cov_source_failures: Dict[str, List[str]] = {}
        with tempfile.TemporaryDirectory(prefix="s2_ind_review_") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            cov_failures, cov_findings, ind_dxf_by_src = self._audit_sources_and_coverage(
                planned_by_path=planned_by_path,
                units=batch_result.units,
                filtered_items=batch_result.filtered_pages_or_layouts,
                tmp_dir=tmp_dir,
                unit_failures_out=cov_unit_failures,
                source_failures_out=cov_source_failures,
            )
            if cov_failures:
                for uid, msgs in cov_unit_failures.items():
                    for msg in msgs:
                        _block_unit(uid, msg)
                for p_str, msgs in cov_source_failures.items():
                    for msg in msgs:
                        _block_source_units(p_str, msg, fatal_if_empty=True)
                for msg in cov_failures:
                    if msg not in blocking_reasons:
                        has_failure = True
                        batch_fatal_failure = True
                        blocking_reasons.append(msg)
            findings.extend(cov_findings)

            for u in batch_result.units:
                obs = self._observe_unit_independently(
                    u=u,
                    ind_dxf_path=ind_dxf_by_src.get(str(Path(u.source_file).resolve())) if u.source_file else None,
                )
                observations[u.unit_id] = obs

        # 4. 逐单元核查候选、双轨证据、OCR 质量、材质规则 B 与 M3 声明一致性
        unit_verdicts: Dict[str, Dict[str, Any]] = {}
        corrupted_cnt = 0
        ocr_low_quality_cnt = 0
        frameless_uncertain_cnt = 0
        material_conflict_cnt = 0

        for u in batch_result.units:
            obs = observations[u.unit_id]
            ev = u.recognition_evidence or {}
            flags = list(u.anomaly_flags)

            # 4.1 损坏/失败单元严禁伪装成功
            if not u.integrity_ok or "corrupted_file" in flags:
                corrupted_cnt += 1
                needs_human = True
                msg = f"损坏/拆分失败单元拦截: {u.original_filename} [{u.split_location}] ({u.error_message or 'corrupted_file'})"
                _block_unit(u.unit_id, msg)
                findings.append(msg)
                unit_verdicts[u.unit_id] = {
                    "final_status": "review_blocked",
                    "confirmed_drawing_no": "",
                    "anomaly_flags": flags,
                    "independent_observation": obs.to_dict(),
                    "blocking_reasons": list(unit_blocking_reasons.get(u.unit_id) or [msg]),
                }
                continue

            # 4.2 先独立重提再比对：检测 M3 声明是否被篡改或与源提取冲突
            if obs.discrepancies:
                for d_msg in obs.discrepancies:
                    findings.append(f"[{u.unit_id}] {d_msg}")
                # 图号/候选声明篡改与明确牌号冲突属于高风险；热处理差异等仅转人工核对，不直接阻断。
                high_risk_discrepancies = [
                    d for d in obs.discrepancies if is_high_risk_m3_discrepancy(d)
                ]
                if high_risk_discrepancies and (
                    u.review_status == "auto_confirmed" or "声明图号" in " ".join(obs.discrepancies)
                    or "候选列表" in " ".join(obs.discrepancies)
                ):
                    for d_msg in high_risk_discrepancies:
                        _block_unit(u.unit_id, f"M3 声明与独立审校不一致 ({u.unit_id}): {d_msg}")

            # 4.3 检查声明级缺失/伪造门禁（缺候选、缺证据、仅文件名、仅语义前缀、未解候选冲突）
            if u.candidates is None or not isinstance(u.recognition_evidence, dict) or len(u.recognition_evidence) == 0:
                msg = f"证据链缺失: 单元 {u.unit_id} 缺少 candidates 或 recognition_evidence"
                _block_unit(u.unit_id, msg)
                findings.append(msg)

            if u.review_status == "auto_confirmed":
                if not u.confirmed_drawing_no or not u.candidates:
                    msg = f"安全红线违规: 单元 {u.unit_id} 缺少确认图号或候选列表却标记 auto_confirmed"
                    _block_unit(u.unit_id, msg)
                    findings.append(msg)
                elif not any(c.normalized_value == u.confirmed_drawing_no for c in u.candidates):
                    msg = f"安全红线违规: 单元 {u.unit_id} 确认图号 {u.confirmed_drawing_no} 不在 candidates 列表中"
                    _block_unit(u.unit_id, msg)
                    findings.append(msg)

            # 4.4 无独立可读源路径的 DWG 不得假装已完成内容独立核验，强制转人工审核
            if u.file_format.lower() == "dwg" and not obs.independent_read_available:
                if "dwg_no_independent_source_path" not in flags:
                    flags.append("dwg_no_independent_source_path")
                findings.append(
                    f"DWG 无独立可读源路径，已按阶段 1 策略转人工审核: {u.unit_id} ({u.original_filename})"
                )

            # 4.5 OCR 质量门禁（独立逐页/裁切框复算，即使 M3 删除 low_image_quality 也能检出）
            if obs.ocr_recheck.get("is_low_quality") or "low_image_quality" in flags:
                ocr_low_quality_cnt += 1
                if "low_image_quality" not in flags:
                    flags.append("low_image_quality")
                if u.review_status == "auto_confirmed" and not staged_mode:
                    msg = f"安全红线违规: 低质量模糊 OCR 单元 {u.unit_id} 未被质量门禁阻断"
                    _block_unit(u.unit_id, msg)
                    findings.append(msg)
                else:
                    findings.append(
                        f"OCR 质量门禁生效已转待审: {u.unit_id} (Laplacian={obs.ocr_recheck.get('laplacian_var')})"
                    )

            # 4.6 无框不确定簇 / 边界不确定
            if "frameless_uncertain" in flags or "uncertain_boundary" in flags:
                frameless_uncertain_cnt += 1
                if u.review_status == "auto_confirmed" and not staged_mode:
                    _block_unit(u.unit_id, f"安全红线违规: 边界/无框不确定单元 {u.unit_id} 不得自动确认")

            # 4.7 材质冲突规则 B（独立材质取证与告警）
            _zone_priority = {"title_block": 3, "attribute": 2, "body_text": 1, "technical_notes": 0}
            sorted_mat_obs = sorted(
                obs.material_observations,
                key=lambda m: _zone_priority.get(m.origin_zone, 0),
                reverse=True,
            )
            mat_obs_dicts = [m.to_dict() for m in obs.material_observations]
            mat_raw_variants = list(dict.fromkeys(m.raw_value for m in sorted_mat_obs if m.raw_value))
            mat_canon_variants = list(dict.fromkeys(m.canonical_value for m in sorted_mat_obs if m.canonical_value))
            primary_mat = mat_raw_variants[0] if mat_raw_variants else str(ev.get("extracted_material", ""))

            if obs.material_conflict:
                material_conflict_cnt += 1
                if "material_conflict" not in flags:
                    flags.append("material_conflict")
                detail_str = "; ".join(
                    f"{m.raw_value}@{m.origin_zone}({m.location})" for m in obs.material_observations
                )
                kind_cn = "牌号冲突" if obs.material_conflict_kind == "alloy_conflict" else "热处理状态差异"
                findings.append(
                    f"材质{kind_cn}警告 ({u.unit_id}): 检出多处不同规范材质 [{detail_str}]，请人工确认"
                )
            elif obs.material_classification == CLASSIFICATION_PARTIAL:
                findings.append(
                    f"材质部分一致提示 ({u.unit_id}): 原始拼写={mat_raw_variants} -> 规范材质={mat_canon_variants}，"
                    "保留已有完整材质并提示人工核对，不阻断审核"
                )
            elif obs.material_missing and not obs.void_detected:
                findings.append(f"材质缺失提示 ({u.unit_id}): 图纸未检出材质牌号信息，不判定为冲突")
            elif len(mat_raw_variants) > 1 and len(mat_canon_variants) == 1:
                # 等价写法（如 AL6005-T6 与 6005-T6）：不判为实质冲突，保留双方原始拼写
                findings.append(
                    f"等价材质写法归并 ({u.unit_id}): 原始拼写={mat_raw_variants} -> 规范材质={mat_canon_variants[0]}"
                )

            # 4.8 确定本单元单图独立裁决（未含跨单元去重前）
            is_void = obs.void_detected or u.is_void or ("void_drawing" in flags)
            if is_void:
                if "void_drawing" not in flags:
                    flags.append("void_drawing")
                if not obs.structured_full_nos and "missing_no" not in flags:
                    flags.append("missing_no")
                final_st = "void"
                confirmed_no = (
                    obs.pre_dedup_confirmed_no
                    if (obs.pre_dedup_confirmed_no and obs.pre_dedup_confirmed_no in obs.structured_full_nos)
                    else ""
                )
                findings.append(
                    f"合法作废图纸留痕 ({u.unit_id}): markers={obs.void_markers or ev.get('void_hits', [])}, no={confirmed_no or '(缺号作废)'}"
                )
            else:
                blocking_unit_flags = {
                    "missing_no",
                    "semantic_incomplete_no",
                    "only_filename_evidence",
                    "conflict_candidates",
                    "low_confidence",
                    "low_image_quality",
                    "frameless_uncertain",
                    "uncertain_boundary",
                    "ambiguous_sheet_entities",
                    "dwg_no_independent_source_path",
                }
                can_confirm_single = bool(
                    obs.independent_read_available
                    and obs.pre_dedup_confirmed_no
                    and obs.pre_dedup_confirmed_no in obs.structured_full_nos
                    and not obs.discrepancies
                    and not any(fl in blocking_unit_flags for fl in flags)
                )
                if can_confirm_single:
                    final_st = "auto_confirmed"
                    confirmed_no = obs.pre_dedup_confirmed_no
                else:
                    final_st = "pending_review"
                    confirmed_no = ""
                    # 确保对应阻断原因出现在 flags 中
                    if not obs.structured_full_nos and obs.semantic_clues and "semantic_incomplete_no" not in flags:
                        flags.append("semantic_incomplete_no")
                    if not obs.observed_candidates and "missing_no" not in flags:
                        flags.append("missing_no")

            unit_verdicts[u.unit_id] = {
                "final_status": final_st,
                "confirmed_drawing_no": confirmed_no,
                "anomaly_flags": flags,
                "material_observations": mat_obs_dicts,
                "material_variants": mat_raw_variants,
                "material_canonical_variants": mat_canon_variants,
                "material_conflict": obs.material_conflict,
                "material_classification": obs.material_classification,
                "material_conflict_kind": obs.material_conflict_kind,
                "material_missing": bool(obs.material_missing and not obs.void_detected),
                "extracted_material": primary_mat,
                "independent_observation": obs.to_dict(),
            }

        # 5. 按 Reviewer 独立核验图号重新分组执行跨单元重复与同源孪生核验（绝不轻信 M3 duplicate_role）
        dup_failures_by_unit: Dict[str, List[str]] = {}
        dup_failures, dup_findings, twin_primary_cnt, twin_shadow_cnt, cross_conflict_cnt = (
            self._audit_duplicates_independently(
                units=batch_result.units,
                observations=observations,
                unit_verdicts=unit_verdicts,
                staged_mode=staged_mode,
                dup_failures_by_unit=dup_failures_by_unit,
            )
        )
        if dup_failures:
            for uid, msgs in dup_failures_by_unit.items():
                for msg in msgs:
                    _block_unit(uid, msg)
            for msg in dup_failures:
                if msg not in blocking_reasons:
                    has_failure = True
                    batch_fatal_failure = True
                    blocking_reasons.append(msg)
        findings.extend(dup_findings)

        # 6. 非暂存模式下（已落盘批次），同步核验 4 类导出清单、路径安全、磁盘 SHA-256 与 SQLite 台账
        artifact_checks: Dict[str, Any] = {"staged_mode": staged_mode, "manifests_ok": True, "outputs_verified": 0}
        if not staged_mode:
            art_failures, art_info = self.verify_finalized_artifacts(
                agent_task_id=agent_task_id,
                batch_result=batch_result,
                expected_unit_verdicts=unit_verdicts,
            )
            artifact_checks.update(art_info)
            if art_failures:
                has_failure = True
                batch_fatal_failure = True
                for msg in art_failures:
                    if msg not in blocking_reasons:
                        blocking_reasons.append(msg)
                findings.extend(art_failures)

        # 7. 汇总最终裁决（按单元独立裁决；仅在批次级致命异常或全部单元均被阻断时整批 failed）
        if batch_fatal_failure:
            for uv in unit_verdicts.values():
                uv["final_status"] = "review_blocked"
                uv["confirmed_drawing_no"] = ""
                if not uv.get("blocking_reasons"):
                    uv["blocking_reasons"] = list(blocking_reasons)
        else:
            for uid, uv in unit_verdicts.items():
                u_reasons = unit_blocking_reasons.get(uid)
                if u_reasons:
                    uv["final_status"] = "review_blocked"
                    uv["confirmed_drawing_no"] = ""
                    uv["blocking_reasons"] = list(u_reasons)
                else:
                    uv["blocking_reasons"] = []

        auto_confirmed_cnt = sum(
            1 for uv in unit_verdicts.values() if uv.get("final_status") == "auto_confirmed"
        )
        pending_review_cnt = sum(
            1 for uv in unit_verdicts.values() if uv.get("final_status") in ("pending_review", "void")
        )
        blocked_cnt = sum(
            1 for uv in unit_verdicts.values() if uv.get("final_status") in ("review_blocked", "needs_reconcile")
        )
        passable_cnt = auto_confirmed_cnt + pending_review_cnt
        if pending_review_cnt > 0 or corrupted_cnt > 0 or blocked_cnt > 0:
            needs_human = True

        if not findings:
            findings.append("全部拆分单元通过独立原件复核、双轨证据链、材质规则 B 与输出 SHA-256 核验。")

        if has_failure or blocked_cnt > 0:
            passed = False
            needs_human = True
            if not batch_fatal_failure and passable_cnt > 0:
                outcome = "partial_blocked"
            else:
                outcome = "failed"
                for uv in unit_verdicts.values():
                    uv["final_status"] = "review_blocked"
                    uv["confirmed_drawing_no"] = ""
                    if not uv.get("blocking_reasons"):
                        uv["blocking_reasons"] = list(blocking_reasons)
        elif needs_human:
            outcome = "needs_human_review"
            passed = True
        else:
            outcome = "completed"
            passed = True

        summary = {
            "total_units": len(batch_result.units),
            "auto_confirmed_count": auto_confirmed_cnt,
            "pending_review_count": pending_review_cnt,
            "blocked_count": blocked_cnt,
            "passable_count": passable_cnt,
            "corrupted_count": corrupted_cnt,
            "twin_primary_count": twin_primary_cnt,
            "twin_shadow_count": twin_shadow_cnt,
            "cross_source_conflict_count": cross_conflict_cnt,
            "material_conflict_count": material_conflict_cnt,
            "ocr_low_quality_count": ocr_low_quality_cnt,
            "frameless_uncertain_count": frameless_uncertain_cnt,
            "filtered_count": len(batch_result.filtered_pages_or_layouts),
        }

        return ReviewVerdict(
            passed=passed,
            outcome=outcome,
            reviewer_id=self.reviewer_id,
            needs_human_review=needs_human,
            findings=findings,
            blocking_reasons=blocking_reasons,
            unit_audit_summary=summary,
            artifact_checks=artifact_checks,
            unit_verdicts=unit_verdicts,
        )

    def _audit_sources_and_coverage(
        self,
        *,
        planned_by_path: Dict[str, Dict[str, Any]],
        units: List[SplitDrawingUnit],
        filtered_items: List[Dict[str, Any]],
        tmp_dir: Path,
        unit_failures_out: Optional[Dict[str, List[str]]] = None,
        source_failures_out: Optional[Dict[str, List[str]]] = None,
    ) -> Tuple[List[str], List[str], Dict[str, Path]]:
        """独立打开原始 DXF / PDF（及可独立转换的 DWG）核对页数/布局数、图框覆盖、空白过滤与裁切框。"""
        failures: List[str] = []
        findings: List[str] = []
        ind_dxf_by_src: Dict[str, Path] = {}

        units_by_src: Dict[str, List[SplitDrawingUnit]] = {}
        for u in units:
            if u.source_file:
                units_by_src.setdefault(str(Path(u.source_file).resolve()), []).append(u)

        filtered_by_src: Dict[str, List[Dict[str, Any]]] = {}
        for it in filtered_items:
            if it.get("source_file"):
                filtered_by_src.setdefault(str(Path(it["source_file"]).resolve()), []).append(it)

        for p_str, f_meta in planned_by_path.items():
            src_path = Path(p_str)
            if not src_path.is_file():
                continue
            ext = src_path.suffix.lower()
            src_units = units_by_src.get(p_str, [])
            src_filtered = filtered_by_src.get(p_str, [])

            # 若文件本身已被拆分器正确判定为损坏文件，交由损坏单元逻辑统一阻断
            if src_units and all(not u.integrity_ok or "corrupted_file" in u.anomaly_flags for u in src_units):
                continue

            if ext == ".dwg":
                resolved_dxf: Optional[Path] = None
                if self.dxf_cache_resolver is not None:
                    cand = self.dxf_cache_resolver(src_path)
                    if cand is not None and Path(cand).is_file():
                        resolved_dxf = Path(cand).resolve()
                elif self.autocad_runner is not None and self.autocad_runner.is_available():
                    exported = tmp_dir / f"{src_path.stem}_ind.dxf"
                    diag = self.autocad_runner.inspect_and_export_dxf(src_path, exported)
                    if diag.ok and exported.is_file():
                        resolved_dxf = exported.resolve()

                if resolved_dxf is not None:
                    ind_dxf_by_src[p_str] = resolved_dxf
                    dxf_fails, dxf_finds = self._inspect_dxf_coverage(
                        dxf_path=resolved_dxf,
                        display_name=src_path.name,
                        src_units=src_units,
                        src_filtered=src_filtered,
                        src_key=p_str,
                        unit_failures_out=unit_failures_out,
                        source_failures_out=source_failures_out,
                    )
                    failures.extend(dxf_fails)
                    findings.extend(dxf_finds)
                else:
                    findings.append(f"DWG 无独立可读 DXF 源路径，跳过自动确认: {src_path.name}")
                continue

            if ext == ".dxf":
                ind_dxf_by_src[p_str] = src_path
                dxf_fails, dxf_finds = self._inspect_dxf_coverage(
                    dxf_path=src_path,
                    display_name=src_path.name,
                    src_units=src_units,
                    src_filtered=src_filtered,
                    src_key=p_str,
                    unit_failures_out=unit_failures_out,
                    source_failures_out=source_failures_out,
                )
                failures.extend(dxf_fails)
                findings.extend(dxf_finds)
            elif ext == ".pdf":
                pdf_fails, pdf_finds = self._inspect_pdf_coverage(
                    pdf_path=src_path,
                    src_units=src_units,
                    src_filtered=src_filtered,
                    src_key=p_str,
                    unit_failures_out=unit_failures_out,
                    source_failures_out=source_failures_out,
                )
                failures.extend(pdf_fails)
                findings.extend(pdf_finds)

        return failures, findings, ind_dxf_by_src

    def _inspect_dxf_coverage(
        self,
        *,
        dxf_path: Path,
        display_name: str,
        src_units: List[SplitDrawingUnit],
        src_filtered: List[Dict[str, Any]],
        src_key: str = "",
        unit_failures_out: Optional[Dict[str, List[str]]] = None,
        source_failures_out: Optional[Dict[str, List[str]]] = None,
    ) -> Tuple[List[str], List[str]]:
        failures: List[str] = []
        findings: List[str] = []
        eff_src_key = src_key or str(dxf_path.resolve())

        def _rec_src(msg: str) -> None:
            failures.append(msg)
            if source_failures_out is not None:
                source_failures_out.setdefault(eff_src_key, []).append(msg)

        def _rec_unit(uid: str, msg: str) -> None:
            failures.append(msg)
            if unit_failures_out is not None:
                unit_failures_out.setdefault(uid, []).append(msg)

        try:
            doc = ezdxf.readfile(str(dxf_path))
        except Exception as exc:
            _rec_src(f"独立打开 DXF 失败 ({display_name}): {type(exc).__name__}: {exc}")
            return failures, findings

        layout_names = {lay.name for lay in doc.layouts}

        # 校验 filtered_items 中的布局名与空白判定真实性
        for fit in src_filtered:
            loc = str(fit.get("location") or "")
            reason = str(fit.get("reason") or "")
            if loc.startswith("Layout:"):
                lname = loc.split(":", 1)[1]
                if lname not in layout_names:
                    _rec_src(f"DXF 虚假过滤布局 ({display_name}): 声明过滤 {loc} 但原件不存在该布局")
                    continue
                lay = doc.layouts.get(lname)
                if reason == "blank_layout" and len(lay) > 0:
                    _rec_src(f"DXF 虚假空白过滤 ({display_name}): {loc} 实际包含 {len(lay)} 个实体却被标记为空白")

        # 检查 PaperSpace 真实图纸布局是否漏拆
        real_paper_layouts: List[str] = []
        any_paper_active_vp = False
        for lay in doc.layouts:
            if lay.name == "Model":
                continue
            if len(lay) == 0:
                continue
            lay_frames = detect_frames_in_layout(lay, f"Layout:{lay.name}")
            lay_texts = extract_texts_from_layout(lay, doc=doc, include_dimensions=True, include_hidden=True)
            lay_segs = extract_vector_segments(lay, doc=doc, include_hidden=True)
            is_sheet, has_vp, _ = _is_real_sheet_paper_layout(lay, lay_frames, lay_texts, lay_segs)
            if is_sheet:
                real_paper_layouts.append(lay.name)
                any_paper_active_vp = any_paper_active_vp or has_vp
                expected_cnt = 1
                actual_cnt = sum(
                    1
                    for u in src_units
                    if u.split_location == f"Layout:{lay.name}"
                    or u.split_location.startswith(f"Layout:{lay.name}#")
                )
                if actual_cnt < expected_cnt:
                    _rec_src(
                        f"DXF 布局漏拆 ({display_name}): Layout:{lay.name} 应拆出 {expected_cnt} 单元，实际仅 {actual_cnt}"
                    )

        # 检查 ModelSpace 图框覆盖与裁切框对齐（与 dwg_splitter / dxf_splitter 共存策略保持一致）
        msp = doc.modelspace()
        if len(msp) > 0:
            msp_frames, msp_clusters = detect_model_sheet_regions(msp)
            msp_grid = None
            if real_paper_layouts and not msp_frames and not msp_clusters and not any_paper_active_vp:
                msp_texts_cov = extract_texts_from_layout(msp, doc=doc, include_dimensions=True, include_hidden=True)
                msp_segs_cov = extract_vector_segments(msp, doc=doc, include_hidden=True)
                msp_grid = reconstruct_title_block_grid(
                    msp_segs_cov,
                    [_to_pre_text_item(t) for t in msp_texts_cov],
                    frame_bbox=None,
                    label_pattern=LABEL_PATTERNS,
                    y_axis_up=True,
                )
            model_required = False
            if not real_paper_layouts:
                model_required = True
            elif len(msp_frames) >= 2 or len(msp_clusters) >= 2:
                model_required = True
            elif not any_paper_active_vp and (
                len(msp_frames) >= 1 or (msp_grid is not None and msp_grid.grid_found)
            ):
                model_required = True

            model_units = [
                u
                for u in src_units
                if u.split_location in ("Model", "ModelSpace")
                or u.split_location.startswith(("Model#", "ModelSpace#", "ModelSpace(", "Model("))
            ]
            if model_required and len(msp_frames) >= 1 and len(model_units) < len(msp_frames):
                _rec_src(
                    f"DXF 模型空间图框漏拆 ({display_name}): 独立检测到 {len(msp_frames)} 个图框，实际仅 {len(model_units)} 单元"
                )
            elif model_required and not msp_frames and len(msp_clusters) >= 2 and len(model_units) < len(msp_clusters):
                _rec_src(
                    f"DXF 模型空间无框簇漏拆 ({display_name}): 独立检测到 {len(msp_clusters)} 个无框簇，实际仅 {len(model_units)} 单元"
                )
            elif model_required and not model_units:
                _rec_src(f"DXF 模型空间漏拆 ({display_name}): ModelSpace 非空但未产出任何拆分单元")

            if msp_frames:
                det_boxes = [(f.x1, f.y1, f.x2, f.y2) for f in msp_frames]
                for u in model_units:
                    if u.frame_bbox is not None:
                        ubox = (u.frame_bbox.x1, u.frame_bbox.y1, u.frame_bbox.x2, u.frame_bbox.y2)
                        if ubox[2] <= ubox[0] or ubox[3] <= ubox[1]:
                            _rec_unit(u.unit_id, f"DXF 无效裁切框 ({display_name} {u.unit_id}): {ubox}")
                        elif not any(_bbox_iou(ubox, db) >= 0.45 for db in det_boxes):
                            _rec_unit(
                                u.unit_id,
                                f"DXF 裁切框明显错位 ({display_name} {u.unit_id}): {ubox} 未对齐任何独立检出图框",
                            )
            attribute_regions = [region for region in msp_clusters if region.detection_method == ATTRIBUTE_SHEET_METHOD]
            claimed = [unit for unit in model_units if unit.frame_bbox
                       and unit.frame_bbox.detection_method == ATTRIBUTE_SHEET_METHOD]
            if attribute_regions or claimed:
                matched = set()
                for unit in claimed:
                    frame = unit.frame_bbox
                    box = (frame.x1, frame.y1, frame.x2, frame.y2)
                    matches = [i for i, region in enumerate(attribute_regions)
                               if _bbox_iou(box, (region.x1, region.y1, region.x2, region.y2)) >= 0.95]
                    if not unit.is_frameless or len(matches) != 1 or matches[0] in matched:
                        _rec_unit(unit.unit_id, f"无图框资料块裁切范围不匹配或重复 ({display_name})")
                    else:
                        matched.add(matches[0])
                if len(matched) != len(attribute_regions):
                    _rec_src(f"无图框资料块分组未覆盖完整 ({display_name})")

        return failures, findings

    def _inspect_pdf_coverage(
        self,
        *,
        pdf_path: Path,
        src_units: List[SplitDrawingUnit],
        src_filtered: List[Dict[str, Any]],
        src_key: str = "",
        unit_failures_out: Optional[Dict[str, List[str]]] = None,
        source_failures_out: Optional[Dict[str, List[str]]] = None,
    ) -> Tuple[List[str], List[str]]:
        failures: List[str] = []
        findings: List[str] = []
        eff_src_key = src_key or str(pdf_path.resolve())

        def _rec_src(msg: str) -> None:
            failures.append(msg)
            if source_failures_out is not None:
                source_failures_out.setdefault(eff_src_key, []).append(msg)

        def _rec_unit(uid: str, msg: str) -> None:
            failures.append(msg)
            if unit_failures_out is not None:
                unit_failures_out.setdefault(uid, []).append(msg)

        try:
            doc = pymupdf.open(str(pdf_path))
        except Exception as exc:
            _rec_src(f"独立打开 PDF 失败 ({pdf_path.name}): {type(exc).__name__}: {exc}")
            return failures, findings

        try:
            total_pages = doc.page_count
            if total_pages <= 0:
                _rec_src(f"PDF 页数为 0 ({pdf_path.name})")
                return failures, findings

            covered_pages: Set[int] = set()
            units_by_page: Dict[int, List[SplitDrawingUnit]] = {}
            for u in src_units:
                m = _PDF_PAGE_LOC_RE.match((u.split_location or "").strip())
                if not m:
                    _rec_unit(u.unit_id, f"PDF 非法拆分定位 ({pdf_path.name} {u.unit_id}): {u.split_location!r}")
                    continue
                p_start = int(m.group(1))
                p_end = int(m.group(2) or p_start)
                if p_start < 1 or p_end > total_pages or p_end < p_start:
                    _rec_unit(
                        u.unit_id,
                        f"PDF 拆分页码越界 ({pdf_path.name} {u.unit_id}): {u.split_location} (总页数={total_pages})",
                    )
                    continue
                for pno in range(p_start, p_end + 1):
                    covered_pages.add(pno)
                    units_by_page.setdefault(pno, []).append(u)

            # 校验 filtered_items 中的页码合法性与空白/非图纸判定真实性
            for fit in src_filtered:
                loc = str(fit.get("location") or "").strip()
                reason = str(fit.get("reason") or "")
                m = _PDF_PAGE_LOC_RE.match(loc)
                if not m:
                    _rec_src(f"PDF 非法过滤定位 ({pdf_path.name}): {loc!r}")
                    continue
                p_start = int(m.group(1))
                p_end = int(m.group(2) or p_start)
                if p_start < 1 or p_end > total_pages or p_end < p_start:
                    _rec_src(
                        f"PDF 虚假过滤页码越界 ({pdf_path.name}): 声明过滤 {loc} 但文档共 {total_pages} 页"
                    )
                    continue
                for pno in range(p_start, p_end + 1):
                    page = doc[pno - 1]
                    ptext = page.get_text("text").strip()
                    has_imgs = len(page.get_images(full=False)) > 0
                    drawings_cnt = len(page.get_drawings())
                    if reason == "blank_page":
                        if ptext or drawings_cnt > 4:
                            _rec_src(
                                f"PDF 虚假空白过滤 ({pdf_path.name}): 第 {pno} 页实际包含文本/矢量图形却被标记为空白页"
                            )
                        elif has_imgs:
                            img = render_pdf_page_image(page, dpi=100)
                            if float(np.std(np.array(img))) >= 2.5:
                                _rec_src(
                                    f"PDF 虚假空白过滤 ({pdf_path.name}): 第 {pno} 页包含有效光栅图像却被标记为空白页"
                                )
                    elif reason == "non_drawing_page":
                        if any(k in ptext.upper() for k in ("图号", "图纸编号", "DWG NO", "DRAWING NO")) or drawings_cnt > 15:
                            _rec_src(
                                f"PDF 虚假非图纸过滤 ({pdf_path.name}): 第 {pno} 页包含图号关键词或密集矢量图元却被过滤"
                            )
                    covered_pages.add(pno)

            # 逐页核查是否存在漏拆页（如实际 2 页仅拆 1 页）
            missing_pages = sorted(set(range(1, total_pages + 1)) - covered_pages)
            if missing_pages:
                _rec_src(
                    f"PDF 漏拆页 ({pdf_path.name}): 第 {missing_pages} 页既未产出拆分单元也未进入合法过滤清单（总页数={total_pages}）"
                )

            # 逐页检查图框与裁切框对齐
            for pno, p_units in units_by_page.items():
                page = doc[pno - 1]
                prect = page.rect
                vec_frames, uncertain = detect_pdf_vector_frames(page, pno)
                det_frames = list(vec_frames)
                ptext = page.get_text("text").strip()
                has_imgs = len(page.get_images(full=False)) > 0
                if not det_frames and (len(ptext) < 12 and has_imgs):
                    p_img = render_pdf_page_image(page, dpi=150)
                    ras_frames, uncertain = detect_pdf_raster_frames(
                        np.array(p_img), float(prect.width), float(prect.height), pno
                    )
                    det_frames = list(ras_frames)

                if uncertain:
                    findings.append(
                        f"PDF 图框证据不确定，需人工核对 ({pdf_path.name} P{pno})"
                    )
                if not uncertain and len(det_frames) >= 2 and len(p_units) < len(det_frames):
                    _rec_src(
                        f"PDF 同页多图框漏拆 ({pdf_path.name} P{pno}): 独立检测到 {len(det_frames)} 个图框，实际仅 {len(p_units)} 单元"
                    )

                det_boxes = [(f.x1, f.y1, f.x2, f.y2) for f in det_frames] if not uncertain else []
                for u in p_units:
                    if u.frame_bbox is not None:
                        fb = u.frame_bbox
                        if (
                            fb.width <= 10.0
                            or fb.height <= 10.0
                            or fb.x1 < -5.0
                            or fb.y1 < -5.0
                            or fb.x2 > float(prect.width) + 5.0
                            or fb.y2 > float(prect.height) + 5.0
                        ):
                            _rec_unit(
                                u.unit_id,
                                f"PDF 裁切框越界或尺寸异常 ({pdf_path.name} P{pno} {u.unit_id}): "
                                f"bbox=({fb.x1:.1f},{fb.y1:.1f},{fb.x2:.1f},{fb.y2:.1f}), page=({prect.width:.1f}x{prect.height:.1f})",
                            )
                        elif det_boxes:
                            ubox = (fb.x1, fb.y1, fb.x2, fb.y2)
                            if not any(_bbox_iou(ubox, db) >= 0.45 for db in det_boxes):
                                _rec_unit(
                                    u.unit_id,
                                    f"PDF 裁切框明显错位 ({pdf_path.name} P{pno} {u.unit_id}): {ubox} 未对齐独立检出图框",
                                )
        finally:
            doc.close()

        return failures, findings

    def _observe_unit_independently(
        self,
        *,
        u: SplitDrawingUnit,
        ind_dxf_path: Optional[Path],
    ) -> IndependentUnitObservation:
        """从原件独立重新提取图号双轨候选、OCR 清晰度与材质出处证据，并与 M3 声明对比。"""
        src_path = Path(u.source_file).resolve() if u.source_file else Path()
        ext = src_path.suffix.lower() if u.source_file else f".{u.file_format.lower()}"
        ev = u.recognition_evidence or {}

        observed_items: List[Dict[str, Any]] = []
        dimension_texts: List[str] = []
        title_block_grid_dict: Optional[Dict[str, Any]] = None
        ocr_recheck: Dict[str, Any] = {"checked": False, "is_low_quality": False}
        independent_read_available = False

        if ext in (".dxf", ".dwg") and ind_dxf_path is not None and ind_dxf_path.is_file():
            independent_read_available = True
            doc = ezdxf.readfile(str(ind_dxf_path))
            loc = (u.split_location or "Model").strip()
            lay_name = loc.split("#", 1)[0]
            if lay_name.startswith("Layout:"):
                target_name = lay_name.split(":", 1)[1]
                lay = doc.layouts.get(target_name) if target_name in doc.layouts else doc.modelspace()
            else:
                lay = doc.modelspace()

            raw_cad_texts = extract_texts_from_layout(lay, doc=doc, include_dimensions=True, include_hidden=True)
            raw_cad_segs = extract_vector_segments(lay, doc=doc, include_hidden=True)
            if lay_name.startswith("Layout:") and not raw_cad_texts:
                raw_cad_texts = extract_texts_from_layout(
                    doc.modelspace(), doc=doc, include_dimensions=True, include_hidden=True
                )
                raw_cad_segs = extract_vector_segments(doc.modelspace(), doc=doc, include_hidden=True)

            fbox: Optional[Tuple[float, float, float, float]] = None
            if u.frame_bbox is not None:
                fbox = (u.frame_bbox.x1, u.frame_bbox.y1, u.frame_bbox.x2, u.frame_bbox.y2)

            tol_pt = 5.0 if u.is_frameless else 3.0
            filtered_cad: List[ExtractedCadText] = []
            for t in raw_cad_texts:
                if fbox is not None and not (
                    _point_in_bbox(t.x, t.y, fbox, tol=tol_pt) or _bbox_intersects(t.bbox, fbox, tol=0.5)
                ):
                    continue
                filtered_cad.append(t)
                if t.entity_role == "dimension":
                    dimension_texts.append(t.text)

            pre_items = [_to_pre_text_item(t) for t in filtered_cad]
            grid = reconstruct_title_block_grid(
                raw_cad_segs, pre_items, frame_bbox=fbox, label_pattern=LABEL_PATTERNS, y_axis_up=True
            )
            title_block_grid_dict = (
                grid.to_summary_dict() if hasattr(grid, "to_summary_dict") else None
            )
            in_grid_set = set(getattr(grid, "in_grid_item_indices", []) or [])

            roi_tuple: Optional[Tuple[float, float, float, float]] = None
            if getattr(grid, "grid_found", False) and getattr(grid, "grid_bbox", None) and len(grid.grid_bbox) == 4:
                gb = grid.grid_bbox
                roi_tuple = (float(gb[0]), float(gb[1]), float(gb[2]), float(gb[3]))
            elif fbox is not None:
                fw = max(1.0, fbox[2] - fbox[0])
                fh = max(1.0, fbox[3] - fbox[1])
                if fh > fw:
                    roi_tuple = (fbox[0], fbox[1], fbox[2], fbox[1] + 0.28 * fh)
                else:
                    roi_tuple = (fbox[2] - 0.52 * fw, fbox[1], fbox[2], fbox[1] + 0.28 * fh)

            for idx, (cad_t, it) in enumerate(zip(filtered_cad, pre_items)):
                it_copy = dict(it)
                if idx in in_grid_set:
                    it_copy["in_title_block"] = True
                elif roi_tuple is not None:
                    if _point_in_bbox(cad_t.x, cad_t.y, roi_tuple, tol=2.0) or _bbox_intersects(
                        cad_t.bbox, roi_tuple, tol=2.0
                    ):
                        it_copy["in_title_block"] = True
                observed_items.append(it_copy)

        elif ext == ".pdf" and src_path.is_file():
            independent_read_available = True
            doc = pymupdf.open(str(src_path))
            try:
                m = _PDF_PAGE_LOC_RE.match((u.split_location or "").strip())
                p_start = int(m.group(1)) if m else 1
                p_end = int(m.group(2) or p_start) if m else p_start
                p_start = max(1, min(p_start, doc.page_count))
                p_end = max(p_start, min(p_end, doc.page_count))

                fbox = (
                    (u.frame_bbox.x1, u.frame_bbox.y1, u.frame_bbox.x2, u.frame_bbox.y2)
                    if u.frame_bbox is not None
                    else None
                )

                for pno in range(p_start, p_end + 1):
                    page = doc[pno - 1]
                    prect = page.rect
                    pw, ph = float(prect.width), float(prect.height)
                    clip_rect = pymupdf.Rect(*fbox) if fbox is not None else prect

                    blocks = page.get_text("blocks", clip=clip_rect) or []
                    page_vec_texts: List[str] = []
                    for blk in blocks:
                        if len(blk) < 5:
                            continue
                        bx0, by0, bx1, by1, btxt = float(blk[0]), float(blk[1]), float(blk[2]), float(blk[3]), str(blk[4] or "").strip()
                        if not btxt:
                            continue
                        for line in btxt.splitlines():
                            lclean = line.strip()
                            if not lclean:
                                continue
                            page_vec_texts.append(lclean)
                            in_tb = (bx0 >= clip_rect.x0 + 0.50 * clip_rect.width) and (
                                by0 >= clip_rect.y0 + 0.60 * clip_rect.height
                            )
                            observed_items.append(
                                {
                                    "text": lclean,
                                    "source_type": "pdf_text",
                                    "tag": "",
                                    "x": round((bx0 + bx1) / 2.0, 2),
                                    "y": round((by0 + by1) / 2.0, 2),
                                    "bbox": [round(bx0, 2), round(by0, 2), round(bx1, 2), round(by1, 2)],
                                    "in_title_block": in_tb,
                                    "entity_role": "annotation",
                                    "is_visible": True,
                                    "page_no": pno,
                                }
                            )

                    has_imgs = len(page.get_images(full=False)) > 0
                    need_ocr_check = (
                        (len("".join(page_vec_texts).strip()) < 12 and has_imgs)
                        or u.recognition_method == "ocr"
                        or bool(ev.get("ocr_regions"))
                    )
                    if need_ocr_check:
                        page_img = render_pdf_page_image(page, dpi=150)
                        scale_x = page_img.width / max(1.0, pw)
                        scale_y = page_img.height / max(1.0, ph)
                        if fbox is not None:
                            cx0 = max(0, int(fbox[0] * scale_x))
                            cy0 = max(0, int(fbox[1] * scale_y))
                            cx1 = min(page_img.width, int(fbox[2] * scale_x))
                            cy1 = min(page_img.height, int(fbox[3] * scale_y))
                            unit_img = page_img.crop((cx0, cy0, max(cx0 + 10, cx1), max(cy0 + 10, cy1)))
                        else:
                            unit_img = page_img

                        # 优先定位标题栏 ROI 进行清晰度与 OCR 独立复核（detect_pdf_title_block_candidates 返回 PDF 坐标 "roi"）
                        rois = detect_pdf_title_block_candidates(
                            np.array(page_img),
                            pw,
                            ph,
                            frame=u.frame_bbox,
                            page_rotation=int(page.rotation % 360),
                            max_candidates=2,
                        )
                        candidate_crops: List[Tuple[Any, bool]] = []
                        for r_cand in rois[:2]:
                            if isinstance(r_cand.get("roi"), (list, tuple)) and len(r_cand["roi"]) == 4:
                                rx0_pt, ry0_pt, rx1_pt, ry1_pt = r_cand["roi"]
                                rx0 = max(0, int(rx0_pt * scale_x))
                                ry0 = max(0, int(ry0_pt * scale_y))
                                rx1 = min(page_img.width, max(rx0 + 10, int(rx1_pt * scale_x)))
                                ry1 = min(page_img.height, max(ry0 + 10, int(ry1_pt * scale_y)))
                                candidate_crops.append((page_img.crop((rx0, ry0, rx1, ry1)), True))
                        if not candidate_crops:
                            candidate_crops.append((unit_img, False))

                        primary_crop, primary_grid_verified = candidate_crops[0]
                        iq = compute_image_quality(primary_crop)
                        any_low_quality = bool(iq.get("is_low_quality", False))
                        ocr_recheck = {
                            "checked": True,
                            "page_no": pno,
                            "is_low_quality": any_low_quality,
                            "laplacian_var": iq.get("laplacian_var"),
                            "contrast_std": iq.get("contrast_std"),
                        }
                        # S2 证据复用：质量门禁已在本函数独立复算；当 S1 已产出完整可信的
                        # 页面 OCR 条目时，直接基于该证据执行独立规则复核，不再对同页重复
                        # 触发重型 OCR 推理。证据缺失/异常时才回退到下面的重新 OCR 路径。
                        s1_ocr_items = [
                            it for it in (ev.get("s1_ocr_items") or [])
                            if isinstance(it, dict)
                            and str(it.get("text", "")).strip()
                            and (
                                it.get("page_no") is None
                                or int(it.get("page_no")) == int(pno)
                            )
                        ]
                        s1_quality = ev.get("image_quality") or {}
                        s1_evidence_trusted = bool(
                            not any_low_quality
                            and s1_ocr_items
                            and not s1_quality.get("is_low_quality", False)
                        )
                        if s1_evidence_trusted:
                            for it in s1_ocr_items:
                                observed_items.append({
                                    "text": str(it.get("text", "")).strip(),
                                    "source_type": "ocr",
                                    "tag": it.get("tag", ""),
                                    "in_title_block": bool(it.get("in_title_block", True)),
                                    "entity_role": "annotation",
                                    "is_visible": True,
                                    "ocr_conf": float(it.get("ocr_conf", it.get("confidence", 0.85)) or 0.85),
                                    "ocr_grid_verified": bool(it.get("ocr_grid_verified", False)),
                                    "low_image_quality": False,
                                    "page_no": int(it.get("page_no", pno)),
                                })
                            ocr_recheck["reused_s1_evidence"] = True

                        if not s1_evidence_trusted and not any_low_quality and len("".join(page_vec_texts).strip()) < 12:
                            extracted_any_ocr = False
                            for c_img, grid_ok in candidate_crops:
                                c_iq = compute_image_quality(c_img)
                                if c_iq.get("is_low_quality", False):
                                    continue
                                ocr_res = self.ocr_engine.recognize_crop_multiorientation(c_img)
                                ocr_lines = ocr_res[0] if isinstance(ocr_res, tuple) else (ocr_res.get("lines") or [])
                                for line_item in ocr_lines:
                                    if isinstance(line_item, dict):
                                        otxt = str(line_item.get("text", "")).strip()
                                        oconf = float(line_item.get("confidence", line_item.get("conf", 0.85)))
                                    else:
                                        otxt = str(getattr(line_item, "text", "")).strip()
                                        oconf = float(getattr(line_item, "confidence", 0.85))
                                    if otxt:
                                        extracted_any_ocr = True
                                        observed_items.append(
                                            {
                                                "text": otxt,
                                                "source_type": "ocr",
                                                "tag": "",
                                                "in_title_block": True,
                                                "entity_role": "annotation",
                                                "is_visible": True,
                                                "ocr_conf": oconf,
                                                "ocr_grid_verified": grid_ok,
                                                "low_image_quality": False,
                                                "page_no": pno,
                                            }
                                        )
                            if not extracted_any_ocr and primary_grid_verified:
                                # 回退对整页/整框执行多方向 OCR 复查
                                fallback_res = self.ocr_engine.recognize_crop_multiorientation(unit_img)
                                fb_lines = fallback_res[0] if isinstance(fallback_res, tuple) else []
                                for line_item in fb_lines:
                                    otxt = str(getattr(line_item, "text", "")).strip()
                                    oconf = float(getattr(line_item, "confidence", 0.85))
                                    if otxt:
                                        observed_items.append(
                                            {
                                                "text": otxt,
                                                "source_type": "ocr",
                                                "tag": "",
                                                "in_title_block": True,
                                                "entity_role": "annotation",
                                                "is_visible": True,
                                                "ocr_conf": oconf,
                                                "ocr_grid_verified": False,
                                                "low_image_quality": False,
                                                "page_no": pno,
                                            }
                                        )
            finally:
                doc.close()

        # 若无法独立读取原件（如无独立 DXF 缓存的二进制 DWG），回退读取 M3 保留文本用于材质/作废审计
        if not independent_read_available:
            for rt in ev.get("raw_texts_preserved") or []:
                s_rt = str(rt).strip()
                if s_rt:
                    observed_items.append(
                        {
                            "text": s_rt,
                            "source_type": "fallback_evidence",
                            "in_title_block": False,
                            "entity_role": "annotation",
                            "is_visible": True,
                        }
                    )

        # 独立构建候选与裁决
        default_src_type = "cad_text" if ext in (".dxf", ".dwg") else "pdf_text"
        ind_candidates = extract_candidates_from_text_items(
            observed_items,
            default_source_type=default_src_type,
            title_block_grid=title_block_grid_dict,
            attribute_sheet=bool(independent_read_available and u.frame_bbox
                                 and u.frame_bbox.detection_method == ATTRIBUTE_SHEET_METHOD),
        )
        if src_path.is_file():
            fn_cand = extract_candidate_from_filename(src_path)
            if fn_cand is not None:
                ind_candidates.append(fn_cand)

        all_texts = [str(it.get("text", "")).strip() for it in observed_items if str(it.get("text", "")).strip()]
        vis_texts = [
            str(it.get("text", "")).strip()
            for it in observed_items
            if str(it.get("text", "")).strip() and bool(it.get("is_visible", True))
        ]
        void_markers = detect_void_markers(vis_texts)
        void_detected = len(void_markers) > 0

        ind_decision = resolve_drawing_identity(
            ind_candidates,
            all_texts=all_texts,
            visible_texts=vis_texts,
            text_items=observed_items,
            dimension_texts=dimension_texts,
            is_frameless=u.is_frameless,
            title_block_grid=title_block_grid_dict,
            frameless_cluster_gap_ok=bool(ev.get("frameless_cluster_gap_ok", True)),
            image_quality=ocr_recheck if ocr_recheck.get("checked") else None,
            ai_provider=None,
        )

        structured_full_nos = sorted(
            {
                c.normalized_value
                for c in ind_candidates
                if c.track == "structured" and c.code_level == "full_drawing_no" and c.source_type != "filename"
            }
        )
        semantic_clues = sorted(
            {c.normalized_value for c in ind_candidates if c.track == "semantic"}
        )
        top_single_no = (
            max(ind_candidates, key=lambda c: c.confidence).normalized_value if ind_candidates else ""
        )
        fused_pref_no = ind_decision.confirmed_drawing_no or str(
            ind_decision.evidence.get("top_candidate_no") or ""
        )
        pre_dedup_confirmed_no = (
            ind_decision.confirmed_drawing_no if ind_decision.review_status == "auto_confirmed" else ""
        )

        # 独立提取多处材质证据（MaterialObservation）
        mat_obs = self._extract_material_observations(
            items=observed_items,
            source_file=u.source_file,
            split_location=u.split_location,
        )
        canon_mats = list(dict.fromkeys(m.canonical_value for m in mat_obs if m.canonical_value))
        m3_mat_raw = [str(x).strip() for x in (ev.get("material_variants") or []) if str(x).strip()]
        mat_classification = classify_material_evidence(
            [m.raw_value for m in mat_obs if m.raw_value],
            m3_mat_raw,
        )
        material_conflict = bool(mat_classification["has_conflict"])
        material_conflict_kind = str(mat_classification["conflict_kind"] or "")
        material_missing = independent_read_available and (len(mat_obs) == 0)

        # 先独立重提再比对：检验 M3 声明是否被篡改或不一致
        discrepancies: List[str] = []
        if independent_read_available:
            if u.confirmed_drawing_no and u.confirmed_drawing_no not in structured_full_nos:
                discrepancies.append(
                    f"M3 声明图号 {u.confirmed_drawing_no!r} 未在原件结构化提取 {structured_full_nos} 中出现"
                )
            elif (
                u.confirmed_drawing_no
                and pre_dedup_confirmed_no
                and u.confirmed_drawing_no != pre_dedup_confirmed_no
            ):
                discrepancies.append(
                    f"M3 声明图号 {u.confirmed_drawing_no!r} 与独立首选图号 {pre_dedup_confirmed_no!r} 不一致"
                )

            m3_cand_nos = {c.normalized_value for c in (u.candidates or []) if c.normalized_value}
            if structured_full_nos and not m3_cand_nos:
                discrepancies.append("M3 候选列表为空，但原件独立提取出有效结构化图号")
            elif m3_cand_nos and structured_full_nos and not (m3_cand_nos & set(structured_full_nos)):
                discrepancies.append(
                    f"M3 候选集合 {sorted(m3_cand_nos)} 与原件独立结构化图号 {structured_full_nos} 完全不交"
                )

            # 材质差异仅保留 material_conflict/五态分类告警：图号充分时允许自动确认，
            # 高风险牌号冲突由统一入库门禁按 MAT-001 阻断，不在 S2 声明比对中重复阻断。

        return IndependentUnitObservation(
            unit_id=u.unit_id,
            source_file=u.source_file,
            source_sha256=u.source_sha256,
            split_location=u.split_location,
            file_format=u.file_format,
            independent_read_available=independent_read_available,
            observed_texts=observed_items[:120],
            observed_candidates=[c.to_dict() for c in ind_candidates],
            fused_preferred_no=fused_pref_no,
            top_single_candidate_no=top_single_no,
            pre_dedup_confirmed_no=pre_dedup_confirmed_no,
            structured_full_nos=structured_full_nos,
            semantic_clues=semantic_clues,
            ocr_recheck=ocr_recheck,
            material_observations=mat_obs,
            material_conflict=material_conflict,
            material_classification=str(mat_classification["classification"]),
            material_conflict_kind=material_conflict_kind,
            material_missing=material_missing,
            void_detected=void_detected,
            void_markers=void_markers,
            discrepancies=discrepancies,
        )

    @staticmethod
    def _extract_material_observations(
        *,
        items: List[Dict[str, Any]],
        source_file: str,
        split_location: str,
    ) -> List[MaterialObservation]:
        """提取带出处区域、原文片段与坐标/句柄的 MaterialObservation 列表（规则 B）。"""
        observations: List[MaterialObservation] = []
        seen_obs: Set[Tuple[str, str, str, str]] = set()

        for it in items:
            if str(it.get("entity_role", "annotation")).lower() == "dimension":
                continue
            if not bool(it.get("is_visible", True)):
                continue
            raw_text = str(it.get("text", "")).strip()
            if not raw_text:
                continue

            in_tb = bool(it.get("in_title_block", False))
            tag_up = str(it.get("tag", "")).strip().upper()
            is_mat_tag = tag_up in {"MAT", "MATERIAL", "材质", "材料", "牌号"}
            is_tech = any(k in raw_text for k in ("技术要求", "铝合金牌号", "化学成分", "执行标准", "未注"))

            if is_tech and not is_mat_tag:
                origin_zone = "technical_notes"
            elif in_tb or is_mat_tag:
                origin_zone = "title_block"
            else:
                origin_zone = "body_text"

            handle = str(it.get("handle") or "").strip()
            bbox = it.get("bbox")
            if handle:
                loc_ref = f"handle:{handle}"
            elif isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                loc_ref = f"bbox:{list(bbox)}"
            elif "x" in it and "y" in it and it["x"] is not None and it["y"] is not None:
                loc_ref = f"xy:({it['x']},{it['y']})"
            elif it.get("page_no"):
                loc_ref = f"page:{it['page_no']}"
            else:
                loc_ref = split_location

            matched_raws: List[str] = [m[1] for m in LABELED_STEEL_RE.finditer(raw_text)]
            m_lbl = re.search(
                r"(?:材质|材料|铝合金牌号及状态|牌号)\s*[:：]?\s*([A-Za-z]{0,4}[1-9]\d{3}[-－—–]?(?:[TtHh]\d+|[OoFf])?)",
                raw_text,
            )
            if m_lbl:
                cand_r = m_lbl.group(1).strip()
                norm_c = normalize_drawing_no(cand_r)
                if ALLOY_GRADE_RE.match(norm_c) or re.fullmatch(r"(?:AL)?[1-9]\d{3}", norm_c):
                    matched_raws.append(cand_r)

            for m_all in ALLOY_EXTRACT_RE.finditer(raw_text.upper()):
                cand_r = raw_text[m_all.start(1):m_all.end(1)].strip()
                norm_c = normalize_drawing_no(cand_r)
                if ALLOY_GRADE_RE.match(norm_c) and cand_r not in matched_raws:
                    matched_raws.append(cand_r)

            for r_val in matched_raws:
                c_val = _canonical_material_key(r_val)
                key = (r_val, origin_zone, loc_ref, raw_text[:60])
                if key in seen_obs:
                    continue
                seen_obs.add(key)
                observations.append(
                    MaterialObservation(
                        raw_value=r_val,
                        canonical_value=c_val,
                        source_file=source_file,
                        location=split_location,
                        origin_zone=origin_zone,
                        quote=raw_text[:120],
                        bbox_or_handle=loc_ref,
                    )
                )

        return observations

    def _audit_duplicates_independently(
        self,
        *,
        units: List[SplitDrawingUnit],
        observations: Dict[str, IndependentUnitObservation],
        unit_verdicts: Dict[str, Dict[str, Any]],
        staged_mode: bool,
        dup_failures_by_unit: Optional[Dict[str, List[str]]] = None,
    ) -> Tuple[List[str], List[str], int, int, int]:
        """忽略 M3 重复标签，纯粹按独立核验图号重新分组核查同源孪生与跨源冲突。"""
        failures: List[str] = []
        findings: List[str] = []
        twin_primary_cnt = 0
        twin_shadow_cnt = 0
        cross_conflict_cnt = 0

        def _rec_dup_fail(uid: str, msg: str) -> None:
            failures.append(msg)
            if dup_failures_by_unit is not None:
                lst = dup_failures_by_unit.setdefault(uid, [])
                if msg not in lst:
                    lst.append(msg)

        by_id: Dict[str, SplitDrawingUnit] = {u.unit_id: u for u in units}
        from modules.drawing_file_role import drawing_file_role
        groups = {}

        for u in units:
            if not u.integrity_ok or "corrupted_file" in u.anomaly_flags:
                continue
            obs = observations[u.unit_id]
            uv = unit_verdicts[u.unit_id]
            if uv.get("final_status") == "void" or obs.void_detected:
                continue
            key_no = (
                obs.pre_dedup_confirmed_no
                or obs.fused_preferred_no
                or u.confirmed_drawing_no
            ).strip()
            if key_no:
                role=drawing_file_role(u,independent=True)
                uv['independent_file_role']=role
                groups.setdefault((key_no,role), []).append(u)

        # 首先检查非重号单元是否存在孤立的 broken duplicate 指针
        for u in units:
            ev = u.recognition_evidence or {}
            can_id = str(ev.get("canonical_unit_id") or "").strip()
            if can_id and can_id not in by_id:
                _rec_dup_fail(u.unit_id, f"重复指针损坏 ({u.unit_id}): canonical_unit_id={can_id!r} 指向不存在的单元")
            for sid in ev.get("shadow_unit_ids") or []:
                if sid not in by_id:
                    _rec_dup_fail(u.unit_id, f"重复指针损坏 ({u.unit_id}): shadow_unit_ids 包含不存在的单元 {sid!r}")

        for (dup_no, _role), group in groups.items():
            if len(group) < 2:
                continue

            # 计算每份单元的独立文本集合与完整度
            fps: Dict[str, Dict[str, Any]] = {}
            for u in group:
                obs = observations[u.unit_id]
                ev = u.recognition_evidence or {}
                txt_set = {
                    str(it.get("text", "")).strip()
                    for it in obs.observed_texts
                    if str(it.get("text", "")).strip() and str(it.get("entity_role", "")) != "dimension"
                }
                if not txt_set:
                    txt_set = {
                        str(x).strip()
                        for x in (ev.get("raw_texts_preserved") or [])
                        if str(x).strip()
                    }
                ent_cnt = int(ev.get("wblock_handles_count") or ev.get("entity_count") or 0)
                txt_cnt = len(txt_set)
                dim_cnt = len(ev.get("dimension_texts") or [])
                area = round(u.frame_bbox.width * u.frame_bbox.height, 2) if u.frame_bbox else 0.0
                fps[u.unit_id] = {
                    "text_set": txt_set,
                    "entity_count": ent_cnt,
                    "text_count": txt_cnt,
                    "dim_count": dim_cnt,
                    "frame_area": area,
                }

            all_have_sha = all(bool((u.source_sha256 or "").strip()) for u in group)
            distinct_shas = {(u.source_sha256 or "").strip() for u in group if (u.source_sha256 or "").strip()}
            same_source = all_have_sha and len(distinct_shas) == 1

            min_jacc = 1.0
            min_area_ratio = 1.0
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    fi = fps[group[i].unit_id]
                    fj = fps[group[j].unit_id]
                    jc = _jaccard(fi["text_set"], fj["text_set"])
                    if jc < min_jacc:
                        min_jacc = jc
                    ai, aj = fi["frame_area"], fj["frame_area"]
                    if ai > 0 and aj > 0:
                        ar = min(ai, aj) / max(ai, aj)
                        if ar < min_area_ratio:
                            min_area_ratio = ar

            eligible_primaries = [
                u
                for u in group
                if unit_verdicts[u.unit_id]["final_status"] == "auto_confirmed"
                and unit_verdicts[u.unit_id]["confirmed_drawing_no"] == dup_no
            ]

            is_same_source_twin = bool(
                same_source
                and len(eligible_primaries) >= 1
                and min_jacc >= 0.85
                and min_area_ratio >= 0.85
            )

            if is_same_source_twin:
                primary = max(
                    eligible_primaries,
                    key=lambda u: (
                        fps[u.unit_id]["entity_count"],
                        fps[u.unit_id]["text_count"],
                        fps[u.unit_id]["dim_count"],
                        round(u.confidence, 4),
                        fps[u.unit_id]["frame_area"],
                    ),
                )
                shadows = [u for u in group if u.unit_id != primary.unit_id]
                twin_primary_cnt += 1
                twin_shadow_cnt += len(shadows)

                p_uv = unit_verdicts[primary.unit_id]
                p_uv["final_status"] = "auto_confirmed"
                p_uv["confirmed_drawing_no"] = dup_no
                p_uv["duplicate_role"] = "primary_canonical"
                p_uv["shadow_unit_ids"] = [s.unit_id for s in shadows]
                if "duplicate_twin_present" not in p_uv["anomaly_flags"]:
                    p_uv["anomaly_flags"].append("duplicate_twin_present")

                for s in shadows:
                    s_uv = unit_verdicts[s.unit_id]
                    s_uv["final_status"] = "pending_review"
                    s_uv["confirmed_drawing_no"] = ""
                    s_uv["duplicate_role"] = "shadow_duplicate"
                    s_uv["canonical_unit_id"] = primary.unit_id
                    if "duplicate_no" not in s_uv["anomaly_flags"]:
                        s_uv["anomaly_flags"].append("duplicate_no")

                # 在非暂存模式（已落盘结果审计）下，检查 M3 是否违反唯一主图或双向引用闭环
                if not staged_mode:
                    confirmed_in_m3 = [u for u in group if u.review_status == "auto_confirmed"]
                    if len(confirmed_in_m3) != 1 or confirmed_in_m3[0].unit_id != primary.unit_id:
                        msg = f"同源孪生唯一主图违规 ({dup_no}): 期望主图 {primary.unit_id}，实际确认={[u.unit_id for u in confirmed_in_m3]}"
                        for gu in group:
                            _rec_dup_fail(gu.unit_id, msg)
                    p_ev = primary.recognition_evidence or {}
                    if sorted(p_ev.get("shadow_unit_ids") or []) != sorted(s.unit_id for s in shadows):
                        msg = (
                            f"同源孪生主图 shadow_unit_ids 不匹配 ({primary.unit_id}): "
                            f"actual={p_ev.get('shadow_unit_ids')} expected={[s.unit_id for s in shadows]}"
                        )
                        for gu in group:
                            _rec_dup_fail(gu.unit_id, msg)
                    for s in shadows:
                        s_ev = s.recognition_evidence or {}
                        if s.review_status != "pending_review" or s.confirmed_drawing_no != "":
                            _rec_dup_fail(s.unit_id, f"同源孪生影子图未转待审: {s.unit_id}")
                        if s_ev.get("canonical_unit_id") != primary.unit_id:
                            _rec_dup_fail(
                                s.unit_id,
                                f"同源孪生影子图 canonical_unit_id 断裂 ({s.unit_id}): "
                                f"actual={s_ev.get('canonical_unit_id')!r} expected={primary.unit_id!r}",
                            )

                findings.append(
                    f"独立重号分组确认同源孪生 ({dup_no}): 主图={primary.unit_id}, 影子={[s.unit_id for s in shadows]}"
                )
            else:
                # 跨来源重号 / 缺失 source_sha256 / 异内容重号：全组强制降级 pending_review
                cross_conflict_cnt += len(group)
                for u in group:
                    uv = unit_verdicts[u.unit_id]
                    uv["final_status"] = "pending_review"
                    uv["confirmed_drawing_no"] = ""
                    uv["duplicate_role"] = "conflict_duplicate"
                    if "duplicate_no" not in uv["anomaly_flags"]:
                        uv["anomaly_flags"].append("duplicate_no")

                    if u.review_status == "auto_confirmed":
                        _rec_dup_fail(
                            u.unit_id,
                            f"安全红线违规: 跨源/异内容/缺源哈希重号单元 {u.unit_id} ({dup_no}) 声明 auto_confirmed，已拦截进入人工审核",
                        )

                reason_tag = (
                    "缺失source_sha256"
                    if not all_have_sha
                    else ("跨来源重号" if len(distinct_shas) > 1 else f"异内容重号(Jaccard={min_jacc:.2f})")
                )
                findings.append(
                    f"独立重号分组拦截冲突 ({dup_no}, {reason_tag}): 全部 {len(group)} 单元转 pending_review"
                )

        return failures, findings, twin_primary_cnt, twin_shadow_cnt, cross_conflict_cnt

    def verify_finalized_artifacts(
        self,
        *,
        agent_task_id: str,
        batch_result: SplitBatchResult,
        expected_unit_verdicts: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Tuple[List[str], Dict[str, Any]]:
        """严格解析 4 类导出清单并核验路径安全、扩展名、单元集合、磁盘 SHA-256 与 SQLite 台账一致性。"""
        failures: List[str] = []
        info: Dict[str, Any] = {"manifests_ok": True, "outputs_verified": 0, "db_rows_verified": 0}

        run_dir = Path(batch_result.run_dir).resolve() if batch_result.run_dir else None
        if run_dir is None or not run_dir.is_dir():
            failures.append(f"运行目录不存在: {batch_result.run_dir}")
            info["manifests_ok"] = False
            return failures, info

        expected_m3_task_id = batch_result.task_id
        expected_unit_ids = {u.unit_id for u in batch_result.units}

        # 1. 核查 4 类清单文件存在性与严格解析
        for label, m_path_str in (
            ("split_manifest.csv", batch_result.manifest_csv_path),
            ("recognition_results.json", batch_result.recognition_json_path),
            ("anomaly_report.json", batch_result.anomaly_report_path),
            ("sha256_manifest.json", batch_result.sha256_manifest_path),
        ):
            mp = Path(m_path_str) if m_path_str else None
            if not mp or not mp.is_file():
                failures.append(f"导出契约缺失: {label}")
                info["manifests_ok"] = False

        # 1.1 解析 split_manifest.csv
        csv_rows_by_uid: Dict[str, Dict[str, str]] = {}
        if batch_result.manifest_csv_path and Path(batch_result.manifest_csv_path).is_file():
            try:
                with Path(batch_result.manifest_csv_path).open("r", encoding="utf-8-sig", newline="") as f:
                    reader = csv.DictReader(f)
                    req_cols = {
                        "unit_id",
                        "source_file",
                        "split_location",
                        "confirmed_drawing_no",
                        "review_status",
                        "output_file_path",
                        "source_sha256",
                        "output_sha256",
                    }
                    if not reader.fieldnames or not req_cols.issubset(set(reader.fieldnames)):
                        failures.append(f"split_manifest.csv 表头缺失必要字段: {reader.fieldnames}")
                        info["manifests_ok"] = False
                    else:
                        for row in reader:
                            uid = str(row.get("unit_id") or "").strip()
                            if uid in csv_rows_by_uid:
                                failures.append(f"split_manifest.csv 存在重复 unit_id: {uid}")
                            csv_rows_by_uid[uid] = row
                if set(csv_rows_by_uid.keys()) != expected_unit_ids:
                    failures.append(
                        f"split_manifest.csv 单元集合不匹配: csv={sorted(csv_rows_by_uid.keys())} vs expected={sorted(expected_unit_ids)}"
                    )
                    info["manifests_ok"] = False
            except Exception as exc:
                failures.append(f"split_manifest.csv 解析损坏: {type(exc).__name__}: {exc}")
                info["manifests_ok"] = False

        # 1.2 解析 recognition_results.json
        if batch_result.recognition_json_path and Path(batch_result.recognition_json_path).is_file():
            try:
                rec_doc = json.loads(Path(batch_result.recognition_json_path).read_text(encoding="utf-8"))
                if not isinstance(rec_doc, dict) or not rec_doc:
                    failures.append("recognition_results.json 为空对象或非 JSON 对象")
                    info["manifests_ok"] = False
                else:
                    if expected_m3_task_id and rec_doc.get("task_id") != expected_m3_task_id:
                        failures.append(
                            f"recognition_results.json 跨批次 task_id 污染: actual={rec_doc.get('task_id')!r} expected={expected_m3_task_id!r}"
                        )
                    rec_units = rec_doc.get("units")
                    if not isinstance(rec_units, list):
                        failures.append("recognition_results.json 缺少 units 列表")
                        info["manifests_ok"] = False
                    else:
                        rec_uids = {str(x.get("unit_id") or "") for x in rec_units if isinstance(x, dict)}
                        if rec_uids != expected_unit_ids:
                            failures.append(
                                f"recognition_results.json 单元集合不匹配: actual={sorted(rec_uids)} vs expected={sorted(expected_unit_ids)}"
                            )
                            info["manifests_ok"] = False
            except Exception as exc:
                failures.append(f"recognition_results.json JSON 解析损坏: {type(exc).__name__}: {exc}")
                info["manifests_ok"] = False

        # 1.3 解析 anomaly_report.json
        if batch_result.anomaly_report_path and Path(batch_result.anomaly_report_path).is_file():
            try:
                anom_doc = json.loads(Path(batch_result.anomaly_report_path).read_text(encoding="utf-8"))
                if not isinstance(anom_doc, dict) or not anom_doc or "anomalies" not in anom_doc:
                    failures.append("anomaly_report.json 为空对象或缺少 anomalies 字段")
                    info["manifests_ok"] = False
                else:
                    if expected_m3_task_id and anom_doc.get("task_id") != expected_m3_task_id:
                        failures.append(
                            f"anomaly_report.json 跨批次 task_id 污染: actual={anom_doc.get('task_id')!r} expected={expected_m3_task_id!r}"
                        )
                    anom_list = anom_doc.get("anomalies")
                    if not isinstance(anom_list, list):
                        failures.append("anomaly_report.json anomalies 非列表")
                        info["manifests_ok"] = False
                    else:
                        reported_anom_uids = {
                            str(a.get("unit_id") or "") for a in anom_list if isinstance(a, dict)
                        }
                        for u in batch_result.units:
                            if (u.anomaly_flags or not u.integrity_ok or u.review_status != "auto_confirmed") and u.unit_id not in reported_anom_uids:
                                failures.append(f"anomaly_report.json 遗漏待审/异常单元: {u.unit_id}")
            except Exception as exc:
                failures.append(f"anomaly_report.json JSON 解析损坏: {type(exc).__name__}: {exc}")
                info["manifests_ok"] = False

        # 1.4 解析 sha256_manifest.json
        sha_manifest_sources: Dict[str, str] = {}
        sha_manifest_outputs: Dict[str, str] = {}
        if batch_result.sha256_manifest_path and Path(batch_result.sha256_manifest_path).is_file():
            try:
                sha_doc = json.loads(Path(batch_result.sha256_manifest_path).read_text(encoding="utf-8"))
                if not isinstance(sha_doc, dict) or not sha_doc or "outputs" not in sha_doc or "sources" not in sha_doc:
                    failures.append("sha256_manifest.json 为空对象或缺少 sources/outputs 字段")
                    info["manifests_ok"] = False
                else:
                    if expected_m3_task_id and sha_doc.get("task_id") != expected_m3_task_id:
                        failures.append(
                            f"sha256_manifest.json 跨批次 task_id 污染: actual={sha_doc.get('task_id')!r} expected={expected_m3_task_id!r}"
                        )
                    if not isinstance(sha_doc.get("sources"), dict) or not isinstance(sha_doc.get("outputs"), dict):
                        failures.append("sha256_manifest.json sources/outputs 类型非法")
                        info["manifests_ok"] = False
                    else:
                        sha_manifest_sources = {
                            str(Path(k).resolve()): str(v) for k, v in sha_doc["sources"].items() if k
                        }
                        sha_manifest_outputs = {
                            str(Path(k).resolve()): str(v) for k, v in sha_doc["outputs"].items() if k
                        }
            except Exception as exc:
                failures.append(f"sha256_manifest.json JSON 解析损坏: {type(exc).__name__}: {exc}")
                info["manifests_ok"] = False

        # 2. 逐单元核对输出文件路径安全、扩展名、目录归属、磁盘 SHA-256 与 CSV/Manifest 一致性
        confirmed_dir = (run_dir / "confirmed").resolve()
        pending_dir = (run_dir / "pending").resolve()
        blocked_dir = (run_dir / "blocked").resolve()

        for u in batch_result.units:
            if u.source_file and sha_manifest_sources:
                src_res = str(Path(u.source_file).resolve())
                if src_res not in sha_manifest_sources:
                    failures.append(f"sha256_manifest.json 缺少源文件哈希条目: {u.source_file}")
                elif u.source_sha256 and sha_manifest_sources[src_res] != u.source_sha256:
                    failures.append(f"sha256_manifest.json 源文件哈希不匹配: {u.original_filename}")

            if expected_unit_verdicts and u.unit_id in expected_unit_verdicts:
                exp_uv = expected_unit_verdicts[u.unit_id]
                # S2 在 staged 阶段给出的重号主/影裁决，可能早于 M3 最终重号冲突降级。
                # YB6.35 这类跨源/异内容重号在最终落盘后必须是 pending_review 且图号留空，
                # 不能用过期 verdict 把整批图纸锁成 review_blocked。
                if (
                    exp_uv.get("final_status") == "auto_confirmed"
                    and u.review_status == "pending_review"
                    and not u.confirmed_drawing_no
                    and "duplicate_no" in (u.anomaly_flags or [])
                ):
                    exp_uv = dict(exp_uv)
                    exp_uv["final_status"] = "pending_review"
                    exp_uv["confirmed_drawing_no"] = ""
                if u.review_status != exp_uv.get("final_status"):
                    failures.append(
                        f"最终状态与 S2 裁决不一致 ({u.unit_id}): actual={u.review_status} expected={exp_uv.get('final_status')}"
                    )
                if u.confirmed_drawing_no != exp_uv.get("confirmed_drawing_no"):
                    failures.append(
                        f"最终确认图号与 S2 裁决不一致 ({u.unit_id}): actual={u.confirmed_drawing_no!r} expected={exp_uv.get('confirmed_drawing_no')!r}"
                    )

            if u.unit_id in csv_rows_by_uid:
                crow = csv_rows_by_uid[u.unit_id]
                if crow.get("review_status") != u.review_status or crow.get("confirmed_drawing_no") != u.confirmed_drawing_no:
                    failures.append(
                        f"split_manifest.csv 状态/图号与单元不一致 ({u.unit_id}): "
                        f"csv=({crow.get('review_status')},{crow.get('confirmed_drawing_no')}) vs unit=({u.review_status},{u.confirmed_drawing_no})"
                    )

            if u.output_file_path:
                op = Path(u.output_file_path)
                if not op.is_file():
                    failures.append(f"拆分输出文件缺失: {u.unit_id} -> {op}")
                    continue
                op_res = op.resolve()
                if not op_res.is_relative_to(run_dir):
                    failures.append(f"输出文件路径越界(不在运行目录内): {u.unit_id} -> {op_res}")
                if op_res.suffix.lower() not in _VALID_OUTPUT_EXTS:
                    failures.append(f"输出文件扩展名非法: {u.unit_id} -> {op_res.name}")
                if op_res.stat().st_size <= 0:
                    failures.append(f"输出文件为空字节(0B): {u.unit_id} -> {op_res.name}")

                if u.review_status == "auto_confirmed" and not op_res.is_relative_to(confirmed_dir):
                    failures.append(f"已确认单元输出未落入 confirmed/ 目录: {u.unit_id} -> {op_res}")
                elif u.review_status in ("pending_review", "void") and not op_res.is_relative_to(pending_dir):
                    failures.append(f"待审/作废单元输出未落入 pending/ 目录: {u.unit_id} -> {op_res}")
                elif u.review_status in ("review_blocked", "needs_reconcile") and not op_res.is_relative_to(blocked_dir):
                    failures.append(f"审校阻断单元输出未落入 blocked/ 目录: {u.unit_id} -> {op_res}")

                disk_sha = sha256_file(op_res)
                if not u.output_sha256 or disk_sha != u.output_sha256:
                    failures.append(f"输出文件 SHA-256 篡改/不匹配: {op_res.name}")
                elif sha_manifest_outputs is not None:
                    if str(op_res) not in sha_manifest_outputs:
                        failures.append(f"sha256_manifest.json 缺少输出文件哈希条目: {op_res.name}")
                    elif sha_manifest_outputs[str(op_res)] != disk_sha:
                        failures.append(f"sha256_manifest.json 与磁盘文件哈希不一致: {op_res.name}")
                    else:
                        info["outputs_verified"] += 1

                if u.unit_id in csv_rows_by_uid:
                    crow = csv_rows_by_uid[u.unit_id]
                    if crow.get("output_sha256") and crow["output_sha256"] != disk_sha:
                        failures.append(f"split_manifest.csv 输出哈希与磁盘不一致: {op_res.name}")

        # 3. 核对 SQLite drawings 数据库登记一致性
        db_rows_by_unit: Dict[str, Dict[str, Any]] = {}
        if agent_task_id:
            for r in self.db.list_drawings_by_run(agent_task_id):
                uid = str(r.get("unit_id") or "")
                if uid:
                    db_rows_by_unit[uid] = r
        for db_id in batch_result.db_drawing_ids:
            r = self.db.get_drawing(db_id)
            if not r:
                failures.append(f"SQLite drawings 记录缺失: id={db_id}")
                continue
            meta = json.loads(r.get("metadata_json") or "{}")
            uid = str(r.get("unit_id") or meta.get("unit_id") or "")
            if uid and uid not in db_rows_by_unit:
                db_rows_by_unit[uid] = r

        for u in batch_result.units:
            if u.unit_id not in db_rows_by_unit:
                failures.append(f"SQLite drawings 缺少单元记录: unit_id={u.unit_id}")
                continue
            db_row = db_rows_by_unit[u.unit_id]
            if db_row["review_status"] != u.review_status or db_row["drawing_no"] != u.confirmed_drawing_no:
                failures.append(
                    f"数据库与拆分结果不一致: {u.unit_id} db=({db_row['review_status']},{db_row['drawing_no']}) "
                    f"vs unit=({u.review_status},{u.confirmed_drawing_no})"
                )
            elif u.output_sha256 and db_row.get("derived_sha256") and db_row["derived_sha256"] != u.output_sha256:
                failures.append(f"数据库 derived_sha256 与磁盘输出不一致: {u.unit_id}")
            else:
                info["db_rows_verified"] += 1

        return failures, info

    @staticmethod
    def run_bounded_repair(
        *,
        risk_level: str,
        produce_candidate_fn: Callable[[int, List[str]], str],
        review_fn: Callable[[str], ReviewVerdict],
    ) -> Dict[str, Any]:
        """受限质量修复循环（绝不猜号；严禁将 needs_human_review 误判为 REVIEW_PASSED）。"""
        max_rounds = 2 if risk_level == "low" else (1 if risk_level == "medium" else 0)
        seen_hashes: set[str] = set()
        seen_fps: set[str] = set()
        history: List[Dict[str, Any]] = []

        for r_idx in range(max_rounds + 1):
            prev_findings = history[-1]["findings"] if history else []
            cand_text = produce_candidate_fn(r_idx, prev_findings)
            c_hash = sha256_text(cand_text)
            if c_hash in seen_hashes:
                return {"ok": False, "stop_reason": "IDENTICAL_CANDIDATE_HASH", "rounds": r_idx, "history": history}
            seen_hashes.add(c_hash)

            verdict = review_fn(cand_text)
            fp = canonical_json_hash(verdict.blocking_reasons or verdict.findings)
            history.append(
                {
                    "round": r_idx,
                    "candidate_hash": c_hash,
                    "outcome": verdict.outcome,
                    "passed": verdict.passed,
                    "needs_human_review": verdict.needs_human_review,
                    "findings": verdict.findings,
                    "fingerprint": fp,
                }
            )
            if verdict.outcome == "completed" and verdict.passed and not verdict.needs_human_review:
                return {
                    "ok": True,
                    "stop_reason": "REVIEW_PASSED",
                    "rounds": r_idx,
                    "candidate_text": cand_text,
                    "verdict": verdict,
                    "history": history,
                }
            if verdict.outcome == "needs_human_review":
                return {
                    "ok": False,
                    "stop_reason": "NEEDS_HUMAN_REVIEW",
                    "rounds": r_idx,
                    "candidate_text": cand_text,
                    "verdict": verdict,
                    "history": history,
                }
            if verdict.outcome == "needs_reconcile":
                return {
                    "ok": False,
                    "stop_reason": "NEEDS_RECONCILE",
                    "rounds": r_idx,
                    "candidate_text": cand_text,
                    "verdict": verdict,
                    "history": history,
                }
            if fp in seen_fps:
                return {"ok": False, "stop_reason": "REPEATED_ERROR_FINGERPRINT", "rounds": r_idx, "history": history}
            seen_fps.add(fp)

        return {"ok": False, "stop_reason": "MAX_REPAIR_ROUNDS_REACHED", "rounds": max_rounds, "history": history}
