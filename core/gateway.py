"""统一受控操作网关（OperationGateway）及六大子网关。

所有数据库、文件、Excel 工作簿、AutoCAD、外部子进程与备份恢复操作必须经过本网关，
统一执行 PathPolicy 权限检查、Win32 句柄身份确认及 AuditManager 双轨审计。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable, Optional, Sequence
import uuid

from core.audit import AuditManager
from core.hashing import sha256_file
from core.path_policy import AccessMode, PathPolicy, PathScope, PathSecurityError, inspect_handle_identity
from core.runtime import RuntimeConfig, RuntimeIdentity, RuntimeMode


class DatabaseGateway:
    """数据库访问网关：绑定当前运行域的 SQLite 连接与 SchemaManifest 核验。"""

    def __init__(
        self,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
        audit: AuditManager,
    ) -> None:
        self.identity = identity
        self.config = config
        self.path_policy = path_policy
        self.audit = audit

        from core.database import DatabaseManager

        db_path = self.path_policy.authorize(
            config.paths[PathScope.DATABASE], scope=PathScope.DATABASE, access=AccessMode.WRITE
            if identity.allow_production_write or identity.is_isolated or identity.allow_schema_migration
            else AccessMode.READ,
        ).path
        # 校验证明伴生 WAL / SHM 同样处于受控白名单域内
        self.path_policy.authorize(config.paths[PathScope.WAL], scope=PathScope.WAL, access=AccessMode.WRITE)
        self.path_policy.authorize(config.paths[PathScope.SHM], scope=PathScope.SHM, access=AccessMode.WRITE)
        backup_snapshots = (config.paths[PathScope.BACKUP] / "_db_snapshots").resolve()
        self.path_policy.authorize(backup_snapshots, scope=PathScope.BACKUP, access=AccessMode.WRITE)

        allow_auto_init = bool(identity.is_isolated or identity.allow_schema_migration)
        schema_sql = config.project_root / "database" / "schema.sql"
        if not schema_sql.is_file():
            from core.config import get_project_root

            schema_sql = get_project_root() / "database" / "schema.sql"
        self.manager = DatabaseManager(
            db_path,
            schema_path=schema_sql,
            backup_dir=backup_snapshots,
            allow_auto_schema_init=allow_auto_init,
            schema_manifest_path=config.schema_manifest_path,
        )

    def initialize_or_verify(self) -> dict[str, Any]:
        """根据当前运行模式执行只读 SchemaManifest 检查或受控建库。"""
        if self.identity.mode == RuntimeMode.PRODUCTION:
            self.manager.check_production_schema()
            return {"action": "verified_readonly", "mode": self.identity.mode.value}
        if self.identity.mode == RuntimeMode.MAINTENANCE:
            if not self.identity.allow_schema_migration:
                raise PermissionError("MAINTENANCE 模式缺少人工审批凭据")
            self.manager.initialize(production=False)
            return {"action": "maintenance_migrated", "mode": self.identity.mode.value}
        self.manager.initialize(production=False)
        return {"action": "isolated_initialized", "mode": self.identity.mode.value}


class FileGateway:
    """受控文件网关：提供路径白名单、句柄核验、同卷原子移动与双轨审计。"""

    def __init__(
        self,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
        audit: AuditManager,
    ) -> None:
        self.identity = identity
        self.config = config
        self.path_policy = path_policy
        self.audit = audit

    def move_no_replace(
        self,
        src: str | Path,
        dst: str | Path,
        *,
        src_scope: PathScope = PathScope.PENDING_REVIEW,
        dst_scope: PathScope = PathScope.OFFICIAL_LIBRARY,
        transaction_id: str = "",
    ) -> Path:
        auth_src = self.path_policy.authorize(src, scope=src_scope, access=AccessMode.DELETE, must_exist=True)
        auth_dst = self.path_policy.authorize(dst, scope=dst_scope, access=AccessMode.WRITE)
        auth_dst.path.parent.mkdir(parents=True, exist_ok=True)
        self.path_policy.assert_same_volume(auth_src.path, auth_dst.path.parent)

        before_hash = sha256_file(auth_src.path)
        op_id = self.audit.begin(
            operation_type="file_move",
            source_path=str(auth_src.path),
            target_path=str(auth_dst.path),
            sha256_before=before_hash,
            transaction_id=transaction_id,
        )
        try:
            from core.admission import move_no_replace as _native_move

            _native_move(auth_src.path, auth_dst.path)
            after_hash = sha256_file(auth_dst.path)
            if after_hash != before_hash:
                raise OSError("原子移动后文件内容哈希发生改变")
            self.audit.finish(
                op_id,
                operation_type="file_move",
                status="committed",
                source_path=str(auth_src.path),
                target_path=str(auth_dst.path),
                sha256_before=before_hash,
                sha256_after=after_hash,
                transaction_id=transaction_id,
            )
            return auth_dst.path
        except Exception:
            self.audit.finish(
                op_id,
                operation_type="file_move",
                status="failed",
                source_path=str(auth_src.path),
                target_path=str(auth_dst.path),
                sha256_before=before_hash,
                transaction_id=transaction_id,
            )
            raise

    def copy_file(
        self,
        src: str | Path,
        dst: str | Path,
        *,
        src_scope: PathScope = PathScope.DRAWING_SOURCE,
        dst_scope: PathScope = PathScope.TEMP,
        transaction_id: str = "",
    ) -> Path:
        auth_src = self.path_policy.authorize(src, scope=src_scope, access=AccessMode.READ, must_exist=True)
        auth_dst = self.path_policy.authorize(dst, scope=dst_scope, access=AccessMode.WRITE)
        auth_dst.path.parent.mkdir(parents=True, exist_ok=True)
        before_hash = sha256_file(auth_src.path)
        op_id = self.audit.begin(
            operation_type="file_copy",
            source_path=str(auth_src.path),
            target_path=str(auth_dst.path),
            sha256_before=before_hash,
            transaction_id=transaction_id,
        )
        try:
            shutil.copy2(auth_src.path, auth_dst.path)
            after_hash = sha256_file(auth_dst.path)
            if after_hash != before_hash:
                raise OSError("复制后校验哈希不一致")
            self.audit.finish(
                op_id,
                operation_type="file_copy",
                status="committed",
                source_path=str(auth_src.path),
                target_path=str(auth_dst.path),
                sha256_before=before_hash,
                sha256_after=after_hash,
                transaction_id=transaction_id,
            )
            return auth_dst.path
        except Exception:
            self.audit.finish(
                op_id,
                operation_type="file_copy",
                status="failed",
                source_path=str(auth_src.path),
                target_path=str(auth_dst.path),
                sha256_before=before_hash,
                transaction_id=transaction_id,
            )
            raise

    def atomic_write_bytes(
        self,
        dst: str | Path,
        data: bytes,
        *,
        scope: PathScope,
        transaction_id: str = "",
    ) -> Path:
        auth_dst = self.path_policy.authorize(dst, scope=scope, access=AccessMode.WRITE)
        auth_dst.path.parent.mkdir(parents=True, exist_ok=True)
        before_hash = sha256_file(auth_dst.path) if auth_dst.path.is_file() else ""
        op_id = self.audit.begin(
            operation_type="file_write",
            target_path=str(auth_dst.path),
            sha256_before=before_hash,
            transaction_id=transaction_id,
        )
        tmp = auth_dst.path.with_name(f".{auth_dst.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, auth_dst.path)
            after_hash = sha256_file(auth_dst.path)
            self.audit.finish(
                op_id,
                operation_type="file_write",
                status="committed",
                target_path=str(auth_dst.path),
                sha256_before=before_hash,
                sha256_after=after_hash,
                transaction_id=transaction_id,
            )
            return auth_dst.path
        except Exception:
            tmp.unlink(missing_ok=True)
            self.audit.finish(
                op_id,
                operation_type="file_write",
                status="failed",
                target_path=str(auth_dst.path),
                sha256_before=before_hash,
                transaction_id=transaction_id,
            )
            raise

    def safe_unlink(
        self,
        target: str | Path,
        *,
        scope: PathScope,
        expected_sha256: Optional[str] = None,
        transaction_id: str = "",
    ) -> None:
        auth = self.path_policy.authorize(target, scope=scope, access=AccessMode.DELETE, must_exist=True)
        before_ident = inspect_handle_identity(auth.path, follow_reparse=False)
        before_hash = sha256_file(auth.path)
        if expected_sha256 and before_hash != expected_sha256:
            raise PathSecurityError(f"删除拦截：文件内容与预期指纹不一致 -> {auth.path}")
        if before_ident and auth.identity and before_ident.disk_key != auth.identity.disk_key:
            raise PathSecurityError(f"TOCTOU 拦截：文件底层 FileID 在校验后发生变化 -> {auth.path}")
        op_id = self.audit.begin(
            operation_type="file_delete",
            target_path=str(auth.path),
            sha256_before=before_hash,
            transaction_id=transaction_id,
        )
        try:
            auth.path.unlink()
            self.audit.finish(
                op_id,
                operation_type="file_delete",
                status="committed",
                target_path=str(auth.path),
                sha256_before=before_hash,
                transaction_id=transaction_id,
            )
        except Exception:
            self.audit.finish(
                op_id,
                operation_type="file_delete",
                status="failed",
                target_path=str(auth.path),
                sha256_before=before_hash,
                transaction_id=transaction_id,
            )
            raise


class WorkbookGateway:
    """Excel / CSV 工作簿网关：隔离交互会话写回与跨表补数导出。"""

    def __init__(
        self,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
        audit: AuditManager,
    ) -> None:
        self.identity = identity
        self.config = config
        self.path_policy = path_policy
        self.audit = audit

    def authorize_workbook_read(self, path: str | Path) -> Path:
        return self.path_policy.authorize(
            path, scope=PathScope.EXCEL_LEDGER, access=AccessMode.READ, must_exist=True
        ).path

    def authorize_workbook_write(self, path: str | Path) -> Path:
        return self.path_policy.authorize(path, scope=PathScope.EXCEL_LEDGER, access=AccessMode.WRITE).path

    def execute_cross_fill(self, target_path: str | Path, output_path: str | Path, runner: Callable[..., Any], **kwargs: Any) -> dict[str, Any]:
        src = self.authorize_workbook_read(target_path)
        dst = self.authorize_workbook_write(output_path)
        before_hash = sha256_file(dst) if dst.is_file() else sha256_file(src)
        op_id = self.audit.begin(
            operation_type="excel_cross_fill",
            source_path=str(src),
            target_path=str(dst),
            sha256_before=before_hash,
        )
        try:
            res = runner(target_path=src, output_path=dst, **kwargs)
            after_hash = sha256_file(dst) if dst.is_file() else ""
            self.audit.finish(
                op_id,
                operation_type="excel_cross_fill",
                status="committed",
                source_path=str(src),
                target_path=str(dst),
                sha256_before=before_hash,
                sha256_after=after_hash,
            )
            return res
        except Exception:
            self.audit.finish(
                op_id,
                operation_type="excel_cross_fill",
                status="failed",
                source_path=str(src),
                target_path=str(dst),
                sha256_before=before_hash,
            )
            raise


class CADGateway:
    """AutoCAD / DXF 网关：强制把临时工作目录锁定到当前环境的 AUTOCAD_EXPORT 域。"""

    def __init__(
        self,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
        audit: AuditManager,
    ) -> None:
        self.identity = identity
        self.config = config
        self.path_policy = path_policy
        self.audit = audit

    def get_export_root(self) -> Path:
        auth = self.path_policy.authorize(
            self.config.paths[PathScope.AUTOCAD_EXPORT],
            scope=PathScope.AUTOCAD_EXPORT,
            access=AccessMode.WRITE,
        )
        auth.path.mkdir(parents=True, exist_ok=True)
        return auth.path

    def create_runner(self, cad_config: Any):
        from modules.autocad_bridge import AcCoreConsoleRunner

        return AcCoreConsoleRunner(cad_config, base_temp_dir=self.get_export_root())


class ProcessGateway:
    """外部子进程网关：强制继承隔离环境并阻断测试模式启动生产同步脚本。"""

    def __init__(
        self,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
        audit: AuditManager,
    ) -> None:
        self.identity = identity
        self.config = config
        self.path_policy = path_policy
        self.audit = audit

    def build_child_env(self, overrides: Optional[dict[str, str]] = None) -> dict[str, str]:
        env = dict(os.environ)
        env["GDL_RUNTIME_MODE"] = self.identity.mode.value
        env["GDL_DATA_ROOT"] = str(self.config.data_root)
        env["GDL_DB_PATH"] = str(self.config.paths[PathScope.DATABASE])
        sandbox_dir = str(self.config.paths[PathScope.DRAWING_OUTPUT].parent)
        env["GDL_SANDBOX_DIR"] = sandbox_dir
        temp_dir = str(self.config.paths[PathScope.TEMP])
        Path(temp_dir).mkdir(parents=True, exist_ok=True)
        for k in ("TMP", "TEMP", "TMPDIR"):
            env[k] = temp_dir
        if self.identity.is_isolated:
            repo_root = self.config.project_root
            bootstrap = repo_root / "tests" / "_sqlite_bootstrap"
            if bootstrap.is_dir():
                parts = [str(bootstrap), str(repo_root)]
                if env.get("PYTHONPATH"):
                    parts.append(env["PYTHONPATH"])
                env["PYTHONPATH"] = os.pathsep.join(parts)
            if "GDL_TEST_SQLITE_BOUNDARY" not in env:
                protected = [str(p) for p in self.config.denied_roots]
                env["GDL_TEST_SQLITE_BOUNDARY"] = json.dumps(
                    {"root": str(self.config.data_root), "protected": protected}, ensure_ascii=False
                )
        if overrides:
            env.update(overrides)
        return env

    def popen(self, cmd: Sequence[str], *, scope: Optional[PathScope] = None, **kwargs: Any) -> subprocess.Popen:
        if scope == PathScope.HTML_SYNC and not self.identity.allow_html_sync:
            raise PermissionError(f"运行模式 {self.identity.mode.value} 禁止拉起 HTML 同步进程")
        if scope is not None and cmd:
            self.path_policy.authorize(cmd[0], scope=scope, access=AccessMode.EXECUTE)
        env = kwargs.pop("env", None) or self.build_child_env()
        op_id = self.audit.begin(
            operation_type="process_spawn",
            target_path=" ".join(str(c) for c in cmd[:3]),
        )
        try:
            proc = subprocess.Popen(list(cmd), env=env, **kwargs)
            self.audit.finish(
                op_id,
                operation_type="process_spawn",
                status="committed",
                target_path=f"pid={proc.pid}",
            )
            return proc
        except Exception:
            self.audit.finish(
                op_id,
                operation_type="process_spawn",
                status="failed",
                target_path=" ".join(str(c) for c in cmd[:3]),
            )
            raise


class BackupGateway:
    """备份与受控恢复网关：校验权限边界与跨环境拒止。"""

    def __init__(
        self,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
        audit: AuditManager,
        db_gateway: DatabaseGateway,
    ) -> None:
        self.identity = identity
        self.config = config
        self.path_policy = path_policy
        self.audit = audit
        self.db_gateway = db_gateway

    def create_backup(self, destination: str | Path, progress: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
        from core.library_backup import LibraryBackupService
        from core.security import SafetyGuard

        auth_dst = self.path_policy.authorize(destination, scope=PathScope.BACKUP, access=AccessMode.WRITE)
        op_id = self.audit.begin(operation_type="library_backup", target_path=str(auth_dst.path))
        service = LibraryBackupService(
            self.db_gateway.manager,
            official=self.config.paths[PathScope.OFFICIAL_LIBRARY],
            pending=self.config.paths[PathScope.PENDING_REVIEW],
            sandbox=self.config.paths[PathScope.DRAWING_OUTPUT].parent,
            logs=self.config.paths[PathScope.LOGS],
            guard=SafetyGuard(list(self.config.readonly_roots), path_policy=self.path_policy),
        )
        try:
            res = service.create(auth_dst.path, progress=progress)
            self.audit.finish(
                op_id,
                operation_type="library_backup",
                status="committed",
                target_path=str(res.get("backup_dir", "")),
                sha256_after=str(res.get("database_sha256", "")),
            )
            return res
        except Exception:
            self.audit.finish(op_id, operation_type="library_backup", status="failed", target_path=str(auth_dst.path))
            raise

    def restore_backup(
        self,
        bundle: str | Path,
        destination: str | Path,
        progress: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        from core.library_backup import LibraryBackupService

        if not self.identity.allow_restore:
            raise PermissionError(f"当前运行模式 {self.identity.mode.value} 未获 RESTORE 恢复授权")
        auth_bundle = self.path_policy.authorize(bundle, scope=PathScope.BACKUP, access=AccessMode.READ, must_exist=True)
        auth_dst = self.path_policy.authorize(destination, scope=PathScope.RESTORE, access=AccessMode.WRITE)
        op_id = self.audit.begin(
            operation_type="library_restore",
            source_path=str(auth_bundle.path),
            target_path=str(auth_dst.path),
        )
        try:
            res = LibraryBackupService.restore_to(
                auth_bundle.path,
                auth_dst.path,
                progress=progress,
                protected_roots=self.config.denied_roots + self.config.readonly_roots + (
                    self.config.paths[PathScope.OFFICIAL_LIBRARY],
                    self.config.paths[PathScope.PENDING_REVIEW],
                    self.config.paths[PathScope.DATABASE].parent,
                ),
            )
            self.audit.finish(
                op_id,
                operation_type="library_restore",
                status="committed",
                source_path=str(auth_bundle.path),
                target_path=str(auth_dst.path),
            )
            return res
        except Exception:
            self.audit.finish(
                op_id,
                operation_type="library_restore",
                status="failed",
                source_path=str(auth_bundle.path),
                target_path=str(auth_dst.path),
            )
            raise


@dataclass(frozen=True)
class OperationGateway:
    db: DatabaseGateway
    files: FileGateway
    workbooks: WorkbookGateway
    cad: CADGateway
    processes: ProcessGateway
    backups: BackupGateway

    @classmethod
    def build(
        cls,
        identity: RuntimeIdentity,
        config: RuntimeConfig,
        path_policy: PathPolicy,
        audit: AuditManager,
    ) -> "OperationGateway":
        db_gw = DatabaseGateway(identity, config, path_policy, audit)
        return cls(
            db=db_gw,
            files=FileGateway(identity, config, path_policy, audit),
            workbooks=WorkbookGateway(identity, config, path_policy, audit),
            cad=CADGateway(identity, config, path_policy, audit),
            processes=ProcessGateway(identity, config, path_policy, audit),
            backups=BackupGateway(identity, config, path_policy, audit, db_gw),
        )
