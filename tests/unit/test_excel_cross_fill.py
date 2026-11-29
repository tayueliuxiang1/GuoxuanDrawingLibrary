"""跨表补数纯业务引擎离线单元测试（不依赖本机安装 Excel）。"""

from __future__ import annotations

import csv
import json
import os
import stat
from pathlib import Path

from openpyxl import Workbook, load_workbook

from core.excel_cross_fill import (
    CSV_SHEET,
    MATCH_CONTAINS,
    MATCH_EXACT,
    MATCH_IGNORE_CASE_SYMBOL,
    WRITE_FILL_EXISTING,
    WRITE_INSERT_RIGHT,
    build_lookup_dict,
    build_lookup_from_library,
    detect_headers,
    execute_cross_fill,
    export_audit_excel,
    list_sheets,
    resolve_column,
    resolve_value,
    run_csv_engine,
    run_excel_engine,
)

PRIORITY = ["量产", "在研", "已终止"]


def _write_csv(path: Path, rows: list[list[str]], encoding: str = "utf-8-sig") -> Path:
    with path.open("w", encoding=encoding, newline="") as handle:
        csv.writer(handle).writerows(rows)
    return path


def _source_workbook(path: Path) -> Path:
    wb = Workbook()
    mass = wb.active
    mass.title = "量产表"
    mass.append(["图号", "材质", "状态"])
    mass.append(["A-001\nA-002", "11±0.5Kg\n12Kg", "量产"])
    mass.append(["A-001", "999", "已终止"])
    mass.append(["坏行\n多余", "5Kg", "在研"])
    mass.append(["C-001\n\nC-002", "7Kg\n\n8Kg", "在研"])
    mass.append(["D-001", "无数字", "在研"])
    dev = wb.create_sheet("在研表")
    dev.append(["代号", "材料", "阶段"])
    dev.append(["B-001", "6061-T6", "在研"])
    dev.append(["B-001", "6063-T6", "量产"])
    wb.save(path)
    return path


def _source_configs() -> list[dict]:
    return [
        {
            "sheet": "量产表",
            "header_row": 1,
            "key_col": "图号",
            "value_col": "材质",
            "priority_col": "状态",
            "split_multiline": True,
            "regex_extract_number": True,
        },
        {
            "sheet": "在研表",
            "header_row": 1,
            "key_col": "代号",
            "value_col": "材料",
            "priority_col": "阶段",
        },
    ]


def test_multi_sheet_split_regex_and_priority(tmp_path: Path) -> None:
    result = build_lookup_dict(
        _source_workbook(tmp_path / "source.xlsx"),
        _source_configs(),
        MATCH_IGNORE_CASE_SYMBOL,
        PRIORITY,
    )
    assert result["lookup"]["a001"] == "11"
    assert result["lookup"]["a002"] == "12"
    assert result["lookup"]["b001"] == "6063-T6"
    assert result["lookup"]["d001"] == "无数字"
    assert len(result["conflicts"]) == 2
    assert {c["resolved_by"] for c in result["conflicts"]} == {"priority", "first_seen"}
    assert any(c["key"] == "B-001" and c["resolved_by"] == "priority" for c in result["conflicts"])
    kinds = {item["type"] for item in result["anomalies"]}
    assert {"multiline_count_mismatch", "multiline_unpaired", "multiline_empty_segment", "regex_no_number"} <= kinds
    assert result["valid_entries"] == 7


def test_build_lookup_from_library_extracts_drawing_no_and_dimensions() -> None:
    records = [
        {
            "drawing_no": "XL-DT-001",
            "admission_status": "approved",
            "void_status": "valid",
            "review_status": "confirmed",
            "material": "6063-T6",
            "width_mm": 120.0,
            "height_mm": 80.0,
            "metadata_json": json.dumps({"extracted_material": "6061-T6"}, ensure_ascii=False),
        },
        {
            "drawing_no": "XL-DT-002",
            "admission_status": "approved",
            "void_status": "valid",
            "review_status": "auto_confirmed",
            "metadata_json": json.dumps(
                {
                    "extracted_material": "6061-T6",
                    "profile_dimensions": {"width_mm": 50, "height_mm": 30},
                },
                ensure_ascii=False,
            ),
        },
        {
            "drawing_no": "VOID-001",
            "admission_status": "approved",
            "void_status": "void",
            "review_status": "confirmed",
            "material": "应被排除",
        },
    ]
    material = build_lookup_from_library(records, "drawing_no", "material", MATCH_EXACT)
    assert material["lookup"] == {"XL-DT-001": "6063-T6", "XL-DT-002": "6061-T6"}
    spec = build_lookup_from_library(records, "drawing_no", "section_spec", MATCH_EXACT)
    assert spec["lookup"] == {"XL-DT-001": "120×80", "XL-DT-002": "50×30"}
    width = build_lookup_from_library(records, "drawing_no", "width_mm", MATCH_EXACT)
    assert width["lookup"]["XL-DT-001"] == "120"


def test_three_match_modes_and_csv_encoding_detection(tmp_path: Path) -> None:
    source = _write_csv(
        tmp_path / "gbk_source.csv", [["图号", "材质"], ["ABC-001", "V"]], encoding="gbk"
    )
    assert list_sheets(source) == [CSV_SHEET]
    assert detect_headers(source, CSV_SHEET, 1) == ["图号", "材质"]
    lookup = build_lookup_dict(
        source,
        [{"sheet": CSV_SHEET, "header_row": 1, "key_col": "图号", "value_col": "材质"}],
        MATCH_EXACT,
    )
    assert resolve_value(lookup, "ABC-001")[0] == "V"
    assert resolve_value(lookup, "abc_001")[1] == "unmatched"

    insensitive = build_lookup_dict(
        source,
        [{"sheet": CSV_SHEET, "header_row": 1, "key_col": "图号", "value_col": "材质"}],
        MATCH_IGNORE_CASE_SYMBOL,
    )
    value, status, _ = resolve_value(insensitive, "abc_001")
    assert (value, status) == ("V", "matched")

    contains = build_lookup_dict(
        source,
        [{"sheet": CSV_SHEET, "header_row": 1, "key_col": "图号", "value_col": "材质"}],
        MATCH_CONTAINS,
    )
    value, status, _ = resolve_value(contains, "prefixABC001suffix")
    assert (value, status) == ("V", "matched")


def test_xls_reading_supported(tmp_path: Path) -> None:
    import xlwt

    path = tmp_path / "legacy.xls"
    book = xlwt.Workbook()
    sheet = book.add_sheet("总账")
    sheet.write(0, 0, "图号")
    sheet.write(0, 1, "材质")
    sheet.write(1, 0, "XL-1")
    sheet.write(1, 1, "6063-T6")
    book.save(str(path))
    assert list_sheets(path) == ["总账"]
    lookup = build_lookup_dict(
        path,
        [{"sheet": "总账", "header_row": 1, "key_col": "图号", "value_col": "材质"}],
        MATCH_EXACT,
    )
    assert lookup["lookup"] == {"XL-1": "6063-T6"}


def test_csv_engine_insert_fill_diff_and_row_closure(tmp_path: Path) -> None:
    source = _write_csv(
        tmp_path / "lookup.csv", [["图号", "材质"], ["A-001", "11"], ["A-002", "12"]]
    )
    lookup = build_lookup_dict(
        source,
        [{"sheet": CSV_SHEET, "header_row": 1, "key_col": "图号", "value_col": "材质"}],
        MATCH_EXACT,
    )
    target = _write_csv(
        tmp_path / "target.csv",
        [
            ["图号", "备注", "材质"],
            ["A-001", "备注1", ""],
            ["A-002", "备注2", "已有"],
            ["", "空主键行", ""],
            ["A-999", "备注3", ""],
        ],
    )
    audit = run_csv_engine(
        target,
        tmp_path / "inserted.csv",
        lookup_result=lookup,
        key_col="图号",
        anchor_col="图号",
        write_mode=WRITE_INSERT_RIGHT,
        new_column_name="材质补数",
    )
    assert audit["verdict"] == "PASS"
    assert audit["metrics"]["diff_count"] == 0
    assert audit["metrics"]["compared_cells"] > 0
    assert audit["metrics"]["unmatched_rows"] == 1
    assert audit["sheet_closure"][0]["ok"] is True
    with (tmp_path / "inserted.csv").open("r", encoding="utf-8-sig", newline="") as handle:
        output = list(csv.reader(handle))
    assert output[0] == ["图号", "材质补数", "备注", "材质"]
    assert output[1][1] == "11"
    assert output[2][1] == "12"
    assert output[1][2] == "备注1"
    assert output[4][1] == ""

    fill_target = _write_csv(
        tmp_path / "fill_target.csv",
        [["图号", "材质"], ["A-001", ""], ["A-002", "已有"], ["A-999", ""]],
    )
    fill_audit = execute_cross_fill(
        {
            "lookup_result": lookup,
            "target_path": str(fill_target),
            "output_path": str(tmp_path / "filled.csv"),
            "key_col": "图号",
            "value_col": "材质",
            "write_mode": WRITE_FILL_EXISTING,
            "only_fill_empty": True,
        }
    )
    assert fill_audit["verdict"] == "PASS"
    assert fill_audit["metrics"]["diff_count"] == 0
    assert fill_audit["intentional_writes"] == 1
    assert fill_audit["metrics"]["unmatched_rows"] == 1
    with (tmp_path / "filled.csv").open("r", encoding="utf-8-sig", newline="") as handle:
        filled = list(csv.reader(handle))
    assert filled[1][1] == "11"
    assert filled[2][1] == "已有"


def test_export_audit_excel_has_six_sheets(tmp_path: Path) -> None:
    audit = {
        "metrics": {"compared_cells": 12, "diff_count": 0, "new_formula_errors": 0},
        "sheet_closure": [{"sheet": "Sheet1", "old_rows": 4, "new_rows": 4, "processed": True, "ok": True}],
        "data_diffs": [],
        "new_formula_error_list": [],
        "unmatched": [{"sheet": "Sheet1", "row": 9, "key": "X-1", "reason": "unmatched", "detail": {}}],
        "conflicts": [
            {
                "key": "A-1",
                "resolved_by": "priority",
                "winner": "6063-T6",
                "candidates": [{"value": "6063-T6", "status": "量产", "source": {}, "priority_rank": 0}],
            }
        ],
        "anomalies": [{"type": "multiline_empty_segment", "sheet": "S", "row": 2, "key": ""}],
    }
    out = tmp_path / "audit.xlsx"
    export_audit_excel(audit, save_path=out)
    book = load_workbook(out, read_only=True)
    try:
        assert book.sheetnames == [
            "页签闭环统计",
            "原数据差异明细",
            "新增公式错误",
            "未匹配清单",
            "重复冲突裁决",
            "拆分异常记录",
        ]
        assert book["未匹配清单"].max_row == 2
        assert book["重复冲突裁决"].max_row == 2
    finally:
        book.close()


def test_resolve_column_does_not_hijack_unrelated_value_column() -> None:
    headers = ["品号", "品名", "规格", "材质", "产值"]
    assert resolve_column(headers, "单个箱体重量", "value") is None
    assert resolve_column(headers, "材料", "value") == 4
    assert resolve_column(headers, "材料", "value", allow_alias=False, allow_fuzzy=False) is None
    assert resolve_column(headers, "材质", "value", allow_alias=False, allow_fuzzy=False) == 4
    assert resolve_column(headers, "图号", "key") is None
    assert resolve_column(["图样代号", "材质"], "图号", "key") == 1


def test_run_excel_engine_clears_readonly_and_rejects_readonly_com_open(
    tmp_path: Path, monkeypatch
) -> None:
    import core.excel_cross_fill as cross_fill_mod

    src = tmp_path / "readonly_target.xls"
    src.write_bytes(b"dummy-xls")
    os.chmod(src, stat.S_IREAD)
    dst = tmp_path / "out.xls"

    opened_states: list[bool] = []

    class _FakeUsedRange:
        row = 1
        column = 1
        value = (("图号", "材质"), ("A-1", ""))
        formula = (("图号", "材质"), ("A-1", ""))

    class _FakeSheet:
        used_range = _FakeUsedRange()

    class _FakeApi:
        def __init__(self, readonly: bool) -> None:
            self.ReadOnly = readonly
            self.Saved = True

    class _FakeBook:
        def __init__(self, path: Path, readonly: bool) -> None:
            self.path = path
            self.api = _FakeApi(readonly)
            self.sheets = {"Sheet1": _FakeSheet()}

        def save(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeBooks:
        def __init__(self, force_readonly: bool) -> None:
            self._force_readonly = force_readonly

        def open(self, fullname: str, **_kwargs):
            p = Path(fullname)
            is_readonly = bool(self._force_readonly or not os.access(p, os.W_OK))
            opened_states.append(is_readonly)
            return _FakeBook(p, is_readonly)

    class _FakeApp:
        def __init__(self, force_readonly: bool) -> None:
            self.display_alerts = True
            self.screen_updating = True
            self.books = _FakeBooks(force_readonly)

        def quit(self) -> None:
            pass

    class _FakeXw:
        def __init__(self, force_readonly: bool) -> None:
            self._force_readonly = force_readonly

        def App(self, **_kwargs):  # noqa: N802
            return _FakeApp(self._force_readonly)

    class _FakeCom:
        @staticmethod
        def CoInitialize():
            return None

        @staticmethod
        def CoUninitialize():
            return None

    try:
        # 1. 源文件只读时，输出副本必须清除只读属性再打开
        monkeypatch.setattr(cross_fill_mod, "_load_excel_runtime", lambda: (_FakeCom(), _FakeXw(True)))
        import pytest

        with pytest.raises(RuntimeError, match="只读方式打开"):
            run_excel_engine(
                src,
                dst,
                lookup_result={"match_mode": MATCH_EXACT, "lookup": {"A-1": "6063"}, "entries": [], "valid_entries": 1},
                target_sheets=[{"sheet": "Sheet1", "header_row": 1, "key_col": "图号", "value_col": "材质", "write_mode": WRITE_FILL_EXISTING}],
            )
        # 输出副本本身已被设为可写（之所以失败是因为测试替身强制返回 ReadOnly=True）
        assert os.access(dst, os.W_OK)
        assert opened_states == [True]
    finally:
        if src.exists():
            os.chmod(src, stat.S_IWRITE | stat.S_IREAD)
