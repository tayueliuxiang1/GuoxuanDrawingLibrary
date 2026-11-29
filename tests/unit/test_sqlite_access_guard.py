import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from core.database import DatabaseManager, DatabaseSchemaUpgradeRequired
from core.hashing import sha256_file


def test_guard_blocks_production_before_sqlite_open(tmp_path, monkeypatch, pytestconfig):
    formal = Path(__file__).resolve().parents[2] / "database" / "guoxuan_library.db"
    monkeypatch.chdir(formal.parent.parent)
    paths = [
        str(formal),
        str(formal).swapcase() if os.name == "nt" else str(formal),
        str(formal.relative_to(Path.cwd())),
        str(formal.parent / ".." / "database" / formal.name),
        formal.as_uri() + "?mode=ro",
        formal.as_uri() + "?mode=rw",
    ]
    for path in paths:
        with pytest.raises(PermissionError, match="isolated database boundary"):
            sqlite3.connect(path, uri=True)
    assert pytestconfig._gdl_sqlite_before[formal] == (
        sha256_file(formal) if formal.is_file() else None
    )


def test_child_guard_recognizes_links_and_blocks_attach(tmp_path):
    protected = tmp_path / "protected"
    protected.mkdir()
    canary = protected / "canary.db"
    DatabaseManager(canary).initialize()
    before = sha256_file(canary)
    hardlink = tmp_path / "hardlink.db"
    os.link(canary, hardlink)
    paths = [str(canary), str(hardlink)]
    symlink = tmp_path / "symbolic.db"
    try:
        symlink.symlink_to(canary)
    except OSError:
        if os.name != "nt":
            raise
    else:
        paths.append(str(symlink))

    if os.name == "nt":
        junction = tmp_path / "junction"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(protected)],
                       check=True, capture_output=True)
        paths.append(str(junction / canary.name))

    script = """
import _sqlite3, sqlite3, sys
from pathlib import Path
from core.sqlite_access import install_test_guard
assert 'sitecustomize' in sys.modules
canary = Path(sys.argv[1])
formal = sys.argv[2]
try:
    sqlite3.connect(Path(formal).as_uri() + '?mode=ro', uri=True)
except PermissionError:
    pass
else:
    raise AssertionError('child startup failed to protect production')
install_test_guard(canary.parent.parent, (canary,))
try:
    _sqlite3.connect(str(canary))
except PermissionError:
    pass
else:
    raise AssertionError('raw SQLite entry escaped guard')
for name in sys.argv[3:]:
    try:
        sqlite3.connect(name)
    except PermissionError:
        pass
    else:
        raise AssertionError(name)
with sqlite3.connect(':memory:') as conn:
    try:
        conn.execute('ATTACH DATABASE ? AS unsafe', (str(canary),))
    except sqlite3.DatabaseError as exc:
        assert 'not authorized' in str(exc)
    else:
        raise AssertionError('ATTACH was allowed')
print(len(sys.argv[3:]))
"""
    formal = Path(__file__).resolve().parents[2] / "database" / "guoxuan_library.db"
    result = subprocess.run([sys.executable, "-B", "-c", script, str(canary), str(formal), *paths],
                            check=True, capture_output=True, text=True, timeout=25)
    assert int(result.stdout.strip()) == len(paths)
    assert sha256_file(canary) == before
    assert all(not Path(str(canary) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))


def test_symbolic_link_cannot_escape_session_root(tmp_path):
    outside = Path(__file__).resolve()
    link = tmp_path / "escape.db"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        if os.name == "nt" and exc.winerror == 1314:
            pytest.skip("Windows does not grant symbolic-link creation to this process")
        raise
    with pytest.raises(PermissionError, match="isolated database boundary"):
        sqlite3.connect(link)


def test_isolated_init_succeeds_and_production_check_leaves_bytes_unchanged(tmp_path):
    path = tmp_path / "isolated.db"
    manager = DatabaseManager(path)
    manager.initialize()
    before = sha256_file(path)
    manager.initialize(production=True)
    assert sha256_file(path) == before

    with manager.connect() as conn:
        conn.execute("DROP TABLE review_decisions")
    baseline = sha256_file(path)
    with pytest.raises(DatabaseSchemaUpgradeRequired, match="审校决策"):
        manager.initialize(production=True)
    assert sha256_file(path) == baseline
    with manager.connect() as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='review_decisions'").fetchone()[0] == 0


def test_missing_production_database_is_not_created(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(DatabaseSchemaUpgradeRequired, match="不存在"):
        DatabaseManager(path).initialize(production=True)
    assert not path.exists()
