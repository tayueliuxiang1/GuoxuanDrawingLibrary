"""前置校验工具 (preflight.py)：核实工作区、策略合法性、受保护基线、Git 历史状态与工具环境。"""

from __future__ import annotations

import argparse
import importlib.util
import json
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

# Windows 控制台默认 CP936(GBK)：统一把标准流锁定为 UTF-8 并容忍无法编码的字符，
# 避免中文路径/中文报错在 GBK 管道或重定向场景抛 UnicodeEncodeError 而掩盖真实退出码。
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


def _check_environment(python_exe: str) -> Dict[str, Any]:
    pytest_ok = False
    pytest_ver = ""
    try:
        r = subprocess.run(
            [python_exe, "-m", "pytest", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        pytest_ok = r.returncode == 0
        pytest_ver = (r.stdout or r.stderr or "").strip()
    except Exception as exc:
        pytest_ver = f"error: {exc}"

    yaml_ok = importlib.util.find_spec("yaml") is not None
    return {
        "os": platform.platform(),
        "python_executable": python_exe,
        "python_version": platform.python_version(),
        "pytest_available": pytest_ok,
        "pytest_version": pytest_ver,
        "pyyaml_available": yaml_ok,
    }


def run_preflight(
    *,
    workspace: Path,
    policy_path: Path,
    baseline_path: Path,
    init_baseline: bool = False,
    rebuild_reason: str = "",
    output_path: Path | None = None,
) -> Dict[str, Any]:
    ws = Path(workspace).resolve()
    _ensure_import_root(ws)
    from governance.policy_loader import (
        GovernanceError,
        RULE_AND_POLICY_FILES,
        compute_changed_files,
        compute_snapshot_sha256,
        detect_git_history,
        load_or_init_baseline,
        load_policy,
        protected_anchor,
        sha256_file,
        validate_rules_and_skills_compatibility,
    )

    policy = load_policy(policy_path)
    git_info = detect_git_history(ws)
    compat = validate_rules_and_skills_compatibility(ws)
    env_info = _check_environment(sys.executable)
    if not env_info["pytest_available"]:
        raise GovernanceError("ENV_PYTEST_MISSING", "当前 Python 环境未安装 pytest")

    bp = Path(baseline_path)
    base_skip: List[str] = []
    if bp.resolve().is_relative_to(ws):
        base_skip.append(bp.resolve().relative_to(ws).as_posix())

    baseline = load_or_init_baseline(
        ws,
        bp,
        policy,
        init_if_missing=init_baseline,
        rebuild_reason=rebuild_reason,
    )

    prot_mismatches: List[str] = []
    for p_rel, exp_sha in sorted((baseline.get("protected_hashes") or {}).items()):
        fp = ws / p_rel
        if not fp.is_file():
            prot_mismatches.append(f"{p_rel} (MISSING)")
        elif protected_anchor(ws, p_rel) != exp_sha:
            prot_mismatches.append(f"{p_rel} (MODIFIED)")

    rule_policy_mismatches: List[str] = []
    cur_pol_sha = sha256_file(Path(policy_path))
    if baseline.get("policy_sha256") and cur_pol_sha != baseline.get("policy_sha256"):
        rule_policy_mismatches.append("governance/policy.yaml (MODIFIED)")
    for r_rel, r_sha in sorted((baseline.get("rule_and_policy_hashes") or {}).items()):
        fp = ws / r_rel
        if not fp.is_file():
            rule_policy_mismatches.append(f"{r_rel} (MISSING)")
        elif sha256_file(fp) != r_sha and r_rel != "governance/policy.yaml":
            rule_policy_mismatches.append(f"{r_rel} (MODIFIED)")

    diff = compute_changed_files(
        ws,
        baseline.get("file_hashes") or {},
        git_info=git_info,
        skip_files=base_skip,
    )
    cur_snap_sha = compute_snapshot_sha256(diff["current_hashes"], cur_pol_sha)
    base_file_sha = sha256_file(bp) if bp.is_file() else ""
    status = "OK" if (not prot_mismatches and not rule_policy_mismatches and compat["compatible"]) else "BLOCKED"

    payload: Dict[str, Any] = {
        "tool": "preflight",
        "status": status,
        "workspace": str(ws),
        "policy_path": str(Path(policy_path).resolve()),
        "policy_sha256": cur_pol_sha,
        "baseline_path": str(bp.resolve()),
        "baseline_sha256": base_file_sha,
        "workspace_snapshot_sha256": cur_snap_sha,
        "baseline_updated_at": baseline.get("updated_at", ""),
        "baseline_rebuild_reason": baseline.get("rebuild_reason", ""),
        "baseline_origin": baseline.get("baseline_origin", ""),
        "pre_baseline_history_status": baseline.get(
            "pre_baseline_history_status",
            "GIT_HISTORY_AVAILABLE" if git_info.get("git_history_available") else "UNVERIFIABLE_NO_GIT_HISTORY",
        ),
        "git_status": git_info,
        "rules_skills_compatibility": compat,
        "env": env_info,
        "allowed_write_roots": list(policy.get("allowed_write_roots") or []),
        "protected_roots": list(policy.get("protected_roots") or []),
        "protected_files_count": len(baseline.get("protected_hashes") or {}),
        "protected_mismatches": prot_mismatches,
        "rule_policy_mismatches": rule_policy_mismatches,
        "changed_files_since_baseline": diff["changed_files"],
        "diff_method": diff["diff_method"],
        "stale_baseline_tests": list(baseline.get("stale_test_targets") or []),
        "evaluated_baseline_tests": list(baseline.get("evaluated_tests") or []),
        "unverified_scopes": list(baseline.get("unverified_scopes") or []),
    }

    if output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if status != "OK":
        raise GovernanceError(
            "PREFLIGHT_BLOCKED",
            f"前置检查失败: prot_mismatches={prot_mismatches}, rule_policy_mismatches={rule_policy_mismatches}, compat_errors={compat['errors']}",
            details=payload,
        )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="国轩图库开发治理前置校验脚本")
    parser.add_argument("--workspace", default=".", help="项目工作区路径")
    parser.add_argument("--policy", default="", help="policy.yaml 路径（默认 <workspace>/governance/policy.yaml）")
    parser.add_argument("--baseline", default="", help="基线状态文件（默认 <workspace>/governance/baseline_state.json）")
    parser.add_argument("--init-baseline", action="store_true", help="当基线缺失时初始化基线清单")
    parser.add_argument("--rebuild-reason", default="", help="重建基线原因（既有基线存在未验变更/策略或保护资产漂移时禁止覆盖）")
    parser.add_argument("--output", default="", help="输出 preflight.json 路径")
    args = parser.parse_args(argv)

    ws = Path(args.workspace).resolve()
    _ensure_import_root(ws)
    from governance.policy_loader import GovernanceError

    policy_p = Path(args.policy).resolve() if args.policy else ws / "governance" / "policy.yaml"
    baseline_p = Path(args.baseline).resolve() if args.baseline else ws / "governance" / "baseline_state.json"
    out_p = Path(args.output).resolve() if args.output else ws / ".governance_runs" / "preflight.json"

    try:
        res = run_preflight(
            workspace=ws,
            policy_path=policy_p,
            baseline_path=baseline_p,
            init_baseline=args.init_baseline,
            rebuild_reason=args.rebuild_reason,
            output_path=out_p,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except GovernanceError as exc:
        err_payload = {"tool": "preflight", "status": "BLOCKED", "error_code": exc.code, "error": exc.message, "details": exc.details}
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(err_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
