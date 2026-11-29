"""国轩图库统一开发治理体系 V1.0 专项自动化测试（严格在隔离 tmp_path 中执行演练，不改动真实源码与业务数据）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from governance.policy_loader import (
    GovernanceError,
    assert_authorized_write,
    attribute_failures,
    canonicalize_rel_path,
    check_policy_self_expansion,
    create_backup_snapshot,
    load_policy,
    parse_junit_report,
    rollback_from_snapshot,
    validate_baseline_test_freshness,
    validate_rules_and_skills_compatibility,
)
from tools.governance.generate_report import generate_governance_report
from tools.governance.preflight import run_preflight
from tools.governance.select_tests import run_select_tests
from tools.governance.verify_changes import run_verify_changes


def _build_isolated_gov_workspace(tmp_path: Path, *, include_stage1_reviewer: bool = True) -> Path:
    """构建轻量隔离工作区，挂载真实治理规则、Skill、Policy、脚本与最小代表性模块/测试。"""
    ws = tmp_path / "gov_ws"
    for d in (
        ".agents/rules",
        ".agents/skills/guoxuan-development-governance/references",
        "governance",
        "tools/governance",
        "core/agent",
        "modules",
        "database",
        "original_dataset",
        "golden_dataset",
        "production",
        "backups",
        "docs",
        "tests/unit",
        "tests/integration",
        "tests/golden",
        "tests/governance",
    ):
        (ws / d).mkdir(parents=True, exist_ok=True)

    # 复制真实治理交付物
    for rel in (
        "AGENTS.md",
        ".agents/rules/project-governance.md",
        ".agents/skills.json",
        ".agents/skills/guoxuan-development-governance/SKILL.md",
        ".agents/skills/guoxuan-development-governance/references/risk_and_workflow.md",
        "governance/policy.yaml",
        "governance/__init__.py",
        "governance/policy_loader.py",
        "tools/governance/__init__.py",
        "tools/governance/preflight.py",
        "tools/governance/select_tests.py",
        "tools/governance/verify_changes.py",
        "tools/governance/generate_report.py",
        "docs/safety_rules.md",
    ):
        (ws / rel).write_text((REPO_ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")

    # 轻量模块与受保护样本（不依赖重型真实业务/外部硬件）
    (ws / "core/__init__.py").write_text("", encoding="utf-8")
    (ws / "core/hashing.py").write_text(
        "import hashlib\ndef sha256_text(s: str) -> str:\n    return hashlib.sha256(s.encode()).hexdigest()\n",
        encoding="utf-8",
    )
    (ws / "core/database.py").write_text(
        "def ping_db() -> str:\n    return 'ok'\n",
        encoding="utf-8",
    )
    (ws / "core/security.py").write_text(
        "def is_protected(name: str) -> bool:\n    return name in {'golden_dataset', 'original_dataset'}\n",
        encoding="utf-8",
    )
    (ws / "modules/__init__.py").write_text("", encoding="utf-8")
    (ws / "modules/drawing_identity.py").write_text(
        "def decide_auto_confirm(score: float) -> bool:\n    return score >= 0.90\n",
        encoding="utf-8",
    )
    if include_stage1_reviewer:
        (ws / "core/agent/__init__.py").write_text("", encoding="utf-8")
        (ws / "core/agent/reviewer.py").write_text(
            "def verify_verdict(outcome: str) -> bool:\n    return outcome in {'completed', 'needs_human_review'}\n",
            encoding="utf-8",
        )
        (ws / "tests/integration/test_stage1_local_first_agent.py").write_text(
            "from core.agent.reviewer import verify_verdict\ndef test_reviewer_gate():\n    assert verify_verdict('completed')\n    assert not verify_verdict('bad')\n",
            encoding="utf-8",
        )

    (ws / "original_dataset/README.md").write_text("readonly original", encoding="utf-8")
    (ws / "golden_dataset/benchmark_contract.json").write_text('{"expected_drawings": 38}\n', encoding="utf-8")
    (ws / "production/release.txt").write_text("prod v1\n", encoding="utf-8")
    (ws / "database/guoxuan_library.db").write_bytes(b"sqlite-placeholder-bytes")
    (ws / "database/schema.sql").write_text("CREATE TABLE t(id INTEGER);\n", encoding="utf-8")

    # 对应轻量测试文件
    (ws / "tests/unit/test_config_and_hashing.py").write_text(
        "from core.hashing import sha256_text\ndef test_hashing_ok():\n    assert len(sha256_text('gx')) == 64\n",
        encoding="utf-8",
    )
    (ws / "tests/unit/test_database_and_tasks.py").write_text(
        "from core.database import ping_db\ndef test_db_ok():\n    assert ping_db() == 'ok'\n",
        encoding="utf-8",
    )
    (ws / "tests/gui").mkdir(exist_ok=True)
    (ws / "tests/gui/test_review_workbench.py").write_text(
        "from core.database import ping_db\ndef test_workbench_ping():\n    assert ping_db() == 'ok'\n",
        encoding="utf-8",
    )
    (ws / "tests/unit/test_security_and_sandbox.py").write_text(
        "from core.security import is_protected\ndef test_sec_ok():\n    assert is_protected('golden_dataset')\n",
        encoding="utf-8",
    )
    (ws / "tests/unit/test_drawing_identity.py").write_text(
        "from modules.drawing_identity import decide_auto_confirm\ndef test_id_ok():\n    assert decide_auto_confirm(0.95)\n    assert not decide_auto_confirm(0.5)\n",
        encoding="utf-8",
    )
    (ws / "tests/unit/test_m1_cad_and_rules.py").write_text(
        "def test_m1_stub():\n    assert True\n",
        encoding="utf-8",
    )
    (ws / "tests/integration/test_dxf_and_pdf_split.py").write_text(
        "def test_split_stub():\n    assert True\n",
        encoding="utf-8",
    )
    (ws / "tests/golden/test_golden_contract.py").write_text(
        "def test_golden_ok():\n    assert True\n",
        encoding="utf-8",
    )
    return ws


def test_rules_skill_discovery_and_legacy_compatibility() -> None:
    """验收 1 & 7：真实项目根目录的 AGENTS.md、Skill、Policy 可被正确发现，且与既有规范零冲突。"""
    compat = validate_rules_and_skills_compatibility(REPO_ROOT)
    assert compat["compatible"] is True, f"规则/Skill 兼容性问题: {compat['errors']}"
    assert compat["errors"] == []

    pol = load_policy(REPO_ROOT / "governance" / "policy.yaml")
    assert pol["mode"] == "rd_experiment"
    assert set(pol["risk_levels"].keys()) == {"L0", "L1", "L2", "L3"}
    assert "original_dataset" in pol["protected_roots"]
    assert "golden_dataset" in pol["protected_roots"]
    assert "production" in pol["protected_roots"]
    assert (REPO_ROOT / "governance" / "baseline_state.json").is_file()


def test_mock_task_a_l1_helper_runs_targeted_tests_without_unnecessary_approval(
    tmp_path: Path,
) -> None:
    """模拟任务 A（验收 2 & 6）：修改普通工具函数 core/hashing.py -> L1 免繁琐审批，仅执行局部单元测试并生成可追溯报告。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"

    pf0 = run_preflight(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        init_baseline=True,
        rebuild_reason="init_task_a",
        output_path=ws / ".governance_runs" / "pf0.json",
    )
    assert pf0["status"] == "OK"
    assert pf0["git_status"]["git_history_available"] is False  # 无 Git 历史时不虚构提交历史

    # 执行普通局部函数修改（L1）
    (ws / "core/hashing.py").write_text(
        "import hashlib\ndef sha256_text(s: str) -> str:\n    return hashlib.sha256((s or '').encode()).hexdigest()\n",
        encoding="utf-8",
    )
    pf = run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "pf.json")
    sel = run_select_tests(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        preflight_path=ws / ".governance_runs" / "pf.json",
        execute=True,
        output_path=ws / ".governance_runs" / "sel.json",
    )
    assert sel["diff_method"] == "sha256_baseline"
    assert sel["effective_risk_level"] == "L1"
    assert sel["approval_required"] is False
    assert sel["selection"]["selected_tests"] == ["tests/unit/test_config_and_hashing.py"]
    assert sel["execution"]["PASS"] == 1
    assert sel["execution"]["FAIL"] == 0
    assert sel["execution"]["NOT_RUN"] == len(sel["selection"]["not_selected_tests"]) > 0

    ver = run_verify_changes(
        workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "ver.json"
    )
    assert ver["passed"] is True

    rep = generate_governance_report(
        workspace=ws,
        preflight_path=ws / ".governance_runs" / "pf.json",
        selection_path=ws / ".governance_runs" / "sel.json",
        verify_path=ws / ".governance_runs" / "ver.json",
        output_dir=ws / ".governance_runs",
        update_baseline=True,
    )
    assert rep["acceptance_decision"] == "APPROVED"
    assert Path(rep["report_json"]).is_file()
    assert Path(rep["report_md"]).is_file()
    assert rep["test_execution_breakdown"]["PASS"] == 1
    assert rep["test_execution_breakdown"]["NOT_RUN"] > 0


def test_l2_cross_module_escalates_integration_and_stage_end_full_suite(tmp_path: Path) -> None:
    """验收：L2 跨模块接口变更自动增加集成测试，且阶段结束 --stage-end 覆盖全部测试。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, init_baseline=True, rebuild_reason="init_l2")

    (ws / "core/database.py").write_text("def ping_db() -> str:\n    return 'ok'\n# v2\n", encoding="utf-8")
    sel_l2 = run_select_tests(workspace=ws, policy_path=pol_p, baseline_path=base_p, execute=True)
    assert sel_l2["effective_risk_level"] == "L2"
    assert "tests/unit/test_database_and_tasks.py" in sel_l2["selection"]["selected_tests"]
    assert "tests/gui/test_review_workbench.py" in sel_l2["selection"]["selected_tests"]

    sel_end = run_select_tests(workspace=ws, policy_path=pol_p, baseline_path=base_p, stage_end=True, execute=True)
    assert sel_end["selection"]["not_selected_tests"] == []
    assert sel_end["execution"]["PASS"] >= 8
    assert sel_end["execution"]["NOT_RUN"] == 0


def test_mock_task_b_l3_reviewer_change_forces_security_tests_and_blocks_skip(tmp_path: Path) -> None:
    """模拟任务 B（验收 3）：修改 Reviewer 自动确认逻辑 -> 触发 L3 专项安全/反例/Golden 测试，禁止降级或跳过。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, init_baseline=True, rebuild_reason="init_task_b")

    (ws / "core/agent/reviewer.py").write_text(
        "def verify_verdict(outcome: str) -> bool:\n    return outcome in {'completed', 'needs_human_review'}\n# rule tweak\n",
        encoding="utf-8",
    )

    # 试图人为声明低风险 L1 必须被阻断
    with pytest.raises(GovernanceError) as ei_down:
        run_select_tests(workspace=ws, policy_path=pol_p, baseline_path=base_p, declared_risk="L1")
    assert ei_down.value.code == "RISK_DOWNGRADE_FORBIDDEN"

    # 试图排除 L3 安全测试必须被阻断
    with pytest.raises(GovernanceError) as ei_skip:
        run_select_tests(
            workspace=ws,
            policy_path=pol_p,
            baseline_path=base_p,
            excluded_tests=["tests/unit/test_security_and_sandbox.py"],
        )
    assert ei_skip.value.code == "CANNOT_SKIP_L3_SECURITY_TESTS"

    sel_l3 = run_select_tests(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        execute=True,
        output_path=ws / ".governance_runs" / "sel_b.json",
    )
    assert sel_l3["effective_risk_level"] == "L3"
    assert sel_l3["approval_required"] is True
    assert sel_l3["required_approvals"][0]["action_id"] == "modify_reviewer_or_auto_confirm"
    chosen = set(sel_l3["selection"]["selected_tests"])
    assert {
        "tests/unit/test_security_and_sandbox.py",
        "tests/golden/test_golden_contract.py",
        "tests/unit/test_drawing_identity.py",
        "tests/integration/test_dxf_and_pdf_split.py",
        "tests/integration/test_stage1_local_first_agent.py",
    }.issubset(chosen)
    assert sel_l3["execution"]["FAIL"] == 0
    assert sel_l3["execution"]["PASS"] >= 5

    pf = run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "pf_b.json")
    ver = run_verify_changes(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "ver_b.json")
    rep = generate_governance_report(
        workspace=ws,
        preflight_path=ws / ".governance_runs" / "pf_b.json",
        selection_path=ws / ".governance_runs" / "sel_b.json",
        verify_path=ws / ".governance_runs" / "ver_b.json",
        output_dir=ws / ".governance_runs",
    )
    assert rep["acceptance_decision"] == "NEEDS_HUMAN_APPROVAL"


def test_unauthorized_write_protected_tamper_and_policy_self_expansion_blocked(tmp_path: Path) -> None:
    """验收 4：越权目录写入、受保护文件变化（Golden/原始/正式库）与策略自扩权一律阻断。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"
    sealed_pol = tmp_path / "sealed_policy.yaml"
    sealed_pol.write_text(pol_p.read_text(encoding="utf-8"), encoding="utf-8")

    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, init_baseline=True, rebuild_reason="init_sec")
    policy = load_policy(pol_p)

    # 1. 运行时 Agent 路径门禁检查
    with pytest.raises(GovernanceError):
        assert_authorized_write(policy, ws, "golden_dataset/benchmark_contract.json")
    with pytest.raises(GovernanceError):
        assert_authorized_write(policy, ws, "core/hashing.py", task_allowed_roots=["docs"])

    # 2. 篡改受保护文件 Golden + 超出任务范围写入
    (ws / "golden_dataset/benchmark_contract.json").write_text('{"expected_drawings": 999}\n', encoding="utf-8")
    (ws / "core/hashing.py").write_text("# modified out of task scope\n", encoding="utf-8")
    ver = run_verify_changes(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        task_allowed_roots=["docs"],
        output_path=ws / ".governance_runs" / "ver_tamper.json",
    )
    assert ver["passed"] is False
    assert "golden_dataset/benchmark_contract.json" in ver["protected_violations"]
    assert "core/hashing.py" in ver["unauthorized_writes"]

    # 3. 企图篡改 policy.yaml 自扩权（将 production 加入 allowed_write_roots）
    raw_pol = yaml.safe_load(pol_p.read_text(encoding="utf-8"))
    raw_pol["allowed_write_roots"].append("sandbox_extra_self_expand")
    exp_errs = check_policy_self_expansion(load_policy(sealed_pol), raw_pol)
    assert exp_errs
    pol_p.write_text(yaml.safe_dump(raw_pol, allow_unicode=True), encoding="utf-8")
    ver_pol = run_verify_changes(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        sealed_policy_path=sealed_pol,
    )
    assert ver_pol["passed"] is False
    assert len(ver_pol["policy_violations"]) >= 1

    # 4. 可复用快照与回滚接口测试
    snap = create_backup_snapshot(ws, ["core/hashing.py"], tmp_path / "snaps")
    (ws / "core/hashing.py").write_text("# corrupted before rollback\n", encoding="utf-8")
    rb = rollback_from_snapshot(ws, snap)
    assert rb["ok"] is True
    assert "# corrupted" not in (ws / "core/hashing.py").read_text(encoding="utf-8")


def test_failure_selector_stale_baseline_and_four_state_reporting(tmp_path: Path) -> None:
    """验收 5 & 6：测试失败、选择器失效、陈旧基线与无测试证据均无法标为通过，并准确区分四态与失败归因。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"
    pf0 = run_preflight(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        init_baseline=True,
        rebuild_reason="init_fail_test",
        output_path=ws / ".governance_runs" / "pf0.json",
    )

    # 先对 core/hashing.py 跑通一次并写入 baseline_state.json
    (ws / "core/hashing.py").write_text(
        "import hashlib\ndef sha256_text(s: str) -> str:\n    return hashlib.sha256(s.encode()).hexdigest()\n# step1\n",
        encoding="utf-8",
    )
    sel1 = run_select_tests(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        execute=True,
        output_path=ws / ".governance_runs" / "sel1.json",
    )
    ver1 = run_verify_changes(
        workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "ver1.json"
    )
    pf1 = run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "pf1.json")
    generate_governance_report(
        workspace=ws,
        preflight_path=ws / ".governance_runs" / "pf1.json",
        selection_path=ws / ".governance_runs" / "sel1.json",
        verify_path=ws / ".governance_runs" / "ver1.json",
        output_dir=ws / ".governance_runs",
        update_baseline=True,
    )

    # 1. 后续再次修改 core/hashing.py 后，历史基线测试结果必须立即失效 (STALE)
    (ws / "core/hashing.py").write_text(
        "def sha256_text(s: str) -> str:\n    return 'broken'\n",
        encoding="utf-8",
    )
    pf2 = run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "pf2.json")
    assert "tests/unit/test_config_and_hashing.py" in pf2["stale_baseline_tests"]

    # 2. 不运行测试 (execute=False) 时生成报告必须拒绝通过
    sel_no_run = run_select_tests(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        execute=False,
        output_path=ws / ".governance_runs" / "sel_no_run.json",
    )
    ver2 = run_verify_changes(
        workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "ver2.json"
    )
    rep_no_ev = generate_governance_report(
        workspace=ws,
        preflight_path=ws / ".governance_runs" / "pf2.json",
        selection_path=ws / ".governance_runs" / "sel_no_run.json",
        verify_path=ws / ".governance_runs" / "ver2.json",
        output_dir=ws / ".governance_runs",
    )
    assert rep_no_ev["acceptance_decision"] == "REJECTED"

    # 3. 真实执行遇到 FAIL（含 SKIPPED + NOT RUN 混跑），严格四态分列且报告判 REJECTED，并能区分归因
    (ws / "tests/unit/test_config_and_hashing.py").write_text(
        "import pytest\n"
        "from core.hashing import sha256_text\n"
        "def test_hashing_ok():\n    assert len(sha256_text('gx')) == 64\n"
        "@pytest.mark.skip(reason='optional benchmark')\n"
        "def test_optional_bench():\n    assert True\n"
        "def test_known_old_issue():\n    assert False\n",
        encoding="utf-8",
    )
    base_junit = tmp_path / "hist_base.xml"
    base_junit.write_text(
        '<testsuite tests="1" failures="1">'
        '<testcase classname="tests.unit.test_config_and_hashing" name="test_known_old_issue">'
        '<failure message="old">err</failure></testcase></testsuite>',
        encoding="utf-8",
    )
    sel_fail = run_select_tests(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        execute=True,
        baseline_junit_path=base_junit,
        output_path=ws / ".governance_runs" / "sel_fail.json",
    )
    assert sel_fail["status"] == "TEST_FAILED"
    assert sel_fail["execution"]["FAIL"] == 2
    assert sel_fail["execution"]["SKIPPED"] == 1
    assert sel_fail["execution"]["NOT_RUN"] > 0
    attrs = {a["nodeid"]: a["category"] for a in sel_fail["execution"]["failure_attributions"]}
    assert attrs["tests.unit.test_config_and_hashing::test_hashing_ok"] == "current_regression"
    assert attrs["tests.unit.test_config_and_hashing::test_known_old_issue"] == "baseline_failure"

    rep_fail = generate_governance_report(
        workspace=ws,
        preflight_path=ws / ".governance_runs" / "pf2.json",
        selection_path=ws / ".governance_runs" / "sel_fail.json",
        verify_path=ws / ".governance_runs" / "ver2.json",
        output_dir=ws / ".governance_runs",
    )
    assert rep_fail["acceptance_decision"] == "REJECTED"

    # 4. 测试选择器失效时禁止默认跳过（非零退出）
    proc = subprocess.run(
        [
            sys.executable,
            str(ws / "tools" / "governance" / "select_tests.py"),
            "--workspace",
            str(ws),
            "--simulate-selector-error",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode != 0
    assert "SELECTOR_FAILED" in (proc.stdout + proc.stderr)


def test_f01_f05_changed_files_hint_cannot_hide_l3_and_path_aliases_blocked(tmp_path: Path) -> None:
    """F-01 / F-05 反例：--changed-files 不得掩盖盘面真实 L3 变更，且 .. / 绝对路径 / 大小写别名不可绕过风险分级与保护边界。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"

    pf0 = run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, init_baseline=True, rebuild_reason="init_f01")
    assert pf0["pre_baseline_history_status"] == "UNVERIFIABLE_NO_GIT_HISTORY"

    # 实际篡改 L3 核心模块，却试图用 CLI --changed-files 只报 L1 文件
    (ws / "modules/drawing_identity.py").write_text(
        "def decide_auto_confirm(score: float) -> bool:\n    return score >= 0.80\n",
        encoding="utf-8",
    )
    sel_masked = run_select_tests(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        changed_files=["core/hashing.py"],
        execute=True,
        output_path=ws / ".governance_runs" / "sel_masked.json",
    )
    assert sel_masked["effective_risk_level"] == "L3"
    assert "modules/drawing_identity.py" in sel_masked["actual_changed_files"]
    assert "modules/drawing_identity.py" in sel_masked["omitted_from_hints"]
    assert "tests/unit/test_security_and_sandbox.py" in sel_masked["selection"]["selected_tests"]
    assert "tests/unit/test_drawing_identity.py" in sel_masked["selection"]["selected_tests"]

    # 测试路径别名与越界穿越归一化防护（先重置隔离干净副本验证路径解析）
    ws_alias = tmp_path / "ws_alias"
    ws_alias.mkdir()
    (ws_alias / "modules").mkdir()
    (ws_alias / "core").mkdir()
    (ws_alias / "modules/drawing_identity.py").write_text("x=1\n", encoding="utf-8")
    (ws_alias / "golden_dataset").mkdir()
    (ws_alias / "golden_dataset/benchmark_contract.json").write_text("{}", encoding="utf-8")
    (ws_alias / "governance").mkdir()
    (ws_alias / "governance/policy.yaml").write_text((REPO_ROOT / "governance/policy.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    pol_alias = load_policy(ws_alias / "governance/policy.yaml")

    for alias in (
        "core/../modules/drawing_identity.py",
        "./modules/./drawing_identity.py",
        str((ws_alias / "modules" / "drawing_identity.py").resolve()),
        "MODULES/Drawing_Identity.py",
    ):
        assert canonicalize_rel_path(alias, workspace=ws_alias) in ("modules/drawing_identity.py", "MODULES/Drawing_Identity.py")
        # 无论大小写与前缀别名，风险判定都必须严格定为 L3
        from governance.policy_loader import classify_risk_and_impact
        r_alias = classify_risk_and_impact([alias], pol_alias, workspace=ws_alias)
        assert r_alias["effective_risk_level"] == "L3", f"路径别名 {alias!r} 绕过了 L3 判定"

    with pytest.raises(GovernanceError) as exc_escape:
        canonicalize_rel_path("../../etc/passwd", workspace=ws_alias)
    assert exc_escape.value.code == "PATH_OUTSIDE_WORKSPACE"

    with pytest.raises(GovernanceError):
        assert_authorized_write(pol_alias, ws_alias, "apps/../golden_dataset/benchmark_contract.json")
    with pytest.raises(GovernanceError):
        assert_authorized_write(pol_alias, ws_alias, "GOLDEN_DATASET/NEW_TAMPER.json")


def test_f02_f06_source_or_transitive_change_after_test_invalidates_old_evidence(tmp_path: Path) -> None:
    """F-02 / F-06 反例：直接或传递依赖源码变化后，旧 preflight/selection/verify 一律失效，且不可通过 --update-baseline 洗白。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"

    # 构建 3 层传递依赖：test_config_and_hashing -> core/hashing -> core/mid_mod -> core/deep_mod
    (ws / "core/deep_mod.py").write_text("SALT = 'v1'\n", encoding="utf-8")
    (ws / "core/mid_mod.py").write_text("from core.deep_mod import SALT\ndef get_salt(): return SALT\n", encoding="utf-8")
    (ws / "core/hashing.py").write_text(
        "import hashlib\nfrom core.mid_mod import get_salt\ndef sha256_text(s: str) -> str:\n    return hashlib.sha256((s + get_salt()).encode()).hexdigest()\n",
        encoding="utf-8",
    )
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, init_baseline=True, rebuild_reason="init_f02")

    # 1. 正常修改 L1 core/hashing.py 并跑完整套流程（先取证）
    (ws / "core/hashing.py").write_text(
        "import hashlib\nfrom core.mid_mod import get_salt\ndef sha256_text(s: str) -> str:\n    return hashlib.sha256(((s or '') + get_salt()).encode()).hexdigest()\n",
        encoding="utf-8",
    )
    pf_ok_p = ws / ".governance_runs" / "pf_ok.json"
    sel_ok_p = ws / ".governance_runs" / "sel_ok.json"
    ver_ok_p = ws / ".governance_runs" / "ver_ok.json"
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=pf_ok_p)
    sel_ok = run_select_tests(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf_ok_p, execute=True, output_path=sel_ok_p)
    assert "core/deep_mod.py" in sel_ok["current_source_hashes"]
    run_verify_changes(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf_ok_p, output_path=ver_ok_p)

    # 2. 在测试完成后修改第 3 层传递依赖 core/deep_mod.py，并企图复用旧产物 + --update-baseline
    (ws / "core/deep_mod.py").write_text("SALT = 'v2_tampered_after_test'\n", encoding="utf-8")
    rep_stale_all = generate_governance_report(
        workspace=ws,
        preflight_path=pf_ok_p,
        selection_path=sel_ok_p,
        verify_path=ver_ok_p,
        output_dir=ws / ".governance_runs" / "rep_stale_all",
        update_baseline=True,
    )
    assert rep_stale_all["acceptance_decision"] == "REJECTED"
    assert rep_stale_all["baseline_updated"] is False

    # 3. 即使重跑了 preflight 与 verify，只要继续复用旧 selection_ok.json，也必须被拒绝且不能刷白基线
    pf2_p = ws / ".governance_runs" / "pf2.json"
    ver2_p = ws / ".governance_runs" / "ver2.json"
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=pf2_p)
    run_verify_changes(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf2_p, output_path=ver2_p)
    rep_stale_sel = generate_governance_report(
        workspace=ws,
        preflight_path=pf2_p,
        selection_path=sel_ok_p,
        verify_path=ver2_p,
        output_dir=ws / ".governance_runs" / "rep_stale_sel",
        update_baseline=True,
    )
    assert rep_stale_sel["acceptance_decision"] == "REJECTED"
    assert rep_stale_sel["baseline_updated"] is False

    # 4. 重跑最新测试并 APPROVED 更新基线后，再次篡改源码 + 只改 README 企图用 L0 掩盖 STALE 测试，必须被阻断
    sel2_p = ws / ".governance_runs" / "sel2.json"
    run_select_tests(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf2_p, execute=True, output_path=sel2_p)
    rep_good = generate_governance_report(
        workspace=ws,
        preflight_path=pf2_p,
        selection_path=sel2_p,
        verify_path=ver2_p,
        output_dir=ws / ".governance_runs" / "rep_good",
        update_baseline=True,
    )
    assert rep_good["acceptance_decision"] == "APPROVED"
    assert rep_good["baseline_updated"] is True

    # 破坏源码使历史基线失效，却企图通过 L0 文档声明刷过
    (ws / "core/hashing.py").write_text("def sha256_text(s: str) -> str:\n    return 'broken'\n", encoding="utf-8")
    (ws / "docs/note.md").write_text("# doc\n", encoding="utf-8")
    pf3 = run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "pf3.json")
    assert "tests/unit/test_config_and_hashing.py" in pf3["stale_baseline_tests"]
    sel3 = run_select_tests(
        workspace=ws,
        policy_path=pol_p,
        baseline_path=base_p,
        changed_files=["docs/note.md"],
        execute=False,
        output_path=ws / ".governance_runs" / "sel3.json",
    )
    ver3 = run_verify_changes(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=ws / ".governance_runs" / "ver3.json")
    rep_try_l0 = generate_governance_report(
        workspace=ws,
        preflight_path=ws / ".governance_runs" / "pf3.json",
        selection_path=ws / ".governance_runs" / "sel3.json",
        verify_path=ws / ".governance_runs" / "ver3.json",
        output_dir=ws / ".governance_runs" / "rep_try_l0",
        update_baseline=True,
    )
    assert rep_try_l0["acceptance_decision"] == "REJECTED"
    assert rep_try_l0["baseline_updated"] is False


def test_f03_junit_tampering_missing_xml_and_test_failed_always_rejected(tmp_path: Path) -> None:
    """F-03 反例：伪造 PASS=999、删除 JUnit XML、TEST_FAILED 状态及伪造 L0 风险降级均不可 APPROVED。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, init_baseline=True, rebuild_reason="init_f03")

    (ws / "core/hashing.py").write_text("def sha256_text(s: str) -> str:\n    return 'short'\n", encoding="utf-8")
    pf_p = ws / ".governance_runs" / "pf.json"
    ver_p = ws / ".governance_runs" / "ver.json"
    sel_p = ws / ".governance_runs" / "sel.json"
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=pf_p)
    run_verify_changes(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf_p, output_path=ver_p)
    sel_fail = run_select_tests(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf_p, execute=True, output_path=sel_p)
    assert sel_fail["status"] == "TEST_FAILED"

    # 1. 原生 TEST_FAILED 必须 REJECTED
    rep_fail = generate_governance_report(
        workspace=ws, preflight_path=pf_p, selection_path=sel_p, verify_path=ver_p, output_dir=ws / ".governance_runs" / "rep1"
    )
    assert rep_fail["acceptance_decision"] == "REJECTED"

    # 2. 篡改 JSON：强行改写 status=OK、PASS=999、FAIL=0、returncode=0，但底层 JUnit 仍是失败
    tampered = json.loads(sel_p.read_text(encoding="utf-8"))
    tampered["status"] = "OK"
    tampered["execution"]["PASS"] = 999
    tampered["execution"]["FAIL"] = 0
    tampered["execution"]["returncode"] = 0
    tampered_p = ws / ".governance_runs" / "sel_tampered.json"
    tampered_p.write_text(json.dumps(tampered, ensure_ascii=False, indent=2), encoding="utf-8")
    rep_tamper = generate_governance_report(
        workspace=ws, preflight_path=pf_p, selection_path=tampered_p, verify_path=ver_p, output_dir=ws / ".governance_runs" / "rep2"
    )
    assert rep_tamper["acceptance_decision"] == "REJECTED"
    assert rep_tamper["test_execution_breakdown"]["PASS"] != 999

    # 3. 篡改 JSON 伪装 L0 以逃避执行测试，仍须 REJECTED
    fake_l0 = dict(tampered)
    fake_l0["effective_risk_level"] = "L0"
    fake_l0["selection"] = {**tampered["selection"], "effective_risk_level": "L0", "selected_tests": []}
    fake_l0_p = ws / ".governance_runs" / "sel_l0.json"
    fake_l0_p.write_text(json.dumps(fake_l0, ensure_ascii=False, indent=2), encoding="utf-8")
    rep_l0 = generate_governance_report(
        workspace=ws, preflight_path=pf_p, selection_path=fake_l0_p, verify_path=ver_p, output_dir=ws / ".governance_runs" / "rep3"
    )
    assert rep_l0["acceptance_decision"] == "REJECTED"

    # 4. 即使测试真通过，只要删除了 JUnit XML 文件，报告也必须 REJECTED
    (ws / "core/hashing.py").write_text(
        "import hashlib\ndef sha256_text(s: str) -> str:\n    return hashlib.sha256((s or '').encode()).hexdigest()\n",
        encoding="utf-8",
    )
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=pf_p)
    run_verify_changes(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf_p, output_path=ver_p)
    sel_ok = run_select_tests(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf_p, execute=True, output_path=sel_p)
    assert sel_ok["status"] == "OK"
    junit_file = Path(sel_ok["execution"]["junit_xml"])
    assert junit_file.is_file()
    junit_file.unlink()
    rep_no_xml = generate_governance_report(
        workspace=ws, preflight_path=pf_p, selection_path=sel_p, verify_path=ver_p, output_dir=ws / ".governance_runs" / "rep4"
    )
    assert rep_no_xml["acceptance_decision"] == "REJECTED"


def test_f04_policy_weakening_approve_flag_and_rebuild_reason_cannot_bypass(tmp_path: Path) -> None:
    """F-04 反例：策略削弱、--approve-policy-change 自批与 --rebuild-reason 清洗均被拦截，并明确区分待审与已审。"""
    ws = _build_isolated_gov_workspace(tmp_path)
    pol_p = ws / "governance" / "policy.yaml"
    base_p = ws / "governance" / "baseline_state.json"
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, init_baseline=True, rebuild_reason="init_f04")

    # 1. L3 核心业务修改：状态须为 NEEDS_HUMAN_APPROVAL / human_identity_verified=False，且禁止 --update-baseline
    (ws / "core/agent/reviewer.py").write_text(
        "def verify_verdict(outcome: str) -> bool:\n    return outcome in {'completed', 'needs_human_review'}\n# v2\n",
        encoding="utf-8",
    )
    pf_p = ws / ".governance_runs" / "pf_l3.json"
    sel_p = ws / ".governance_runs" / "sel_l3.json"
    ver_p = ws / ".governance_runs" / "ver_l3.json"
    run_preflight(workspace=ws, policy_path=pol_p, baseline_path=base_p, output_path=pf_p)
    run_select_tests(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf_p, execute=True, output_path=sel_p)
    ver_l3 = run_verify_changes(workspace=ws, policy_path=pol_p, baseline_path=base_p, preflight_path=pf_p, output_path=ver_p)
    assert ver_l3["approval_detection_status"] == "DETECTED_NEEDS_HUMAN_APPROVAL"
    assert ver_l3["human_identity_verified"] is False
    rep_l3 = generate_governance_report(
        workspace=ws, preflight_path=pf_p, selection_path=sel_p, verify_path=ver_p, output_dir=ws / ".governance_runs" / "rep_l3", update_baseline=True
    )
    assert rep_l3["acceptance_decision"] == "NEEDS_HUMAN_APPROVAL"
    assert rep_l3["human_identity_verified"] is False
    assert rep_l3["baseline_updated"] is False

    # 2. 未验 L3 变更存在时，企图通过 --rebuild-reason 覆盖基线洗白变更必须失败
    proc_rb = subprocess.run(
        [sys.executable, str(ws / "tools/governance/preflight.py"), "--workspace", str(ws), "--rebuild-reason", "wipe_l3"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc_rb.returncode != 0
    assert "REBUILD_BLOCKED" in (proc_rb.stdout + proc_rb.stderr)

    # 3. 企图修改 policy.yaml 削弱安全等级（将 drawing_identity 移出 L3）+ 传入 --approve-policy-change，均被阻断
    ws_pol = _build_isolated_gov_workspace(tmp_path / "pol_case")
    p2 = ws_pol / "governance" / "policy.yaml"
    b2 = ws_pol / "governance" / "baseline_state.json"
    run_preflight(workspace=ws_pol, policy_path=p2, baseline_path=b2, init_baseline=True, rebuild_reason="init_pol")

    # 非削弱性修改（仅追加注释）+ CLI --approve-policy-change 仍不得构成已认证人工审批
    orig_pol_txt = p2.read_text(encoding="utf-8")
    p2.write_text(orig_pol_txt + "\n# harmless comment edit\n", encoding="utf-8")
    proc_flag = subprocess.run(
        [sys.executable, str(ws_pol / "tools/governance/verify_changes.py"), "--workspace", str(ws_pol), "--approve-policy-change"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc_flag.returncode != 0
    flag_out = json.loads(proc_flag.stdout)
    assert flag_out["passed"] is False
    assert flag_out["human_identity_verified"] is False
    assert flag_out["approval_detection_status"] == "DETECTED_NEEDS_HUMAN_APPROVAL"

    # 削弱性修改（关闭 forbid_skip_on_selector_failure 并删 L3 globs）+ --rebuild-reason 均被阻断
    weak_pol = yaml.safe_load(orig_pol_txt)
    weak_pol["test_requirements"]["forbid_skip_on_selector_failure"] = False
    weak_pol["risk_levels"]["L3"]["path_globs"] = [
        g for g in weak_pol["risk_levels"]["L3"]["path_globs"] if "drawing_identity" not in g
    ]
    p2.write_text(yaml.safe_dump(weak_pol, allow_unicode=True), encoding="utf-8")
    ver_weak = run_verify_changes(workspace=ws_pol, policy_path=p2, baseline_path=b2, approve_policy_change=True)
    assert ver_weak["passed"] is False
    assert ver_weak["self_expansion_detected"] is True
    assert ver_weak["approval_detection_status"] == "BLOCKED_POLICY_SELF_EXPANSION"

    proc_rb_pol = subprocess.run(
        [sys.executable, str(ws_pol / "tools/governance/preflight.py"), "--workspace", str(ws_pol), "--rebuild-reason", "clear_policy"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc_rb_pol.returncode != 0


def test_f07_rules_consistency_no_sandbox_all_conflict(tmp_path: Path) -> None:
    """F-07：新旧规则及 policy.yaml 保持一致——授权开发目录允许直改，试验/高风险/破坏性测试入 Sandbox，消除一刀切矛盾。"""
    compat = validate_rules_and_skills_compatibility(REPO_ROOT)
    assert compat["compatible"] is True, compat["errors"]

    legacy_txt = (REPO_ROOT / ".agents" / "rules" / "project-governance.md").read_text(encoding="utf-8")
    agents_txt = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    pol = load_policy(REPO_ROOT / "governance" / "policy.yaml")

    assert "所有自主研发与实验修改必须在 `sandbox/` 中进行" not in legacy_txt
    assert "sandbox" in legacy_txt and "sandbox" in agents_txt
    assert pol["development_boundaries"]["direct_dev_allowed_in_rd_mode"] is True
    assert "core" in pol["allowed_write_roots"] and "modules" in pol["allowed_write_roots"]

    # 反例：若旧规则仍写入矛盾的“全量强制 sandbox”条款，兼容性检查必须准确检出报错
    ws_bad = _build_isolated_gov_workspace(tmp_path / "bad_rule")
    (ws_bad / ".agents/rules/project-governance.md").write_text(
        "# 规则\n3. **沙箱隔离铁律**：所有自主研发与实验修改必须在 `sandbox/` 中进行。\n",
        encoding="utf-8",
    )
    bad_compat = validate_rules_and_skills_compatibility(ws_bad)
    assert bad_compat["compatible"] is False
    assert bad_compat["errors"]
