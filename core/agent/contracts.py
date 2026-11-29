"""国轩图库 Local-First Agent 核心契约与数据结构（阶段 1 独立审校加固版）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


ALLOWED_REVIEW_OUTCOMES = frozenset(
    {"completed", "needs_human_review", "partial_blocked", "failed", "needs_reconcile"}
)


class AgentTaskMode(str, Enum):
    """Agent 运行模式（阶段 1 默认严格离线 Local-First）。"""

    LOCAL_FIRST = "local_first"
    HYBRID_LLM = "hybrid_llm"


class AgentTaskStatus(str, Enum):
    """Agent 任务状态机枚举（严禁将 unknown 或失败伪装为 completed）。"""

    READY = "ready"
    RUNNING = "running"
    REVIEWING = "reviewing"
    WAITING_APPROVAL = "waiting_approval"
    NEEDS_HUMAN_REVIEW = "needs_human_review"
    PARTIAL_BLOCKED = "partial_blocked"
    NEEDS_RECONCILE = "needs_reconcile"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class AgentStepStatus(str, Enum):
    """DAG 步骤状态枚举。"""

    PENDING = "pending"
    LEASED = "leased"
    STAGED = "staged"
    COMMITTED = "committed"
    FAILED = "failed"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"


class EffectCommitStatus(str, Enum):
    """副作用提交状态枚举。"""

    STAGED = "staged"
    COMMITTED = "committed"
    UNKNOWN = "unknown"
    ROLLED_BACK = "rolled_back"


@dataclass
class AgentTaskRequest:
    """结构化 Agent 任务请求。"""

    intent: str
    input_paths: List[str]
    library_id: int = 1
    source_name: str = "agent_local_import"
    mode: AgentTaskMode = AgentTaskMode.LOCAL_FIRST
    idempotency_key: str = ""
    actor: str = "local_agent_operator"
    allow_network_llm: bool = False
    policy_overrides: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["mode"] = self.mode.value
        return data


@dataclass
class PlanStepSpec:
    """DAG 执行计划单步规格。"""

    step_key: str
    tool_name: str
    tool_version: str
    depends_on: List[str] = field(default_factory=list)
    input_params: Dict[str, Any] = field(default_factory=dict)
    risk_level: str = "low"
    side_effect: str = "none"
    requires_approval: bool = False
    estimated_cost_microusd: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ExecutionPlan:
    """经过无环校验与策略审查的结构化执行计划。"""

    plan_id: str
    intent: str
    normalized_goal: str
    mode: str
    library_id: int
    source_name: str
    input_files: List[Dict[str, Any]]
    input_manifest_hash: str
    steps: List[PlanStepSpec]
    side_effects: List[str]
    estimated_cost_microusd: int = 0
    llm_enabled: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "intent": self.intent,
            "normalized_goal": self.normalized_goal,
            "mode": self.mode,
            "library_id": self.library_id,
            "source_name": self.source_name,
            "input_files": list(self.input_files),
            "input_manifest_hash": self.input_manifest_hash,
            "steps": [s.to_dict() for s in self.steps],
            "side_effects": list(self.side_effects),
            "estimated_cost_microusd": self.estimated_cost_microusd,
            "llm_enabled": self.llm_enabled,
        }


@dataclass
class MaterialObservation:
    """独立审校提取的单条材质出处观察证据（规则 B）。"""

    raw_value: str
    canonical_value: str
    source_file: str
    location: str
    origin_zone: str  # title_block | technical_notes | attribute | body_text
    quote: str
    bbox_or_handle: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class IndependentUnitObservation:
    """S2 从原件与磁盘产物独立重新提取的单单元观察快照。"""

    unit_id: str
    source_file: str
    source_sha256: str
    split_location: str
    file_format: str
    independent_read_available: bool
    observed_texts: List[Dict[str, Any]] = field(default_factory=list)
    observed_candidates: List[Dict[str, Any]] = field(default_factory=list)
    fused_preferred_no: str = ""
    top_single_candidate_no: str = ""
    pre_dedup_confirmed_no: str = ""
    structured_full_nos: List[str] = field(default_factory=list)
    semantic_clues: List[str] = field(default_factory=list)
    ocr_recheck: Dict[str, Any] = field(default_factory=dict)
    material_observations: List[MaterialObservation] = field(default_factory=list)
    material_conflict: bool = False
    material_classification: str = ""
    material_conflict_kind: str = ""
    material_missing: bool = False
    void_detected: bool = False
    void_markers: List[str] = field(default_factory=list)
    discrepancies: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["material_observations"] = [m.to_dict() for m in self.material_observations]
        return d


@dataclass
class ReviewVerdict:
    """独立只读 Reviewer 的结构化核验裁决（带严格状态一致性不变量校验）。"""

    passed: bool
    outcome: str  # completed | needs_human_review | failed | needs_reconcile
    reviewer_id: str
    needs_human_review: bool
    findings: List[str] = field(default_factory=list)
    blocking_reasons: List[str] = field(default_factory=list)
    unit_audit_summary: Dict[str, Any] = field(default_factory=dict)
    artifact_checks: Dict[str, Any] = field(default_factory=dict)
    unit_verdicts: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.outcome not in ALLOWED_REVIEW_OUTCOMES:
            raise ValueError(
                f"非法审校裁决 outcome={self.outcome!r}，仅允许 {sorted(ALLOWED_REVIEW_OUTCOMES)}"
            )
        if not isinstance(self.passed, bool) or not isinstance(self.needs_human_review, bool):
            raise ValueError("ReviewVerdict.passed 与 needs_human_review 必须为显式 bool 类型")

        if self.outcome == "completed":
            if not self.passed or self.needs_human_review or self.blocking_reasons:
                raise ValueError(
                    "矛盾裁决: outcome='completed' 要求 passed=True, needs_human_review=False 且 blocking_reasons 为空"
                )
        elif self.outcome == "needs_human_review":
            if not self.passed or not self.needs_human_review or self.blocking_reasons:
                raise ValueError(
                    "矛盾裁决: outcome='needs_human_review' 要求 passed=True, needs_human_review=True 且 blocking_reasons 为空"
                )
        elif self.outcome == "partial_blocked":
            if self.passed or not self.needs_human_review or not self.blocking_reasons:
                raise ValueError(
                    "矛盾裁决: outcome='partial_blocked' 要求 passed=False, needs_human_review=True 且至少包含一条 blocking_reasons"
                )
            if not isinstance(self.unit_verdicts, dict) or not self.unit_verdicts:
                raise ValueError("partial_blocked 必须为每个拆分单元提供明确的 unit_verdicts")
            total_units = self.unit_audit_summary.get("total_units") if isinstance(self.unit_audit_summary, dict) else None
            if not isinstance(total_units, int) or isinstance(total_units, bool) or total_units <= 0:
                raise ValueError("partial_blocked 必须提供有效的 unit_audit_summary.total_units")
            if len(self.unit_verdicts) != total_units:
                raise ValueError("partial_blocked 的 unit_verdicts 数量必须与 total_units 完全一致")
            blocked_statuses = {"review_blocked", "needs_reconcile"}
            passable_statuses = {"auto_confirmed", "pending_review", "void"}
            blocked_count = 0
            passable_count = 0
            for unit_id, unit_verdict in self.unit_verdicts.items():
                if not isinstance(unit_id, str) or not unit_id.strip() or not isinstance(unit_verdict, dict):
                    raise ValueError("partial_blocked 包含无效的拆分单元裁决")
                final_status = unit_verdict.get("final_status")
                if not isinstance(final_status, str):
                    raise ValueError(f"partial_blocked 单元 {unit_id} 缺少有效 final_status")
                if final_status in blocked_statuses:
                    reasons = unit_verdict.get("blocking_reasons")
                    if not isinstance(reasons, list) or not any(
                        isinstance(reason, str) and reason.strip() for reason in reasons
                    ):
                        raise ValueError(f"阻断单元 {unit_id} 必须记录具体 blocking_reasons")
                    blocked_count += 1
                elif final_status in passable_statuses:
                    passable_count += 1
                else:
                    raise ValueError(f"partial_blocked 单元 {unit_id} 的 final_status 非法: {final_status!r}")
            if not blocked_count or not passable_count:
                raise ValueError("partial_blocked 必须同时包含可继续处理单元和阻断单元")
            for key, actual in (("blocked_count", blocked_count), ("passable_count", passable_count)):
                declared = self.unit_audit_summary.get(key)
                if declared is not None and (
                    not isinstance(declared, int) or isinstance(declared, bool) or declared != actual
                ):
                    raise ValueError(f"partial_blocked 的 {key} 与 unit_verdicts 不一致")
        elif self.outcome in ("failed", "needs_reconcile"):
            if self.passed or not self.blocking_reasons:
                raise ValueError(
                    f"矛盾裁决: outcome={self.outcome!r} 要求 passed=False 且至少包含一条 blocking_reasons"
                )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AgentExecutionReport:
    """Agent 全链路可追溯执行报告。"""

    task_id: str
    trace_id: str
    idempotency_key: str
    status: str
    mode: str
    llm_used: bool
    llm_cost_usd: float
    replayed_from_idempotency: bool
    understanding: Dict[str, Any]
    plan: Dict[str, Any]
    step_traces: List[Dict[str, Any]]
    tool_calls: List[Dict[str, Any]]
    m3_batch_summary: Dict[str, Any]
    review_verdict: Dict[str, Any]
    persisted_drawing_ids: List[int] = field(default_factory=list)
    historical_reference_task_id: str = ""
    error_code: str = ""
    error_message: str = ""
    report_json_path: str = ""
    report_md_path: str = ""
    report_sha256: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
