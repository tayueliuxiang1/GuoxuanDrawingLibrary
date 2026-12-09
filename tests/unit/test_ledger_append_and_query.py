from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from apps.desktop.views.query_page import QueryPage
from core import query_repository
from modules import ledger_admission
from modules.ledger_admission import next_append_row


def test_append_uses_business_end_and_ignores_formatted_tail():
    cells = {(1, 2): (1, "GX-01"), (518, 12): (1, "S"), (587, 2): (6, "")}
    assert next_append_row(cells, 0) == 3
    assert next_append_row({(587, 2): (6, "")}, 0) == 2


def test_append_skips_occupied_target_rows_and_merges():
    cells = {(1, 2): (1, "GX-01"), (2, 12): (1, "保留备注"), (587, 0): (6, "")}
    assert next_append_row(cells, 0, [(3, 5, 4, 5)]) == 6


def test_append_write_and_preservation_checks_use_business_row(monkeypatch, tmp_path):
    import pythoncom

    cells = {(0, c): (1, heading, "header") for c, heading in enumerate(ledger_admission.HEADERS)}
    cells.update({
        (1, 0): (2, 1, "style"), (1, 2): (1, "GX-01", "style"),
        (2, 2): (6, "", "template"), (518, 12): (1, "S", "note"), (587, 2): (6, "", "template"),
    })
    saved = dict(cells)
    saved.update({(2, 0): (2, 2, "style"), (2, 2): (1, "GX-02", "style")})
    snapshots = iter([([("Sheet1", cells, [])], {}), ([("Sheet1", saved, [])], {})])
    monkeypatch.setattr(ledger_admission, "snapshot", lambda _: next(snapshots))
    # 本用例只验证业务单元格比对，不构造真实 OLE2 总账；图片清单按空处理。
    monkeypatch.setattr(ledger_admission, "embedded_picture_manifest", lambda _: [])
    monkeypatch.setattr(pythoncom, "CoInitialize", lambda: None)
    monkeypatch.setattr(pythoncom, "CoUninitialize", lambda: None)
    sheet = MagicMock()
    sheet.Name = "Sheet1"
    sheet.UsedRange.Formula = None
    sheet.Shapes = []
    sheet.Range.return_value.HasFormula = False
    book = MagicMock(ReadOnly=False)
    book.Worksheets.return_value = sheet
    book.Worksheets.__iter__.return_value = [sheet]
    app = MagicMock()
    app.Workbooks.Open.return_value = book
    monkeypatch.setattr(ledger_admission, "_start_excel_application", lambda: app)
    values = [None] * 15
    values[2] = "GX-02"

    receipt = ledger_admission.append_native_xls(tmp_path / "copy.xls", values)

    assert receipt["row"] == 3 and receipt["seq_no"] == 2
    assert [call.args for call in sheet.Cells.call_args_list] == [(3, 1), (3, 3)]
    assert saved[518, 12] == cells[518, 12]


@pytest.mark.parametrize(("scope", "row_index", "conflict", "workbook", "expected_types"), [
    ("all", 589, False, "c:/Library/Book.xls", ["library"]),
    ("all", 590, False, "c:/Library/Book.xls", ["library", "ledger"]),
    ("all", 589, True, "c:/Library/Book.xls", ["library", "ledger"]),
    ("all", 589, False, "c:/Other/Book.xls", ["library", "ledger"]),
    ("ledger", 589, False, "c:/Library/Book.xls", ["ledger"]),
])
def test_query_only_folds_the_confirmed_bound_ledger_row(
    monkeypatch, scope, row_index, conflict, workbook, expected_types,
):
    binding = {"workbook": "C:\\library\\book.xls", "sheet": "Sheet1", "row": 589}
    members = [
        {"id": number, "drawing_no": "AP-DJ2413-01", "review_status": "confirmed",
         "void_status": "valid", "file_format": fmt, "is_countersigned": fmt == "pdf",
         "metadata_json": {"admission_group": {"id": "test"}, "ledger_admission": binding}}
        for number, fmt in [(1, "dwg"), (2, "pdf")]
    ]
    ledger = {
        "id": 8, "normalized_drawing_no": "AP-DJ2413-01", "raw_drawing_no": "AP-DJ2413-01",
        "match_status": "已匹配", "has_material_conflict": conflict,
        "sheet_name": "Sheet1", "row_index": row_index,
    }
    monkeypatch.setattr(query_repository, "ledger_overviews", lambda *a, **k: [ledger])
    db = SimpleNamespace(connect=lambda: nullcontext(SimpleNamespace(execute=lambda *_: [])))
    page = SimpleNamespace(ctx=SimpleNamespace(db=db))
    request = {
        "keyword": "", "library_id": 1, "source": scope, "status": "all", "material": "all",
        "official_snapshot": members, "batch": None, "latest_id": 9, "deep": False,
        "latest_workbook": workbook,
    }
    entries = QueryPage._build_unified_entries(page, request)
    assert [e["entry_type"] for e in entries] == expected_types
    if expected_types == ["library"]:
        assert entries[0]["drawing_ids"] == [1, 2]
        assert entries[0]["linked_ledger"] == {"sheet_name": "Sheet1", "row_index": 589}
        assert entries[0]["status_text"].endswith("总账已匹配")


def test_ledger_headers_nfkc_aliases_and_custom_mapping(tmp_path):
    import pytest
    from modules import excel_catalog

    # 半角括号、大小写与别名均应直接匹配
    alias_headers = [
        "NO.", "项目编号", "图号", "材料", "断面图", "总宽(mm)", "总高(mm)",
        "定尺(mm)", "物料编码", "图纸类别", "是否正常使用",
        "存放地", "挤压机兼容性", "型材类型", "备注",
    ]
    cells = {(0, c): (1, title) for c, title in enumerate(alias_headers)}
    sheet_name, header_row, _ = ledger_admission.match_ledger_headers([("台账", cells, [])])
    assert (sheet_name, header_row) == ("台账", 0)
    assert excel_catalog._normalize_header_token("总宽（mm）") == excel_catalog._normalize_header_token("总宽(MM)")

    # 未知列名时给出逐列差异提示，传入 custom_mapping 后可通过
    unrecognized = dict(cells)
    unrecognized[(0, 5)] = (1, "轮廓最大宽")
    with pytest.raises(ValueError, match="第6列期望「总宽（MM）」实际「轮廓最大宽」"):
        ledger_admission.match_ledger_headers([("台账", unrecognized, [])])
    matched_custom = ledger_admission.match_ledger_headers(
        [("台账", unrecognized, [])],
        custom_mapping={"轮廓最大宽": "总宽（MM）"},
    )
    assert matched_custom[:2] == ("台账", 0)


def test_dual_logger_writes_readable_app_log_and_jsonl(tmp_path):
    from core.logger import JsonLineLogger, setup_logging

    logger = setup_logging(tmp_path, logger_name="guoxuan_test_dual")
    events = JsonLineLogger(tmp_path / "gdl_events.jsonl", text_logger_name="guoxuan_test_dual")
    try:
        events.emit("test.sync", "同步图号 AP-DJ2409-04", extra={"drawing_no": "AP-DJ2409-04"})
        for handler in list(logger.handlers):
            handler.flush()
        app_log = (tmp_path / "gdl_app.log").read_text(encoding="utf-8")
        jsonl_log = (tmp_path / "gdl_events.jsonl").read_text(encoding="utf-8")
        assert "[test.sync]" in app_log and "AP-DJ2409-04" in app_log
        assert '"event_type": "test.sync"' in jsonl_log
    finally:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)


def test_make_release_checks_remote_branch_matches_head(monkeypatch):
    import pytest
    from tools.dev import make_release

    monkeypatch.setattr(
        make_release,
        "get_optional",
        lambda token, url: {"sha": "abc123"},
    )
    make_release.check_branch_head("tok", "https://api.github.com/repos/owner/repo", "main", "abc123")
    with pytest.raises(SystemExit, match="远端分支 main"):
        make_release.check_branch_head("tok", "https://api.github.com/repos/owner/repo", "main", "def456")


@pytest.mark.parametrize("with_ledger_admission, expected_row", [
    (True, 393),
    (False, 393),
])
def test_query_real_db_folds_dwg_and_pdf_with_matched_ledger_row(tmp_path, with_ledger_admission, expected_row):
    import json
    from core.database import DatabaseManager

    db = DatabaseManager(tmp_path / "query_fold.db")
    db.initialize()
    lib_id = db.create_library("GX", "主库", str(tmp_path))
    workbook = str(tmp_path / "ledger.xls")
    dwg_path = str(tmp_path / "OfficialLibrary" / "AP-DJ2413-01.dwg")
    pdf_path = str(tmp_path / "OfficialLibrary" / "AP-DJ2413-01会签.pdf")
    meta = {"admission_group": {"id": "g1", "member_ids": [1, 2]}}
    if with_ledger_admission:
        meta["ledger_admission"] = {"workbook": workbook, "sheet": "Sheet1", "row": expected_row}

    with db.connect() as conn:
        for idx, (fmt, is_cs, dst) in enumerate([("dwg", 0, dwg_path), ("pdf", 1, pdf_path)], 1):
            conn.execute(
                """
                INSERT INTO drawings (
                    library_id, agent_run_id, unit_id, drawing_no, drawing_title,
                    source_file_path, source_sha256, derived_file_path, official_file_path,
                    file_format, is_countersigned, review_status, admission_status,
                    void_status, metadata_json, created_at, updated_at
                ) VALUES (?, 'run1', ?, 'AP-DJ2413-01', '前边框型材', ?, ?, ?, ?, ?, ?, 'confirmed', 'approved', 'valid', ?, '2026-11-30', '2026-11-30')
                """,
                (lib_id, f"u{idx}", dst, f"sha{idx}", dst, dst, fmt, is_cs, json.dumps(meta)),
            )
    db.save_ledger_import(
        library_id=lib_id,
        workbook_path=workbook,
        workbook_sha256="wbsha",
        drawing_dir_path=str(tmp_path / "OfficialLibrary"),
        records=[{
            "sheet_name": "Sheet1",
            "row_index": expected_row,
            "raw_drawing_no": "AP-DJ2413-01",
            "normalized_drawing_no": "AP-DJ2413-01",
            "drawing_title": "前边框型材",
            "material": "AL6061-T6",
            "matched_file_types": "dwg+会签",
            "matched_file_count": 2,
            "match_status": "已匹配",
            "links": [
                {"file_name": "AP-DJ2413-01.dwg", "file_path": dwg_path, "file_ext": ".dwg", "file_role": "cad"},
                {"file_name": "AP-DJ2413-01会签.pdf", "file_path": pdf_path, "file_ext": ".pdf", "file_role": "countersign", "is_countersigned": True},
            ],
        }],
        images=[],
        unlinked_files=[],
    )
    page = SimpleNamespace(ctx=SimpleNamespace(db=db))
    page._build_unified_entries = lambda req: QueryPage._build_unified_entries(page, req)
    result = QueryPage._collect_query(page, {
        "library_id": lib_id, "official_dir": tmp_path / "OfficialLibrary",
        "keyword": "", "source": "all", "status": "all", "material": "all",
        "batch": None, "deep": False, "width_min": None, "width_max": None,
        "height_min": None, "height_max": None, "refresh_context": False,
    })
    entries = result["entries"]
    assert [e["entry_type"] for e in entries] == ["library"]
    assert entries[0]["linked_ledger"] == {"sheet_name": "Sheet1", "row_index": expected_row}
    assert entries[0]["status_text"].endswith("总账已匹配")
