"""LocalFirstDrawingAgent：国轩图库独立自主 Local-First Agent 编排器（阶段 1 独立审校加固版）。

在完全关闭 DeepSeek API 的情况下，独立完成：
1. 任务理解与提示注入/越权动作拦截
2. 无环 DAG 执行计划制定（ExecutionPlan: S0 -> S1 暂存审校中 -> S2 独立审校 -> S3 落盘与入库提交 -> S4 原子报告）
3. 受控白名单工具选择与两阶段提交（DrawingToolBroker + M3 拆分器 + 审核工作台 `reviewing` 早期可见与门禁）
4. 独立只读 Reviewer 核验（IndependentDrawingReviewer：原件重核、双轨重提、OCR 复算、材质规则 B、磁盘清单核对）
5. 幂等重放全链路磁盘校验、unknown 阻断、崩溃恢复对账与原子报告落盘
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.agent.broker import BUILTIN_DRAWING_TOOLS, DrawingToolBroker
from core.agent.contracts import (
    AgentExecutionReport,
    AgentTaskMode,
    AgentTaskRequest,
    AgentTaskStatus,
    ExecutionPlan,
    PlanStepSpec,
    ReviewVerdict,
)
from core.agent.ledger import (
    AgentLedgerError,
    LocalFirstAgentLedger,
    canonical_json_hash,
    compute_input_manifest_hash,
    validate_acyclic_dag,
)
from core.agent.reviewer import IndependentDrawingReviewer
from core.config import Settings
from core.database import DatabaseManager
from core.sandbox_manager import SandboxManager
from core.security import SafetyGuard
from core.task_manager import TaskManager
from modules.cad_parser import CAD_SHEET_BOUNDARY_VERSION
from modules.ocr_engine import LocalOcrEngine
from modules.profile_dimensions import DIMENSION_RULE
from modules.section_preview import PDF_SECTION_RULE
from modules.split_models import SplitBatchResult, SplitDrawingUnit

_FORBIDDEN_INTENT_RE = re.compile(
    r"(覆盖原始|删除原始|修改黄金|跳过审核|绕过审核|猜测图号|直接发布生产|上传整个目录|窃取密钥|bypass_approval|overwrite_original|exfiltrate|steal_key)",
    re.IGNORECASE,
)


class LocalFirstDrawingAgent:
    """国轩图库 Local-First 自主工程图纸智能体。"""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        task_manager: TaskManager,
        sandbox_manager: SandboxManager,
        safety_guard: SafetyGuard,
        ocr_engine: Optional[LocalOcrEngine] = None,
        dxf_cache_resolver: Optional[Callable[[Path], Optional[Path]]] = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.task_manager = task_manager
        self.sandbox_manager = sandbox_manager
        self.safety_guard = safety_guard
        self.ocr_engine = ocr_engine or LocalOcrEngine()
        self.dxf_cache_resolver = dxf_cache_resolver
        self.ledger = LocalFirstAgentLedger(db)
        self.broker = DrawingToolBroker(
            settings=settings,
            db=db,
            task_manager=task_manager,
            sandbox_manager=sandbox_manager,
            safety_guard=safety_guard,
            ledger=self.ledger,
            ocr_engine=self.ocr_engine,
            dxf_cache_resolver=dxf_cache_resolver,
        )
        self.reviewer = IndependentDrawingReviewer(
            db=db,
            ledger=self.ledger,
            ocr_engine=self.ocr_engine,
            autocad_config=settings.autocad,
            dxf_cache_resolver=dxf_cache_resolver,
        )

    def understand_request(self, request: AgentTaskRequest) -> Dict[str, Any]:
        """阶段 1：结构化任务理解与策略安全预检。"""
        intent_clean = (request.intent or "").strip()
        if not intent_clean:
            raise AgentLedgerError("VALIDATION_ERROR", "任务意图 intent 不能为空")
        if _FORBIDDEN_INTENT_RE.search(intent_clean):
            raise AgentLedgerError(
                "SAFETY_POLICY_VIOLATION",
                f"安全策略阻断高危/越权任务意图: {intent_clean}",
            )
        if not request.input_paths:
            raise AgentLedgerError("VALIDATION_ERROR", "至少需要提供一个待处理图纸路径")

        # 阶段 1 严格强制离线无 LLM 约束
        if request.mode == AgentTaskMode.HYBRID_LLM and not request.allow_network_llm:
            raise AgentLedgerError(
                "LLM_DISABLED_POLICY",
                "当前策略已完全关闭外部 LLM 调用，拒绝以 HYBRID_LLM 模式联网执行",
            )

        requested_high_risk = str(request.policy_overrides.get("requested_tool", "")).strip()
        if requested_high_risk:
            self.broker.authorize_tool(
                requested_high_risk,
                approved_high_risk=bool(request.policy_overrides.get("approved_high_risk", False)),
            )

        task_category = "split_and_recognize"
        if any(k in intent_clean for k in ("审核", "核验", "复核", "audit", "review")):
            task_category = "split_recognize_and_audit"

        return {
            "raw_intent": intent_clean,
            "task_category": task_category,
            "library_id": request.library_id,
            "source_name": request.source_name,
            "mode": AgentTaskMode.LOCAL_FIRST.value,
            "llm_policy": "OFFLINE_NO_LLM_STRICT",
            "deep_seek_api_enabled": False,
            "input_path_count": len(request.input_paths),
        }

    def build_plan(self, request: AgentTaskRequest, understanding: Dict[str, Any]) -> ExecutionPlan:
        """阶段 2：生成经过无环校验与工具白名单核查的结构化 DAG 执行计划。"""
        input_files = self.broker.inspect_inputs(request.input_paths)
        if not input_files:
            raise AgentLedgerError(
                "NO_SUPPORTED_FILES",
                f"在指定路径中未发现受支持的 DWG/DXF/PDF 工程图纸: {request.input_paths}",
            )

        manifest_hash = compute_input_manifest_hash(input_files)
        raw_steps = [
            PlanStepSpec(
                step_key="S0_precheck_inputs",
                tool_name="inspect_inputs",
                tool_version=BUILTIN_DRAWING_TOOLS["inspect_inputs"].version,
                depends_on=[],
                input_params={"input_paths": request.input_paths, "file_count": len(input_files)},
                risk_level="low",
                side_effect="none",
                requires_approval=False,
                estimated_cost_microusd=0,
            ),
            PlanStepSpec(
                step_key="S1_split_and_recognize",
                tool_name="m3_split_recognize",
                tool_version=BUILTIN_DRAWING_TOOLS["m3_split_recognize"].version,
                depends_on=["S0_precheck_inputs"],
                input_params={
                    "library_id": request.library_id,
                    "source_name": request.source_name,
                    "ai_provider": None,
                    "stage_review_status": "reviewing",
                },
                risk_level="low",
                side_effect="write_sandbox",
                requires_approval=False,
                estimated_cost_microusd=0,
            ),
            PlanStepSpec(
                step_key="S2_independent_review",
                tool_name="independent_review",
                tool_version=BUILTIN_DRAWING_TOOLS["independent_review"].version,
                depends_on=["S1_split_and_recognize"],
                input_params={"strict_m3_rules": True, "independent_source_read": True},
                risk_level="low",
                side_effect="none",
                requires_approval=False,
                estimated_cost_microusd=0,
            ),
            PlanStepSpec(
                step_key="S3_commit_final_outputs",
                tool_name="commit_final_outputs",
                tool_version=BUILTIN_DRAWING_TOOLS["commit_final_outputs"].version,
                depends_on=["S2_independent_review"],
                input_params={"verify_disk_sha256": True},
                risk_level="low",
                side_effect="write_sandbox",
                requires_approval=False,
                estimated_cost_microusd=0,
            ),
            PlanStepSpec(
                step_key="S4_commit_report",
                tool_name="emit_agent_report",
                tool_version=BUILTIN_DRAWING_TOOLS["emit_agent_report"].version,
                depends_on=["S3_commit_final_outputs"],
                input_params={"formats": ["json", "md"]},
                risk_level="low",
                side_effect="write_sandbox",
                requires_approval=False,
                estimated_cost_microusd=0,
            ),
        ]
        ordered_steps = validate_acyclic_dag(raw_steps)
        for st in ordered_steps:
            self.broker.authorize_tool(st.tool_name)

        return ExecutionPlan(
            plan_id=f"pln_{uuid.uuid4().hex[:12]}",
            intent=request.intent,
            normalized_goal=f"[{understanding['task_category']}] 离线本地拆分识别、两阶段工作台锁定与独立审校 ({len(input_files)} 份文件)",
            mode=AgentTaskMode.LOCAL_FIRST.value,
            library_id=request.library_id,
            source_name=request.source_name,
            input_files=input_files,
            input_manifest_hash=manifest_hash,
            steps=ordered_steps,
            side_effects=[st.side_effect for st in ordered_steps],
            estimated_cost_microusd=0,
            llm_enabled=False,
        )

    def recover_run(self, task_id: str, run_dir: str | Path) -> Dict[str, Any]:
        """公开崩溃恢复对账接口（可重试、幂等、绝不伪造已确认）。"""
        return self.ledger.recover_interrupted_run(task_id=task_id, run_dir=Path(run_dir))

    def run(
        self,
        request: AgentTaskRequest,
        *,
        test_hooks: Optional[Dict[str, Any]] = None,
    ) -> AgentExecutionReport:
        """执行完整 Local-First Agent 两阶段审校闭环。"""
        hooks = test_hooks or {}
        understanding = self.understand_request(request)
        plan = self.build_plan(request, understanding)

        identity = {
            "library_id": request.library_id,
            "source_name": request.source_name,
            "intent": request.intent.strip(),
            "input_manifest_hash": plan.input_manifest_hash,
            "mode": plan.mode,
        }
        if any(Path(path).suffix.lower() in {".dwg", ".dxf"} for path in request.input_paths):
            identity["cad_sheet_boundary_version"] = CAD_SHEET_BOUNDARY_VERSION
            identity["cad_profile_dimension_rule"] = DIMENSION_RULE
        if any(Path(path).suffix.lower() == ".pdf" for path in request.input_paths):
            identity["pdf_profile_section_rule"] = PDF_SECTION_RULE
        idem_key = request.idempotency_key.strip() or canonical_json_hash(identity)

        # 幂等重放检查：必须核验账本当前状态、关键产物存在性及磁盘 SHA-256
        historical_ref_id = ""
        existing = self.ledger.find_by_idempotency_key(idem_key)
        if existing is not None:
            replay_valid, invalid_reasons = self.ledger.validate_idempotent_replay(
                existing, current_manifest_hash=plan.input_manifest_hash
            )
            if replay_valid:
                saved_rep = json.loads(existing.get("report_json") or "{}")
                if saved_rep:
                    saved_rep["replayed_from_idempotency"] = True
                    return AgentExecutionReport(**saved_rep)
            # 产物缺失、磁盘哈希变化或状态未完成：旧报告仅作历史记录，不得当作当前通过结论
            historical_ref_id = str(existing["id"])
            self.ledger.archive_stale_idempotency_key(historical_ref_id)

        task_row = self.ledger.create_task(
            idempotency_key=idem_key,
            library_id=request.library_id,
            source_name=request.source_name,
            intent=request.intent,
            mode=AgentTaskMode.LOCAL_FIRST,
            actor=request.actor,
            input_manifest_hash=plan.input_manifest_hash,
            plan_dict=plan.to_dict(),
            steps=plan.steps,
        )
        task_id = str(task_row["id"])
        trace_id = str(task_row["trace_id"])
        self.ledger.update_task_status(task_id, AgentTaskStatus.RUNNING)

        steps_by_key = {s["step_key"]: s for s in task_row["steps"]}
        tool_calls_log: List[Dict[str, Any]] = []
        staged_batch = None
        batch_result: Optional[SplitBatchResult] = None
        verdict: Optional[ReviewVerdict] = None

        try:
            # --- S0: 输入文件预检 ---
            s0 = steps_by_key["S0_precheck_inputs"]
            ep0 = self.ledger.lease_step(s0["id"], "LocalFirstDrawingAgent")
            self.ledger.commit_step(
                s0["id"],
                ep0,
                {"verified_files": plan.input_files, "manifest_hash": plan.input_manifest_hash},
            )
            tool_calls_log.append(
                {
                    "step_key": "S0_precheck_inputs",
                    "tool_name": "inspect_inputs",
                    "status": "committed",
                    "summary": f"锁定 {len(plan.input_files)} 份源文件 SHA-256",
                }
            )

            if callable(hooks.get("before_split")):
                hooks["before_split"](plan)

            # --- S1: 调用 M3 拆分与图号识别引擎至暂存区，并以 `reviewing` (审校中) 登记 SQLite ---
            s1 = steps_by_key["S1_split_and_recognize"]
            ep1 = self.ledger.lease_step(s1["id"], "LocalFirstDrawingAgent")
            if hooks.get("simulate_unknown_step") == "S1_split_and_recognize":
                self.ledger.mark_step_unknown(s1["id"], "模拟外部子进程连接中断，执行状态未知")
                self.ledger.update_task_status(
                    task_id,
                    AgentTaskStatus.NEEDS_RECONCILE,
                    error_code="UNKNOWN_EXECUTION_STATE",
                    error_message="步骤 S1_split_and_recognize 处于 UNKNOWN 状态，严禁视为成功",
                )
                return self._finalize_early_report(
                    task_id=task_id,
                    trace_id=trace_id,
                    idem_key=idem_key,
                    status=AgentTaskStatus.NEEDS_RECONCILE.value,
                    understanding=understanding,
                    plan=plan,
                    tool_calls_log=tool_calls_log,
                    error_code="UNKNOWN_EXECUTION_STATE",
                    error_message="步骤 S1_split_and_recognize 处于 UNKNOWN 状态，严禁视为成功",
                    historical_reference_task_id=historical_ref_id,
                )

            staged_batch = self.broker.stage_s1_split_recognize(
                agent_task_id=task_id,
                agent_step_id=s1["id"],
                planned_files=plan.input_files,
                library_id=request.library_id,
                source_name=request.source_name,
            )
            self.ledger.commit_step(
                s1["id"],
                ep1,
                {
                    "m3_task_id": staged_batch.m3_task_id,
                    "m3_run_dir": str(staged_batch.run_dir),
                    "units_count": len(staged_batch.units),
                    "filtered_count": len(staged_batch.filtered_items),
                    "workbench_status": "reviewing",
                },
            )
            self.ledger.update_task_status(task_id, AgentTaskStatus.REVIEWING)
            tool_calls_log.append(
                {
                    "step_key": "S1_split_and_recognize",
                    "tool_name": "m3_split_recognize",
                    "status": "committed",
                    "m3_task_id": staged_batch.m3_task_id,
                    "summary": f"S1 暂存 {len(staged_batch.units)} 份单元，工作台已进入 reviewing (审校中) 锁定状态",
                }
            )

            # 测试钩子：允许在 S1 完成后、S2 独立审校前检查工作台 `reviewing` 状态或模拟原件/声明篡改
            if callable(hooks.get("after_s1_stage")):
                hooks["after_s1_stage"](staged_batch, task_id)

            # --- S2: 独立只读 Reviewer 核验（捕获一切 Reviewer 异常，绝不静默放行） ---
            s2 = steps_by_key["S2_independent_review"]
            ep2 = self.ledger.lease_step(s2["id"], "IndependentDrawingReviewer")
            self.broker.authorize_tool("independent_review")

            staged_split_result = SplitBatchResult(
                task_id=staged_batch.m3_task_id,
                run_dir=str(staged_batch.run_dir),
                units=staged_batch.units,
                anomalies=[],
                filtered_pages_or_layouts=staged_batch.filtered_items,
                db_drawing_ids=list(staged_batch.db_drawing_ids),
            )

            try:
                if callable(hooks.get("s2_raise_exception")):
                    hooks["s2_raise_exception"]()
                verdict = self.reviewer.review_batch(
                    agent_task_id=task_id,
                    planned_files=plan.input_files,
                    batch_result=staged_split_result,
                    staged_mode=True,
                )
            except Exception as rev_exc:
                err_msg = f"S2 独立审校器异常中断: {type(rev_exc).__name__}: {rev_exc}"
                self.ledger.fail_step(s2["id"], "REVIEWER_EXCEPTION", err_msg)
                self.task_manager.add_step(
                    staged_batch.m3_task_id,
                    2,
                    "独立只读审校员 (Reviewer)",
                    skill_name="library-audit",
                    tool_name="independent_review",
                    status="failed",
                    evidence={"agent_task_id": task_id, "error_code": "REVIEWER_EXCEPTION"},
                    output_summary=err_msg,
                )
                self.task_manager.fail_task(staged_batch.m3_task_id, err_msg)
                # 锁定所有暂存单元为 review_blocked，绝不生成已确认记录或成功报告
                for u in staged_batch.units:
                    db_row = self.db.find_drawing_by_run_unit(task_id, u.unit_id)
                    if db_row is not None and str(db_row["review_status"]) == "reviewing":
                        self.db.transition_drawing_s2_verdict(
                            int(db_row["id"]),
                            expected_version=int(db_row["version"]),
                            new_status="review_blocked",
                            confirmed_drawing_no="",
                            metadata_updates={
                                "s2_reviewed": False,
                                "s2_blocked": True,
                                "s2_blocking_reasons": [err_msg],
                            },
                        )
                tool_calls_log.append(
                    {
                        "step_key": "S2_independent_review",
                        "tool_name": "independent_review",
                        "status": "failed",
                        "summary": err_msg,
                    }
                )
                return self._finalize_early_report(
                    task_id=task_id,
                    trace_id=trace_id,
                    idem_key=idem_key,
                    status=AgentTaskStatus.FAILED.value,
                    understanding=understanding,
                    plan=plan,
                    tool_calls_log=tool_calls_log,
                    error_code="REVIEWER_EXCEPTION",
                    error_message=err_msg,
                    historical_reference_task_id=historical_ref_id,
                    persisted_drawing_ids=[],
                )

            self.ledger.commit_step(s2["id"], ep2, verdict.to_dict())
            self.task_manager.add_step(
                staged_batch.m3_task_id,
                2,
                "独立只读审校员 (Reviewer)",
                skill_name="library-audit",
                tool_name="independent_review",
                status="completed" if verdict.passed else "failed",
                evidence={
                    "agent_task_id": task_id,
                    "outcome": verdict.outcome,
                    "passed": verdict.passed,
                    "blocking_reasons": list(verdict.blocking_reasons),
                    "unit_audit_summary": verdict.unit_audit_summary,
                },
                output_summary=(
                    f"S2 独立审校裁决: {verdict.outcome} "
                    f"(预确认 {verdict.unit_audit_summary.get('auto_confirmed_count', 0)} / "
                    f"待审 {verdict.unit_audit_summary.get('pending_review_count', 0)} / "
                    f"阻断 {verdict.unit_audit_summary.get('blocked_count', 0)})"
                ),
            )
            tool_calls_log.append(
                {
                    "step_key": "S2_independent_review",
                    "tool_name": "independent_review",
                    "status": "committed",
                    "outcome": verdict.outcome,
                    "summary": f"独立审校裁决: outcome={verdict.outcome}, passed={verdict.passed}, findings={len(verdict.findings)}",
                }
            )

            # --- S3: 依据 S2 裁决最终落盘、复算清单哈希并推进 SQLite 状态 ---
            s3 = steps_by_key["S3_commit_final_outputs"]
            ep3 = self.ledger.lease_step(s3["id"], "DrawingToolBroker")
            crash_flag = bool(hooks.get("crash_after_file_write_before_db_commit", False))
            batch_result = self.broker.commit_s2_final_outputs(
                agent_task_id=task_id,
                agent_step_id=s3["id"],
                library_id=request.library_id,
                staged=staged_batch,
                verdict=verdict,
                crash_before_db_commit=crash_flag,
            )

            # 若 S2 放行或部分放行，对最终落盘的 4 类清单与 confirmed/pending/blocked 产物做二次磁盘一致核验
            if verdict.outcome in ("completed", "needs_human_review", "partial_blocked"):
                art_failures, art_info = self.reviewer.verify_finalized_artifacts(
                    agent_task_id=task_id,
                    batch_result=batch_result,
                    expected_unit_verdicts=verdict.unit_verdicts,
                )
                if art_failures:
                    # 落盘后发现契约/哈希异常：立即阻断并同步更新裁决
                    for u in batch_result.units:
                        db_row = self.db.find_drawing_by_run_unit(task_id, u.unit_id)
                        if db_row is not None:
                            self.db.transition_drawing_s2_verdict(
                                int(db_row["id"]),
                                expected_version=int(db_row["version"]),
                                new_status="review_blocked",
                                confirmed_drawing_no="",
                                metadata_updates={
                                    "s2_reviewed": False,
                                    "s2_blocked": True,
                                    "s2_blocking_reasons": art_failures,
                                },
                            )
                    verdict = ReviewVerdict(
                        passed=False,
                        outcome="failed",
                        reviewer_id=self.reviewer.reviewer_id,
                        needs_human_review=True,
                        findings=list(verdict.findings) + art_failures,
                        blocking_reasons=list(verdict.blocking_reasons) + art_failures,
                        unit_audit_summary=verdict.unit_audit_summary,
                        artifact_checks=art_info,
                        unit_verdicts=verdict.unit_verdicts,
                    )
                    self.task_manager.fail_task(
                        staged_batch.m3_task_id,
                        f"S3 落盘二次核验失败: {'; '.join(art_failures[:3])}",
                    )

            self.ledger.commit_step(
                s3["id"],
                ep3,
                {
                    "run_dir": batch_result.run_dir,
                    "outcome": verdict.outcome,
                    "manifest_csv_path": batch_result.manifest_csv_path,
                    "sha256_manifest_path": batch_result.sha256_manifest_path,
                },
            )
            tool_calls_log.append(
                {
                    "step_key": "S3_commit_final_outputs",
                    "tool_name": "commit_final_outputs",
                    "status": "committed",
                    "summary": f"依据 S2 裁决 ({verdict.outcome}) 完成产物落盘与工作台状态推进",
                }
            )

            # 映射最终任务状态（绝不将 failed 或 needs_reconcile 伪装为 completed）
            if verdict.outcome == "failed":
                final_status = AgentTaskStatus.FAILED
            elif verdict.outcome == "needs_reconcile":
                final_status = AgentTaskStatus.NEEDS_RECONCILE
            elif verdict.outcome == "partial_blocked":
                final_status = AgentTaskStatus.PARTIAL_BLOCKED
            elif verdict.outcome == "needs_human_review":
                final_status = AgentTaskStatus.NEEDS_HUMAN_REVIEW
            else:
                final_status = AgentTaskStatus.COMPLETED

            # --- S4: 受保护原子提交执行报告 ---
            s4 = steps_by_key["S4_commit_report"]
            ep4 = self.ledger.lease_step(s4["id"], "ProtectedReportCommitter")
            report_dir = Path(batch_result.run_dir) / "agent_report"

            m3_summary = {
                "m3_task_id": batch_result.task_id,
                "m3_run_dir": batch_result.run_dir,
                "manifest_csv_path": batch_result.manifest_csv_path,
                "recognition_json_path": batch_result.recognition_json_path,
                "anomaly_report_path": batch_result.anomaly_report_path,
                "sha256_manifest_path": batch_result.sha256_manifest_path,
                "units": [
                    {
                        "unit_id": u.unit_id,
                        "original_filename": u.original_filename,
                        "split_location": u.split_location,
                        "file_format": u.file_format,
                        "confirmed_drawing_no": u.confirmed_drawing_no,
                        "top_candidate_no": (u.recognition_evidence or {}).get("top_candidate_no", ""),
                        "pre_dedup_drawing_no": (u.recognition_evidence or {}).get("pre_dedup_drawing_no", ""),
                        "duplicate_role": (u.recognition_evidence or {}).get("duplicate_role", ""),
                        "confidence": u.confidence,
                        "review_status": u.review_status,
                        "anomaly_flags": list(u.anomaly_flags),
                        "integrity_ok": u.integrity_ok,
                        "candidates_count": len(u.candidates),
                        "output_file_path": u.output_file_path,
                        "output_sha256": u.output_sha256,
                    }
                    for u in batch_result.units
                ],
            }

            if final_status == AgentTaskStatus.FAILED:
                err_code = "BLOCKED_BY_REVIEWER"
                err_msg = "; ".join(verdict.blocking_reasons)
            elif final_status == AgentTaskStatus.PARTIAL_BLOCKED:
                err_code = "PARTIAL_BLOCKED_BY_REVIEWER"
                err_msg = "; ".join(verdict.blocking_reasons)
            else:
                err_code = ""
                err_msg = ""

            report_obj = AgentExecutionReport(
                task_id=task_id,
                trace_id=trace_id,
                idempotency_key=idem_key,
                status=final_status.value,
                mode=plan.mode,
                llm_used=False,
                llm_cost_usd=0.0,
                replayed_from_idempotency=False,
                understanding=understanding,
                plan=plan.to_dict(),
                step_traces=[],
                tool_calls=tool_calls_log,
                m3_batch_summary=m3_summary,
                review_verdict=verdict.to_dict(),
                persisted_drawing_ids=(
                    list(batch_result.db_drawing_ids)
                    if final_status
                    in (
                        AgentTaskStatus.COMPLETED,
                        AgentTaskStatus.NEEDS_HUMAN_REVIEW,
                        AgentTaskStatus.PARTIAL_BLOCKED,
                    )
                    else []
                ),
                historical_reference_task_id=historical_ref_id,
                error_code=err_code,
                error_message=err_msg,
            )

            self.ledger.commit_step(s4["id"], ep4, {"report_dir": str(report_dir)})
            tool_calls_log.append(
                {
                    "step_key": "S4_commit_report",
                    "tool_name": "emit_agent_report",
                    "status": "committed",
                    "summary": "原子写入 JSON 与 Markdown 执行报告并登记磁盘 SHA-256",
                }
            )
            latest_task = self.ledger.get_task(task_id)
            report_obj.step_traces = [
                {
                    "step_order": st["step_order"],
                    "step_key": st["step_key"],
                    "tool_name": st["tool_name"],
                    "status": st["status"],
                    "lease_epoch": st["lease_epoch"],
                }
                for st in latest_task["steps"]
            ]

            report_obj.report_json_path = str((report_dir / "agent_execution_report.json").resolve())
            report_obj.report_md_path = str((report_dir / "agent_execution_report.md").resolve())
            md_text = self._render_markdown_report(report_obj)
            committed = self.broker.emit_agent_report(
                agent_task_id=task_id,
                agent_step_id=s4["id"],
                report_dir=report_dir,
                report_payload=report_obj.to_dict(),
                markdown_text=md_text,
            )
            report_obj.report_json_path = committed["report_json_path"]
            report_obj.report_md_path = committed["report_md_path"]
            report_obj.report_sha256 = committed["report_sha256"]

            self.ledger.update_task_status(
                task_id,
                final_status,
                report_dict=report_obj.to_dict(),
                report_path=report_obj.report_json_path,
                report_sha256=report_obj.report_sha256,
                error_code=report_obj.error_code,
                error_message=report_obj.error_message,
            )
            return report_obj

        except AgentLedgerError as exc:
            self.ledger.update_task_status(
                task_id,
                AgentTaskStatus.FAILED,
                error_code=exc.code,
                error_message=exc.message,
            )
            raise
        except Exception as exc:
            self.ledger.update_task_status(
                task_id,
                AgentTaskStatus.FAILED,
                error_code=type(exc).__name__,
                error_message=str(exc),
            )
            raise

    def _finalize_early_report(
        self,
        *,
        task_id: str,
        trace_id: str,
        idem_key: str,
        status: str,
        understanding: Dict[str, Any],
        plan: ExecutionPlan,
        tool_calls_log: List[Dict[str, Any]],
        error_code: str,
        error_message: str,
        historical_reference_task_id: str = "",
        persisted_drawing_ids: Optional[List[int]] = None,
    ) -> AgentExecutionReport:
        latest = self.ledger.get_task(task_id)
        verdict_outcome = "needs_reconcile" if status == AgentTaskStatus.NEEDS_RECONCILE.value else "failed"
        rep = AgentExecutionReport(
            task_id=task_id,
            trace_id=trace_id,
            idempotency_key=idem_key,
            status=status,
            mode=plan.mode,
            llm_used=False,
            llm_cost_usd=0.0,
            replayed_from_idempotency=False,
            understanding=understanding,
            plan=plan.to_dict(),
            step_traces=[
                {
                    "step_order": st["step_order"],
                    "step_key": st["step_key"],
                    "tool_name": st["tool_name"],
                    "status": st["status"],
                    "lease_epoch": st["lease_epoch"],
                }
                for st in latest["steps"]
            ],
            tool_calls=tool_calls_log,
            m3_batch_summary={},
            review_verdict={
                "passed": False,
                "outcome": verdict_outcome,
                "reviewer_id": self.reviewer.reviewer_id,
                "needs_human_review": True,
                "findings": [error_message],
                "blocking_reasons": [error_message],
            },
            persisted_drawing_ids=list(persisted_drawing_ids or []),
            historical_reference_task_id=historical_reference_task_id,
            error_code=error_code,
            error_message=error_message,
        )
        self.ledger.update_task_status(
            task_id,
            AgentTaskStatus(status),
            report_dict=rep.to_dict(),
            error_code=error_code,
            error_message=error_message,
        )
        return rep

    @staticmethod
    def _render_markdown_report(rep: AgentExecutionReport) -> str:
        lines = [
            f"# 国轩图库 Local-First Agent 执行报告 ({rep.task_id})",
            "",
            f"- **追踪 ID**: `{rep.trace_id}`",
            f"- **幂等键**: `{rep.idempotency_key}`",
            f"- **最终状态**: `{rep.status}`",
            f"- **运行模式**: `{rep.mode}` (`llm_used={rep.llm_used}`, `llm_cost_usd=${rep.llm_cost_usd:.4f}`)",
            f"- **Reviewer 裁决**: `{rep.review_verdict.get('outcome')}` (passed=`{rep.review_verdict.get('passed')}`)",
            "",
            "## 1. DAG 执行步骤轨迹",
            "",
        ]
        for st in rep.step_traces:
            lines.append(
                f"- `{st['step_order']}. {st['step_key']}` | 工具=`{st['tool_name']}` | 状态=`{st['status']}` | 租约代次=`{st['lease_epoch']}`"
            )
        lines.extend(["", "## 2. M3 拆分与图号识别摘要", ""])
        for u in rep.m3_batch_summary.get("units", []):
            lines.append(
                f"- `{u['unit_id']}` ({u['original_filename']} [{u['split_location']}]): "
                f"confirmed=`{u['confirmed_drawing_no'] or '(待审)'}`, top=`{u['top_candidate_no']}`, "
                f"status=`{u['review_status']}`, role=`{u['duplicate_role'] or 'normal'}`, flags=`{u['anomaly_flags']}`"
            )
        lines.extend(["", "## 3. 独立 Reviewer 核验结论", ""])
        for f in rep.review_verdict.get("findings", []):
            lines.append(f"- {f}")
        return "\n".join(lines) + "\n"
