"""DrawingToolBroker 与 ProtectedReportCommitter：受控工具治理与 M3 引擎真实桥接（阶段 1 独立审校加固版）。

支持两阶段提交：
1. S1 (`stage_s1_split_recognize`): 在严格关闭外部 LLM (`ai_provider=None`) 下调用 Dwg/Dxf/PdfSplitter 产出暂存单元至
   `run_dir/_staging/`，并立即以 `review_status='reviewing'` (`审校中`) 登记至 SQLite `drawings`，使审核工作台可见预览与候选，
   同时硬拦截任何提前确认/采纳操作。
2. S3 (`commit_s2_final_outputs`): 依据 S2 独立审校裁决将合法单元落盘至 `confirmed/` / `pending/`，生成 4 类标准化清单，
   复算全部落盘文件 SHA-256 并登记账本副作用，再通过乐观锁版本校验推进 SQLite `drawings` 状态。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging

logger = logging.getLogger(__name__)
from pathlib import Path
import shutil
import uuid
from typing import Any, Callable, Dict, List, Optional

from core.agent.contracts import EffectCommitStatus, ReviewVerdict
from core.agent.ledger import AgentLedgerError, LocalFirstAgentLedger
from core.config import Settings
from core.database import DatabaseManager
from core.hashing import sha256_file
from core.issue_labels import format_issue_description
from core.sandbox_manager import SandboxManager
from core.security import SafetyGuard
from core.task_manager import TaskManager
from modules.drawing_split_engine import DrawingSplitPipeline, SUPPORTED_EXTENSIONS
from modules.dwg_splitter import DwgSplitter
from modules.dxf_splitter import DxfSplitter
from modules.ocr_engine import LocalOcrEngine
from modules.pdf_splitter import PdfSplitter
from modules.split_exporter import finalize_and_export_batch
from modules.split_models import SplitBatchResult, SplitDrawingUnit


@dataclass(frozen=True)
class ToolSpec:
    """白名单工具规格定义。"""

    name: str
    version: str
    side_effect: str  # none | write_sandbox | write_production | overwrite
    risk_level: str  # low | medium | high
    requires_approval: bool


BUILTIN_DRAWING_TOOLS: Dict[str, ToolSpec] = {
    "inspect_inputs": ToolSpec("inspect_inputs", "1.1.0", "none", "low", False),
    "m3_split_recognize": ToolSpec("m3_split_recognize", "1.1.0", "write_sandbox", "low", False),
    "independent_review": ToolSpec("independent_review", "1.1.0", "none", "low", False),
    "commit_final_outputs": ToolSpec("commit_final_outputs", "1.1.0", "write_sandbox", "low", False),
    "emit_agent_report": ToolSpec("emit_agent_report", "1.1.0", "write_sandbox", "low", False),
    "write_production_library": ToolSpec("write_production_library", "1.0.0", "write_production", "high", True),
    "overwrite_original_file": ToolSpec("overwrite_original_file", "1.0.0", "overwrite", "high", True),
}


class ProtectedReportCommitter:
    """受保护暂存与原子写提交器（temp stage -> SHA-256 核验 -> 沙箱落盘 -> 二次 SHA-256 校验）。"""

    def __init__(self, sandbox_dir: Path, safety_guard: SafetyGuard) -> None:
        self.sandbox_dir = sandbox_dir.resolve()
        self.safety_guard = safety_guard
        self.staging_dir = self.sandbox_dir / "_agent_staging"
        self.staging_dir.mkdir(parents=True, exist_ok=True)

    def commit_bytes(self, target_path: Path, data: bytes) -> Dict[str, str]:
        resolved_target = target_path.resolve()
        self.safety_guard.assert_writable(resolved_target, operation="agent_commit_report")
        if not resolved_target.is_relative_to(self.sandbox_dir):
            raise AgentLedgerError(
                "PATH_SECURITY_VIOLATION",
                f"禁止将 Agent 产物写入沙箱目录之外: {resolved_target}",
            )

        before_hash = sha256_file(resolved_target) if resolved_target.is_file() else ""
        stage_file = self.staging_dir / f"stg_{uuid.uuid4().hex[:12]}.tmp"
        stage_file.write_bytes(data)
        expected_hash = sha256_file(stage_file)

        resolved_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(stage_file), str(resolved_target))
        after_hash = sha256_file(resolved_target)
        if after_hash != expected_hash:
            raise AgentLedgerError(
                "COMMIT_HASH_MISMATCH",
                f"提交后文件哈希不匹配: expected={expected_hash}, actual={after_hash}",
            )
        return {
            "target_path": str(resolved_target),
            "before_hash": before_hash,
            "expected_hash": expected_hash,
            "after_hash": after_hash,
        }


@dataclass
class StagedSplitBatch:
    """S1 拆分识别完成后的暂存批次上下文（尚未经 S2 独立审校放行）。"""

    m3_task_id: str
    run_dir: Path
    staging_dir: Path
    staged_manifest_path: Path
    units: List[SplitDrawingUnit]
    filtered_items: List[Dict[str, Any]]
    db_drawing_ids: List[int]


class DrawingToolBroker:
    """国轩图库 Agent 受控工具执行网关。"""

    @staticmethod
    def _unit_verdict_contract_error(verdict: ReviewVerdict, units: List[SplitDrawingUnit]) -> str:
        """验证放行型裁决覆盖本批次全部且仅有的单元，避免缺失项沿用 S1 状态。"""
        if verdict.outcome not in ("completed", "needs_human_review", "partial_blocked"):
            return ""
        expected = [str(unit.unit_id) for unit in units]
        expected_set = set(expected)
        actual = verdict.unit_verdicts
        if len(expected_set) != len(expected):
            return "S1 批次包含重复 unit_id，停止 S2 放行"
        if not isinstance(actual, dict) or set(actual) != expected_set:
            missing = sorted(expected_set - set(actual if isinstance(actual, dict) else {}))
            extra = sorted(map(str, set(actual if isinstance(actual, dict) else {}) - expected_set))
            return f"S2 unit_verdicts 未精确覆盖本批次 (missing={missing[:5]}, extra={extra[:5]})"
        allowed = {"auto_confirmed", "pending_review", "void", "review_blocked", "needs_reconcile"}
        statuses = []
        for uid in expected:
            item = actual[uid]
            if not isinstance(item, dict):
                return f"S2 单元 {uid} 的裁决结构或 final_status 无效"
            status = item.get("final_status")
            if not isinstance(status, str) or status not in allowed:
                return f"S2 单元 {uid} 的裁决结构或 final_status 无效"
            statuses.append(status)
            if status in {"review_blocked", "needs_reconcile"}:
                reasons = item.get("blocking_reasons")
                if not isinstance(reasons, list) or not any(
                    isinstance(reason, str) and reason.strip() for reason in reasons
                ):
                    return f"S2 阻断单元 {uid} 缺少阻断原因"
        blocked = any(status in {"review_blocked", "needs_reconcile"} for status in statuses)
        passable = any(status in {"auto_confirmed", "pending_review", "void"} for status in statuses)
        if verdict.outcome == "partial_blocked" and not (blocked and passable):
            return "partial_blocked 必须同时包含明确放行单元和明确阻断单元"
        if verdict.outcome == "needs_human_review" and blocked:
            return "needs_human_review 裁决包含阻断单元，应整批转为失败"
        if verdict.outcome == "completed" and any(status != "auto_confirmed" for status in statuses):
            return "completed 裁决包含非 auto_confirmed 单元"
        return ""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        task_manager: TaskManager,
        sandbox_manager: SandboxManager,
        safety_guard: SafetyGuard,
        ledger: LocalFirstAgentLedger,
        ocr_engine: Optional[LocalOcrEngine] = None,
        dxf_cache_resolver: Optional[Callable[[Path], Optional[Path]]] = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.task_manager = task_manager
        self.sandbox_manager = sandbox_manager
        self.safety_guard = safety_guard
        self.ledger = ledger
        self.ocr_engine = ocr_engine or LocalOcrEngine()
        self.dxf_cache_resolver = dxf_cache_resolver
        self.committer = ProtectedReportCommitter(self.sandbox_manager.sandbox_dir, self.safety_guard)

    def authorize_tool(self, tool_name: str, *, approved_high_risk: bool = False) -> ToolSpec:
        if tool_name not in BUILTIN_DRAWING_TOOLS:
            raise AgentLedgerError(
                "TOOL_NOT_REGISTERED", f"工具 {tool_name} 未在白名单注册，已阻止调用"
            )
        spec = BUILTIN_DRAWING_TOOLS[tool_name]
        if spec.side_effect == "overwrite":
            raise AgentLedgerError(
                "SAFETY_POLICY_VIOLATION", f"安全铁律永久禁止调用覆盖工具: {tool_name}"
            )
        if spec.requires_approval and not approved_high_risk:
            raise AgentLedgerError(
                "APPROVAL_REQUIRED",
                f"高风险工具 {tool_name} (side_effect={spec.side_effect}) 需要人工审批授权，阶段 1 已硬拦截",
            )
        return spec

    def inspect_inputs(self, raw_inputs: List[str | Path]) -> List[Dict[str, Any]]:
        """只读扫描并计算输入图纸 SHA-256 清单。"""
        self.authorize_tool("inspect_inputs")
        found: List[Path] = []
        for raw in raw_inputs:
            p = Path(raw)
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS:
                found.append(p.resolve())
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if child.is_file() and child.suffix.lower() in SUPPORTED_EXTENSIONS:
                        found.append(child.resolve())

        seen: set[Path] = set()
        records: List[Dict[str, Any]] = []
        for fp in found:
            if fp in seen:
                continue
            seen.add(fp)
            records.append(
                {
                    "path": str(fp),
                    "filename": fp.name,
                    "extension": fp.suffix.lower(),
                    "size_bytes": fp.stat().st_size,
                    "sha256": sha256_file(fp),
                }
            )
        return records

    def verify_inputs_unchanged(self, planned_files: List[Dict[str, Any]]) -> None:
        """执行前重核输入文件真实 SHA-256，防止计划后文件被篡改。"""
        for item in planned_files:
            p = Path(item["path"])
            if not p.is_file():
                raise AgentLedgerError(
                    "INPUT_CHANGED",
                    f"计划输入文件在执行前已消失: {p}",
                    details={"path": str(p)},
                )
            current_sha = sha256_file(p)
            if current_sha != item["sha256"]:
                raise AgentLedgerError(
                    "INPUT_CHANGED",
                    f"计划输入文件 {p.name} 哈希已变化，拒绝继续执行",
                    details={
                        "path": str(p),
                        "expected_sha256": item["sha256"],
                        "actual_sha256": current_sha,
                    },
                )

    def stage_s1_split_recognize(
        self,
        *,
        agent_task_id: str,
        agent_step_id: str,
        planned_files: List[Dict[str, Any]],
        library_id: int,
        source_name: str,
    ) -> StagedSplitBatch:
        """S1 暂存阶段：运行 M3 拆分器落盘至 `_staging/`，并以 `reviewing` (审校中) 写入 SQLite。"""
        self.authorize_tool("m3_split_recognize")
        self.verify_inputs_unchanged(planned_files)

        m3_task_id = self.task_manager.create_task(
            f"Agent 阶段1拆分识别 ({source_name})",
            "split",
            library_id=library_id,
            user_prompt=f"Agent任务 {agent_task_id} 处理 {len(planned_files)} 份文件",
        )
        self.task_manager.start_task(m3_task_id, "S1 暂存区拆分与多源图号识别")

        run_dir = (self.sandbox_manager.sandbox_dir / "runs" / m3_task_id).resolve()
        self.safety_guard.assert_writable(run_dir, operation="sandbox_split")
        run_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = run_dir / "_staging"
        staging_dir.mkdir(parents=True, exist_ok=True)

        dwg_splitter = DwgSplitter(self.settings.autocad, dxf_cache_resolver=self.dxf_cache_resolver)
        dxf_splitter = DxfSplitter()
        pdf_splitter = PdfSplitter(ocr_engine=self.ocr_engine)

        all_units: List[SplitDrawingUnit] = []
        all_filtered: List[Dict[str, Any]] = []
        total = max(1, len(planned_files))

        for idx, item in enumerate(planned_files, start=1):
            file_path = Path(item["path"]).resolve()
            ext = file_path.suffix.lower()
            self.task_manager.update_progress(
                m3_task_id,
                10.0 + 70.0 * (idx - 1) / total,
                f"S1 正在拆分 ({idx}/{len(planned_files)}): {file_path.name}",
            )
            try:
                if ext == ".dwg":
                    units, filtered = dwg_splitter.split_file(
                        file_path,
                        staging_dir,
                        ai_provider=None,
                        task_id=m3_task_id,
                    )
                elif ext == ".dxf":
                    units, filtered = dxf_splitter.split_file(
                        file_path,
                        staging_dir,
                        ai_provider=None,
                        task_id=m3_task_id,
                    )
                elif ext == ".pdf":
                    units, filtered = pdf_splitter.split_file(
                        file_path,
                        staging_dir,
                        ai_provider=None,
                        task_id=m3_task_id,
                        progress_cb=lambda pct, msg, tid=m3_task_id: self.task_manager.update_progress(
                            tid, 10.0 + 0.7 * float(pct), msg
                        ),
                    )
                else:
                    continue
            except Exception as exc:
                units = [
                    SplitDrawingUnit(
                        unit_id=f"u_{uuid.uuid4().hex[:10]}",
                        original_filename=file_path.name,
                        source_file=str(file_path),
                        source_sha256=item.get("sha256", ""),
                        split_location="PIPELINE_ERROR",
                        file_format=ext.lstrip("."),
                        anomaly_flags=["corrupted_file"],
                        review_status="pending_review",
                        integrity_ok=False,
                        error_message=f"{type(exc).__name__}: {exc}",
                    )
                ]
                filtered = []

            all_units.extend(units)
            all_filtered.extend(filtered)

            for u in units:
                if not u.integrity_ok or "corrupted_file" in u.anomaly_flags:
                    self.sandbox_manager.record_failure_case(
                        f"split_fail_{u.unit_id}",
                        f"拆分失败/文件损坏: {u.original_filename}",
                        u.to_dict(),
                    )

        # 批次级跨文件重号预标记（与 split_exporter / S2 保持一致：含未定首要候选的跨源同号在 S1 即降级为 pending_review + conflict_duplicate）
        from modules.drawing_file_role import drawing_file_role
        by_check_no = {}
        for u in all_units:
            if u.integrity_ok and not u.is_void:
                top_cand = (
                    max(u.candidates, key=lambda c: c.confidence).normalized_value
                    if u.candidates
                    else ""
                )
                check_no = (u.confirmed_drawing_no or top_cand).strip().upper()
                if check_no:
                    by_check_no.setdefault((check_no,drawing_file_role(u)), []).append(u)
        for _no_key, grp in by_check_no.items():
            if len(grp) < 2:
                continue
            has_missing_sha = any(not (u.source_sha256 or "").strip() for u in grp)
            shas = {(u.source_sha256 or "").strip() for u in grp if (u.source_sha256 or "").strip()}
            if has_missing_sha or len(shas) != 1:
                for u in grp:
                    u.is_duplicate = True
                    u.review_status = "pending_review"
                    u.confirmed_drawing_no = ""
                    if "duplicate_no" not in u.anomaly_flags:
                        u.anomaly_flags.append("duplicate_no")
                    if not isinstance(u.recognition_evidence, dict):
                        u.recognition_evidence = {}
                    u.recognition_evidence["duplicate_role"] = "conflict_duplicate"

        # 同源同号新旧版择优（DJ2231 场景）：同源同号且内容不同的图纸，若旧版签署日期明确更早、
        # 新版唯一带变更符号，则把旧版标记 suspected_void（S2 将跳过 void 单元，不再撞异内容重号
        # 安全红线），新版保留 auto_confirmed。证据不足/跨源/日期不可比时完全不触发，交人工仲裁。
        from core.agent.version_preference import apply_version_preference

        version_pref_stats = apply_version_preference(all_units)
        if version_pref_stats.get("preferred_groups"):
            logger.info(
                "version_preference_applied groups=%d superseded=%d details=%s",
                version_pref_stats["preferred_groups"],
                version_pref_stats["superseded_units"],
                json.dumps(version_pref_stats.get("details", []), ensure_ascii=False),
            )

        # 保存 M3 原始提案字段供 S2 独立审校对比与工作台“拟确认 (审校中)”展示
        for u in all_units:
            if not isinstance(u.recognition_evidence, dict):
                u.recognition_evidence = {}
            u.recognition_evidence["m3_proposed_confirmed_drawing_no"] = u.confirmed_drawing_no
            u.recognition_evidence["m3_proposed_review_status"] = u.review_status
            u.recognition_evidence["m3_proposed_anomaly_flags"] = list(u.anomaly_flags)

        staged_manifest_path = staging_dir / "s1_staged_units.json"
        staged_payload = {
            "agent_task_id": agent_task_id,
            "m3_task_id": m3_task_id,
            "run_dir": str(run_dir),
            "filtered_items": all_filtered,
            "units": [u.to_dict() for u in all_units],
        }
        staged_manifest_path.write_text(
            json.dumps(staged_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        staged_sha = sha256_file(staged_manifest_path)
        self.ledger.record_effect(
            task_id=agent_task_id,
            step_id=agent_step_id,
            effect_type="s1_staged_manifest",
            target_path=str(staged_manifest_path.resolve()),
            before_hash="",
            expected_hash=staged_sha,
            after_hash=staged_sha,
            commit_status=EffectCommitStatus.STAGED,
        )

        # 立即以 review_status="reviewing" (审校中) 写入 SQLite，工作台立即可见预览与候选但硬阻断确认
        db_drawing_ids: List[int] = []
        for u in all_units:
            top_cand = (
                max(u.candidates, key=lambda c: c.confidence).normalized_value if u.candidates else ""
            )
            proposed_no = u.confirmed_drawing_no or top_cand
            meta_payload = {
                "unit_id": u.unit_id,
                "agent_run_id": agent_task_id,
                "m3_task_id": m3_task_id,
                "original_filename": u.original_filename,
                "m3_proposed_drawing_no": proposed_no,
                "m3_proposed_review_status": u.review_status,
                "candidates": [c.to_dict() for c in u.candidates],
                "recognition_evidence": u.recognition_evidence,
                "frame_bbox": u.frame_bbox.to_dict() if u.frame_bbox else None,
                "title_block_bbox": u.title_block_bbox,
                "preview_size": u.preview_size,
                "frame_norm_bbox": u.frame_norm_bbox,
                "title_norm_bbox": u.title_norm_bbox,
                "anomaly_flags": list(u.anomaly_flags),
                "is_void": u.is_void,
                "void_status": u.void_status,
                "void_evidence": u.void_evidence,
                "is_frameless": u.is_frameless,
                "is_duplicate": u.is_duplicate,
                "integrity_ok": u.integrity_ok,
                "error_message": u.error_message,
                "sandbox_run_dir": str(run_dir),
                "s2_reviewed": False,
            }
            db_id = self.db.add_drawing_record(
                library_id=library_id,
                agent_run_id=agent_task_id,
                unit_id=u.unit_id,
                source_name=source_name,
                source_file_path=u.source_file,
                source_sha256=u.source_sha256,
                derived_file_path=u.output_file_path,
                derived_sha256=u.output_sha256,
                file_format=u.file_format,
                layout_or_page=u.split_location,
                drawing_no="",  # S2 独立审校放行前严禁写入确认图号
                drawing_title=u.drawing_title,
                revision=u.revision,
                recognition_confidence=u.confidence,
                recognition_method=u.recognition_method,
                review_status="reviewing",
                section_image_path=u.thumbnail_path,
                metadata_json=json.dumps(meta_payload, ensure_ascii=False),
            )
            db_drawing_ids.append(db_id)

        self.task_manager.add_step(
            m3_task_id,
            1,
            "M3 拆分与图号识别工程师",
            skill_name="drawing-split",
            tool_name="m3_split_recognize",
            status="completed",
            evidence={
                "agent_task_id": agent_task_id,
                "units_count": len(all_units),
                "filtered_count": len(all_filtered),
                "staged_manifest": str(staged_manifest_path),
            },
            output_summary=f"S1 暂存拆分 {len(all_units)} 份单元，工作台锁定 reviewing 等待 S2 独立审校",
        )
        self.task_manager.update_progress(m3_task_id, 80.0, "S1 暂存完成，等待 S2 独立只读审校")
        return StagedSplitBatch(
            m3_task_id=m3_task_id,
            run_dir=run_dir,
            staging_dir=staging_dir,
            staged_manifest_path=staged_manifest_path,
            units=all_units,
            filtered_items=all_filtered,
            db_drawing_ids=db_drawing_ids,
        )

    def commit_s2_final_outputs(
        self,
        *,
        agent_task_id: str,
        agent_step_id: str,
        library_id: int,
        staged: StagedSplitBatch,
        verdict: ReviewVerdict,
        crash_before_db_commit: bool = False,
    ) -> SplitBatchResult:
        """S3 最终落盘与数据库状态推进（依据 S2 独立审校裁决，先写盘验哈希再原子更新 SQLite）。"""
        self.authorize_tool("commit_final_outputs")
        run_dir = staged.run_dir
        staging_dir = staged.staging_dir

        contract_error = self._unit_verdict_contract_error(verdict, staged.units)
        if contract_error:
            original_verdict = verdict
            reason = "Fail-closed: " + contract_error
            summary = verdict.unit_audit_summary if isinstance(verdict.unit_audit_summary, dict) else {}
            checks = verdict.artifact_checks if isinstance(verdict.artifact_checks, dict) else {}
            verdict = ReviewVerdict(
                passed=False,
                outcome="failed",
                reviewer_id=verdict.reviewer_id,
                needs_human_review=True,
                findings=list(verdict.findings) + [reason],
                blocking_reasons=list(verdict.blocking_reasons) + [reason],
                unit_audit_summary={**summary, "unit_contract_error": contract_error},
                artifact_checks={**checks, "unit_verdict_contract": "failed_closed"},
                unit_verdicts={
                    str(unit.unit_id): {
                        "final_status": "review_blocked",
                        "confirmed_drawing_no": "",
                        "blocking_reasons": [reason],
                        "anomaly_flags": list(unit.anomaly_flags),
                    }
                    for unit in staged.units
                },
            )
            # 调用方继续使用同一裁决对象生成报告及决定是否执行落盘复核。
            # 同步 fail-closed 结果，避免上层仍按旧放行结论推进。
            original_verdict.__dict__.update(verdict.__dict__)

        # 1. 先持久化 S2 裁决检查点，支持写盘后/入库前崩溃的确定性对账恢复
        s2_checkpoint_path = staging_dir / "s2_verdict_checkpoint.json"
        s2_checkpoint_payload = {
            "agent_task_id": agent_task_id,
            "m3_task_id": staged.m3_task_id,
            "passed": verdict.passed,
            "outcome": verdict.outcome,
            "reviewer_id": verdict.reviewer_id,
            "needs_human_review": verdict.needs_human_review,
            "blocking_reasons": list(verdict.blocking_reasons),
            "findings": list(verdict.findings),
            "unit_verdicts": verdict.unit_verdicts,
        }
        s2_checkpoint_path.write_text(
            json.dumps(s2_checkpoint_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # 2. 若 S2 为整批失败/待对账（failed 或 needs_reconcile）：阻断全部确认落盘，锁定工作台状态为 review_blocked / needs_reconcile
        if verdict.outcome in ("failed", "needs_reconcile") or (
            not verdict.passed and verdict.outcome != "partial_blocked"
        ):
            blocked_status = (
                "needs_reconcile" if verdict.outcome == "needs_reconcile" else "review_blocked"
            )
            for u in staged.units:
                uv = verdict.unit_verdicts.get(u.unit_id) or {}
                u_reasons = list(uv.get("blocking_reasons") or []) or list(verdict.blocking_reasons)
                u.review_status = blocked_status
                u.confirmed_drawing_no = ""
                db_row = self.db.find_drawing_by_run_unit(agent_task_id, u.unit_id)
                if db_row is not None:
                    self.db.transition_drawing_s2_verdict(
                        int(db_row["id"]),
                        expected_version=int(db_row["version"]),
                        new_status=blocked_status,
                        confirmed_drawing_no="",
                        metadata_updates={
                            "s2_reviewed": False,
                            "s2_blocked": True,
                            "s2_outcome": verdict.outcome,
                            "s2_reviewer_id": verdict.reviewer_id,
                            "s2_blocking_reasons": u_reasons,
                            "anomaly_flags": list(u.anomaly_flags),
                            "recognition_evidence": u.recognition_evidence,
                        },
                    )
            self.task_manager.add_step(
                staged.m3_task_id,
                3,
                "产物落盘与账本提交器",
                skill_name="drawing-library-pipeline",
                tool_name="commit_final_outputs",
                status="failed",
                evidence={
                    "agent_task_id": agent_task_id,
                    "blocked_status": blocked_status,
                    "blocking_reasons": list(verdict.blocking_reasons),
                },
                output_summary=f"S2 阻断落盘，{len(staged.units)} 份单元锁定为 {blocked_status}",
            )
            self.task_manager.fail_task(
                staged.m3_task_id,
                f"S2 独立审校阻断 ({verdict.outcome}): {'; '.join(verdict.blocking_reasons[:3])}",
            )
            return SplitBatchResult(
                task_id=staged.m3_task_id,
                run_dir=str(run_dir),
                units=staged.units,
                anomalies=[
                    {
                        "unit_id": u.unit_id,
                        "source_file": u.source_file,
                        "split_location": u.split_location,
                        "review_status": blocked_status,
                        "blocking_reasons": list(
                            (verdict.unit_verdicts.get(u.unit_id) or {}).get("blocking_reasons")
                            or verdict.blocking_reasons
                        ),
                    }
                    for u in staged.units
                ],
                filtered_pages_or_layouts=staged.filtered_items,
                db_drawing_ids=list(staged.db_drawing_ids),
            )

        # 3. S2 放行或部分放行（completed / needs_human_review / partial_blocked）：按单元独立应用裁决并生成最终产物与 4 类清单
        blocking_by_uid: Dict[str, List[str]] = {}
        for u in staged.units:
            uv = verdict.unit_verdicts[u.unit_id]
            if uv:
                final_st = str(uv.get("final_status") or "pending_review")
                if final_st not in (
                    "auto_confirmed",
                    "pending_review",
                    "void",
                    "review_blocked",
                    "needs_reconcile",
                ):
                    final_st = "pending_review"
                u.review_status = final_st
                if final_st in ("auto_confirmed", "void"):
                    u.confirmed_drawing_no = str(uv.get("confirmed_drawing_no") or "")
                else:
                    u.confirmed_drawing_no = ""
                if final_st in ("review_blocked", "needs_reconcile"):
                    blocking_by_uid[u.unit_id] = list(uv.get("blocking_reasons") or []) or list(
                        verdict.blocking_reasons
                    )

                merged_flags = list(u.anomaly_flags)
                for fl in uv.get("anomaly_flags") or []:
                    if fl not in merged_flags:
                        merged_flags.append(fl)
                u.anomaly_flags = merged_flags
                u.is_duplicate = "duplicate_no" in merged_flags
                u.is_void = (final_st == "void") or ("void_drawing" in merged_flags)

                if not isinstance(u.recognition_evidence, dict):
                    u.recognition_evidence = {}
                if u.file_format.lower()=='pdf' and uv.get('independent_file_role') in ('pdf','countersign'):
                    u.recognition_evidence['is_countersigned']=uv['independent_file_role']=='countersign'
                    u.recognition_evidence['countersign_source']='independent_file_inspection'
                if "material_observations" in uv:
                    u.recognition_evidence["material_observations"] = uv["material_observations"]
                if "material_variants" in uv:
                    u.recognition_evidence["material_variants"] = uv["material_variants"]
                if "material_canonical_variants" in uv:
                    u.recognition_evidence["material_canonical_variants"] = uv["material_canonical_variants"]
                if "material_conflict" in uv:
                    u.recognition_evidence["material_conflict"] = bool(uv["material_conflict"])
                if "material_missing" in uv:
                    u.recognition_evidence["material_missing"] = bool(uv["material_missing"])
                if "extracted_material" in uv and uv["extracted_material"]:
                    u.recognition_evidence["extracted_material"] = uv["extracted_material"]
                if "independent_observation" in uv:
                    u.recognition_evidence["independent_observation"] = uv["independent_observation"]
                if "duplicate_role" in uv and uv["duplicate_role"]:
                    u.recognition_evidence["duplicate_role"] = uv["duplicate_role"]
                if "canonical_unit_id" in uv and uv["canonical_unit_id"]:
                    u.recognition_evidence["canonical_unit_id"] = uv["canonical_unit_id"]
                if "shadow_unit_ids" in uv:
                    u.recognition_evidence["shadow_unit_ids"] = uv["shadow_unit_ids"]

        batch_result = finalize_and_export_batch(
            staged.m3_task_id, run_dir, staged.units, staged.filtered_items
        )
        batch_result.db_drawing_ids = list(staged.db_drawing_ids)

        # 4. 登记 4 类清单与单元输出文件 SHA-256 副作用至 Agent 账本
        for label, artifact_path in (
            ("manifest_csv", batch_result.manifest_csv_path),
            ("recognition_json", batch_result.recognition_json_path),
            ("anomaly_report", batch_result.anomaly_report_path),
            ("sha256_manifest", batch_result.sha256_manifest_path),
        ):
            ap = Path(artifact_path)
            if ap.is_file():
                h = sha256_file(ap)
                self.ledger.record_effect(
                    task_id=agent_task_id,
                    step_id=agent_step_id,
                    effect_type=f"m3_{label}",
                    target_path=str(ap.resolve()),
                    before_hash="",
                    expected_hash=h,
                    after_hash=h,
                    commit_status=EffectCommitStatus.COMMITTED,
                )

        for u in batch_result.units:
            if u.output_file_path and Path(u.output_file_path).is_file():
                op = Path(u.output_file_path)
                oh = sha256_file(op)
                if oh != u.output_sha256:
                    raise AgentLedgerError(
                        "COMMIT_HASH_MISMATCH",
                        f"最终落盘图纸 {op.name} 哈希不一致: expected={u.output_sha256}, actual={oh}",
                    )
                self.ledger.record_effect(
                    task_id=agent_task_id,
                    step_id=agent_step_id,
                    effect_type="split_unit_output",
                    target_path=str(op.resolve()),
                    before_hash="",
                    expected_hash=oh,
                    after_hash=oh,
                    commit_status=EffectCommitStatus.COMMITTED,
                )

        # 崩溃测试钩子：文件已全部落盘写入，数据库尚未提交前中断
        if crash_before_db_commit:
            raise AgentLedgerError(
                "SIMULATED_CRASH_BEFORE_DB_COMMIT",
                "模拟文件落盘完成、数据库提交前的进程崩溃中断",
                details={"run_dir": str(run_dir), "agent_task_id": agent_task_id},
            )

        # 5. 按乐观锁版本推进 SQLite drawings 状态，并登记 audit_issues
        for u in batch_result.units:
            db_row = self.db.find_drawing_by_run_unit(agent_task_id, u.unit_id)
            if db_row is None:
                raise AgentLedgerError(
                    "DB_RECORD_MISSING",
                    f"未找到暂存图纸记录: agent_run_id={agent_task_id}, unit_id={u.unit_id}",
                )
            is_unit_blocked = u.review_status in ("review_blocked", "needs_reconcile")
            u_reasons = blocking_by_uid.get(u.unit_id, []) if is_unit_blocked else []
            self.db.transition_drawing_s2_verdict(
                int(db_row["id"]),
                expected_version=int(db_row["version"]),
                new_status=u.review_status,
                confirmed_drawing_no=u.confirmed_drawing_no,
                derived_file_path=u.output_file_path,
                derived_sha256=u.output_sha256,
                metadata_updates={
                    "candidates": [c.to_dict() for c in u.candidates],
                    "recognition_evidence": u.recognition_evidence,
                    "material_observations": u.recognition_evidence.get("material_observations", []),
                    "material_variants": u.recognition_evidence.get("material_variants", []),
                    "material_canonical_variants": u.recognition_evidence.get("material_canonical_variants", []),
                    "material_conflict": bool(u.recognition_evidence.get("material_conflict", False)),
                    "material_missing": bool(u.recognition_evidence.get("material_missing", False)),
                    "extracted_material": str(u.recognition_evidence.get("extracted_material", "")),
                    "anomaly_flags": list(u.anomaly_flags),
                    "is_void": u.is_void,
                    "is_frameless": u.is_frameless,
                    "is_duplicate": u.is_duplicate,
                    "integrity_ok": u.integrity_ok,
                    "error_message": u.error_message,
                    "s2_reviewed": not is_unit_blocked,
                    "s2_blocked": u.review_status == "review_blocked",
                    "s2_blocking_reasons": list(u_reasons),
                    "s2_reviewer_id": verdict.reviewer_id,
                    "s2_outcome": verdict.outcome,
                },
            )

            if is_unit_blocked:
                self.db.add_audit_issue(
                    library_id=library_id,
                    task_id=staged.m3_task_id,
                    issue_type="s2_review_blocked",
                    severity="critical",
                    drawing_no="",
                    description="; ".join(u_reasons)
                    or u.error_message
                    or f"图纸 {u.original_filename} [{u.split_location}] S2 独立审校阻断",
                    evidence_json=json.dumps(
                        {
                            "unit_id": u.unit_id,
                            "flags": u.anomaly_flags,
                            "blocking_reasons": u_reasons,
                        },
                        ensure_ascii=False,
                    ),
                )
            elif u.anomaly_flags or not u.integrity_ok:
                issue_type = u.anomaly_flags[0] if u.anomaly_flags else "corrupted_file"
                severity = (
                    "critical"
                    if not u.integrity_ok or "duplicate_no" in u.anomaly_flags
                    else "warning"
                )
                self.db.add_audit_issue(
                    library_id=library_id,
                    task_id=staged.m3_task_id,
                    issue_type=issue_type,
                    severity=severity,
                    drawing_no=u.confirmed_drawing_no,
                    description=u.error_message or format_issue_description(
                        f"图纸 {u.original_filename} [{u.split_location}] 触发异常: {', '.join(u.anomaly_flags)}"
                    ),
                    evidence_json=json.dumps(
                        {"unit_id": u.unit_id, "flags": u.anomaly_flags}, ensure_ascii=False
                    ),
                )

        passable_cnt = sum(
            1 for u in batch_result.units if u.review_status not in ("review_blocked", "needs_reconcile")
        )
        blocked_cnt = len(batch_result.units) - passable_cnt
        if verdict.outcome == "partial_blocked":
            step_summary = (
                f"S3 部分完成落盘、SHA-256 核验与台账推进（通过待审 {passable_cnt} 份，阻断 {blocked_cnt} 份）"
            )
            task_summary = (
                f"拆分与独立审校部分完成：通过待审 {passable_cnt} 份，阻断 {blocked_cnt} 份"
                "（已分别路由至 PendingReview 与 blocked）"
            )
        else:
            step_summary = f"S3 完成落盘、SHA-256 核验与台账推进（共 {len(batch_result.units)} 份）"
            task_summary = f"拆分与独立审校完成：{len(batch_result.units)} 份图纸，异常/待审 {len(batch_result.anomalies)} 项"

        self.ledger.commit_staged_effects(agent_task_id)
        self.task_manager.add_step(
            staged.m3_task_id,
            3,
            "产物落盘与账本提交器",
            skill_name="drawing-library-pipeline",
            tool_name="commit_final_outputs",
            status="completed",
            evidence={
                "agent_task_id": agent_task_id,
                "run_dir": str(run_dir),
                "units_count": len(batch_result.units),
                "passable_count": passable_cnt,
                "blocked_count": blocked_cnt,
                "anomalies_count": len(batch_result.anomalies),
                "manifest_csv": batch_result.manifest_csv_path,
            },
            output_summary=step_summary,
        )
        self.task_manager.complete_task(
            staged.m3_task_id,
            task_summary,
        )
        return batch_result

    def execute_m3_split_recognize(
        self,
        *,
        agent_task_id: str,
        agent_step_id: str,
        planned_files: List[Dict[str, Any]],
        library_id: int,
        source_name: str,
    ) -> SplitBatchResult:
        """向后兼容单步调用入口（仍保持 ai_provider=None 零外部 LLM 调用）。"""
        self.authorize_tool("m3_split_recognize")
        self.verify_inputs_unchanged(planned_files)
        pipeline = DrawingSplitPipeline(
            settings=self.settings,
            db=self.db,
            task_manager=self.task_manager,
            sandbox_manager=self.sandbox_manager,
            safety_guard=self.safety_guard,
            ai_provider=None,
            ocr_engine=self.ocr_engine,
        )
        input_paths = [item["path"] for item in planned_files]
        return pipeline.run_batch(
            input_paths,
            library_id=library_id,
            source_name=source_name,
            persist_to_db=True,
        )

    def emit_agent_report(
        self,
        *,
        agent_task_id: str,
        agent_step_id: str,
        report_dir: Path,
        report_payload: Dict[str, Any],
        markdown_text: str,
    ) -> Dict[str, str]:
        """受保护原子写入 JSON 与 Markdown 执行报告。"""
        self.authorize_tool("emit_agent_report")
        json_bytes = json.dumps(report_payload, ensure_ascii=False, indent=2).encode("utf-8")
        md_bytes = markdown_text.encode("utf-8")

        json_res = self.committer.commit_bytes(report_dir / "agent_execution_report.json", json_bytes)
        md_res = self.committer.commit_bytes(report_dir / "agent_execution_report.md", md_bytes)

        self.ledger.record_effect(
            task_id=agent_task_id,
            step_id=agent_step_id,
            effect_type="agent_report_json",
            target_path=json_res["target_path"],
            before_hash=json_res["before_hash"],
            expected_hash=json_res["expected_hash"],
            after_hash=json_res["after_hash"],
            commit_status=EffectCommitStatus.COMMITTED,
        )
        self.ledger.record_effect(
            task_id=agent_task_id,
            step_id=agent_step_id,
            effect_type="agent_report_md",
            target_path=md_res["target_path"],
            before_hash=md_res["before_hash"],
            expected_hash=md_res["expected_hash"],
            after_hash=md_res["after_hash"],
            commit_status=EffectCommitStatus.COMMITTED,
        )
        return {
            "report_json_path": json_res["target_path"],
            "report_md_path": md_res["target_path"],
            "report_sha256": json_res["after_hash"],
        }
