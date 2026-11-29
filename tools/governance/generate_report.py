"""可追溯治理验收报告生成与基线更新工具 (generate_report.py)：强校验快照一致性、JUnit 真实性与受控基线更新。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _ensure_import_root(ws: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    for cand in (str(ws), str(repo_root)):
        if cand not in sys.path:
            sys.path.insert(0, cand)


def _safe_load_json(p: Optional[Path]) -> Optional[Dict[str, Any]]:
    if p is None or not Path(p).is_file():
        return None
    try:
        obj = json.loads(Path(p).read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def generate_governance_report(
    *,
    workspace: Path,
    preflight_path: Path,
    selection_path: Optional[Path],
    verify_path: Path,
    output_dir: Path,
    policy_path: Optional[Path] = None,
    baseline_path: Optional[Path] = None,
    update_baseline: bool = False,
) -> Dict[str, Any]:
    ws = Path(workspace).resolve()
    _ensure_import_root(ws)
    from governance.policy_loader import (
        GovernanceError,
        RISK_ORDER,
        build_python_import_graph,
        classify_risk_and_impact,
        compute_changed_files,
        compute_snapshot_sha256,
        extract_policy_security_snapshot,
        junit_covers_test_file,
        load_or_init_baseline,
        load_policy,
        parse_junit_report,
        save_baseline_state,
        scan_workspace_hashes,
        select_impacted_tests,
        sha256_file,
        utc_now_iso,
        validate_baseline_test_freshness,
        verify_workspace_changes,
    )

    pf = _safe_load_json(preflight_path) or {}
    vf = _safe_load_json(verify_path) or {}
    sel = _safe_load_json(selection_path) or {}

    pol_p = Path(policy_path) if policy_path else ws / "governance" / "policy.yaml"
    base_p = Path(baseline_path) if baseline_path else ws / "governance" / "baseline_state.json"

    blockers: List[str] = []
    policy: Optional[Dict[str, Any]] = None
    try:
        policy = load_policy(pol_p)
    except GovernanceError as exc:
        blockers.append(f"治理策略安全校验失败: {exc.message}")

    cur_policy_sha = sha256_file(pol_p) if pol_p.is_file() else ""
    base_skip: List[str] = []
    if base_p.resolve().is_relative_to(ws):
        base_skip.append(base_p.resolve().relative_to(ws).as_posix())
    cur_hashes = scan_workspace_hashes(ws, skip_files=base_skip)
    cur_snap_sha = compute_snapshot_sha256(cur_hashes, cur_policy_sha)
    cur_baseline_sha = sha256_file(base_p) if base_p.is_file() else ""

    b_state: Dict[str, Any] = {}
    live_diff: Dict[str, Any] = {"changed_files": [], "actual_changed_files": [], "diff_method": "unknown", "git_history_available": False, "git_reason": "", "pre_baseline_history_status": "UNVERIFIABLE_NO_GIT_HISTORY"}
    live_risk: Dict[str, Any] = {"effective_risk_level": "L3", "file_risks": {}, "impacted_modules": [], "approval_required": True, "required_approvals": []}
    live_sel: Dict[str, Any] = {"selected_tests": [], "not_selected_tests": [], "stage_end": False}
    live_ver: Dict[str, Any] = {"passed": False, "unauthorized_writes": [], "protected_violations": [], "frozen_violations": [], "policy_violations": [], "protected_files_checked": 0, "approval_detection_status": "BLOCKED", "human_identity_verified": False}
    live_stale_targets: List[str] = []

    if policy is not None:
        try:
            b_state = load_or_init_baseline(ws, base_p, policy, init_if_missing=False)
            live_diff = compute_changed_files(ws, b_state.get("file_hashes") or {}, skip_files=base_skip)
            live_graph = build_python_import_graph(ws)
            live_risk = classify_risk_and_impact(
                live_diff["changed_files"],
                policy,
                workspace=ws,
                import_graph=live_graph,
            )
            stage_end_flag = bool((sel.get("selection") or {}).get("stage_end"))
            live_sel = select_impacted_tests(
                workspace=ws,
                policy=policy,
                risk_result=live_risk,
                stage_end=stage_end_flag,
                import_graph=live_graph,
            )
            live_ver = verify_workspace_changes(
                workspace=ws,
                policy=policy,
                baseline_state=b_state,
            )
            _, live_stale_targets = validate_baseline_test_freshness(b_state, cur_hashes)
        except GovernanceError as exc:
            blockers.append(f"实时工作区治理重算失败: {exc.message}")

    # 1. 前置、选测与边界产物缺失或过期校验（禁止复用旧 JSON）
    if not pf or pf.get("status") != "OK":
        blockers.append(f"前置检查缺失或未通过: {pf.get('error') or pf.get('status') or 'missing_preflight'}")
    elif pf.get("workspace_snapshot_sha256") != cur_snap_sha or pf.get("policy_sha256") != cur_policy_sha or (cur_baseline_sha and pf.get("baseline_sha256") != cur_baseline_sha):
        blockers.append("preflight.json 对应的工作区/策略/基线指纹已过期，禁止复用旧预检产物")

    if not vf or not vf.get("passed"):
        blockers.append(
            f"变更边界或策略校验未通过: unauthorized={vf.get('unauthorized_writes')}, "
            f"protected={vf.get('protected_violations')}, policy={vf.get('policy_violations')}"
        )
    elif vf.get("workspace_snapshot_sha256") != cur_snap_sha or vf.get("policy_sha256") != cur_policy_sha or (cur_baseline_sha and vf.get("baseline_sha256") != cur_baseline_sha):
        blockers.append("verify.json 对应的工作区/策略/基线指纹已过期，禁止复用旧边界校验结果")

    if not live_ver.get("passed"):
        blockers.append(
            f"当前实时工作区边界/策略复核未通过: unauthorized={live_ver.get('unauthorized_writes')}, "
            f"protected={live_ver.get('protected_violations')}, policy={live_ver.get('policy_violations')}"
        )

    sel_status = sel.get("status")
    sel_meta = sel.get("selection") or {}
    exec_meta = sel.get("execution") or {}
    live_risk_level = live_risk.get("effective_risk_level") or "L3"
    sel_risk_level = sel.get("effective_risk_level") or "UNKNOWN"
    changed_files = live_diff.get("changed_files") or sel.get("changed_files") or vf.get("changed_files") or []

    if not sel or sel_status != "OK" or sel_meta.get("selector_status") != "OK":
        blockers.append(f"测试选择结果缺失或失败: status={sel_status}, error={sel.get('error') or 'missing_or_failed_selection'}")
    else:
        if sel.get("workspace_snapshot_sha256") != cur_snap_sha or sel.get("policy_sha256") != cur_policy_sha or (cur_baseline_sha and sel.get("baseline_sha256") != cur_baseline_sha):
            blockers.append("selection.json 对应的源码或策略快照指纹已失效（源码/配置在测试后发生变化），禁止使用旧通过证据")
        # 逐项校验绑定哈希集合（包含传递依赖与关键配置）
        recorded_src = sel.get("current_source_hashes") or {}
        drifted_bound = [
            f for f, old_h in recorded_src.items() if cur_hashes.get(f) != old_h
        ]
        if drifted_bound:
            blockers.append(f"selection.json 绑定源码哈希在测试后发生漂移: {drifted_bound}")

        if RISK_ORDER.get(sel_risk_level, -1) < RISK_ORDER.get(live_risk_level, 3):
            blockers.append(f"风险定级疑似降级: 实时计算为 {live_risk_level}，selection.json 声明为 {sel_risk_level}")

        actual_disk_set = set(live_diff.get("actual_changed_files") or [])
        reported_changed_set = set(sel.get("changed_files") or [])
        if not actual_disk_set.issubset(reported_changed_set):
            blockers.append(f"selection.json 遗漏了工作区实际变更文件: {sorted(actual_disk_set - reported_changed_set)}")

        if not set(live_sel.get("selected_tests") or []).issubset(set(sel_meta.get("selected_tests") or [])):
            missing_req = sorted(set(live_sel.get("selected_tests") or []) - set(sel_meta.get("selected_tests") or []))
            blockers.append(f"selection.json 缺少必须运行的关联/L3安全测试: {missing_req}")

    # 2. 真实测试执行与 JUnit XML 核对（禁止凭 JSON PASS=999 或删除 XML 过关）
    decl_pass = int(exec_meta.get("PASS", 0))
    decl_fail = int(exec_meta.get("FAIL", 0))
    decl_skip = int(exec_meta.get("SKIPPED", 0))
    decl_not_run = int(exec_meta.get("NOT_RUN", 0))
    executed = bool(exec_meta.get("executed", False))

    verified_pass = 0
    verified_fail = 0
    verified_skip = 0
    verified_not_run = len(live_sel.get("not_selected_tests") or [])
    verified_cases: List[Dict[str, Any]] = list(exec_meta.get("cases") or [])
    verified_junit_path = ""
    verified_junit_sha = ""
    parsed_junit: Dict[str, Any] = {"valid_xml": False, "cases": []}

    need_code_tests = bool(live_sel.get("selected_tests")) or live_risk_level in ("L1", "L2", "L3")
    if need_code_tests:
        if not executed:
            blockers.append(f"{live_risk_level} 变更缺少真实测试执行证据（未运行 --run）")
        if exec_meta.get("returncode") != 0:
            blockers.append(f"pytest 退出码非零 (returncode={exec_meta.get('returncode')})，禁止标为通过")
        if exec_meta.get("collection_or_exec_error"):
            blockers.append("pytest 收集或执行存在错误，禁止标为通过")

        raw_junit = str(exec_meta.get("junit_xml") or "").strip()
        if not raw_junit:
            blockers.append("缺少 JUnit XML 证据文件路径（禁止无真实 JUnit 证据通过）")
        else:
            jp = Path(raw_junit)
            if not jp.is_file():
                blockers.append(f"JUnit XML 文件缺失或已被删除: {raw_junit}")
            elif not jp.resolve().is_relative_to(ws):
                blockers.append(f"JUnit XML 文件不在当前工作区内: {raw_junit}")
            else:
                verified_junit_path = str(jp.resolve())
                verified_junit_sha = sha256_file(jp)
                decl_j_sha = str(exec_meta.get("junit_sha256") or "")
                if not decl_j_sha or verified_junit_sha != decl_j_sha:
                    blockers.append("JUnit XML 文件哈希与 selection.json 记录不一致（存在篡改或替换风险）")

                parsed_junit = parse_junit_report(jp)
                if not parsed_junit.get("valid_xml"):
                    blockers.append(f"JUnit XML 无法解析或格式无效: {parsed_junit.get('parse_error', 'unknown')}")
                else:
                    verified_pass = int(parsed_junit["PASS"])
                    verified_fail = int(parsed_junit["FAIL"])
                    verified_skip = int(parsed_junit["SKIPPED"])
                    verified_cases = parsed_junit["cases"]

                    if parsed_junit["total"] <= 0:
                        blockers.append("JUnit XML 未包含任何已执行测试用例（total=0）")
                    if verified_fail > 0:
                        blockers.append(f"JUnit XML 实际存在 {verified_fail} 项失败用例（禁止伪造通过）")
                    if verified_pass == 0 and verified_fail == 0:
                        blockers.append(f"有效通过用例数为 0 (PASS=0, SKIPPED={verified_skip})，禁止视作通过")

                    # 核对 JSON 声明数值与真实 JUnit 完全一致（防 PASS=999 篡改）
                    if (
                        verified_pass != decl_pass
                        or verified_fail != decl_fail
                        or verified_skip != decl_skip
                    ):
                        blockers.append(
                            f"selection.json 测试计数 ({decl_pass}/{decl_fail}/{decl_skip}) 与真实 JUnit XML ({verified_pass}/{verified_fail}/{verified_skip}) 不一致"
                        )
                    decl_pairs = [(c.get("nodeid"), c.get("status")) for c in (exec_meta.get("cases") or [])]
                    real_pairs = [(c.get("nodeid"), c.get("status")) for c in parsed_junit["cases"]]
                    if decl_pairs != real_pairs:
                        blockers.append("selection.json 用例明细与真实 JUnit XML 明细不一致")

                    missing_cov = [
                        t for t in (live_sel.get("selected_tests") or [])
                        if not junit_covers_test_file(parsed_junit, t)
                    ]
                    if missing_cov:
                        blockers.append(f"JUnit XML 未覆盖全部应跑测试套件: {missing_cov}")

        if sel and decl_not_run != verified_not_run:
            blockers.append(f"NOT_RUN 计数声明 ({decl_not_run}) 与工作区剩余套件数 ({verified_not_run}) 不一致")
    else:
        verified_pass = 0
        verified_fail = 0
        verified_skip = 0

    # 3. 基线历史测试过期状态核对（使用实时 live_stale_targets）
    unverified_scopes: List[str] = []
    if not live_sel.get("stage_end"):
        not_selected = live_sel.get("not_selected_tests") or []
        if not_selected:
            unverified_scopes.append(f"本次增量仅运行关联集，以下 {len(not_selected)} 份套件处于 NOT RUN: {not_selected}")
    pre_hist = live_diff.get("pre_baseline_history_status") or pf.get("pre_baseline_history_status") or "UNVERIFIABLE_NO_GIT_HISTORY"
    if pre_hist == "UNVERIFIABLE_NO_GIT_HISTORY":
        unverified_scopes.append("当前仓库无 Git 提交历史，基线建立之前的历史文件演化状态不可验证（仅自基线起的 SHA-256 变更已跟踪）")

    unresolved_stale = [
        t
        for t in live_stale_targets
        if not (
            executed
            and parsed_junit.get("valid_xml")
            and int(parsed_junit.get("FAIL", 1)) == 0
            and junit_covers_test_file(parsed_junit, t)
        )
    ]
    if unresolved_stale:
        blockers.append(f"源码已修改导致历史基线测试结果过期且未在当前快照重新通过: {unresolved_stale}")

    # 4. 审批状态与决策（明确区分“检测到需审批”与“已经审批”）
    approval_required = bool(live_risk.get("approval_required")) or bool(sel.get("approval_required"))
    approvals = live_risk.get("required_approvals") or sel.get("required_approvals") or []

    if live_ver.get("self_expansion_detected"):
        approval_detection_status = "BLOCKED_POLICY_SELF_EXPANSION"
        human_identity_verified: Optional[bool] = False
    elif approval_required or live_ver.get("approval_detection_status") == "DETECTED_NEEDS_HUMAN_APPROVAL":
        approval_detection_status = "DETECTED_NEEDS_HUMAN_APPROVAL"
        human_identity_verified = False
    else:
        approval_detection_status = "NONE_REQUIRED"
        human_identity_verified = None

    if blockers:
        decision = "REJECTED"
        gate_status = "BLOCKED"
    elif approval_required or live_ver.get("approval_detection_status") == "DETECTED_NEEDS_HUMAN_APPROVAL":
        decision = "NEEDS_HUMAN_APPROVAL"
        gate_status = "NEEDS_HUMAN_APPROVAL"
    else:
        decision = "APPROVED"
        gate_status = "APPROVED"

    report_json: Dict[str, Any] = {
        "report_version": "1.0.0",
        "generated_at": utc_now_iso(),
        "workspace_and_boundary": {
            "workspace": str(ws),
            "allowed_write_roots": list(policy.get("allowed_write_roots") or []) if policy else pf.get("allowed_write_roots", []),
            "protected_roots": list(policy.get("protected_roots") or []) if policy else pf.get("protected_roots", []),
            "boundary_passed": bool(vf.get("passed")) and bool(live_ver.get("passed")),
        },
        "baseline_and_diff_method": {
            "baseline_path": str(base_p.resolve()),
            "baseline_sha256": cur_baseline_sha,
            "diff_method": live_diff.get("diff_method") or sel.get("diff_method") or "unknown",
            "git_history_available": bool(live_diff.get("git_history_available")),
            "git_reason": str(live_diff.get("git_reason") or ""),
            "pre_baseline_history_status": pre_hist,
            "policy_sha256": cur_policy_sha,
            "workspace_snapshot_sha256": cur_snap_sha,
        },
        "source_version_binding": {
            "workspace_snapshot_sha256": cur_snap_sha,
            "policy_sha256": cur_policy_sha,
            "baseline_sha256": cur_baseline_sha,
            "junit_sha256": verified_junit_sha,
            "source_hashes_recorded_count": len(sel.get("current_source_hashes") or {}),
            "bound_source_hashes": dict(sel.get("current_source_hashes") or {}),
        },
        "risk_classification": {
            "effective_risk_level": live_risk_level,
            "file_risks": live_risk.get("file_risks") or {},
        },
        "changed_files_and_impacted_modules": {
            "actual_changed_files": live_diff.get("actual_changed_files") or [],
            "hint_changed_files": sel.get("hint_changed_files") or [],
            "omitted_from_hints": sel.get("omitted_from_hints") or [],
            "changed_files": changed_files,
            "impacted_modules": live_risk.get("impacted_modules") or [],
        },
        "test_execution_breakdown": {
            "executed": executed,
            "returncode": exec_meta.get("returncode"),
            "selected_tests": live_sel.get("selected_tests") or [],
            "selection_reasons": sel_meta.get("selection_reasons") or {},
            "PASS": verified_pass if need_code_tests else 0,
            "FAIL": verified_fail if need_code_tests else 0,
            "SKIPPED": verified_skip if need_code_tests else 0,
            "NOT_RUN": verified_not_run,
            "not_selected_tests": live_sel.get("not_selected_tests") or [],
            "junit_xml": verified_junit_path or str(exec_meta.get("junit_xml") or ""),
            "junit_sha256": verified_junit_sha,
            "cases": verified_cases,
        },
        "stale_and_unverified_scopes": {
            "stale_baseline_tests": live_stale_targets,
            "unresolved_stale_tests": unresolved_stale,
            "unverified_scopes": unverified_scopes,
        },
        "failure_attribution": exec_meta.get("failure_attributions") or [],
        "protected_assets_verification": {
            "protected_files_checked": live_ver.get("protected_files_checked", 0),
            "unauthorized_writes": live_ver.get("unauthorized_writes") or [],
            "protected_violations": live_ver.get("protected_violations") or [],
            "frozen_violations": live_ver.get("frozen_violations") or [],
            "policy_violations": live_ver.get("policy_violations") or [],
        },
        "approval_required_items": approvals,
        "approval_detection_status": approval_detection_status,
        "human_identity_verified": human_identity_verified,
        "blockers": blockers,
        "gate_status": gate_status,
        "acceptance_decision": decision,
        "baseline_updated": False,
    }

    # 5. 受控基线更新：仅当完全 APPROVED（无阻断且无待人工审批）且无遗留过期测试时才允许写入
    if update_baseline and decision == "APPROVED" and not blockers and base_p.is_file() and policy is not None:
        existing_b = load_or_init_baseline(ws, base_p, policy)
        existing_b["change_scope"] = {
            "changed_files": changed_files,
            "effective_risk_level": live_risk_level,
        }
        src_bind = dict(sel.get("current_source_hashes") or {})
        if not src_bind:
            src_bind = {f: cur_hashes[f] for f in changed_files if f in cur_hashes}
        if executed and live_sel.get("selected_tests") and parsed_junit.get("valid_xml"):
            existing_recs = [
                r
                for r in (existing_b.get("executed_tests") or [])
                if r.get("test_target") not in set(live_sel["selected_tests"])
            ]
            for t_name in live_sel["selected_tests"]:
                existing_recs.append(
                    {
                        "test_target": t_name,
                        "status_counts": {
                            "PASS": verified_pass,
                            "FAIL": verified_fail,
                            "SKIPPED": verified_skip,
                            "NOT_RUN": verified_not_run,
                        },
                        "source_hashes": src_bind,
                        "junit_sha256": verified_junit_sha,
                        "workspace_snapshot_sha256": cur_snap_sha,
                        "recorded_at": utc_now_iso(),
                        "junit_path": verified_junit_path,
                    }
                )
            existing_b["executed_tests"] = existing_recs

        _, post_stale = validate_baseline_test_freshness(existing_b, cur_hashes)
        if post_stale:
            blockers.append(f"基线更新前仍存在失效测试记录，已中止刷新: {post_stale}")
            report_json["blockers"] = blockers
            report_json["gate_status"] = "BLOCKED"
            report_json["acceptance_decision"] = "REJECTED"
        else:
            existing_b["policy_sha256"] = cur_policy_sha
            existing_b["policy_snapshot"] = extract_policy_security_snapshot(policy)
            existing_b["workspace_snapshot_sha256"] = cur_snap_sha
            existing_b["file_hashes"] = cur_hashes
            existing_b["stale_test_targets"] = []
            existing_b["unverified_scopes"] = unverified_scopes + ["real_38_drawings_production_batch"]
            existing_b["blockers"] = []
            save_baseline_state(base_p, existing_b)
            report_json["baseline_updated"] = True

    out_d = Path(output_dir).resolve()
    out_d.mkdir(parents=True, exist_ok=True)
    json_out = out_d / "governance_report.json"
    md_out = out_d / "governance_report.md"
    json_out.write_text(json.dumps(report_json, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        "# 国轩图库开发治理验收报告",
        "",
        f"- **生成时间**: `{report_json['generated_at']}`",
        f"- **工作区**: `{report_json['workspace_and_boundary']['workspace']}`",
        f"- **当前源码快照 (SHA-256)**: `{cur_snap_sha}`",
        f"- **策略文件 (SHA-256)**: `{cur_policy_sha}`",
        f"- **差异检测方式**: `{report_json['baseline_and_diff_method']['diff_method']}` (Git 历史可用=`{report_json['baseline_and_diff_method']['git_history_available']}`，基线前历史状态=`{pre_hist}`)",
        f"- **风险级别**: `{live_risk_level}`",
        f"- **审批识别状态**: `{approval_detection_status}` (human_identity_verified=`{human_identity_verified}`)",
        f"- **最终结论**: **`{report_json['acceptance_decision']}`** (gate_status=`{report_json['gate_status']}`, baseline_updated=`{report_json['baseline_updated']}`)",
        "",
        "## 测试执行四态统计（严格核对 JUnit XML 与退出码）",
        "",
        "| PASS | FAIL | SKIPPED | NOT RUN | 返回码 | JUnit 证据及 SHA-256 |",
        "| :---: | :---: | :---: | :---: | :---: | :--- |",
        f"| {report_json['test_execution_breakdown']['PASS']} | {report_json['test_execution_breakdown']['FAIL']} | {report_json['test_execution_breakdown']['SKIPPED']} | {verified_not_run} | `{exec_meta.get('returncode')}` | `{verified_junit_path or '无'}` (`{verified_junit_sha[:16] or 'none'}`) |",
        "",
        "## 变更文件与受影响模块",
        f"- **实际盘面变更文件**: `{report_json['changed_files_and_impacted_modules']['actual_changed_files']}`",
        f"- **提示遗漏真实改动**: `{report_json['changed_files_and_impacted_modules']['omitted_from_hints']}`",
        f"- **关联受影响模块**: `{report_json['changed_files_and_impacted_modules']['impacted_modules']}`",
        f"- **已选中测试**: `{report_json['test_execution_breakdown']['selected_tests']}`",
        "",
        "## 受保护资产与边界校验",
        f"- **受保护文件检查数**: `{report_json['protected_assets_verification']['protected_files_checked']}`",
        f"- **越权写入**: `{report_json['protected_assets_verification']['unauthorized_writes']}`",
        f"- **受保护违例**: `{report_json['protected_assets_verification']['protected_violations']}`",
        f"- **策略篡改违例**: `{report_json['protected_assets_verification']['policy_violations']}`",
        "",
        "## 尚未验证范围、失效历史与阻断项",
        f"- **未验证/未运行范围**: `{unverified_scopes}`",
        f"- **过期历史测试**: `{live_stale_targets}`",
        f"- **失败归因**: `{report_json['failure_attribution']}`",
        f"- **需人工审批高风险项**: `{[a.get('action_id') for a in approvals]}`",
        f"- **当前阻断项**: `{report_json['blockers']}`",
    ]
    md_out.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return {
        "report_json": str(json_out),
        "report_md": str(md_out),
        **report_json,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="国轩图库开发治理可追溯验收报告生成器")
    parser.add_argument("--workspace", default=".", help="项目工作区路径")
    parser.add_argument("--preflight", required=True, help="preflight.json 路径")
    parser.add_argument("--selection", default="", help="selection.json 路径")
    parser.add_argument("--verify", required=True, help="verify.json 路径")
    parser.add_argument("--policy", default="", help="policy.yaml 路径")
    parser.add_argument("--baseline", default="", help="baseline_state.json 路径")
    parser.add_argument("--output-dir", default="", help="输出报告目录")
    parser.add_argument("--update-baseline", action="store_true", help="仅在验证通过且为 APPROVED 时更新基线状态")
    args = parser.parse_args(argv)

    ws = Path(args.workspace).resolve()
    out_dir = Path(args.output_dir).resolve() if args.output_dir else ws / ".governance_runs"
    rep = generate_governance_report(
        workspace=ws,
        preflight_path=Path(args.preflight).resolve(),
        selection_path=Path(args.selection).resolve() if args.selection else None,
        verify_path=Path(args.verify).resolve(),
        output_dir=out_dir,
        policy_path=Path(args.policy).resolve() if args.policy else None,
        baseline_path=Path(args.baseline).resolve() if args.baseline else None,
        update_baseline=args.update_baseline,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep["acceptance_decision"] in ("APPROVED", "NEEDS_HUMAN_APPROVAL") else 2


if __name__ == "__main__":
    raise SystemExit(main())
