"""第三轮资料盘点、Excel台账解析、三方核对及图号/图框引擎升级单元测试。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import ezdxf
import openpyxl
from PIL import Image

from core.hashing import sha256_file
from modules.cad_parser import detect_frameless_clusters, detect_frames_in_layout
from modules.dataset_inventory import export_inventory_artifacts, scan_dataset_inventory
from modules.drawing_identity import (
    extract_candidates_from_text_items,
    extract_drawing_title_and_material,
    resolve_drawing_identity,
)
from modules.excel_catalog import parse_excel_catalog
from modules.library_audit import (
    AuditedDrawingFile,
    canonicalize_filename_to_code,
    normalize_material_alias,
    render_three_way_audit_markdown,
    run_three_way_audit,
)


def test_dataset_inventory_scan_duplicates_and_corrupt_detection(tmp_path: Path) -> None:
    orig = tmp_path / "original_dataset"
    gold = tmp_path / "golden_dataset" / "拆分结果"
    orig.mkdir(parents=True)
    gold.mkdir(parents=True)

    # 创建正常 DXF 与完全一致的重复副本，及损坏的伪 DWG 文件
    d1 = ezdxf.new("R2018")
    d1.modelspace().add_line((0, 0), (100, 100))
    d1.saveas(orig / "CN2337型材图.dxf")

    bad_dwg = orig / "broken.dwg"
    bad_dwg.write_bytes(b"NOT_A_VALID_DWG_" + b"X" * 600)

    (gold / "CN2337-01.dxf").write_bytes((orig / "CN2337型材图.dxf").read_bytes())

    inv = scan_dataset_inventory(tmp_path)
    assert inv.total_files == 3
    assert len(inv.exact_sha256_duplicates) == 1
    assert len(inv.unreadable_files) == 1
    assert inv.unreadable_files[0]["relative_path"] == "original_dataset/broken.dwg"

    out = export_inventory_artifacts(inv, tmp_path / "reports")
    assert Path(out["csv_path"]).is_file()
    assert Path(out["sha256_manifest_path"]).is_file()
    assert Path(out["report_md_path"]).is_file()


def test_excel_catalog_parses_multiline_headers_images_and_wps(tmp_path: Path) -> None:
    xlsx = tmp_path / "catalog.xlsx"
    img_path = tmp_path / "sec.png"
    Image.new("RGB", (40, 30), (20, 40, 80)).save(img_path)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["象铝挤压型材库"])
    ws.append(["序号", "项目号", "模具编号", "材质", "截面图", "总宽（MM）", "总高（MM）", "图纸类别\ncad/pdf/会签版"])
    ws.append([1, "CN2337", "CN2337-01", "AL6005-T6", "", 22.5, 54.0, "cad"])
    ws.append([2, "", "", "", "", "", "", ""])  # 纯空白占位行应忽略

    from openpyxl.drawing.image import Image as XLImage

    xl_img = XLImage(str(img_path))
    ws.add_image(xl_img, "E3")
    wb.save(xlsx)
    wb.close()

    parsed = parse_excel_catalog(xlsx)
    assert parsed.header_row_number == 2
    assert parsed.data_records_count == 1
    assert parsed.empty_template_rows == 1
    assert parsed.drawingml_images_count == 1
    assert parsed.records[0].normalized_drawing_no == "CN2337-01"
    assert parsed.records[0].has_section_image is True
    assert parsed.has_wps_cellimages is False

    # 追加模拟 xl/cellimages.xml 以检验 WPS 嵌图识别
    wps_xlsx = tmp_path / "wps_tpl.xlsx"
    with zipfile.ZipFile(xlsx, "r") as zin, zipfile.ZipFile(wps_xlsx, "w") as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("xl/cellimages.xml", "<cellImages/>")
    parsed_wps = parse_excel_catalog(wps_xlsx)
    assert parsed_wps.has_wps_cellimages is True


def test_library_audit_distinguishes_legal_aliases_and_true_mismatches() -> None:
    assert canonicalize_filename_to_code("DK2406-01会签.pdf") == "DK2406-01"
    assert normalize_material_alias("AL6005-T6")[1] == normalize_material_alias("6005-T6")[1]
    assert normalize_material_alias("6063-T5")[1] != normalize_material_alias("6063-T6")[1]

    from modules.excel_catalog import ExcelCatalogRecord

    ex_records = [
        ExcelCatalogRecord(row_number=3, drawing_no="DK2406-01", normalized_drawing_no="DK2406-01", material="AL6061-T6", has_section_image=True),
        ExcelCatalogRecord(row_number=4, drawing_no="CN2337-01", normalized_drawing_no="CN2337-01", material="AL6005-T6", has_section_image=True),
        ExcelCatalogRecord(row_number=5, drawing_no="MISSING-99", normalized_drawing_no="MISSING-99", material="6061-T6", has_section_image=True),
        ExcelCatalogRecord(row_number=6, drawing_no="JA-12", normalized_drawing_no="JA-12", material="6063-T5", has_section_image=True),
    ]
    files = [
        AuditedDrawingFile(file_path="a", relative_path="DK2406-01会签.pdf", filename="DK2406-01会签.pdf", file_format="PDF", sha256="1", internal_code="DK2406-01", internal_material="AL6061-T6"),
        AuditedDrawingFile(file_path="b1", relative_path="CN2337-01.dwg", filename="CN2337-01.dwg", file_format="DWG", sha256="2", internal_code="CN2337-01", internal_material="6005-T6"),
        AuditedDrawingFile(file_path="b2", relative_path="CN2337-01.pdf", filename="CN2337-01.pdf", file_format="PDF", sha256="3", internal_code="CN2337-01", internal_material="6005-T6"),
        AuditedDrawingFile(file_path="c", relative_path="JA-12.dwg", filename="JA-12.dwg", file_format="DWG", sha256="4", internal_code="JA-12", internal_material="6063-T6"),
        AuditedDrawingFile(file_path="d", relative_path="ORPHAN-01.dwg", filename="ORPHAN-01.dwg", file_format="DWG", sha256="5", internal_code="ORPHAN-01"),
    ]

    rep = run_three_way_audit(excel_records=ex_records, drawing_files=files)
    s = rep["summary"]
    assert s["excel_without_file_count"] == 1  # MISSING-99
    assert s["file_without_excel_count"] == 1  # ORPHAN-01
    assert s["legitimate_multi_format_groups_count"] == 1  # CN2337-01.dwg + .pdf
    assert s["duplicate_same_format_files_count"] == 0
    assert s["excel_content_mismatch_count"] == 1  # JA-12 6063-T5 vs 6063-T6
    assert len(rep["material_format_notes"]) == 1  # CN2337-01 AL6005-T6 vs 6005-T6 合法


def test_library_audit_external_aliases_and_per_item_markdown_mapping() -> None:
    from modules.excel_catalog import ExcelCatalogRecord

    ex_records = [
        ExcelCatalogRecord(row_number=10, drawing_no="DJ2332左型材", normalized_drawing_no="DJ2332左型材", has_section_image=True),
        ExcelCatalogRecord(row_number=11, drawing_no="DJ2332右型材", normalized_drawing_no="DJ2332右型材", has_section_image=True),
    ]
    files = [
        AuditedDrawingFile(
            file_path="l",
            relative_path="golden_dataset/拆分结果/DJ2332左型材.dwg",
            filename="DJ2332左型材.dwg",
            file_format="DWG",
            sha256="11",
            internal_code="",
            internal_title="DJ2332左型材",
        ),
        AuditedDrawingFile(
            file_path="r",
            relative_path="golden_dataset/拆分结果/DJ2332右型材.dwg",
            filename="DJ2332右型材.dwg",
            file_format="DWG",
            sha256="22",
            internal_code="",
            internal_title="DJ2332右型材",
        ),
    ]
    ext_rows = [
        {
            "我方图号": "DJ2332左型材",
            "匹配方式": "尺寸匹配",
            "库中行号": "628",
            "库中模具编号": "DJ2332-02",
            "库中材质": "6061-T6",
            "我方材质": "",
            "说明": "左件轮廓匹配",
        },
        {
            "我方图号": "DJ2332右型材",
            "匹配方式": "尺寸匹配",
            "库中行号": "299",
            "库中模具编号": "DJ2332-03",
            "库中材质": "6061-T6",
            "我方材质": "",
            "说明": "右件轮廓匹配",
        },
        {
            "我方图号": "CN2337-01",
            "匹配方式": "编号精确",
            "库中行号": "302",
            "库中模具编号": "CN2337-01",
            "库中材质": "6005-T6",
            "我方材质": "AL6005-T6",
            "说明": "",
        },
        {
            "我方图号": "JA-DJ1902A-12",
            "匹配方式": "编号精确",
            "库中行号": "65",
            "库中模具编号": "JA-DJ1902A-12",
            "库中材质": "6063-T5",
            "我方材质": "6063-T6",
            "说明": "实质差异",
        },
    ]

    rep_gold = run_three_way_audit(
        excel_records=ex_records,
        drawing_files=files,
        external_reference_rows=ext_rows,
    )
    rep_orig = run_three_way_audit(excel_records=[], drawing_files=files)
    ext = rep_gold["external_catalog_discrepancies"]
    assert len(ext["material_prefix_aliases"]) == 1
    assert ext["material_prefix_aliases"][0]["我方图号"] == "CN2337-01"
    assert len(ext["material_differences"]) == 1
    assert ext["material_differences"][0]["我方图号"] == "JA-DJ1902A-12"

    md = render_three_way_audit_markdown(
        title="测试核对报告",
        audit_golden_excel=rep_gold,
        audit_original_excel=rep_orig,
    )
    # 每一行 DJ2332 条目只能绑定自身对应的外部行号与编号，不能把两条混印在一起
    lines = [ln for ln in md.splitlines() if ln.startswith("- Excel 第") and "DJ2332左型材" in ln]
    assert len(lines) == 1
    assert "DJ2332-02" in lines[0] and "Row 628" in lines[0]
    assert "DJ2332-03" not in lines[0]
    assert "外部总库对照 1 项" in md


def test_identity_filters_standards_alloys_and_bare_project_prefix() -> None:
    items = [
        {"text": "1.材质AL6061-T6；满足GB/T1804-2000m与Q/SQRT1-172及GB/T14846-2014", "source_type": "ocr", "in_title_block": False},
        {"text": "底板型材", "source_type": "ocr", "in_title_block": False},
        {"text": "DK2406", "source_type": "ocr", "in_title_block": False},
        {"text": "DK2406-01", "source_type": "ocr", "in_title_block": False},
    ]
    cands = extract_candidates_from_text_items(items, default_source_type="ocr")
    norms = {c.normalized_value for c in cands}
    assert "AL6061-T6" not in norms
    assert "T1804-2000M" not in norms
    assert "SQRT1-172" not in norms
    assert "T14846-2014" not in norms
    assert "DK2406-01" in norms

    dec = resolve_drawing_identity(cands, all_texts=[it["text"] for it in items])
    assert dec.evidence["conflict"] is False
    assert dec.evidence["top_candidate_no"] == "DK2406-01"
    assert "DK2406" in dec.evidence["suppressed_project_prefixes"]
    assert dec.evidence["extracted_title"] == "底板型材"
    assert dec.evidence["extracted_material"] == "6061-T6"

    title2, mat2 = extract_drawing_title_and_material(["DJ2332前横梁型材", "材料：6063-T5"])
    assert title2 == "DJ2332前横梁型材"
    assert mat2 == "6063-T5"


def test_cad_parser_keeps_small_frames_and_detects_frameless_clusters() -> None:
    # 1. 大图框 594x420 + 真实小图框 99x70 (2.78%) + 干扰微框 22x20
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (594, 0), (594, 420), (0, 420)], close=True)
    msp.add_lwpolyline([(700, 0), (799, 0), (799, 70), (700, 70)], close=True)
    msp.add_lwpolyline([(50, 50), (72, 50), (72, 70), (50, 70)], close=True)

    frames = detect_frames_in_layout(msp, "Model")
    assert len(frames) == 2
    widths = sorted(round(f.width) for f in frames)
    assert widths == [99, 594]

    # 2. 无外图框的多组独立零件聚类
    doc2 = ezdxf.new("R2018")
    msp2 = doc2.modelspace()
    for bx in (0.0, 400.0):
        for i in range(30):
            msp2.add_line((bx + i * 3, 0), (bx + i * 3 + 2, 80))
        msp2.add_line((bx, 0), (bx + 120, 0))
    clusters = detect_frameless_clusters(msp2, "Model")
    assert len(clusters) == 2
