"""CAD / Excel / PDF 适配器与环境探针集成测试（使用临时样本，不声明真实生产验证）。"""

from __future__ import annotations

from pathlib import Path

import ezdxf
import openpyxl

from core.config import ConfigManager
from modules.cad_parser import inspect_dxf_summary
from modules.env_probe import collect_environment_report
from modules.excel_bridge import ExcelBridge
from modules.pdf_parser import inspect_pdf_summary


def test_environment_probe_collects_host_facts(isolated_workspace: Path) -> None:
    """主机环境测试：使用隔离工作区配置，断言探针输出与主机环境一致，不读真实 local_settings.yaml。"""
    cfg = ConfigManager(project_root=isolated_workspace)
    report = collect_environment_report(cfg.settings)
    assert "Windows" in report.os_info
    comp_map = {c.name: c for c in report.components}

    # AutoCAD 在探针中以稳定通用名称登记，实际版本从配置的 exe 父目录读取。
    acad_name = "AutoCAD（DWG 拆分、渲染时需要）"
    assert acad_name in comp_map
    acad_cfg = Path(cfg.settings.autocad.acad_exe_path)
    acad = comp_map[acad_name]
    assert acad.available is acad_cfg.is_file()
    if acad_cfg.is_file():
        assert acad.version == acad_cfg.parent.name
        assert acad.path == str(acad_cfg)

    accore_cfg = Path(cfg.settings.autocad.accoreconsole_path)
    accore = comp_map["accoreconsole.exe"]
    assert accore.available is accore_cfg.is_file()
    if accore_cfg.is_file():
        assert accore.version == accore_cfg.parent.name
        assert accore.path == str(accore_cfg)

    excel = comp_map["Microsoft Excel"]
    assert isinstance(excel.available, bool)
    assert excel.detail  # 必须说明 COM/EXE 判定依据，不允许空断言
    assert report.python_packages["PySide6"] != "NOT_INSTALLED"


def test_dxf_and_excel_readonly_adapters(isolated_workspace: Path, tmp_path: Path) -> None:
    # DXF 探针测试
    dxf_path = tmp_path / "sample.dxf"
    doc = ezdxf.new("R2018")
    doc.modelspace().add_line((0, 0), (100, 100))
    doc.saveas(dxf_path)
    dxf_sum = inspect_dxf_summary(dxf_path)
    assert dxf_sum.entity_count == 1
    assert "Model" in dxf_sum.layouts

    # Excel 只读探针测试
    xlsx_path = tmp_path / "catalog.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "图纸目录"
    ws["A1"] = "GX-001"
    wb.save(xlsx_path)
    wb.close()

    bridge = ExcelBridge(ConfigManager(project_root=isolated_workspace).settings.excel)
    wb_sum = bridge.inspect_workbook_readonly(xlsx_path)
    assert wb_sum.file_format == ".xlsx"
    assert "图纸目录" in wb_sum.sheet_names


def test_pdf_summary_adapter(tmp_path: Path) -> None:
    from PIL import Image

    pdf_path = tmp_path / "sample.pdf"
    Image.new("RGB", (200, 140), (255, 255, 255)).save(pdf_path, "PDF")
    pdf_sum = inspect_pdf_summary(pdf_path)
    assert pdf_sum.page_count == 1
    assert pdf_sum.has_extractable_text is False
