"""定向单元测试：验证 WBLOCK 误删图元修复（_.OOPS 恢复）、左下角基点归零、失败可观测性与无框嵌套簇吞并。

覆盖任务 1 与任务 2：
1. split_dwg_by_handle_sets 生成的 AutoLISP 脚本在 _.-WBLOCK 后紧跟 (command "_.OOPS")，且基点使用 (list x1 y1 0.0)；
2. 无 bbox 或 bbox 为 None 时基点回退到 '(0 0 0)；
3. split_dwg_by_handle_sets 捕获并回传结构化失败诊断（accore_timeout / empty_selection / file_not_created / header_invalid）；
4. detect_frameless_clusters 面对嵌套小簇时（被包含或交集 >= 85%）正确吞并小簇，不再输出大框套小框。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import ezdxf
import pytest

from core.config import AutoCADConfig
from modules.autocad_bridge import AcCoreConsoleRunner, AcCoreResult
from modules.cad_parser import detect_frameless_clusters


def _make_runner() -> AcCoreConsoleRunner:
    cfg = AutoCADConfig(
        accoreconsole_path="C:/fake/accoreconsole.exe",
        enabled=True,
        timeout_seconds=60,
    )
    return AcCoreConsoleRunner(cfg)


# ---------------------------------------------------------------------------
# 1. WBLOCK 脚本基点左下角与 _.OOPS 恢复测试
# ---------------------------------------------------------------------------


def test_split_dwg_by_handle_sets_generates_oops_and_bottom_left_base_point(tmp_path: Path):
    runner = _make_runner()
    captured_lines: List[str] = []

    def fake_run_script(script_lines, **kwargs):
        captured_lines.extend(script_lines)
        return AcCoreResult(
            returncode=0,
            stdout_preview="Success",
            output_files=[],
            timed_out=False,
        )

    runner.run_script = fake_run_script

    input_dwg = tmp_path / "fake_input.dwg"
    input_dwg.write_bytes(b"AC1032" + b"\x00" * 600)

    job1_out = tmp_path / "part_1.dwg"
    job2_out = tmp_path / "part_2.dwg"
    jobs = [
        (str(job1_out), ["H1", "H2", "H3"]),
        (str(job2_out), ["H4", "H5"]),
    ]
    frame_boxes = [
        (120.5, 340.0, 500.0, 600.0),
        None,  # 测试未传入 bbox 时基点回退到 '(0 0 0)
    ]

    out_diags: Dict[str, Any] = {}
    runner.split_dwg_by_handle_sets(
        input_dwg,
        jobs,
        frame_boxes=frame_boxes,
        out_diagnostics=out_diags,
    )

    script_text = "\n".join(captured_lines)

    # 1. 验证包含 _.OOPS
    assert '(command "_.OOPS")' in script_text, "每个 WBLOCK 后必须紧跟 (command \"_.OOPS\") 恢复实体"

    # 2. 验证 Job 1 使用了左下角坐标 (list 120.5 340.0 0.0)
    assert '(list 120.5 340.0 0.0)' in script_text, "Job 1 必须使用图框左下角坐标作为插入基点"

    # 3. 验证 Job 2（未传 bbox）回退到 '(0 0 0)
    assert "'(0 0 0)" in script_text, "未传入 bbox 的 Job 必须安全回退到 '(0 0 0)"

    # 4. 验证结构语法完整：progn 内包裹 WBLOCK 和 OOPS
    wblock_lines = [ln for ln in captured_lines if "_.-WBLOCK" in ln]
    assert len(wblock_lines) == 2
    for ln in wblock_lines:
        assert '(command "_.OOPS")' in ln
        assert "(progn" in ln


# ---------------------------------------------------------------------------
# 2. 失败可观测性测试：诊断记录不丢失
# ---------------------------------------------------------------------------


def test_split_dwg_by_handle_sets_observability_on_timeout_and_empty_handles(tmp_path: Path):
    runner = _make_runner()

    def fake_timeout_run_script(script_lines, **kwargs):
        return AcCoreResult(
            returncode=-1,
            stdout_preview="AcCoreConsole timeout occurred after 60s",
            output_files=[],
            timed_out=True,
        )

    runner.run_script = fake_timeout_run_script

    input_dwg = tmp_path / "fake_input.dwg"
    input_dwg.write_bytes(b"AC1032" + b"\x00" * 600)

    job_ok_out = tmp_path / "part_ok.dwg"
    job_empty_out = tmp_path / "part_empty.dwg"
    jobs = [
        (str(job_ok_out), ["H1"]),
        (str(job_empty_out), []),  # 空句柄
    ]

    out_diags: Dict[str, Any] = {}
    results = runner.split_dwg_by_handle_sets(
        input_dwg,
        jobs,
        frame_boxes=[(0, 0, 100, 100), (0, 0, 50, 50)],
        out_diagnostics=out_diags,
    )

    assert results[str(job_empty_out)] is False
    assert results[str(job_ok_out)] is False

    # 验证诊断信息结构化且不静默丢弃
    assert str(job_empty_out) in out_diags
    assert out_diags[str(job_empty_out)]["reason"] == "empty_selection"

    assert str(job_ok_out) in out_diags
    assert out_diags[str(job_ok_out)]["reason"] == "accore_timeout"
    assert "超时" in out_diags[str(job_ok_out)]["error"] or "timeout" in out_diags[str(job_ok_out)]["error"].lower()
    assert runner.last_split_diagnostics == out_diags


# ---------------------------------------------------------------------------
# 3. 无框聚类嵌套小簇吞并去重测试（不再大框套小框）
# ---------------------------------------------------------------------------


def test_detect_frameless_clusters_merges_nested_small_clusters():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

    # 1. 构造一个主体大簇（范围覆盖 [0..600, 0..400]），放置 25 个实体，实体间距 <= 20mm
    for i in range(25):
        x = i * 22.0
        msp.add_line((x, 10.0), (x + 15.0, 100.0))

    # 2. 在大簇内部嵌套一个小区域（[50..120, 30..80]），放置 15 个密集小实体（若不吞并会自成小簇）
    for j in range(15):
        x = 55.0 + j * 4.0
        msp.add_line((x, 35.0), (x + 2.0, 75.0))

    # 3. 构造第二个彼此独立的大簇（范围覆盖 [900..1500, 0..400]，距离前一个 > 300mm），放置 25 个实体
    for i in range(25):
        x = 900.0 + i * 22.0
        msp.add_line((x, 10.0), (x + 15.0, 100.0))

    # 在第二个大簇内部也嵌套一个小区域（[950..1020, 30..80]），放置 15 个密集小实体
    for j in range(15):
        x = 955.0 + j * 4.0
        msp.add_line((x, 35.0), (x + 2.0, 75.0))

    clusters = detect_frameless_clusters(msp, "Model")

    # 验证：嵌套的小簇被完全吞并进对应的大簇，最终正好产出 2 个独立的并排无框图纸簇，绝不产出嵌套的 4 个簇！
    assert len(clusters) == 2, f"吞并嵌套后应只保留 2 个独立大簇，实际得到 {len(clusters)}"

    c1, c2 = clusters[0], clusters[1]
    # 两个大簇之间彼此不包含且最小间距 > 200mm
    assert abs(c1.x1 - c2.x1) > 200.0


def test_detect_frameless_clusters_single_drawing_with_nested_fragments_returns_empty():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()

    # 模拟 DT2229 单图场景：只有 1 个大主体簇，里面嵌了多个小片段
    for i in range(30):
        x = i * 20.0
        msp.add_line((x, 0.0), (x + 10.0, 300.0))

    # 内部嵌套小构件
    for j in range(12):
        x = 50.0 + j * 5.0
        msp.add_line((x, 50.0), (x + 3.0, 90.0))

    clusters = detect_frameless_clusters(msp, "Model")

    # 验证：小簇被大簇吞并后只剩 1 个大簇，因为只有 1 个簇，按规范返回 []，优雅退回单图处理通道
    assert len(clusters) == 0, "单图母图吞并嵌套小簇后不应被硬切为多图，应返回空列表以退回单图流程"


# ---------------------------------------------------------------------------
# 4. 长条巨型簇长轴二次切分测试（DT2229 整版 14 截面回归）
# ---------------------------------------------------------------------------


def test_detect_frameless_clusters_resplits_long_bar_into_sections():
    """14 个紧密截面被 gap_tol 连成 1 条巨型长簇后，长轴二次切分应还原全部截面。"""
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    sections, per_section, step = 14, 20, 160.0
    for s in range(sections):
        base_x = s * step
        for k in range(per_section):
            y = 10.0 + k * 8.0
            msp.add_line((base_x, y), (base_x + 150.0, y))

    clusters = detect_frameless_clusters(msp, "Model")

    assert len(clusters) == sections, (
        f"长条簇应被切分为 {sections} 个独立截面，实际 {len(clusters)}"
    )
    # 命中新切分路径（而非原始 gap 聚类）
    assert all(c.detection_method == "frameless_long_cluster_resplit" for c in clusters)
    # 相邻截面中心间距约等于 step，且每个簇都是合理截面尺寸（非整版长条）
    xs = sorted(c.x1 for c in clusters)
    assert all(120.0 < (xs[i + 1] - xs[i]) < 200.0 for i in range(len(xs) - 1))
    assert all((c.x2 - c.x1) < 200.0 for c in clusters), "不得残留跨越整版的长条簇"


def test_detect_frameless_clusters_compact_single_not_resplit():
    """实体数不足 200 的紧凑单图不得被长轴二次切分误伤。"""
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    for i in range(30):
        x = i * 20.0
        msp.add_line((x, 0.0), (x + 10.0, 300.0))

    clusters = detect_frameless_clusters(msp, "Model")
    assert len(clusters) == 0, "紧凑单图（<200 实体）应退回单图流程，不得被硬切"
