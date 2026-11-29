"""Pytest 公共测试夹具配置。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest
import yaml

from core.config import ConfigManager
from core.database import DatabaseManager
from core.hashing import sha256_file
from core.sqlite_access import install_test_guard
from core.startup import configure_isolated_qsettings

REPO_ROOT = Path(__file__).resolve().parent.parent


def _read_configured_sqlite_path_readonly() -> Path:
    """只读读取仓库配置文件中登记的生产 SQLite 路径，不触发无参 ConfigManager() 扫描注册表。"""
    default_p = REPO_ROOT / "config" / "default_settings.yaml"
    local_p = REPO_ROOT / "config" / "local_settings.yaml"
    sqlite_rel = "database/guoxuan_library.db"
    data_root = REPO_ROOT
    for cfg_file in (default_p, local_p):
        if cfg_file.is_file():
            raw = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
            db_sec = raw.get("database") or {}
            if db_sec.get("sqlite_path"):
                sqlite_rel = str(db_sec["sqlite_path"])
            app_sec = raw.get("app") or {}
            if app_sec.get("separate_data_directory") and app_sec.get("data_root"):
                data_root = Path(str(app_sec["data_root"])).expanduser()
    cand = Path(sqlite_rel)
    return (cand if cand.is_absolute() else (data_root / cand)).resolve(strict=False)


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    requested = config.getoption("basetemp")
    if requested:
        target = Path(requested).resolve()
        parents = ((REPO_ROOT / "sandbox").resolve(), Path(tempfile.gettempdir()).resolve())
        if not any(parent in target.parents for parent in parents):
            raise pytest.UsageError("SQLite tests require --basetemp under sandbox or the system temporary directory")
        if target.exists():
            raise pytest.UsageError("SQLite tests require a new --basetemp directory")
    root = config._tmp_path_factory.getbasetemp().resolve()
    configured = _read_configured_sqlite_path_readonly()
    databases = {REPO_ROOT / "database" / "guoxuan_library.db", configured}
    protected = tuple(Path(str(db) + suffix) for db in databases for suffix in ("", "-wal", "-shm", "-journal"))
    install_test_guard(root, protected)

    # 早期锁定测试身份与隔离 QSettings（防止任何测试污染宿主机注册表）
    os.environ["GDL_RUNTIME_MODE"] = "LOCAL_TEST"
    qsettings_dir = root / "_qt_settings"
    configure_isolated_qsettings(qsettings_dir)
    os.environ["GDL_TEST_QSETTINGS_DIR"] = str(qsettings_dir)

    os.environ["GDL_TEST_SQLITE_BOUNDARY"] = json.dumps(
        {"root": str(root), "protected": [str(path) for path in protected]}
    )
    child_paths = [str(REPO_ROOT / "tests" / "_sqlite_bootstrap"), str(REPO_ROOT)]
    if os.environ.get("PYTHONPATH"):
        child_paths.append(os.environ["PYTHONPATH"])
    os.environ["PYTHONPATH"] = os.pathsep.join(child_paths)
    for key in ("TMP", "TEMP", "TMPDIR"):
        os.environ[key] = str(root)
    tempfile.tempdir = str(root)
    config._gdl_sqlite_protected = protected
    config._gdl_sqlite_before = _database_file_hashes(protected)


def _database_file_hashes(paths):
    return {path: sha256_file(path) if path.is_file() else None for path in paths}


def pytest_sessionfinish(session, exitstatus):
    before = getattr(session.config, "_gdl_sqlite_before", None)
    if before is not None and before != _database_file_hashes(session.config._gdl_sqlite_protected):
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter:
            reporter.write_line("Protected database bytes changed during the test session.", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.fixture()
def isolated_workspace(tmp_path: Path) -> Path:
    """创建一个包含默认配置与 schema 的临时隔离工作区。"""
    (tmp_path / "config").mkdir()
    (tmp_path / "database").mkdir()
    (tmp_path / "original_dataset").mkdir()
    (tmp_path / "golden_dataset").mkdir()
    (tmp_path / "sandbox").mkdir()
    (tmp_path / "production").mkdir()
    (tmp_path / "backups").mkdir()
    (tmp_path / "logs").mkdir()

    shutil.copy2(
        REPO_ROOT / "config" / "default_settings.yaml",
        tmp_path / "config" / "default_settings.yaml",
    )
    shutil.copy2(
        REPO_ROOT / "database" / "schema.sql",
        tmp_path / "database" / "schema.sql",
    )
    shutil.copy2(
        REPO_ROOT / "golden_dataset" / "benchmark_contract.json",
        tmp_path / "golden_dataset" / "benchmark_contract.json",
    )
    shutil.copytree(REPO_ROOT / "skills", tmp_path / "skills")
    return tmp_path


def pump_until(predicate, timeout=5.0, *, app=None):
    """驱动 Qt 事件循环直到 predicate 成立或超时。

    审核页/查询页的字段与图片已改为 LatestRead 后台线程加载；
    测试在读取控件前必须等待异步回调落地，不能只 processEvents 一次。
    """
    import time
    from PySide6.QtWidgets import QApplication
    app = app or QApplication.instance()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    if app is not None:
        app.processEvents()
    return bool(predicate())


def wait_review_ready(page, timeout=5.0, *, app=None):
    """等待审核页当前图纸的业务字段与选择加载完成。"""
    return pump_until(
        lambda: not page._selection_loading and page.business_panel.ready,
        timeout=timeout, app=app,
    )


def act_on_modal(app, action, timeout=5.0):
    """异步打开对话框时，安装轮询定时器，待其出现后执行一次 action。

    edit_excel_fields() 走后台准备差异后才会 exec 模态框；用 QTimer.singleShot(0)
    会在弹窗出现前抢跑，导致 activeModalWidget() 为 None。
    """
    import time
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    state = {"done": False}

    def tick():
        if state["done"]:
            return
        dialog = QApplication.activeModalWidget()
        if dialog is not None:
            state["done"] = True
            timer.stop()
            action(dialog)

    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(10)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not state["done"]:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    if not state["done"]:
        timer.stop()
    return state["done"]


LEDGER_TEMPLATE = Path(__file__).parent / "fixtures" / "minimal_ledger.xls"


def seed_ledger_import(db, library_id, base_dir, workbook_name="ledger.xls"):
    """为满足「未导入历史总账禁止入库」守卫，给测试库准备一份合法 XLS 总账索引。

    守卫要求：最新总账存在、library_id 与当前图库一致、workbook 后缀为 .xls，
    且入库流程会真实打开该工作簿追加行，因此必须是 xlrd 可读的合法 xls。
    """
    import shutil
    from core.hashing import sha256_file
    path = Path(base_dir) / workbook_name
    if not path.exists():
        shutil.copy2(LEDGER_TEMPLATE, path)
    return db.save_ledger_import(
        library_id=library_id, workbook_path=str(path),
        workbook_sha256=sha256_file(path), drawing_dir_path=str(base_dir),
        records=[], images=[], unlinked_files=[],
    )


@pytest.fixture()
def test_config(isolated_workspace: Path) -> ConfigManager:
    return ConfigManager(project_root=isolated_workspace)


@pytest.fixture()
def test_db(isolated_workspace: Path) -> DatabaseManager:
    db = DatabaseManager(
        isolated_workspace / "database" / "test.db",
        schema_path=isolated_workspace / "database" / "schema.sql",
    )
    db.initialize()
    return db
