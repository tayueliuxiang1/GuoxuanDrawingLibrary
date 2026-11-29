"""异常码中文展示与审核后关闭的回归测试。"""

from __future__ import annotations

import json

import pytest

from core.database import DatabaseManager
from core.issue_labels import (
    ISSUE_TYPE_CN,
    format_alert_line,
    format_issue_description,
    format_split_location,
    issue_type_cn,
    origin_zone_cn,
    split_location_brief,
)


ALL_KNOWN_CODES = {
    "missing_file", "orphan_file", "duplicate_no", "duplicate_twin_present",
    "mismatch", "uncertain_no", "missing_no", "semantic_incomplete_no",
    "only_filename_evidence", "conflict_candidates", "low_confidence",
    "frameless", "frameless_uncertain", "material_conflict", "void_drawing",
    "corrupted_file", "corrupted_output", "autocad_unavailable",
    "uncertain_split_boundary", "orientation_uncertain", "low_image_quality",
    "s2_review_blocked", "s2_review_failed",
}


def test_all_known_issue_codes_have_chinese_labels():
    missing = sorted(ALL_KNOWN_CODES - set(ISSUE_TYPE_CN))
    assert missing == [], f"缺少中文标签的异常码: {missing}"
    for code in ALL_KNOWN_CODES:
        label = issue_type_cn(code)
        assert label and not label.endswith("（未归类异常）")


def test_unknown_code_is_kept_not_silently_dropped():
    label = issue_type_cn("brand_new_code")
    assert "brand_new_code" in label and "未归类异常" in label


def test_format_split_location_to_chinese():
    assert "模型空间" in format_split_location(
        "ModelSpace#Frame14[5159,-3884,5371,-3582]"
    )
    assert "图框14" in format_split_location(
        "ModelSpace#Frame14[5159,-3884,5371,-3582]"
    )
    assert format_split_location("ModelSpace#Frame14[5159,-3884,5371,-3582]").endswith(
        "(5159,-3884)-(5371,-3582)"
    )
    assert "图纸空间" in format_split_location("PaperSpace#Frame2[0,0,1,1]")
    assert format_split_location("unknown#loc") == "unknown#loc"


def test_material_origin_zone_is_chinese():
    assert origin_zone_cn("technical_notes") == "技术要求区"
    assert origin_zone_cn("title_block") == "标题栏"
    assert origin_zone_cn("block_text") == "CAD 块内文字"
    assert origin_zone_cn("") == "出处未标注"
    assert origin_zone_cn("custom_zone") == "custom_zone"  # 未知值不丢证据


def test_split_location_brief_drops_coordinates():
    brief = split_location_brief("ModelSpace#Frame7[2424,105,2572,210]")
    assert brief == "模型空间 图框7"
    assert "2424" not in brief and "ModelSpace" not in brief
    assert split_location_brief("PaperSpace#Frame2[0,0,1,1]") == "图纸空间 图框2"


@pytest.mark.parametrize(
    "description, expected_parts",
    [
        (
            "图纸 DT2229型材断面图纸.dwg [ModelSpace#Frame14[5159,-3884,5371,-3582]] 触发异常: material_conflict",
            ["DT2229型材断面图纸.dwg", "材质冲突", "模型空间"],
        ),
        (
            "图纸 CN2337型材图.dwg [ModelSpace#Frame8[4263,-300,4560,-90]] 触发异常: semantic_incomplete_no",
            ["CN2337型材图.dwg", "图号语义不完整"],
        ),
        (
            "图纸 CN2337型材图.dwg [ModelSpace#Frame18[3537,-460,3636,-390]] 触发异常: void_drawing, low_confidence",
            ["疑似作废图纸", "识别置信度偏低"],
        ),
    ],
)
def test_format_issue_description(description, expected_parts):
    out = format_issue_description(description)
    assert "触发异常:" not in out
    for part in expected_parts:
        assert part in out, (part, out)


def test_format_issue_description_preserves_unknown_free_text():
    raw = "外部程序抛错: ValueError: something odd"
    assert format_issue_description(raw) == raw


def test_alert_line_has_chinese_type_and_description():
    line = format_alert_line({
        "issue_type": "material_conflict",
        "drawing_no": "XL-DT1965-16",
        "description": "图纸 DT2229型材断面图纸.dwg [ModelSpace#Frame14[5159,-3884,5371,-3582]] 触发异常: material_conflict",
    })
    assert line.startswith("[材质冲突")
    assert "XL-DT1965-16" in line
    assert "触发：" in line
    assert "触发异常:" not in line


def _add_issue(db, library_id, issue_type, unit_id, drawing_no):
    return db.add_audit_issue(
        library_id=library_id,
        task_id=None,
        issue_type=issue_type,
        severity="warning",
        drawing_no=drawing_no,
        description="test",
        evidence_json=json.dumps({"unit_id": unit_id, "flags": [issue_type]}),
    )


def test_review_closes_material_conflict_along_with_other_issues(tmp_path):
    """人工审核后，同一单元的材质冲突也须关闭，其它单元不受影响。"""
    db = DatabaseManager(tmp_path / "issues.db")
    db.initialize()
    lib = db.create_library("ISSUE", "异常测试", str(tmp_path))
    _add_issue(db, lib, "material_conflict", "u_target", "GX-001")
    _add_issue(db, lib, "void_drawing", "u_target", "GX-001")
    _add_issue(db, lib, "semantic_incomplete_no", "u_other", "")

    with db.connect() as conn:
        DatabaseManager._close_non_material_issues_for_unit(
            conn, library_id=lib, unit_id="u_target",
            resolved_no="GX-001", now="2026-11-17T00:00:00+00:00",
        )

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, status, drawing_no, resolved_at FROM audit_issues ORDER BY id"
        ).fetchall()
    assert [dict(r)["status"] for r in rows] == ["fixed", "fixed", "open"]
    assert all(dict(r)["resolved_at"] for r in rows[:2])
    assert dict(rows[0])["drawing_no"] == "GX-001"


def test_close_issues_ignores_empty_unit_id(tmp_path):
    db = DatabaseManager(tmp_path / "issues_empty.db")
    db.initialize()
    lib = db.create_library("ISSUE", "异常测试", str(tmp_path))
    _add_issue(db, lib, "material_conflict", "u_target", "GX-001")

    with db.connect() as conn:
        DatabaseManager._close_non_material_issues_for_unit(
            conn, library_id=lib, unit_id="",
            resolved_no="GX-001", now="2026-11-17T00:00:00+00:00",
        )
    with db.connect() as conn:
        status = conn.execute("SELECT status FROM audit_issues").fetchone()[0]
    assert status == "open"


def test_close_issues_ignores_malformed_evidence(tmp_path):
    db = DatabaseManager(tmp_path / "issues_bad.db")
    db.initialize()
    lib = db.create_library("ISSUE", "异常测试", str(tmp_path))
    db.add_audit_issue(
        library_id=lib, task_id=None, issue_type="material_conflict",
        severity="warning", drawing_no="GX-002", description="test",
        evidence_json="{broken",
    )
    with db.connect() as conn:
        DatabaseManager._close_non_material_issues_for_unit(
            conn, library_id=lib, unit_id="u_target",
            resolved_no="GX-002", now="2026-11-17T00:00:00+00:00",
        )
    with db.connect() as conn:
        status = conn.execute("SELECT status FROM audit_issues").fetchone()[0]
    assert status == "open"


def test_ignore_audit_issue_closes_single_open_and_is_idempotent(tmp_path):
    """人工忽略单条提醒：open -> ignored，重复调用不再改动。"""
    db = DatabaseManager(tmp_path / "issues_ignore_one.db")
    db.initialize()
    lib = db.create_library("ISSUE", "异常测试", str(tmp_path))
    id1 = _add_issue(db, lib, "material_conflict", "u1", "GX-001")
    id2 = _add_issue(db, lib, "void_drawing", "u2", "GX-002")

    assert db.ignore_audit_issue(id1) is True
    assert db.ignore_audit_issue(id1) is False  # 幂等：已 ignored 不再关闭

    with db.connect() as conn:
        rows = {int(r[0]): r[1] for r in conn.execute("SELECT id, status FROM audit_issues")}
        resolved = conn.execute("SELECT resolved_at FROM audit_issues WHERE id=?", (id1,)).fetchone()[0]
    assert rows[id1] == "ignored" and rows[id2] == "open"
    assert resolved  # 关闭时间已记录


def test_ignore_all_open_issues_scoped_to_library(tmp_path):
    """批量忽略按图库限定：只关闭目标库 open，其他库与既有记录不受影响。"""
    db = DatabaseManager(tmp_path / "issues_ignore_all.db")
    db.initialize()
    lib1 = db.create_library("LIB1", "库1", str(tmp_path / "a"))
    lib2 = db.create_library("LIB2", "库2", str(tmp_path / "b"))
    _add_issue(db, lib1, "material_conflict", "u1", "GX-001")
    _add_issue(db, lib1, "void_drawing", "u2", "GX-002")
    _add_issue(db, lib2, "low_confidence", "u3", "GX-003")

    closed = db.ignore_all_open_issues(lib1)
    assert closed == 2
    assert db.ignore_all_open_issues(lib1) == 0  # 幂等

    with db.connect() as conn:
        statuses = [r[0] for r in conn.execute(
            "SELECT status FROM audit_issues ORDER BY id"
        )]
    assert statuses == ["ignored", "ignored", "open"]


def test_dashboard_excludes_zombie_issues_without_drawing(tmp_path):
    """僵尸提醒根因：unit 对应图纸已不存在时，issue 不再进入首页提醒与计数。"""
    db = DatabaseManager(tmp_path / "zombie.db")
    db.initialize()
    lib = db.create_library("LIB", "测试库", str(tmp_path))
    # unit_alive 有对应图纸；unit_gone 无图纸（僵尸）；无 unit_id 的 task 级 issue 应保留
    alive = _add_issue(db, lib, "material_conflict", "unit_alive", "GX-ALIVE")
    zombie = _add_issue(db, lib, "void_drawing", "unit_gone", "GX-GONE")
    task_level = db.add_audit_issue(
        library_id=lib, task_id=None, issue_type="s2_review_failed",
        severity="warning", drawing_no="", description="task级异常", evidence_json="{}",
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO drawings(library_id,unit_id,source_file_path,source_sha256,file_format,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (lib, "unit_alive", "/tmp/a.dxf", "abc", "dxf",
             "2026-11-19T00:00:00+00:00", "2026-11-19T00:00:00+00:00"),
        )

    stats = db.get_dashboard_stats(lib)
    shown_ids = {int(i["id"]) for i in stats["recent_issues"]}
    assert alive in shown_ids and task_level in shown_ids
    assert zombie not in shown_ids  # 僵尸被过滤
    assert stats["open_issues_count"] == 2  # alive + task_level


def test_add_audit_issue_dedupes_same_drawing_reimport(tmp_path):
    """重复导入同一张图：同库+同类型+同图号+同描述只保留一条，不刷屏。"""
    db = DatabaseManager(tmp_path / "dedupe.db")
    db.initialize()
    lib = db.create_library("LIB", "测试库", str(tmp_path))
    kw = dict(library_id=lib, task_id=None, issue_type="void_drawing", severity="warning",
              drawing_no="CN2337-09", description="图纸《CN2337.dxf》[图框3] 触发：贯穿斜线")

    id1 = db.add_audit_issue(**kw)
    id2 = db.add_audit_issue(**kw)  # 完全重复
    id3 = db.add_audit_issue(**{**kw, "drawing_no": " cn2337-09 "})  # 图号大小写/空格差异
    assert id1 == id2 == id3

    # 不同描述（不同图框/图纸）不应合并
    id4 = db.add_audit_issue(**{**kw, "description": "图纸《CN2337.dxf》[图框5] 触发：贯穿斜线"})
    assert id4 != id1

    with db.connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM audit_issues").fetchone()[0]
    assert count == 2


def test_add_audit_issue_dedupe_respects_ignored_and_zombie(tmp_path):
    """去重边界：ignored 记录仍挡住重复；僵尸记录(图纸已删)不挡，允许重新导入登记。"""
    db = DatabaseManager(tmp_path / "dedupe2.db")
    db.initialize()
    lib = db.create_library("LIB", "测试库", str(tmp_path))
    kw = dict(library_id=lib, task_id=None, issue_type="material_conflict", severity="warning",
              drawing_no="GX-001", description="图纸《a.dxf》材质冲突")

    id1 = db.add_audit_issue(**kw, evidence_json='{"unit_id":"u_alive"}')
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO drawings(library_id,unit_id,source_file_path,source_sha256,file_format,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (lib, "u_alive", "/tmp/a.dxf", "abc", "dxf", "2026-11-19T00:00:00+00:00", "2026-11-19T00:00:00+00:00"),
        )
    # ignored 仍挡住
    db.ignore_audit_issue(id1)
    assert db.add_audit_issue(**kw, evidence_json='{"unit_id":"u_alive"}') == id1

    # 换一个全新描述 + 僵尸 unit（图纸不存在），应允许新增，不被旧僵尸挡住
    kw2 = {**kw, "description": "图纸《b.dxf》材质冲突"}
    new_id = db.add_audit_issue(**kw2, evidence_json='{"unit_id":"u_gone"}')
    with db.connect() as conn:
        existing = conn.execute("SELECT id FROM audit_issues WHERE description=?", (kw2["description"],)).fetchone()
    assert existing is not None and int(existing["id"]) == new_id


def test_restore_ignored_issue_roundtrip(tmp_path):
    """忽略可撤销：ignored -> open，清空 resolved_at；单条与批量均可。"""
    db = DatabaseManager(tmp_path / "restore.db")
    db.initialize()
    lib = db.create_library("LIB", "测试库", str(tmp_path))
    id1 = _add_issue(db, lib, "material_conflict", "u1", "GX-001")
    id2 = _add_issue(db, lib, "void_drawing", "u2", "GX-002")

    assert db.ignore_audit_issue(id1) is True
    assert db.ignore_audit_issue(id2) is True
    assert len(db.list_ignored_issues(lib)) == 2

    # 单条恢复
    assert db.restore_audit_issue(id1) is True
    assert db.restore_audit_issue(id1) is False  # 幂等
    with db.connect() as conn:
        r1 = conn.execute("SELECT status,resolved_at FROM audit_issues WHERE id=?", (id1,)).fetchone()
    assert r1["status"] == "open" and r1["resolved_at"] is None

    # 批量恢复剩余
    assert db.restore_all_ignored_issues(lib) == 1
    assert db.list_ignored_issues(lib) == []
    with db.connect() as conn:
        statuses = [r[0] for r in conn.execute("SELECT status FROM audit_issues ORDER BY id")]
    assert statuses == ["open", "open"]

