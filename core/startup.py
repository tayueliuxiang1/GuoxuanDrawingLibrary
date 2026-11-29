"""单向启动编排器（StartupOrchestrator）。

严格按 9 步次序启动系统：
1. 读取并校验配置（RuntimeManager，不静默回退生产）；
2. 签发不可变 RuntimeIdentity 与 RuntimeConfig；
3. 在构建任何 Qt 界面前隔离 QSettings（IniFormat + 独立目录）；
4. 构建 PathPolicy（默认拒绝白名单 + 重解析点检查）；
5. 初始化 AuditManager 并校验证审计链完整性；
6. 装配 OperationGateway；
7. 按运行模式执行数据库 SchemaManifest 检查或受控初始化；
8. 执行异常退出审计补偿与 RecoveryManager 受控恢复（禁止跨环境恢复）；
9. 装配 RuntimeServices 并返回不可变 RuntimeContext。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from core.audit import AuditManager
from core.config import ConfigManager, Settings
from core.gateway import OperationGateway
from core.path_policy import AccessMode, PathScope
from core.recovery import RecoveryManager
from core.runtime import (
    RuntimeConfig,
    RuntimeContext,
    RuntimeIdentity,
    RuntimeManager,
    RuntimeMode,
    RuntimeServices,
)


def configure_isolated_qsettings(qsettings_dir: Optional[Path]) -> None:
    """在任何 QSettings / MainWindow 构造前锁定 QSettings 为独立目录 INI 文件。"""
    if qsettings_dir is None:
        return
    from PySide6.QtCore import QSettings

    qsettings_dir.mkdir(parents=True, exist_ok=True)
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(qsettings_dir))


def create_app_qsettings(organization: str = "Guoxuan", application: str = "GuoxuanDrawingLibrary"):
    """按当前运行模式创建受控 QSettings（Windows 下两参构造会绕过 IniFormat，须显式传默认格式）。"""
    from PySide6.QtCore import QSettings

    return QSettings(QSettings.defaultFormat(), QSettings.Scope.UserScope, organization, application)


class StartupOrchestrator:
    """国轩图库统一启动编排器。"""

    @classmethod
    def bootstrap(
        cls,
        *,
        requested_mode: Optional[RuntimeMode] = None,
        explicit_data_root: Optional[str | Path] = None,
        explicit_db_path: Optional[str | Path] = None,
        explicit_sandbox_dir: Optional[str | Path] = None,
        explicit_logs_dir: Optional[str | Path] = None,
        project_root: Optional[str | Path] = None,
        maintenance_attestation: Optional[str | Path] = None,
        restore_target_dir: Optional[str | Path] = None,
        configure_qt: bool = True,
        run_recovery: bool = True,
    ) -> tuple[RuntimeContext, Settings, ConfigManager]:
        # Step 1 & 2: 身份解析与深度不可变配置冻结
        identity, config, settings, cfg_mgr = RuntimeManager.create_identity_and_config(
            requested_mode=requested_mode,
            explicit_data_root=explicit_data_root,
            explicit_db_path=explicit_db_path,
            explicit_sandbox_dir=explicit_sandbox_dir,
            explicit_logs_dir=explicit_logs_dir,
            project_root=project_root,
            maintenance_attestation=maintenance_attestation,
            restore_target_dir=restore_target_dir,
        )

        # Step 3: QSettings 隔离注入（须早于任何视图构造）
        if configure_qt and identity.use_isolated_qsettings and config.qsettings_path is not None:
            configure_isolated_qsettings(config.qsettings_path)

        # 测试模式下同步限定进程级 TEMP/TMP/AutoCAD 导出目录，避免误写宿主机系统临时目录
        if identity.is_isolated:
            temp_path = config.paths[PathScope.TEMP]
            autocad_export_path = config.paths[PathScope.AUTOCAD_EXPORT]
            temp_path.mkdir(parents=True, exist_ok=True)
            autocad_export_path.mkdir(parents=True, exist_ok=True)
            for k in ("TMP", "TEMP", "TMPDIR"):
                os.environ[k] = str(temp_path)
            os.environ["GDL_AUTOCAD_EXPORT_DIR"] = str(autocad_export_path)

        # Step 4: 构建 PathPolicy（逐级重解析点检查 & 默认拒绝策略）
        path_policy = RuntimeManager.build_path_policy(identity, config)

        # 仅对隔离测试区安全自动创建必需工作子目录；生产区不静默建未知目录
        if identity.is_isolated:
            for scope in (
                PathScope.LOGS,
                PathScope.TEMP,
                PathScope.AUTOCAD_EXPORT,
                PathScope.AUDIT,
                PathScope.SECTION_CACHE,
                PathScope.OCR_CACHE,
                PathScope.BACKUP,
                PathScope.PENDING_REVIEW,
                PathScope.OFFICIAL_LIBRARY,
            ):
                p = path_policy.authorize(config.paths[scope], scope=scope, access=AccessMode.WRITE).path
                p.mkdir(parents=True, exist_ok=True)

        # Step 5: 初始化双轨审计器并校验已有哈希链
        audit = AuditManager(identity, config, path_policy)
        audit.verify_chain()

        # Step 6: 装配六大受控操作网关
        gateway = OperationGateway.build(identity, config, path_policy, audit)

        # Step 7: 数据库 SchemaManifest 校验 / 受控建库（PRODUCTION 严格只读）
        gateway.db.initialize_or_verify()

        # Step 8: 异常退出审计补偿与统一受控恢复
        audit.reconcile_interrupted(gateway.db.manager)
        recovery = RecoveryManager(identity, config, path_policy, audit, gateway.db.manager)
        if run_recovery:
            from core.security import SafetyGuard

            guard = SafetyGuard(list(config.readonly_roots), path_policy=path_policy)
            recovery.recover_all(safety_guard=guard)

        # Step 9: 冻结 RuntimeServices 与 RuntimeContext
        services = RuntimeServices(
            path_policy=path_policy,
            audit_manager=audit,
            gateway=gateway,
            recovery_manager=recovery,
        )
        ctx = RuntimeContext(identity=identity, config=config, services=services)
        return ctx, settings, cfg_mgr
