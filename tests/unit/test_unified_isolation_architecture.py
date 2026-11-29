"""F0-2.2.2 统一运行环境隔离架构、PathPolicy、SchemaManifest、Audit 与 Recovery 专项测试。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from unittest.mock import MagicMock

import numpy as np
from PIL import Image
import pytest

from core.agent.ledger import LocalFirstAgentLedger
from core.audit import AuditIntegrityError, AuditManager
from core.database import DatabaseManager, DatabaseSchemaUpgradeRequired
from core.excel_cross_fill import export_audit_excel, run_csv_engine
from core.hashing import sha256_file
from core.path_policy import (
    AccessMode,
    PathPolicy,
    PathScope,
    PathSecurityError,
    UnauthorizedPathError,
    inspect_handle_identity,
)
from core.recovery import CrossEnvironmentRecoveryError, RecoveryManager
from core.runtime import (
    PrivilegeAuthorizationError,
    RuntimeConfigError,
    RuntimeManager,
    RuntimeMode,
)
from core.security import ProtectedPathError, SafetyGuard
from core.startup import StartupOrchestrator


def _prepare_test_root(root: Path) -> Path:
    (root / "Config").mkdir(parents=True, exist_ok=True)
    cfg = (
        f"app:\n"
        f"  name: 国轩图库测试\n"
        f"  data_root: {root.as_posix()}\n"
        f"  first_run_completed: true\n"
        f"database:\n"
        f"  sqlite_path: Database/guoxuan_test.db\n"
        f"  wal_mode: true\n"
        f"paths:\n"
        f"  sandbox: Sandbox\n"
        f"  pending_review: PendingReview\n"
        f"  official_library: OfficialLibrary\n"
        f"  logs: Logs\n"
        f"  backups: Backups\n"
        f"  html_catalog_sync: ''\n"
    )
    (root / "Config" / "local_settings.yaml").write_text(cfg, encoding="utf-8")
    return root


def test_runtime_manager_blocks_missing_config_and_env_escalation(tmp_path: Path, monkeypatch) -> None:
    # 1. 配置错误/缺失绝不回退生产
    empty_root = tmp_path / "missing_cfg_root"
    empty_root.mkdir()
    with pytest.raises(RuntimeConfigError, match="严禁回退"):
        RuntimeManager.create_identity_and_config(
            requested_mode=RuntimeMode.LOCAL_TEST,
            explicit_data_root=empty_root,
        )

    # 2. pytest 内禁止通过环境变量伪造进入 PRODUCTION / MAINTENANCE
    monkeypatch.setenv("GDL_RUNTIME_MODE", "PRODUCTION")
    with pytest.raises(PrivilegeAuthorizationError):
        RuntimeManager.resolve_mode()

    # 3. 无人工签名凭据禁止进入 MAINTENANCE
    monkeypatch.delenv("GDL_RUNTIME_MODE", raising=False)
    valid_root = _prepare_test_root(tmp_path / "valid_root")
    with pytest.raises(PrivilegeAuthorizationError):
        RuntimeManager.create_identity_and_config(
            requested_mode=RuntimeMode.MAINTENANCE,
            explicit_data_root=valid_root,
        )


def test_runtime_manager_rejects_production_path_in_test_config(tmp_path: Path) -> None:
    bad_root = tmp_path / "bad_cfg_root"
    (bad_root / "Config").mkdir(parents=True)
    repo_formal = (Path(__file__).resolve().parents[2] / "database" / "guoxuan_library.db").resolve()
    (bad_root / "Config" / "local_settings.yaml").write_text(
        f"database:\n  sqlite_path: {repo_formal.as_posix()}\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeConfigError, match="落入生产保护区"):
        RuntimeManager.create_identity_and_config(
            requested_mode=RuntimeMode.LOCAL_TEST,
            explicit_data_root=bad_root,
        )


def test_startup_orchestrator_qsettings_isolation_and_immutability(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import QSettings

    monkeypatch.setenv("GDL_RUNTIME_MODE", "LOCAL_TEST")
    root = _prepare_test_root(tmp_path / "GuoxuanTest")
    ctx, _settings, _cfg = StartupOrchestrator.bootstrap(
        requested_mode=RuntimeMode.LOCAL_TEST,
        explicit_data_root=root,
    )
    assert ctx.mode == RuntimeMode.LOCAL_TEST
    assert ctx.identity.is_isolated is True
    assert ctx.identity.allow_production_write is False
    assert ctx.identity.allow_html_sync is False
    assert ctx.db_path == (root / "Database" / "guoxuan_test.db").resolve()
    assert ctx.db.backup_dir == (root / "Backups" / "_db_snapshots").resolve()
    assert QSettings.defaultFormat() == QSettings.Format.IniFormat

    from core.startup import create_app_qsettings

    qs = create_app_qsettings()
    qs.setValue("isolation_probe", "ok")
    qs.sync()
    ini_file = root / "Config" / "qt_settings" / "Guoxuan" / "GuoxuanDrawingLibrary.ini"
    assert ini_file.is_file()
    assert "isolation_probe=ok" in ini_file.read_text(encoding="utf-8")

    # 验证深度不可变
    with pytest.raises(Exception):
        ctx.identity.allow_production_write = True  # type: ignore[misc]
    with pytest.raises(TypeError):
        ctx.config.paths[PathScope.DATABASE] = tmp_path  # type: ignore[index]


def test_path_policy_default_deny_junction_and_hardlink(tmp_path: Path) -> None:
    root = _prepare_test_root(tmp_path / "policy_root")
    ctx, _, _ = StartupOrchestrator.bootstrap(
        requested_mode=RuntimeMode.LOCAL_TEST,
        explicit_data_root=root,
    )
    policy = ctx.services.path_policy

    # 1. 未知路径默认拒绝
    outside = tmp_path / "unknown_zone" / "leak.txt"
    outside.parent.mkdir(parents=True)
    with pytest.raises(UnauthorizedPathError, match="默认拒绝"):
        policy.authorize(outside, scope=PathScope.DRAWING_OUTPUT, access=AccessMode.WRITE)

    # 2. 禁止 HTML_SYNC
    with pytest.raises(UnauthorizedPathError, match="HTML"):
        policy.authorize(root / "sync.ps1", scope=PathScope.HTML_SYNC, access=AccessMode.EXECUTE)

    # 3. 检测 Win32 Handle VolumeSerial / FileID & NTFS Junction 绕过
    target_real = tmp_path / "protected_outside"
    target_real.mkdir()
    (target_real / "secret.txt").write_text("SECRET", encoding="utf-8")
    junction = root / "PendingReview" / "junc_escape"
    if os.name == "nt":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target_real)],
            check=True,
            capture_output=True,
        )
        ident = inspect_handle_identity(junction, follow_reparse=False)
        assert ident is not None and ident.is_reparse_point is True
        with pytest.raises(PathSecurityError, match="Reparse Point|符号链接|目录联接"):
            policy.authorize(junction / "secret.txt", scope=PathScope.PENDING_REVIEW, access=AccessMode.WRITE)

    # 4. 硬链接别名写入阻断
    orig = root / "OfficialLibrary" / "A001.dwg"
    orig.write_bytes(b"OFFICIAL_DATA")
    alias = root / "OfficialLibrary" / "A001_hardlink.dwg"
    os.link(orig, alias)
    with pytest.raises(PathSecurityError, match="硬链接"):
        policy.authorize(alias, scope=PathScope.OFFICIAL_LIBRARY, access=AccessMode.DELETE)


def test_schema_manifest_validation_blocks_missing_table_and_no_silent_ddl(tmp_path: Path) -> None:
    db_file = tmp_path / "Data" / "Database" / "manifest_test.db"
    db = DatabaseManager(db_file, backup_dir=tmp_path / "Backups" / "_db_snapshots")
    db.initialize()
    before_sha = sha256_file(db_file)
    db.check_production_schema()
    assert sha256_file(db_file) == before_sha

    # 删除 agent_tasks（验证已纳入全库 21 表清单，缺表即拦）
    with db.connect() as conn:
        conn.execute("DROP TABLE agent_tasks")
    dropped_sha = sha256_file(db_file)

    ro_db = DatabaseManager(
        db_file,
        backup_dir=tmp_path / "Backups" / "_db_snapshots",
        allow_auto_schema_init=False,
    )
    with pytest.raises(DatabaseSchemaUpgradeRequired, match="agent_tasks"):
        ro_db.initialize(production=True)
    with pytest.raises(DatabaseSchemaUpgradeRequired, match="agent_tasks"):
        LocalFirstAgentLedger(ro_db)
    assert sha256_file(db_file) == dropped_sha


def test_audit_hash_chain_tamper_detection_and_compensation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GDL_RUNTIME_MODE", "LOCAL_TEST")
    root = _prepare_test_root(tmp_path / "audit_root")
    ctx, _, _ = StartupOrchestrator.bootstrap(
        requested_mode=RuntimeMode.LOCAL_TEST,
        explicit_data_root=root,
    )
    audit = ctx.services.audit_manager
    base_ok, base_cnt, _ = audit.verify_chain()
    assert base_ok and base_cnt >= 2
    op1 = audit.begin(operation_type="file_write", target_path=str(root / "PendingReview" / "a.txt"))
    audit.finish(op1, operation_type="file_write", status="committed", target_path=str(root / "PendingReview" / "a.txt"))
    # 模拟异常中断悬挂 started
    op_hang = audit.begin(operation_type="file_move", target_path=str(root / "OfficialLibrary" / "b.dwg"), transaction_id="tx_hang_1")

    ok, cnt, _ = audit.verify_chain()
    assert ok and cnt == base_cnt + 3

    # 启动补偿：只追加不覆盖原行
    comp = audit.reconcile_interrupted(ctx.db)
    assert comp == [op_hang]
    ok2, cnt2, _ = audit.verify_chain()
    assert ok2 and cnt2 == base_cnt + 4

    # 篡改第 2 行，必报 AuditIntegrityError
    lines = audit.journal_file.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[1])
    tampered["payload"]["target_path"] = "TAMPERED"
    lines[1] = json.dumps(tampered, ensure_ascii=False)
    audit.journal_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(AuditIntegrityError, match="篡改"):
        audit.verify_chain()


def test_recovery_manager_blocks_cross_env_and_legacy_missing_mode(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GDL_RUNTIME_MODE", "LOCAL_TEST")
    root = _prepare_test_root(tmp_path / "rec_root")
    ctx, _, _ = StartupOrchestrator.bootstrap(
        requested_mode=RuntimeMode.LOCAL_TEST,
        explicit_data_root=root,
    )
    journal_dir = ctx.config.paths[PathScope.ADMISSION_JOURNAL]
    journal_dir.mkdir(parents=True, exist_ok=True)

    # 1. 缺 runtime_mode 的旧未决日志禁止自动恢复
    legacy_id = "a" * 32
    legacy_plan = {
        "id": legacy_id,
        "database": str(ctx.db_path.resolve()),
        "kind": "approve",
        "state": "prepared",
        "files": [],
    }
    (journal_dir / f"{legacy_id}.json").write_text(json.dumps(legacy_plan), encoding="utf-8")
    with pytest.raises(CrossEnvironmentRecoveryError, match="未绑定运行环境身份"):
        ctx.services.recovery_manager.recover_all()
    (journal_dir / f"{legacy_id}.json").unlink()

    # 2. 跨环境日志（PRODUCTION）放入测试区禁止恢复
    prod_id = "b" * 32
    prod_plan = {
        "id": prod_id,
        "runtime_mode": "PRODUCTION",
        "database": str(ctx.db_path.resolve()),
        "kind": "approve",
        "state": "prepared",
        "files": [],
    }
    (journal_dir / f"{prod_id}.json").write_text(json.dumps(prod_plan), encoding="utf-8")
    with pytest.raises(CrossEnvironmentRecoveryError, match="跨环境事务恢复"):
        ctx.services.recovery_manager.recover_all()


def test_cross_fill_and_ocr_cache_and_process_gateway_isolation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GDL_RUNTIME_MODE", "LOCAL_TEST")
    root = _prepare_test_root(tmp_path / "gw_root")
    ctx, _, _ = StartupOrchestrator.bootstrap(
        requested_mode=RuntimeMode.LOCAL_TEST,
        explicit_data_root=root,
    )

    # 1. excel_cross_fill 拦截写往只读保护区
    guard = SafetyGuard(list(ctx.config.readonly_roots), path_policy=ctx.services.path_policy)
    src_csv = tmp_path / "src.csv"
    src_csv.write_text("图号,材质\nGX-1,6063\n", encoding="utf-8")
    prot_out = Path(__file__).resolve().parents[2] / "original_dataset" / "evil.csv"
    with pytest.raises(ProtectedPathError):
        run_csv_engine(src_csv, prot_out, source_mode="external", source_path=src_csv, safety_guard=guard)
    with pytest.raises(ProtectedPathError):
        export_audit_excel({"metrics": {}}, save_path=prot_out.with_suffix(".xlsx"), safety_guard=guard)

    # 2. ProcessGateway 阻止非 PRODUCTION 启动 HTML_SYNC
    with pytest.raises(PermissionError, match="HTML 同步"):
        ctx.services.gateway.processes.popen(["powershell.exe"], scope=PathScope.HTML_SYNC)

    # 3. OCR 缓存键按 GDL_DATA_ROOT 隔离
    from modules.ocr_engine import LocalOcrEngine, clear_ocr_cache

    clear_ocr_cache()
    img = Image.new("RGB", (120, 60), "white")
    eng = LocalOcrEngine()
    fake1 = MagicMock(return_value=([[[[0, 0], [50, 0], [50, 20], [0, 20]], "6063-T5", 0.99]], 0.01))
    fake2 = MagicMock(return_value=([[[[0, 0], [50, 0], [50, 20], [0, 20]], "6063-T6", 0.99]], 0.01))

    monkeypatch.setenv("GDL_DATA_ROOT", str(tmp_path / "env_a"))
    monkeypatch.setattr(eng, "_get_engine", lambda: fake1)
    assert eng.recognize_image(img)[0].text == "6063-T5"

    monkeypatch.setenv("GDL_DATA_ROOT", str(tmp_path / "env_b"))
    monkeypatch.setattr(eng, "_get_engine", lambda: fake2)
    assert eng.recognize_image(img)[0].text == "6063-T6"
    assert fake1.call_count == 1 and fake2.call_count == 1
    clear_ocr_cache()


def test_html_sync_path_policy_allows_system_powershell_and_blocks_untrusted_paths(tmp_path: Path) -> None:
    import os

    managed_dir = tmp_path / "managed_html_sync"
    managed_dir.mkdir(parents=True)
    managed_script = managed_dir / "sync-catalog.ps1"
    managed_script.write_text("# managed", encoding="utf-8")
    outside_script = tmp_path / "outside" / "evil.ps1"
    outside_script.parent.mkdir(parents=True)
    outside_script.write_text("# outside", encoding="utf-8")
    fake_ps = tmp_path / "powershell.exe"
    fake_ps.write_text("", encoding="utf-8")

    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    system_ps = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    syswow_ps = Path(system_root) / "SysWOW64" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    system_cmd = Path(system_root) / "System32" / "cmd.exe"

    allowed_policy = PathPolicy(
        mode_name="PRODUCTION",
        allowed_roots={PathScope.HTML_SYNC: (managed_script,)},
        allow_html_sync=True,
    )
    assert allowed_policy.authorize(managed_script, scope=PathScope.HTML_SYNC, access=AccessMode.READ, must_exist=True)

    if os.name == "nt":
        assert (
            allowed_policy.authorize(system_ps, scope=PathScope.HTML_SYNC, access=AccessMode.EXECUTE).path
            == system_ps.resolve(strict=False)
        )
        assert (
            allowed_policy.authorize(syswow_ps, scope=PathScope.HTML_SYNC, access=AccessMode.EXECUTE).path
            == syswow_ps.resolve(strict=False)
        )

    # 非 EXECUTE、非 HTML_SYNC 或 allow_html_sync=False 时不得放行系统 powershell.exe
    with pytest.raises(UnauthorizedPathError):
        allowed_policy.authorize(system_ps, scope=PathScope.HTML_SYNC, access=AccessMode.WRITE)
    with pytest.raises(UnauthorizedPathError):
        allowed_policy.authorize(system_ps, scope=PathScope.DATABASE, access=AccessMode.EXECUTE)

    disabled_policy = PathPolicy(
        mode_name="LOCAL_TEST",
        allowed_roots={PathScope.HTML_SYNC: (managed_script,)},
        allow_html_sync=False,
    )
    with pytest.raises(UnauthorizedPathError):
        disabled_policy.authorize(system_ps, scope=PathScope.HTML_SYNC, access=AccessMode.EXECUTE)

    # 伪造的 powershell.exe、cmd.exe 及受管目录外的脚本必须继续拦截
    for untrusted in (fake_ps, "powershell.exe", system_cmd, outside_script):
        with pytest.raises(UnauthorizedPathError):
            allowed_policy.authorize(untrusted, scope=PathScope.HTML_SYNC, access=AccessMode.EXECUTE)


def test_start_html_catalog_sync_uses_resolved_system_powershell_and_checks_script(
    tmp_path: Path, monkeypatch
) -> None:
    import os
    import subprocess
    from types import SimpleNamespace

    from apps.desktop.html_catalog_sync import start_html_catalog_sync
    from core.gateway import OperationGateway, ProcessGateway
    from core.runtime import RuntimeServices

    if os.name != "nt":
        pytest.skip("Windows-specific PowerShell launcher test")

    managed_dir = tmp_path / "html_sync"
    managed_dir.mkdir(parents=True)
    managed_script = managed_dir / "sync-catalog.ps1"
    managed_script.write_text("Write-Output 'ok'\n", encoding="utf-8")
    outside_script = tmp_path / "untrusted.ps1"
    outside_script.write_text("Write-Output 'nope'\n", encoding="utf-8")

    policy = PathPolicy(
        mode_name="PRODUCTION",
        allowed_roots={PathScope.HTML_SYNC: (managed_script,)},
        allow_html_sync=True,
    )
    audit = SimpleNamespace(begin=lambda **kwargs: "op-1", finish=lambda *args, **kwargs: None)
    identity = SimpleNamespace(allow_html_sync=True, mode=RuntimeMode.PRODUCTION, is_isolated=False)
    config = SimpleNamespace(
        data_root=tmp_path,
        paths={
            PathScope.DATABASE: tmp_path / "database" / "guoxuan_library.db",
            PathScope.DRAWING_OUTPUT: tmp_path / "sandbox" / "output",
            PathScope.TEMP: tmp_path / "temp",
        },
    )
    gateway = OperationGateway(
        db=MagicMock(),
        files=MagicMock(),
        workbooks=MagicMock(),
        cad=MagicMock(),
        processes=ProcessGateway(identity, config, policy, audit),
        backups=MagicMock(),
    )
    services = RuntimeServices(
        path_policy=policy,
        audit_manager=audit,
        gateway=gateway,
        recovery_manager=MagicMock(),
    )

    launched: list[tuple[list[str], Path | None]] = []

    def _fake_popen(cmd, **kwargs):
        launched.append((list(cmd), kwargs.get("cwd")))
        return SimpleNamespace(pid=12345)

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    events: list[tuple[str, str, str]] = []
    runtime = SimpleNamespace(identity=identity, services=services)
    ctx = SimpleNamespace(
        runtime=runtime,
        settings=SimpleNamespace(paths=SimpleNamespace(html_catalog_sync=str(managed_script))),
        is_isolated_db=False,
        config_manager=SimpleNamespace(resolve_path=lambda p: Path(p)),
        db_path=tmp_path / "database" / "guoxuan_library.db",
        emit_event=lambda code, msg, level="INFO": events.append((code, msg, level)),
    )

    start_html_catalog_sync(ctx)
    assert not events
    assert len(launched) == 1
    cmd, cwd = launched[0]
    assert Path(cmd[0]).is_absolute()
    assert cmd[0].casefold() != "powershell.exe"
    assert Path(cmd[0]).name.casefold() == "powershell.exe"
    assert cwd == managed_script.parent

    # 目标脚本不在 HTML_SYNC 白名单内时必须阻断启动，不调用 Popen
    launched.clear()
    ctx.settings.paths.html_catalog_sync = str(outside_script)
    start_html_catalog_sync(ctx)
    assert not launched
    assert len(events) == 1
    assert events[0][0] == "HTML_CATALOG_SYNC_START_FAILED"
    assert events[0][2] == "WARNING"
