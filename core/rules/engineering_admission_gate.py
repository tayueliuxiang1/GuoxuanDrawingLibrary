"""统一工程规则入库门禁（Core，纯数据、无 UI 依赖）。

设计原则：
- 复用 ``core.rules.review_evaluator.evaluate_review_item`` 的既有判定，不复制第二套 MAT/ID 正则。
- 规则输入来自当前受控数据库行与既有总账 receipt 关联，绝不信任调用方传入的 PASS / 快照 / 覆盖布尔。
- 结果四态：PASS / REVIEW_REQUIRED / BLOCKED / INCONCLUSIVE；INCONCLUSIVE 绝不降级为 PASS。
- 指纹使用 ``json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`` 稳定序列化，
  不依赖字典遍历顺序或展示文案。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.rules.review_evaluator import evaluate_review_item

POLICY_VERSION = "v1.2-engineering-gate-1"

PASS = "PASS"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
BLOCKED = "BLOCKED"
INCONCLUSIVE = "INCONCLUSIVE"

# 可由工程人工决定覆盖的 Error 规则；VOID/强制安全条件不在其中。
OVERRIDABLE_ERROR_RULES = frozenset({"MAT-001", "ID-004"})

# 总账重号导致的关联歧义：不是图纸本身违规，允许单张界面在人工明确核对归属后放行。
AMBIGUOUS_LEDGER_PROBLEM = "图号在总账中存在多条记录，关联歧义，请人工确认"


def is_ambiguous_ledger_problem(reason: str) -> bool:
    """仅识别"重号关联歧义"这一种 INCONCLUSIVE，其他不确定原因仍一律禁止放行。"""
    return str(reason or "").strip() == AMBIGUOUS_LEDGER_PROBLEM


def stable_fingerprint(payload: Any) -> str:
    """稳定、可重复的规范化序列化指纹。"""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _meta(row: Dict[str, Any]) -> Dict[str, Any]:
    raw = row.get("metadata_json") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _norm(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if not ch.isspace()).casefold()


def resolve_ledger_record(db, drawing_row: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """定位当前图纸应比对的总账记录。返回 (record, 问题说明)。

    关联依据（按优先级）：
      1. metadata.ledger_admission{workbook,sheet,row}（入库后写入的精确业务凭据）
      2. ledger_file_links(record_id, file_path)（导入阶段按图号匹配建立的关联）
      3. 图号候选推荐：drawing_no 唯一匹配到 ledger_records.normalized_drawing_no
    关联凭据（1/2）定位到"图号不同的行"时，ID-004 正常触发（这是真实冲突）；
    图号候选（3）仅用于材质对照，不构成"图号相等"的循环——图号一致时 ID-004 本就不触发。

    问题说明仅用于「关联歧义/凭据失效」；返回 (None, None) 表示"总账中无此图号
    （新图号补充入库），无可比对的关联记录"，由调用方按业务例外处理，不得伪装 PASS。
    """
    meta = _meta(drawing_row)
    receipt = meta.get("ledger_admission") or {}
    drawing_no = str(drawing_row.get("drawing_no") or "").strip().upper()
    with db.connect() as conn:
        # 1) receipt 精确定位
        if receipt.get("sheet") and receipt.get("row"):
            all_imports = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM ledger_imports WHERE library_id=? ORDER BY id DESC",
                    (int(drawing_row["library_id"]),),
                ).fetchall()
            ]
            if receipt.get("workbook"):
                target_wb = str(Path(str(receipt["workbook"])).resolve()).casefold()
                imports = [
                    i for i in all_imports
                    if str(Path(str(i.get("workbook_path") or "")).resolve()).casefold() == target_wb
                ]
                if not imports:
                    # 检查是否属于其他图库
                    all_other = conn.execute("SELECT * FROM ledger_imports").fetchall()
                    if any(str(Path(str(r["workbook_path"] or "")).resolve()).casefold() == target_wb for r in all_other):
                        return None, "receipt 对应总账属于其他图库"
                    return None, "receipt 对应的当前总账导入不存在"
            else:
                imports = all_imports
            if not imports:
                return None, "receipt 对应的当前总账导入不存在"
            found = []
            for imp in imports:
                rows = conn.execute(
                    "SELECT * FROM ledger_records WHERE import_id=? AND sheet_name=? AND row_index=?",
                    (imp["id"], str(receipt["sheet"]), int(receipt["row"])),
                ).fetchall()
                found.extend(dict(r) for r in rows)
            if len(found) > 1:
                return None, "receipt 定位到多条总账记录，关联歧义"
            if found:
                return found[0], None
        # 2) 文件链接定位
        for path_key in ("official_file_path", "staging_file_path", "derived_file_path"):
            candidate = drawing_row.get(path_key)
            if not candidate:
                continue
            target = str(Path(str(candidate)).resolve()).casefold()
            found = [
                dict(r) for r in conn.execute(
                    "SELECT DISTINCT l.* FROM ledger_records l "
                    "JOIN ledger_file_links f ON f.record_id=l.id WHERE f.file_path=?",
                    (target,),
                ).fetchall()
            ]
            if len(found) > 1:
                return None, "文件链接定位到多条总账记录，关联歧义"
            if found:
                return found[0], None
        # 3) 图号候选推荐：唯一匹配总账行用于材质对照
        if drawing_no:
            try:
                from modules.drawing_identity import normalize_drawing_no
                norm = normalize_drawing_no(drawing_no)
            except Exception:
                norm = drawing_no
            rows = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM ledger_records WHERE normalized_drawing_no=? "
                    "ORDER BY import_id DESC, id ASC",
                    (norm,),
                ).fetchall()
            ]
            if len(rows) > 1:
                return None, AMBIGUOUS_LEDGER_PROBLEM
            if rows:
                return rows[0], None
    return None, None  # 新图号：总账中暂无此图号，无关联记录（业务允许补充新增）


def ledger_fingerprint(record: Optional[Dict[str, Any]]) -> str:
    """总账参与比对字段的内容指纹；无关联返回空串指纹。"""
    if not record:
        return stable_fingerprint({"linked": False})
    keys = ("raw_drawing_no", "normalized_drawing_no", "material", "remark", "notes")
    return stable_fingerprint({k: record.get(k) for k in keys})


def evaluate_gate(
    db,
    drawing_row: Dict[str, Any],
    *,
    new_drawing_no: str,
    material_override: Optional[str] = None,
) -> Dict[str, Any]:
    """对最终拟入库字段执行统一工程规则预检。

    ``new_drawing_no`` 为本次入库最终图号（不是过期草稿）；``material_override`` 为单张界面
    已保存的材质字段。返回结构化 gate 结果。
    """
    effective = dict(drawing_row)
    effective["drawing_no"] = str(new_drawing_no or "").strip().upper()
    if material_override is not None:
        effective["material"] = str(material_override).strip()
        meta = _meta(effective)
        meta["manual_confirmed_material"] = str(material_override).strip()
        effective["metadata_json"] = json.dumps(meta, ensure_ascii=False)

    record, problem = resolve_ledger_record(db, effective)
    if problem:
        # 关联歧义 / 凭据失效：无法可靠判断，绝不默认放行。
        # 但"总账重号"只是无法做总账对照，图纸自身规则仍必须执行，
        # 否则人工确认后会把 VOID/材质等冲突一起跳过。
        if not is_ambiguous_ledger_problem(problem):
            return _result(INCONCLUSIVE, [], [], problem, record)
        drawing_results = evaluate_review_item(effective, None)
        drawing_errors = [r for r in drawing_results if r.get("level") == "error"]
        drawing_warnings = [r for r in drawing_results if r.get("level") == "warning"]
        error_ids = sorted({str(r.get("rule_id", "")) for r in drawing_errors})
        forced = [rid for rid in error_ids if rid not in OVERRIDABLE_ERROR_RULES]
        drawing_only_status = (
            BLOCKED if forced else REVIEW_REQUIRED if error_ids else PASS
        )
        gate = _result(INCONCLUSIVE, error_ids, drawing_warnings, problem, None)
        gate["ledger_ambiguous"] = True
        gate["drawing_only_status"] = drawing_only_status
        gate["rule_fingerprint"] = stable_fingerprint({
            "errors": error_ids,
            "warnings": sorted({str(r.get("rule_id", "")) for r in drawing_warnings}),
            "drawing_no": effective["drawing_no"],
            "ledger_no": None,
            "material": _extract_material(effective),
            "ledger_material": None,
        })
        return gate
    if not effective["drawing_no"]:
        return _result(BLOCKED, ["ID-003"], [], "正式入库必须提供有效图号", record)
    # record 为 None 且无 problem：新图号，总账中无对应记录（业务允许补充新增）。
    # 此时仅做图纸自身规则评估（ROLE-002 版本冲突、VOID 等），
    # MAT/ID 总账对照因无可比对记录而跳过——不伪装 PASS，结果由下方统一结算。

    results = evaluate_review_item(effective, record)
    errors = [r for r in results if r.get("level") == "error"]
    warnings = [r for r in results if r.get("level") == "warning"]
    error_ids = sorted({str(r.get("rule_id", "")) for r in errors})

    forced = [rid for rid in error_ids if rid not in OVERRIDABLE_ERROR_RULES]
    if forced:
        return _result(BLOCKED, error_ids, warnings, "存在不可由工程审批覆盖的强制规则冲突", record)

    rule_fp = stable_fingerprint({
        "errors": error_ids,
        "warnings": sorted({str(r.get("rule_id", "")) for r in warnings}),
        "drawing_no": effective["drawing_no"],
        "ledger_no": (record or {}).get("raw_drawing_no"),
        "material": _extract_material(effective),
        "ledger_material": (record or {}).get("material"),
    })
    if error_ids:
        return _result(REVIEW_REQUIRED, error_ids, warnings, "存在需人工决定的工程冲突", record, rule_fp)
    return _result(PASS, [], warnings, "工程规则检查通过", record, rule_fp)


def _extract_material(row: Dict[str, Any]) -> str:
    meta = _meta(row)
    if "manual_confirmed_material" in meta:
        return str(meta.get("manual_confirmed_material") or "").strip()
    return str(meta.get("extracted_material") or row.get("material") or "").strip()


def record_conflict_decision(
    db,
    drawing_id: int,
    *,
    new_drawing_no: str,
    material_override: Optional[str] = None,
    decision: str = "approve",
    reason: str = "",
    operator: str = "",
) -> Dict[str, Any]:
    """单张 UI 人工确认后调用：基于当前持久化字段重算门禁并落一条人工决定。

    只读当前数据库记录做规则评估，不信任调用方传入的规则结果；决定与当前
    版本/哈希/总账/规则/政策绑定。返回 gate 结果与 decision_id。
    """
    row = db.get_drawing(int(drawing_id))
    if not row:
        raise ValueError("图纸记录不存在，无法记录审核决定")
    gate = evaluate_gate(db, row, new_drawing_no=new_drawing_no, material_override=material_override)
    eligible = gate["status"] == REVIEW_REQUIRED or (
        gate["status"] == INCONCLUSIVE and gate.get("ledger_ambiguous")
        and gate.get("drawing_only_status") == REVIEW_REQUIRED
    )
    if not eligible:
        raise ValueError(f"当前规则状态为 {gate['status']}，无需或不允许记录工程冲突决定")
    decision_id = db.record_review_decision(
        drawing_id=int(drawing_id),
        drawing_version=int(row["version"]),
        derived_sha256=str(row["derived_sha256"] or ""),
        ledger_record_id=gate["ledger_record_id"],
        ledger_fingerprint=gate["ledger_fingerprint"],
        rule_fingerprint=gate["rule_fingerprint"],
        rule_policy_version=gate["policy_version"],
        decision=decision,
        reason=reason,
        operator=operator,
    )
    return {"gate": gate, "decision_id": decision_id}


def _result(status, error_ids, warnings, reason, record, rule_fp="") -> Dict[str, Any]:
    return {
        "status": status,
        "error_rule_ids": list(error_ids),
        "warnings": [{"rule_id": r.get("rule_id"), "summary": r.get("summary")} for r in warnings],
        "reason": reason,
        "ledger_record_id": int(record["id"]) if record and record.get("id") else None,
        "ledger_fingerprint": ledger_fingerprint(record),
        "rule_fingerprint": rule_fp,
        "policy_version": POLICY_VERSION,
    }
