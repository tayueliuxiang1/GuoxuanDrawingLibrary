"""源文件路径自动重定位单元测试（临时目录，无真实图纸依赖）。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from core.hashing import sha256_file
from core.source_relocator import relocate_broken_sources


class _FakeDB:
    """最小 DatabaseManager 替身：提供 connect() 上下文管理器。"""

    def __init__(self, db_path: Path):
        self.db_path = db_path

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _make_db(tmp: Path) -> _FakeDB:
    dbp = tmp / "test.db"
    conn = sqlite3.connect(dbp)
    conn.execute(
        "CREATE TABLE drawings (id INTEGER PRIMARY KEY, source_name TEXT, "
        "source_file_path TEXT, source_sha256 TEXT)"
    )
    conn.commit()
    conn.close()
    return _FakeDB(dbp)


def _insert(db, name: str, path: str, sha: str) -> int:
    conn = sqlite3.connect(db.db_path)
    cur = conn.execute(
        "INSERT INTO drawings (source_name, source_file_path, source_sha256) VALUES (?,?,?)",
        (name, path, sha),
    )
    did = cur.lastrowid
    conn.commit()
    conn.close()
    return int(did)


def test_relocates_matching_sha256(tmp_path):
    """失效路径 + 同名 + SHA256 一致 → 重绑到新路径。"""
    db = _make_db(tmp_path)
    scan = tmp_path / "scan"
    scan.mkdir()
    src = scan / "图纸A.pdf"
    src.write_bytes(b"drawing-content-A")
    sha = sha256_file(src)

    # 记录里的路径是失效的旧绝对路径
    did = _insert(db, "图纸A.pdf", str(tmp_path / "old" / "图纸A.pdf"), sha)

    report = relocate_broken_sources(db, scan_roots=[scan], audit_dir=tmp_path / "audit")

    assert report.broken_paths == 1
    assert report.relocated == 1
    conn = sqlite3.connect(db.db_path)
    new_path = conn.execute("SELECT source_file_path FROM drawings WHERE id=?", (did,)).fetchone()[0]
    conn.close()
    assert new_path == str(src)


def test_skips_hash_mismatch(tmp_path):
    """同名但内容不同 → 不重绑（防止错配）。"""
    db = _make_db(tmp_path)
    scan = tmp_path / "scan"
    scan.mkdir()
    src = scan / "图纸B.pdf"
    src.write_bytes(b"different-content")

    did = _insert(db, "图纸B.pdf", str(tmp_path / "old" / "图纸B.pdf"), "a" * 64)

    report = relocate_broken_sources(db, scan_roots=[scan])

    assert report.broken_paths == 1
    assert report.relocated == 0
    assert report.skipped_hash_mismatch == 1
    conn = sqlite3.connect(db.db_path)
    path = conn.execute("SELECT source_file_path FROM drawings WHERE id=?", (did,)).fetchone()[0]
    conn.close()
    assert "old" in path  # 保持原路径不变


def test_skips_when_no_sha256(tmp_path):
    """无 SHA256 记录即使同名也不重绑。"""
    db = _make_db(tmp_path)
    scan = tmp_path / "scan"
    scan.mkdir()
    (scan / "图纸C.pdf").write_bytes(b"content-C")

    _insert(db, "图纸C.pdf", str(tmp_path / "old" / "图纸C.pdf"), "")

    report = relocate_broken_sources(db, scan_roots=[scan])

    assert report.relocated == 0
    assert report.skipped_hash_mismatch == 1


def test_ignores_valid_paths(tmp_path):
    """源路径仍有效 → 不纳入失效统计。"""
    db = _make_db(tmp_path)
    valid = tmp_path / "valid.pdf"
    valid.write_bytes(b"valid")
    _insert(db, "valid.pdf", str(valid), sha256_file(valid))

    report = relocate_broken_sources(db, scan_roots=[tmp_path])

    assert report.broken_paths == 0
    assert report.relocated == 0


def test_audit_log_written(tmp_path):
    """重定位写入 append-only 审计日志。"""
    db = _make_db(tmp_path)
    scan = tmp_path / "scan"
    scan.mkdir()
    src = scan / "图纸D.dwg"
    src.write_bytes(b"dwg-content")
    _insert(db, "图纸D.dwg", str(tmp_path / "old.dwg"), sha256_file(src))

    audit = tmp_path / "audit"
    relocate_broken_sources(db, scan_roots=[scan], audit_dir=audit)

    import json

    log = audit / "source_relocation.jsonl"
    assert log.is_file()
    payload = json.loads(log.read_text(encoding="utf-8").strip())
    assert payload["relocated"] == 1
    assert payload["entries"][0]["name"] == "图纸D.dwg"
    assert payload["entries"][0]["new_path"] == str(src)


def test_relocated_blocked_record_becomes_pending(tmp_path):
    """路径失效被误判阻断的记录，重绑后重置为 pending_review 并清除 s2 阻断标记。"""
    import json

    dbp = tmp_path / "test2.db"
    conn = sqlite3.connect(dbp)
    conn.execute(
        "CREATE TABLE drawings (id INTEGER PRIMARY KEY, source_name TEXT, "
        "source_file_path TEXT, source_sha256 TEXT, review_status TEXT, metadata_json TEXT)"
    )
    conn.commit()
    conn.close()
    db = _FakeDB(dbp)

    scan = tmp_path / "scan"
    scan.mkdir()
    src = scan / "阻断图.pdf"
    src.write_bytes(b"blocked-content")
    sha = sha256_file(src)
    meta = json.dumps({"s2_blocked": True, "s2_blocking_reasons": ["独立打开 PDF 失败"]})
    conn = sqlite3.connect(dbp)
    conn.execute(
        "INSERT INTO drawings (source_name,source_file_path,source_sha256,review_status,metadata_json) "
        "VALUES (?,?,?,?,?)",
        ("阻断图.pdf", str(tmp_path / "gone.pdf"), sha, "review_blocked", meta),
    )
    did = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()
    conn.close()

    report = relocate_broken_sources(db, scan_roots=[scan])

    assert report.relocated == 1
    assert report.re_reviewed == 1
    conn = sqlite3.connect(dbp)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT review_status,metadata_json FROM drawings WHERE id=?", (did,)).fetchone()
    conn.close()
    assert row["review_status"] == "pending_review"
    new_meta = json.loads(row["metadata_json"])
    assert new_meta["s2_blocked"] is False
    assert new_meta["s2_blocking_reasons"] == []
    assert new_meta.get("relocated_source_review") is True
