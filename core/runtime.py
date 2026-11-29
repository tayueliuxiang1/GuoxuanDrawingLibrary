"""统一运行环境身份管理、深度不可变 RuntimeContext 与特权模式审批校验模块。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Mapping, Optional
import uuid

from core.config import ConfigManager, Settings, get_project_root
from core.path_policy import PathPolicy, PathScope, collect_protected_identities

if TYPE_CHECKING:
    from core.audit import AuditManager
    from core.database import DatabaseManager
    from core.gateway import OperationGateway
    from core.recovery import RecoveryManager


class RuntimeMode(str, Enum):
    PRODUCTION = "PRODUCTION"
    LOCAL_TEST = "LOCAL_TEST"
    VM_TEST = "VM_TEST"
    MAINTENANCE = "MAINTENANCE"
    RESTORE = "RESTORE"


class RuntimeConfigError(RuntimeError):
    """运行环境配置缺失、冲突或解析失败（严禁回退生产）。"""


class PrivilegeAuthorizationError(PermissionError):
    """试图在缺乏人工独立审批凭据的情况下进入特权模式时抛出。"""


_ALLOWED_ATTESTATION_APPROVERS = ("human_owner",)


@dataclass(frozen=True)
class RuntimeIdentity:
    """不可变进程运行身份（进程级只签发一次）。"""

    runtime_id: str
    mode: RuntimeMode
    started_at: str
    actor: str
    machine_name: str
    is_isolated: bool
    allow_production_write: bool
    allow_schema_migration: bool
    allow_restore: bool
    allow_html_sync: bool
    use_isolated_qsettings: bool


@dataclass(frozen=True)
class RuntimeConfig:
    """不可变深度冻结路径与配置快照。"""

    project_root: Path
    data_root: Path
    local_config_path: Path
    qsettings_path: Optional[Path]
    config_sha256: str
    schema_manifest_path: Path
    schema_manifest_sha256: str
    paths: Mapping[PathScope, Path]
    readonly_roots: tuple[Path, ...]
    denied_roots: tuple[Path, ...]
    settings_snapshot: Mapping[str, Any]


@dataclass(frozen=True)
class RuntimeServices:
    """单向依赖基础设施服务集合（禁止反向依赖 RuntimeContext）。"""

    path_policy: PathPolicy
    audit_manager: "AuditManager"
    gateway: "OperationGateway"
    recovery_manager: "RecoveryManager"


@dataclass(frozen=True)
class RuntimeContext:
    """统一不可变运行上下文外观；严禁事后修改任意路径或权限属性。"""

    identity: RuntimeIdentity
    config: RuntimeConfig
    services: RuntimeServices

    @property
    def mode(self) -> RuntimeMode:
        return self.identity.mode

    @property
    def is_isolated_db(self) -> bool:
        return self.identity.is_isolated

    @property
    def db(self) -> "DatabaseManager":
        return self.services.gateway.db.manager

    @property
    def db_path(self) -> Path:
        return self.config.paths[PathScope.DATABASE]

    @property
    def official_library_dir(self) -> Path:
        return self.config.paths[PathScope.OFFICIAL_LIBRARY]

    @property
    def pending_review_dir(self) -> Path:
        return self.config.paths[PathScope.PENDING_REVIEW]

    @property
    def sandbox_dir(self) -> Path:
        return self.config.paths[PathScope.DRAWING_OUTPUT].parent

    @property
    def logs_dir(self) -> Path:
        return self.config.paths[PathScope.LOGS]

    @property
    def backups_dir(self) -> Path:
        return self.config.paths[PathScope.BACKUP]


def _freeze_value(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    return value


def _sha256_file_if_exists(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def verify_privilege_attestation(
    attestation_path: Optional[Path],
    *,
    required_mode: RuntimeMode,
    target_db_path: Path,
    manifest_sha256: str,
) -> dict[str, Any]:
    """独立校验证明人为批准维护/恢复操作的凭据；环境变量和 CLI 参数绝不替代人工身份。"""
    if attestation_path is None or not Path(attestation_path).is_file():
        raise PrivilegeAuthorizationError(
            f"模式 {required_mode.value} 必须提供经过人工签名的审批凭据文件 (attestation JSON)"
        )
    try:
        payload = json.loads(Path(attestation_path).read_text(encoding="utf-8"))
    except Exception as exc:
        raise PrivilegeAuthorizationError(f"审批凭据解析失败: {exc}") from exc

    if str(payload.get("approver") or "") not in _ALLOWED_ATTESTATION_APPROVERS:
        raise PrivilegeAuthorizationError("审批人身份非法：仅接受 human_owner 显式人工批准")
    if str(payload.get("target_mode") or "") != required_mode.value:
        raise PrivilegeAuthorizationError(f"审批模式不匹配：需要 {required_mode.value}")
    if not str(payload.get("reason") or "").strip():
        raise PrivilegeAuthorizationError("审批凭据缺少 reason")
    if manifest_sha256 and str(payload.get("schema_manifest_sha256") or "") != manifest_sha256:
        raise PrivilegeAuthorizationError("审批凭据中的 schema_manifest_sha256 与当前结构清单不一致")
    exp_db_sha = str(payload.get("target_db_sha256") or "")
    if target_db_path.is_file() and exp_db_sha:
        actual_db_sha = _sha256_file_if_exists(target_db_path)
        if actual_db_sha != exp_db_sha:
            raise PrivilegeAuthorizationError("目标数据库哈希在审批后发生漂移，拒绝授权")
    return payload


def _discover_known_external_backups() -> list[Path]:
    """保护项目目录之外的已知只读回滚基线备份，防止普通 Agent 任务误写入。"""
    items: list[Path] = []
    if os.name == "nt":
        sys_drive = Path("C:/")
        try:
            for entry in sys_drive.iterdir():
                if entry.is_dir() and entry.name.startswith("GuoxuanBackup_"):
                    items.append(entry.resolve())
        except OSError:
            pass
    return items


class RuntimeManager:
    """运行环境身份解析、路径域组装与强隔离守卫工厂。"""

    @classmethod
    def resolve_mode(
        cls,
        *,
        requested_mode: Optional[RuntimeMode] = None,
        explicit_data_root: Optional[Path] = None,
        explicit_db_path: Optional[Path] = None,
        project_root: Optional[Path] = None,
    ) -> RuntimeMode:
        if requested_mode is not None:
            return RuntimeMode(requested_mode)

        env_mode = os.environ.get("GDL_RUNTIME_MODE", "").strip().upper()
        if env_mode:
            try:
                mode = RuntimeMode(env_mode)
            except ValueError as exc:
                raise RuntimeConfigError(f"非法 GDL_RUNTIME_MODE={env_mode!r}，拒绝默认回退至 PRODUCTION") from exc
            # 禁止测试会话通过伪造环境变量获得 PRODUCTION 写入权限
            if mode in (RuntimeMode.PRODUCTION, RuntimeMode.MAINTENANCE) and (
                os.environ.get("GDL_TEST_SQLITE_BOUNDARY") or os.environ.get("PYTEST_CURRENT_TEST")
            ):
                raise PrivilegeAuthorizationError("pytest / 隔离测试边界内禁止通过环境变量切换到 PRODUCTION 或 MAINTENANCE")
            return mode

        # 检测是否处于隔离测试或明确指定隔离路径
        if os.environ.get("GDL_TEST_SQLITE_BOUNDARY") or os.environ.get("PYTEST_CURRENT_TEST"):
            return RuntimeMode.LOCAL_TEST
        if explicit_data_root is not None or explicit_db_path is not None:
            return RuntimeMode.LOCAL_TEST
        if os.environ.get("GDL_DATA_ROOT", "").strip() or os.environ.get("GDL_DB_PATH", "").strip():
            return RuntimeMode.LOCAL_TEST
        if project_root is not None and Path(project_root).resolve() != get_project_root().resolve():
            return RuntimeMode.LOCAL_TEST
        return RuntimeMode.PRODUCTION

    @classmethod
    def create_identity_and_config(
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
    ) -> tuple[RuntimeIdentity, RuntimeConfig, Settings, ConfigManager]:
        repo_root = get_project_root().resolve()
        eff_proj_root = Path(project_root).resolve() if project_root is not None else repo_root

        eff_data_root_raw = (
            str(explicit_data_root)
            if explicit_data_root is not None
            else (os.environ.get("GDL_DATA_ROOT", "").strip() if project_root is None else "")
        )
        eff_db_raw = (
            str(explicit_db_path)
            if explicit_db_path is not None
            else (os.environ.get("GDL_DB_PATH", "").strip() if project_root is None else "")
        )
        eff_sandbox_raw = (
            str(explicit_sandbox_dir)
            if explicit_sandbox_dir is not None
            else (os.environ.get("GDL_SANDBOX_DIR", "").strip() if project_root is None else "")
        )

        mode = cls.resolve_mode(
            requested_mode=requested_mode,
            explicit_data_root=Path(eff_data_root_raw) if eff_data_root_raw else None,
            explicit_db_path=Path(eff_db_raw) if eff_db_raw else None,
            project_root=eff_proj_root,
        )

        # 加载配置：测试模式绝不静默回退读取仓库生产 local_settings.yaml
        if mode in (RuntimeMode.LOCAL_TEST, RuntimeMode.VM_TEST):
            if eff_proj_root != repo_root:
                local_cfg_path = eff_proj_root / "config" / "local_settings.yaml"
                default_cfg_path = eff_proj_root / "config" / "default_settings.yaml"
                if not default_cfg_path.is_file():
                    if eff_db_raw and (repo_root / "config" / "default_settings.yaml").is_file():
                        # 仅当显式指定隔离数据库路径时，允许以仓库只读 default_settings.yaml 作默认结构基底，仍禁止读取仓库 local_settings.yaml
                        default_cfg_path = repo_root / "config" / "default_settings.yaml"
                    else:
                        raise RuntimeConfigError(f"隔离测试工作区缺少默认配置: {default_cfg_path}")
                cfg_mgr = ConfigManager(
                    project_root=eff_proj_root,
                    default_config_path=default_cfg_path,
                    local_config_path=local_cfg_path,
                )
            elif eff_data_root_raw:
                data_root_path = Path(eff_data_root_raw).expanduser().resolve()
                local_cfg_path = data_root_path / "Config" / "local_settings.yaml"
                if not local_cfg_path.is_file():
                    raise RuntimeConfigError(
                        f"独立测试根目录缺少 Config/local_settings.yaml（严禁回退读取生产配置）: {local_cfg_path}"
                    )
                cfg_mgr = ConfigManager(
                    project_root=None,
                    default_config_path=repo_root / "config" / "default_settings.yaml",
                    local_config_path=local_cfg_path,
                )
            elif eff_db_raw:
                # 仅以 db_path / sandbox_dir 启动（如部分历史单测）：使用 default_settings.yaml 基底，禁止读取仓库 local_settings.yaml
                db_p = Path(eff_db_raw).expanduser().resolve()
                cfg_mgr = ConfigManager(
                    project_root=eff_proj_root,
                    default_config_path=repo_root / "config" / "default_settings.yaml",
                    local_config_path=db_p.parent / "__no_repo_local_settings__.yaml",
                )
            else:
                raise RuntimeConfigError(f"运行模式 {mode.value} 必须显式指定数据根目录或隔离数据库路径")
        else:
            cfg_mgr = ConfigManager(project_root=eff_proj_root)

        settings = cfg_mgr.settings

        # 计算数据根
        if eff_data_root_raw:
            data_root = Path(eff_data_root_raw).expanduser().resolve()
        elif eff_proj_root != repo_root:
            data_root = eff_proj_root
        elif eff_db_raw:
            db_p = Path(eff_db_raw).expanduser().resolve()
            data_root = db_p.parent.parent if db_p.parent.name.casefold() == "database" else db_p.parent
        else:
            data_root = cfg_mgr.data_root.resolve()

        # 解析各业务核心路径
        if eff_db_raw:
            db_path = Path(eff_db_raw).expanduser().resolve()
        elif mode in (RuntimeMode.LOCAL_TEST, RuntimeMode.VM_TEST) and eff_data_root_raw:
            raw_sql = settings.database.sqlite_path
            db_path = (Path(raw_sql) if Path(raw_sql).is_absolute() else (data_root / raw_sql)).resolve()
        else:
            db_path = cfg_mgr.get_sqlite_path().resolve()

        if eff_sandbox_raw:
            sandbox_dir = Path(eff_sandbox_raw).expanduser().resolve()
        elif mode in (RuntimeMode.LOCAL_TEST, RuntimeMode.VM_TEST) and eff_data_root_raw:
            raw_sbx = settings.paths.sandbox
            sandbox_dir = (Path(raw_sbx) if Path(raw_sbx).is_absolute() else (data_root / raw_sbx)).resolve()
        elif eff_db_raw and eff_proj_root == repo_root:
            sandbox_dir = (db_path.parent / "sandbox").resolve()
        else:
            sandbox_dir = cfg_mgr.resolve_path(settings.paths.sandbox).resolve()

        def _resolve_sub(configured_val: str, default_rel: Path) -> Path:
            if not configured_val:
                return default_rel.resolve()
            p = Path(configured_val)
            if p.is_absolute():
                return p.resolve()
            if eff_data_root_raw:
                return (data_root / p).resolve()
            return cfg_mgr.resolve_path(p).resolve()

        is_test_mode = mode in (RuntimeMode.LOCAL_TEST, RuntimeMode.VM_TEST)
        # 在测试模式下，绝不允许 official_library / pending_review 指回仓库或外部桌面生产目录
        pending_dir = _resolve_sub(settings.paths.pending_review, sandbox_dir / "PendingReview")
        official_dir = _resolve_sub(settings.paths.official_library, sandbox_dir / "OfficialLibrary")

        logs_dir = (
            Path(explicit_logs_dir).expanduser().resolve()
            if explicit_logs_dir is not None
            else (
                _resolve_sub(settings.paths.logs, data_root / "Logs")
                if (eff_data_root_raw or not is_test_mode)
                else (sandbox_dir / "_logs").resolve()
            )
        )
        backups_dir = (
            _resolve_sub(settings.paths.backups, data_root / "Backups")
            if (eff_data_root_raw or not is_test_mode)
            else (sandbox_dir / "_backups").resolve()
        )
        section_cache_dir = (
            (data_root / "SectionCache").resolve()
            if (is_test_mode and eff_data_root_raw)
            else db_path.parent / (db_path.name + ".section-cache")
        )
        ocr_cache_dir = (
            (data_root / "OCRCache").resolve()
            if (is_test_mode and eff_data_root_raw)
            else (sandbox_dir / "OCRCache").resolve()
        )
        audit_dir = (
            (data_root / "Audit").resolve()
            if (is_test_mode and eff_data_root_raw)
            else (sandbox_dir / "Audit" if is_test_mode else (data_root / "audit").resolve())
        )
        temp_dir = (
            (data_root / "Temp").resolve()
            if (is_test_mode and eff_data_root_raw)
            else (sandbox_dir / "Temp").resolve()
        )
        autocad_export_dir = (temp_dir / "autocad_exports").resolve()
        qsettings_dir = (data_root / "Config" / "qt_settings").resolve() if is_test_mode else None
        restore_dir = (
            Path(restore_target_dir).expanduser().resolve()
            if restore_target_dir is not None
            else (data_root / "RestoreTarget").resolve()
        )

        # 收集受保护生产路径（含仓库与真实本地配置中登记的桌面生产目录）
        repo_formal_db = (repo_root / "database" / "guoxuan_library.db").resolve()
        repo_local_cfg_path = repo_root / "config" / "local_settings.yaml"
        protected_external: list[Path] = [
            repo_root / "original_dataset",
            repo_root / "golden_dataset",
            repo_root / "production",
            repo_root / "backups",
            repo_formal_db,
            Path(str(repo_formal_db) + "-wal"),
            Path(str(repo_formal_db) + "-shm"),
            Path(str(repo_formal_db) + "-journal"),
            repo_root / "database" / "guoxuan_library.db.admission-journal",
            repo_root / "database" / "guoxuan_library.db.section-cache",
            *_discover_known_external_backups(),
        ]
        # 从仓库正式 local_settings.yaml 静态读取真实生产外部路径加入黑名单
        if repo_local_cfg_path.is_file():
            try:
                import yaml

                raw_repo_local = yaml.safe_load(repo_local_cfg_path.read_text(encoding="utf-8")) or {}
                repo_paths = raw_repo_local.get("paths") or {}
                for k in ("official_library", "html_catalog_sync"):
                    val = str(repo_paths.get(k) or "").strip()
                    if val:
                        p = Path(val).resolve(strict=False)
                        protected_external.append(p)
                        # 同时保护其上级真实图库与外部总账根目录
                        if k == "official_library" and p.parent.parent.exists():
                            protected_external.append(p.parent.parent)
            except Exception:
                pass

        # 防止测试配置企图指回正式生产数据库或受保护生产外部目录
        if is_test_mode:
            for check_path in (db_path, official_dir, pending_dir, sandbox_dir, backups_dir):
                for prot in protected_external:
                    prot_res = prot.resolve(strict=False)
                    if check_path == prot_res or check_path.is_relative_to(prot_res):
                        raise RuntimeConfigError(
                            f"测试模式配置违规：{check_path} 落入生产保护区 {prot_res}，已强制拒绝启动"
                        )

        schema_manifest_path = repo_root / "database" / "schema_manifest.json"
        schema_manifest_sha256 = _sha256_file_if_exists(schema_manifest_path)

        # 特权审批校验
        allow_migration = False
        allow_restore = False
        if mode == RuntimeMode.MAINTENANCE:
            verify_privilege_attestation(
                Path(maintenance_attestation) if maintenance_attestation else None,
                required_mode=RuntimeMode.MAINTENANCE,
                target_db_path=db_path,
                manifest_sha256=schema_manifest_sha256,
            )
            allow_migration = True
        elif mode == RuntimeMode.RESTORE:
            verify_privilege_attestation(
                Path(maintenance_attestation) if maintenance_attestation else None,
                required_mode=RuntimeMode.RESTORE,
                target_db_path=db_path,
                manifest_sha256=schema_manifest_sha256,
            )
            allow_restore = True

        # 构建 19 个 PathScope 白名单（+ QSETTINGS）
        test_fixtures_dir = (data_root / "TestFixtures").resolve()
        drawing_source_roots = (
            (test_fixtures_dir, (data_root / "Drawings").resolve(), sandbox_dir)
            if is_test_mode
            else (cfg_mgr.resolve_path(settings.paths.original_dataset), data_root)
        )
        excel_roots = (
            (test_fixtures_dir, sandbox_dir, data_root)
            if is_test_mode
            else (data_root, *[p for p in protected_external if p.name.endswith("20261107")])
        )
        html_sync_path = (
            Path(settings.paths.html_catalog_sync).resolve(strict=False)
            if (not is_test_mode and settings.paths.html_catalog_sync)
            else (data_root / "__disabled_html_sync__")
        )

        scope_map: dict[PathScope, Path] = {
            PathScope.DATABASE: db_path,
            PathScope.WAL: Path(str(db_path) + "-wal"),
            PathScope.SHM: Path(str(db_path) + "-shm"),
            PathScope.OFFICIAL_LIBRARY: official_dir,
            PathScope.PENDING_REVIEW: pending_dir,
            PathScope.DRAWING_SOURCE: test_fixtures_dir if is_test_mode else cfg_mgr.resolve_path(settings.paths.original_dataset),
            PathScope.DRAWING_OUTPUT: (sandbox_dir / "runs").resolve(),
            PathScope.SECTION_CACHE: section_cache_dir,
            PathScope.OCR_CACHE: ocr_cache_dir,
            PathScope.EXCEL_LEDGER: (test_fixtures_dir / "Excel").resolve() if is_test_mode else data_root,
            PathScope.ADMISSION_JOURNAL: db_path.parent / (db_path.name + ".admission-journal"),
            PathScope.REJECTED_CLEANUP: (sandbox_dir / ".rejected-cleanup").resolve(),
            PathScope.BACKUP: backups_dir,
            PathScope.RESTORE: restore_dir,
            PathScope.LOGS: logs_dir,
            PathScope.TEMP: temp_dir,
            PathScope.AUTOCAD_EXPORT: autocad_export_dir,
            PathScope.HTML_SYNC: html_sync_path,
            PathScope.AUDIT: audit_dir,
            PathScope.QSETTINGS: qsettings_dir if qsettings_dir is not None else (data_root / "__native_qsettings__"),
        }

        readonly_list: list[Path] = [
            repo_root / "original_dataset",
            repo_root / "golden_dataset",
        ]
        if is_test_mode:
            readonly_list.append((test_fixtures_dir / "Readonly").resolve())

        denied_list: list[Path] = list(protected_external) if is_test_mode else [
            *_discover_known_external_backups(),
            repo_root / "original_dataset",
            repo_root / "golden_dataset",
            repo_root / "production",
        ]

        allow_html_sync = bool(
            mode == RuntimeMode.PRODUCTION
            and settings.paths.html_catalog_sync
            and os.name == "nt"
        )

        config_blob = json.dumps(settings.model_dump(), ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        config_sha256 = hashlib.sha256(config_blob).hexdigest()

        identity = RuntimeIdentity(
            runtime_id=uuid.uuid4().hex,
            mode=mode,
            started_at=datetime.now(timezone.utc).isoformat(),
            actor=getpass.getuser(),
            machine_name=platform.node(),
            is_isolated=is_test_mode or (mode == RuntimeMode.RESTORE),
            allow_production_write=(mode == RuntimeMode.PRODUCTION),
            allow_schema_migration=allow_migration,
            allow_restore=allow_restore or is_test_mode,
            allow_html_sync=allow_html_sync,
            use_isolated_qsettings=is_test_mode or (mode == RuntimeMode.RESTORE),
        )

        # 构建 PathScope 白名单 root 映射
        allowed_roots: dict[PathScope, tuple[Path, ...]] = {
            scope: (path,) for scope, path in scope_map.items()
        }
        allowed_roots[PathScope.DRAWING_SOURCE] = tuple(dict.fromkeys(drawing_source_roots))
        allowed_roots[PathScope.DRAWING_OUTPUT] = (sandbox_dir,)
        allowed_roots[PathScope.EXCEL_LEDGER] = tuple(dict.fromkeys(excel_roots))
        allowed_roots[PathScope.SECTION_CACHE] = tuple(
            dict.fromkeys((section_cache_dir, db_path.parent / (db_path.name + ".section-cache"), sandbox_dir))
        )
        allowed_roots[PathScope.BACKUP] = tuple(
            dict.fromkeys((backups_dir, (backups_dir / "_db_snapshots").resolve(), (sandbox_dir / "_db_snapshots").resolve()))
        )

        # 保存 RuntimeConfig（不可变冻结）
        runtime_config = RuntimeConfig(
            project_root=eff_proj_root,
            data_root=data_root,
            local_config_path=cfg_mgr.local_config_path,
            qsettings_path=qsettings_dir,
            config_sha256=config_sha256,
            schema_manifest_path=schema_manifest_path,
            schema_manifest_sha256=schema_manifest_sha256,
            paths=MappingProxyType(scope_map),
            readonly_roots=tuple(dict.fromkeys(readonly_list)),
            denied_roots=tuple(dict.fromkeys(denied_list)),
            settings_snapshot=_freeze_value(settings.model_dump()),
        )

        return identity, runtime_config, settings, cfg_mgr

    @staticmethod
    def build_path_policy(identity: RuntimeIdentity, config: RuntimeConfig) -> PathPolicy:
        allowed_roots: dict[PathScope, tuple[Path, ...]] = {
            scope: (path,) for scope, path in config.paths.items()
        }
        sandbox_dir = config.paths[PathScope.DRAWING_OUTPUT].parent
        allowed_roots[PathScope.DRAWING_OUTPUT] = (sandbox_dir,)
        allowed_roots[PathScope.SECTION_CACHE] = tuple(
            dict.fromkeys((
                config.paths[PathScope.SECTION_CACHE],
                config.paths[PathScope.DATABASE].parent / (config.paths[PathScope.DATABASE].name + ".section-cache"),
                sandbox_dir,
            ))
        )
        allowed_roots[PathScope.BACKUP] = tuple(
            dict.fromkeys((
                config.paths[PathScope.BACKUP],
                (config.paths[PathScope.BACKUP] / "_db_snapshots").resolve(),
                (sandbox_dir / "_db_snapshots").resolve(),
            ))
        )
        if identity.is_isolated:
            test_fixtures = (config.data_root / "TestFixtures").resolve()
            allowed_roots[PathScope.DRAWING_SOURCE] = (test_fixtures, sandbox_dir, config.data_root)
            allowed_roots[PathScope.EXCEL_LEDGER] = (test_fixtures, sandbox_dir, config.data_root)
        else:
            allowed_roots[PathScope.DRAWING_SOURCE] = (
                config.project_root / "original_dataset",
                config.data_root,
            )
            allowed_roots[PathScope.EXCEL_LEDGER] = (config.data_root, config.project_root)

        protected_ids = collect_protected_identities(config.denied_roots + config.readonly_roots)
        return PathPolicy(
            mode_name=identity.mode.value,
            allowed_roots=allowed_roots,
            readonly_roots=config.readonly_roots,
            denied_roots=config.denied_roots,
            allow_html_sync=identity.allow_html_sync,
            protected_identities=protected_ids,
            strict_unknown_deny=True,
        )
