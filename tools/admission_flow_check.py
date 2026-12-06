"""新增入库自检：历史总账里没有的图，走完整业务链路入库是否都能成功。

覆盖 5 种现场常见情形，全部真实写回 WPS/Excel 并用 xlrd 读回核对：
1. 单张新图号入库（无截面图）→ 总账追加一行；
2. 单张新图号入库（带截面图）→ 追加一行且 DISPIMG 图形落入工作簿；
3. 连续多张新图号入库 → 行数与序号逐次递增；
4. 已入库图号重复入库 → 被拦截且总账不新增行；
5. 真实拆分（一张总图两个图框）产出 2 张新图 → 直接入库 → 追加两行。

运行：
    .venv/Scripts/python.exe tools/admission_flow_check.py
    .venv/Scripts/python.exe tools/admission_flow_check.py --keep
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
COL_SEQ, COL_NO, COL_MATERIAL, COL_WIDTH, COL_HEIGHT, COL_ROLE = 0, 2, 3, 5, 6, 9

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


def build_history_ledger(path: Path, numbers=("GX-001", "GX-002")) -> None:
    import xlwt

    book = xlwt.Workbook(encoding="utf-8")
    sheet = book.add_sheet("总账")
    for column, header in enumerate(HEADERS):
        sheet.write(0, column, header)
    for index, number in enumerate(numbers):
        sheet.write(index + 1, 0, index + 1)
        sheet.write(index + 1, 1, "GX")
        sheet.write(index + 1, 2, number)
        sheet.write(index + 1, 3, "6063-T5")
    book.save(str(path))


def make_png(path: Path) -> Path:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (240, 120), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 230, 110), outline="black", width=3)
    draw.line((10, 10, 230, 110), fill="black", width=2)
    image.save(path)
    return path


def sample_metadata(staged: Path, material: str, width: int, height: int,
                    section_png: Path | None = None) -> str:
    from core.hashing import sha256_file
    from modules.profile_dimensions import DIMENSION_RULE

    digest = sha256_file(staged)
    if section_png is not None:
        # 带截面图的样本要给出与真实识别一致的完整证据链：enrich 只有在
        # dimension_rule 为当前规则时才不会重算尺寸，而 section_matches_dimensions
        # 在带规则时会核对裁剪框，故必须同时声明 section_preview_bbox 与 crop_bbox。
        crop = [10.0, 10.0, 230.0, 110.0]
        dimensions = {
            "schema": 1,
            "dimension_rule": DIMENSION_RULE,
            "source_sha256": digest,
            "subject_verified": True,
            "source": "装配尺寸（自检样本）",
            "width_mm": width,
            "height_mm": height,
            "selected_annotations": {"width_mm": {"value_mm": width},
                                     "height_mm": {"value_mm": height}},
            "annotation_maxima": {"width_mm": width, "height_mm": height},
            "section_preview_ready": True,
            "section_preview_bbox": list(crop),
            "annotation_bbox": list(crop),
        }
    else:
        dimensions = {
            "schema": 1,
            "dimension_rule": DIMENSION_RULE,
            "source_sha256": digest,
            "subject_verified": True,
            "source": "装配尺寸（自检样本）",
            "width_mm": width,
            "height_mm": height,
            "selected_annotations": {"width_mm": {"value_mm": width},
                                     "height_mm": {"value_mm": height}},
            "annotation_maxima": {"width_mm": width, "height_mm": height},
        }
    evidence = {"extracted_material": material, "profile_dimensions": dimensions}
    if section_png is not None:
        # 截面图证据要求：规则名 + 已核实 + 源文件指纹一致 + 图片可读。
        evidence["section_preview"] = {
            "rule": "annotated_section_v1",
            "verified": True,
            "source_kind": "cad_preview_crop",
            "source_sha256": digest,
            "path": str(section_png),
            "sha256": sha256_file(section_png),
            "crop_bbox": list(crop),
        }
    return json.dumps({"recognition_evidence": evidence}, ensure_ascii=False)


def run(work: Path) -> int:
    from core.agent import AgentTaskMode, AgentTaskRequest
    from core.hashing import sha256_file
    from core.security import SafetyGuard
    from modules import ledger_admission as ledger
    from modules.ledger_linker import import_and_link_ledger
    from tools.e2e_real_drawings_verify import build_agent

    root = work / "admission_flow"
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("original_dataset", "golden_dataset", "assets", "history_drawings"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    agent, db, lib_id = build_agent(root)
    sandbox = root / "sandbox"
    pending, official = sandbox / "PendingReview", sandbox / "OfficialLibrary"
    safety = SafetyGuard([root / "original_dataset", root / "golden_dataset"])

    workbook = root / "history_ledger.xls"
    build_history_ledger(workbook)
    for number in ("GX-001", "GX-002"):
        (root / "history_drawings" / f"{number}.dwg").write_bytes(f"OLD-{number}".encode())
    imported = import_and_link_ledger(
        db, workbook, root / "history_drawings",
        assets_dir=root / "assets", library_id=lib_id,
        safety_guard=safety, inspect_material=False,
    )
    baseline_rows = len(read_rows(workbook))
    print(f"历史总账：{baseline_rows - 1} 条记录（表头 + {baseline_rows - 1} 条）", flush=True)

    section_png = make_png(root / "section.png")
    counter = {"index": 0}

    def admit(number: str, *, width: int, height: int, material: str = "AL6061-T6",
              with_section: bool = False, source: Path | None = None):
        counter["index"] += 1
        staged = pending / f"{number}.dxf"
        if staged.exists():
            staged.unlink()
        if source is None:
            import ezdxf

            doc = ezdxf.new("R2018")
            msp = doc.modelspace()
            msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
            msp.add_text("图号", dxfattribs={"insert": (250, 52), "height": 4.5})
            msp.add_text(number, dxfattribs={"insert": (330, 52), "height": 4.5})
            msp.add_text(f"材料: {material}", dxfattribs={"insert": (250, 4), "height": 3.5})
            doc.saveas(staged)
        else:
            shutil.copy2(source, staged)
        original = root / f"original_{counter['index']}_{staged.stem}.dxf"
        shutil.copy2(staged, original)
        drawing_id = db.add_drawing_record(
            library_id=lib_id, agent_run_id=f"admit_{counter['index']}",
            unit_id=f"u_{counter['index']}_{uuid.uuid4().hex[:6]}",
            source_file_path=str(original), source_sha256=sha256_file(original),
            source_name=original.name, file_format="dxf", layout_or_page="ModelFrame#1",
            drawing_no=number, drawing_title=f"新增入库样本 {number}",
            derived_file_path=str(staged), derived_sha256=sha256_file(staged),
            staging_file_path=str(staged), review_status="auto_confirmed",
            void_status="valid", admission_status="pending_review",
            metadata_json=sample_metadata(staged, material, width, height,
                                         section_png if with_section else None),
        )
        return db.approve_drawing_admission(
            drawing_id, new_drawing_no=number, official_library_dir=official,
            pending_review_dir=pending, allow_cross_volume=True,
        )

    # ---------- 1. 单张新图入库（无截面图） ----------
    result = admit("GX-301", width=110, height=55)
    rows = read_rows(workbook)
    row = rows[-1]
    ok = (len(rows) == baseline_rows + 1 and cell(row, COL_NO) == "GX-301"
          and cell(row, COL_MATERIAL) == "AL6061-T6"
          and cell(row, COL_WIDTH) == 110 and cell(row, COL_HEIGHT) == 55
          and "cad" in str(cell(row, COL_ROLE))
          and Path(result["official_file_path"]).is_file())
    record("1 单张新图号入库（总账无此图号）", "PASS" if ok else "FAIL",
           f"总账 {baseline_rows} → {len(rows)} 行，第 {len(rows)} 行 {cell(row, COL_NO)} / "
           f"{cell(row, COL_MATERIAL)} / {cell(row, COL_WIDTH)}×{cell(row, COL_HEIGHT)} / "
           f"{cell(row, COL_ROLE)}，正式库 {Path(result['official_file_path']).name}")

    # ---------- 2. 带截面图入库 ----------
    result = admit("GX-302", width=120, height=60, with_section=True)
    rows = read_rows(workbook)
    row = rows[-1]
    manifest = ledger.embedded_picture_manifest(workbook)
    ok = (len(rows) == baseline_rows + 2 and cell(row, COL_NO) == "GX-302"
          and bool(manifest) and Path(result["official_file_path"]).is_file())
    record("2 带截面图的新图号入库（DISPIMG）", "PASS" if ok else "FAIL",
           f"总账 → {len(rows)} 行，第 {len(rows)} 行 {cell(row, COL_NO)}，"
           f"工作簿内嵌图形 {len(manifest)} 个")

    # ---------- 3. 连续多张入库 ----------
    before = len(read_rows(workbook))
    seq_before = [cell(r, COL_SEQ) for r in read_rows(workbook)[1:]]
    for number, width, height in (("GX-303", 130, 65), ("GX-304", 140, 70)):
        admit(number, width=width, height=height, material="6063-T6")
    rows = read_rows(workbook)
    seq_after = [cell(r, COL_SEQ) for r in rows[1:]]
    ok = (len(rows) == before + 2
          and [cell(r, COL_NO) for r in rows[-2:]] == ["GX-303", "GX-304"]
          and all([cell(rows[-1], COL_WIDTH) == 140, cell(rows[-2], COL_WIDTH) == 130])
          and seq_after == list(range(1, len(seq_after) + 1)))
    record("3 连续多张新图号入库", "PASS" if ok else "FAIL",
           f"总账 {before} → {len(rows)} 行，序号 {seq_after}，"
           f"新增 {[cell(r, COL_NO) for r in rows[-2:]]}")

    # ---------- 4. 已入库图号重复入库被拦 ----------
    before = len(read_rows(workbook))
    blocked = ""
    try:
        admit("GX-301", width=110, height=55)
        blocked = "(未被拦截)"
    except Exception as exc:
        blocked = type(exc).__name__ + ": " + str(exc)[:120]
    rows = read_rows(workbook)
    record("4 已入库图号重复入库被拦截", "PASS" if len(rows) == before and blocked != "(未被拦截)" else "FAIL",
           f"总账行数保持 {len(rows)}，拦截原因：{blocked}")

    # ---------- 5. 真实拆分后直接入库 ----------
    import ezdxf

    master = root / "master_2frames.dxf"
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    split_numbers = ("GX-305", "GX-306")
    for index, number in enumerate(split_numbers):
        ox = index * 600.0
        msp.add_lwpolyline([(ox, 0), (ox + 420, 0), (ox + 420, 297), (ox, 297)], close=True)
        msp.add_lwpolyline([(ox + 240, 0), (ox + 420, 0), (ox + 420, 80), (ox + 240, 80)], close=True)
        msp.add_line((ox + 240, 40), (ox + 420, 40))
        msp.add_line((ox + 320, 0), (ox + 320, 80))
        msp.add_text("图号", dxfattribs={"insert": (ox + 250, 52), "height": 4.5})
        msp.add_text(number, dxfattribs={"insert": (ox + 330, 52), "height": 4.5})
        msp.add_text("材料: AL6061-T6", dxfattribs={"insert": (ox + 250, 4), "height": 3.5})
    doc.saveas(master)

    request = AgentTaskRequest(
        intent=f"导入并拆分识别 {master.name}，进入审核",
        input_paths=[str(master)], library_id=lib_id, source_name=master.name,
        mode=AgentTaskMode.LOCAL_FIRST, idempotency_key=f"admit-{uuid.uuid4().hex[:8]}",
        actor="admission_flow_check", allow_network_llm=False,
    )
    report = agent.run(request)
    db.stage_run_units_to_pending_review(
        str(getattr(report, "task_id", "") or ""), pending, safety_guard=safety)
    units = [db.get_drawing(i) for i in (getattr(report, "persisted_drawing_ids", []) or [])]
    units = [u for u in units if u]
    before = len(read_rows(workbook))
    admitted = []
    for unit in units:
        db.approve_drawing_admission(
            unit["id"], new_drawing_no=str(unit["drawing_no"]),
            official_library_dir=official, pending_review_dir=pending,
            allow_cross_volume=True,
        )
        admitted.append(str(unit["drawing_no"]))
    rows = read_rows(workbook)
    ok = (len(units) == 2 and len(rows) == before + 2
          and [cell(r, COL_NO) for r in rows[-2:]] == sorted(split_numbers, key=admitted.index))
    record("5 真实拆分后直接入库（2 个新图号）", "PASS" if ok else "FAIL",
           f"拆分 {len(units)} 张，入库 {admitted}，总账 {before} → {len(rows)} 行，"
           f"新增 {[cell(r, COL_NO) for r in rows[-2:]]}")

    print(f"\n总账最终 {len(rows) - 1} 条：{[cell(r, COL_NO) for r in rows[1:]]}", flush=True)
    print(f"正式库文件：{sorted(p.name for p in official.iterdir() if p.is_file())}", flush=True)
    leftover = sorted(p.name for p in pending.rglob('*') if p.is_file())
    print(f"待审核残留（第 4 项被拦截的重复件属预期）：{leftover}", flush=True)

    failed = [r for r in RESULTS if r["status"] != "PASS"]
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="新增入库自检")
    parser.add_argument("--keep", action="store_true", help="保留隔离目录便于复查")
    parser.add_argument("--dir", default=None, help="指定隔离目录")
    args = parser.parse_args()

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    work = Path(args.dir) if args.dir else Path(tempfile.mkdtemp(prefix=f"gdl_admit_{stamp}_"))
    work.mkdir(parents=True, exist_ok=True)
    print(f"隔离目录：{work}\n", flush=True)
    code = 1
    try:
        code = run(work)
    except Exception as exc:
        record("新增入库", "FAIL", f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        report_path = work / "admission_flow_check.json"
        report_path.write_text(json.dumps({"results": RESULTS}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告：{report_path}", flush=True)
        if not args.keep and code == 0:
            shutil.rmtree(work, ignore_errors=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
