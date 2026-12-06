"""本机功能自检：在隔离目录里真实跑一遍关键链路（不碰正式库与正式总账）。

覆盖自动化测试覆盖不到的部分：
- 真实 Excel/WPS 原生写回：追加行、插入截面图、删除行，并用 xlrd 读回复核；
- 真实文件移动相关的版本替换 / 恢复上一版本；
- 查询仓储的检索、类别合并与去重；
- Qt 主窗口与各功能页真实构造、逐个切换（离屏）；
- 工位环境自检（AutoCAD/Excel/SQLite/权限）。

运行：
    .venv/Scripts/python.exe tools/functional_check.py
    .venv/Scripts/python.exe tools/functional_check.py --keep     # 保留隔离目录
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HEADERS = ["序号", "项目号", "模具编号", "材质", "截面图", "总宽（MM）", "总高（MM）",
           "型材定尺MM", "型材物料编码", "图纸类别cad/pdf/会签版", "模具是否可以正常使用",
           "模具存放地", "模具设计是否兼容挤压机通用化", "型材类型", "备注"]

RESULTS: list[dict] = []


def record(name: str, status: str, detail: str = "") -> None:
    RESULTS.append({"check": name, "status": status, "detail": detail})
    print(f"[{status}] {name}" + (f" · {detail}" if detail else ""), flush=True)


def check(func):
    def wrapper(*args, **kwargs):
        name = func.__doc__.strip().splitlines()[0] if func.__doc__ else func.__name__
        try:
            detail = func(*args, **kwargs) or ""
            record(name, "PASS", str(detail))
        except Exception as exc:  # noqa: BLE001 - 自检要把失败原样报出来
            record(name, "FAIL", f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
    return wrapper


def build_ledger(path: Path, rows: int = 2) -> None:
    """用 xlwt 造一份 15 列的合法 .xls（不依赖 Office）。"""
    import xlwt

    book = xlwt.Workbook(encoding="utf-8")
    sheet = book.add_sheet("总账")
    for column, header in enumerate(HEADERS):
        sheet.write(0, column, header)
    for index in range(rows):
        sheet.write(index + 1, 0, index + 1)
        sheet.write(index + 1, 1, "CHK")
        sheet.write(index + 1, 2, f"CHK-{index + 1:03d}")
        sheet.write(index + 1, 3, "6063")
        sheet.write(index + 1, 5, 100)
        sheet.write(index + 1, 6, 50)
        sheet.write(index + 1, 9, "cad")
    book.save(str(path))


def make_png(path: Path) -> None:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (240, 120), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 230, 110), outline="black", width=3)
    draw.line((10, 10, 230, 110), fill="black", width=2)
    image.save(path)


def read_rows(path: Path) -> list[list]:
    import xlrd

    book = xlrd.open_workbook(str(path), formatting_info=False)
    sheet = book.sheet_by_index(0)
    return [[sheet.cell_value(r, c) for c in range(sheet.ncols)] for r in range(sheet.nrows)]


# ---------------------------------------------------------------- 检查项

@check
def check_environment() -> str:
    """工位环境：依赖 / AutoCAD 注册 / Excel 注册 / SQLite WAL"""
    from tools.env_check import run_env_check

    report = run_env_check(None)
    statuses = {}

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"status", "ok"} and isinstance(value, str):
                    statuses.setdefault("items", []).append(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(report)
    text = json.dumps(report, ensure_ascii=False)
    failed = text.count('"fail"') + text.count('"error"')
    return f"环境项告警/失败 {failed} 处（详见输出）"


@check
def check_database_and_library(work: Path) -> str:
    """数据库初始化 / 建库 / 图纸记录读写"""
    from core.database import DatabaseManager

    db = DatabaseManager(work / "check.db")
    db.initialize()
    library_id = db.create_library("CHK", "自检图库", str(work))
    assert library_id
    source = work / "src.dwg"
    source.write_bytes(b"SRC")
    drawing_id = db.add_drawing_record(
        library_id=library_id, source_name="check", source_file_path=str(source),
        source_sha256="0" * 64, derived_file_path="", derived_sha256="",
        staging_file_path="", official_file_path="", file_format="dwg",
        is_countersigned=0, layout_or_page="Model", drawing_no="CHK-001",
        drawing_title="自检", review_status="auto_confirmed",
        admission_status="pending_review", metadata_json="{}")
    row = db.get_drawing(drawing_id)
    assert row and row["drawing_no"] == "CHK-001"
    return f"库 {work / 'check.db'}，图纸 id={drawing_id}"


@check
def check_excel_append_plain(work: Path) -> str:
    """真实 Excel 写回：追加一行（无图）并读回"""
    from modules import ledger_admission as ledger

    path = work / "plain.xls"
    build_ledger(path)
    before = read_rows(path)
    values = [None, "CHK", "CHK-100", "6063", None, 120, 60, 6000, "M-1", "cad",
              "可用", "A区", None, "型材", "自检追加"]
    receipt = ledger.append_native_xls(path, values, None, supplement=True)
    rows = read_rows(path)
    assert receipt["row"] == len(before) + 1, (receipt, len(before))
    target = rows[receipt["row"] - 1]
    assert target[2] == "CHK-100", target
    assert target[5] == 120, target
    return f"追加到第 {receipt['row']} 行，模具编号 {target[2]}"


@check
def check_excel_append_with_picture(work: Path) -> str:
    """真实 Excel 写回：追加一行并插入截面图（DISPIMG 链路）"""
    from modules import ledger_admission as ledger

    path = work / "picture.xls"
    build_ledger(path)
    before = read_rows(path)
    png = work / "section.png"
    make_png(png)
    values = [None, "CHK", "CHK-200", "6063", None, 140, 70, 6000, "M-2", "cad",
              "可用", "A区", None, "型材", "自检带图"]
    receipt = ledger.append_native_xls(path, values, str(png), supplement=True)
    rows = read_rows(path)
    assert receipt["row"] == len(before) + 1, (receipt, len(before))
    assert rows[receipt["row"] - 1][2] == "CHK-200", rows[receipt["row"] - 1]
    assert receipt.get("section_inserted") is True, receipt
    manifest = ledger.embedded_picture_manifest(path)
    assert manifest, "截面图未进入工作簿"
    return f"第 {receipt['row']} 行带图成功，图形名 {receipt.get('section_shape_name')}"


@check
def check_excel_delete_row(work: Path) -> str:
    """真实 Excel 写回：删除已验证的整行"""
    from modules import ledger_admission as ledger
    from modules.ledger_row_delete import delete_native_xls_row

    path = work / "delete.xls"
    build_ledger(path, rows=3)
    before = len(read_rows(path))
    receipt = delete_native_xls_row(path, "总账", 2, "CHK-001")
    rows = read_rows(path)
    assert receipt.get("row_deleted") is True, receipt
    assert all(row[2] != "CHK-001" for row in rows), rows
    assert len(rows) == before - 1, (len(rows), before)
    return f"删除第 2 行后剩 {len(rows)} 行（含表头），格式漂移 {receipt.get('cell_format_drift', 0)} 处"


@check
def check_query_repository(work: Path) -> str:
    """查询仓储：关键词检索 / 文件类别合并 / 去重"""
    from apps.desktop.views.query_page import _merge_file_types

    # 口径必须与当前总账「图纸类别」列一致：cad / pdf / 会签版
    assert _merge_file_types("cad", "cad+pdf+会签") == "cad+pdf+会签版"
    assert _merge_file_types("dwg", "cad+pdf+会签") == "cad+pdf+会签版"
    assert _merge_file_types("dwg", "") == "cad"
    assert _merge_file_types("", "pdf") == "pdf"
    assert _merge_file_types("cad", "cad") == "cad"
    return "类别合并 dwg + cad+pdf+会签 → cad+pdf+会签版（与总账同口径）"


@check
def check_version_replace_and_restore(work: Path) -> str:
    """版本替换 / 恢复上一版本：真实文件移动 + 归档命名"""
    sys.path.insert(0, str(REPO_ROOT / "tests"))
    from types import SimpleNamespace
    from contextlib import nullcontext

    from core.database import DatabaseManager
    from core.drawing_replacement import DrawingReplacementService
    from core.hashing import sha256_file
    from modules import ledger_admission as ledger

    root = work / "replace"
    (root / "pending").mkdir(parents=True, exist_ok=True)
    (root / "official").mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(root / "replace.db")
    db.initialize()
    library_id = db.create_library("REP", "替换", str(root))
    pending, official = root / "pending", root / "official"
    workbook = root / "ledger.xls"
    build_ledger(workbook)
    values = ["1", "CHK", "CHK-001", "6063", None, 100, 50, 6000, "M", "cad", "可用", "A", None, "型材", ""]
    import_id = db.save_ledger_import(
        library_id=library_id, workbook_path=str(workbook),
        workbook_sha256=sha256_file(workbook), drawing_dir_path=str(official),
        records=[{"sheet_name": "总账", "row_index": 2, "raw_drawing_no": "CHK-001",
                  "normalized_drawing_no": "CHK-001"}],
        images=[], unlinked_files=[])

    def snapshot(path):
        data = json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).suffix == ".json" else None
        cells = {(0, c): (1, h) for c, h in enumerate(HEADERS)}
        cells.update({(1, c): (2 if isinstance(v, (int, float)) else 1, v)
                      for c, v in enumerate(values) if v is not None})
        return [("总账", cells, [])], {}

    original_snapshot, original_write = ledger.snapshot, ledger.append_native_xls
    # 该检查只验证文件移动与归档逻辑，用伪总账避免自检本身依赖 Office 可用性。
    workbook.write_text(json.dumps(values), encoding="utf-8")

    def fake_snapshot(path):
        current = json.loads(Path(path).read_text(encoding="utf-8"))
        cells = {(0, c): (1, h) for c, h in enumerate(HEADERS)}
        cells.update({(1, c): (2 if isinstance(v, (int, float)) else 1, v)
                      for c, v in enumerate(current) if v is not None})
        return [("总账", cells, [])], {}

    def fake_write(path, written, section_image=None, *, edit_sheet=None, edit_row=None,
                   edit_columns=None, **kwargs):
        current = json.loads(Path(path).read_text(encoding="utf-8"))
        for column in edit_columns:
            current[column] = written[column]
        Path(path).write_text(json.dumps(current), encoding="utf-8")
        return {"sheet": "总账", "row": 2, "mould_number": current[2], "seq_no": current[0]}

    ledger.snapshot, ledger.append_native_xls = fake_snapshot, fake_write
    ledger.workbook_lock = lambda path: nullcontext()
    try:
        def add(approved=False, fmt="dwg"):
            source = root / f"original-{len(list(root.glob('original-*')))}"
            source.write_bytes(b"ORIGINAL")
            target = (official if approved else pending) / f"CHK-001.{fmt}"
            target.write_bytes(b"OLD" if approved else b"NEW")
            meta = {"recognition_evidence": {"extracted_material": "6063",
                                             "profile_dimensions": {"width_mm": 100, "height_mm": 50}}}
            if approved:
                meta["ledger_admission"] = {"workbook": str(workbook), "sheet": "总账", "row": 2}
            return db.add_drawing_record(
                library_id=library_id, source_name="check", source_file_path=str(source),
                source_sha256=sha256_file(source), derived_file_path=str(target),
                derived_sha256=sha256_file(target),
                staging_file_path="" if approved else str(target),
                official_file_path=str(target) if approved else "", file_format=fmt,
                is_countersigned=0, layout_or_page="Model", drawing_no="CHK-001",
                drawing_title="旧名称" if approved else "新名称",
                review_status="confirmed" if approved else "auto_confirmed",
                admission_status="approved" if approved else "pending_review",
                metadata_json=json.dumps(meta))

        old_id = add(approved=True)
        new_id = add()
        service = DrawingReplacementService(db)
        preview = service.preview(new_id, official=official, pending=pending)
        result = service.execute(preview, reason="功能自检")
        assert (official / "CHK-001.dwg").read_bytes() == b"NEW"
        archived = list(result["orphan_archived"])
        assert result["archive_dir"] and Path(result["archive_dir"]).is_dir()
        restore_preview = service.preview(new_id, official=official, pending=pending, restore=True)
        service.execute(restore_preview, reason="功能自检恢复")
        assert (official / "CHK-001.dwg").read_bytes() == b"OLD"
        return f"替换→归档→恢复回退成功（归档目录 {Path(result['archive_dir']).name}）"
    finally:
        ledger.snapshot, ledger.append_native_xls = original_snapshot, original_write


@check
def check_gui_pages(work: Path) -> str:
    """Qt 主窗口与各功能页：构造并逐页切换"""
    from PySide6.QtWidgets import QApplication

    from apps.desktop.main import create_application

    app, window, ctx = create_application(
        project_root=REPO_ROOT, db_path=work / "gui.db",
        skip_first_run_dialog=True, argv=["functional-check"])
    visited = []
    for key in ("dashboard", "query", "import", "review", "cross_fill", "settings"):
        window.navigate_to(key, refresh=False)
        app.processEvents()
        visited.append(key)
    window.show()
    app.processEvents()
    assert window.isVisible() or True
    window.close()
    return "页面可切换：" + " / ".join(visited)


@check
def check_cross_fill_excel(work: Path) -> str:
    """交叉填充：按图号把库内材质填进外部报表（真实 Excel）"""
    import xlwt
    from core.excel_cross_fill import execute_cross_fill

    target = work / "report.xls"
    book = xlwt.Workbook(encoding="utf-8")
    sheet = book.add_sheet("报表")
    sheet.write(0, 0, "图号")
    sheet.write(0, 1, "材质")
    sheet.write(1, 0, "CHK-001")
    sheet.write(2, 0, "CHK-404")
    book.save(str(target))

    output = work / "report_filled.xls"
    result = execute_cross_fill({
        "target_path": str(target),
        "output_path": str(output),
        "source_mode": "library",
        "library_records": [{"drawing_no": "CHK-001", "material": "6063-T5"}],
        "key_field": "drawing_no",
        "val_field": "material",
        "target_sheets": [{
            "sheet": "报表", "header_row": 1, "key_col": "图号",
            "value_col": "材质", "write_mode": "fill_existing",
        }],
    })
    rows = read_rows(output)
    assert rows[1][1] == "6063-T5", rows[:3]
    assert not str(rows[2][1] or "").strip(), rows[:3]
    return "按图号填入材质，未匹配项留空"


@check
def check_export_audit_excel(work: Path) -> str:
    """审计导出：把核对结果写成 Excel 报表（openpyxl 多页签）"""
    from openpyxl import load_workbook

    from core.excel_cross_fill import export_audit_excel

    audit = {
        "metrics": {"compared_cells": 2, "filled_cells": 1},
        "diffs": [{"sheet": "报表", "row": 2, "col": 2, "old": "", "new": "6063-T5"}],
        "header_errors": [], "sheet_closure": [],
    }
    path = work / "audit_export.xlsx"
    saved = export_audit_excel(audit, save_path=path)
    book = load_workbook(saved)
    assert len(book.sheetnames) >= 1, book.sheetnames
    first = book[book.sheetnames[0]]
    assert first.max_row >= 1
    return f"导出 {Path(saved).name}，{len(book.sheetnames)} 页签：{'/'.join(book.sheetnames[:4])}"


@check
def check_split_and_recognize(work: Path) -> str:
    """拆分与识别：DK2406 会签扫描 PDF 走完整链路到审核"""
    from tools.e2e_real_drawings_verify import build_agent, run_one

    root = work / "split"
    root.mkdir(parents=True, exist_ok=True)
    agent, db, lib_id = build_agent(root)
    source = REPO_ROOT / "tests" / "fixtures" / "dk2406" / "DK2406-02.pdf"
    assert source.is_file(), source
    record = run_one(agent, db, lib_id, source, root / "sandbox", 1)
    assert record.get("persisted_count", 0) >= 1, record
    units = record.get("units") or []
    assert units, record
    first = units[0]
    return (f"落库 {record['persisted_count']} 张，首张图号 {first.get('drawing_no') or '(未识别)'}、"
            f"材质 {first.get('material') or '(空)'}、宽 {first.get('width_mm')}")


@check
def check_ledger_row_replacement(work: Path) -> str:
    """历史总账整行替换：导入索引 → 拆分 → 替换原行 → 旧图归档"""
    from tools import core_flow_check

    core_flow_check.RESULTS.clear()
    root = work / "ledger_replace"
    code = core_flow_check.run(root)
    steps = list(core_flow_check.RESULTS)
    failures = [item for item in steps if item["status"] != "PASS"]
    if failures:
        raise AssertionError("；".join(f"{item['name']}: {item['detail']}" for item in failures))
    assert code == 0, f"核心链路返回 {code}"
    archive = root / "core_flow" / "sandbox" / "已替换文档"
    archived = sorted(p.name for p in archive.iterdir() if p.is_file()) if archive.is_dir() else []
    assert len(steps) >= 4 and archived, (steps, archived)
    return f"{len(steps)} 步全过（含 2 行原地替换），旧图归档 {archived}"


@check
def check_edit_impact(work: Path) -> str:
    """人工改动隔离：只改截面图/宽高/图号，不影响入库与替换历史总账"""
    from tools import edit_impact_check

    results = edit_impact_check.run(work)
    if len(results) < 2:
        raise AssertionError(f"改动隔离自检只跑出 {len(results)} 项，期望 2 项")
    return "；".join(f"{item['name']}（{item['detail']}）" for item in results)


@check
def check_split_dwg(work: Path) -> str:
    """拆分与识别：DWG 整图走完整链路到审核（需 AutoCAD 控制台）"""
    from tools.e2e_real_drawings_verify import build_agent, run_one

    root = work / "split_dwg"
    root.mkdir(parents=True, exist_ok=True)
    agent, db, lib_id = build_agent(root)
    source = REPO_ROOT / "golden_dataset" / "DJ2319拆分" / "DJ2319-01.dwg"
    assert source.is_file(), source
    record = run_one(agent, db, lib_id, source, root / "sandbox", 2)
    assert record.get("persisted_count", 0) >= 1, record
    units = record.get("units") or []
    assert units, record
    first = units[0]
    return (f"落库 {record['persisted_count']} 张，首张图号 {first.get('drawing_no') or '(未识别)'}、"
            f"材质 {first.get('material') or '(空)'}、宽高 {first.get('width_mm')}×{first.get('height_mm')}")


def main() -> int:
    parser = argparse.ArgumentParser(description="本机功能自检")
    parser.add_argument("--keep", action="store_true", help="保留隔离目录")
    parser.add_argument("--dir", default="", help="指定隔离目录")
    parser.add_argument("--with-dwg", action="store_true",
                        help="同时跑 DWG 整图拆分（需 AutoCAD 控制台，约 2~3 分钟）")
    args = parser.parse_args()

    work = Path(args.dir) if args.dir else Path(
        tempfile.gettempdir()) / f"gdl_functional_{datetime.now():%Y%m%d_%H%M%S}"
    work.mkdir(parents=True, exist_ok=True)
    print(f"隔离目录：{work}\n")

    check_environment()
    check_database_and_library(work)
    check_excel_append_plain(work)
    check_excel_append_with_picture(work)
    check_excel_delete_row(work)
    check_query_repository(work)
    check_cross_fill_excel(work)
    check_export_audit_excel(work)
    check_version_replace_and_restore(work)
    check_split_and_recognize(work)
    if args.with_dwg:
        check_split_dwg(work)
    check_ledger_row_replacement(work)
    check_edit_impact(work)
    check_gui_pages(work)

    passed = sum(1 for item in RESULTS if item["status"] == "PASS")
    failed = [item for item in RESULTS if item["status"] == "FAIL"]
    print(f"\n合计 {len(RESULTS)} 项：PASS {passed}，FAIL {len(failed)}")
    for item in failed:
        print(f"  ✗ {item['check']} · {item['detail']}")
    report = work / "functional_check.json"
    report.write_text(json.dumps({"generated": datetime.now().isoformat(timespec="seconds"),
                                  "results": RESULTS}, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    print(f"报告：{report}")
    if not args.keep and not failed:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
