"""安全守护、只读拦截、备份回滚与沙箱发布门禁单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.database import DatabaseManager
from core.hashing import sha256_file
from core.sandbox_manager import SandboxManager
from core.security import BackupManager, ProtectedPathError, SafetyGuard


def test_safety_guard_blocks_protected_paths(isolated_workspace: Path) -> None:
    orig = isolated_workspace / "original_dataset"
    golden = isolated_workspace / "golden_dataset"
    guard = SafetyGuard([orig, golden])

    with pytest.raises(ProtectedPathError):
        guard.assert_writable(orig / "source1" / "drawing.dwg", operation="overwrite")

    with pytest.raises(ProtectedPathError):
        guard.assert_writable(golden / "benchmark_contract.json", operation="modify")

    # 沙箱目录应允许写入
    guard.assert_writable(isolated_workspace / "sandbox" / "test.txt", operation="write")


def test_backup_and_restore_roundtrip(isolated_workspace: Path, test_db: DatabaseManager) -> None:
    work_dir = isolated_workspace / "work"
    work_dir.mkdir()
    target = work_dir / "catalog.xlsx"
    target.write_bytes(b"ORIGINAL_EXCEL_BINARY_CONTENT")
    orig_hash = sha256_file(target)

    guard = SafetyGuard([isolated_workspace / "original_dataset"])
    bm = BackupManager(isolated_workspace / "backups", test_db, safety_guard=guard)

    bak = bm.create_backup(target, approved_by_user=True)
    assert bak.is_file()

    # 模拟篡改或修改出错后回滚
    target.write_bytes(b"CORRUPTED_DATA")
    assert sha256_file(target) != orig_hash

    restored_hash = bm.restore_backup(bak, target)
    assert restored_hash == orig_hash
    assert target.read_bytes() == b"ORIGINAL_EXCEL_BINARY_CONTENT"


def test_sandbox_release_gate_requires_real_golden_and_approval(
    isolated_workspace: Path, test_db: DatabaseManager
) -> None:
    sm = SandboxManager(
        isolated_workspace / "sandbox",
        isolated_workspace / "production",
        isolated_workspace / "golden_dataset",
        test_db,
    )
    # 本用例验证的是「Golden 未导入时门禁必须阻断」这一分支。
    # 隔离 fixture 会复制正式契约，而正式契约已于 2026-11-17 经用户审批改为
    # READY_VERIFIED；这里显式把隔离副本改回未导入，避免测试依赖正式库状态。
    contract_path = isolated_workspace / "golden_dataset" / "benchmark_contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["status"] = "AWAITING_REAL_DATASET_IMPORT"
    contract_path.write_text(
        json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    exp_id = sm.create_experiment("优化图框聚类参数", "测试对长宽比过滤精度的提升")
    case_path = sm.record_failure_case("case_001", "标题栏旋转90度未匹配", {"angle": 90})
    assert case_path.is_file()

    gate = sm.check_release_readiness(
        exp_id,
        original_version_saved=True,
        automated_tests_passed=True,
        golden_regression_passed=True,
        independent_review_passed=True,
        user_approved=True,
    )
    # 隔离副本已显式设为 AWAITING_REAL_DATASET_IMPORT，必须阻断发布！
    assert gate.passed is False
    assert any("Golden Dataset" in r for r in gate.blocking_reasons)


def test_sandbox_release_gate_opens_when_golden_verified(
    isolated_workspace: Path, test_db: DatabaseManager
) -> None:
    """正式契约已验证时，五项条件齐备应放行（2026-11-17 用户审批后新增）。"""
    sm = SandboxManager(
        isolated_workspace / "sandbox",
        isolated_workspace / "production",
        isolated_workspace / "golden_dataset",
        test_db,
    )
    contract_path = isolated_workspace / "golden_dataset" / "benchmark_contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    assert contract["status"] == "READY_VERIFIED"

    exp_id = sm.create_experiment("真实基准已验证后的发布门禁", "验证门禁放行路径")
    gate = sm.check_release_readiness(
        exp_id,
        original_version_saved=True,
        automated_tests_passed=True,
        golden_regression_passed=True,
        independent_review_passed=True,
        user_approved=True,
    )
    assert gate.passed is True
    assert gate.blocking_reasons == []
