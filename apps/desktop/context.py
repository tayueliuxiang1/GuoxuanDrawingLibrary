"""桌面应用核心上下文装配容器（已接通 StartupOrchestrator 与 RuntimeContext 统一隔离体系）。"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from core.agent import LocalFirstDrawingAgent
from core.ai import CostTracker, DeepSeekProvider
from core.logger import JsonLineLogger, setup_logging
from core.path_policy import AccessMode, PathScope
from core.rejected_cleanup import RejectedCleanupService
from core.runtime import RuntimeContext, RuntimeMode
from core.sandbox_manager import SandboxManager
from core.security import BackupManager, SafetyGuard
from core.skills_loader import SkillsLoader
from core.startup import StartupOrchestrator
from core.task_manager import TaskManager
from modules.golden_validator import GoldenDatasetValidator


class AppContext:
    """国轩图库管理系统桌面端运行时服务容器（基于不可变 RuntimeContext 构建）。"""

    def __init__(
        self,
        project_root: Optional[Path] = None,
        *,
        db_path: Optional[str | Path] = None,
        sandbox_dir: Optional[str | Path] = None,
        logs_dir: Optional[str | Path] = None,
        mode: Optional[RuntimeMode] = None,
        data_root: Optional[str | Path] = None,
        maintenance_attestation: Optional[str | Path] = None,
        restore_target_dir: Optional[str | Path] = None,
    ) -> None:
        runtime_ctx, settings, config_manager = StartupOrchestrator.bootstrap(
            requested_mode=mode,
            explicit_data_root=data_root,
            explicit_db_path=db_path,
            explicit_sandbox_dir=sandbox_dir,
            explicit_logs_dir=logs_dir,
            project_root=project_root,
            maintenance_attestation=maintenance_attestation,
            restore_target_dir=restore_target_dir,
            configure_qt=True,
            run_recovery=False,
        )
        self.runtime: RuntimeContext = runtime_ctx
        self.config_manager = config_manager
        self.settings = settings
        self.project_root: Path = runtime_ctx.config.project_root

        # 只读暴露核心路径属性（真实隔离状态由 runtime.config 不可变持有）
        self.original_dir = self.config_manager.resolve_path(self.settings.paths.original_dataset)
        self.golden_dir = self.config_manager.resolve_path(self.settings.paths.golden_dataset)
        self.production_dir = self.config_manager.resolve_path(self.settings.paths.production)
        self.skills_dir = self.config_manager.resolve_path(self.settings.paths.skills)

        self.db_path = runtime_ctx.config.paths[PathScope.DATABASE]
        self.sandbox_dir = runtime_ctx.config.paths[PathScope.DRAWING_OUTPUT].parent
        self.logs_dir = runtime_ctx.config.paths[PathScope.LOGS]
        self.backups_dir = runtime_ctx.config.paths[PathScope.BACKUP]
        self._pending_review_dir = runtime_ctx.config.paths[PathScope.PENDING_REVIEW]
        self._official_library_dir = runtime_ctx.config.paths[PathScope.OFFICIAL_LIBRARY]
        self.is_isolated_db = runtime_ctx.identity.is_isolated

        # 日志系统
        self.logger: logging.Logger = setup_logging(self.logs_dir)
        self.event_logger = JsonLineLogger(self.logs_dir / "gdl_events.jsonl")

        # 数据库与统一网关/策略
        self.db = runtime_ctx.db
        self.path_policy = runtime_ctx.services.path_policy
        self.audit_manager = runtime_ctx.services.audit_manager
        self.gateway = runtime_ctx.services.gateway
        self.recovery_manager = runtime_ctx.services.recovery_manager
        self.task_manager = TaskManager(self.db)

        # 安全守卫与统一启动恢复
        protected_roots = list(runtime_ctx.config.readonly_roots)
        if self.is_isolated_db:
            protected_roots.extend(runtime_ctx.config.denied_roots)
        self.safety_guard = SafetyGuard(protected_roots, path_policy=self.path_policy)
        self.rejected_cleanup = RejectedCleanupService(
            self.db,
            self.sandbox_dir,
            self._pending_review_dir,
            self._official_library_dir,
            self.safety_guard,
        )
        recovery_summary = self.recovery_manager.recover_all(safety_guard=self.safety_guard)
        self.rejected_cleanup_pending_files = recovery_summary["pending_cleanup_files"]
        self.admission_recovery = recovery_summary["recovered_admissions"]
        self.backup_manager = BackupManager(
            self.backups_dir, self.db, safety_guard=self.safety_guard
        )

        # AI 服务与预算监控
        self.cost_tracker = CostTracker(
            self.db, monthly_budget_usd=self.settings.ai.monthly_budget_usd
        )
        self.ai_provider = DeepSeekProvider(
            config=self.settings.ai,
            api_key=self.config_manager.get_deepseek_api_key(),
            cost_tracker=self.cost_tracker,
        )

        # Skills 与 Sandbox / Golden 校验
        self.skills_loader = SkillsLoader(self.skills_dir)
        self.sandbox_manager = SandboxManager(
            self.sandbox_dir, self.production_dir, self.golden_dir, self.db
        )
        self.golden_validator = GoldenDatasetValidator(self.golden_dir)

        # 阶段 1 Local-First Agent 与独立审校器
        self.agent = LocalFirstDrawingAgent(
            settings=self.settings,
            db=self.db,
            task_manager=self.task_manager,
            sandbox_manager=self.sandbox_manager,
            safety_guard=self.safety_guard,
        )

        self.active_library_id: Optional[int] = None
        self._ensure_default_library_if_empty()

    @property
    def pending_review_dir(self) -> Path:
        return self._pending_review_dir

    @pending_review_dir.setter
    def pending_review_dir(self, value: str | Path) -> None:
        candidate = Path(value).expanduser().resolve()
        if candidate == self._pending_review_dir:
            return
        if not self.is_isolated_db and hasattr(self, "safety_guard") and hasattr(self, "path_policy"):
            self.safety_guard.assert_writable(candidate, operation="configure_pending_review")
            self.path_policy.authorize_runtime_scope_root(PathScope.PENDING_REVIEW, candidate)
        self.path_policy.authorize(candidate, scope=PathScope.PENDING_REVIEW, access=AccessMode.WRITE)
        self._pending_review_dir = candidate
        if hasattr(self, "rejected_cleanup"):
            self.rejected_cleanup.pending_dir = candidate

    @property
    def official_library_dir(self) -> Path:
        return self._official_library_dir

    @official_library_dir.setter
    def official_library_dir(self, value: str | Path) -> None:
        candidate = Path(value).expanduser().resolve()
        if candidate == self._official_library_dir:
            return
        if not self.is_isolated_db and hasattr(self, "safety_guard") and hasattr(self, "path_policy"):
            self.safety_guard.assert_writable(candidate, operation="configure_official_library")
            self.path_policy.authorize_runtime_scope_root(PathScope.OFFICIAL_LIBRARY, candidate)
        self.path_policy.authorize(candidate, scope=PathScope.OFFICIAL_LIBRARY, access=AccessMode.WRITE)
        self._official_library_dir = candidate
        if hasattr(self, "rejected_cleanup"):
            self.rejected_cleanup.official = candidate

    def _ensure_default_library_if_empty(self) -> None:
        libs = self.db.list_libraries(active_only=True)
        if not libs:
            default_root = (
                str(self.runtime.config.data_root)
                if self.is_isolated_db
                else (self.settings.app.data_root or str(self.project_root))
            )
            lib_id = self.db.create_library(
                code="GX-MAIN",
                name="国轩型材图库",
                root_path=default_root,
                description="系统初始化创建的默认工程图库上下文，可新建或切换其他图库。",
            )
            self.active_library_id = lib_id
        else:
            # 覆盖安装后的既有库保留原 ID/数据，只把默认图库显示名升级为新名称。
            main = libs[0]
            if str(main.get("code") or "") == "GX-MAIN" and main.get("name") != "国轩型材图库":
                self.db.rename_library(int(main["id"]), "国轩型材图库", expected_code="GX-MAIN")
            self.active_library_id = main["id"]

    def emit_event(
        self,
        event_type: str,
        message: str,
        *,
        level: str = "INFO",
        task_id: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        """写入结构化事件；日志写入失败只降级告警，不影响业务流程。"""
        try:
            self.event_logger.emit(
                event_type,
                message,
                level=level,
                task_id=task_id,
                extra=extra,
            )
        except Exception as exc:
            self.logger.warning("结构化事件写入失败 event_type=%s: %s", event_type, exc)

    def reload_ai_provider(self) -> None:
        self.settings = self.config_manager.load()
        self.cost_tracker.monthly_budget_usd = self.settings.ai.monthly_budget_usd
        self.ai_provider = DeepSeekProvider(
            config=self.settings.ai,
            api_key=self.config_manager.get_deepseek_api_key(),
            cost_tracker=self.cost_tracker,
        )
