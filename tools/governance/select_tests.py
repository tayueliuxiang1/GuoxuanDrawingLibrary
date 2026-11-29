"""自动化测试选择与执行工具 (select_tests.py)：基于真实工作区变更、AST 闭包与 L0-L3 等级选跑并绑定源码/JUnit 证据。"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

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


def run_select_tests(
    *,
    workspace: Path,
    policy_path: Path,
    baseline_path: Path,
    preflight_path: Optional[Path] = None,
    changed_files: Optional[Sequence[str]] = None,
    declared_risk: Optional[str] = None,
    stage_end: bool = False,
    excluded_tests: Optional[Sequence[str]] = None,
    simulate_selector_error: bool = False,
    execute: bool = False,
    baseline_junit_path: Optional[Path] = None,
    junit_output_path: Optional[Path] = None,
    output_path: Optional[Path] = None,
) -> Dict[str, Any]:
    ws = Path(workspace).resolve()
    _ensure_import_root(ws)
    from governance.policy_loader import (
        GovernanceError,
        attribute_failures,
        build_python_import_graph,
        classify_risk_and_impact,
        compute_changed_files,
        compute_snapshot_sha256,
        detect_git_history,
        load_or_init_baseline,
        load_policy,
        parse_junit_report,
        resolve_transitive_dependencies,
        scan_workspace_hashes,
        select_impacted_tests,
        sha256_file,
    )

    policy = load_policy(policy_path)
    bp = Path(baseline_path)
    base_skip: List[str] = []
    if bp.resolve().is_relative_to(ws):
        base_skip.append(bp.resolve().relative_to(ws).as_posix())

    baseline = load_or_init_baseline(ws, bp, policy, init_if_missing=False)
    git_info = detect_git_history(ws)
    cur_policy_sha = sha256_file(Path(policy_path))
    cur_baseline_sha = sha256_file(bp) if bp.is_file() else ""

    diff = compute_changed_files(
        ws,
        baseline.get("file_hashes") or {},
        git_info=git_info,
        hint_changed_files=changed_files,
        skip_files=base_skip,
    )
    cur_snap_sha = compute_snapshot_sha256(diff["current_hashes"], cur_policy_sha)

    if preflight_path and Path(preflight_path).is_file():
        pf = json.loads(Path(preflight_path).read_text(encoding="utf-8"))
        if pf.get("status") != "OK":
            raise GovernanceError("PREFLIGHT_NOT_OK", "前置校验未通过，禁止继续测试选择", pf)
        if pf.get("workspace_snapshot_sha256") and pf.get("workspace_snapshot_sha256") != cur_snap_sha:
            raise GovernanceError(
                "PREFLIGHT_STALE",
                "preflight.json 对应的源码快照已过期，请先重新运行 preflight.py",
                {"preflight_snapshot": pf.get("workspace_snapshot_sha256"), "current_snapshot": cur_snap_sha},
            )

    graph = build_python_import_graph(ws)
    risk_res = classify_risk_and_impact(
        diff["changed_files"],
        policy,
        workspace=ws,
        declared_risk=declared_risk,
        import_graph=graph,
    )
    sel_res = select_impacted_tests(
        workspace=ws,
        policy=policy,
        risk_result=risk_res,
        stage_end=stage_end,
        excluded_tests=excluded_tests,
        simulate_selector_error=simulate_selector_error,
        import_graph=graph,
    )

    junit_p = Path(junit_output_path) if junit_output_path else ws / ".governance_runs" / "pytest_results.xml"
    exec_summary: Dict[str, Any] = {
        "executed": False,
        "returncode": None,
        "junit_xml": "",
        "junit_sha256": "",
        "collection_or_exec_error": False,
        "PASS": 0,
        "FAIL": 0,
        "SKIPPED": 0,
        "NOT_RUN": len(sel_res["selected_tests"]) + len(sel_res["not_selected_tests"]),
        "cases": [],
        "failure_attributions": [],
        "unverified_reason": "未开启 --run 参数（仅完成测试集合挑选）",
    }

    selected_files = list(sel_res["selected_tests"])
    if execute:
        if selected_files:
            junit_p.parent.mkdir(parents=True, exist_ok=True)
            if junit_p.exists():
                junit_p.unlink()
            cmd = [
                sys.executable,
                "-m",
                "pytest",
                *selected_files,
                "-v",
                "--tb=short",
                f"--junitxml={junit_p}",
            ]
            proc_env = os.environ.copy()
            repo_root = Path(__file__).resolve().parents[2].resolve()
            if ws.resolve() != repo_root:
                parts = [p for p in (proc_env.get("PYTHONPATH") or "").split(os.pathsep) if p]
                bootstrap = [p for p in parts if Path(p).name == "_sqlite_bootstrap"]
                rest = [p for p in parts if Path(p).name != "_sqlite_bootstrap"]
                proc_env["PYTHONPATH"] = os.pathsep.join(bootstrap + [str(ws.resolve())] + rest)
            proc = subprocess.run(cmd, cwd=str(ws), env=proc_env, capture_output=True, text=True, encoding="utf-8", errors="replace")
            parsed = parse_junit_report(junit_p)
            j_sha = sha256_file(junit_p) if junit_p.is_file() else ""
            coll_err = (not parsed.get("exists")) or (not parsed.get("valid_xml")) or (
                proc.returncode != 0 and parsed["FAIL"] == 0
            ) or (parsed["total"] == 0)
            attributions = attribute_failures(
                parsed,
                baseline_state=baseline,
                baseline_junit_path=baseline_junit_path,
            )
            exec_summary = {
                "executed": True,
                "command": cmd,
                "returncode": proc.returncode,
                "junit_xml": str(junit_p.resolve()) if junit_p.is_file() else "",
                "junit_sha256": j_sha,
                "collection_or_exec_error": coll_err,
                "PASS": parsed["PASS"],
                "FAIL": parsed["FAIL"],
                "SKIPPED": parsed["SKIPPED"],
                "NOT_RUN": len(sel_res["not_selected_tests"]),
                "cases": parsed["cases"],
                "failure_attributions": attributions,
                "stdout_tail": "\n".join((proc.stdout or "").splitlines()[-25:]),
                "stderr_tail": "\n".join((proc.stderr or "").splitlines()[-15:]),
                "unverified_reason": "pytest 执行或 JUnit 收集异常" if coll_err else "",
            }
        else:
            exec_summary = {
                "executed": True,
                "command": [],
                "returncode": 0,
                "junit_xml": "",
                "junit_sha256": "",
                "collection_or_exec_error": False,
                "PASS": 0,
                "FAIL": 0,
                "SKIPPED": 0,
                "NOT_RUN": len(sel_res["not_selected_tests"]),
                "cases": [],
                "failure_attributions": [],
                "unverified_reason": "; ".join(sel_res["not_run_notes"]) or "无代码测试需要执行",
            }

    # 绑定完整传递依赖闭包 + 核心治理/测试配置文件，防止多层传递源码改动漏检
    seed_files = set(risk_res["changed_files"]) | set(risk_res["impacted_modules"]) | set(selected_files)
    bound_files = resolve_transitive_dependencies(sorted(seed_files), graph.get("imports_by_file") or {})
    for cfg_rel in ("governance/policy.yaml", "tests/conftest.py", "pyproject.toml", "AGENTS.md"):
        if cfg_rel in diff["current_hashes"]:
            bound_files.add(cfg_rel)
    if stage_end:
        for rel_k in diff["current_hashes"]:
            if rel_k.endswith((".py", ".sql", ".yaml", ".json")):
                bound_files.add(rel_k)

    exec_passed = (
        (not execute)
        or (
            not exec_summary["collection_or_exec_error"]
            and exec_summary["FAIL"] == 0
            and exec_summary["returncode"] == 0
        )
    )
    payload: Dict[str, Any] = {
        "tool": "select_tests",
        "status": "OK" if exec_passed else "TEST_FAILED",
        "workspace": str(ws),
        "workspace_snapshot_sha256": cur_snap_sha,
        "policy_sha256": cur_policy_sha,
        "baseline_sha256": cur_baseline_sha,
        "diff_method": diff["diff_method"],
        "git_history_available": diff["git_history_available"],
        "git_reason": diff["git_reason"],
        "pre_baseline_history_status": diff["pre_baseline_history_status"],
        "actual_changed_files": diff["actual_changed_files"],
        "hint_changed_files": diff["hint_changed_files"],
        "omitted_from_hints": diff["omitted_from_hints"],
        "changed_files": risk_res["changed_files"],
        "file_risks": risk_res["file_risks"],
        "impacted_modules": risk_res["impacted_modules"],
        "effective_risk_level": risk_res["effective_risk_level"],
        "approval_required": risk_res["approval_required"],
        "required_approvals": risk_res["required_approvals"],
        "selection": sel_res,
        "execution": exec_summary,
        "current_source_hashes": {
            f: diff["current_hashes"][f]
            for f in sorted(bound_files)
            if f in diff["current_hashes"]
        },
    }

    if output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="国轩图库自动化变更影响分析与测试选择工具")
    parser.add_argument("--workspace", default=".", help="项目工作区路径")
    parser.add_argument("--policy", default="", help="policy.yaml 路径")
    parser.add_argument("--baseline", default="", help="基线状态文件")
    parser.add_argument("--preflight", default="", help="可选 preflight.json 路径")
    parser.add_argument(
        "--changed-files",
        nargs="*",
        default=None,
        help="可选补充提示文件路径（仅与真实 SHA-256/Git 变更求并集，永不覆盖或隐藏实际改动）",
    )
    parser.add_argument("--declared-risk", default=None, help="可选声明风险等级（若低于实算等级将被拒绝）")
    parser.add_argument("--exclude-tests", nargs="*", default=None, help="尝试排除的测试（L3 安全测试不可排除）")
    parser.add_argument("--stage-end", action="store_true", help="阶段结束模式：强制选跑全部测试回归")
    parser.add_argument("--simulate-selector-error", action="store_true", help="模拟测试选择器故障，校验不静默跳过")
    parser.add_argument("--run", action="store_true", help="实际执行所选 pytest 测试并输出四态统计")
    parser.add_argument("--baseline-junit", default="", help="历史基线 JUnit XML，用于区分原有失败与本次回归")
    parser.add_argument("--junit-output", default="", help="输出 JUnit XML 路径")
    parser.add_argument("--output", default="", help="输出 selection.json 路径")
    args = parser.parse_args(argv)

    ws = Path(args.workspace).resolve()
    _ensure_import_root(ws)
    from governance.policy_loader import GovernanceError

    policy_p = Path(args.policy).resolve() if args.policy else ws / "governance" / "policy.yaml"
    baseline_p = Path(args.baseline).resolve() if args.baseline else ws / "governance" / "baseline_state.json"
    preflight_p = Path(args.preflight).resolve() if args.preflight else None
    base_junit_p = Path(args.baseline_junit).resolve() if args.baseline_junit else None
    junit_out_p = Path(args.junit_output).resolve() if args.junit_output else ws / ".governance_runs" / "pytest_results.xml"
    out_p = Path(args.output).resolve() if args.output else ws / ".governance_runs" / "selection.json"

    try:
        res = run_select_tests(
            workspace=ws,
            policy_path=policy_p,
            baseline_path=baseline_p,
            preflight_path=preflight_p,
            changed_files=args.changed_files,
            declared_risk=args.declared_risk,
            stage_end=args.stage_end,
            excluded_tests=args.exclude_tests,
            simulate_selector_error=args.simulate_selector_error,
            execute=args.run,
            baseline_junit_path=base_junit_p,
            junit_output_path=junit_out_p,
            output_path=out_p,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["status"] == "OK" else 1
    except GovernanceError as exc:
        err = {
            "tool": "select_tests",
            "status": "ERROR",
            "error_code": exc.code,
            "error": exc.message,
            "details": exc.details,
        }
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(err, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
