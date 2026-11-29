"""Install the parent test session's SQLite & QSettings isolation before child application imports."""
import importlib.util
import json
import os
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

if "GDL_TEST_SQLITE_BOUNDARY" in os.environ:
    try:
        _spec = importlib.util.spec_from_file_location(
            "_gdl_bootstrap_sqlite_access",
            _REPO_ROOT / "core" / "sqlite_access.py",
        )
        if _spec is None or _spec.loader is None:
            raise ImportError("Unable to load core/sqlite_access.py")
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        policy = json.loads(os.environ["GDL_TEST_SQLITE_BOUNDARY"])
        _mod.install_test_guard(Path(policy["root"]), tuple(map(Path, policy["protected"])))
    except Exception as exc:
        raise SystemExit(f"SQLite test child isolation could not start: {exc}") from exc

if "GDL_TEST_QSETTINGS_DIR" in os.environ:
    try:
        from PySide6.QtCore import QSettings

        _qs_dir = Path(os.environ["GDL_TEST_QSETTINGS_DIR"])
        _qs_dir.mkdir(parents=True, exist_ok=True)
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(_qs_dir))
    except Exception:
        pass
