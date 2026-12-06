"""总账重号歧义时，图纸自身规则不能被一并跳过。"""
from __future__ import annotations

from core.rules import engineering_admission_gate as gate


def test_ambiguous_gate_still_evaluates_drawing_rules(monkeypatch):
    monkeypatch.setattr(
        gate, "resolve_ledger_record",
        lambda db, row: (None, gate.AMBIGUOUS_LEDGER_PROBLEM),
    )
    monkeypatch.setattr(
        gate, "evaluate_review_item",
        lambda row, record: [{"level": "error", "rule_id": "VOID-001", "summary": "已作废"}],
    )
    result = gate.evaluate_gate(
        object(), {"drawing_no": "TEST-01", "metadata_json": "{}"},
        new_drawing_no="TEST-01",
    )
    assert result["status"] == gate.INCONCLUSIVE
    assert result["ledger_ambiguous"] is True
    assert result["drawing_only_status"] == gate.BLOCKED
    assert "VOID-001" in result["error_rule_ids"]
    assert result["rule_fingerprint"]
