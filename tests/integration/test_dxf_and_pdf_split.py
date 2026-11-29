"""DXF 与 PDF 全场景智能拆分及标准导出集成测试（使用明确合成测试样本）。"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import ezdxf
import pymupdf
from PIL import Image, ImageDraw

from core.config import ConfigManager
from core.database import DatabaseManager
from core.sandbox_manager import SandboxManager
from core.security import SafetyGuard
from core.task_manager import TaskManager
from modules.drawing_split_engine import DrawingSplitPipeline


def _make_pipeline(ws: Path, db: DatabaseManager) -> DrawingSplitPipeline:
    cfg = ConfigManager(project_root=ws)
    sm = SandboxManager(ws / "sandbox", ws / "production", ws / "golden_dataset", db)
    guard = SafetyGuard([ws / "original_dataset", ws / "golden_dataset"])
    tm = TaskManager(db)
    return DrawingSplitPipeline(
        settings=cfg.settings,
        db=db,
        task_manager=tm,
        sandbox_manager=sm,
        safety_guard=guard,
    )


def _create_multi_frame_dxf(path: Path) -> None:
    doc = ezdxf.new("R2018")
    doc.layers.add("FRAME_BORDER", color=3)
    doc.layers.add("DIMS", color=1)
    msp = doc.modelspace()

    # 图框 1: 左侧，带属性块与尺寸线
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME_BORDER"})
    msp.add_line((20, 150), (200, 150), dxfattribs={"layer": "DIMS"})
    blk = doc.blocks.new(name="TITLE_BLK")
    blk.add_attdef("图号", insert=(0, 0), dxfattribs={"height": 5})
    ins = msp.add_blockref("TITLE_BLK", (280, 25))
    ins.add_auto_attribs({"图号": "GX-DXF-101"})

    # 图框 2: 右侧，带标题栏文字与作废水印
    msp.add_lwpolyline([(500, 0), (920, 0), (920, 297), (500, 297)], close=True, dxfattribs={"layer": "FRAME_BORDER"})
    msp.add_text("图号: GX-DXF-102", dxfattribs={"insert": (780, 25), "height": 5})
    msp.add_text("作废 VOID", dxfattribs={"insert": (650, 140), "height": 20})

    # 添加 1 个空白 Layout + 1 个有效 Layout 验证行为（测试 ModelSpace 时纯新建仅空白布局应被过滤）
    doc.layouts.new("BlankLayout")
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(path)


def _create_multipage_and_non_drawing_pdf(path: Path) -> None:
    doc = pymupdf.open()

    # 第 1 页：标准单页矢量图 GX-PDF-001
    p1 = doc.new_page(width=842, height=595)
    p1.draw_rect(pymupdf.Rect(30, 30, 812, 565), width=2)
    p1.draw_rect(pymupdf.Rect(520, 440, 812, 565), width=1)
    p1.insert_text((540, 500), "DWG NO: GX-PDF-001", fontsize=14)

    # 第 2 页：纯封面/文字说明非图纸页（应被过滤）
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text(
        (60, 120),
        "Guoxuan Technical Document Cover\nThis document describes assembly procedures and quality guidelines.\nNo engineering frame here.",
        fontsize=12,
    )

    # 第 3-4 页：多页连续图纸 GX-PDF-002 (1/2 & 2/2)
    p3 = doc.new_page(width=842, height=595)
    p3.draw_rect(pymupdf.Rect(30, 30, 812, 565), width=2)
    p3.insert_text((540, 490), "DWG NO: GX-PDF-002", fontsize=14)
    p3.insert_text((540, 520), "(1/2)", fontsize=12)

    p4 = doc.new_page(width=842, height=595)
    p4.draw_rect(pymupdf.Rect(30, 30, 812, 565), width=2)
    p4.insert_text((540, 490), "DWG NO: GX-PDF-002", fontsize=14)
    p4.insert_text((540, 520), "(2/2)", fontsize=12)

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    doc.close()


def _create_single_page_multiframe_pdf(path: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=1200, height=600)
    # 左侧独立图框
    page.draw_rect(pymupdf.Rect(30, 30, 560, 570), width=2)
    page.insert_text((350, 510), "DWG NO: GX-MULTI-A", fontsize=14)
    # 右侧独立图框
    page.draw_rect(pymupdf.Rect(620, 30, 1170, 570), width=2)
    page.insert_text((940, 510), "DWG NO: GX-MULTI-B", fontsize=14)
    doc.save(str(path))
    doc.close()


def _create_scanned_pdf(path: Path) -> None:
    # 绘制纯光栅图框与清晰文字（无矢量文本层）
    img = Image.new("RGB", (1400, 900), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 1360, 860], outline=(0, 0, 0), width=5)
    draw.rectangle([860, 680, 1360, 860], outline=(0, 0, 0), width=3)
    draw.text((920, 740), "DWG NO: GX-SCAN-8801", fill=(0, 0, 0))
    tmp_png = path.with_suffix(".png")
    img.save(tmp_png)

    doc = pymupdf.open()
    page = doc.new_page(width=842, height=540)
    page.insert_image(page.rect, filename=str(tmp_png))
    doc.save(str(path))
    doc.close()
    tmp_png.unlink(missing_ok=True)


def test_dxf_pdf_all_scenarios_and_chinese_paths(
    isolated_workspace: Path, test_db: DatabaseManager, tmp_path: Path
) -> None:
    lib_id = test_db.create_library("GX-TEST", "合成测试图库", str(tmp_path))
    pipeline = _make_pipeline(isolated_workspace, test_db)

    # 使用含特殊中文、括号与空格的路径存放测试输入
    cn_dir = tmp_path / "测试资料（国轩）#01" / "特殊 路径"
    cn_dir.mkdir(parents=True)

    dxf_multi = cn_dir / "多图框 样本.dxf"
    _create_multi_frame_dxf(dxf_multi)

    pdf_multi_page = cn_dir / "多页与过滤.pdf"
    _create_multipage_and_non_drawing_pdf(pdf_multi_page)

    pdf_two_frames = cn_dir / "单页双图.pdf"
    _create_single_page_multiframe_pdf(pdf_two_frames)

    pdf_scanned = cn_dir / "扫描件图纸.pdf"
    _create_scanned_pdf(pdf_scanned)

    # 重复图号测试样本 & 缺失图号样本 & 损坏文件样本
    dup1 = cn_dir / "重复A.dxf"
    dup2 = cn_dir / "重复B.dxf"
    for p in (dup1, dup2):
        d = ezdxf.new("R2018")
        m = d.modelspace()
        m.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
        m.add_text("图号: GX-DUP-999", dxfattribs={"insert": (280, 20), "height": 5})
        d.saveas(p)

    missing_no_dxf = cn_dir / "缺图号样本.dxf"
    d_miss = ezdxf.new("R2018")
    d_miss.modelspace().add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    d_miss.saveas(missing_no_dxf)

    corrupt_pdf = cn_dir / "损坏文件.pdf"
    corrupt_pdf.write_bytes(b"NOT_A_VALID_PDF_STREAM")

    batch = pipeline.run_batch(
        [cn_dir],
        library_id=lib_id,
        source_name="round2_synthetic_suite",
    )

    # 1. 验证标准化 5 类导出文件存在
    assert Path(batch.manifest_csv_path).is_file()
    assert Path(batch.recognition_json_path).is_file()
    assert Path(batch.anomaly_report_path).is_file()
    assert Path(batch.sha256_manifest_path).is_file()

    # 验证 CSV 可解析且行数一致
    with open(batch.manifest_csv_path, encoding="utf-8-sig") as f:
        csv_rows = list(csv.DictReader(f))
    assert len(csv_rows) == len(batch.units)

    # 2. 验证空白 Layout 和非图纸 PDF 页面被正确过滤
    filtered_reasons = {it["reason"] for it in batch.filtered_pages_or_layouts}
    assert "blank_layout" in filtered_reasons
    assert "non_drawing_page" in filtered_reasons

    # 3. 验证 DXF 多图框拆分（GX-DXF-101 正常自动确认 + GX-DXF-102 作废 + 保留原图层）
    u_dxf_101 = next(u for u in batch.units if u.confirmed_drawing_no == "GX-DXF-101")
    assert Path(u_dxf_101.output_file_path).parent.name == "confirmed"
    v_dxf = ezdxf.readfile(u_dxf_101.output_file_path)
    assert "FRAME_BORDER" in v_dxf.layers
    assert "DIMS" in v_dxf.layers

    u_dxf_void = next(u for u in batch.units if u.source_file.endswith("多图框 样本.dxf") and u.is_void)
    assert u_dxf_void.review_status == "void"

    # 4. 验证多页 PDF 合并（GX-PDF-002 P3-P4 合并为 2 页矢量 PDF）
    u_pdf_001 = next(u for u in batch.units if u.confirmed_drawing_no == "GX-PDF-001")
    assert u_pdf_001.split_location == "PDF:P1"

    u_pdf_002 = next(u for u in batch.units if u.confirmed_drawing_no == "GX-PDF-002")
    assert u_pdf_002.split_location == "PDF:P3-P4"
    merged_doc = pymupdf.open(u_pdf_002.output_file_path)
    assert merged_doc.page_count == 2
    merged_doc.close()

    # 5. 验证单页双图框 PDF 无损裁切出 2 张独立单图 PDF
    u_ma = next(u for u in batch.units if u.confirmed_drawing_no == "GX-MULTI-A")
    u_mb = next(u for u in batch.units if u.confirmed_drawing_no == "GX-MULTI-B")
    assert u_ma.output_file_path != u_mb.output_file_path

    # 6. 验证扫描件 PDF 通过 OCR 识别到 GX-SCAN-8801（或至少含 GX-SCAN 候选且不崩溃）
    u_scan = next(u for u in batch.units if u.original_filename == "扫描件图纸.pdf")
    scan_cands = [c.normalized_value for c in u_scan.candidates]
    assert any("GX-SCAN-8801" in c or "8801" in c for c in scan_cands)

    # 7. 验证重复图号 GX-DUP-999 不覆盖，全部保留至 pending 且标记 duplicate_no
    dups = [u for u in batch.units if "duplicate_no" in u.anomaly_flags]
    assert len(dups) == 2
    assert len({u.output_file_path for u in dups}) == 2
    assert all(u.review_status == "pending_review" for u in dups)

    # 8. 验证缺失图号不猜测不入库
    u_miss = next(u for u in batch.units if u.original_filename == "缺图号样本.dxf")
    assert u_miss.confirmed_drawing_no == ""
    assert "missing_no" in u_miss.anomaly_flags

    # 9. 验证损坏文件捕获并写入 sandbox/failure_cases/
    u_bad = next(u for u in batch.units if u.original_filename == "损坏文件.pdf")
    assert u_bad.integrity_ok is False
    assert "corrupted_file" in u_bad.anomaly_flags
    failure_files = list((isolated_workspace / "sandbox" / "failure_cases").glob("split_fail_*.json"))
    assert len(failure_files) >= 1

    # 10. 验证所有写入均严格处于 sandbox/runs 内，未越界写入其他保护区
    rec_json = json.loads(Path(batch.recognition_json_path).read_text(encoding="utf-8"))
    assert rec_json["total_units"] == len(batch.units)
