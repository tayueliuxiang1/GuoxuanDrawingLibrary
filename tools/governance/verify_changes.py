"""变更边界与受保护资产校验工具 (verify_changes.py)：拦截越权写入、受保护文件篡改与策略自扩权。"""

from __future__ import annotations

import argparse
import json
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


def run_verify_changes(
    *,
    workspace: Path,
    policy_path: Path,
    baseline_path: Path,
    preflight_path: Optional[Path] = None,
    task_allowed_roots: Optional[Sequence[str]] = None,
    sealed_policy_path: Optional[Path] = None,
    approve_policy_change: bool = False,
    output_path: Optional[Path] = None,
) -> Dict[str, Any]:
    ws = Path(workspace).resolve()
    _ensure_import_root(ws)
    import yaml
    from governance.policy_loader import (
        GovernanceError,
        compute_snapshot_sha256,
        load_or_init_baseline,
        load_policy,
        scan_workspace_hashes,
        sha256_file,
        verify_workspace_changes,
    )

    # 若 policy.yaml 被刻意篡改导致 load_policy 报错，仍允许进入 verify_workspace_changes 以输出结构化 VIOLATION
    try:
        policy = load_policy(policy_path)
    except GovernanceError:
        raw = yaml.safe_load(Path(policy_path).read_text(encoding="utf-8")) if Path(policy_path).is_file() else {}
        policy = raw if isinstance(raw, dict) else {}

    bp = Path(baseline_path)
    base_skip: List[str] = []
    if bp.resolve().is_relative_to(ws):
        base_skip.append(bp.resolve().relative_to(ws).as_posix())

    baseline = load_or_init_baseline(ws, bp, policy if policy else load_policy(sealed_policy_path or policy_path), init_if_missing=False)
    cur_pol_sha = sha256_file(Path(policy_path)) if Path(policy_path).is_file() else ""
    cur_snap = compute_snapshot_sha256(scan_workspace_hashes(ws, skip_files=base_skip), cur_pol_sha)

    if preflight_path and Path(preflight_path).is_file():
        pf = json.loads(Path(preflight_path).read_text(encoding="utf-8"))
        if pf.get("status") != "OK":
            raise GovernanceError("PREFLIGHT_NOT_OK", "前置校验未通过，拒绝完成变更验收", pf)
        if pf.get("workspace_snapshot_sha256") and pf.get("workspace_snapshot_sha256") != cur_snap:
            raise GovernanceError(
                "PREFLIGHT_STALE",
                "preflight.json 对应的源码快照已过期，禁止继续复用旧 preflight 验收",
                {"preflight_snapshot": pf.get("workspace_snapshot_sha256"), "current_snapshot": cur_snap},
            )

    verdict = verify_workspace_changes(
        workspace=ws,
        policy=policy,
        baseline_state=baseline,
        task_allowed_roots=task_allowed_roots,
        sealed_policy_path=sealed_policy_path,
        approve_policy_change=approve_policy_change,
    )
    verdict["baseline_sha256"] = sha256_file(bp) if bp.is_file() else ""
    payload: Dict[str, Any] = {
        "tool": "verify_changes",
        "status": "OK" if verdict["passed"] else "VIOLATION",
        **verdict,
    }

    if output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="国轩图库开发治理边界与受保护资产校验工具")
    parser.add_argument("--workspace", default=".", help="项目工作区路径")
    parser.add_argument("--policy", default="", help="当前 policy.yaml 路径")
    parser.add_argument("--sealed-policy", default="", help="可选基线策略副本，用于校验是否存在自扩权")
    parser.add_argument("--baseline", default="", help="基线状态文件")
    parser.add_argument("--preflight", default="", help="可选 preflight.json 路径")
    parser.add_argument("--task-allowed-roots", nargs="*", default=None, help="本次任务进一步收窄的允许写入目录")
    parser.add_argument(
        "--approve-policy-change",
        action="store_true",
        help="声明策略变更请求（本地脚本仅作待审标记，不能代替独立人工审批或放行策略削弱）",
    )
    parser.add_argument("--output", default="", help="输出 verify.json 路径")
    args = parser.parse_args(argv)

    ws = Path(args.workspace).resolve()
    _ensure_import_root(ws)
    from governance.policy_loader import GovernanceError

    policy_p = Path(args.policy).resolve() if args.policy else ws / "governance" / "policy.yaml"
    baseline_p = Path(args.baseline).resolve() if args.baseline else ws / "governance" / "baseline_state.json"
    preflight_p = Path(args.preflight).resolve() if args.preflight else None
    sealed_p = Path(args.sealed_policy).resolve() if args.sealed_policy else None
    out_p = Path(args.output).resolve() if args.output else ws / ".governance_runs" / "verify.json"

    try:
        res = run_verify_changes(
            workspace=ws,
            policy_path=policy_p,
            baseline_path=baseline_p,
            preflight_path=preflight_p,
            task_allowed_roots=args.task_allowed_roots,
            sealed_policy_path=sealed_p,
            approve_policy_change=args.approve_policy_change,
            output_path=out_p,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["passed"] else 2
    except GovernanceError as exc:
        err = {"tool": "verify_changes", "status": "ERROR", "error_code": exc.code, "error": exc.message}
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(err, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
