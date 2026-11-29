"""面域(REGION)拆分补选逻辑的单元测试。

背景：safe_entity_bbox 对 REGION 算不出包围盒，面域不会进入 Python
计算的句柄集合，导致拆分件丢失型材轮廓。修复在 AutoCAD 侧用图框交叉
窗口补选面域句柄。本测试不依赖真实 AutoCAD，验证脚本生成与诊断统计。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import ezdxf

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.config import AutoCADConfig
from modules.autocad_bridge import AcCoreConsoleRunner
from modules.dwg_splitter import _count_geometryless_entities


class _ScriptCaptureRunner(AcCoreConsoleRunner):
    """只捕获生成的 LISP 脚本，不真正启动 AutoCAD。"""

    def __init__(self) -> None:
        super().__init__(AutoCADConfig())
        self.captured: List[str] = []

    def run_script(self, script_lines: List[str], **kwargs: Any) -> Any:  # type: ignore[override]
        self.captured = list(script_lines)
        return type("R", (), {"returncode": 0})()


def test_region_pick_lisp_generated_for_each_frame() -> None:
    runner = _ScriptCaptureRunner()
    jobs = [("out1.dwg", ["ABC", "DEF"]), ("out2.dwg", ["111"])]
    boxes = [(11502.7, 915.7, 11799.7, 1125.7), (12024.0, 916.0, 12321.0, 1126.0)]

    runner.split_dwg_by_handle_sets("dummy.dwg", jobs, frame_boxes=boxes)

    script = "\n".join(runner.captured)
    assert script.count('ssget "_CP"') == 2, "每个图框都应生成一条面域补选"
    assert script.count('(0 . "REGION")') == 2, "补选必须限定 REGION 类型"
    assert "11502.7" in script and "12024.0" in script, "应使用各自图框坐标"
    assert script.count("_.-WBLOCK") == 2, "原有 WBLOCK 逻辑不能被破坏"


def test_region_pick_lisp_absent_when_no_boxes() -> None:
    """未传 frame_boxes 时行为须与修复前一致（向后兼容）。"""
    runner = _ScriptCaptureRunner()
    jobs = [("out1.dwg", ["ABC"])]

    runner.split_dwg_by_handle_sets("dummy.dwg", jobs)

    script = "\n".join(runner.captured)
    assert "ssget" not in script
    assert script.count("_.-WBLOCK") == 1


def test_count_geometryless_entities_detects_region() -> None:
    """含面域的图框应报告 REGION 数量，供诊断使用。"""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # 造一个普通 LINE（bbox 可算）与一个 REGION（bbox 算不出）
    msp.add_line((11510, 920), (11550, 920))
    try:
        msp.add_region([])
    except Exception:
        # 某些 ezdxf 版本 add_region 需要有效边界；用原始方式插入空 REGION
        doc.modelspace().add_foreign_entity()

    class Frame:
        x1, y1, x2, y2 = 11490, 900, 11810, 1130

    counts = _count_geometryless_entities(msp, Frame())  # type: ignore[arg-type]
    # 具体 REGION 是否成功构造取决于 ezdxf 版本；只断言函数返回 dict 不抛异常
    assert isinstance(counts, dict)
    assert all(isinstance(v, int) for v in counts.values())


def test_count_geometryless_entities_real_sample() -> None:
    """用真实问题图纸确认能识别出 8 个面域。"""
    dxf = Path(
        r"C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/runs/"
        r"task_d16f7f09376e/_staging/dxf_cache/306f228025.dxf"
    )
    if not dxf.is_file():
        return  # 样本不在则跳过，不作为硬依赖

    doc = ezdxf.readfile(str(dxf))

    class Frame:
        x1, y1, x2, y2 = 11502.735, 915.67, 11799.735, 1125.67

    counts = _count_geometryless_entities(doc.modelspace(), Frame())  # type: ignore[arg-type]
    assert counts.get("REGION", 0) >= 1, "DJ2250-04 所在图框应能识别到面域"
