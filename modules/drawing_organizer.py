"""图纸自动命名、格式/会签识别、按图号分类整理与图组关联模块（V1.0）。

功能定位：
1. 复用 M3 + Reviewer 已确认图号，按 `CN2337-09.dwg/.dxf/.pdf` 与 `CN2337-09_会签.pdf` 规范命名。
2. 未确认/缺图号图纸保留原文件名并归入 `整理输出/待核对/`，绝不直接覆盖已有文件（自动追加 `_1/_2` 序号）。
3. 复用 `modules/ocr_engine.py` 红章检测与 PDF 签名/批注检查识别 `会签`，绝不因预印“审核/批准”字样误判。
4. 同一图号关联聚合展示 `dwg` / `pdf` / `dwg+pdf` / `会签` / `dwg+会签` / `dwg+pdf+会签`（统一顺序 `dwg -> pdf -> 会签`）。
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image
import pymupdf

from core.database import DatabaseManager, LOCKED_REVIEW_STATUSES
from core.hashing import sha256_file
from core.security import SafetyGuard
from modules.ocr_engine import suppress_red_stamps
from modules.void_detector import (
    VOID_STATUS_CONFIRMED,
    VOID_STATUS_SUSPECTED,
    VOID_STATUS_VALID,
    format_void_evidence_summary,
    format_void_status_label,
    normalize_void_status,
    parse_void_evidence,
)

_SAFE_PATH_RE = re.compile(r'[\\/:*?"<>|]+')
_EXPLICIT_COUNTERSIGN_RE = re.compile(
    r"(会签专用章|审批专用章|已会签|会签通过|会签批准|电子签章)"
)


def sanitize_filename_part(value: str) -> str:
    cleaned = _SAFE_PATH_RE.sub("_", str(value or "").strip())
    return cleaned.strip(". ") or "UNNAMED"


def format_single_type_display(file_format: str, is_countersigned: bool) -> str:
    fmt = str(file_format or "").strip().lower()
    if fmt in ("dwg", "dxf"):
        return "dwg"
    if fmt == "pdf":
        return "会签" if bool(is_countersigned) else "pdf"
    return fmt or "-"


def format_group_type_display(
    *, has_cad: bool = False, has_pdf: bool = False, has_countersign: bool = False
) -> str:
    parts: List[str] = []
    if has_cad:
        parts.append("dwg")
    if has_pdf:
        parts.append("pdf")
    if has_countersign:
        parts.append("会签")
    return "+".join(parts) if parts else "-"


def _has_localized_red_stamp(rgb_arr: np.ndarray) -> Tuple[bool, str]:
    """复用 suppress_red_stamps 判定整页或局部密集红色印章/红墨审批签字。"""
    _, stamp_info = suppress_red_stamps(rgb_arr)
    red_px = int(stamp_info.get("red_pixel_count", 0) or 0)
    if bool(stamp_info.get("stamp_detected")):
        return True, "auto_red_stamp_page"

    # 若页面很大（如 A1/A3 仅角落盖章），整页占比可能低于 0.0018，检测 120x120 窗口内局部密集红章
    if red_px < 220 or rgb_arr.ndim != 3:
        return False, ""
    r = rgb_arr[:, :, 0].astype(np.int16)
    g = rgb_arr[:, :, 1].astype(np.int16)
    b = rgb_arr[:, :, 2].astype(np.int16)
    red_mask = ((r - ((g + b) // 2)) > 26) & (r > 105)
    density = cv2.boxFilter(
        red_mask.astype(np.float32),
        ddepth=-1,
        ksize=(120, 120),
        normalize=True,
    )
    if float(np.max(density)) >= 0.022:
        return True, "auto_red_stamp_local"
    return False, ""


def inspect_pdf_countersign(
    pdf_path: Optional[str | Path] = None,
    *,
    thumbnail_path: Optional[str | Path] = None,
    evidence: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """基于实际文件内容识别 PDF 是否存在有效会签章/审批签字，绝不因空白预印表头误报。"""
    ev = evidence if isinstance(evidence, dict) else {}

    # 1. 优先复用 M3 PDF OCR 与图像质量审计中已检测到的红章信号
    for reg in ev.get("ocr_regions") or []:
        if isinstance(reg, dict) and bool(reg.get("stamp_detected")):
            return True, "auto_red_stamp_ocr"
    iq = ev.get("image_quality")
    if isinstance(iq, dict) and bool(iq.get("stamp_detected")):
        return True, "auto_red_stamp_quality"

    # 2. 检查矢量 PDF 中的数字签名控件、Stamp/Ink 批注及明确印章文案
    pdf_file = Path(pdf_path) if pdf_path else None
    if pdf_file and pdf_file.is_file():
        doc = None
        try:
            doc = pymupdf.open(str(pdf_file))
            for page in doc:
                try:
                    for widget in page.widgets() or []:
                        if getattr(widget, "field_type", None) == pymupdf.PDF_WIDGET_TYPE_SIGNATURE:
                            val = str(getattr(widget, "field_value", "") or "").strip()
                            if val or bool(getattr(widget, "is_signed", False)):
                                return True, "auto_pdf_signature_widget"
                except Exception:
                    pass

                try:
                    for annot in page.annots() or []:
                        atype = annot.type[1] if getattr(annot, "type", None) else ""
                        if atype in ("Stamp", "Ink"):
                            return True, f"auto_pdf_{atype.lower()}_annot"
                except Exception:
                    pass

                txt = page.get_text("text") or ""
                if txt and _EXPLICIT_COUNTERSIGN_RE.search(txt):
                    return True, "auto_explicit_stamp_text"

            # 3. 检查页内是否存在红色印章像素（先查现成缩略图，避免不必要渲染）
            thumb = Path(thumbnail_path) if thumbnail_path else None
            if thumb and thumb.is_file():
                arr = np.array(Image.open(thumb).convert("RGB"))
                hit, reason = _has_localized_red_stamp(arr)
                if hit:
                    return True, reason
            else:
                for p_idx in range(min(doc.page_count, 5)):
                    pix = doc[p_idx].get_pixmap(dpi=150, alpha=False)
                    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
                    if pix.n == 4:
                        arr = arr[:, :, :3]
                    hit, reason = _has_localized_red_stamp(arr)
                    if hit:
                        return True, reason
        except Exception:
            pass
        finally:
            if doc is not None:
                doc.close()
    elif thumbnail_path:
        thumb = Path(thumbnail_path)
        if thumb.is_file():
            try:
                arr = np.array(Image.open(thumb).convert("RGB"))
                hit, reason = _has_localized_red_stamp(arr)
                if hit:
                    return True, reason
            except Exception:
                pass

    return False, ""


def _parse_meta(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def resolve_organized_filename(drawing: Dict[str, Any], *, confirmed_bucket: bool) -> str:
    fmt = str(drawing.get("file_format") or "").strip().lower()
    derived = str(drawing.get("derived_file_path") or "").strip()
    source = str(drawing.get("source_file_path") or "").strip()
    ext = (
        Path(derived).suffix.lower()
        or Path(source).suffix.lower()
        or (f".{fmt}" if fmt else "")
    )
    if confirmed_bucket:
        safe_no = sanitize_filename_part(str(drawing.get("drawing_no") or "").strip().upper())
        if fmt == "pdf" and bool(drawing.get("is_countersigned")):
            return f"{safe_no}_会签{ext}"
        return f"{safe_no}{ext}"

    meta = _parse_meta(drawing.get("metadata_json"))
    orig_name = str(meta.get("original_filename") or "").strip() or (Path(source).name if source else "")
    stem = sanitize_filename_part(Path(orig_name).stem if orig_name else f"drawing_{drawing['id']}")
    return f"{stem}{ext}"


def format_organize_status_label(status: str) -> str:
    mapping = {
        "organized": "已整理",
        "pending_check": "待核对",
        "needs_reorganize": "需重新整理",
        "unorganized": "未整理",
    }
    return mapping.get(str(status or "unorganized"), str(status or "未整理"))


def organize_library_drawings(
    db: DatabaseManager,
    library_id: int,
    output_root: str | Path,
    *,
    safety_guard: Optional[SafetyGuard] = None,
    drawing_ids: Optional[List[int]] = None,
    include_pending_to_check: bool = True,
    dry_run: bool = False,
    expected_plan: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """按确认图号命名并整理已拆分图纸至 `整理输出/<图号>/` 与 `整理输出/待核对/`。"""
    root = Path(output_root).expanduser().resolve()
    if safety_guard is not None:
        safety_guard.assert_writable(root, operation="organize_drawings")
    if expected_plan is not None:
        current=organize_library_drawings(db,library_id,root,safety_guard=safety_guard,
            drawing_ids=drawing_ids,include_pending_to_check=include_pending_to_check,dry_run=True)
        if current['details']!=expected_plan:
            raise ValueError('整理计划已变化，请重新预览后执行')
    if not dry_run:root.mkdir(parents=True, exist_ok=True)

    # 按 id 升序处理，保证同一图号/同格式存在重名副本时先入库者保留标准主名，后者追加 _1/_2
    all_rows = list(reversed(db.list_drawings(library_id, limit=5000)))
    by_id: Dict[int, Dict[str, Any]] = {int(r["id"]): r for r in all_rows}

    if drawing_ids is not None:
        targets = [by_id[int(did)] for did in drawing_ids if int(did) in by_id]
    else:
        targets = [
            r
            for r in all_rows
            if normalize_void_status(r.get("void_status")) == VOID_STATUS_VALID
            and (
                str(r.get("review_status") or "") in ("confirmed", "auto_confirmed")
                or (include_pending_to_check and str(r.get("review_status") or "") == "pending_review")
            )
        ]

    target_id_set = {int(t["id"]) for t in targets}

    # 已有所有权映射与未被本次重整覆盖的占位路径，防止覆盖任何他人文件
    other_owners: Dict[Path, int] = {}
    claimed_paths: set[Path] = set()
    for r in all_rows:
        rid = int(r["id"])
        op = str(r.get("organized_path") or "").strip()
        if op:
            rp = Path(op).resolve()
            other_owners[rp] = rid
            if rid not in target_id_set and rp.exists():
                claimed_paths.add(rp)

    organized_count = 0
    pending_check_count = 0
    skipped_count = 0
    failed_count = 0
    details: List[Dict[str, Any]] = []

    for d in targets:
        did = int(d["id"])
        st = str(d.get("review_status") or "")
        v_st = normalize_void_status(d.get("void_status"))
        dno = str(d.get("drawing_no") or "").strip().upper()
        if v_st in (VOID_STATUS_SUSPECTED, VOID_STATUS_CONFIRMED):
            skipped_count += 1
            details.append(
                {
                    "id": did,
                    "status": "skipped",
                    "reason": f"图纸处于「{format_void_status_label(v_st)}」状态，不参与正常整理",
                }
            )
            continue
        if st in LOCKED_REVIEW_STATUSES or st in ("void", "rejected"):
            skipped_count += 1
            details.append({"id": did, "status": "skipped", "reason": f"状态不允许整理 ({st})"})
            continue

        src_raw = _preferred_path(d)
        src_file = Path(src_raw) if src_raw else None
        if not src_file or not src_file.is_file():
            failed_count += 1
            details.append({"id": did, "status": "failed", "reason": "缺少已拆分图纸文件"})
            continue

        confirmed_bucket = st in ("confirmed", "auto_confirmed") and bool(dno)
        if not confirmed_bucket and not include_pending_to_check:
            skipped_count += 1
            details.append({"id": did, "status": "skipped", "reason": "图号尚未确认"})
            continue

        target_dir = root / (sanitize_filename_part(dno) if confirmed_bucket else "待核对")
        org_status = "organized" if confirmed_bucket else "pending_check"
        base_name = resolve_organized_filename(d, confirmed_bucket=confirmed_bucket)
        stem = Path(base_name).stem
        ext = Path(base_name).suffix

        old_org_raw = str(d.get("organized_path") or "").strip()
        old_org = Path(old_org_raw).resolve() if old_org_raw else None

        cand = (target_dir / f"{stem}{ext}").resolve()
        seq = 1
        while (
            cand in claimed_paths
            or (cand.exists() and (cand != old_org or other_owners.get(cand, did) != did))
        ):
            cand = (target_dir / f"{stem}_{seq}{ext}").resolve()
            seq += 1

        claimed_paths.add(cand)
        src_sha = sha256_file(src_file)
        removes_old=bool(old_org and old_org!=cand and old_org.is_file() and old_org.is_relative_to(root)
                         and other_owners.get(old_org,did)==did and old_org not in claimed_paths)
        plan_item={'id':did,'drawing_no':dno,'status':org_status,'source_path':str(src_file.resolve()),
                   'source_sha256':src_sha,'version':d.get('version'),'organized_path':str(cand),
                   'target_sha256':sha256_file(cand) if cand.is_file() else None,
                   'remove_old_copy':str(old_org) if removes_old else None}
        if expected_plan is not None:
            expected=next((item for item in expected_plan if item.get('id')==did),None)
            if plan_item!=expected:raise ValueError('文件或整理目标在执行前发生变化，请重新预览')
        if dry_run:
            details.append(plan_item)
            if confirmed_bucket:organized_count+=1
            else:pending_check_count+=1
            continue
        cand.parent.mkdir(parents=True, exist_ok=True)
        if not (cand == old_org and cand.is_file() and sha256_file(cand) == src_sha):
            shutil.copy2(src_file, cand)

        # 若图号修改或会签状态调整导致路径变化，清理原整理输出目录内不再归属他人管理的旧副本
        if (
            old_org is not None
            and old_org != cand
            and old_org.is_file()
            and old_org.is_relative_to(root)
            and other_owners.get(old_org, did) == did
            and old_org not in claimed_paths
        ):
            old_org.unlink(missing_ok=True)
            try:
                if old_org.parent != root and old_org.parent.exists() and not any(old_org.parent.iterdir()):
                    old_org.parent.rmdir()
            except OSError:
                pass

        db.update_drawing_organization(did, organized_path=str(cand), organized_status=org_status)
        if confirmed_bucket:
            organized_count += 1
        else:
            pending_check_count += 1
        details.append(
            {
                "id": did,
                "drawing_no": dno or "待核对",
                "status": org_status,
                "organized_path": str(cand),
            }
        )

    return {
        "total_targets": len(targets),
        "organized_count": organized_count,
        "pending_check_count": pending_check_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "output_root": str(root),
        "details": details,
    }


def _preferred_path(item: Dict[str, Any]) -> str:
    off = str(item.get("official_file_path") or "").strip()
    if off and Path(off).is_file():
        return off
    org = str(item.get("organized_path") or "").strip()
    if org and Path(org).is_file():
        return org
    stg = str(item.get("staging_file_path") or "").strip()
    if stg and Path(stg).is_file():
        return stg
    der = str(item.get("derived_file_path") or "").strip()
    if der and Path(der).is_file():
        return der
    return off or org or stg or der


def group_drawings_by_no(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """显式图组按稳定 ID 展示；没有图组的旧记录保留原按图号展示方式。"""
    grouped: Dict[Any, List[Dict[str, Any]]] = {}
    group_order: List[Any] = []

    for r in rows:
        dno = str(r.get("drawing_no") or "").strip().upper()
        group = _parse_meta(r.get("metadata_json")).get("admission_group") or {}
        key = ("group", group["id"]) if group.get("id") else (dno if dno else "__UNCONFIRMED__")
        if key not in grouped:
            grouped[key] = []
            group_order.append(key)
        grouped[key].append(r)

    result: List[Dict[str, Any]] = []
    for key in group_order:
        items = sorted(grouped[key], key=lambda x: int(x.get("id") or 0))
        has_cad = False
        has_plain_pdf = False
        has_countersign = False
        cad_path = ""
        plain_pdf_path = ""
        countersign_path = ""
        folder_path = ""
        titles: List[str] = []
        file_names: List[str] = []
        org_states: set[str] = set()
        drawing_ids: List[int] = []
        void_states: List[str] = []
        void_summaries: List[str] = []

        for item in items:
            drawing_ids.append(int(item["id"]))
            fmt = str(item.get("file_format") or "").strip().lower()
            is_cs = bool(item.get("is_countersigned"))
            pref = _preferred_path(item)
            if pref:
                file_names.append(Path(pref).name)

            meta = _parse_meta(item.get("metadata_json"))
            ev = meta.get("recognition_evidence") or {}
            title = str(item.get("drawing_title") or (ev.get("extracted_title") if isinstance(ev, dict) else "") or "").strip()
            if title and title not in titles:
                titles.append(title)

            v_st = normalize_void_status(item.get("void_status") or meta.get("void_status"))
            void_states.append(v_st)
            v_ev = parse_void_evidence(item.get("void_evidence_json") or meta.get("void_evidence"))
            if v_st != VOID_STATUS_VALID:
                v_sum = format_void_evidence_summary(v_ev)
                if v_sum and v_sum != "-" and v_sum not in void_summaries:
                    void_summaries.append(v_sum)

            if fmt in ("dwg", "dxf"):
                has_cad = True
                if not cad_path and pref:
                    cad_path = pref
            elif fmt == "pdf":
                if is_cs:
                    has_countersign = True
                    if not countersign_path and pref:
                        countersign_path = pref
                else:
                    has_plain_pdf = True
                    if not plain_pdf_path and pref:
                        plain_pdf_path = pref

            org_p = str(item.get("organized_path") or "").strip()
            org_st = str(item.get("organized_status") or "unorganized").strip()
            org_states.add(org_st)
            if not folder_path and org_p and Path(org_p).exists():
                folder_path = str(Path(org_p).parent)

        if org_states == {"organized"}:
            state_label = "已整理"
        elif "pending_check" in org_states and len(org_states) == 1:
            state_label = "待核对"
        elif "needs_reorganize" in org_states:
            state_label = "需重新整理"
        elif "organized" in org_states or "pending_check" in org_states:
            state_label = "部分已整理"
        else:
            state_label = "未整理"

        v_set = set(void_states)
        if v_set == {VOID_STATUS_VALID} or not v_set:
            grp_void_status = VOID_STATUS_VALID
        elif v_set == {VOID_STATUS_CONFIRMED}:
            grp_void_status = VOID_STATUS_CONFIRMED
        else:
            grp_void_status = VOID_STATUS_SUSPECTED

        grp_void_label = format_void_status_label(grp_void_status)
        if VOID_STATUS_VALID in v_set and (VOID_STATUS_CONFIRMED in v_set or VOID_STATUS_SUSPECTED in v_set):
            grp_void_label = "疑似作废(部分)"
        grp_void_reason = "; ".join(void_summaries[:3]) if void_summaries else "-"

        result.append(
            {
                "group_key": f"group:{key[1]}" if isinstance(key, tuple) else key,
                "drawing_no": (str(items[0].get("drawing_no") or "待核对 (未确认图号)")
                               if isinstance(key, tuple) else
                               ("待核对 (未确认图号)" if key == "__UNCONFIRMED__" else key)),
                "drawing_title": titles[0] if titles else "-",
                "type_display": format_group_type_display(
                    has_cad=has_cad, has_pdf=has_plain_pdf, has_countersign=has_countersign
                ),
                "has_cad": has_cad,
                "has_pdf": has_plain_pdf,
                "has_countersign": has_countersign,
                "file_count": len(items),
                "organize_state": state_label,
                "void_status": grp_void_status,
                "void_status_label": grp_void_label,
                "void_reason_summary": grp_void_reason,
                "cad_path": cad_path,
                "pdf_path": plain_pdf_path,
                "countersign_path": countersign_path,
                "folder_path": folder_path,
                "files_summary": ", ".join(file_names) if file_names else "-",
                "drawing_ids": drawing_ids,
            }
        )

    return result
