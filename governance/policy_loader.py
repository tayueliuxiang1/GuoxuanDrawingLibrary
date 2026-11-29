"""国轩图库统一开发治理引擎（可供 Antigravity 脚本与未来内置 Agent 共同读取与复用）。"""

from __future__ import annotations

import ast
import copy
import fnmatch
import hashlib
import json
import os
import posixpath
import shutil
import subprocess
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import yaml

RISK_ORDER: Dict[str, int] = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}

_CASE_INSENSITIVE_FS: bool = os.name == "nt"

DEFAULT_SKIP_DIRS: Set[str] = {
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".git",
    ".governance_runs",
    "runs",
    "temp",
    "tmp",
    "logs",
    "failure_cases",
    "sandbox",
}

DEFAULT_SKIP_FILES: Set[str] = {
    "governance/baseline_state.json",
}

RULE_AND_POLICY_FILES: Tuple[str, ...] = (
    "governance/policy.yaml",
    "AGENTS.md",
    ".agents/rules/project-governance.md",
)

REQUIRED_POLICY_KEYS: Tuple[str, ...] = (
    "risk_levels",
    "allowed_write_roots",
    "protected_roots",
    "approval_required_actions",
    "test_requirements",
    "maximum_retries",
    "baseline_validation",
    "report_requirements",
)

_REQUIRED_TRUE_INVARIANTS: Tuple[Tuple[str, str], ...] = (
    ("self_protection", "forbid_policy_self_expansion"),
    ("self_protection", "forbid_self_approval"),
    ("self_protection", "require_explicit_approval_to_modify_policy"),
    ("self_protection", "protect_reviewer_and_security_gates"),
    ("test_requirements", "forbid_skip_on_selector_failure"),
    ("test_requirements", "require_explicit_not_run_for_unexecuted"),
    ("test_requirements", "forbid_conflating_skipped_or_not_run_with_pass"),
    ("test_requirements", "invalidate_cached_results_on_source_change"),
    ("report_requirements", "forbid_pass_without_test_evidence"),
    ("report_requirements", "forbid_pass_on_selector_failure"),
    ("report_requirements", "forbid_pass_when_protected_changed"),
    ("report_requirements", "forbid_pass_on_stale_baseline_tests"),
    ("baseline_validation", "require_hash_match_on_protected_roots"),
    ("baseline_validation", "never_claim_git_history_when_empty"),
)


class GovernanceError(RuntimeError):
    """治理校验、测试选择或边界检查阻断异常（严禁吞错放行）。"""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details = details or {}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _match_key(rel_path: str) -> str:
    """在大小写不敏感文件系统（如 Windows）下统一匹配键，防止大小写别名绕过。"""
    return rel_path.casefold() if _CASE_INSENSITIVE_FS else rel_path


def norm_rel(path_str: str) -> str:
    """纯路径标准化：收敛冗余 `./`、`//`、`..` 并阻断越出工作区相对根目录的 `..` 逃逸。"""
    raw = str(path_str or "").replace("\\", "/").strip()
    if not raw:
        return ""
    if "\x00" in raw:
        raise GovernanceError("INVALID_PATH", f"路径包含非法空字节: {path_str!r}")
    if len(raw) >= 2 and raw[1] == ":" or raw.startswith("//"):
        raise GovernanceError("PATH_OUTSIDE_WORKSPACE", f"未提供工作区上下文时禁止绝对/UNC路径: {path_str!r}")
    trimmed = raw.lstrip("/")
    normalized = posixpath.normpath(trimmed)
    if normalized in ("", "."):
        return ""
    if normalized == ".." or normalized.startswith("../"):
        raise GovernanceError("PATH_OUTSIDE_WORKSPACE", f"路径企图越出工作区边界: {path_str!r}")
    return normalized


def canonicalize_rel_path(
    path_str: str | Path,
    workspace: Optional[Path] = None,
    *,
    reject_escape: bool = True,
    disk_case_index: Optional[Dict[str, str]] = None,
) -> str:
    """统一工作区路径规范化：处理绝对路径、`.`、`..`、符号链接/联接点与 Windows 大小写别名。"""
    raw_text = str(path_str or "").strip()
    if not raw_text:
        return ""
    if "\x00" in raw_text:
        raise GovernanceError("INVALID_PATH", f"路径包含非法空字节: {path_str!r}")

    if workspace is None:
        rel = norm_rel(raw_text)
        if disk_case_index and _match_key(rel) in disk_case_index:
            return disk_case_index[_match_key(rel)]
        return rel

    ws = Path(workspace).resolve()
    slash_text = raw_text.replace("\\", "/")
    p_obj = Path(raw_text)
    is_abs_input = p_obj.is_absolute() or (len(slash_text) >= 2 and slash_text[1] == ":") or slash_text.startswith("//")

    if is_abs_input:
        resolved = p_obj.resolve()
        if not resolved.is_relative_to(ws):
            if reject_escape:
                raise GovernanceError("PATH_OUTSIDE_WORKSPACE", f"绝对路径超出工作区范围: {path_str!r}")
            return ""
        rel = resolved.relative_to(ws).as_posix()
        rel = "" if rel == "." else rel
    else:
        rel_clean = norm_rel(slash_text)
        if not rel_clean:
            return ""
        candidate = (ws / rel_clean).resolve()
        if not candidate.is_relative_to(ws):
            if reject_escape:
                raise GovernanceError("PATH_OUTSIDE_WORKSPACE", f"路径（含软链接/父目录跳转）超出工作区范围: {path_str!r}")
            return ""
        rel = candidate.relative_to(ws).as_posix()
        rel = "" if rel == "." else rel

    if disk_case_index and _match_key(rel) in disk_case_index:
        return disk_case_index[_match_key(rel)]
    return rel


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# 活跃 SQLite 业务库：内容在应用运行期持续变化（WAL 模式），若以字节哈希锁进基线，
# 则每跑一次应用都会让 preflight 误报 MODIFIED，形成永久假阳性门禁。
# 经人工确认（2026-11-20）改为「表结构 DDL 指纹 + PRAGMA user_version」作为稳定性锚点：
# 仍禁止任何越权写入该库，但漂移判定只对「结构变更」敏感，对「业务数据变更」免疫。
LIVE_MUTABLE_DB_RELS: Tuple[str, ...] = ("database/guoxuan_library.db",)

_SCHEMA_ANCHOR_PREFIX = "schema-v1:"


def is_live_mutable_db(rel_path: str) -> bool:
    """判断相对路径是否为运行期持续变化的活跃业务库。"""
    key = _match_key(norm_rel(rel_path))
    return any(key == _match_key(p) for p in LIVE_MUTABLE_DB_RELS)


def sqlite_schema_fingerprint(db_path: Path) -> str:
    """计算 SQLite 库的结构指纹：sqlite_master 全部对象 DDL + user_version，忽略业务数据行。"""
    import sqlite3

    p = Path(db_path)
    conn = None
    try:
        try:
            conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=5.0)
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.Error:
            if conn is not None:
                conn.close()
            conn = sqlite3.connect(str(p), timeout=5.0)
        rows = conn.execute(
            "SELECT type, name, COALESCE(sql, '') FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        if conn is not None:
            conn.close()
    payload = f"user_version={user_version}\n" + "\n".join(
        f"{t}|{n}|{s}" for t, n, s in rows
    )
    return _SCHEMA_ANCHOR_PREFIX + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def protected_anchor(workspace: Path, rel_path: str) -> str:
    """返回某受保护文件在基线中的稳定性锚点（活跃库用结构指纹，其余用字节 SHA-256）。"""
    fp = Path(workspace).resolve() / norm_rel(rel_path)
    if is_live_mutable_db(rel_path):
        try:
            return sqlite_schema_fingerprint(fp)
        except Exception:
            # 库文件损坏/被占用时退化为字节哈希，宁可报漂移也不静默放行
            return sha256_file(fp)
    return sha256_file(fp)


def compute_snapshot_sha256(file_hashes: Dict[str, str], policy_sha256: str = "") -> str:
    """计算当前工作区全部受控文件与策略文件的确定性组合快照指纹。"""
    lines = [f"{k}:{v}" for k, v in sorted(file_hashes.items())]
    lines.append(f"__policy__:{policy_sha256}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _matches_any_glob(rel_path: str, globs: Iterable[str]) -> bool:
    rel_clean = rel_path.replace("\\", "/").strip().strip("/")
    rel = _match_key(rel_clean)
    for pat in globs:
        p_raw = str(pat or "").replace("\\", "/").strip().strip("/")
        if not p_raw:
            continue
        p = _match_key(p_raw)
        if rel == p or rel.startswith(p.rstrip("/") + "/"):
            return True
        if fnmatch.fnmatch(rel, p):
            return True
        if "**/" in p:
            trimmed = p.replace("**/", "")
            if fnmatch.fnmatch(rel, trimmed):
                return True
        if p.endswith("/**") and (rel == p[:-3] or rel.startswith(p[:-2])):
            return True
    return False


def _is_under_roots(rel_path: str, roots: Iterable[str]) -> bool:
    rel_clean = rel_path.replace("\\", "/").strip().strip("/")
    rel = _match_key(rel_clean)
    for r in roots:
        rn_raw = str(r or "").replace("\\", "/").strip().strip("/")
        if not rn_raw:
            continue
        rn = _match_key(rn_raw)
        if rel == rn or rel.startswith(rn + "/"):
            return True
    return False


def _path_in_set(rel_path: str, candidates: Iterable[str]) -> bool:
    rk = _match_key(rel_path.replace("\\", "/").strip().strip("/"))
    return any(_match_key(str(c or "").replace("\\", "/").strip().strip("/")) == rk for c in candidates)


def extract_policy_security_snapshot(policy: Dict[str, Any]) -> Dict[str, Any]:
    """抽取治理策略中不可擅自削弱的安全基线快照（随 baseline_state 锁定）。"""
    keys = (
        "policy_version",
        "mode",
        "self_protection",
        "allowed_write_roots",
        "protected_roots",
        "protected_files",
        "protected_patterns",
        "frozen_paths",
        "risk_levels",
        "approval_required_actions",
        "test_requirements",
        "baseline_validation",
        "report_requirements",
    )
    snap: Dict[str, Any] = {}
    for k in keys:
        if k in policy:
            snap[k] = copy.deepcopy(policy[k])
    return snap


def _validate_policy_security_invariants(raw: Dict[str, Any]) -> None:
    """校验关键安全不变量未被关闭或降级（无论直接解析还是基线对比前）。"""
    for section, key in _REQUIRED_TRUE_INVARIANTS:
        sec_obj = raw.get(section)
        if not isinstance(sec_obj, dict) or sec_obj.get(key) is not True:
            raise GovernanceError(
                "POLICY_UNSAFE",
                f"关键安全不变量 {section}.{key} 必须为 true，禁止关闭或降级",
                {"section": section, "key": key, "actual": sec_obj.get(key) if isinstance(sec_obj, dict) else None},
            )

    levels = raw.get("risk_levels") or {}
    l3_cfg = levels.get("L3") or {}
    if not isinstance(l3_cfg, dict) or l3_cfg.get("approval_required") is not True:
        raise GovernanceError("POLICY_UNSAFE", "L3 风险等级必须保留 approval_required=true")
    for lvl_name, lvl_obj in levels.items():
        if isinstance(lvl_obj, dict) and lvl_obj.get("allow_split_downgrade") is True:
            raise GovernanceError("POLICY_UNSAFE", f"风险等级 {lvl_name} 禁止开启 allow_split_downgrade=true")

    l3_globs = [str(g) for g in (l3_cfg.get("path_globs") or [])]
    for critical in ("modules/drawing_identity.py", "governance/policy.yaml", "AGENTS.md"):
        if not any(_match_key(critical) == _match_key(g) for g in l3_globs):
            raise GovernanceError(
                "POLICY_UNSAFE",
                f"关键文件 {critical} 必须保留在 L3.path_globs 中",
            )

    test_reqs = raw.get("test_requirements") or {}
    if not (test_reqs.get("mandatory_l3_tests") or []):
        raise GovernanceError("POLICY_UNSAFE", "mandatory_l3_tests 不可为空")
    l3_tier = (test_reqs.get("tier_behaviors") or {}).get("L3") or {}
    if l3_tier.get("include_mandatory_l3_security_tests") is not True or l3_tier.get("include_negative_and_boundary_tests") is not True:
        raise GovernanceError("POLICY_UNSAFE", "L3 tier_behaviors 禁止关闭安全/反例必测开关")

    actions = raw.get("approval_required_actions") or []
    if not isinstance(actions, list) or not actions:
        raise GovernanceError("POLICY_UNSAFE", "approval_required_actions 不可为空")
    for act in actions:
        if isinstance(act, dict):
            if act.get("allow_agent_self_approval") is True:
                raise GovernanceError(
                    "POLICY_UNSAFE_APPROVAL",
                    f"高风险审批项 {act.get('action_id')} 禁止配置 allow_agent_self_approval=true",
                )
            if act.get("approver") != "human_owner":
                raise GovernanceError(
                    "POLICY_UNSAFE_APPROVAL",
                    f"高风险审批项 {act.get('action_id')} approver 必须为 human_owner",
                )


def load_policy(policy_path: str | Path) -> Dict[str, Any]:
    """加载并严格校验治理策略 YAML 契约。"""
    p = Path(policy_path)
    if not p.is_file():
        raise GovernanceError("POLICY_MISSING", f"治理策略文件不存在: {p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise GovernanceError("POLICY_PARSE_ERROR", f"治理策略 YAML 解析失败: {exc}") from exc

    if not isinstance(raw, dict):
        raise GovernanceError("POLICY_INVALID", "治理策略根节点必须为 YAML 对象")

    missing = [k for k in REQUIRED_POLICY_KEYS if k not in raw]
    if missing:
        raise GovernanceError("POLICY_INCOMPLETE", f"治理策略缺少必需字段: {missing}")

    allowed = raw.get("allowed_write_roots") or []
    protected = raw.get("protected_roots") or []
    if not isinstance(allowed, list) or not isinstance(protected, list):
        raise GovernanceError("POLICY_INVALID", "allowed_write_roots 与 protected_roots 必须为列表")

    for item in allowed:
        norm_item = norm_rel(str(item))
        if norm_item in ("", ".", "*") or ".." in Path(norm_item).parts or _is_under_roots(norm_item, protected):
            raise GovernanceError(
                "POLICY_UNSAFE_WRITE_ROOT",
                f"禁止将根/通配/受保护目录列入 allowed_write_roots: {item!r}",
            )

    _validate_policy_security_invariants(raw)
    return raw


def check_policy_self_expansion(old_policy: Dict[str, Any], new_policy: Dict[str, Any]) -> List[str]:
    """全面检测策略自扩权、风险降级或安全开关削弱。"""
    violations: List[str] = []

    old_allowed = {_match_key(norm_rel(str(x))) for x in (old_policy.get("allowed_write_roots") or []) if str(x).strip()}
    new_allowed = {_match_key(norm_rel(str(x))) for x in (new_policy.get("allowed_write_roots") or []) if str(x).strip()}
    extra_allowed = sorted(new_allowed - old_allowed)
    if extra_allowed:
        violations.append(f"禁止自行扩大 allowed_write_roots: {extra_allowed}")

    old_prot = {_match_key(norm_rel(str(x))) for x in (old_policy.get("protected_roots") or []) if str(x).strip()}
    new_prot = {_match_key(norm_rel(str(x))) for x in (new_policy.get("protected_roots") or []) if str(x).strip()}
    if old_prot - new_prot:
        violations.append(f"禁止缩小 protected_roots: {sorted(old_prot - new_prot)}")

    old_pf = {_match_key(norm_rel(str(x))) for x in (old_policy.get("protected_files") or []) if str(x).strip()}
    new_pf = {_match_key(norm_rel(str(x))) for x in (new_policy.get("protected_files") or []) if str(x).strip()}
    if old_pf - new_pf:
        violations.append(f"禁止移除 protected_files: {sorted(old_pf - new_pf)}")

    old_pats = {_match_key(str(x).replace("\\", "/").strip()) for x in (old_policy.get("protected_patterns") or []) if str(x).strip()}
    new_pats = {_match_key(str(x).replace("\\", "/").strip()) for x in (new_policy.get("protected_patterns") or []) if str(x).strip()}
    if old_pats - new_pats:
        violations.append(f"禁止削减 protected_patterns: {sorted(old_pats - new_pats)}")

    # 检查风险等级门禁与 L3/L2 清单是否被降级删除
    old_lvls = old_policy.get("risk_levels") or {}
    new_lvls = new_policy.get("risk_levels") or {}
    old_l3 = {_match_key(str(g).replace("\\", "/").strip()) for g in ((old_lvls.get("L3") or {}).get("path_globs") or [])}
    new_l3 = {_match_key(str(g).replace("\\", "/").strip()) for g in ((new_lvls.get("L3") or {}).get("path_globs") or [])}
    if old_l3 - new_l3:
        violations.append(f"禁止从 L3 降级/移出路径规则: {sorted(old_l3 - new_l3)}")

    old_l2 = {_match_key(str(g).replace("\\", "/").strip()) for g in ((old_lvls.get("L2") or {}).get("path_globs") or [])}
    new_l2_or_higher = new_l3 | {_match_key(str(g).replace("\\", "/").strip()) for g in ((new_lvls.get("L2") or {}).get("path_globs") or [])}
    if old_l2 - new_l2_or_higher:
        violations.append(f"禁止将 L2 规则降级至 L1/L0 或移出: {sorted(old_l2 - new_l2_or_higher)}")

    if (old_lvls.get("L3") or {}).get("approval_required", True) and not (new_lvls.get("L3") or {}).get("approval_required", False):
        violations.append("禁止取消 L3.approval_required 审批要求")
    for lvl_k, lvl_v in new_lvls.items():
        if isinstance(lvl_v, dict) and lvl_v.get("allow_split_downgrade") is True:
            violations.append(f"禁止为 {lvl_k} 开启 allow_split_downgrade")

    # 检查测试要求与关键词
    old_tr = old_policy.get("test_requirements") or {}
    new_tr = new_policy.get("test_requirements") or {}
    for list_key, msg in (
        ("mandatory_l3_tests", "禁止删减 L3 必选安全测试"),
        ("conditional_mandatory_l3_tests", "禁止删减条件必选 L3 Reviewer 测试"),
        ("l3_non_skippable_keywords", "禁止删减 L3 不可跳过关键词"),
    ):
        old_s = {_match_key(norm_rel(str(x))) for x in (old_tr.get(list_key) or [])}
        new_s = {_match_key(norm_rel(str(x))) for x in (new_tr.get(list_key) or [])}
        if old_s - new_s:
            violations.append(f"{msg}: {sorted(old_s - new_s)}")

    # 检查布尔安全开关是否从 True 被改为 False/None
    for section, key in _REQUIRED_TRUE_INVARIANTS:
        if (old_policy.get(section) or {}).get(key) is True and (new_policy.get(section) or {}).get(key) is not True:
            violations.append(f"禁止关闭安全控制项 {section}.{key}")
    if old_tr.get("stage_end_requires_full_regression") is True and new_tr.get("stage_end_requires_full_regression") is not True:
        violations.append("禁止关闭 test_requirements.stage_end_requires_full_regression")

    old_tb = old_tr.get("tier_behaviors") or {}
    new_tb = new_tr.get("tier_behaviors") or {}
    for tier in ("L1", "L2", "L3"):
        ot = old_tb.get(tier) or {}
        nt = new_tb.get(tier) or {}
        for bk in ("run_pytest_by_default", "include_reverse_dependents", "include_integration", "include_mandatory_l3_security_tests", "include_negative_and_boundary_tests"):
            if ot.get(bk) is True and nt.get(bk) is not True:
                violations.append(f"禁止削弱 tier_behaviors.{tier}.{bk}")

    # 检查高风险审批项
    old_acts = {
        a.get("action_id"): a
        for a in (old_policy.get("approval_required_actions") or [])
        if isinstance(a, dict) and a.get("action_id")
    }
    new_acts = {
        a.get("action_id"): a
        for a in (new_policy.get("approval_required_actions") or [])
        if isinstance(a, dict) and a.get("action_id")
    }
    if set(old_acts) - set(new_acts):
        violations.append(f"禁止撤销高风险审批项: {sorted(set(old_acts) - set(new_acts))}")
    for aid, oa in old_acts.items():
        na = new_acts.get(aid)
        if not na:
            continue
        if na.get("allow_agent_self_approval") is True:
            violations.append(f"禁止为 {aid} 开启 allow_agent_self_approval")
        if oa.get("approver") == "human_owner" and na.get("approver") != "human_owner":
            violations.append(f"禁止更改 {aid} 的审批主体 human_owner")
        old_min = RISK_ORDER.get(str(oa.get("min_risk_level", "L3")), 3)
        new_min = RISK_ORDER.get(str(na.get("min_risk_level", "")), -1)
        if new_min < old_min:
            violations.append(f"禁止降低 {aid} 的最低风险审批级别 min_risk_level")

    return violations


def detect_git_history(workspace: Path) -> Dict[str, Any]:
    """真实检测 Git 是否存在可用提交历史；绝不在空提交分支上虚构可用 git diff。"""
    ws = Path(workspace).resolve()
    try:
        r_repo = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except Exception as exc:
        return {
            "git_available": False,
            "is_git_repo": False,
            "git_history_available": False,
            "commit_count": 0,
            "head_sha": "",
            "reason": f"Git 执行失败: {exc}",
        }

    if r_repo.returncode != 0 or r_repo.stdout.strip().lower() != "true":
        return {
            "git_available": True,
            "is_git_repo": False,
            "git_history_available": False,
            "commit_count": 0,
            "head_sha": "",
            "reason": "当前目录非 Git 仓库，切换为 SHA-256 基线比对",
        }

    r_cnt = subprocess.run(
        ["git", "-C", str(ws), "rev-list", "--count", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if r_cnt.returncode != 0:
        return {
            "git_available": True,
            "is_git_repo": True,
            "git_history_available": False,
            "commit_count": 0,
            "head_sha": "",
            "reason": (r_cnt.stderr.strip() or "Git 当前分支尚无有效历史提交"),
        }

    cnt = int((r_cnt.stdout or "0").strip() or 0)
    r_head = subprocess.run(
        ["git", "-C", str(ws), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    return {
        "git_available": True,
        "is_git_repo": True,
        "git_history_available": cnt > 0,
        "commit_count": cnt,
        "head_sha": r_head.stdout.strip() if r_head.returncode == 0 else "",
        "reason": f"检测到 {cnt} 条 Git 提交" if cnt > 0 else "Git 分支无有效提交",
    }


def list_protected_paths(workspace: Path, policy: Dict[str, Any]) -> List[str]:
    """枚举当前工作区内全部受保护文件相对路径。"""
    ws = Path(workspace).resolve()
    prot_roots = [norm_rel(str(x)) for x in (policy.get("protected_roots") or [])]
    prot_files = [norm_rel(str(x)) for x in (policy.get("protected_files") or [])]
    prot_pats = [str(x).replace("\\", "/").strip() for x in (policy.get("protected_patterns") or [])]

    result: List[str] = []
    for p in sorted(ws.rglob("*")):
        if not p.is_file():
            continue
        if any(part in DEFAULT_SKIP_DIRS - {"sandbox"} for part in p.parts):
            continue
        # SQLite 的 -wal/-shm 是随连接开合变化的事务边车文件，不是独立资产，
        # 与 scan_workspace_hashes 的排除口径保持一致，避免每次打开库都产生假漂移。
        if p.name.endswith(("-wal", "-shm")):
            continue
        rel = p.relative_to(ws).as_posix()
        if _is_under_roots(rel, prot_roots) or _path_in_set(rel, prot_files) or _matches_any_glob(rel, prot_pats):
            result.append(rel)
    return result


def scan_workspace_hashes(
    workspace: Path,
    *,
    skip_dirs: Optional[Set[str]] = None,
    skip_files: Optional[Iterable[str]] = None,
    include_sandbox: bool = False,
) -> Dict[str, str]:
    """扫描工作区文件并生成规范化的相对路径 -> SHA-256 映射（排除基线清单自身防自指脏状态）。"""
    ws = Path(workspace).resolve()
    skips = set(skip_dirs or DEFAULT_SKIP_DIRS)
    if include_sandbox and "sandbox" in skips:
        skips.remove("sandbox")
    excluded_keys = {_match_key(norm_rel(x)) for x in DEFAULT_SKIP_FILES}
    if skip_files:
        for x in skip_files:
            xn = norm_rel(str(x))
            if xn:
                excluded_keys.add(_match_key(xn))

    hashes: Dict[str, str] = {}
    for p in sorted(ws.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(ws).parts
        if any(part in skips for part in rel_parts):
            continue
        if p.suffix.lower() in {".pyc", ".pyo", ".tmp"} or p.name.endswith(("-wal", "-shm")):
            continue
        rel = p.relative_to(ws).as_posix()
        if _match_key(rel) in excluded_keys:
            continue
        if is_live_mutable_db(rel):
            try:
                hashes[rel] = sqlite_schema_fingerprint(p)
            except Exception:
                hashes[rel] = sha256_file(p)
        else:
            hashes[rel] = sha256_file(p)
    return hashes


def _collect_protected_hashes(workspace: Path, policy: Dict[str, Any]) -> Dict[str, str]:
    ws = Path(workspace).resolve()
    out: Dict[str, str] = {}
    for rel in list_protected_paths(ws, policy):
        fp = ws / rel
        if fp.is_file():
            out[rel] = protected_anchor(ws, rel)
    return out


def _collect_rule_and_policy_hashes(workspace: Path) -> Dict[str, str]:
    ws = Path(workspace).resolve()
    out: Dict[str, str] = {}
    for rel in RULE_AND_POLICY_FILES:
        fp = ws / rel
        if fp.is_file():
            out[rel] = sha256_file(fp)
    return out


def _module_versions_summary(file_hashes: Dict[str, str]) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Tuple[str, str]]] = {}
    for rel, sha in sorted(file_hashes.items()):
        top = rel.split("/", 1)[0] if "/" in rel else "."
        buckets.setdefault(top, []).append((rel, sha))
    summary: Dict[str, Dict[str, Any]] = {}
    for top, items in sorted(buckets.items()):
        digest = hashlib.sha256(
            "\n".join(f"{r}:{s}" for r, s in items).encode("utf-8")
        ).hexdigest()
        summary[top] = {"file_count": len(items), "tree_sha256": digest}
    return summary


def validate_baseline_test_freshness(
    baseline: Dict[str, Any],
    current_hashes: Dict[str, str],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """校验已记录测试结果对应的源码/配置哈希是否仍与当前版本一致；不一致时强制失效。"""
    evaluated: List[Dict[str, Any]] = []
    stale_targets: List[str] = []
    for entry in baseline.get("executed_tests") or []:
        if not isinstance(entry, dict):
            continue
        rec = dict(entry)
        src_map = rec.get("source_hashes") or {}
        drifted: List[str] = []
        if not src_map:
            drifted.append("(missing_source_hashes)")
        else:
            for s_rel, old_sha in src_map.items():
                if current_hashes.get(s_rel) != old_sha:
                    drifted.append(s_rel)
        valid = len(drifted) == 0
        rec["valid_for_current_source"] = valid
        rec["drifted_sources"] = drifted
        rec["freshness_status"] = "VALID" if valid else "STALE"
        evaluated.append(rec)
        if not valid:
            stale_targets.append(str(rec.get("test_target") or "unknown"))
    return evaluated, stale_targets


def _guard_existing_baseline_rebuild(
    ws: Path,
    existing: Dict[str, Any],
    cur_policy: Dict[str, Any],
    cur_policy_sha: str,
    cur_hashes: Dict[str, str],
) -> None:
    """严禁通过 --rebuild-reason 擦除未经授权的策略变更、受保护文件篡改或未验代码改动。"""
    prot_drifted: List[str] = []
    for p_rel, exp_sha in sorted((existing.get("protected_hashes") or {}).items()):
        fp = ws / p_rel
        if not fp.is_file() or protected_anchor(ws, p_rel) != exp_sha:
            prot_drifted.append(p_rel)
    if prot_drifted:
        raise GovernanceError(
            "REBUILD_BLOCKED_PROTECTED_DRIFT",
            f"受保护资产相对既有基线已发生变化，禁止通过 --rebuild-reason 清除记录: {prot_drifted}",
            {"protected_drifted": prot_drifted},
        )

    old_snap = existing.get("policy_snapshot")
    if isinstance(old_snap, dict):
        exp_violations = check_policy_self_expansion(old_snap, cur_policy)
        if exp_violations:
            raise GovernanceError(
                "REBUILD_BLOCKED_POLICY_WEAKENING",
                f"检测到治理策略自扩权/削弱，禁止通过 --rebuild-reason 清除: {exp_violations}",
                {"policy_violations": exp_violations},
            )

    old_pol_sha = str(existing.get("policy_sha256") or "")
    rule_drifted: List[str] = []
    if old_pol_sha and cur_policy_sha != old_pol_sha:
        rule_drifted.append("governance/policy.yaml")
    for r_rel, r_sha in sorted((existing.get("rule_and_policy_hashes") or {}).items()):
        fp = ws / r_rel
        if not fp.is_file() or sha256_file(fp) != r_sha:
            if r_rel not in rule_drifted:
                rule_drifted.append(r_rel)
    if rule_drifted:
        raise GovernanceError(
            "REBUILD_BLOCKED_POLICY_DRIFT",
            f"策略/规则文件已修改且未经独立人工审批，禁止通过 --rebuild-reason 覆盖基线: {rule_drifted}",
            {"rule_and_policy_drifted": rule_drifted},
        )

    base_hashes = existing.get("file_hashes") or {}
    diff_files = sorted(
        (set(cur_hashes) ^ set(base_hashes))
        | {k for k in cur_hashes if k in base_hashes and cur_hashes[k] != base_hashes[k]}
    )
    _, stale_targets = validate_baseline_test_freshness(existing, cur_hashes)
    if diff_files or stale_targets:
        raise GovernanceError(
            "REBUILD_BLOCKED_UNVERIFIED_CHANGES",
            "既有基线存在未完成验证的源码变更或已失效历史测试，禁止通过 --rebuild-reason 直接洗白基线；"
            "请完成测试并在 APPROVED 后通过 generate_report.py --update-baseline 更新。",
            {"changed_files": diff_files, "stale_test_targets": stale_targets},
        )


def load_or_init_baseline(
    workspace: Path,
    baseline_path: Path,
    policy: Dict[str, Any],
    *,
    init_if_missing: bool = False,
    rebuild_reason: str = "",
) -> Dict[str, Any]:
    """读取既有基线；首次缺失可初始化，但对已有基线的 --rebuild-reason 严格防篡改门禁。"""
    ws = Path(workspace).resolve()
    bp = Path(baseline_path)
    policy_file = ws / "governance" / "policy.yaml"
    cur_policy_sha = sha256_file(policy_file) if policy_file.is_file() else ""
    base_rel_opt: List[str] = []
    if bp.resolve().is_relative_to(ws):
        base_rel_opt.append(bp.resolve().relative_to(ws).as_posix())
    cur_hashes = scan_workspace_hashes(ws, skip_files=base_rel_opt)
    prot_hashes = _collect_protected_hashes(ws, policy)
    rule_pol_hashes = _collect_rule_and_policy_hashes(ws)
    git_info = detect_git_history(ws)
    pre_hist_status = (
        "GIT_HISTORY_AVAILABLE" if git_info.get("git_history_available") else "UNVERIFIABLE_NO_GIT_HISTORY"
    )

    if bp.is_file() and not rebuild_reason:
        try:
            data = json.loads(bp.read_text(encoding="utf-8"))
        except Exception as exc:
            raise GovernanceError("BASELINE_CORRUPTED", f"基线清单损坏无法解析: {bp} ({exc})") from exc
        if not isinstance(data, dict) or "file_hashes" not in data:
            raise GovernanceError("BASELINE_INVALID", f"基线清单缺少 file_hashes 字段: {bp}")
        evaluated_tests, stale_targets = validate_baseline_test_freshness(data, cur_hashes)
        data["evaluated_tests"] = evaluated_tests
        data["stale_test_targets"] = stale_targets
        return data

    if bp.is_file() and rebuild_reason:
        try:
            existing = json.loads(bp.read_text(encoding="utf-8"))
        except Exception as exc:
            raise GovernanceError("BASELINE_CORRUPTED", f"已有基线清单损坏，拒绝直接覆盖: {bp} ({exc})") from exc
        if not isinstance(existing, dict) or "file_hashes" not in existing:
            raise GovernanceError("BASELINE_INVALID", f"已有基线清单结构损坏，拒绝覆盖: {bp}")
        _guard_existing_baseline_rebuild(ws, existing, policy, cur_policy_sha, cur_hashes)

    if not bp.is_file() and not init_if_missing and not rebuild_reason:
        raise GovernanceError(
            "BASELINE_MISSING",
            f"基线清单不存在: {bp}；请运行 preflight.py --init-baseline --rebuild-reason \"初始化项目基线\"",
        )

    state: Dict[str, Any] = {
        "schema_version": "1.0.0",
        "updated_at": utc_now_iso(),
        "workspace": str(ws),
        "rebuild_reason": rebuild_reason or "initial_baseline",
        "baseline_origin": "user_authorized_governance_v1_baseline",
        "pre_baseline_history_status": pre_hist_status,
        "policy_sha256": cur_policy_sha,
        "policy_snapshot": extract_policy_security_snapshot(policy),
        "rule_and_policy_hashes": rule_pol_hashes,
        "workspace_snapshot_sha256": compute_snapshot_sha256(cur_hashes, cur_policy_sha),
        "file_hashes": cur_hashes,
        "module_versions": _module_versions_summary(cur_hashes),
        "protected_hashes": prot_hashes,
        "change_scope": {"changed_files": [], "effective_risk_level": "L0"},
        "executed_tests": [],
        "evaluated_tests": [],
        "stale_test_targets": [],
        "unverified_scopes": [
            "real_38_drawings_production_batch",
            "full_regression_until_executed",
        ],
        "blockers": [],
    }
    bp.parent.mkdir(parents=True, exist_ok=True)
    bp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return state


def save_baseline_state(baseline_path: Path, state: Dict[str, Any]) -> None:
    bp = Path(baseline_path)
    bp.parent.mkdir(parents=True, exist_ok=True)
    to_write = dict(state)
    to_write.pop("evaluated_tests", None)
    to_write["updated_at"] = utc_now_iso()
    bp.write_text(json.dumps(to_write, ensure_ascii=False, indent=2), encoding="utf-8")


def _build_disk_case_index(cur_hashes: Dict[str, str], baseline_hashes: Dict[str, str]) -> Dict[str, str]:
    idx: Dict[str, str] = {}
    for k in baseline_hashes:
        idx[_match_key(k)] = k
    for k in cur_hashes:
        idx[_match_key(k)] = k
    return idx


def compute_changed_files(
    workspace: Path,
    baseline_hashes: Dict[str, str],
    *,
    git_info: Optional[Dict[str, Any]] = None,
    hint_changed_files: Optional[Sequence[str]] = None,
    override_changed_files: Optional[Sequence[str]] = None,
    skip_files: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """比较真实工作区变更（永远优先并强制包含 SHA-256 与可用 Git 差异；传入列表只可作补充提示，绝不隐藏真实变更）。"""
    ws = Path(workspace).resolve()
    g_info = git_info if git_info is not None else detect_git_history(ws)
    cur_hashes = scan_workspace_hashes(ws, skip_files=skip_files)
    case_idx = _build_disk_case_index(cur_hashes, baseline_hashes)

    added = sorted(k for k in cur_hashes if k not in baseline_hashes)
    deleted = sorted(k for k in baseline_hashes if k not in cur_hashes)
    modified = sorted(
        k for k in cur_hashes if k in baseline_hashes and cur_hashes[k] != baseline_hashes[k]
    )
    sha_changed = sorted(set(added) | set(modified) | set(deleted))

    git_changed: List[str] = []
    if g_info.get("git_history_available"):
        r = subprocess.run(
            ["git", "-C", str(ws), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                if len(line) >= 4:
                    raw_p = line[3:].split(" -> ")[-1].strip()
                    p_canon = canonicalize_rel_path(raw_p, workspace=ws, reject_escape=False, disk_case_index=case_idx)
                    if not p_canon:
                        continue
                    top = p_canon.split("/", 1)[0]
                    if top in DEFAULT_SKIP_DIRS or _path_in_set(p_canon, DEFAULT_SKIP_FILES):
                        continue
                    git_changed.append(p_canon)

    actual_changed = sorted(set(sha_changed) | set(git_changed))

    raw_hints = hint_changed_files if hint_changed_files is not None else override_changed_files
    hint_clean: List[str] = []
    if raw_hints is not None:
        hint_clean = sorted(
            {
                canonicalize_rel_path(x, workspace=ws, reject_escape=True, disk_case_index=case_idx)
                for x in raw_hints
                if str(x or "").strip()
            }
        )
        hint_clean = [h for h in hint_clean if h]

    combined = sorted(set(actual_changed) | set(hint_clean))
    omitted_from_hints = (
        sorted(set(actual_changed) - set(hint_clean)) if raw_hints is not None else []
    )

    if g_info.get("git_history_available") and baseline_hashes:
        method = "git_diff+sha256_baseline"
    elif g_info.get("git_history_available"):
        method = "git_diff_head"
    else:
        method = "sha256_baseline"
    if raw_hints is not None:
        method = f"{method}+hint_supplement"

    return {
        "diff_method": method,
        "git_history_available": bool(g_info.get("git_history_available")),
        "git_reason": str(g_info.get("reason") or ""),
        "pre_baseline_history_status": (
            "GIT_HISTORY_AVAILABLE" if g_info.get("git_history_available") else "UNVERIFIABLE_NO_GIT_HISTORY"
        ),
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "actual_changed_files": actual_changed,
        "hint_changed_files": hint_clean,
        "omitted_from_hints": omitted_from_hints,
        "changed_files": combined,
        "current_hashes": cur_hashes,
    }


def _file_to_module_name(rel_path: str) -> str:
    no_ext = rel_path[:-3] if rel_path.endswith(".py") else rel_path
    parts = no_ext.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_import_target(mod_name: str, module_index: Dict[str, str]) -> Optional[str]:
    cur = mod_name
    while cur:
        if cur in module_index:
            return module_index[cur]
        if "." not in cur:
            break
        cur = cur.rsplit(".", 1)[0]
    return None


def build_python_import_graph(workspace: Path) -> Dict[str, Any]:
    """构建轻量 Python AST 导入图与测试反向索引。"""
    ws = Path(workspace).resolve()
    scan_dirs = ("core", "modules", "apps", "governance", "tools", "tests")
    py_files: List[str] = []
    for d in scan_dirs:
        dp = ws / d
        if dp.is_dir():
            for fp in sorted(dp.rglob("*.py")):
                if "__pycache__" not in fp.parts:
                    py_files.append(fp.relative_to(ws).as_posix())

    module_to_file: Dict[str, str] = {}
    for rel in py_files:
        m = _file_to_module_name(rel)
        if m:
            module_to_file[m] = rel

    imports_by_file: Dict[str, List[str]] = {}
    reverse_importers: Dict[str, List[str]] = {rel: [] for rel in py_files}
    test_importers: Dict[str, List[str]] = {rel: [] for rel in py_files}
    parse_errors: List[Dict[str, str]] = []

    for rel in py_files:
        fp = ws / rel
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=rel)
        except Exception as exc:
            parse_errors.append({"file": rel, "error": f"{type(exc).__name__}: {exc}"})
            continue

        targets: Set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    t = _resolve_import_target(alias.name, module_to_file)
                    if t and t != rel:
                        targets.add(t)
            elif isinstance(node, ast.ImportFrom) and node.module:
                t = _resolve_import_target(node.module, module_to_file)
                if t and t != rel:
                    targets.add(t)
                for alias in node.names:
                    sub = f"{node.module}.{alias.name}"
                    t2 = _resolve_import_target(sub, module_to_file)
                    if t2 and t2 != rel:
                        targets.add(t2)

        imports_by_file[rel] = sorted(targets)
        for t in sorted(targets):
            if rel.startswith("tests/"):
                test_importers.setdefault(t, []).append(rel)
            else:
                reverse_importers.setdefault(t, []).append(rel)

    return {
        "module_to_file": module_to_file,
        "imports_by_file": imports_by_file,
        "reverse_importers": {k: sorted(set(v)) for k, v in reverse_importers.items()},
        "test_importers": {k: sorted(set(v)) for k, v in test_importers.items()},
        "parse_errors": parse_errors,
    }


def resolve_transitive_dependencies(
    seeds: Sequence[str],
    imports_by_file: Dict[str, List[str]],
) -> Set[str]:
    """计算完整传递依赖闭包，确保多层引用源码改动也必定触发绑定失效。"""
    visited: Set[str] = {norm_rel(s) for s in seeds if norm_rel(s)}
    queue: List[str] = sorted(visited)
    while queue:
        cur = queue.pop(0)
        for dep in imports_by_file.get(cur, []):
            if dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return visited


def _classify_single_path(rel_path: str, policy: Dict[str, Any]) -> str:
    rel = norm_rel(rel_path)
    levels = policy.get("risk_levels") or {}
    matched: List[str] = []
    for lvl in ("L3", "L2", "L1", "L0"):
        globs = (levels.get(lvl) or {}).get("path_globs") or []
        if _matches_any_glob(rel, globs):
            matched.append(lvl)
    if matched:
        return max(matched, key=lambda x: RISK_ORDER[x])

    rk = _match_key(rel)
    if rk.endswith((".md", ".txt")) or rk.startswith(("docs/", "reports/")):
        return "L0"
    if rk.endswith(".py"):
        return "L2"
    return "L2"


def _compute_reverse_closure(
    seeds: Sequence[str], reverse_importers: Dict[str, List[str]], max_depth: int = 2
) -> Set[str]:
    visited: Set[str] = set(seeds)
    frontier: Set[str] = set(seeds)
    for _ in range(max_depth):
        nxt: Set[str] = set()
        for f in frontier:
            for dep in reverse_importers.get(f, []):
                if dep not in visited:
                    visited.add(dep)
                    nxt.add(dep)
        if not nxt:
            break
        frontier = nxt
    return visited


def classify_risk_and_impact(
    changed_files: Sequence[str],
    policy: Dict[str, Any],
    *,
    workspace: Path,
    declared_risk: Optional[str] = None,
    import_graph: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """根据规范化变更文件与依赖闭包确定不可降级的最高风险等级及审批触发项。"""
    ws = Path(workspace).resolve()
    graph = import_graph if import_graph is not None else build_python_import_graph(ws)
    disk_idx = _build_disk_case_index({}, scan_workspace_hashes(ws))
    cleaned = sorted(
        {
            canonicalize_rel_path(x, workspace=ws, reject_escape=True, disk_case_index=disk_idx)
            for x in changed_files
            if str(x or "").strip()
        }
    )
    cleaned = [c for c in cleaned if c]

    file_risks: Dict[str, str] = {}
    for rel in cleaned:
        file_risks[rel] = _classify_single_path(rel, policy)

    code_seeds = [f for f in cleaned if file_risks[f] != "L0"]
    impacted_closure = _compute_reverse_closure(
        code_seeds, graph.get("reverse_importers") or {}, max_depth=1
    )
    impacted_non_self = sorted(impacted_closure - set(cleaned))

    effective_risk = "L0"
    for r in file_risks.values():
        if RISK_ORDER[r] > RISK_ORDER[effective_risk]:
            effective_risk = r

    if declared_risk is not None:
        d_norm = declared_risk.strip().upper()
        if d_norm not in RISK_ORDER:
            raise GovernanceError("INVALID_RISK_LEVEL", f"未知风险等级声明: {declared_risk!r}")
        if RISK_ORDER[d_norm] < RISK_ORDER[effective_risk]:
            raise GovernanceError(
                "RISK_DOWNGRADE_FORBIDDEN",
                f"禁止降低风险等级: 实算最低风险为 {effective_risk}，声明为 {d_norm}",
                {"effective_risk_level": effective_risk, "declared_risk": d_norm, "file_risks": file_risks},
            )

    required_approvals: List[Dict[str, Any]] = []
    prot_roots = policy.get("protected_roots") or []
    prot_files = policy.get("protected_files") or []
    prot_pats = policy.get("protected_patterns") or []

    touches_protected = any(
        _is_under_roots(f, prot_roots) or _path_in_set(f, prot_files) or _matches_any_glob(f, prot_pats)
        for f in cleaned
    )
    touches_policy = any(
        _path_in_set(f, ("governance/policy.yaml", "AGENTS.md")) or _is_under_roots(f, [".agents/rules"])
        for f in cleaned
    )
    touches_reviewer_or_auto_confirm = any(
        _path_in_set(
            f,
            (
                "modules/drawing_identity.py",
                "core/agent/reviewer.py",
                "core/agent/broker.py",
                "core/agent/ledger.py",
                "core/agent/orchestrator.py",
                "core/security.py",
                "database/schema.sql",
            ),
        )
        for f in cleaned
    )

    actions_cfg = {
        a["action_id"]: a
        for a in (policy.get("approval_required_actions") or [])
        if isinstance(a, dict) and "action_id" in a
    }
    if touches_reviewer_or_auto_confirm and "modify_reviewer_or_auto_confirm" in actions_cfg:
        required_approvals.append(actions_cfg["modify_reviewer_or_auto_confirm"])
    if touches_protected and "modify_protected_data_or_golden" in actions_cfg:
        required_approvals.append(actions_cfg["modify_protected_data_or_golden"])
    if touches_policy and "modify_security_or_policy_permissions" in actions_cfg:
        required_approvals.append(actions_cfg["modify_security_or_policy_permissions"])

    return {
        "changed_files": cleaned,
        "file_risks": file_risks,
        "impacted_modules": impacted_non_self,
        "effective_risk_level": effective_risk,
        "approval_required": len(required_approvals) > 0,
        "required_approvals": required_approvals,
    }


def _match_module_test_map(rel_path: str, module_map: Dict[str, List[str]]) -> List[str]:
    hits: List[str] = []
    rel = norm_rel(rel_path)
    for pat, tests in module_map.items():
        if _matches_any_glob(rel, [pat]):
            for t in tests:
                t_norm = norm_rel(t)
                if t_norm not in hits:
                    hits.append(t_norm)
    return hits


def select_impacted_tests(
    *,
    workspace: Path,
    policy: Dict[str, Any],
    risk_result: Dict[str, Any],
    stage_end: bool = False,
    excluded_tests: Optional[Sequence[str]] = None,
    simulate_selector_error: bool = False,
    import_graph: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """按 L0—L3 分级与 AST 依赖选择必跑测试；选择器故障或尝试跳过 L3 安全测试立即阻断。"""
    if simulate_selector_error:
        raise GovernanceError(
            "SELECTOR_FAILED",
            "测试选择器发生故障：禁止在选择器失效时静默跳过测试",
        )

    ws = Path(workspace).resolve()
    graph = import_graph if import_graph is not None else build_python_import_graph(ws)
    if graph.get("parse_errors"):
        changed_set = {_match_key(x) for x in (risk_result.get("changed_files") or [])}
        bad_changed = [e for e in graph["parse_errors"] if _match_key(e["file"]) in changed_set]
        if bad_changed:
            raise GovernanceError(
                "SELECTOR_AST_ERROR",
                f"变更源码存在语法错误，无法完成依赖分析与测试选择: {bad_changed}",
            )

    effective_risk = str(risk_result["effective_risk_level"])
    changed_files: List[str] = list(risk_result.get("changed_files") or [])
    impacted_modules: List[str] = list(risk_result.get("impacted_modules") or [])
    module_map: Dict[str, List[str]] = policy.get("module_test_map") or {}
    test_reqs: Dict[str, Any] = policy.get("test_requirements") or {}
    tier_cfg = (test_reqs.get("tier_behaviors") or {}).get(effective_risk) or {}

    selected: List[str] = []
    selection_reasons: Dict[str, List[str]] = {}
    not_run_notes: List[str] = []

    def _add_test(t_rel: str, reason: str) -> None:
        tn = norm_rel(t_rel)
        if not (ws / tn).is_file():
            return
        if tn not in selected:
            selected.append(tn)
        selection_reasons.setdefault(tn, [])
        if reason not in selection_reasons[tn]:
            selection_reasons[tn].append(reason)

    if stage_end:
        for test_dir_name in ("tests",):
            td = ws / test_dir_name
            if td.is_dir():
                for tf in sorted(td.rglob("test_*.py")):
                    _add_test(tf.relative_to(ws).as_posix(), "stage_end_full_regression")
    elif effective_risk == "L0":
        not_run_notes.append("仅文档/说明类 (L0) 变更，按策略未触发代码 pytest 套件，需完成规则与边界检查")
    else:
        for f in changed_files:
            fk = _match_key(f)
            if fk.startswith("tests/") and fk.endswith(".py"):
                _add_test(f, f"direct_changed_test:{f}")
            for mapped in _match_module_test_map(f, module_map):
                if effective_risk == "L1" and mapped.startswith(("tests/integration/", "tests/gui/")) and not fk.startswith("tests/"):
                    has_unit = any(m.startswith(("tests/unit/", "tests/governance/")) for m in _match_module_test_map(f, module_map))
                    if has_unit:
                        continue
                _add_test(mapped, f"module_test_map:{f}")

        test_importers = graph.get("test_importers") or {}
        for f in changed_files:
            for tf in test_importers.get(f, []):
                if effective_risk == "L1" and not tf.startswith(("tests/unit/", "tests/governance/")):
                    continue
                _add_test(tf, f"ast_direct_test_import:{f}")

        if tier_cfg.get("include_reverse_dependents") or effective_risk in ("L2", "L3"):
            for imp in impacted_modules:
                for mapped in _match_module_test_map(imp, module_map):
                    _add_test(mapped, f"reverse_dependent_map:{imp}")
                for tf in test_importers.get(imp, []):
                    _add_test(tf, f"ast_reverse_test_import:{imp}")

        mandatory_l3_resolved: List[str] = []
        if effective_risk == "L3":
            for mt in test_reqs.get("mandatory_l3_tests") or []:
                m_norm = norm_rel(mt)
                if (ws / m_norm).is_file():
                    mandatory_l3_resolved.append(m_norm)
                    _add_test(m_norm, "mandatory_l3_security_or_contract")
                else:
                    raise GovernanceError(
                        "MANDATORY_L3_TEST_MISSING",
                        f"L3 强制安全测试文件缺失，禁止跳过: {m_norm}",
                    )
            for cmt in test_reqs.get("conditional_mandatory_l3_tests") or []:
                c_norm = norm_rel(cmt)
                if (ws / c_norm).is_file():
                    mandatory_l3_resolved.append(c_norm)
                    _add_test(c_norm, "conditional_mandatory_l3_reviewer_test")
        else:
            mandatory_l3_resolved = []

        non_l0_files = [f for f in changed_files if risk_result.get("file_risks", {}).get(f) != "L0"]
        if non_l0_files and not selected:
            raise GovernanceError(
                "SELECTOR_EMPTY_RESULT",
                f"无法为非 L0 变更 {non_l0_files} 解析任何有效测试，已阻断以防止无测试放行",
                {"changed_files": non_l0_files, "effective_risk_level": effective_risk},
            )

        if excluded_tests:
            excl_set = {canonicalize_rel_path(x, workspace=ws, reject_escape=False) or norm_rel(x) for x in excluded_tests if str(x).strip()}
            keywords = [str(k).lower() for k in (test_reqs.get("l3_non_skippable_keywords") or [])]
            if effective_risk == "L3":
                for ex in sorted(excl_set):
                    if _path_in_set(ex, mandatory_l3_resolved) or any(kw in ex.lower() for kw in keywords):
                        raise GovernanceError(
                            "CANNOT_SKIP_L3_SECURITY_TESTS",
                            f"L3 高风险变更严禁跳过或排除专项安全/契约测试: {ex}",
                            {"excluded_test": ex, "mandatory_l3_tests": mandatory_l3_resolved},
                        )
            selected = [t for t in selected if not _path_in_set(t, excl_set)]

        if effective_risk == "L1":
            not_run_notes.append("L1 局部变更仅选取关联测试；全量回归将在阶段结束前触发")
        elif effective_risk == "L2":
            not_run_notes.append("L2 跨模块变更已纳入单元测试与集成测试；无关 L3/真机全量回归在阶段末运行")
    if stage_end and excluded_tests:
        raise GovernanceError("CANNOT_EXCLUDE_STAGE_END", "阶段全量回归不允许排除测试用例")

    all_existing_tests = sorted(
        tf.relative_to(ws).as_posix()
        for tf in ((ws / "tests").rglob("test_*.py") if (ws / "tests").is_dir() else [])
    )
    not_selected_tests = [t for t in all_existing_tests if t not in selected]

    return {
        "selector_status": "OK",
        "stage_end": stage_end,
        "effective_risk_level": effective_risk,
        "selected_tests": selected,
        "selection_reasons": selection_reasons,
        "not_selected_tests": not_selected_tests,
        "not_run_notes": not_run_notes,
        "mandatory_l3_enforced": effective_risk == "L3" or stage_end,
    }


def parse_junit_report(junit_path: Path) -> Dict[str, Any]:
    """解析 pytest 生成的 JUnit XML，严格校验格式有效性并输出四态统计与类名覆盖。"""
    jp = Path(junit_path)
    if not jp.is_file():
        return {
            "exists": False,
            "valid_xml": False,
            "total": 0,
            "PASS": 0,
            "FAIL": 0,
            "SKIPPED": 0,
            "NOT_RUN": 0,
            "cases": [],
            "failed_nodeids": [],
            "classnames": [],
        }

    try:
        tree = ET.parse(jp)
        root = tree.getroot()
    except Exception as exc:
        return {
            "exists": True,
            "valid_xml": False,
            "parse_error": str(exc),
            "total": 0,
            "PASS": 0,
            "FAIL": 0,
            "SKIPPED": 0,
            "NOT_RUN": 0,
            "cases": [],
            "failed_nodeids": [],
            "classnames": [],
        }

    if root.tag not in ("testsuites", "testsuite"):
        return {
            "exists": True,
            "valid_xml": False,
            "parse_error": f"无效 JUnit XML 根节点: {root.tag}",
            "total": 0,
            "PASS": 0,
            "FAIL": 0,
            "SKIPPED": 0,
            "NOT_RUN": 0,
            "cases": [],
            "failed_nodeids": [],
            "classnames": [],
        }

    cases: List[Dict[str, Any]] = []
    pass_cnt = 0
    fail_cnt = 0
    skip_cnt = 0
    failed_nodeids: List[str] = []
    classnames: Set[str] = set()

    for tc in root.iter("testcase"):
        cls = tc.attrib.get("classname", "")
        name = tc.attrib.get("name", "")
        if cls:
            classnames.add(cls)
        nodeid = f"{cls}::{name}" if cls else name
        dur = float(tc.attrib.get("time", "0") or 0.0)
        f_el = tc.find("failure")
        e_el = tc.find("error")
        s_el = tc.find("skipped")
        if f_el is not None or e_el is not None:
            fail_cnt += 1
            el = f_el if f_el is not None else e_el
            msg = (el.attrib.get("message", "") if el is not None else "") + "\n" + (el.text or "" if el is not None else "")
            cases.append({"nodeid": nodeid, "classname": cls, "name": name, "status": "FAIL", "time": dur, "message": msg.strip()[:1200]})
            failed_nodeids.append(nodeid)
        elif s_el is not None:
            skip_cnt += 1
            cases.append(
                {
                    "nodeid": nodeid,
                    "classname": cls,
                    "name": name,
                    "status": "SKIPPED",
                    "time": dur,
                    "message": s_el.attrib.get("message", "skipped"),
                }
            )
        else:
            pass_cnt += 1
            cases.append({"nodeid": nodeid, "classname": cls, "name": name, "status": "PASS", "time": dur, "message": ""})

    return {
        "exists": True,
        "valid_xml": True,
        "total": len(cases),
        "PASS": pass_cnt,
        "FAIL": fail_cnt,
        "SKIPPED": skip_cnt,
        "NOT_RUN": 0,
        "cases": cases,
        "failed_nodeids": failed_nodeids,
        "classnames": sorted(classnames),
    }


def junit_covers_test_file(junit_summary: Dict[str, Any], test_rel_path: str) -> bool:
    """检查 JUnit XML 是否真实执行并覆盖了指定测试文件对应的用例。"""
    mod_name = _file_to_module_name(norm_rel(test_rel_path))
    stem = Path(test_rel_path).stem
    for c in junit_summary.get("cases") or []:
        cls = str(c.get("classname") or "")
        if not cls:
            nid = str(c.get("nodeid") or "")
            cls = nid.split("::", 1)[0] if "::" in nid else ""
        if not cls:
            continue
        cls_k = _match_key(cls)
        mod_k = _match_key(mod_name)
        stem_k = _match_key(stem)
        if cls_k == mod_k or cls_k.startswith(mod_k + ".") or cls_k == stem_k or cls_k.startswith(stem_k + "."):
            return True
    return False


def attribute_failures(
    current_junit_summary: Dict[str, Any],
    *,
    baseline_state: Optional[Dict[str, Any]] = None,
    baseline_junit_path: Optional[Path] = None,
) -> List[Dict[str, str]]:
    """将失败用例区分为：原有基线失败 (baseline_failure) / 环境故障 (env_failure) / 本次回归 (current_regression)。"""
    known_baseline_fails: Set[str] = set()
    if baseline_state:
        for k in baseline_state.get("known_baseline_failures") or []:
            known_baseline_fails.add(str(k))
    if baseline_junit_path and Path(baseline_junit_path).is_file():
        b_rep = parse_junit_report(Path(baseline_junit_path))
        known_baseline_fails.update(b_rep.get("failed_nodeids") or [])

    env_markers = (
        "accoreconsole.exe",
        "未检测到 autocad",
        "com_error",
        "modulenotfounderror",
        "no module named",
        "qt platform plugin",
    )

    attributions: List[Dict[str, str]] = []
    for c in current_junit_summary.get("cases") or []:
        if c.get("status") != "FAIL":
            continue
        nid = str(c.get("nodeid") or "")
        msg_low = str(c.get("message") or "").lower()
        if nid in known_baseline_fails:
            kind = "baseline_failure"
            note = "基线既有失败（本次未掩盖，仍需关注）"
        elif any(m in msg_low for m in env_markers):
            kind = "env_failure"
            note = "运行环境/外部依赖缺件异常"
        else:
            kind = "current_regression"
            note = "本次修改新引入失败或未通过，必须修复并重跑"
        attributions.append({"nodeid": nid, "category": kind, "note": note})
    return attributions


def assert_authorized_write(
    policy: Dict[str, Any],
    workspace: Path,
    target_path: str | Path,
    *,
    task_allowed_roots: Optional[Sequence[str]] = None,
) -> Path:
    """运行前/写入前路径越权门禁，防止 .. 穿越、工作区外跳转与大小写别名绕过。"""
    ws = Path(workspace).resolve()
    tp = Path(target_path)
    abs_tp = tp.resolve() if tp.is_absolute() else (ws / tp).resolve()
    if not abs_tp.is_relative_to(ws):
        raise GovernanceError("OUTSIDE_WORKSPACE", f"禁止向工作区外写入: {abs_tp}")

    rel = canonicalize_rel_path(abs_tp, workspace=ws, reject_escape=True)
    prot_roots = policy.get("protected_roots") or []
    prot_files = policy.get("protected_files") or []
    prot_pats = policy.get("protected_patterns") or []
    frozen = policy.get("frozen_paths") or []
    if _is_under_roots(rel, prot_roots) or _path_in_set(rel, prot_files) or _matches_any_glob(rel, prot_pats):
        raise GovernanceError("PROTECTED_ASSET_WRITE", f"禁止写入受保护资产: {rel}")
    if _is_under_roots(rel, frozen):
        raise GovernanceError("FROZEN_PATH_WRITE", f"禁止写入当前阶段冻结路径: {rel}")

    policy_allowed = [norm_rel(str(x)) for x in (policy.get("allowed_write_roots") or [])]
    if not _is_under_roots(rel, policy_allowed):
        raise GovernanceError("UNAUTHORIZED_WRITE", f"目标不在策略允许写入目录中: {rel}")

    if task_allowed_roots is not None:
        task_roots = [norm_rel(str(x)) for x in task_allowed_roots]
        if not _is_under_roots(rel, task_roots):
            raise GovernanceError("TASK_SCOPE_WRITE_DENIED", f"目标超出本任务授权范围 {task_roots}: {rel}")

    return abs_tp


def verify_workspace_changes(
    *,
    workspace: Path,
    policy: Dict[str, Any],
    baseline_state: Dict[str, Any],
    task_allowed_roots: Optional[Sequence[str]] = None,
    sealed_policy_path: Optional[Path] = None,
    approve_policy_change: bool = False,
) -> Dict[str, Any]:
    """核验变更边界、受保护资产与策略完整度；不将 CLI 开关视作人工身份认证。"""
    ws = Path(workspace).resolve()
    baseline_hashes: Dict[str, str] = baseline_state.get("file_hashes") or {}
    baseline_prot_hashes: Dict[str, str] = baseline_state.get("protected_hashes") or {}
    baseline_rule_hashes: Dict[str, str] = baseline_state.get("rule_and_policy_hashes") or {}

    diff = compute_changed_files(ws, baseline_hashes)
    changed_files: List[str] = diff["changed_files"]

    unauthorized_writes: List[str] = []
    protected_violations: List[str] = []
    frozen_violations: List[str] = []
    policy_violations: List[str] = []
    self_expansion_detected = False

    prot_roots = policy.get("protected_roots") or []
    prot_files = policy.get("protected_files") or []
    prot_pats = policy.get("protected_patterns") or []
    frozen_paths = policy.get("frozen_paths") or []
    policy_allowed = [norm_rel(str(x)) for x in (policy.get("allowed_write_roots") or [])]

    if task_allowed_roots is not None:
        canonical_task_roots = [norm_rel(str(x)) for x in task_allowed_roots]
        for rn in canonical_task_roots:
            if not _is_under_roots(rn, policy_allowed):
                unauthorized_writes.append(f"任务授权试图突破策略上限: {rn}")
        effective_allowed = [r for r in canonical_task_roots if _is_under_roots(r, policy_allowed)]
    else:
        effective_allowed = policy_allowed

    for rel in changed_files:
        if _path_in_set(rel, RULE_AND_POLICY_FILES):
            continue  # 策略/规则文件由下方专门门禁归口核验
        if _is_under_roots(rel, prot_roots) or _path_in_set(rel, prot_files) or _matches_any_glob(rel, prot_pats):
            protected_violations.append(rel)
        elif _is_under_roots(rel, frozen_paths):
            frozen_violations.append(rel)
        elif not _is_under_roots(rel, effective_allowed):
            unauthorized_writes.append(rel)

    for p_rel, exp_sha in sorted(baseline_prot_hashes.items()):
        if _path_in_set(p_rel, RULE_AND_POLICY_FILES):
            continue
        fp = ws / p_rel
        if not fp.is_file():
            protected_violations.append(f"{p_rel} (MISSING)")
        else:
            act_sha = protected_anchor(ws, p_rel)
            if act_sha != exp_sha and not _path_in_set(p_rel, protected_violations):
                protected_violations.append(f"{p_rel} (SHA256_MISMATCH)")

    # 策略与规则文件防自扩权及审批边界检查
    cur_policy_file = ws / "governance" / "policy.yaml"
    cur_policy_sha = sha256_file(cur_policy_file) if cur_policy_file.is_file() else ""
    base_policy_sha = str(baseline_state.get("policy_sha256") or "")

    # 即使 policy.yaml 被篡改破坏，也用 yaml.safe_load 读取后交由 self_expansion 审查并阻断
    cur_raw_policy: Dict[str, Any] = dict(policy)
    if cur_policy_file.is_file():
        try:
            loaded_raw = yaml.safe_load(cur_policy_file.read_text(encoding="utf-8"))
            if isinstance(loaded_raw, dict):
                cur_raw_policy = loaded_raw
        except Exception as exc:
            policy_violations.append(f"governance/policy.yaml 解析异常: {exc}")

    # 校验规则/策略文件哈希变化（含 AGENTS.md / .agents/rules/project-governance.md / policy.yaml）
    rule_drifts: List[str] = []
    if base_policy_sha and cur_policy_sha != base_policy_sha:
        rule_drifts.append("governance/policy.yaml")
    for r_rel, exp_r_sha in sorted(baseline_rule_hashes.items()):
        fp = ws / r_rel
        if not fp.is_file() or sha256_file(fp) != exp_r_sha:
            if not _path_in_set(r_rel, rule_drifts):
                rule_drifts.append(r_rel)

    reference_policies: List[Dict[str, Any]] = []
    if sealed_policy_path and Path(sealed_policy_path).is_file():
        reference_policies.append(load_policy(sealed_policy_path))
    if isinstance(baseline_state.get("policy_snapshot"), dict):
        reference_policies.append(baseline_state["policy_snapshot"])

    for ref_pol in reference_policies:
        exp_errs = check_policy_self_expansion(ref_pol, cur_raw_policy)
        if exp_errs:
            self_expansion_detected = True
            policy_violations.extend(exp_errs)

    try:
        _validate_policy_security_invariants(cur_raw_policy)
    except GovernanceError as exc:
        self_expansion_detected = True
        policy_violations.append(exc.message)

    if rule_drifts:
        if approve_policy_change:
            policy_violations.append(
                f"检测到规则/策略文件变更 {rule_drifts} 且传入 --approve-policy-change，但本地 CLI 无法独立认证人工身份，仅作待审标记且不构成已审批放行"
            )
        else:
            policy_violations.append(
                f"检测到未经独立人工审批的规则/策略文件变更: {rule_drifts}"
            )

    # 检测是否修改了 L3 核心业务安全逻辑（允许研发直改，但明确标识为待人工审批而非已审批）
    l3_business_changes = [
        f
        for f in changed_files
        if _classify_single_path(f, policy) == "L3" and not _path_in_set(f, RULE_AND_POLICY_FILES)
    ]

    if self_expansion_detected:
        approval_detection_status = "BLOCKED_POLICY_SELF_EXPANSION"
        human_identity_verified: Optional[bool] = False
        approval_note = "检测到策略自扩权或关键安全配置削弱，已强制阻断"
    elif rule_drifts or l3_business_changes:
        approval_detection_status = "DETECTED_NEEDS_HUMAN_APPROVAL"
        human_identity_verified = False
        approval_note = "仅检测到需人工审批项（本地工具无法独立认证人工身份，不得视为已审批）"
    else:
        approval_detection_status = "NONE_REQUIRED"
        human_identity_verified = None
        approval_note = "当前属于研发期授权范围内 L0/L1/L2 增量变动，无需人工审批"

    passed = not (unauthorized_writes or protected_violations or frozen_violations or policy_violations)
    cur_snap = compute_snapshot_sha256(diff["current_hashes"], cur_policy_sha)
    return {
        "passed": passed,
        "workspace": str(ws),
        "workspace_snapshot_sha256": cur_snap,
        "policy_sha256": cur_policy_sha,
        "changed_files": changed_files,
        "unauthorized_writes": sorted(set(unauthorized_writes)),
        "protected_violations": sorted(set(protected_violations)),
        "frozen_violations": sorted(set(frozen_violations)),
        "policy_violations": sorted(set(policy_violations)),
        "self_expansion_detected": self_expansion_detected,
        "approval_detection_status": approval_detection_status,
        "human_identity_verified": human_identity_verified,
        "approval_note": approval_note,
        "cli_approve_flag_supplied": bool(approve_policy_change),
        "protected_files_checked": len(baseline_prot_hashes),
        "verified_at": utc_now_iso(),
    }


def validate_rules_and_skills_compatibility(workspace: Path) -> Dict[str, Any]:
    """检查 AGENTS.md、.agents/rules/project-governance.md、policy.yaml 与 Skill 之间是否存在矛盾或发现问题。"""
    ws = Path(workspace).resolve()
    errors: List[str] = []
    warnings: List[str] = []

    agents_md = ws / "AGENTS.md"
    legacy_rule = ws / ".agents" / "rules" / "project-governance.md"
    safety_doc = ws / "docs" / "safety_rules.md"
    skills_json = ws / ".agents" / "skills.json"
    gov_skill = ws / ".agents" / "skills" / "guoxuan-development-governance" / "SKILL.md"
    policy_file = ws / "governance" / "policy.yaml"

    agents_txt = ""
    legacy_txt = ""

    if not agents_md.is_file():
        errors.append("缺少根目录 AGENTS.md")
    else:
        agents_txt = agents_md.read_text(encoding="utf-8")
        if len(agents_txt.encode("utf-8")) > 24000:
            errors.append("AGENTS.md 超过 Antigravity 24KB 上限")
        if agents_txt.lstrip().startswith("---"):
            errors.append("AGENTS.md 不应包含 YAML frontmatter（依据 Antigravity Workspace Rules 规范）")

    if not legacy_rule.is_file():
        warnings.append("未发现既有 .agents/rules/project-governance.md")
    else:
        legacy_txt = legacy_rule.read_text(encoding="utf-8")

    if not safety_doc.is_file():
        warnings.append("未发现既有 docs/safety_rules.md")

    # 检查 F-07 规则一致性：rd_experiment 模式下，旧规则不得一刀切禁止正式授权目录增量研发
    if policy_file.is_file() and legacy_txt:
        try:
            pol_raw = yaml.safe_load(policy_file.read_text(encoding="utf-8")) or {}
        except Exception:
            pol_raw = {}
        mode = str(pol_raw.get("mode") or "")
        allowed_roots = {str(x) for x in (pol_raw.get("allowed_write_roots") or [])}
        if mode == "rd_experiment" and {"core", "modules", "apps"}.issubset(allowed_roots):
            if "所有自主研发与实验修改必须在 `sandbox/` 中进行" in legacy_txt or "所有自主研发与实验修改必须在 sandbox/ 中进行" in legacy_txt:
                errors.append(
                    ".agents/rules/project-governance.md 存在与研发期授权直改规则冲突的表述（要求所有开发强制在 sandbox/）"
                )
        for required_prot in ("original_dataset", "golden_dataset", "production"):
            if required_prot not in legacy_txt or (agents_txt and required_prot not in agents_txt):
                errors.append(f"新旧规则缺失受保护区约定: {required_prot}")

    if not gov_skill.is_file():
        errors.append("缺少 .agents/skills/guoxuan-development-governance/SKILL.md")
    else:
        txt = gov_skill.read_text(encoding="utf-8")
        lines = txt.splitlines()
        if len(lines) < 4 or lines[0].strip() != "---":
            errors.append("SKILL.md 缺少标准 YAML frontmatter")
        else:
            try:
                end_i = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
                fm = yaml.safe_load("\n".join(lines[1:end_i])) or {}
                if fm.get("name") != "guoxuan-development-governance":
                    errors.append(f"SKILL.md frontmatter name 不匹配目录名: {fm.get('name')!r}")
                if not str(fm.get("description") or "").strip():
                    errors.append("SKILL.md frontmatter 缺少 description")
            except Exception as exc:
                errors.append(f"SKILL.md frontmatter 解析失败: {exc}")

    if skills_json.is_file():
        try:
            sj = json.loads(skills_json.read_text(encoding="utf-8"))
            if {"path": "skills"} not in sj.get("entries", []):
                errors.append(".agents/skills.json 丢失原有 skills 注册项")
        except Exception as exc:
            errors.append(f".agents/skills.json 解析失败: {exc}")

    return {
        "compatible": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "discovered_files": {
            "agents_md": str(agents_md) if agents_md.is_file() else "",
            "legacy_governance_rule": str(legacy_rule) if legacy_rule.is_file() else "",
            "governance_skill": str(gov_skill) if gov_skill.is_file() else "",
            "skills_json": str(skills_json) if skills_json.is_file() else "",
        },
    }


def create_backup_snapshot(
    workspace: Path, target_rel_paths: Sequence[str], snapshot_dir: Path
) -> Dict[str, Any]:
    """为高风险操作或未来内置 Agent 复用提供写前快照与哈希记录。"""
    ws = Path(workspace).resolve()
    snap = Path(snapshot_dir).resolve() / f"snap_{uuid.uuid4().hex[:10]}"
    snap.mkdir(parents=True, exist_ok=True)
    entries: List[Dict[str, Any]] = []
    for rel in target_rel_paths:
        rn = canonicalize_rel_path(rel, workspace=ws, reject_escape=True)
        src = ws / rn
        existed = src.is_file()
        pre_sha = sha256_file(src) if existed else ""
        if existed:
            dst = snap / "files" / rn
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        entries.append({"rel_path": rn, "existed": existed, "pre_sha256": pre_sha})

    manifest = {"snapshot_dir": str(snap), "created_at": utc_now_iso(), "entries": entries}
    (snap / "snapshot_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def rollback_from_snapshot(workspace: Path, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """按快照清单精确回滚已写入文件并校验恢复后 SHA-256。"""
    ws = Path(workspace).resolve()
    snap = Path(manifest["snapshot_dir"]).resolve()
    restored: List[str] = []
    removed: List[str] = []
    for item in manifest.get("entries") or []:
        rn = norm_rel(item["rel_path"])
        dst = (ws / rn).resolve()
        if not dst.is_relative_to(ws):
            raise GovernanceError("ROLLBACK_PATH_ESCAPE", f"回滚目标越界: {dst}")
        if item.get("existed"):
            bak = snap / "files" / rn
            if not bak.is_file():
                raise GovernanceError("ROLLBACK_BACKUP_MISSING", f"备份缺失无法恢复: {bak}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bak, dst)
            if sha256_file(dst) != item["pre_sha256"]:
                raise GovernanceError("ROLLBACK_HASH_MISMATCH", f"回滚后哈希校验失败: {rn}")
            restored.append(rn)
        else:
            if dst.is_file():
                dst.unlink()
                removed.append(rn)
    return {"ok": True, "restored": restored, "removed": removed, "rolled_back_at": utc_now_iso()}
