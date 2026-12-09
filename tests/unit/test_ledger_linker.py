"""Excel 历史总账只读解析、单元格锚点嵌图、规则 B 材质冲突与文件关联单元测试。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Dict

import openpyxl
import pymupdf
import pytest
from openpyxl.drawing.image import Image as XLImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, OneCellAnchor, TwoCellAnchor
from openpyxl.drawing.xdr import XDRPositiveSize2D
from PIL import Image as PILImage

from core.database import DatabaseManager
from core.hashing import sha256_file
from core.security import ProtectedPathError, SafetyGuard
from modules.ledger_linker import (
    classify_drawing_filename,
    import_and_link_ledger,
)


def _make_png_bytes(color: tuple[int, int, int]) -> bytes:
    img = PILImage.new("RGB", (48, 28), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _create_vector_pdf(path: Path, lines: list[str]) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for ln in lines:
        page.insert_text((72, y), ln, fontsize=12)
        y += 20
    doc.save(str(path))
    doc.close()


def _build_synthetic_ledger_workbook(
    xlsx_path: Path,
    tmp_dir: Path,
) -> Path:
    """生成带精确锚点图、跨行歧义图、重号行、合金别名与真实材质冲突的只读测试工作簿。"""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"

    ws.append(["测试型材库历史总账"])
    ws.append(["序号", "项目号", "模具编号", "材质", "截面图", "型材类型", "备注"])
    ws.append([1, "PRJ-1", "A-01", "6063-T5", "", "边框型材", "正常多文件"])
    ws.append([2, "PRJ-2", "DUP-01", "6061-T6", "", "支架型材", "重号行1"])
    ws.append([3, "PRJ-3", "DUP-01", "6063-T5", "", "底板型材", "重号行2"])
    ws.append([4, "PRJ-4", "AL-01", "6005-T6", "", "横梁型材", "合金前缀AL等价"])
    ws.append([5, "PRJ-5", "CONF-01", "6063-T5", "", "纵梁型材", "真实T5/T6冲突"])
    ws.append([6, "PRJ-6", "MISS-01", "6061-T6", "", "封板型材", "无图纸行"])

    img1_path = tmp_dir / "sec_a01.png"
    img1_path.write_bytes(_make_png_bytes((20, 120, 220)))
    img1 = XLImage(str(img1_path))
    # 精确锚定第 3 行第 5 列 (0-based row=2, col=4)
    img1.anchor = OneCellAnchor(
        _from=AnchorMarker(col=4, colOff=0, row=2, rowOff=0),
        ext=XDRPositiveSize2D(cx=457200, cy=266700),
    )
    ws.add_image(img1)

    img_amb_path = tmp_dir / "sec_amb.png"
    img_amb_path.write_bytes(_make_png_bytes((220, 60, 60)))
    img_amb = XLImage(str(img_amb_path))
    # 故意跨第 4 行到第 5 行 (0-based row 3 -> 5)，绝不应猜测归属任意一行
    img_amb.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=4, colOff=0, row=3, rowOff=0),
        to=AnchorMarker(col=4, colOff=0, row=5, rowOff=50000),
    )
    ws.add_image(img_amb)

    wb.save(str(xlsx_path))
    wb.close()
    return xlsx_path


def _populate_synthetic_drawing_folder(folder: Path) -> Dict[str, str]:
    folder.mkdir(parents=True, exist_ok=True)
    # 符合基础与两条允许规则的文件
    (folder / "A-01.dwg").write_bytes(b"AC1032_DUMMY_DWG_A01")
    (folder / "DUP-01.dwg").write_bytes(b"AC1032_DUMMY_DWG_DUP01")
    _create_vector_pdf(folder / "A-01.pdf", ["图号: A-01", "材料: 6063-T5"])
    _create_vector_pdf(folder / "A-01(1).pdf", ["图号: A-01", "材料: AL6063-T5"])
    _create_vector_pdf(folder / "A-01_会签.pdf", ["图号: A-01", "材料: 6063-T5"])
    _create_vector_pdf(folder / "A-01会签.pdf", ["图号: A-01", "材料: 6063-T5"])
    _create_vector_pdf(folder / "AL-01.pdf", ["图号: AL-01", "材料: AL6005-T6"])
    _create_vector_pdf(folder / "CONF-01.pdf", ["图号: CONF-01", "材料: 6063-T6"])

    # 非规则允许的词尾 / 无对应图号文件：必须落入未关联，绝不猜测
    _create_vector_pdf(folder / "A-01_v2.pdf", ["图号: A-01", "材料: 6063-T5"])
    _create_vector_pdf(folder / "A-01（副本）.pdf", ["图号: A-01", "材料: 6063-T5"])
    _create_vector_pdf(folder / "ORPHAN-99.pdf", ["图号: ORPHAN-99", "材料: 6061-T6"])

    return {p.name: sha256_file(p) for p in sorted(folder.iterdir()) if p.is_file()}


def test_classify_drawing_filename_strict_rules(tmp_path: Path) -> None:
    p1 = tmp_path / "DJ2408-01.dwg"
    p2 = tmp_path / "DJ2408-01(1).pdf"
    p3 = tmp_path / "DJ2408-01_会签.pdf"
    p4 = tmp_path / "DJ2408-01会签.pdf"
    p5 = tmp_path / "DJ2408-01（副本）.pdf"
    p6 = tmp_path / "DJ2408-01_v2.pdf"
    for p in (p1, p2, p3, p4, p5, p6):
        p.write_bytes(b"test")

    r1 = classify_drawing_filename(p1)
    assert r1 and r1["detected_drawing_no"] == "DJ2408-01" and r1["file_role"] == "cad"

    r2 = classify_drawing_filename(p2)
    assert r2 and r2["detected_drawing_no"] == "DJ2408-01" and r2["is_duplicate_copy"] is True

    r3 = classify_drawing_filename(p3)
    assert r3 and r3["detected_drawing_no"] == "DJ2408-01" and r3["file_role"] == "countersign"

    r4 = classify_drawing_filename(p4)
    assert r4 and r4["detected_drawing_no"] == "DJ2408-01" and r4["file_role"] == "countersign"

    # 不做额外后缀猜图号：保留完整词尾以便落入未关联清单
    r5 = classify_drawing_filename(p5)
    assert r5 and r5["detected_drawing_no"] != "DJ2408-01"
    r6 = classify_drawing_filename(p6)
    assert r6 and r6["detected_drawing_no"] != "DJ2408-01"


def test_ledger_readonly_anchor_linking_material_conflict_and_idempotency(
    isolated_workspace: Path,
    test_db: DatabaseManager,
) -> None:
    lib_id = test_db.create_library(
        code="GX-TEST", name="总账测试库", root_path=str(isolated_workspace)
    )
    excel_path = _build_synthetic_ledger_workbook(
        isolated_workspace / "synthetic_ledger.xlsx",
        isolated_workspace,
    )
    drawing_dir = isolated_workspace / "raw_library"
    raw_hashes_before = _populate_synthetic_drawing_folder(drawing_dir)
    excel_sha_before = sha256_file(excel_path)

    assets_dir = isolated_workspace / "sandbox" / "ledger_assets"
    guard = SafetyGuard([isolated_workspace / "original_dataset", isolated_workspace / "golden_dataset"])

    res1 = import_and_link_ledger(
        test_db,
        excel_path,
        drawing_dir,
        assets_dir=assets_dir,
        library_id=lib_id,
        safety_guard=guard,
        inspect_material=True,
    )
    stats1 = res1["stats"]
    assert stats1["total_records"] == 6
    assert stats1["matched_records"] == 3  # A-01, AL-01, CONF-01
    assert stats1["unmatched_records"] == 1  # MISS-01
    assert stats1["manual_confirm_records"] == 2  # DUP-01 x 2
    assert stats1["duplicate_no_records"] == 2
    assert stats1["material_conflict_records"] == 1  # CONF-01
    assert stats1["unlinked_files_count"] == 3  # A-01_v2, A-01（副本）, ORPHAN-99
    assert stats1["images_extracted_count"] == 2
    assert stats1["ambiguous_images_count"] == 1  # 跨多行图绝不猜测绑定

    # drawings 表必须完全不受污染
    assert len(test_db.list_drawings()) == 0

    # A-01: 多文件关联 + 精确绑定第 3 行图片
    a01_rows = test_db.search_ledger_records(res1["import_id"], drawing_no_query="A-01")
    assert len(a01_rows) == 1
    a01_det = test_db.get_ledger_record_detail(a01_rows[0]["id"])
    assert a01_det is not None
    assert a01_det["matched_file_count"] == 5
    assert a01_det["matched_file_types"] == "dwg+pdf+会签"
    assert a01_det["image_bind_status"] == "matched"
    assert Path(a01_det["section_image_path"]).is_file()
    assert not a01_det["has_material_conflict"]

    # AL-01: AL6005-T6 与 6005-T6 合金前缀别名合法，不得误报冲突
    al01 = test_db.search_ledger_records(res1["import_id"], drawing_no_query="AL-01")[0]
    assert al01["match_status"] == "已匹配"
    assert al01["has_material_conflict"] == 0

    # CONF-01: 规则 B 保留「已匹配」+ 材质冲突告警
    conf01 = test_db.search_ledger_records(res1["import_id"], drawing_no_query="CONF-01")[0]
    assert conf01["match_status"] == "已匹配"
    assert conf01["has_material_conflict"] == 1
    assert "6063-T5" in conf01["material_conflict_detail"]
    assert "6063-T6" in conf01["material_conflict_detail"]

    # 跨多行歧义图片绝对未绑定到 DUP-01 或其他行，且出现在异常明细中
    dup_rows = test_db.search_ledger_records(res1["import_id"], drawing_no_query="DUP-01")
    assert len(dup_rows) == 2
    assert all(r["match_status"] == "待人工确认" for r in dup_rows)
    assert all(r["has_duplicate_no"] == 1 for r in dup_rows)
    assert all(not r["section_image_path"] for r in dup_rows)
    amb_imgs = test_db.list_ledger_unmatched_images(res1["import_id"])
    assert len(amb_imgs) == 1
    assert amb_imgs[0]["bind_status"] == "ambiguous"

    # 未关联清单必须严格包含未被允许后缀猜中的文件
    unlinked = test_db.list_ledger_unlinked_files(res1["import_id"])
    assert sorted(u["file_name"] for u in unlinked) == [
        "A-01_v2.pdf",
        "A-01（副本）.pdf",
        "ORPHAN-99.pdf",
    ]

    # 人工确认其中一条重号记录，二次幂等重导不应翻倍且保留人工确认结果
    test_db.confirm_ledger_duplicate_record(dup_rows[0]["id"], comment="人工核实为PRJ-2对应图纸")
    stats_after_confirm = test_db.get_ledger_stats(res1["import_id"])
    assert stats_after_confirm["matched_records"] == 4
    assert stats_after_confirm["manual_confirm_records"] == 1

    res2 = import_and_link_ledger(
        test_db,
        excel_path,
        drawing_dir,
        assets_dir=assets_dir,
        library_id=lib_id,
        safety_guard=guard,
        inspect_material=True,
    )
    assert res2["import_id"] == res1["import_id"]
    assert len(test_db.list_ledger_imports()) == 1
    assert res2["stats"]["matched_records"] == 4
    assert res2["stats"]["manual_confirm_records"] == 1

    # 原 Excel 与原图纸目录文件 100% 零改动
    assert sha256_file(excel_path) == excel_sha_before
    raw_hashes_after = {
        p.name: sha256_file(p) for p in sorted(drawing_dir.iterdir()) if p.is_file()
    }
    assert raw_hashes_after == raw_hashes_before


def test_xlsx_wps_dispimg_formula_and_safety_guard(
    isolated_workspace: Path,
    test_db: DatabaseManager,
) -> None:
    """验证 .xlsx 中 WPS =DISPIMG 公式机制精确绑定以及 SafetyGuard 写保护拦截。"""
    xlsx_path = isolated_workspace / "wps_dispimg.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["序号", "图号", "材质", "截面图"])
    ws.append([1, "W-01", "6061-T6", '=DISPIMG("ID_W01_TEST",1)'])
    wb.save(str(xlsx_path))
    wb.close()

    # 注入 WPS xl/cellImages.xml、rels 与对应 PNG
    img_bytes = _make_png_bytes((30, 180, 90))
    orig_bytes = xlsx_path.read_bytes()
    with zipfile.ZipFile(io.BytesIO(orig_bytes), "r") as zin, zipfile.ZipFile(
        xlsx_path, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr(
            "xl/cellImages.xml",
            (
                '<etc:cellImages xmlns:etc="http://www.wps.cn/officeDocument/2017/etCustomData" '
                'xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<etc:cellImage><etc:pic><etc:nvPicPr>'
                '<xdr:cNvPr id="1" name="ID_W01_TEST"/>'
                '</etc:nvPicPr><etc:blipFill>'
                '<a:blip r:embed="rId1"/>'
                '</etc:blipFill></etc:pic></etc:cellImage>'
                '</etc:cellImages>'
            ),
        )
        zout.writestr(
            "xl/_rels/cellImages.xml.rels",
            (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                'Target="media/image_w01.png"/>'
                '</Relationships>'
            ),
        )
        zout.writestr("xl/media/image_w01.png", img_bytes)

    drawing_dir = isolated_workspace / "raw_wps"
    drawing_dir.mkdir()
    (drawing_dir / "W-01.dwg").write_bytes(b"AC1032_W01")

    guard = SafetyGuard([isolated_workspace / "original_dataset"])
    with pytest.raises(ProtectedPathError):
        import_and_link_ledger(
            test_db,
            xlsx_path,
            drawing_dir,
            assets_dir=isolated_workspace / "original_dataset" / "forbidden",
            safety_guard=guard,
        )

    res = import_and_link_ledger(
        test_db,
        xlsx_path,
        drawing_dir,
        assets_dir=isolated_workspace / "sandbox" / "ledger_assets",
        safety_guard=guard,
    )
    rows = test_db.search_ledger_records(res["import_id"], drawing_no_query="W-01")
    assert len(rows) == 1
    assert rows[0]["image_bind_status"] == "matched"
    assert Path(rows[0]["section_image_path"]).is_file()
    assert rows[0]["match_status"] == "已匹配"


def test_current_ledger_uses_creation_time_and_official_dir(
    isolated_workspace: Path, test_db: DatabaseManager
) -> None:
    """替换旧总账行不能把旧批次刷成「当前总账」。"""
    old_dir = isolated_workspace / "old_library"
    new_dir = isolated_workspace / "new_library"
    old_dir.mkdir()
    new_dir.mkdir()
    old_book = old_dir / "old.xls"
    new_book = new_dir / "new.xls"
    old_book.write_bytes(b"old")
    new_book.write_bytes(b"new")

    with test_db.connect() as conn:
        conn.execute(
            "INSERT INTO ledger_imports "
            "(library_id, workbook_path, workbook_sha256, drawing_dir_path, created_at, updated_at) "
            "VALUES (NULL, ?, ?, ?, ?, ?)",
            (str(old_book), "old-sha", str(old_dir), "2026-01-01T00:00:00", "2026-12-07T13:00:00"),
        )
        conn.execute(
            "INSERT INTO ledger_imports "
            "(library_id, workbook_path, workbook_sha256, drawing_dir_path, created_at, updated_at) "
            "VALUES (NULL, ?, ?, ?, ?, ?)",
            (str(new_book), "new-sha", str(new_dir), "2026-06-01T00:00:00", "2026-06-01T00:00:00"),
        )

    imports = test_db.list_ledger_imports()
    assert Path(imports[0]["workbook_path"]) == new_book

    from apps.desktop.html_catalog_sync import resolve_active_ledger_excel

    class Ctx:
        active_library_id = None
        db = test_db
        official_library_dir = old_dir

    assert resolve_active_ledger_excel(Ctx()) == old_book.resolve()
    assert test_db.get_current_ledger_import(None)["workbook_path"] == str(new_book)


def test_current_ledger_does_not_cross_libraries(tmp_path, test_db):
    from types import SimpleNamespace

    from apps.desktop.html_catalog_sync import resolve_active_ledger_excel
    from apps.desktop.views.workflow_actions import ledger_reason

    first = test_db.create_library("CUR-A", "当前库", str(tmp_path))
    other = test_db.create_library("CUR-B", "另一图库", str(tmp_path))
    official = tmp_path / "official"
    official.mkdir()
    for library_id, name in ((first, "current.xls"), (other, "other.xls")):
        workbook = tmp_path / name
        workbook.write_bytes(b"test")
        test_db.save_ledger_import(
            library_id=library_id, workbook_path=str(workbook), workbook_sha256=name,
            drawing_dir_path=str(official), records=[], images=[], unlinked_files=[],
        )
    with test_db.connect() as conn:
        conn.execute("UPDATE ledger_imports SET updated_at='2099-01-01' WHERE library_id=?", (other,))

    ctx = SimpleNamespace(db=test_db, active_library_id=first, official_library_dir=official)
    assert test_db.get_latest_ledger_import()["library_id"] == other
    assert resolve_active_ledger_excel(ctx) == tmp_path / "current.xls"
    assert ledger_reason(ctx) == ""

    (tmp_path / "current.xls").unlink()
    test_db.set_state("last_ledger_excel_path", str(tmp_path / "other.xls"))
    assert resolve_active_ledger_excel(ctx) is None
    assert ledger_reason(ctx) == "源总账文件不存在"
