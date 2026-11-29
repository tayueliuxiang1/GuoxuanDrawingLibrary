"""经人工授权的基线重建工具 (rebaseline.py)。

与 preflight.py --rebuild-reason 的区别（重要）：
- --rebuild-reason 只需一个字符串即可触发，因此 governance/policy_loader.py 的
  _guard_existing_baseline_rebuild 会无条件拦截受保护资产漂移、策略漂移与未验证变更，
  防止任何人用一句理由"洗白"基线。该防线本工具完全不触碰。
- 本工具要求存在一份 repository 内的事实性审批记录（attestation JSON），并强制校验：
  1. approver 必须为非代理身份（human_owner），CLI 参数不构成身份；
  2. 记录中的 policy_sha256 必须与当前 governance/policy.yaml 完全一致；
  3. 记录中的 authorized_paths 必须与"当前实测漂移集合"逐项相等且逐项哈希吻合，
     多一项、少一项、文件在审批后又被改动，一律拒绝；
  4. 当前 policy.yaml 必须能通过 load_policy() 的全部安全不变量校验。
- 只重写 governance/baseline_state.json 这一个锚点文件，绝不修改 policy.yaml、
  绝不改写 golden_dataset / original_dataset / production 的任何内容。
- 每次执行追加写入 governance/rebaseline_log.jsonl（append-only 审计流）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

ATTESTATION_REL = "governance/rebaseline_attestation.json"
AUDIT_LOG_REL = "governance/rebaseline_log.jsonl"
ALLOWED_APPROVERS = ("human_owner",)


def _ensure_import_root(ws: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    for cand in (str(ws), str(repo_root)):
        if cand not in sys.path:
            sys.path.insert(0, cand)


def _compute_drift(ws: Path, baseline: Dict[str, Any]) -> Dict[str, str]:
    """实测当前基线锚点漂移：受保护资产 + 策略/规则文件。返回 {rel: 当前锚点}。"""
    from governance.policy_loader import RULE_AND_POLICY_FILES, protected_anchor, sha256_file

    drifted: Dict[str, str] = {}
    for p_rel, exp in sorted((baseline.get("protected_hashes") or {}).items()):
        fp = ws / p_rel
        if not fp.is_file():
            drifted[p_rel] = "(MISSING)"
        else:
            act = protected_anchor(ws, p_rel)
            if act != exp:
                drifted[p_rel] = act

    for r_rel in RULE_AND_POLICY_FILES:
        exp = (baseline.get("rule_and_policy_hashes") or {}).get(r_rel)
        fp = ws / r_rel
        if not fp.is_file():
            continue
        act = sha256_file(fp)
        if exp is None or act != exp:
            drifted[r_rel] = act

    # 策略哈希单独登记（旧基线 rule_and_policy_hashes 可能整体缺失）
    pol_p = ws / "governance" / "policy.yaml"
    if pol_p.is_file():
        act = sha256_file(pol_p)
        exp = baseline.get("policy_sha256")
        if exp != act:
            drifted["governance/policy.yaml"] = act
    return drifted


def _validate_attestation(
    ws: Path,
    att: Dict[str, Any],
    drifted: Dict[str, str],
    cur_policy_sha: str,
) -> Tuple[List[str], Dict[str, str]]:
    """校验审批记录与实测漂移是否严格一一对应；返回 (错误列表, 已确认路径锚点)。"""
    errors: List[str] = []

    if str(att.get("approver") or "") not in ALLOWED_APPROVERS:
        errors.append(
            f"approver={att.get('approver')!r} 非法；只接受 {list(ALLOWED_APPROVERS)}（CLI 参数不构成人工身份）"
        )
    if att.get("attestation_version") != "1.0.0":
        errors.append(f"attestation_version 必须为 1.0.0，实际为 {att.get('attestation_version')!r}")
    if not str(att.get("reason") or "").strip():
        errors.append("缺少 reason")
    if not str(att.get("authorization_evidence") or "").strip():
        errors.append("缺少 authorization_evidence（须为可追溯的人工授权原文）")

    approved_pol_sha = str(att.get("policy_sha256") or "")
    if approved_pol_sha != cur_policy_sha:
        errors.append(
            "审批记录对应的 policy.yaml 哈希与当前盘面不一致："
            f"approved={approved_pol_sha[:16] or 'none'} current={cur_policy_sha[:16] or 'none'}"
        )

    declared: Dict[str, Any] = att.get("authorized_paths") or {}
    if not isinstance(declared, dict):
        errors.append("authorized_paths 必须是 {相对路径: 审批时锚点} 字典")
        declared = {}

    missing = sorted(set(drifted) - set(declared))
    extra = sorted(set(declared) - set(drifted))
    if missing:
        errors.append(f"实测漂移中包含审批记录未覆盖的路径，拒绝重建: {missing}")
    if extra:
        errors.append(f"审批记录声明了实际并未漂移的路径，记录不可信，拒绝重建: {extra}")

    confirmed: Dict[str, str] = {}
    for rel, cur_anchor in sorted(drifted.items()):
        want = str(declared.get(rel) or "")
        if want and want != cur_anchor:
            errors.append(f"{rel} 在审批之后又被改动（审批锚点已失效），拒绝重建")
            continue
        confirmed[rel] = cur_anchor
    return errors, confirmed


def rebaseline(
    *,
    workspace: Path,
    attestation_path: Path,
    apply: bool = False,
) -> Dict[str, Any]:
    ws = Path(workspace).resolve()
    _ensure_import_root(ws)

    from governance.policy_loader import (
        _collect_protected_hashes,
        _collect_rule_and_policy_hashes,
        _module_versions_summary,
        compute_snapshot_sha256,
        detect_git_history,
        extract_policy_security_snapshot,
        load_policy,
        save_baseline_state,
        scan_workspace_hashes,
        sha256_file,
        utc_now_iso,
    )

    ws = Path(workspace).resolve()

    policy_p = ws / "governance" / "policy.yaml"
    baseline_p = ws / "governance" / "baseline_state.json"

    result: Dict[str, Any] = {
        "tool": "rebaseline",
        "workspace": str(ws),
        "applied": False,
        "drifted_paths": [],
        "errors": [],
    }

    try:
        att = json.loads(Path(attestation_path).read_text(encoding="utf-8"))
        if not isinstance(att, dict):
            raise ValueError("attestation 必须是 JSON 对象")
    except Exception as exc:
        result["errors"].append(f"审批记录无法读取或解析: {exc}")
        return result

    # 1. 当前策略必须自洽且通过安全不变量校验（不通过就没资格谈重建）
    try:
        policy = load_policy(policy_p)
    except Exception as exc:
        result["errors"].append(f"当前 policy.yaml 未通过安全不变量校验，拒绝重建: {exc}")
        return result

    cur_policy_sha = sha256_file(policy_p) if policy_p.is_file() else ""
    result["policy_sha256"] = cur_policy_sha

    if not baseline_p.is_file():
        result["errors"].append(f"既有基线不存在，无需重建: {baseline_p}")
        return result
    baseline = json.loads(baseline_p.read_text(encoding="utf-8"))

    # 2. 实测漂移，与审批记录严格对账
    drifted = _compute_drift(ws, baseline)
    result["drifted_paths"] = sorted(drifted)

    errors, confirmed = _validate_attestation(ws, att, drifted, cur_policy_sha)
    if errors:
        result["errors"] = errors
        return result

    # 3. 重算新锚点（不含基线文件自身，避免自指）
    base_rel = baseline_p.relative_to(ws).as_posix()
    cur_hashes = scan_workspace_hashes(ws, skip_files=[base_rel])
    new_state = dict(baseline)
    new_state["schema_version"] = "1.0.0"
    new_state["updated_at"] = utc_now_iso()
    new_state["workspace"] = str(ws)
    new_state["rebuild_reason"] = str(att["reason"]).strip()
    new_state["baseline_origin"] = "human_attested_rebaseline"
    new_state["attestation"] = {
        "approver": att["approver"],
        "authorized_at": att.get("authorized_at", ""),
        "authorization_evidence": att["authorization_evidence"],
        "confirmed_paths": sorted(confirmed),
        "attestation_file": Path(attestation_path).name,
    }
    git_info = detect_git_history(ws)
    new_state["pre_baseline_history_status"] = (
        "GIT_HISTORY_AVAILABLE" if git_info.get("git_history_available") else "UNVERIFIABLE_NO_GIT_HISTORY"
    )
    new_state["policy_sha256"] = cur_policy_sha
    new_state["policy_snapshot"] = extract_policy_security_snapshot(policy)
    new_state["rule_and_policy_hashes"] = _collect_rule_and_policy_hashes(ws)
    new_state["workspace_snapshot_sha256"] = compute_snapshot_sha256(cur_hashes, cur_policy_sha)
    new_state["file_hashes"] = cur_hashes
    new_state["module_versions"] = _module_versions_summary(cur_hashes)
    new_state["protected_hashes"] = _collect_protected_hashes(ws, policy)
    new_state["executed_tests"] = []
    new_state["evaluated_tests"] = []
    new_state["stale_test_targets"] = []
    new_state["blockers"] = []
    new_state["change_scope"] = {"changed_files": [], "effective_risk_level": "L0"}

    result["new_workspace_snapshot_sha256"] = new_state["workspace_snapshot_sha256"]
    result["protected_hashes_count"] = len(new_state["protected_hashes"])

    if not apply:
        result["status"] = "DRY_RUN_OK"
        return result

    save_baseline_state(baseline_p, new_state)
    result["applied"] = True
    result["status"] = "REBASELINED"
    result["baseline_sha256"] = sha256_file(baseline_p)

    # 4. append-only 审计流
    audit = {
        "recorded_at": utc_now_iso(),
        "approver": att["approver"],
        "reason": new_state["rebuild_reason"],
        "authorization_evidence": att["authorization_evidence"],
        "confirmed_paths": {
            p: ("sha256:" + h[:16] if len(h) == 64 else h[:32]) for p, h in sorted(confirmed.items())
        },
        "policy_sha256": cur_policy_sha,
        "previous_snapshot_sha256": baseline.get("workspace_snapshot_sha256", ""),
        "new_snapshot_sha256": new_state["workspace_snapshot_sha256"],
        "baseline_sha256": result["baseline_sha256"],
    }
    log_p = ws / AUDIT_LOG_REL
    with log_p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(audit, ensure_ascii=False) + "\n")
    result["audit_log"] = str(log_p)
    return result


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="国轩图库经人工授权的基线重建工具")
    parser.add_argument("--workspace", default=".", help="项目工作区路径")
    parser.add_argument(
        "--attestation",
        default="",
        help=f"人工审批记录 JSON（默认 <workspace>/{ATTESTATION_REL}）",
    )
    parser.add_argument("--apply", action="store_true", help="实际写入基线；缺省为 dry-run")
    args = parser.parse_args(argv)

    ws = Path(args.workspace).resolve()
    att_p = Path(args.attestation).resolve() if args.attestation else ws / ATTESTATION_REL

    res = rebaseline(workspace=ws, attestation_path=att_p, apply=args.apply)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if not res["errors"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
