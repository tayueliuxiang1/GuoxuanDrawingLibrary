"""V1.2 阶段四/最终修复：MAT/ID 工程规则跨入库入口门禁的隔离验收。

修复前：本文件的用例刻意验证"绕过成功"（冲突图纸可经批量/自动/内部 API 入库），
作为 P1 缺陷证据。修复后：同一批输入改为验证正确行为——无有效人工决定的
MAT-001/ID-004 冲突在所有入口一律阻断；有匹配的已落库决定方可放行。

设计约束：仅用 tmp_path 合成图纸/SQLite/总账，绝不访问生产库/真实图纸/真实总账。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.database import DatabaseManager
from core.hashing import sha256_file
from core.rules import evaluate_review_item
from core.rules.engineering_admission_gate import (
    BLOCKED, INCONCLUSIVE, PASS, REVIEW_REQUIRED, evaluate_gate, record_conflict_decision,
)

from tests.conftest import seed_ledger_import

ORIGINAL_BYTES = b"ORIGINAL MASTER - NEVER MOVE"
SHEET = "总账"


def _make_group(tmp_path, *, drawing_no, material, ledger_no=None, ledger_material=None,
                with_receipt=True, void_status="valid", review_status="pending_review", lib_code="S4"):
    """构造合成图纸 + 隔离库 + 已 seed 总账，并把图纸绑定到总账某一行（receipt）。"""
    db = DatabaseManager(tmp_path / "gate.db")
    db.initialize()
    lib = db.create_library(lib_code, "最终门禁隔离验收", str(tmp_path))
    seed_ledger_import(db, lib, tmp_path)
    imp = db.get_latest_ledger_import()
    pending = tmp_path / "PendingReview"
    official = tmp_path / "OfficialLibrary"
    (pending / "batch").mkdir(parents=True, exist_ok=True)
    official.mkdir(exist_ok=True)
    original = tmp_path / "original_master.dwg"
    original.write_bytes(ORIGINAL_BYTES)
    split = pending / "batch" / f"u_{abs(hash(drawing_no)) % 100000}.dwg"
    split.write_bytes(b"SYNTHETIC SPLIT UNIT")
    ledger_no = drawing_no if ledger_no is None else ledger_no
    ledger_material = material if ledger_material is None else ledger_material
    row_index = 2
    meta = {
        "integrity_ok": True,
        "recognition_evidence": {"extracted_material": material, "material_variants": [material]},
        "anomaly_flags": [],
    }
    if with_receipt:
        from core.database import utc_now_iso
        with db.connect() as conn:
            conn.execute(
                """INSERT INTO ledger_records(import_id, sheet_name, row_index, raw_drawing_no,
                   normalized_drawing_no, material, updated_at) VALUES (?,?,?,?,?,?,?)""",
                (imp["id"], SHEET, row_index, ledger_no, ledger_no, ledger_material, utc_now_iso()),
            )
        meta["ledger_admission"] = {"workbook": imp["workbook_path"], "sheet": SHEET, "row": row_index}
    did = db.add_drawing_record(
        library_id=lib, source_name="s4", source_file_path=str(original),
        source_sha256=sha256_file(original), derived_file_path=str(split),
        derived_sha256=sha256_file(split), staging_file_path=str(split),
        file_format="dwg", layout_or_page="Model", drawing_no=drawing_no,
        review_status=review_status, void_status=void_status,
        metadata_json=json.dumps(meta, ensure_ascii=False),
        unit_id=f"u_{abs(hash(drawing_no)) % 100000}", agent_run_id="s4",
    )
    return dict(db=db, lib=lib, pending=pending, official=official, original=original,
                split=split, did=did, drawing_no=drawing_no, material=material)


def _approve(b, **kwargs):
    return b["db"].approve_drawing_admission(
        b["did"], new_drawing_no=b["drawing_no"],
        pending_review_dir=b["pending"], official_library_dir=b["official"], **kwargs)


def _assert_committed(b):
    db, did = b["db"], b["did"]
    assert db.get_drawing(did)["admission_status"] == "approved"
    assert db.get_drawing(did)["review_status"] == "confirmed"
    assert b["original"].read_bytes() == ORIGINAL_BYTES
    assert not b["split"].exists()
    assert any((b["official"] / f"{b['drawing_no']}.dwg").resolve() == Path(h["official_file_path"]).resolve()
               for h in [db.get_drawing(did)] if h.get("official_file_path"))


def _assert_not_admitted(b):
    db, did = b["db"], b["did"]
    assert db.get_drawing(did)["admission_status"] != "approved"
    assert b["original"].read_bytes() == ORIGINAL_BYTES
    assert b["split"].is_file()
    assert not (b["official"] / f"{b['drawing_no']}.dwg").exists()


# --- 规则层基线（修复前后一致：冲突确实存在） --------------------------------

def test_synthetic_mat001_is_real_error(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-MAT", material="6063-T6", ledger_material="6005-T5")
    errors, _ = ({r["rule_id"] for r in evaluate_review_item(
        b["db"].get_drawing(b["did"]), {"values": [1, "P", "GX-MAT", "6005-T5", "", 0, 0, 0, "", "", "", "", "", "", ""]}) if r["level"] == "error"}, None)
    assert "MAT-001" in errors


def test_synthetic_id004_is_real_error(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-ID-01", material="6063-T6", ledger_no="GX-ID-99")
    row = b["db"].get_drawing(b["did"])
    assert evaluate_gate(b["db"], row, new_drawing_no="GX-ID-01")["status"] == REVIEW_REQUIRED


# --- 内部 API：无决定阻断 / 有决定放行 ----------------------------------------

def test_mat001_internal_api_blocked_without_decision(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-MAT", material="6063-T6", ledger_material="6005-T5")
    with pytest.raises(PermissionError):
        _approve(b)
    _assert_not_admitted(b)


def test_id004_internal_api_blocked_without_decision(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-ID-01", material="6063-T6", ledger_no="GX-ID-99")
    with pytest.raises(PermissionError):
        _approve(b)
    _assert_not_admitted(b)


def test_mat001_with_valid_decision_allowed(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-MAT", material="6063-T6", ledger_material="6005-T5")
    dec = record_conflict_decision(b["db"], b["did"], new_drawing_no="GX-MAT",
                                   decision="approve", reason="工程确认", operator="reviewer_a")
    assert dec["gate"]["status"] == REVIEW_REQUIRED
    _approve(b)
    _assert_committed(b)
    with b["db"].connect() as conn:
        consumed = conn.execute("SELECT consumed_operation_id FROM review_decisions WHERE id=?",
                                (dec["decision_id"],)).fetchone()
    assert consumed and consumed["consumed_operation_id"]


def test_arbitrary_reviewer_cannot_bypass_without_decision(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-AUDIT", material="6063-T6", ledger_material="6005-T5")
    with pytest.raises(PermissionError):
        _approve(b, reviewer="anyone", comment="自填审批")
    _assert_not_admitted(b)


def test_empty_snapshot_cannot_bypass(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-SNAP", material="6063-T6", ledger_material="6005-T5")
    # reviewer / comment 等调用方参数不得改变底层门禁结论；自填身份不等于有效决定
    with pytest.raises(PermissionError):
        _approve(b, reviewer="attacker", comment="self approved")
    _assert_not_admitted(b)


# --- 批量 / 自动入口 -----------------------------------------------------------

def test_batch_preflight_blocks_mat001_conflict(tmp_path):
    from apps.desktop.views import workflow_actions
    b = _make_group(tmp_path, drawing_no="GX-BATCH", material="6063-T6", ledger_material="6005-T5")

    class Ctx:
        db = b["db"]; active_library_id = b["lib"]
        official_library_dir = b["official"]; pending_review_dir = b["pending"]; safety_guard = None

    result = workflow_actions.admission_check(Ctx(), [b["did"]])
    assert b["did"] not in result["ready"]
    assert result["blocked"]


def test_auto_confirmed_mat001_blocked(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-AUTO", material="6063-T6", ledger_material="6005-T5",
                    review_status="auto_confirmed")
    with pytest.raises(PermissionError):
        _approve(b)
    _assert_not_admitted(b)


# --- 正常图纸 / 绑定缺失 / 强制条件 --------------------------------------------

def test_normal_drawing_admitted(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-OK", material="6063-T6", ledger_material="6063-T6")
    assert evaluate_gate(b["db"], b["db"].get_drawing(b["did"]), new_drawing_no="GX-OK")["status"] == PASS
    _approve(b)
    _assert_committed(b)


def test_new_drawing_no_ledger_is_business_exception_pass(tmp_path):
    # 总账中无此图号（新图号补充入库），图纸自身无 error → PASS（业务例外，不伪装成有对照）
    b = _make_group(tmp_path, drawing_no="GX-NOLINK", material="6063-T6", with_receipt=False)
    gate = evaluate_gate(b["db"], b["db"].get_drawing(b["did"]), new_drawing_no="GX-NOLINK")
    assert gate["status"] == PASS
    _approve(b)
    _assert_committed(b)


def test_ambiguous_ledger_match_is_inconclusive(tmp_path):
    # 无 receipt，图号在总账中存在多条记录 → 图号候选匹配歧义 → INCONCLUSIVE，不得自动放行
    b = _make_group(tmp_path, drawing_no="GX-AMB", material="6063-T6", with_receipt=False)
    from core.database import utc_now_iso
    imp = b["db"].get_latest_ledger_import()
    with b["db"].connect() as conn:
        for ri in (2, 3):
            conn.execute(
                "INSERT INTO ledger_records(import_id, sheet_name, row_index, raw_drawing_no,"
                " normalized_drawing_no, material, updated_at) VALUES (?,?,?,?,?,?,?)",
                (imp["id"], SHEET, ri, "GX-AMB", "GX-AMB", "6063-T6", utc_now_iso()),
            )
    gate = evaluate_gate(b["db"], b["db"].get_drawing(b["did"]), new_drawing_no="GX-AMB")
    assert gate["status"] == INCONCLUSIVE
    with pytest.raises(PermissionError):
        _approve(b)
    _assert_not_admitted(b)


def test_void_locked_integrity_still_blocked(tmp_path):
    for idx, kwargs in enumerate(({"void_status": "suspected_void"}, {"review_status": "review_blocked"})):
        b = _make_group(tmp_path, drawing_no=f"GX-{abs(hash(str(kwargs))) % 100000}",
                        material="6063-T6", lib_code=f"S4V{idx}", **kwargs)
        with pytest.raises(PermissionError):
            _approve(b)
        _assert_not_admitted(b)


def test_stale_decision_after_version_change_blocked(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-STALE", material="6063-T6", ledger_material="6005-T5")
    dec = record_conflict_decision(b["db"], b["did"], new_drawing_no="GX-STALE")
    with b["db"].connect() as conn:
        conn.execute("UPDATE drawings SET version=version+1 WHERE id=?", (b["did"],))
    with pytest.raises(PermissionError):
        _approve(b)
    _assert_not_admitted(b)


def test_repeat_submit_and_rollback(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-RB", material="6063-T6")
    with pytest.raises(RuntimeError, match="simulated"):
        _approve(b, simulate_db_error_after_move=True)
    _assert_not_admitted(b)
    _approve(b)
    _assert_committed(b)


# --- 补全核心验收场景：总账/规则指纹变更、批量决断流转、镜像件语义 ---

def test_id004_batch_preflight_blocked_without_decision(tmp_path):
    from apps.desktop.views import workflow_actions
    b = _make_group(tmp_path, drawing_no="GX-ID-B", material="6063-T6", ledger_no="GX-ID-OTHER")

    class Ctx:
        db = b["db"]; active_library_id = b["lib"]
        official_library_dir = b["official"]; pending_review_dir = b["pending"]; safety_guard = None

    result = workflow_actions.admission_check(Ctx(), [b["did"]])
    assert b["did"] not in result["ready"]
    assert result["blocked"]


def test_batch_admission_with_valid_decision_allowed(tmp_path):
    from apps.desktop.views import workflow_actions
    b = _make_group(tmp_path, drawing_no="GX-BATCH-OK", material="6063-T6", ledger_material="6005-T5")
    # 人工记录决定
    record_conflict_decision(b["db"], b["did"], new_drawing_no="GX-BATCH-OK",
                             decision="approve", reason="批量前已审批", operator="engineer_1")

    class Ctx:
        db = b["db"]; active_library_id = b["lib"]
        official_library_dir = b["official"]; pending_review_dir = b["pending"]; safety_guard = None

    result = workflow_actions.admission_check(Ctx(), [b["did"]])
    assert b["did"] in result["ready"]
    assert not result["blocked"]
    # 执行入库
    _approve(b)
    _assert_committed(b)


def test_stale_decision_after_ledger_field_change_blocked(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-LED-CHG", material="6063-T6", ledger_material="6005-T5")
    record_conflict_decision(b["db"], b["did"], new_drawing_no="GX-LED-CHG")
    # 总账记录字段在决定后被修改（例如总账材质变动）
    with b["db"].connect() as conn:
        conn.execute("UPDATE ledger_records SET material='6082-T6' WHERE row_index=2")
    with pytest.raises(PermissionError, match="存在工程冲突且无有效人工决定"):
        _approve(b)
    _assert_not_admitted(b)


def test_stale_decision_after_rule_fingerprint_change_blocked(tmp_path):
    b = _make_group(tmp_path, drawing_no="GX-RULE-CHG", material="6063-T6", ledger_material="6005-T5")
    record_conflict_decision(b["db"], b["did"], new_drawing_no="GX-RULE-CHG")
    # 图纸拟采用材质或图号在入库前发生变化，导致 rule_fingerprint 改变
    with pytest.raises(PermissionError, match="存在工程冲突且无有效人工决定"):
        _approve(b, manual_confirmed_material="6082-T6")
    _assert_not_admitted(b)


def test_mirror_part_identity_and_id004_behavior(tmp_path):
    # 场景1：图纸是镜像件 GX-MIRROR-L，总账模具编号是未带后缀的主编号 GX-MIRROR -> 真实冲突，正常触发 ID-004 且保留 ID-002 警告，无决定被阻断
    b1 = _make_group(tmp_path, drawing_no="GX-MIRROR-L", material="6063-T6", ledger_no="GX-MIRROR", lib_code="S4M1")
    row1 = b1["db"].get_drawing(b1["did"])
    gate1 = evaluate_gate(b1["db"], row1, new_drawing_no="GX-MIRROR-L")
    assert gate1["status"] == REVIEW_REQUIRED
    assert "ID-004" in gate1["error_rule_ids"]
    assert any(w["rule_id"] == "ID-002" for w in gate1["warnings"])
    with pytest.raises(PermissionError):
        _approve(b1)
    _assert_not_admitted(b1)

    # 场景2：总账本身也建立了 GX-MIRROR-R 专属行 -> 图号与模具编号完全一致 -> ID-004 不触发，保留 ID-002 警告，可正常入库
    b2 = _make_group(tmp_path, drawing_no="GX-MIRROR-R", material="6063-T6", ledger_no="GX-MIRROR-R", lib_code="S4M2")
    row2 = b2["db"].get_drawing(b2["did"])
    gate2 = evaluate_gate(b2["db"], row2, new_drawing_no="GX-MIRROR-R")
    assert gate2["status"] == PASS
    assert any(w["rule_id"] == "ID-002" for w in gate2["warnings"])
    _approve(b2)
    _assert_committed(b2)
