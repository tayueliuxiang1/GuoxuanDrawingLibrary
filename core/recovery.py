"""统一事务恢复协调器（RecoveryManager）。

职责：
1. 保留并协调既有 6 类原生业务状态机（正式入库、Excel 发布、作废清理、驳回清理、版本替换、DB 恢复），
   不强行推翻经过验证的事务提交顺序。
2. 强制执行跨运行环境拒止（CrossEnvironmentRecoveryError）：
   - 任何带其他 runtime_mode 或其他数据根指纹的事务日志严禁自动恢复；
   - 缺少环境身份的旧格式历史未决事务日志禁止自动恢复，须保留现场并转入人工核验。
3. 明确检测 Excel COM、文件系统与 SQLite 之间的不一致状态并按需标记 needs_reconcile。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Optional

from core.audit import AuditManager
from core.path_policy import AccessMode, PathPolicy, PathScope
from core.runtime import RuntimeConfig, RuntimeIdentity


class CrossEnvironmentRecoveryError(RuntimeError):
    """检测到跨运行环境事务日志或缺少环境身份的未知事务日志时阻断恢复。"""


def compute_data_root_fingerprint(data_root: Path) -> str:
    return hashlib.sha256(str(Path(data_root).resolve(strict=False)).casefold().encode("utf-8")).hexdigest()


class RecoveryManager:
    """统一事务恢复与环境归属验证器。"""

    def __init__(
        self,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
        audit: AuditManager,
        db_manager: Any,
    ) -> None:
        self.identity = identity
        self.config = config
        self.path_policy = path_policy
        self.audit = audit
        self.db = db_manager
        self.data_root_fingerprint = compute_data_root_fingerprint(config.data_root)

    def verify_journal_ownership(self, plan: dict[str, Any], *, source_label: str) -> None:
        """核验未完事务日志的 runtime_mode 与 data_root 指纹；缺失或跨环境一律拒绝自动恢复。"""
        plan_mode = str(plan.get("runtime_mode") or "").strip()
        if not plan_mode:
            raise CrossEnvironmentRecoveryError(
                f"拒绝自动恢复未绑定运行环境身份的历史未决事务 ({source_label})，请人工核验现场"
            )
        if plan_mode != self.identity.mode.value:
            raise CrossEnvironmentRecoveryError(
                f"拒绝跨环境事务恢复 ({source_label}): 日志属于 {plan_mode}，当前为 {self.identity.mode.value}"
            )
        plan_fp = str(plan.get("data_root_fingerprint") or "").strip()
        if plan_fp and plan_fp != self.data_root_fingerprint:
            raise CrossEnvironmentRecoveryError(
                f"拒绝跨数据根事务恢复 ({source_label}): 数据根指纹不匹配"
            )
        plan_db = str(plan.get("database") or "").strip()
        expected_db = str(self.config.paths[PathScope.DATABASE].resolve())
        if plan_db and Path(plan_db).resolve(strict=False) != Path(expected_db):
            raise CrossEnvironmentRecoveryError(
                f"拒绝跨数据库事务恢复 ({source_label}): {plan_db} != {expected_db}"
            )

    def _precheck_pending_journals(self) -> list[dict[str, Any]]:
        """在执行任何实际文件移动前，预先扫描所有未完成事务日志并校验环境归属。"""
        blocked: list[dict[str, Any]] = []
        journal_dir = self.config.paths[PathScope.ADMISSION_JOURNAL]
        if journal_dir.is_dir():
            for jp in sorted(journal_dir.glob("*.json")):
                try:
                    plan = json.loads(jp.read_text(encoding="utf-8"))
                except Exception as exc:
                    raise CrossEnvironmentRecoveryError(f"事务日志损坏 ({jp.name}): {exc}") from exc
                state = str(plan.get("state") or "")
                if state in {"committed", "rolled_back"}:
                    continue
                if state == "needs_reconcile":
                    raise CrossEnvironmentRecoveryError(
                        f"存在待人工核验事务 ({jp.name})，系统已冻结写入以保留现场"
                    )
                self.verify_journal_ownership(plan, source_label=jp.name)
                blocked.append({"kind": "admission", "path": str(jp), "state": state})

        cleanup_dir = self.config.paths[PathScope.REJECTED_CLEANUP]
        if cleanup_dir.is_dir():
            for op in sorted(cleanup_dir.glob("*/operation.json")):
                try:
                    plan = json.loads(op.read_text(encoding="utf-8"))
                except Exception as exc:
                    raise CrossEnvironmentRecoveryError(f"清理日志损坏 ({op.parent.name}): {exc}") from exc
                state = str(plan.get("state") or "")
                if state in {"purged", "rolled_back"}:
                    continue
                if state in {"needs_restore", "needs_reconcile"}:
                    raise CrossEnvironmentRecoveryError(
                        f"存在待人工核验清理事务 ({op.parent.name})，系统已保留隔离文件"
                    )
                self.verify_journal_ownership(plan, source_label=str(op.relative_to(cleanup_dir)))
                blocked.append({"kind": "cleanup", "path": str(op), "state": state})
        return blocked

    def recover_all(self, *, safety_guard: Optional[Any] = None) -> dict[str, Any]:
        """协调执行启动期受控恢复：先跨环境鉴权，再按安全次序恢复清理与入库事务。"""
        from core.admission import AdmissionService
        from core.rejected_cleanup import RejectedCleanupService

        official = self.path_policy.authorize(
            self.config.paths[PathScope.OFFICIAL_LIBRARY], scope=PathScope.OFFICIAL_LIBRARY, access=AccessMode.WRITE
        ).path
        pending = self.path_policy.authorize(
            self.config.paths[PathScope.PENDING_REVIEW], scope=PathScope.PENDING_REVIEW, access=AccessMode.WRITE
        ).path
        sandbox = self.path_policy.authorize(
            self.config.paths[PathScope.DRAWING_OUTPUT].parent, scope=PathScope.DRAWING_OUTPUT, access=AccessMode.WRITE
        ).path

        pending_before = self._precheck_pending_journals()
        op_id = self.audit.begin(
            operation_type="startup_recovery",
            target_path=str(self.config.paths[PathScope.DATABASE]),
            transaction_id=f"pending:{len(pending_before)}",
        )
        try:
            cleanup_svc = RejectedCleanupService(self.db, sandbox, pending, official, safety_guard)
            pending_cleanup_files = cleanup_svc.recover()
            admission_svc = AdmissionService(self.db, safety_guard)
            recovered_admissions = admission_svc.recover(official, pending)
            res = {
                "pending_cleanup_files": pending_cleanup_files,
                "recovered_admissions": recovered_admissions,
                "checked_pending_journals": len(pending_before),
            }
            self.audit.finish(
                op_id,
                operation_type="startup_recovery",
                status="committed",
                target_path=str(self.config.paths[PathScope.DATABASE]),
                transaction_id=f"recovered:{len(recovered_admissions)}",
            )
            return res
        except Exception:
            self.audit.finish(
                op_id,
                operation_type="startup_recovery",
                status="failed",
                target_path=str(self.config.paths[PathScope.DATABASE]),
            )
            raise
