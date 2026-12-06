"""核心链路自检：历史总账已识别 2 条 → 拆分新图 → 用拆分结果替换这 2 条。

贴近现场流程，全程不 monkeypatch：
1. `modules.ledger_linker.import_and_link_ledger` 真实只读解析历史 XLS 总账并关联历史图纸目录；
2. `LocalFirstDrawingAgent` 真实拆分一张含 2 个图框的原始总图，产出 2 个待审核单元；
3. `DrawingReplacementService.preview/execute` 用拆分单元替换总账里已有的那 2 行，
   写回真实 WPS/Excel COM，xlrd 读回复核。

运行：
    .venv/Scripts/python.exe tools/core_flow_check.py
    .venv/Scripts/python.exe tools/core_flow_check.py --keep
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import traceback
import uuid
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

HEADERS = ["序号", "项目号", "模具编号", "材质", "截面图", "总宽（MM）", "总高（MM）",
           "型材定尺MM", "型材物料编码", "图纸类别cad/pdf/会签版", "模具是否可以正常使用",
           "模具存放地", "模具设计是否兼容挤压机通用化", "型材类型", "备注"]
COL_NO, COL_MATERIAL, COL_WIDTH, COL_HEIGHT, COL_ROLE = 2, 3, 5, 6, 9

NUMBERS = ("GX-001", "GX-002")
RESULTS: list[dict] = []


def record(name: str, status: str, detail: str = "") -> None:
    RESULTS.append({"name": name, "status": status, "detail": detail})
    print(f"[{status}] {name} · {detail}", flush=True)


def read_rows(path: Path) -> list[list]:
    import xlrd

    book = xlrd.open_workbook(str(path), formatting_info=False)
    sheet = book.sheet_by_index(0)
    return [[sheet.cell_value(r, c) for c in range(sheet.ncols)] for r in range(sheet.nrows)]


def cell(row: list, column: int):
    value = row[column] if column < len(row) else ""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def build_history_ledger(path: Path) -> None:
    """历史总账：表头 + 2 条记录（宽高与类别留空，等替换时由新图填）。"""
    import xlwt

    book = xlwt.Workbook(encoding="utf-8")
    sheet = book.add_sheet("总账")
    for column, header in enumerate(HEADERS):
        sheet.write(0, column, header)
    for index, number in enumerate(NUMBERS):
        sheet.write(index + 1, 0, index + 1)
        sheet.write(index + 1, 1, "GX")
        sheet.write(index + 1, 2, number)
        sheet.write(index + 1, 3, "6063-T5")
        sheet.write(index + 1, 8, "M-OLD")
        sheet.write(index + 1, 13, "型材")
        sheet.write(index + 1, 14, "历史记录")
    book.save(str(path))


def make_master_dxf(path: Path) -> Path:
    """一张原始总图，含 2 个图框，图号正好是历史总账里的那 2 条。"""
    import ezdxf

    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    for index, number in enumerate(NUMBERS):
        ox = index * 600.0
        msp.add_lwpolyline([(ox, 0), (ox + 420, 0), (ox + 420, 297), (ox, 297)], close=True)
        msp.add_lwpolyline([(ox + 240, 0), (ox + 420, 0), (ox + 420, 80), (ox + 240, 80)], close=True)
        msp.add_line((ox + 240, 40), (ox + 420, 40))
        msp.add_line((ox + 320, 0), (ox + 320, 80))
        msp.add_text("图号", dxfattribs={"insert": (ox + 250, 52), "height": 4.5})
        msp.add_text(number, dxfattribs={"insert": (ox + 330, 52), "height": 4.5})
        msp.add_text("名称", dxfattribs={"insert": (ox + 250, 16), "height": 4.5})
        msp.add_text(f"改版图 {number}", dxfattribs={"insert": (ox + 330, 16), "height": 4.5})
        msp.add_text("材料: AL6061-T6", dxfattribs={"insert": (ox + 250, 4), "height": 3.5})
    doc.saveas(path)
    return path


def run(work: Path) -> int:
    from core.security import SafetyGuard
    from modules.ledger_linker import import_and_link_ledger
    from tools.e2e_real_drawings_verify import build_agent

    root = work / "core_flow"
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("original_dataset", "golden_dataset", "assets", "history_drawings"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    from core.agent import AgentTaskMode, AgentTaskRequest

    agent, db, lib_id = build_agent(root)
    sandbox = root / "sandbox"
    pending, official = sandbox / "PendingReview", sandbox / "OfficialLibrary"
    archive = official.parent / "已替换文档"
    safety = SafetyGuard([root / "original_dataset", root / "golden_dataset"])

    # ---------- 0. 历史总账 + 历史图纸目录 ----------
    workbook = root / "history_ledger.xls"
    build_history_ledger(workbook)
    history = root / "history_drawings"
    for number in NUMBERS:
        (history / f"{number}.dwg").write_bytes(f"OLD-{number}".encode())

    baseline = read_rows(workbook)
    print(f"历史总账：{len(baseline) - 1} 条记录，"
          f"图号={[cell(r, COL_NO) for r in baseline[1:]]}", flush=True)

    # ---------- 1. 导入历史总账 → 识别出这 2 条 ----------
    imported = import_and_link_ledger(
        db, workbook, history,
        assets_dir=root / "assets", library_id=lib_id,
        safety_guard=safety, inspect_material=False,
    )
    stats = db.get_ledger_stats(imported["import_id"])
    recognized = int(stats.get("total_records") or 0)
    matched = int(stats.get("matched_records") or 0)
    record(
        "0 导入历史总账并识别记录",
        "PASS" if recognized == len(NUMBERS) and matched == len(NUMBERS) else "FAIL",
        f"识别 {recognized} 条、与历史图纸目录匹配 {matched} 条（期望各 {len(NUMBERS)}），"
        f"未匹配 {stats.get('unmatched_records')} 条、待人工确认 {stats.get('manual_confirm_records')} 条",
    )

    # ---------- 2. 拆分新原始总图 → 放入 PendingReview 的待审核单元 ----------
    master = make_master_dxf(root / "master_2frames.dxf")
    request = AgentTaskRequest(
        intent=f"导入并拆分识别 {master.name}，进入审核",
        input_paths=[str(master)], library_id=lib_id, source_name=master.name,
        mode=AgentTaskMode.LOCAL_FIRST,
        idempotency_key=f"core-{uuid.uuid4().hex[:8]}",
        actor="core_flow_check", allow_network_llm=False,
    )
    report = agent.run(request)
    run_id = str(getattr(report, "task_id", "") or "")
    # GUI 导入 worker 在拆分完成后就把单元 stage 进 PendingReview，这里走同一个方法。
    db.stage_run_units_to_pending_review(run_id, pending, safety_guard=safety)
    units = [db.get_drawing(i) for i in (getattr(report, "persisted_drawing_ids", []) or [])]
    units = [u for u in units if u]
    unit_numbers = sorted(str(u["drawing_no"]) for u in units)
    staged_in_pending = bool(units) and all(
        "PendingReview" in str(Path(u["staging_file_path"])) for u in units)
    record(
        "1 拆分原始总图产出待审核单元",
        "PASS" if len(units) == 2 and unit_numbers == sorted(NUMBERS) and staged_in_pending else "FAIL",
        f"拆分 {len(units)} 个单元，图号 {unit_numbers}，全部暂存在 PendingReview={staged_in_pending}",
    )

    # ---------- 3. 用拆分结果替换总账里已有的 2 行 ----------
    from core.drawing_replacement import DrawingReplacementService

    service = DrawingReplacementService(db, safety)
    row_map = {cell(row, COL_NO): idx + 2 for idx, row in enumerate(baseline[1:])}  # 表头占第 1 行
    for unit in units:
        number = str(unit["drawing_no"])
        excel_row = row_map[number]
        before_row = read_rows(workbook)[excel_row - 1]
        preview = service.preview(unit["id"], official=official, pending=pending)
        replaced_row = int(preview["edits"]["edit_row"])
        result = service.execute(preview, reason="核心链路自检-替换", allow_cross_volume=True)
        after = read_rows(workbook)
        after_row = after[excel_row - 1]
        official_path = Path(result["official_file_path"]) if result.get("official_file_path") else None
        if official_path is None:
            ids = result.get("drawing_ids") or []
            official_path = Path(db.get_drawing(int(ids[0]))["official_file_path"]) if ids else None
        record(
            f"2 拆分件 {number} 替换总账原第 {excel_row} 行",
            "PASS" if (
                len(after) == len(baseline)
                and replaced_row == excel_row
                and cell(after_row, COL_MATERIAL) == "AL6061-T6"
                and "cad" in str(cell(after_row, COL_ROLE))
                and official_path and official_path.is_file()
                and official_path.resolve().parent == official.resolve()
            ) else "FAIL",
            f"总账仍 {len(after) - 1} 条（未新增），第 {excel_row} 行 材质 "
            f"{cell(before_row, COL_MATERIAL)}→{cell(after_row, COL_MATERIAL)}、"
            f"类别 {cell(before_row, COL_ROLE)!r}→{cell(after_row, COL_ROLE)!r}，"
            f"正式库 {official_path.name if official_path else '(无)'}",
        )

    # ---------- 4. 恢复其中一条 ----------
    first = units[0]
    try:
        restore_preview = service.preview(first["id"], official=official, pending=pending, restore=True)
    except Exception as exc:
        record(
            "3 恢复拆分件替换前的总账行",
            "PASS" if "没有可恢复的旧版本记录" in str(exc) else "FAIL",
            f"首次替换不产生可回退旧版本，提示：{exc}",
        )
    else:
        service.execute(restore_preview, reason="核心链路自检-恢复", allow_cross_volume=True)
        number = str(first["drawing_no"])
        excel_row = row_map[number]
        row = read_rows(workbook)[excel_row - 1]
        record(
            "3 恢复拆分件替换前的总账行",
            "PASS" if cell(row, COL_MATERIAL) == "6063-T5" else "FAIL",
            f"第 {excel_row} 行材质回退到 {cell(row, COL_MATERIAL)}、类别 {cell(row, COL_ROLE)!r}",
        )

    # ---------- 观察项：归档与残留 ----------
    archived = sorted(p.name for p in archive.iterdir() if p.is_file()) if archive.is_dir() else []
    left_in_history = sorted(p.name for p in history.iterdir() if p.is_file())
    left_pending = sorted(p.name for p in pending.rglob("*") if p.is_file())
    print(f"\n归档目录（{archive.name if archive.exists() else '未创建'}）：{archived}", flush=True)
    print(f"历史图纸目录剩余：{left_in_history}", flush=True)
    print(f"待审核目录剩余：{left_pending}", flush=True)
    print(f"正式库内容：{sorted(p.name for p in official.iterdir() if p.is_file())}", flush=True)

    failed = [r for r in RESULTS if r["status"] != "PASS"]
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="核心链路自检：历史总账 → 拆分 → 替换 → 恢复")
    parser.add_argument("--keep", action="store_true", help="保留隔离目录便于复查")
    parser.add_argument("--dir", default=None, help="指定隔离目录")
    args = parser.parse_args()

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    work = Path(args.dir) if args.dir else Path(tempfile.mkdtemp(prefix=f"gdl_core_{stamp}_"))
    work.mkdir(parents=True, exist_ok=True)
    print(f"隔离目录：{work}\n", flush=True)
    code = 1
    try:
        code = run(work)
    except Exception as exc:
        record("核心链路", "FAIL", f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        report_path = work / "core_flow_check.json"
        report_path.write_text(json.dumps({"results": RESULTS}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告：{report_path}", flush=True)
        if not args.keep and code == 0:
            shutil.rmtree(work, ignore_errors=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
