"""真实 AutoCAD 2027 (accoreconsole.exe) DWG 智能拆分与诊断集成测试。"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import ezdxf
import pytest

from core.config import ConfigManager
from core.database import DatabaseManager
from core.sandbox_manager import SandboxManager
from core.security import SafetyGuard
from core.task_manager import TaskManager
from modules.autocad_bridge import AcCoreConsoleRunner
from modules.drawing_split_engine import DrawingSplitPipeline


def _build_dwg_with_acad(runner: AcCoreConsoleRunner, out_dwg: Path, script_body: list[str]) -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="gdl_dwg_gen_"))
    try:
        local_dwg = tmp_dir / "gen.dwg"
        lines = list(script_body) + [
            f'(command "_.SAVEAS" "2018" "{local_dwg.as_posix()}")',
            "_.QUIT _Y",
        ]
        res = runner.run_script(lines, work_dir=tmp_dir, timeout_seconds=45)
        assert res.returncode == 0 and local_dwg.is_file(), f"生成样本 DWG 失败: {res.stdout_preview}"
        out_dwg.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_dwg, out_dwg)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.mark.skipif(
    not Path(r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe").is_file(),
    reason="本机未检测到 AutoCAD 2027 accoreconsole.exe",
)
def test_real_autocad2027_dwg_split_all_scenarios(
    isolated_workspace: Path, test_db: DatabaseManager, tmp_path: Path
) -> None:
    cfg = ConfigManager(project_root=isolated_workspace)
    runner = AcCoreConsoleRunner(cfg.settings.autocad)
    lib_id = test_db.create_library("GX-DWG", "AutoCAD2027实测图库", str(tmp_path))

    sample_dir = tmp_path / "中文目录（AutoCAD实测）#2027"
    sample_dir.mkdir(parents=True)

    # 1. 单 Layout / 单图框 DWG（含特殊中文路径与自定义图层）
    single_dwg = sample_dir / "单图 样本（中文路径）.dwg"
    _build_dwg_with_acad(
        runner,
        single_dwg,
        [
            '(command "_.-LAYER" "_M" "GX_TITLE" "_C" "5" "" "")',
            '(command "_.RECTANG" \'(0 0) \'(420 297))',
            '(command "_.TEXT" \'(280 25) 6 0 "DWG NO: GX-CAD-001")',
        ],
    )

    # 2. ModelSpace 多图框 DWG（2 个独立图框 -> _.-WBLOCK 无损拆分为 2 张 DWG）
    multi_frame_dwg = sample_dir / "多图框总装.dwg"
    _build_dwg_with_acad(
        runner,
        multi_frame_dwg,
        [
            '(command "_.-LAYER" "_M" "GX_FRAME" "_C" "3" "" "")',
            '(command "_.RECTANG" \'(0 0) \'(420 297))',
            '(command "_.TEXT" \'(280 25) 6 0 "DWG NO: GX-CAD-101")',
            '(command "_.RECTANG" \'(550 0) \'(970 297))',
            '(command "_.TEXT" \'(830 25) 6 0 "DWG NO: GX-CAD-102")',
        ],
    )

    # 3. 多 Layout DWG（含 2 个有实体 Layout + 1 个空白 Layout）
    multi_lay_dwg = sample_dir / "多布局图纸.dwg"
    _build_dwg_with_acad(
        runner,
        multi_lay_dwg,
        [
            '(command "_.LAYOUT" "_N" "Lay_A")',
            '(command "_.LAYOUT" "_N" "Lay_B")',
            '(command "_.LAYOUT" "_N" "Empty_Lay")',
            '(setvar "CTAB" "Lay_A")',
            '(command "_.RECTANG" \'(0 0) \'(420 297))',
            '(command "_.TEXT" \'(280 25) 6 0 "DWG NO: GX-LAY-201")',
            '(setvar "CTAB" "Lay_B")',
            '(command "_.RECTANG" \'(0 0) \'(420 297))',
            '(command "_.TEXT" \'(280 25) 6 0 "DWG NO: GX-LAY-202")',
            '(setvar "CTAB" "Model")',
        ],
    )

    # 4. 无标准图框 DWG（仅有几条非闭合零件线段）
    frameless_dwg = sample_dir / "无框草图.dwg"
    _build_dwg_with_acad(
        runner,
        frameless_dwg,
        [
            '(command "_.LINE" \'(0 0) \'(120 80) "")',
            '(command "_.TEXT" \'(20 30) 5 0 "GX-DRAFT-301")',
        ],
    )

    # 5. 损坏 DWG 文件
    bad_dwg = sample_dir / "损坏图纸.dwg"
    bad_dwg.write_bytes(b"CORRUPTED_BINARY_NOT_AC1032_HEADER_" + os.urandom(600))

    pipeline = DrawingSplitPipeline(
        settings=cfg.settings,
        db=test_db,
        task_manager=TaskManager(test_db),
        sandbox_manager=SandboxManager(
            isolated_workspace / "sandbox",
            isolated_workspace / "production",
            isolated_workspace / "golden_dataset",
            test_db,
        ),
        safety_guard=SafetyGuard(
            [isolated_workspace / "original_dataset", isolated_workspace / "golden_dataset"]
        ),
    )

    batch = pipeline.run_batch(
        [single_dwg, multi_frame_dwg, multi_lay_dwg, frameless_dwg, bad_dwg],
        library_id=lib_id,
        source_name="real_autocad2027_test",
    )

    # 校验产出结果
    confirmed_nos = {u.confirmed_drawing_no for u in batch.units if u.confirmed_drawing_no}
    assert "GX-CAD-001" in confirmed_nos
    assert "GX-CAD-101" in confirmed_nos
    assert "GX-CAD-102" in confirmed_nos
    assert "GX-LAY-201" in confirmed_nos
    assert "GX-LAY-202" in confirmed_nos

    # 校验多图框 _.-WBLOCK 导出的 DWG 通过二次 DXFOUT 验证图层与实体完整性！
    u_101 = next(u for u in batch.units if u.confirmed_drawing_no == "GX-CAD-101")
    assert Path(u_101.output_file_path).is_file()
    tmp_v = tmp_path / "verify_101.dxf"
    v_diag = runner.inspect_and_export_dxf(u_101.output_file_path, tmp_v)
    assert v_diag.ok is True
    v_doc = ezdxf.readfile(tmp_v)
    assert "GX_FRAME" in v_doc.layers
    assert len(v_doc.modelspace()) >= 2

    # 校验多 Layout 拆分出的 DWG 已仅保留目标布局 Lay_A（排除 Lay_B / Empty_Lay）
    u_lay201 = next(u for u in batch.units if u.confirmed_drawing_no == "GX-LAY-201")
    tmp_v_lay = tmp_path / "verify_lay201.dxf"
    v_lay_diag = runner.inspect_and_export_dxf(u_lay201.output_file_path, tmp_v_lay)
    assert v_lay_diag.ok is True
    assert "Lay_A" in v_lay_diag.layouts
    assert "Lay_B" not in v_lay_diag.layouts
    assert "Empty_Lay" not in v_lay_diag.layouts

    # 校验空白 Layout (Empty_Lay) 被过滤（注意 acadiso 默认 Layout1/Layout2 也可能为空一同过滤）
    assert any(
        it["location"] == "Layout:Empty_Lay" and it["reason"] == "blank_layout"
        for it in batch.filtered_pages_or_layouts
    )

    # 校验无标准图框 DWG 保留完整文件且不自动确认
    u_fl = next(u for u in batch.units if u.original_filename == "无框草图.dwg")
    assert u_fl.is_frameless is True
    assert "frameless" in u_fl.anomaly_flags
    assert u_fl.review_status == "pending_review"
    assert Path(u_fl.output_file_path).is_file()

    # 校验损坏 DWG 被诊断并记录失败样本
    u_bad = next(u for u in batch.units if u.original_filename == "损坏图纸.dwg")
    assert u_bad.integrity_ok is False
    assert "corrupted_file" in u_bad.anomaly_flags
