"""切换正式入库目录后，已入库图纸的作废撤回与在库修改回归测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.admission import AdmissionService
from core.database import ADMISSION_STATUS_APPROVED, ADMISSION_STATUS_VOID, DatabaseManager
from core.hashing import sha256_file
from core.security import SafetyGuard
from core.user_facing_error import UserFacingError
from tests.conftest import seed_ledger_import


def _setup_approved_drawing(tmp_path: Path):
    root = tmp_path / "ws"
    pending = root / "sandbox" / "PendingReview"
    official_a = root / "sandbox" / "OfficialLibrary"
    official_b = root / "ExternalOfficial"
    for d in (pending / "run1", official_a, official_b):
        d.mkdir(parents=True, exist_ok=True)

    src_master = tmp_path / "masters" / "master.dwg"
    src_master.parent.mkdir(parents=True, exist_ok=True)
    src_master.write_bytes(b"MASTER_DWG")

    staged = pending / "run1" / "unit1.dwg"
    staged.write_bytes(b"SPLIT_UNIT_CONTENT")
    digest = sha256_file(staged)

    db = DatabaseManager(root / "database" / "test.db")
    db.initialize()
    lib_id = db.create_library(code="T1", name="测试库", root_path=str(root))
    seed_ledger_import(db, lib_id, root)
    did = db.add_drawing_record(
        library_id=lib_id,
        agent_run_id="run1",
        unit_id="u1",
        source_file_path=str(src_master),
        source_sha256=sha256_file(src_master),
        source_name="master.dwg",
        file_format="dwg",
        layout_or_page="Model",
        drawing_no="CN2306-04",
        derived_file_path=str(staged),
        derived_sha256=digest,
        staging_file_path=str(staged),
        review_status="auto_confirmed",
    )
    guard = SafetyGuard(protected_roots=[tmp_path / "masters"])
    svc = AdmissionService(db, guard)
    svc.execute(
        "approve",
        did,
        official=official_a,
        pending=pending,
        new_drawing_no="CN2306-04",
        allow_cross_volume=True,
    )
    return db, svc, did, pending, official_a, official_b, src_master


def test_void_approved_drawing_succeeds_after_switching_official_dir(tmp_path: Path) -> None:
    db, svc, did, pending, official_a, official_b, _ = _setup_approved_drawing(tmp_path)
    rec_before = db.get_drawing(did)
    assert rec_before["admission_status"] == ADMISSION_STATUS_APPROVED
    old_official_file = Path(rec_before["official_file_path"])
    assert old_official_file.parent == official_a.resolve()
    assert old_official_file.is_file()

    # 用户在设置页将正式目录从 official_a 切换为 official_b 后，仍可确认作废旧目录中的已入库图纸。
    voided = svc.execute(
        "void",
        did,
        official=official_b,
        pending=pending,
        comment="切换目录后作废旧图",
        allow_cross_volume=True,
    )
    assert voided["admission_status"] == ADMISSION_STATUS_VOID
    assert voided["official_file_path"] == ""
    assert not old_official_file.exists()
    restored_staging = Path(voided["staging_file_path"])
    assert restored_staging.is_file()
    assert restored_staging.resolve().is_relative_to(pending.resolve())


def test_void_approved_drawing_still_blocks_missing_official_or_pending_path(tmp_path: Path) -> None:
    db, svc, did, pending, _, official_b, src_master = _setup_approved_drawing(tmp_path)

    with pytest.raises(UserFacingError, match="正式文件路径与配置不一致"):
        svc.execute("void", did, official=None, pending=pending)

    # 若 official_file_path 被异常指向暂存区内部，仍必须拦截。
    rogue_in_pending = pending / "run1" / "rogue.dwg"
    rogue_in_pending.write_bytes(b"SPLIT_UNIT_CONTENT")
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET official_file_path=? WHERE id=?", (str(rogue_in_pending), did))
    with pytest.raises(UserFacingError, match="正式文件路径与配置不一致"):
        svc.execute("void", did, official=official_b, pending=pending)

    # 若 official_file_path 指向原始工程总图，仍必须由安全门禁拦截。
    # 现行实现由受保护只读路径门禁拦截（文案为「禁止对受保护只读路径执行 …」），
    # 与早期的「禁止移动原始工程总图」等价，这里两种文案都接受。
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET official_file_path=? WHERE id=?", (str(src_master), did))
    with pytest.raises(PermissionError, match="禁止移动原始工程总图|受保护只读路径"):
        svc.execute("void", did, official=official_b, pending=pending)
