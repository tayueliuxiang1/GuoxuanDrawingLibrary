"""人工改动隔离自检：拆分后只改截面图 / 宽高 / 图号，是否影响入库与替换历史总账。

三种改动各自只写一个数据库位置，不触碰拆分文件字节：
- 图号 → `drawings.drawing_no`（界面口径：整组同号，见 core/ledger_editor.save）
- 宽高 → `metadata.ledger_draft_fields`（中文表头名）+ `ledger_explicit_fields`（必须显式，
  否则 apply_draft_fields 会跳过宽高两列）
- 截面图 → `section_image_path` + 裁剪 PNG + `recognition_evidence.section_preview` 证据链，
  走界面同一个入口 `apply_manual_section_crop`

因此 `drawing_replacement.py` 的「图纸内容已变化」不会因这三项触发；但替换历史总账的
定位键就是图号（`ledger.replacement_values` 去总账第 2 列找唯一行），改图号会改变命中的行。

默认只跑 2 个主场景（约 10 秒）；`full=True` 追加 3 个边界场景（改图号撞总账其他行、
改图号入库撞材质冲突），用于现场排查，不作为默认验收项。

运行：
    .venv/Scripts/python.exe tools/edit_impact_check.py
    .venv/Scripts/python.exe tools/edit_impact_check.py --full
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

HEADERS = ["序号", "项目号", "模具编号", "材质", "截面图", "总宽（MM）", "总高（MM）",
           "型材定尺MM", "型材物料编码", "图纸类别cad/pdf/会签版", "模具是否可以正常使用",
           "模具存放地", "模具设计是否兼容挤压机通用化", "型材类型", "备注"]
COL_NO, COL_MATERIAL, COL_WIDTH, COL_HEIGHT, COL_ROLE = 2, 3, 5, 6, 9
NUMBERS = ("GX-001", "GX-002")
NEW_NUMBER = "GX-001-R2"


# ---------- 样本 ----------

def build_history_ledger(path: Path, prefilled_section: bool = False) -> None:
    """历史总账：表头 + 2 条记录，宽高与类别留空，等替换时由新图填。

    `prefilled_section=True` 时第 2 行 E 列写一条 DISPIMG 公式，模拟现场那种
    「每行本来就有截面图」的总账——旧版会在这里拒绝替换，是这次回归的重点。
    """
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
    if prefilled_section:
        # xlwt 不认 DISPIMG 函数，按文本写入即可：COM 读到的 Value2 非空，
        # 正好触发「该行已有截面图」的分支（现场那份是公式，分支相同）。
        sheet.write(1, 4, '=DISPIMG("ID_HISTORY_SECTION",1)')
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


def make_preview(path: Path) -> Path:
    """原始高清预览图：框选从这张图里裁。"""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (500, 320), (235, 235, 235))
    draw = ImageDraw.Draw(image)
    draw.rectangle([90, 70, 310, 210], outline="black", width=3)
    draw.line([90, 140, 310, 140], fill="black", width=2)
    image.save(path)
    return path


# ---------- 环境 ----------

def read_rows(path: Path) -> list[list]:
    import xlrd

    book = xlrd.open_workbook(str(path))
    sheet = book.sheet_by_index(0)
    return [[sheet.cell_value(r, c) for c in range(sheet.ncols)] for r in range(sheet.nrows)]


def cell(row: list, column: int):
    value = row[column] if column < len(row) else ""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def build_env(root: Path, prefilled_section: bool = False, official_pdf: bool = False):
    """历史总账 + 历史图纸目录 + 拆分，返回 (db, safety, pending, official, workbook, units)。"""
    from core.agent import AgentTaskMode, AgentTaskRequest
    from core.security import SafetyGuard
    from modules.ledger_linker import import_and_link_ledger
    from tools.e2e_real_drawings_verify import build_agent

    root.mkdir(parents=True, exist_ok=True)
    for sub in ("original_dataset", "golden_dataset", "assets", "history_drawings"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    agent, db, lib_id = build_agent(root)
    sandbox = root / "sandbox"
    pending, official = sandbox / "PendingReview", sandbox / "OfficialLibrary"
    safety = SafetyGuard([root / "original_dataset", root / "golden_dataset"])

    workbook = root / "history_ledger.xls"
    build_history_ledger(workbook, prefilled_section=prefilled_section)
    for number in NUMBERS:
        (root / "history_drawings" / f"{number}.dwg").write_bytes(f"OLD-{number}".encode())
    if official_pdf:
        # 正式库里已有同图号的 dwg + pdf（只登记在总账索引里），模拟现场
        # 「同一张图 cad+pdf 并存、这次只替换 dwg」的情形。
        official.mkdir(parents=True, exist_ok=True)
        (official / f"{NUMBERS[0]}.pdf").write_bytes(b"%PDF-1.4 old pdf")
        shutil.copy2(root / "history_drawings" / f"{NUMBERS[0]}.dwg",
                     official / f"{NUMBERS[0]}.dwg")
    import_and_link_ledger(
        db, workbook, root / "history_drawings", assets_dir=root / "assets",
        library_id=lib_id, safety_guard=safety, inspect_material=False,
    )
    if official_pdf:
        # 让索引指向正式库里那两份旧文件，跟现场「总账行关联正式库旧图」一致。
        with db.connect() as conn:
            conn.execute(
                "UPDATE ledger_file_links SET file_path=? WHERE file_path=?",
                (str(official / f"{NUMBERS[0]}.dwg"),
                 str(root / "history_drawings" / f"{NUMBERS[0]}.dwg")),
            )
    master = make_master_dxf(root / "master_2frames.dxf")
    request = AgentTaskRequest(
        intent=f"导入并拆分识别 {master.name}，进入审核",
        input_paths=[str(master)], library_id=lib_id, source_name=master.name,
        mode=AgentTaskMode.LOCAL_FIRST,
        idempotency_key=f"edit-impact-{uuid.uuid4().hex[:8]}",
        actor="edit_impact_check", allow_network_llm=False,
    )
    report = agent.run(request)
    db.stage_run_units_to_pending_review(str(getattr(report, "task_id", "")), pending, safety_guard=safety)
    units = [db.get_drawing(i) for i in (getattr(report, "persisted_drawing_ids", []) or [])]
    units = [u for u in units if u]
    if len(units) != len(NUMBERS):
        raise AssertionError(f"拆分应产出 {len(NUMBERS)} 个单元，实际 {len(units)} 个")
    return db, safety, pending, official, workbook, units


# ---------- 模拟界面的三种改动 ----------

def apply_dims(db, drawing_id: int, width: float, height: float) -> None:
    from modules import ledger_admission as ledger

    row = db.get_drawing(drawing_id)
    meta = json.loads(row["metadata_json"] or "{}")
    draft = dict(meta.get("ledger_draft_fields") or {})
    draft[ledger.HEADERS[5]] = width
    draft[ledger.HEADERS[6]] = height
    meta["ledger_draft_fields"] = draft
    explicit = list(meta.get("ledger_explicit_fields") or [])
    for header in (ledger.HEADERS[5], ledger.HEADERS[6]):
        if header not in explicit:
            explicit.append(header)
    meta["ledger_explicit_fields"] = explicit
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET metadata_json=? WHERE id=?",
                     (json.dumps(meta, ensure_ascii=False), drawing_id))


def apply_number(db, drawing_id: int, number: str) -> None:
    with db.connect() as conn:
        conn.execute("UPDATE drawings SET drawing_no=? WHERE id=?", (number, drawing_id))


def apply_section(db, drawing_id: int, output: Path, preview: Path) -> dict:
    from apps.desktop.views.review_page import apply_manual_section_crop

    return apply_manual_section_crop(
        db, drawing_id, (90, 70, 310, 210), source_path=preview, output_path=output)


def file_digests(units) -> dict:
    from core.hashing import sha256_file

    return {int(u["id"]): sha256_file(u["derived_file_path"]) for u in units}


# ---------- 场景 ----------

def _replace(db, safety, pending, official, target, workbook):
    from core.drawing_replacement import DrawingReplacementService

    service = DrawingReplacementService(db, safety)
    preview = service.preview(target["id"], official=official, pending=pending)
    row_no = int(preview["edits"]["edit_row"])
    result = service.execute(preview, reason="改动隔离自检-替换", allow_cross_volume=True)
    ids = result.get("drawing_ids") or []
    official_path = Path(db.get_drawing(int(ids[0]))["official_file_path"]) if ids else Path("")
    return row_no, official_path


def _approve(db, pending, official, target, number: str):
    result = db.approve_drawing_admission(
        target["id"], new_drawing_no=number, official_library_dir=official,
        pending_review_dir=pending, allow_cross_volume=True,
    )
    return Path(result.get("official_file_path") or "")


def scenario(work: Path, *, dims=None, section=False, number=None, action="replace",
             prefilled_section=False, official_pdf=False):
    """跑一个场景并返回 (status, detail)；预期被拒的场景不抛错，由调用方判定。"""
    from modules import ledger_admission as ledger

    root = work / f"{len(list(work.iterdir())) if work.is_dir() else 0:02d}_{action}_{dims or 'nodims'}"
    db, safety, pending, official, workbook, units = build_env(
        root, prefilled_section=prefilled_section, official_pdf=official_pdf)
    before = file_digests(units)
    target = next(u for u in units if str(u["drawing_no"]) == NUMBERS[0])
    preview_png = make_preview(root / "cad_preview.png")
    section_png = root / "manual_section.png"

    if dims:
        apply_dims(db, target["id"], *dims)
    if section:
        apply_section(db, target["id"], section_png, preview_png)
    if number:
        apply_number(db, target["id"], number)

    unchanged = before == file_digests(units)

    if action == "replace":
        try:
            row_no, official_path = _replace(db, safety, pending, official, target, workbook)
        except Exception as exc:  # noqa: BLE001 - 预期被拒的场景要看原文案
            return "BLOCK", f"{type(exc).__name__}: {exc}；拆分文件字节未变={unchanged}"
        row = read_rows(workbook)[row_no - 1]
        pictures = len(ledger.embedded_picture_manifest(workbook))
        archive = official.parent / "已替换文档"
        return "DONE", {
            "row": row_no, "no": cell(row, COL_NO), "width": cell(row, COL_WIDTH),
            "height": cell(row, COL_HEIGHT), "official": official_path.name or "(无)",
            "pictures": pictures, "unchanged": unchanged,
            "archived": sorted(p.name for p in archive.glob("*")) if archive.is_dir() else [],
            "pdf_in_official": (official / f"{cell(row, COL_NO)}.pdf").is_file(),
        }

    try:
        official_path = _approve(db, pending, official, target, number or str(target["drawing_no"]))
    except Exception as exc:  # noqa: BLE001
        return "BLOCK", f"{type(exc).__name__}: {exc}；拆分文件字节未变={unchanged}"
    rows = read_rows(workbook)
    row = rows[-1]
    pictures = len(ledger.embedded_picture_manifest(workbook))
    return "DONE", {
        "row": len(rows) - 1, "no": cell(row, COL_NO), "width": cell(row, COL_WIDTH),
        "height": cell(row, COL_HEIGHT), "official": official_path.name,
        "pictures": pictures, "unchanged": unchanged,
        "archived": [], "pdf_in_official": (official / f"{cell(row, COL_NO)}.pdf").is_file(),
    }


# ---------- 主流程 ----------

def run(work: Path, *, full: bool = False) -> list[dict]:
    """返回逐场景结果；任何与预期不符都抛 AssertionError（供 functional_check 记 FAIL）。"""
    root = work / "edit_impact"
    root.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []

    def add(name, detail):
        results.append({"name": name, "status": "PASS", "detail": detail})
        print(f"[PASS] {name} · {detail}", flush=True)

    # 1. 只改宽高 + 框选截面图 → 替换总账原行：宽高与截面图必须写进去
    _, r1 = scenario(root, dims=(175, 95), section=True)
    assert r1["row"] == 2, f"应替换总账第 2 行，实际第 {r1['row']} 行"
    assert r1["no"] == NUMBERS[0], f"总账模具编号应保持 {NUMBERS[0]}，实际 {r1['no']}"
    assert (r1["width"], r1["height"]) == (175, 95), f"总账宽高应为 175×95，实际 {r1['width']}×{r1['height']}"
    assert r1["pictures"] >= 1, "截面图未写入总账（DISPIMG 内嵌图形 0 个）"
    assert r1["official"] == f"{NUMBERS[0]}.dxf", f"正式库文件名应为 {NUMBERS[0]}.dxf，实际 {r1['official']}"
    assert r1["unchanged"], "拆分文件字节被改动，违反「界面改动不碰文件」约定"
    add("只改宽高+框选截面图，替换历史总账原行",
        f"第 {r1['row']} 行 {r1['no']} · {r1['width']}×{r1['height']} · 截面图 {r1['pictures']} 张 · "
        f"正式库 {r1['official']} · 拆分文件未变={r1['unchanged']}")

    # 2. 只改图号 → 正式入库：文件名与总账末行都用新图号
    _, r2 = scenario(root, number=NEW_NUMBER, action="approve")
    assert r2["row"] == len(NUMBERS) + 1, f"总账应新增 1 行到 {len(NUMBERS) + 1} 行，实际 {r2['row']} 行"
    assert r2["no"] == NEW_NUMBER, f"总账末行图号应为 {NEW_NUMBER}，实际 {r2['no']}"
    assert r2["official"] == f"{NEW_NUMBER}.dxf", f"正式库文件名应为 {NEW_NUMBER}.dxf，实际 {r2['official']}"
    assert r2["unchanged"], "拆分文件字节被改动"
    add("只改图号，正式入库（新增总账行）",
        f"总账 {len(NUMBERS) + 1} 行，末行 {r2['no']}；正式库 {r2['official']}；拆分文件未变={r2['unchanged']}")

    # 3. 该行本来就有截面图（现场常态）→ 替换要换掉旧图，不能报「禁止叠加」
    _, r3 = scenario(root, section=True, prefilled_section=True)
    assert r3["row"] == 2, f"应替换总账第 2 行，实际第 {r3['row']} 行"
    assert r3["pictures"] >= 1, "旧图行未被替换：总账里没有插入新截面图"
    assert r3["unchanged"], "拆分文件字节被改动"
    add("总账该行本来就有截面图时，替换换掉旧图",
        f"第 {r3['row']} 行 {r3['no']} · 总账内嵌图 {r3['pictures']} 张 · 正式库 {r3['official']}")

    # 4. 只替换 dwg 时，同图号的 pdf 必须留在正式库（不能被当总账原件一起归档）
    _, r4 = scenario(root, section=True, prefilled_section=True, official_pdf=True)
    assert r4["pdf_in_official"], "同图号 pdf 被移出正式库"
    assert all(".pdf" not in name.lower() for name in r4["archived"]), \
        f"pdf 被误归档：{r4['archived']}"
    add("只替换 dwg 时，同图号 pdf 保留在正式库",
        f"归档 {r4['archived']}；正式库 pdf 仍在={r4['pdf_in_official']}")

    if not full:
        return results

    # 3. 改图号（总账无此号）→ 替换必须被拒，而不是猜一行写进去
    status, detail = scenario(root, number=NEW_NUMBER)
    assert status == "BLOCK" and "唯一同模具编号" in str(detail), f"应有明确拒绝，实际 {status}: {detail}"
    add("改图号(总账无此号)后替换，被明确拒绝", str(detail))

    # 4. 改成总账里另一行的图号 → 会命中那一行（风险如实报告，行为符合当前设计）
    status, payload = scenario(root, number=NUMBERS[1])
    assert status == "DONE", f"应能替换（命中同号行），实际 {status}: {payload}"
    assert payload["row"] == 3 and payload["no"] == NUMBERS[1], \
        f"应命中第 3 行 {NUMBERS[1]}，实际第 {payload['row']} 行 {payload['no']}"
    add("改图号撞上总账其他行，替换命中该行（需人工核对行号）",
        f"命中第 {payload['row']} 行 {payload['no']}、正式库 {payload['official']}；原第 2 行未动")

    # 5. 改成总账已有图号 → 入库被材质冲突拦下，要求人工决定
    status, detail = scenario(root, number=NUMBERS[1], action="approve")
    assert status == "BLOCK" and "MAT-001" in str(detail), f"应被材质冲突拦下，实际 {status}: {detail}"
    add("改图号撞已有总账行后入库，被材质冲突拦下", str(detail))

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="人工改动隔离自检")
    parser.add_argument("--full", action="store_true", help="追加 3 个边界场景")
    parser.add_argument("--dir", default="", help="指定隔离目录")
    args = parser.parse_args()
    work = Path(args.dir) if args.dir else Path(tempfile.gettempdir()) / f"gdl_edit_impact_{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True, exist_ok=True)
    print(f"隔离目录：{work}\n", flush=True)
    try:
        results = run(work, full=args.full)
    except AssertionError as exc:
        print(f"[FAIL] 改动隔离自检 · {exc}", flush=True)
        return 1
    print(f"\n合计 {len(results)} 项：PASS {len(results)}，FAIL 0", flush=True)
    print(f"隔离目录保留：{work}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
