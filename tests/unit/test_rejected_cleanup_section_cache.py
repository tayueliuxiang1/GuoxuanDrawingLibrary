"""RejectedCleanupService 对受管截面缓存图（含手动框选截面图）归属校验定向单元测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from PIL import Image

from core.database import DatabaseManager
from core.hashing import sha256_file
from core.rejected_cleanup import RejectedCleanupService
from core.security import SafetyGuard


@pytest.fixture()
def cleanup_env(tmp_path: Path):
    db = DatabaseManager(tmp_path / "cleanup.db")
    db.initialize()
    lib = db.create_library("CLEAN", "清理测试库", str(tmp_path))
    sandbox = tmp_path / "sandbox"
    pending = sandbox / "PendingReview"
    official = sandbox / "OfficialLibrary"
    pending.mkdir(parents=True)
    official.mkdir()
    masters = tmp_path / "masters"
    masters.mkdir()
    service = RejectedCleanupService(db, sandbox, pending, official, SafetyGuard([masters]))
    cache_dir = db.db_path.parent / (db.db_path.name + ".section-cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return db, lib, service, cache_dir, masters, pending, official


def _write_png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), "white").save(path)
    return path


def _add_void_drawing(
    db: DatabaseManager,
    lib: int,
    *,
    masters: Path,
    pending: Path,
    official: Path,
    guard: SafetyGuard,
    unit_id: str,
    section_path: Path,
) -> tuple[int, Path, Path]:
    src = masters / f"{unit_id}.pdf"
    src.write_bytes(b"%PDF-1.4\n%%EOF")
    staged = pending / "agt_test0001" / f"{unit_id}.pdf"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(b"%PDF-1.4 staged")
    did = db.add_drawing_record(
        library_id=lib,
        source_name="gui_import_page",
        source_file_path=str(src),
        source_sha256=sha256_file(src),
        derived_file_path=str(staged),
        derived_sha256=sha256_file(staged),
        staging_file_path=str(staged),
        section_image_path=str(section_path),
        file_format="pdf",
        layout_or_page="PDF:P1",
        drawing_no=f"GX-{unit_id}",
        agent_run_id="agt_test0001",
        unit_id=unit_id,
        review_status="pending_review",
        metadata_json=json.dumps(
            {
                "manual_section_crop": True,
                "recognition_evidence": {"section_preview": {"path": str(section_path)}},
            },
            ensure_ascii=False,
        ),
    )
    db.confirm_drawing_void(
        did,
        pending_review_dir=pending,
        official_library_dir=official,
        safety_guard=guard,
    )
    return did, staged, src


@pytest.mark.parametrize(
    "filename",
    [
        "drawing_12_" + ("a" * 64) + ".png",
        "u_c3d68ac055_" + ("b" * 32) + "_manual_section.png",
        "drawing_42_" + ("c" * 32) + "_manual_section.png",
        "unit-1_" + ("d" * 32) + "_manual_section.png",
        "u_98505b5938_manual_section.png",
        "drawing_42_manual_section.png",
    ],
)
def test_managed_section_cache_filenames_allowed_and_cleaned(cleanup_env, filename: str) -> None:
    db, lib, service, cache_dir, masters, pending, official = cleanup_env
    sec = _write_png(cache_dir / filename)
    service._assert_owned(sec)

    did, staged, src = _add_void_drawing(
        db,
        lib,
        masters=masters,
        pending=pending,
        official=official,
        guard=service.guard,
        unit_id="u_c3d68ac055",
        section_path=sec,
    )
    row = db.get_drawing(did)
    assert row is not None
    result = service.clear_void_groups(lib, {did: row["version"]})
    assert result["deleted_records"] == 1
    assert not result["skipped"]
    assert db.get_drawing(did) is None
    assert not sec.exists()
    assert not staged.exists()
    assert src.is_file()


@pytest.mark.parametrize(
    "filename",
    [
        "unrelated.png",
        "secret_manual_section.png",
        ".hidden_manual_section.png",
        "u_12_manual_section.png",
        "drawing_1_" + ("a" * 31) + "_manual_section.png",
        "drawing_1_" + ("a" * 63) + ".png",
        "u_c3d68ac055_" + ("b" * 32) + "_manual_section.txt",
    ],
)
def test_illegal_section_cache_filenames_rejected(cleanup_env, filename: str) -> None:
    db, lib, service, cache_dir, masters, pending, official = cleanup_env
    bad = cache_dir / filename
    bad.write_bytes(b"keep-me")
    with pytest.raises(PermissionError, match="不属于可清理的拆分/缓存目录"):
        service._assert_owned(bad)

    did, staged, _ = _add_void_drawing(
        db,
        lib,
        masters=masters,
        pending=pending,
        official=official,
        guard=service.guard,
        unit_id="u_bad0001",
        section_path=bad,
    )
    row = db.get_drawing(did)
    assert row is not None
    result = service.clear_void_groups(lib, {did: row["version"]})
    assert result["deleted_records"] == 0
    assert len(result["skipped"]) == 1
    assert db.get_drawing(did) is not None
    assert bad.is_file()
    assert staged.is_file()


def test_valid_manual_name_outside_section_cache_rejected(cleanup_env, tmp_path: Path) -> None:
    _db, _lib, service, _cache_dir, _masters, _pending, _official = cleanup_env
    outside = _write_png(tmp_path / "outside" / ("u_c3d68ac055_" + ("e" * 32) + "_manual_section.png"))
    with pytest.raises(PermissionError, match="不属于可清理的拆分/缓存目录"):
        service._assert_owned(outside)


def test_symlink_inside_section_cache_rejected(cleanup_env, monkeypatch) -> None:
    _db, _lib, service, cache_dir, _masters, _pending, _official = cleanup_env
    real_target = _write_png(cache_dir / ("u_c3d68ac055_" + ("f" * 32) + "_manual_section.png"))
    link_path = cache_dir / ("u_abcdef1234_" + ("0" * 32) + "_manual_section.png")
    try:
        os.symlink(real_target, link_path)
    except OSError:
        link_path.write_bytes(b"stub")
        orig_is_symlink = Path.is_symlink
        monkeypatch.setattr(
            Path,
            "is_symlink",
            lambda self: True if self == link_path else orig_is_symlink(self),
        )
    with pytest.raises(PermissionError, match="符号链接"):
        service._assert_owned(link_path)
