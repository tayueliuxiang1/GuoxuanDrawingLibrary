"""工程图纸拆分标准化导出器（Milestone 2 沙箱版本）。

严格遵循输出与安全规范：
- 任何重复处理之前必须完整保留每个单元的 `pre_dedup_drawing_no`、`top_candidate_no` 与全部 `candidates`。
- 区分“同源近同孪生重复（Same-Source Twin，如 CN2337-09 同一母本内镜像/补全双图框）”与
  “跨来源或实质内容不同的重号冲突（如 重复A/重复B 或不同版本修订）”：
  * 同源近同孪生且主图高置信合法时：按实体数/标注数/文本数选出最完整副本为主本保留至 `confirmed/`，
    其余影子副本保留完整证据与 `duplicate_diff` 路由至 `pending/` 人工审计（绝不覆盖、绝不丢弃候选）。
  * 跨来源重号或实质内容有差异的重号冲突：全部保留 `pre_dedup_drawing_no` 与差异明细，并路由至 `pending/`。
"""

from __future__ import annotations

from collections import Counter
import csv
import json
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from core.hashing import sha256_file
from modules.split_models import SplitBatchResult, SplitDrawingUnit


def _safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip()


def _unit_fingerprint(u: SplitDrawingUnit) -> Dict[str, Any]:
    ev = u.recognition_evidence or {}
    entity_count = int(ev.get("wblock_handles_count") or ev.get("entity_count") or 0)
    raw_texts = [str(x).strip() for x in (ev.get("raw_texts_preserved") or []) if str(x).strip()]
    dim_texts = [str(x).strip() for x in (ev.get("dimension_texts") or []) if str(x).strip()]
    ann_counter = Counter(raw_texts) - Counter(dim_texts)
    ann_texts = list(ann_counter.elements()) if ann_counter else raw_texts
    if not ann_texts and u.candidates:
        ann_texts = [c.normalized_value for c in u.candidates if c.normalized_value]
    text_set: Set[str] = set(ann_texts)
    dim_set: Set[str] = set(dim_texts)
    dim_count = len(dim_texts)
    text_count = int(ev.get("extracted_text_count") or len(raw_texts))
    frame_area = round(u.frame_bbox.width * u.frame_bbox.height, 2) if u.frame_bbox else 0.0
    return {
        "source_sha256": u.source_sha256,
        "entity_count": entity_count,
        "text_count": text_count,
        "dim_count": dim_count,
        "frame_area": frame_area,
        "text_set": text_set,
        "dim_set": dim_set,
    }


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _completeness_key(u: SplitDrawingUnit, fp: Dict[str, Any]) -> Tuple[int, int, int, float, float]:
    return (
        fp["entity_count"],
        fp["text_count"],
        fp["dim_count"],
        round(u.confidence, 4),
        fp["frame_area"],
    )


def _pair_diff(primary_u: SplitDrawingUnit, primary_fp: Dict[str, Any], other_u: SplitDrawingUnit, other_fp: Dict[str, Any]) -> Dict[str, Any]:
    pset = primary_fp["text_set"]
    oset = other_fp["text_set"]
    jacc = _jaccard(pset, oset)
    return {
        "peer_unit_id": other_u.unit_id,
        "peer_split_location": other_u.split_location,
        "same_source_sha256": bool(
            primary_fp["source_sha256"] and primary_fp["source_sha256"] == other_fp["source_sha256"]
        ),
        "text_jaccard": round(jacc, 4),
        "entity_count_primary": primary_fp["entity_count"],
        "entity_count_peer": other_fp["entity_count"],
        "entity_count_delta": primary_fp["entity_count"] - other_fp["entity_count"],
        "text_count_primary": primary_fp["text_count"],
        "text_count_peer": other_fp["text_count"],
        "text_count_delta": primary_fp["text_count"] - other_fp["text_count"],
        "dim_count_primary": primary_fp["dim_count"],
        "dim_count_peer": other_fp["dim_count"],
        "dim_count_delta": primary_fp["dim_count"] - other_fp["dim_count"],
        "texts_only_in_primary": sorted(pset - oset)[:12],
        "texts_only_in_peer": sorted(oset - pset)[:12],
    }


def finalize_and_export_batch(
    task_id: str,
    run_dir: Path,
    units: List[SplitDrawingUnit],
    filtered_items: List[Dict[str, Any]],
) -> SplitBatchResult:
    """执行跨文件重复图号查重（区分同源近同孪生与跨源冲突）、重命名落地与 5 类标准化导出。"""
    confirmed_dir = run_dir / "confirmed"
    pending_dir = run_dir / "pending"
    confirmed_dir.mkdir(parents=True, exist_ok=True)
    pending_dir.mkdir(parents=True, exist_ok=True)

    # 1. 去重前完整锁定每份单元的识别结果与内容指纹，绝不清空原始候选
    fingerprints: Dict[str, Dict[str, Any]] = {}
    from modules.drawing_file_role import drawing_file_role
    groups_by_no = {}
    for u in units:
        top_cand = (
            max(u.candidates, key=lambda c: c.confidence).normalized_value if u.candidates else ""
        )
        check_no = u.confirmed_drawing_no or top_cand
        if not isinstance(u.recognition_evidence, dict):
            u.recognition_evidence = {}
        u.recognition_evidence["pre_dedup_drawing_no"] = check_no
        u.recognition_evidence["top_candidate_no"] = top_cand
        u.recognition_evidence["pre_dedup_review_status"] = u.review_status

        fp = _unit_fingerprint(u)
        fingerprints[u.unit_id] = fp
        u.recognition_evidence["content_fingerprint"] = {
            "entity_count": fp["entity_count"],
            "text_count": fp["text_count"],
            "dim_count": fp["dim_count"],
            "frame_area": fp["frame_area"],
        }
        if check_no and not u.is_void and u.integrity_ok and u.review_status not in ("review_blocked", "needs_reconcile", "rejected"):
            groups_by_no.setdefault((check_no,drawing_file_role(u)), []).append(u)

    duplicate_nos: set[str] = set()
    duplicate_resolutions: List[Dict[str, Any]] = []

    for (dup_no, _role), group in groups_by_no.items():
        if len(group) < 2:
            continue
        duplicate_nos.add(dup_no)

        distinct_shas = {u.source_sha256 for u in group if u.source_sha256}
        same_source = len(distinct_shas) == 1

        min_jaccard = 1.0
        min_area_ratio = 1.0
        dims_compatible = True
        for i in range(len(group)):
            fp_i = fingerprints[group[i].unit_id]
            for j in range(i + 1, len(group)):
                fp_j = fingerprints[group[j].unit_id]
                jacc = _jaccard(fp_i["text_set"], fp_j["text_set"])
                if jacc < min_jaccard:
                    min_jaccard = jacc
                di, dj = fp_i["dim_set"], fp_j["dim_set"]
                if di and dj and not (di <= dj or dj <= di or _jaccard(di, dj) >= 0.5):
                    dims_compatible = False
                a_i, a_j = fp_i["frame_area"], fp_j["frame_area"]
                if a_i > 0 and a_j > 0:
                    ratio = min(a_i, a_j) / max(a_i, a_j)
                    if ratio < min_area_ratio:
                        min_area_ratio = ratio

        eligible_primaries = [
            u
            for u in group
            if u.review_status == "auto_confirmed" and u.confirmed_drawing_no == dup_no and u.integrity_ok
        ]
        is_same_source_twin = bool(
            same_source
            and len(eligible_primaries) >= 1
            and min_jaccard >= 0.85
            and dims_compatible
            and min_area_ratio >= 0.85
        )

        if is_same_source_twin:
            primary = max(
                eligible_primaries,
                key=lambda u: _completeness_key(u, fingerprints[u.unit_id]),
            )
            p_fp = fingerprints[primary.unit_id]
            shadows = [u for u in group if u.unit_id != primary.unit_id]
            diffs = [_pair_diff(primary, p_fp, s, fingerprints[s.unit_id]) for s in shadows]

            primary.recognition_evidence["duplicate_role"] = "primary_canonical"
            primary.recognition_evidence["shadow_unit_ids"] = [s.unit_id for s in shadows]
            primary.recognition_evidence["duplicate_diff"] = diffs
            if "duplicate_twin_present" not in primary.anomaly_flags:
                primary.anomaly_flags.append("duplicate_twin_present")

            for s, s_diff in zip(shadows, diffs):
                s.is_duplicate = True
                if "duplicate_no" not in s.anomaly_flags:
                    s.anomaly_flags.append("duplicate_no")
                s.review_status = "pending_review"
                s.confirmed_drawing_no = ""
                s.recognition_evidence["duplicate_role"] = "shadow_duplicate"
                s.recognition_evidence["canonical_unit_id"] = primary.unit_id
                s.recognition_evidence["duplicate_diff"] = s_diff

            duplicate_resolutions.append(
                {
                    "drawing_no": dup_no,
                    "file_role": _role,
                    "resolution_mode": "same_source_canonical_twin",
                    "primary_unit_id": primary.unit_id,
                    "primary_location": primary.split_location,
                    "shadow_unit_ids": [s.unit_id for s in shadows],
                    "min_text_jaccard": round(min_jaccard, 4),
                    "diffs": diffs,
                }
            )
        else:
            ref_u = max(group, key=lambda u: _completeness_key(u, fingerprints[u.unit_id]))
            ref_fp = fingerprints[ref_u.unit_id]
            diffs = []
            for u in group:
                u_fp = fingerprints[u.unit_id]
                d = _pair_diff(ref_u, ref_fp, u, u_fp)
                diffs.append(d)
                u.is_duplicate = True
                if "duplicate_no" not in u.anomaly_flags:
                    u.anomaly_flags.append("duplicate_no")
                if u.review_status == "auto_confirmed":
                    u.review_status = "pending_review"
                    u.confirmed_drawing_no = ""
                u.recognition_evidence["duplicate_role"] = "conflict_duplicate"
                u.recognition_evidence["duplicate_diff"] = d

            duplicate_resolutions.append(
                {
                    "drawing_no": dup_no,
                    "file_role": _role,
                    "resolution_mode": "cross_source_or_content_conflict",
                    "unit_ids": [u.unit_id for u in group],
                    "same_source": same_source,
                    "min_text_jaccard": round(min_jaccard, 4),
                    "diffs": diffs,
                }
            )

    for u in units:
        check_no = u.confirmed_drawing_no or (
            max(u.candidates, key=lambda c: c.confidence).normalized_value if u.candidates else ""
        )
        # 2. 落盘独立图纸文件（绝不覆盖）
        if u.output_file_path and Path(u.output_file_path).is_file():
            src_derived = Path(u.output_file_path)
            ext = src_derived.suffix or f".{u.file_format}"
            if u.review_status in ("review_blocked", "needs_reconcile"):
                blocked_dir = run_dir / "blocked"
                blocked_dir.mkdir(parents=True, exist_ok=True)
                u.confirmed_drawing_no = ""
                dest = blocked_dir / f"{u.unit_id}_BLOCKED{ext}"
            elif u.review_status == "auto_confirmed" and u.confirmed_drawing_no and u.integrity_ok:
                safe_no = _safe_filename(u.confirmed_drawing_no)
                suffix="会签" if drawing_file_role(u)=="countersign" else ""
                dest = confirmed_dir / f"{safe_no}{suffix}{ext}"
                if dest.exists():
                    # 防御性兜底：绝不覆盖既有文件
                    u.is_duplicate = True
                    u.review_status = "pending_review"
                    u.confirmed_drawing_no = ""
                    if "duplicate_no" not in u.anomaly_flags:
                        u.anomaly_flags.append("duplicate_no")
                    dest = pending_dir / f"{u.unit_id}_{safe_no}{ext}"
            else:
                tag = _safe_filename(check_no) if check_no else "UNCONFIRMED"
                dest = pending_dir / f"{u.unit_id}_{tag}{ext}"

            shutil.copy2(src_derived, dest)
            u.output_file_path = str(dest.resolve())
            u.output_sha256 = sha256_file(dest)

    # 3. 输出 split_manifest.csv (UTF-8 with BOM 方便中文 Excel 直接打开)
    csv_path = run_dir / "split_manifest.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "unit_id",
                "original_filename",
                "source_file",
                "split_location",
                "file_format",
                "confirmed_drawing_no",
                "top_candidate_no",
                "confidence",
                "review_status",
                "anomaly_flags",
                "output_file_path",
                "source_sha256",
                "output_sha256",
            ]
        )
        for u in units:
            top_cand = (
                max(u.candidates, key=lambda c: c.confidence).normalized_value if u.candidates else ""
            )
            writer.writerow(
                [
                    u.unit_id,
                    u.original_filename,
                    u.source_file,
                    u.split_location,
                    u.file_format,
                    u.confirmed_drawing_no,
                    top_cand,
                    f"{u.confidence:.4f}",
                    u.review_status,
                    "|".join(u.anomaly_flags),
                    u.output_file_path,
                    u.source_sha256,
                    u.output_sha256,
                ]
            )

    # 4. 输出 recognition_results.json
    rec_json_path = run_dir / "recognition_results.json"
    rec_payload = {
        "task_id": task_id,
        "total_units": len(units),
        "filtered_count": len(filtered_items),
        "filtered_items": filtered_items,
        "units": [u.to_dict() for u in units],
    }
    rec_json_path.write_text(json.dumps(rec_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 5. 输出 anomaly_report.json
    anomalies: List[Dict[str, Any]] = []
    for u in units:
        if u.anomaly_flags or not u.integrity_ok or u.review_status != "auto_confirmed":
            anomalies.append(
                {
                    "unit_id": u.unit_id,
                    "source_file": u.source_file,
                    "split_location": u.split_location,
                    "anomaly_flags": u.anomaly_flags,
                    "review_status": u.review_status,
                    "integrity_ok": u.integrity_ok,
                    "error_message": u.error_message,
                    "pre_dedup_drawing_no": (u.recognition_evidence or {}).get("pre_dedup_drawing_no", ""),
                    "duplicate_role": (u.recognition_evidence or {}).get("duplicate_role", ""),
                    "candidates": [c.normalized_value for c in u.candidates],
                }
            )
    anom_path = run_dir / "anomaly_report.json"
    anom_payload = {
        "task_id": task_id,
        "anomaly_count": len(anomalies),
        "duplicate_drawing_nos": sorted(duplicate_nos),
        "duplicate_resolutions": duplicate_resolutions,
        "filtered_blank_or_non_drawing": filtered_items,
        "anomalies": anomalies,
    }
    anom_path.write_text(json.dumps(anom_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 6. 输出 sha256_manifest.json
    sha_path = run_dir / "sha256_manifest.json"
    sha_payload = {
        "task_id": task_id,
        "sources": {u.source_file: u.source_sha256 for u in units},
        "outputs": {
            u.output_file_path: u.output_sha256
            for u in units
            if u.output_file_path and u.output_sha256
        },
    }
    sha_path.write_text(json.dumps(sha_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    return SplitBatchResult(
        task_id=task_id,
        run_dir=str(run_dir),
        units=units,
        anomalies=anomalies,
        filtered_pages_or_layouts=filtered_items,
        manifest_csv_path=str(csv_path),
        recognition_json_path=str(rec_json_path),
        anomaly_report_path=str(anom_path),
        sha256_manifest_path=str(sha_path),
    )
