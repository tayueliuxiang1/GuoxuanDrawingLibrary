"""Path identity and process-wide SQLite isolation for test runtimes."""
from __future__ import annotations

import os
import sqlite3
import sys
from threading import local
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from urllib.request import url2pathname


def _normalize_win_resolved(path: Path) -> Path:
    s = str(path)
    if s.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + s[8:])
    if s.startswith("\\\\?\\") and len(s) > 6 and s[5] == ":":
        return Path(s[4:])
    return path


def same_database(left: Path, right: Path) -> bool:
    left = _normalize_win_resolved(left.resolve())
    right = _normalize_win_resolved(right.resolve())
    if left == right:
        return True
    try:
        return left.exists() and right.exists() and left.samefile(right)
    except FileNotFoundError:
        return False


def open_database(path: Path, *, readonly: bool = False, timeout: float = 5.0):
    if readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=timeout)
    return sqlite3.connect(str(path), timeout=timeout)


def _file_path(database):
    raw = os.fsdecode(database)
    if raw == ":memory:":
        return None
    if raw.startswith("file:"):
        uri = urlsplit(raw)
        options = parse_qsl(uri.query, keep_blank_values=True, strict_parsing=True)
        if uri.netloc or uri.fragment or any(key not in {"mode", "immutable"} for key, _ in options):
            raise PermissionError("Unsupported SQLite test URI")
        raw = url2pathname(uri.path)
    if not raw:
        raise PermissionError("SQLite tests must explicitly select a database")
    return Path(raw)


def install_test_guard(root: Path, protected: tuple[Path, ...]) -> None:
    root = _normalize_win_resolved(root.resolve(strict=True))
    protected = tuple(_normalize_win_resolved(path.resolve()) for path in protected)
    opening = local()

    def audit(event, args):
        if event != "sqlite3.connect":
            return
        if not getattr(opening, "guarded", False):
            raise PermissionError("SQLite test connection must use the guarded entry point")
        database = _file_path(args[0])
        if database is None:
            return
        for suffix in ("", "-wal", "-shm", "-journal"):
            raw_path = Path(str(database) + suffix)
            path = raw_path.resolve()
            if (
                suffix
                and not raw_path.is_symlink()
                and "\\$EXTEND\\$DELETED\\" in str(path).upper()
            ):
                # Windows NTFS 正在删除 WAL/journal 句柄期间 resolve 可能映射为 \\?\C:\$Extend\$Deleted\...，改查所在父目录边界
                path = raw_path.parent.resolve() / raw_path.name
            path = _normalize_win_resolved(path)
            if any(same_database(path, item) for item in protected) or not path.is_relative_to(root):
                raise PermissionError(f"SQLite test path is outside the isolated database boundary: {path}")

    base_connect = sqlite3.connect

    def connect(*args, **kwargs):
        previous = getattr(opening, "guarded", False)
        opening.guarded = True
        try:
            connection = base_connect(*args, **kwargs)
        finally:
            opening.guarded = previous
        connection.set_authorizer(
            lambda operation, *_: sqlite3.SQLITE_DENY if operation == sqlite3.SQLITE_ATTACH else sqlite3.SQLITE_OK
        )
        return connection

    sys.addaudithook(audit)
    sqlite3.connect = connect
    sqlite3.dbapi2.connect = connect
