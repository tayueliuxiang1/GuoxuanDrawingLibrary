"""UI 中文化与错误脱敏展示层单元测试（仅校验界面展示，不触及核心业务算法）。"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from apps.desktop.error_display import (
    friendly_error,
    friendly_reason,
    friendly_run_id,
    friendly_status,
    friendly_task_stage,
    friendly_task_summary,
    friendly_task_title,
)
from apps.desktop.main import create_application
from apps.desktop.views.cross_fill_page import _default_output_filename
from core.excel_cross_fill import WRITE_FILL_EXISTING, WRITE_INSERT_RIGHT


def test_friendly_error_strips_tracebacks_ids_and_jargon() -> None:
    tb = (
        "Traceback (most recent call last):\n"
        '  File "C:\\repo\\apps\\desktop\\views\\review_page.py", line 123, in _run\n'
        "    raise ValueError('raw internal traceback')\n"
        "ValueError: raw internal traceback"
    )
    tb_msg = friendly_error(tb)
    assert "Traceback" not in tb_msg
    assert "review_page.py" not in tb_msg
    assert "ValueError" not in tb_msg
    assert "输入内容格式不正确" in tb_msg

    mismatch_msg = friendly_error("M3 声明与独立审校不一致：材质 6063-T6 与 6005-T5 不匹配")
    assert "M3" not in mismatch_msg
    assert "独立审校" not in mismatch_msg
    assert "自动识别结果与独立校验结果不一致，请核对图纸材质" in mismatch_msg

    msg2 = friendly_error(
        "Agent 阶段1拆分识别 (gui_import_page) FAILED; S2 Reviewer=BLOCKED; "
        "agt_12345678 core.agent.reviewer REVIEWER_EXCEPTION [DWG_PARSE_FAILED]"
    )
    for forbidden in (
        "Agent",
        "gui_import_page",
        "FAILED",
        "S2 Reviewer",
        "BLOCKED",
        "agt_12345678",
        "core.agent.reviewer",
        "REVIEWER_EXCEPTION",
        "DWG_PARSE_FAILED",
    ):
        assert forbidden not in msg2
    assert "图纸拆分与识别" in msg2
    assert "失败" in msg2
    assert "独立校验" in msg2
    assert "阻断" in msg2


def test_friendly_error_preserves_technical_codes_and_materials() -> None:
    msg = friendly_error("图号 GX-FAIL-01（材质 6061-T6 / 6005-T5）状态 PENDING")
    assert "GX-FAIL-01" in msg
    assert "6061-T6" in msg
    assert "6005-T5" in msg
    assert "待处理" in msg
    assert "PENDING" not in msg


def test_status_and_task_display_helpers() -> None:
    expected = {
        "PASS": "通过",
        "FAIL": "失败",
        "FAILED": "失败",
        "BLOCKED": "阻断",
        "PENDING": "待处理",
        "pending_review": "待审核",
        "UNCONFIRMED": "待确认",
        "UNKNOWN": "未知",
        "SKIPPED": "已跳过",
        "NOT TESTED": "未验证",
        "needs_reconcile": "待人工核对",
    }
    for raw, cn in expected.items():
        assert friendly_status(raw) == cn

    assert friendly_task_title("Agent 阶段1拆分识别 (gui_import_page)") == "图纸拆分与识别"
    assert (
        friendly_task_stage("S1 暂存完成，等待 S2 独立只读审校")
        == "拆分暂存完成，等待独立校验"
    )
    assert (
        friendly_task_summary("拆分与独立审校完成: 20 份图纸, 异常/待审 0 项")
        == "20 幅图纸｜异常及待审核：0 项"
    )
    assert friendly_run_id("agt_abc12345") == "当前批次"
    assert "拆分失败单元拦截" not in friendly_reason(
        "拆分失败单元拦截: demo.dwg [layout:A1] (PDF 页面为空)"
    )


def test_gui_pages_display_chinese_texts(isolated_workspace: Path) -> None:
    app, win, ctx = create_application(
        project_root=isolated_workspace,
        db_path=isolated_workspace / "database" / "test_runtime.db",
        skip_first_run_dialog=True,
        argv=["ui-localization-test"],
    )
    try:
        assert "Guoxuan" not in win.windowTitle()

        # 写入一条历史英文任务并校验首页展示
        tid = ctx.task_manager.create_task(
            "Agent 阶段1拆分识别 (gui_import_page)",
            "split_recognition",
            library_id=ctx.active_library_id,
        )
        ctx.task_manager.complete_task(
            tid,
            "拆分与独立审校完成: 20 份图纸, 异常/待审 0 项",
        )
        with ctx.db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET updated_at=? WHERE id=?",
                ("2026-11-23T18:56:01+08:00", tid),
            )

        win.dashboard_page.refresh()
        app.processEvents()
        assert win.dashboard_page.latest_task_lbl.text() == "图纸拆分与识别（已完成）"
        sub_txt = win.dashboard_page.latest_task_sub_lbl.text()
        assert "更新时间：2026-11-23 18:56:01" in sub_txt
        assert "处理结果：20 幅图纸｜异常及待审核：0 项" in sub_txt
        assert "gui_import_page" not in sub_txt
        assert "Agent" not in win.dashboard_page.latest_task_lbl.text()

        # CrossFill 页状态条应使用中文而非 PASS/FAIL，且展示已回填格数
        win.cross_fill_page._on_finished(
            {
                "verdict": "PASS",
                "intentional_writes": 8,
                "metrics": {
                    "compared_cells": 10,
                    "diff_count": 0,
                    "new_formula_errors": 0,
                    "unmatched_rows": 0,
                },
                "sheet_closure": [],
                "data_diffs": [],
                "conflicts": [],
                "anomalies": [],
                "header_errors": [],
                "unmatched": [],
            }
        )
        assert win.cross_fill_page.verdict_banner.text().startswith("通过 ·")
        assert "已回填 8 格" in win.cross_fill_page.verdict_banner.text()
        assert "PASS" not in win.cross_fill_page.verdict_banner.text()

        # CrossFill 另存默认文件名：目标文件名 + 尾缀（填空=_回填；插新列=_新列名）
        sample_target = isolated_workspace / "月度产值统计.xls"
        assert _default_output_filename(sample_target, WRITE_FILL_EXISTING, "任意列名") == "月度产值统计_回填.xls"
        assert _default_output_filename(sample_target, WRITE_INSERT_RIGHT, "单个箱体重量") == "月度产值统计_单个箱体重量.xls"
        assert _default_output_filename(sample_target, WRITE_INSERT_RIGHT, "重量/kg") == "月度产值统计_重量_kg.xls"

        win.cross_fill_page._on_failed("ValueError: C:\\secret\\path\\x.py broken")
        assert win.cross_fill_page.verdict_banner.text().startswith("失败 ·")
        assert "ValueError" not in win.cross_fill_page.verdict_banner.text()

        # 任务监控页、治理页
        win.tasks_page.refresh()
        app.processEvents()
        assert win.tasks_page.tasks_table.item(0, 1).text() == "图纸拆分与识别"
        assert win.tasks_page.tasks_table.item(0, 3).text() == "已完成"

        win.governance_page.refresh()
        app.processEvents()
        g_txt = win.governance_page.golden_label.text()
        assert "PASS" not in g_txt and "UNKNOWN" not in g_txt
        assert "True" not in g_txt and "False" not in g_txt
    finally:
        win.close()
        app.processEvents()
