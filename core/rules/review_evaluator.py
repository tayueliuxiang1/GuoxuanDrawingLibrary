"""审核工作台单条记录轻量规则评估适配器 (Review Evaluator Adapter)

提供纯确定性、无副作用、不直接操作数据库的单条图纸与总账记录工程规则校验。
返回按严重度排序的结构化结果列表：
[
    {
        "level": "error" | "warning" | "ok",
        "rule_name": str,
        "summary": str,
        "drawing_value": str,
        "ledger_value": str,
        "rule_id": str,
        "requires_human_review": bool,
    },
    ...
]
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, List, Optional

from core.rules.engineering_rule_engine import (
    CLASSIFICATION_CONFLICT,
    CLASSIFICATION_MATCH,
    CLASSIFICATION_MISSING,
    CLASSIFICATION_PARTIAL,
    CLASSIFICATION_UNCERTAIN,
    EngineeringRuleEngine,
    classify_material_collection,
)


def _positive_dim(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def _extract_drawing_data(drawing_record: Any) -> Dict[str, Any]:
    """健壮地从字典或对象中提取图纸关键字段及上下文标志"""
    if drawing_record is None:
        return {
            "drawing_no": "",
            "drawing_title": "",
            "material": "",
            "has_manual_material": False,
            "material_variants": [],
            "void_status": "valid",
            "is_void": False,
            "anomaly_flags": [],
            "notes": "",
            "review_status": "",
            "s2_blocked": False,
            "s2_blocking_reasons": [],
            "revision": "",
            "version_status": "",
            "title_status": "",
            "manual_title_overridden": False,
            "width_mm": None,
            "height_mm": None,
            "profile_dimensions": {},
            "section_preview": {},
            "section_image_path": "",
            "manual_section_crop": False,
            "has_title_context": False,
            "has_dim_context": False,
            "has_section_context": False,
            "has_version_context": False,
        }

    # 处理字典
    if isinstance(drawing_record, dict):
        meta = drawing_record.get("metadata_json") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}
        if not isinstance(meta, dict):
            meta = {}
        ev = meta.get("recognition_evidence") or drawing_record.get("recognition_evidence") or {}
        if not isinstance(ev, dict):
            ev = {}

        drawing_no = str(
            drawing_record.get("drawing_no")
            or drawing_record.get("confirmed_drawing_no")
            or meta.get("drawing_no")
            or ""
        ).strip()

        has_manual_mat = (
            "manual_confirmed_material" in drawing_record
            or "manual_confirmed_material" in meta
        )
        if "manual_confirmed_material" in drawing_record:
            material = str(drawing_record.get("manual_confirmed_material") or "").strip()
        elif "material" in drawing_record and drawing_record.get("material") is not None:
            material = str(drawing_record.get("material") or "").strip()
        elif "manual_confirmed_material" in meta:
            material = str(meta.get("manual_confirmed_material") or "").strip()
        else:
            material = str(
                meta.get("extracted_material")
                or ev.get("extracted_material")
                or ""
            ).strip()

        mat_vars = [
            str(x).strip()
            for x in (ev.get("material_variants") or meta.get("material_variants") or [])
            if str(x or "").strip()
        ]

        drawing_title = str(
            drawing_record.get("drawing_title")
            or drawing_record.get("title")
            or meta.get("drawing_title")
            or ev.get("extracted_title")
            or ""
        ).strip()

        void_status = str(
            drawing_record.get("void_status")
            or meta.get("void_status")
            or "valid"
        ).strip().lower()

        is_void = bool(
            drawing_record.get("is_void")
            or meta.get("is_void")
            or void_status in ("confirmed", "suspected", "suspected_void", "void")
        )

        flags = list(
            drawing_record.get("anomaly_flags")
            or meta.get("anomaly_flags")
            or []
        )

        raw_texts = ev.get("raw_texts_preserved") or ev.get("raw_native_texts") or []
        notes = " ".join(str(t) for t in raw_texts if isinstance(t, (str, int, float)))

        review_status = str(drawing_record.get("review_status") or "").strip().lower()
        s2_blocked = bool(meta.get("s2_blocked") or review_status in ("review_blocked", "needs_reconcile"))
        s2_blocking_reasons = list(meta.get("s2_blocking_reasons") or meta.get("s2_blocked_reasons") or [])

        revision = str(drawing_record.get("revision") or meta.get("revision") or ev.get("revision") or "").strip()
        version_status = str(ev.get("version_status") or meta.get("version_status") or "").strip()
        ver_pref = ev.get("version_preference") or meta.get("version_preference") or {}

        prof_dim = ev.get("profile_dimensions") if isinstance(ev.get("profile_dimensions"), dict) else {}
        draft_fields = meta.get("ledger_draft_fields") or meta.get("ledger_fields") or {}
        if not isinstance(draft_fields, dict):
            draft_fields = {}

        width_mm = _positive_dim(
            drawing_record.get("width_mm")
            if drawing_record.get("width_mm") is not None
            else (
                draft_fields.get("总宽（MM）")
                if draft_fields.get("总宽（MM）") is not None
                else (
                    draft_fields.get("总宽（mm）")
                    if draft_fields.get("总宽（mm）") is not None
                    else prof_dim.get("width_mm")
                )
            )
        )
        height_mm = _positive_dim(
            drawing_record.get("height_mm")
            if drawing_record.get("height_mm") is not None
            else (
                draft_fields.get("总高（MM）")
                if draft_fields.get("总高（MM）") is not None
                else (
                    draft_fields.get("总高（mm）")
                    if draft_fields.get("总高（mm）") is not None
                    else prof_dim.get("height_mm")
                )
            )
        )

        sec_prev = ev.get("section_preview") if isinstance(ev.get("section_preview"), dict) else {}
        sec_img_path = str(drawing_record.get("section_image_path") or "").strip()
        manual_crop = bool(meta.get("manual_section_crop"))

        has_rich_record = bool(
            "id" in drawing_record
            or "metadata_json" in drawing_record
            or "recognition_evidence" in drawing_record
        )
        has_title_context = bool(
            "drawing_title" in drawing_record
            or "title" in drawing_record
            or "extracted_title" in ev
            or "title_status" in ev
        )
        has_dim_context = bool(
            "width_mm" in drawing_record
            or "height_mm" in drawing_record
            or "profile_dimensions" in ev
            or "ledger_draft_fields" in meta
            or "ledger_fields" in meta
        )
        has_section_context = bool(
            "section_preview" in ev
            or "section_image_path" in drawing_record
            or "manual_section_crop" in meta
        )
        has_version_context = bool(
            version_status
            or ver_pref
            or revision
            or ev.get("revision_missing")
            or "version_incomplete" in flags
            or "version_uncertain" in flags
        )

        return {
            "drawing_no": drawing_no,
            "drawing_title": drawing_title,
            "material": material,
            "has_manual_material": has_manual_mat,
            "material_variants": mat_vars,
            "void_status": void_status,
            "is_void": is_void,
            "anomaly_flags": flags,
            "notes": notes,
            "review_status": review_status,
            "s2_blocked": s2_blocked,
            "s2_blocking_reasons": s2_blocking_reasons,
            "revision": revision,
            "version_status": version_status,
            "title_status": str(ev.get("title_status") or ""),
            "manual_title_overridden": bool(meta.get("manual_title_overridden")),
            "width_mm": width_mm,
            "height_mm": height_mm,
            "profile_dimensions": prof_dim,
            "section_preview": sec_prev,
            "section_image_path": sec_img_path,
            "manual_section_crop": manual_crop,
            "has_rich_record": has_rich_record,
            "has_title_context": has_title_context,
            "has_dim_context": has_dim_context,
            "has_section_context": has_section_context,
            "has_version_context": has_version_context,
        }

    # 处理属性对象
    drawing_no = str(getattr(drawing_record, "drawing_no", "") or "").strip()
    drawing_title = str(getattr(drawing_record, "drawing_title", "") or "").strip()
    material = str(getattr(drawing_record, "material", "") or "").strip()
    void_status = str(getattr(drawing_record, "void_status", "valid") or "valid").strip().lower()
    is_void = bool(getattr(drawing_record, "is_void", False) or void_status in ("confirmed", "suspected", "suspected_void", "void"))
    flags = list(getattr(drawing_record, "anomaly_flags", []) or [])
    return {
        "drawing_no": drawing_no,
        "drawing_title": drawing_title,
        "material": material,
        "has_manual_material": False,
        "material_variants": [],
        "void_status": void_status,
        "is_void": is_void,
        "anomaly_flags": flags,
        "notes": "",
        "review_status": str(getattr(drawing_record, "review_status", "") or "").strip().lower(),
        "s2_blocked": False,
        "s2_blocking_reasons": [],
        "revision": str(getattr(drawing_record, "revision", "") or "").strip(),
        "version_status": "",
        "title_status": "",
        "manual_title_overridden": False,
        "width_mm": _positive_dim(getattr(drawing_record, "width_mm", None)),
        "height_mm": _positive_dim(getattr(drawing_record, "height_mm", None)),
        "profile_dimensions": {},
        "section_preview": {},
        "section_image_path": str(getattr(drawing_record, "section_image_path", "") or "").strip(),
        "manual_section_crop": False,
        "has_rich_record": False,
        "has_title_context": hasattr(drawing_record, "drawing_title"),
        "has_dim_context": hasattr(drawing_record, "width_mm") or hasattr(drawing_record, "height_mm"),
        "has_section_context": hasattr(drawing_record, "section_image_path"),
        "has_version_context": bool(getattr(drawing_record, "revision", "")),
    }


def _extract_ledger_data(ledger_record: Any) -> Optional[Dict[str, Any]]:
    """健壮地从总账字典或 state 中提取总账字段"""
    if ledger_record is None:
        return None

    if isinstance(ledger_record, dict):
        # 兼容 BusinessFieldsPanel.state 结构
        if "values" in ledger_record and isinstance(ledger_record["values"], (list, tuple)):
            vals = ledger_record["values"]
            led_no = str(vals[2]) if len(vals) > 2 and vals[2] is not None else ""
            led_mat = str(vals[3]) if len(vals) > 3 and vals[3] is not None else ""
            led_w = _positive_dim(vals[5]) if len(vals) > 5 else None
            led_h = _positive_dim(vals[6]) if len(vals) > 6 else None
            led_surface = str(vals[14]) if len(vals) > 14 and vals[14] is not None else ""
            rec = ledger_record.get("record") or {}
            led_status = str(rec.get("status") or rec.get("admission_status") or "").strip().lower()
            led_void = bool(rec.get("is_void")) or led_status in ("void", "superseded", "deleted")
            is_matched = bool(ledger_record.get("row") or rec)
            return {
                "ledger_no": led_no.strip(),
                "material": led_mat.strip(),
                "width_mm": led_w,
                "height_mm": led_h,
                "revision": str(rec.get("revision") or "").strip(),
                "surface": led_surface.strip(),
                "status": led_status,
                "is_void": led_void,
                "is_matched": is_matched,
            }

        # 常规 ledger_records 字典
        led_no = str(
            ledger_record.get("raw_drawing_no")
            or ledger_record.get("normalized_drawing_no")
            or ledger_record.get("drawing_no")
            or ""
        ).strip()
        led_mat = str(ledger_record.get("material") or "").strip()
        led_surface = str(ledger_record.get("remark") or ledger_record.get("notes") or "").strip()
        led_status = str(ledger_record.get("status") or ledger_record.get("admission_status") or "").strip().lower()
        led_void = bool(ledger_record.get("is_void")) or led_status in ("void", "superseded", "deleted")
        return {
            "ledger_no": led_no,
            "material": led_mat,
            "width_mm": _positive_dim(ledger_record.get("width_mm")),
            "height_mm": _positive_dim(ledger_record.get("height_mm")),
            "revision": str(ledger_record.get("revision") or "").strip(),
            "surface": led_surface,
            "status": led_status,
            "is_void": led_void,
            "is_matched": True,
        }

    # 处理属性对象
    led_no = str(getattr(ledger_record, "drawing_no", "") or getattr(ledger_record, "raw_drawing_no", "") or "").strip()
    led_mat = str(getattr(ledger_record, "material", "") or "").strip()
    led_status = str(getattr(ledger_record, "status", "") or "").strip().lower()
    led_void = bool(getattr(ledger_record, "is_void", False) or led_status in ("void", "superseded", "deleted"))
    return {
        "ledger_no": led_no,
        "material": led_mat,
        "width_mm": _positive_dim(getattr(ledger_record, "width_mm", None)),
        "height_mm": _positive_dim(getattr(ledger_record, "height_mm", None)),
        "revision": str(getattr(ledger_record, "revision", "") or "").strip(),
        "surface": "",
        "status": led_status,
        "is_void": led_void,
        "is_matched": True,
    }


def evaluate_review_item(
    drawing_record: Any,
    ledger_record: Optional[Any] = None,
    *,
    engine: Optional[EngineeringRuleEngine] = None,
) -> List[Dict[str, Any]]:
    """对单条审核图纸及关联总账记录执行离线工程规则比对。

    :param drawing_record: 图纸记录（dict 或对象，含 drawing_no, material, anomaly_flags 等）
    :param ledger_record: 关联总账记录或面板状态（dict 或对象，若无则为 None）
    :param engine: 可选外部注入的规则引擎实例，默认懒加载单例
    :return: 结构化结果列表，按严重度（error > warning > ok）排序
    """
    rule_engine = engine or EngineeringRuleEngine()
    dwg = _extract_drawing_data(drawing_record)
    led = _extract_ledger_data(ledger_record)

    results: List[Dict[str, Any]] = []

    dwg_no = dwg["drawing_no"]
    dwg_mat = dwg["material"]
    dwg_flags = set(dwg["anomaly_flags"])

    has_ledger = led is not None and bool(led.get("is_matched") or led.get("ledger_no") or led.get("material"))
    led_no = led["ledger_no"] if led else ""
    led_mat = led["material"] if led else ""

    # ==========================================
    # 1. 材质清洗与五态冲突判断 (MAT-xxx)
    # ==========================================
    if dwg_mat or led_mat:
        mat_res = rule_engine.check_material_conflict(dwg_no, dwg_mat, led_mat)
        sev = mat_res.get("severity")
        cls = mat_res.get("classification", CLASSIFICATION_UNCERTAIN)
        norm_dwg, _, temper_dwg = rule_engine.normalize_material(dwg_mat)
        norm_led, _, temper_led = rule_engine.normalize_material(led_mat)

        if sev == "error":
            # 牌号不同或铝钢混配（明确冲突且达到阻断级）
            summary = f"材质冲突：图纸 [{norm_dwg or dwg_mat}] ≠ 总账 [{norm_led or led_mat}]"
            results.append({
                "level": "error",
                "classification": CLASSIFICATION_CONFLICT,
                "rule_name": "材质冲突",
                "summary": summary,
                "drawing_value": dwg_mat,
                "ledger_value": led_mat,
                "rule_id": "MAT-001",
                "requires_human_review": True,
            })
        elif cls == CLASSIFICATION_PARTIAL:
            # 同牌号部分一致（如 6005-T5 vs 6005）：保留完整数据，黄灯提示人工核对，不阻断
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_PARTIAL,
                "rule_name": "材质部分一致",
                "summary": f"材质部分一致：[{norm_dwg or dwg_mat}] 与 [{norm_led or led_mat}] 牌号相同但缺少热处理状态，请人工核对",
                "drawing_value": dwg_mat,
                "ledger_value": led_mat,
                "rule_id": "MAT-004",
                "requires_human_review": True,
            })
        elif sev == "warning":
            # 同牌号热处理状态明确冲突（如 6005-T5 vs 6005-T6）
            summary = f"热处理状态差异：图纸 [{temper_dwg or '未注'}] ≠ 总账 [{temper_led or '未注'}]"
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_CONFLICT,
                "rule_name": "热处理状态差异",
                "summary": summary,
                "drawing_value": dwg_mat,
                "ledger_value": led_mat,
                "rule_id": "MAT-002",
                "requires_human_review": True,
            })
        elif sev == "unknown":
            # 存在单侧或双侧未识别/缺失/无法解析
            if not dwg_mat:
                summary = "图纸未提取出材质" + (f"，总账登记为 [{led_mat}]" if led_mat else "")
                results.append({
                    "level": "warning",
                    "classification": CLASSIFICATION_MISSING,
                    "rule_name": "图纸材质缺失",
                    "summary": summary,
                    "drawing_value": "",
                    "ledger_value": led_mat,
                    "rule_id": "MAT-003",
                    "requires_human_review": True,
                })
            elif not led_mat and has_ledger:
                results.append({
                    "level": "warning",
                    "classification": CLASSIFICATION_MISSING,
                    "rule_name": "总账材质缺失",
                    "summary": f"总账未登记材质，图纸提取为 [{dwg_mat}]",
                    "drawing_value": dwg_mat,
                    "ledger_value": "",
                    "rule_id": "MAT-003",
                    "requires_human_review": True,
                })
            elif cls == CLASSIFICATION_UNCERTAIN:
                results.append({
                    "level": "warning",
                    "classification": CLASSIFICATION_UNCERTAIN,
                    "rule_name": "材质无法确定",
                    "summary": f"材质无法可靠解析：图纸 [{dwg_mat or '空'}] / 总账 [{led_mat or '空'}]，请人工核对",
                    "drawing_value": dwg_mat,
                    "ledger_value": led_mat,
                    "rule_id": "MAT-003",
                    "requires_human_review": True,
                })
        elif sev == "info":
            # 规范化后完全一致
            results.append({
                "level": "ok",
                "classification": CLASSIFICATION_MATCH,
                "rule_name": "材质一致",
                "summary": f"材质规范化一致 [{norm_dwg}]",
                "drawing_value": dwg_mat,
                "ledger_value": led_mat,
                "rule_id": "MAT-000",
                "requires_human_review": False,
            })
    else:
        # 双方均无材质
        results.append({
            "level": "warning",
            "classification": CLASSIFICATION_MISSING,
            "rule_name": "材质缺失",
            "summary": "图纸未提取出材质" + ("（总账亦未登记）" if has_ledger else ""),
            "drawing_value": "",
            "ledger_value": "",
            "rule_id": "MAT-003",
            "requires_human_review": True,
        })

    # 若人工尚未覆盖采用材质，补充检查图纸内部多来源材质（仅真实冲突/部分识别才告警）
    if not dwg.get("has_manual_material") and len(dwg.get("material_variants") or []) > 1:
        col_res = classify_material_collection(dwg["material_variants"], engine=rule_engine)
        if col_res["has_conflict"]:
            if col_res["conflict_kind"] == "alloy_conflict":
                results.append({
                    "level": "error",
                    "classification": CLASSIFICATION_CONFLICT,
                    "rule_name": "材质冲突",
                    "summary": f"图纸多处提取到不同牌号（{', '.join(dwg['material_variants'])}），请核实采用材质",
                    "drawing_value": ", ".join(dwg["material_variants"]),
                    "ledger_value": led_mat,
                    "rule_id": "MAT-001",
                    "requires_human_review": True,
                })
            else:
                results.append({
                    "level": "warning",
                    "classification": CLASSIFICATION_CONFLICT,
                    "rule_name": "热处理状态差异",
                    "summary": f"图纸多处提取到不同热处理状态（{', '.join(dwg['material_variants'])}），请人工核对",
                    "drawing_value": ", ".join(dwg["material_variants"]),
                    "ledger_value": led_mat,
                    "rule_id": "MAT-002",
                    "requires_human_review": True,
                })
        elif col_res["classification"] == CLASSIFICATION_PARTIAL:
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_PARTIAL,
                "rule_name": "材质部分一致",
                "summary": f"多来源材质部分一致（{', '.join(dwg['material_variants'])}），部分提取缺少热处理状态，保留完整材质待核对",
                "drawing_value": ", ".join(dwg["material_variants"]),
                "ledger_value": led_mat,
                "rule_id": "MAT-004",
                "requires_human_review": True,
            })

    # ==========================================
    # 2. 版本与作废状态判定 (VER-xxx, VOID-xxx, ROLE-xxx)
    # ==========================================
    if led and led.get("is_void"):
        results.append({
            "level": "error",
            "classification": CLASSIFICATION_CONFLICT,
            "rule_name": "版本冲突",
            "summary": "版本冲突：目标记录已作废",
            "drawing_value": dwg_no,
            "ledger_value": "已作废总账",
            "rule_id": "VER-001",
            "requires_human_review": True,
        })

    if dwg["is_void"]:
        st_cn = "疑似作废" if dwg["void_status"] in ("suspected", "suspected_void") else "已作废"
        results.append({
            "level": "warning",
            "classification": CLASSIFICATION_UNCERTAIN if dwg["void_status"] in ("suspected", "suspected_void") else CLASSIFICATION_CONFLICT,
            "rule_name": "图纸已作废",
            "summary": f"当前图纸已被标记为{st_cn}状态",
            "drawing_value": dwg["void_status"],
            "ledger_value": "",
            "rule_id": "VOID-001",
            "requires_human_review": True,
        })

    if "duplicate_no" in dwg_flags or "version_conflict" in dwg_flags:
        results.append({
            "level": "error",
            "classification": CLASSIFICATION_CONFLICT,
            "rule_name": "版本冲突",
            "summary": "同图号存在多个不同内容文件（Hash不一致），存在版本冲突",
            "drawing_value": "多版本冲突",
            "ledger_value": "",
            "rule_id": "ROLE-002",
            "requires_human_review": True,
        })

    dwg_rev = dwg.get("revision") or ""
    led_rev = (led or {}).get("revision") or ""
    ver_st = (dwg.get("version_status") or "").lower()
    if (
        ver_st in ("incomplete", "uncertain", "partial", "missing")
        or "version_incomplete" in dwg_flags
        or "version_uncertain" in dwg_flags
        or (dwg_rev and any(tok in dwg_rev.upper() for tok in ("?", "待", "草稿", "未知", "UNCERTAIN")))
        or (dwg.get("has_version_context") and not dwg_rev and bool(led_rev))
    ):
        results.append({
            "level": "warning",
            "classification": CLASSIFICATION_PARTIAL if ver_st in ("incomplete", "partial") else CLASSIFICATION_UNCERTAIN,
            "rule_name": "版本信息待核对",
            "summary": "版本信息不完整或无法确定，不影响审核，建议人工核对",
            "drawing_value": dwg_rev or "不完整/待确定",
            "ledger_value": led_rev,
            "rule_id": "VER-003",
            "requires_human_review": True,
        })

    # ==========================================
    # 3. 零件身份与图号匹配 (ID-xxx)
    # ==========================================
    if not dwg_no:
        # 缺失图号属于 MISSING（黄灯提示补录），不判定为红灯冲突
        results.append({
            "level": "warning",
            "classification": CLASSIFICATION_MISSING,
            "rule_name": "图号缺失",
            "summary": "图纸未提取到有效图号，请参考标题栏人工补录（不判定为冲突）",
            "drawing_value": "",
            "ledger_value": led_no,
            "rule_id": "ID-003",
            "requires_human_review": True,
        })
    else:
        id_res = rule_engine.analyze_part_identity(dwg_no)
        if id_res.get("identity_type") == "mirror_part":
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_UNCERTAIN,
                "rule_name": "镜像对称件",
                "summary": id_res["reason"],
                "drawing_value": dwg_no,
                "ledger_value": led_no,
                "rule_id": "ID-002",
                "requires_human_review": True,
            })

        if has_ledger and led_no:
            norm_d = re.sub(r"[\s_\-—]+", "", dwg_no).upper()
            norm_l = re.sub(r"[\s_\-—]+", "", led_no).upper()
            if norm_d != norm_l:
                results.append({
                    "level": "error",
                    "classification": CLASSIFICATION_CONFLICT,
                    "rule_name": "图号不匹配",
                    "summary": f"图号不匹配：图纸 [{dwg_no}] ≠ 总账 [{led_no}]",
                    "drawing_value": dwg_no,
                    "ledger_value": led_no,
                    "rule_id": "ID-004",
                    "requires_human_review": True,
                })

    if dwg.get("review_status") != "confirmed":
        if "conflict_candidates" in dwg_flags:
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_CONFLICT,
                "rule_name": "图号候选冲突",
                "summary": "同一图框内存在多个候选图号，需人工确认最终图号",
                "drawing_value": dwg_no or "多候选冲突",
                "ledger_value": led_no,
                "rule_id": "ID-005",
                "requires_human_review": True,
            })
        elif "semantic_incomplete_no" in dwg_flags:
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_PARTIAL,
                "rule_name": "图号语义不完整",
                "summary": "仅提取到项目前缀或语义线索，缺少完整图号，请人工核对",
                "drawing_value": dwg_no,
                "ledger_value": led_no,
                "rule_id": "ID-006",
                "requires_human_review": True,
            })
        elif "only_filename_evidence" in dwg_flags or "low_confidence" in dwg_flags:
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_UNCERTAIN,
                "rule_name": "图号待核对",
                "summary": "图号仅来自文件名或置信度较低，请对照标题栏人工确认",
                "drawing_value": dwg_no,
                "ledger_value": led_no,
                "rule_id": "ID-006",
                "requires_human_review": True,
            })

    # ==========================================
    # 4. 图名、宽高、截面及图框质量提示 (TITLE-xxx, DIM-xxx, SEC-xxx, FRAME-xxx, IMG-xxx)
    # ==========================================
    if dwg.get("has_title_context"):
        if not dwg.get("drawing_title"):
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_MISSING,
                "rule_name": "图名缺失",
                "summary": "未识别到图纸名称，不影响审核，建议人工核对补全",
                "drawing_value": "",
                "ledger_value": "",
                "rule_id": "TITLE-001",
                "requires_human_review": True,
            })
        elif dwg.get("title_status") in ("merged_code_only", "project_plus_part_name") and not dwg.get("manual_title_overridden"):
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_PARTIAL,
                "rule_name": "图名待核对",
                "summary": "图纸名称提取不完整，建议人工核对",
                "drawing_value": dwg.get("drawing_title", ""),
                "ledger_value": "",
                "rule_id": "TITLE-002",
                "requires_human_review": True,
            })

    if dwg.get("has_dim_context"):
        dwg_w = dwg.get("width_mm")
        dwg_h = dwg.get("height_mm")
        prof_dim = dwg.get("profile_dimensions") or {}
        if dwg_w is not None and dwg_h is not None:
            led_w = (led or {}).get("width_mm")
            led_h = (led or {}).get("height_mm")
            if led_w is not None and led_h is not None and (abs(dwg_w - led_w) > 0.5 or abs(dwg_h - led_h) > 0.5):
                results.append({
                    "level": "warning",
                    "classification": CLASSIFICATION_CONFLICT,
                    "rule_name": "宽高待核对",
                    "summary": f"截面宽高与总账存在差异（图纸 {dwg_w:g}×{dwg_h:g} ≠ 总账 {led_w:g}×{led_h:g} mm），请人工核对",
                    "drawing_value": f"{dwg_w:g}×{dwg_h:g}",
                    "ledger_value": f"{led_w:g}×{led_h:g}",
                    "rule_id": "DIM-003",
                    "requires_human_review": True,
                })
        elif dwg_w is not None or dwg_h is not None:
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_PARTIAL,
                "rule_name": "宽高部分缺失",
                "summary": "仅识别到单侧截面尺寸（总宽或总高缺失），不影响审核，可人工核对补全",
                "drawing_value": f"{dwg_w or '缺失'}×{dwg_h or '缺失'}",
                "ledger_value": "",
                "rule_id": "DIM-001",
                "requires_human_review": True,
            })
        else:
            dim_reason = str(prof_dim.get("reason") or prof_dim.get("failure_reason") or "").strip()
            is_dim_uncertain = prof_dim.get("failure_reason") in ("CANDIDATE_CONFLICT", "AMBIGUOUS_SUBJECT") or "不确定" in dim_reason
            results.append({
                "level": "warning",
                "classification": CLASSIFICATION_UNCERTAIN if is_dim_uncertain else CLASSIFICATION_MISSING,
                "rule_name": "宽高识别不确定" if is_dim_uncertain else "宽高缺失",
                "summary": f"截面总宽/总高{'识别不确定' if is_dim_uncertain else '未提取到'}，不影响审核，可人工核对或框选识别",
                "drawing_value": "",
                "ledger_value": "",
                "rule_id": "DIM-002" if is_dim_uncertain else "DIM-001",
                "requires_human_review": True,
            })

    if dwg.get("has_section_context"):
        sec_prev = dwg.get("section_preview") or {}
        sec_path = dwg.get("section_image_path") or ""
        if not (dwg.get("manual_section_crop") and sec_path):
            if sec_prev and sec_prev.get("verified") is False:
                sec_reason = str(sec_prev.get("reason") or "未能确定主体归属")
                results.append({
                    "level": "warning",
                    "classification": CLASSIFICATION_UNCERTAIN,
                    "rule_name": "截面图待核对",
                    "summary": f"截面图提取失败或无法确定归属（{sec_reason}），不影响审核，可人工框选",
                    "drawing_value": "提取失败/归属待定",
                    "ledger_value": "",
                    "rule_id": "SEC-001",
                    "requires_human_review": True,
                })
            elif not sec_path and not sec_prev.get("verified"):
                results.append({
                    "level": "warning",
                    "classification": CLASSIFICATION_MISSING,
                    "rule_name": "截面图缺失",
                    "summary": "未提取到截面图，不影响审核，可人工框选",
                    "drawing_value": "",
                    "ledger_value": "",
                    "rule_id": "SEC-001",
                    "requires_human_review": True,
                })

    if dwg.get("s2_blocked"):
        reasons = "; ".join(dwg.get("s2_blocking_reasons") or []) or "独立审校检测到阻断级异常"
        results.append({
            "level": "error",
            "classification": CLASSIFICATION_CONFLICT,
            "rule_name": "独立审校阻断",
            "summary": f"独立审校阻断：{reasons}",
            "drawing_value": dwg.get("review_status") or "review_blocked",
            "ledger_value": "",
            "rule_id": "S2-001",
            "requires_human_review": True,
        })

    if "uncertain_split_boundary" in dwg_flags or "frameless_uncertain" in dwg_flags:
        results.append({
            "level": "warning",
            "classification": CLASSIFICATION_UNCERTAIN,
            "rule_name": "图框边界存疑",
            "summary": "存在中度重叠图框或拆分边界不确定",
            "drawing_value": "边界存疑",
            "ledger_value": "",
            "rule_id": "FRAME-001",
            "requires_human_review": True,
        })

    if "low_image_quality" in dwg_flags:
        results.append({
            "level": "warning",
            "classification": CLASSIFICATION_UNCERTAIN,
            "rule_name": "清晰度低",
            "summary": "扫描件清晰度较低，存在模糊或低对比度",
            "drawing_value": "低质扫描",
            "ledger_value": "",
            "rule_id": "IMG-001",
            "requires_human_review": True,
        })

    if "orientation_uncertain" in dwg_flags:
        results.append({
            "level": "warning",
            "classification": CLASSIFICATION_UNCERTAIN,
            "rule_name": "方向待核对",
            "summary": "图纸旋转方向不确定，建议人工核对",
            "drawing_value": "方向待核对",
            "ledger_value": "",
            "rule_id": "IMG-002",
            "requires_human_review": True,
        })

    # ==========================================
    # 5. 排序与绿灯汇总结算
    # ==========================================
    level_order = {"error": 0, "warning": 1, "ok": 2}
    results.sort(key=lambda r: (level_order.get(r["level"], 3), r["rule_name"]))

    has_issues = any(r["level"] in ("error", "warning") for r in results)
    if not has_issues:
        # 完全无冲突，输出紧凑单行通过状态
        return [{
            "level": "ok",
            "classification": CLASSIFICATION_MATCH,
            "rule_name": "规则校验通过",
            "summary": "规则校验通过 · 无材质/版本冲突",
            "drawing_value": dwg_mat or dwg_no,
            "ledger_value": led_mat or led_no,
            "rule_id": "PASS-000",
            "requires_human_review": False,
        }]

    # 存在告警或错误时，过滤掉纯 ok 选项，突出重点差异
    filtered = [r for r in results if r["level"] in ("error", "warning")]
    return filtered or results
