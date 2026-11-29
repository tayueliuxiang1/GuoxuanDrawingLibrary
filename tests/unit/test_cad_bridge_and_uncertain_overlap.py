"""CAD 拆图抗断线桥接与 uncertain_overlap 歧义分流的定向单元测试。

覆盖 3 个场景（任务 3）：
1. 图框右侧竖线被文字打断成 2 段（缺口 12mm）→ 断线桥接后识别出完整图框；
2. 两个相邻图框间距 50mm → 不会被错误桥接合并成一个大框；
3. 两个 IoU ≈ 0.45 的部分重叠矩形框 → 触发 uncertain_overlap 标记并进入 pending_review。
"""

from __future__ import annotations

import ezdxf
import pytest

from modules.cad_parser import _detect_4line_rectangles, detect_frames_in_layout
from modules.spatial_index import merge_collinear_segments
from modules.dxf_splitter import _apply_uncertain_review_downgrade as dxf_downgrade

try:  # dwg_splitter 依赖 AutoCAD 桥接模块，环境缺失时跳过其分支断言
    from modules.dwg_splitter import _apply_uncertain_review_downgrade as dwg_downgrade
except Exception:  # pragma: no cover
    dwg_downgrade = None


def _add_lines(msp, lines):
    for x1, y1, x2, y2 in lines:
        msp.add_line((x1, y1), (x2, y2))


# ---------------------------------------------------------------------------
# 场景 1：断线桥接 —— 图框右侧竖线被文字打断成 2 段（缺口 12mm）
# ---------------------------------------------------------------------------

def test_broken_right_edge_bridged_into_full_frame():
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # 完整 A3 横置图框 (0,0)-(420,297)，右侧竖线在 y=142.5~154.5 被打断（缺口 12mm）
    _add_lines(
        msp,
        [
            (0, 0, 420, 0),        # 底边
            (0, 297, 420, 297),    # 顶边
            (0, 0, 0, 297),        # 左边
            (420, 0, 420, 142.5),  # 右边下半段
            (420, 154.5, 420, 297),  # 右边上半段（中间 12mm 缺口，模拟文字打断）
        ],
    )
    rects = _detect_4line_rectangles(msp)
    assert len(rects) == 1, f"断线桥接后应识别出 1 个完整图框，实际 {rects}"
    x1, y1, x2, y2, method = rects[0]
    assert method == "four_lines_rect"
    assert (round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)) == (0.0, 0.0, 420.0, 297.0)

    # 端到端：detect_frames_in_layout 不再退化为无框
    frames = detect_frames_in_layout(msp, "Model")
    assert len(frames) == 1
    assert frames[0].detection_method == "four_lines_rect"


def test_merge_collinear_segments_bridges_short_gap_only():
    # 12mm 短缺口（文字/尺寸线打断）→ 桥接为 1 条
    merged = merge_collinear_segments(
        [(0, 0, 100, 0), (112, 0, 200, 0)], align_tol=2.0, max_bridge_gap=30.0
    )
    assert len(merged) == 1
    assert merged[0] == (0.0, 0.0, 200.0, 0.0)

    # 50mm 大缺口（相邻独立图框间距）→ 不桥接
    merged = merge_collinear_segments(
        [(0, 0, 100, 0), (150, 0, 200, 0)], align_tol=2.0, max_bridge_gap=30.0
    )
    assert len(merged) == 2

    # 坐标不对齐的共线段 → 不合并
    merged = merge_collinear_segments(
        [(0, 0, 100, 0), (102, 5, 200, 5)], align_tol=2.0, max_bridge_gap=30.0
    )
    assert len(merged) == 2

    # 垂直方向同样生效
    merged = merge_collinear_segments(
        [(5, 0, 5, 50), (5, 60, 5, 120)], align_tol=2.0, max_bridge_gap=30.0
    )
    assert len(merged) == 1
    assert merged[0] == (5.0, 0.0, 5.0, 120.0)


# ---------------------------------------------------------------------------
# 场景 2：相邻图框间距 50mm —— 不得被错误桥接合并成一个大框
# ---------------------------------------------------------------------------

def test_adjacent_frames_gap_50_not_bridged():
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # 两个并排图框：A (0,0)-(200,297)，B (250,0)-(450,297)，中间间距 50mm
    _add_lines(
        msp,
        [
            (0, 0, 200, 0),
            (0, 297, 200, 297),
            (0, 0, 0, 297),
            (200, 0, 200, 297),
            (250, 0, 450, 0),
            (250, 297, 450, 297),
            (250, 0, 250, 297),
            (450, 0, 450, 297),
        ],
    )
    rects = _detect_4line_rectangles(msp)
    assert len(rects) == 2, f"相邻独立图框应保持 2 个，实际 {rects}"
    widths = sorted(round(r[2] - r[0], 1) for r in rects)
    assert widths == [200.0, 200.0]
    # 不存在跨越 0~450 的大框
    assert all(r[2] - r[0] < 210.0 for r in rects)

    frames = detect_frames_in_layout(msp, "Model")
    assert len(frames) == 2
    assert all((f.x2 - f.x1) < 210.0 for f in frames)
    # 相邻独立框不应触发任何不确定标记
    assert all(not getattr(f, "uncertain_overlap", False) for f in frames)
    assert all(not getattr(f, "nested_subframes_uncertain", False) for f in frames)


# ---------------------------------------------------------------------------
# 场景 3：IoU ≈ 0.45 部分重叠 → uncertain_overlap 标记 + pending_review
# ---------------------------------------------------------------------------

def test_partial_overlap_iou_045_flagged_and_pending_review():
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # A (0,0)-(300,200)，B (50,51.04)-(350,251.04)：交集 37240，并集 82760，IoU ≈ 0.45
    # 两框边线坐标互不对齐，避免断线桥接把边线合并干扰本场景
    _add_lines(
        msp,
        [
            (0, 0, 300, 0),
            (0, 200, 300, 200),
            (0, 0, 0, 200),
            (300, 0, 300, 200),
            (50, 51.04, 350, 51.04),
            (50, 251.04, 350, 251.04),
            (50, 51.04, 50, 251.04),
            (350, 51.04, 350, 251.04),
        ],
    )
    frames = detect_frames_in_layout(msp, "Model")
    # 中度重叠候选不静默丢弃为 0 框，也不强行合并输出重叠垃圾：仅保留 1 个标记框
    assert len(frames) == 1
    flagged = [f for f in frames if getattr(f, "uncertain_overlap", False)]
    assert len(flagged) == 1, "IoU≈0.45 的部分重叠必须触发 uncertain_overlap 标记"
    meta = getattr(flagged[0], "uncertain_overlap_meta", None)
    assert meta is not None
    overlaps = meta["overlaps"]
    assert len(overlaps) == 1
    # 重叠对象坐标与 IoU 数值完整记录
    assert overlaps[0]["bbox"] == [50.0, 51.0, 350.0, 251.0]
    assert 0.25 < overlaps[0]["iou"] <= 0.72
    assert abs(overlaps[0]["iou"] - 0.45) < 0.01


def test_uncertain_review_downgrade_helper():
    # uncertain_overlap 强制转人工核对，禁止自动确认入库
    assert dxf_downgrade(["uncertain_overlap"], "auto_confirmed", "GX-001") == ("pending_review", "")
    # 已是 pending_review 的保持不变
    assert dxf_downgrade(["uncertain_overlap"], "pending_review", "GX-001") == ("pending_review", "GX-001")
    # 嵌套子框不确定同样强制转人工核对
    assert dxf_downgrade(["nested_subframes_uncertain"], "auto_confirmed", "GX-002") == ("pending_review", "")
    # 无不确定标记时不降级
    assert dxf_downgrade([], "auto_confirmed", "GX-003") == ("auto_confirmed", "GX-003")
    assert dxf_downgrade(["multi_frame_paperspace"], "auto_confirmed", "GX-004") == (
        "auto_confirmed",
        "GX-004",
    )

    if dwg_downgrade is not None:  # pragma: no cover - 环境缺失时跳过
        assert dwg_downgrade(["uncertain_overlap"], "auto_confirmed", "GX-101") == ("pending_review", "")
        assert dwg_downgrade(["nested_subframes_uncertain"], "auto_confirmed", "GX-102") == ("pending_review", "")
        assert dwg_downgrade([], "auto_confirmed", "GX-103") == ("auto_confirmed", "GX-103")
