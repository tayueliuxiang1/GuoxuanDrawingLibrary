"""自动审核判断逻辑专项测试：缺失/部分识别不阻断，真实冲突按风险分级。

覆盖材质、图号、图名、宽高、截面、版本及原有高风险阻断保护；所有断言均使用
纯函数与隔离数据，不访问正式数据库、原始图纸或黄金数据集。
"""
from __future__ import annotations

from core.agent.reviewer import classify_material_evidence, is_high_risk_m3_discrepancy
from core.rules import evaluate_review_item
from core.rules.engineering_rule_engine import (
    CLASSIFICATION_CONFLICT,
    CLASSIFICATION_MATCH,
    CLASSIFICATION_MISSING,
    CLASSIFICATION_PARTIAL,
    CLASSIFICATION_UNCERTAIN,
)
from modules.ledger_linker import _evaluate_material_conflict


def _levels(results):
    return [r.get("level") for r in results]


def test_material_partial_6005_t5_vs_6005_is_warning_not_blocking():
    results = evaluate_review_item(
        {"drawing_no": "TEST-PARTIAL", "material": "6005-T5"},
        {"drawing_no": "TEST-PARTIAL", "material": "6005"},
    )
    assert "error" not in _levels(results)
    partial = next(r for r in results if r["rule_id"] == "MAT-004")
    assert partial["level"] == "warning"
    assert partial["classification"] == CLASSIFICATION_PARTIAL
    assert "缺少热处理状态" in partial["summary"]


def test_material_exact_6005_t5_passes():
    results = evaluate_review_item(
        {"drawing_no": "TEST-MATCH", "material": "6005-T5"},
        {"drawing_no": "TEST-MATCH", "material": "6005-T5"},
    )
    assert _levels(results) == ["ok"]
    assert results[0]["rule_id"] == "PASS-000"
    assert results[0]["classification"] == CLASSIFICATION_MATCH


def test_material_alloy_conflict_6005_t5_vs_6063_t5_is_real_conflict():
    results = evaluate_review_item(
        {"drawing_no": "TEST-ALLOY", "material": "6005-T5"},
        {"drawing_no": "TEST-ALLOY", "material": "6063-T5"},
    )
    conflict = next(r for r in results if r["rule_id"] == "MAT-001")
    assert conflict["level"] == "error"
    assert conflict["classification"] == CLASSIFICATION_CONFLICT


def test_material_temper_conflict_6005_t5_vs_6005_t6_is_warning_conflict():
    results = evaluate_review_item(
        {"drawing_no": "TEST-TEMPER", "material": "6005-T5"},
        {"drawing_no": "TEST-TEMPER", "material": "6005-T6"},
    )
    assert "error" not in _levels(results)
    conflict = next(r for r in results if r["rule_id"] == "MAT-002")
    assert conflict["level"] == "warning"
    assert conflict["classification"] == CLASSIFICATION_CONFLICT


def test_drawing_no_missing_does_not_block():
    results = evaluate_review_item(
        {"material": "6005-T5"},
        {"drawing_no": "LEDGER-01", "material": "6005-T5"},
    )
    assert "error" not in _levels(results)
    missing = next(r for r in results if r["rule_id"] == "ID-003")
    assert missing["level"] == "warning"
    assert missing["classification"] == CLASSIFICATION_MISSING


def test_drawing_title_missing_does_not_block():
    drawing = {
        "drawing_no": "TEST-TITLE",
        "material": "6005-T5",
        "metadata_json": {"recognition_evidence": {"title_status": "recognized"}},
    }
    results = evaluate_review_item(drawing, None)
    assert "error" not in _levels(results)
    missing = next(r for r in results if r["rule_id"] == "TITLE-001")
    assert missing["level"] == "warning"
    assert missing["classification"] == CLASSIFICATION_MISSING


def test_width_height_missing_does_not_block():
    drawing = {
        "drawing_no": "TEST-DIM",
        "material": "6005-T5",
        "metadata_json": {
            "recognition_evidence": {"profile_dimensions": {"status": "not_extracted"}}
        },
    }
    results = evaluate_review_item(drawing, None)
    assert "error" not in _levels(results)
    missing = next(r for r in results if r["rule_id"] == "DIM-001")
    assert missing["level"] == "warning"
    assert missing["classification"] in (CLASSIFICATION_MISSING, CLASSIFICATION_UNCERTAIN)


def test_section_extraction_failure_does_not_block():
    drawing = {
        "drawing_no": "TEST-SEC",
        "material": "6005-T5",
        "metadata_json": {
            "recognition_evidence": {
                "section_preview": {"verified": False, "reason": "未能确定主体归属"}
            }
        },
    }
    results = evaluate_review_item(drawing, None)
    assert "error" not in _levels(results)
    uncertain = next(r for r in results if r["rule_id"] == "SEC-001")
    assert uncertain["level"] == "warning"
    assert uncertain["classification"] == CLASSIFICATION_UNCERTAIN
    assert "不影响审核" in uncertain["summary"]


def test_version_uncertain_prompts_human_check_without_blocking():
    drawing = {
        "drawing_no": "TEST-VER",
        "material": "6005-T5",
        "metadata_json": {
            "recognition_evidence": {"version_status": "uncertain", "revision": "?版"}
        },
    }
    results = evaluate_review_item(drawing, None)
    assert "error" not in _levels(results)
    uncertain = next(r for r in results if r["rule_id"] == "VER-003")
    assert uncertain["level"] == "warning"
    assert uncertain["classification"] == CLASSIFICATION_UNCERTAIN


def test_original_high_risk_blocking_rules_still_active():
    void_results = evaluate_review_item(
        {"drawing_no": "TEST-VOID", "material": "6005-T5"},
        {"drawing_no": "TEST-VOID", "material": "6005-T5", "status": "void"},
    )
    assert any(r["rule_id"] == "VER-001" and r["level"] == "error" for r in void_results)

    conflict_results = evaluate_review_item(
        {
            "drawing_no": "TEST-DUP",
            "material": "6005-T5",
            "anomaly_flags": ["duplicate_no"],
        },
        None,
    )
    assert any(r["rule_id"] == "ROLE-002" and r["level"] == "error" for r in conflict_results)


def test_independent_review_material_classification():
    partial = classify_material_evidence(["6005"], ["6005-T5"])
    assert partial["classification"] == CLASSIFICATION_PARTIAL
    assert partial["has_conflict"] is False

    alloy = classify_material_evidence(["6063-T5"], ["6005-T5"])
    assert alloy["classification"] == CLASSIFICATION_CONFLICT
    assert alloy["conflict_kind"] == "alloy_conflict"

    temper = classify_material_evidence(["6005-T6"], ["6005-T5"])
    assert temper["classification"] == CLASSIFICATION_CONFLICT
    assert temper["conflict_kind"] == "temper_conflict"

    missing = classify_material_evidence([], [])
    assert missing["classification"] == CLASSIFICATION_MISSING
    assert missing["has_conflict"] is False


def test_independent_review_only_high_risk_discrepancies_block():
    assert is_high_risk_m3_discrepancy("M3 声明图号 X 与独立首选图号 Y 不一致") is True
    assert is_high_risk_m3_discrepancy("M3 候选集合与原件独立结构化图号完全不交") is True
    assert is_high_risk_m3_discrepancy("M3 材质牌号冲突: 声明 6063-T5 与独立 6005-T5 不一致") is True
    assert is_high_risk_m3_discrepancy("M3 材质热处理状态冲突: 声明 6005-T6 与独立 6005-T5 不一致") is False
    assert is_high_risk_m3_discrepancy("材质部分一致提示: 6005-T5 与 6005") is False


def test_ledger_linker_partial_and_missing_are_not_conflicts():
    is_conflict, detail = _evaluate_material_conflict(
        "6005-T5",
        {"extracted_material": "6005", "material_variants": ["6005"], "internal_conflict": False},
    )
    assert is_conflict is False and detail == ""

    is_conflict, detail = _evaluate_material_conflict(
        "",
        {"extracted_material": "6005-T5", "material_variants": ["6005-T5"], "internal_conflict": False},
    )
    assert is_conflict is False and detail == ""

    is_conflict, detail = _evaluate_material_conflict(
        "6005-T5",
        {"extracted_material": "6063-T5", "material_variants": ["6063-T5"], "internal_conflict": False},
    )
    assert is_conflict is True and "牌号冲突" in detail

    is_conflict, detail = _evaluate_material_conflict(
        "6005-T5",
        {"extracted_material": "6005-T6", "material_variants": ["6005-T6"], "internal_conflict": False},
    )
    assert is_conflict is True and "热处理状态冲突" in detail


def test_uncertain_material_is_not_treated_as_conflict():
    result = classify_material_evidence(["未知合金XYZ"], ["6005-T5"])
    assert result["classification"] == CLASSIFICATION_UNCERTAIN
    assert result["has_conflict"] is False
