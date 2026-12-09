"""查图页截面宽高区间反查与导入页安全取消单元测试。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.agent import AgentExecutionReport, AgentTaskMode, AgentTaskRequest
from core.database import DatabaseManager
from core.query_repository import (
    drawing_overviews,
    extract_record_dimensions,
    ledger_overviews,
    matches_dimension_filter,
    parse_dimension_value,
)
from apps.desktop.views.workers import DrawingProcessWorker


# ----------------------------------------------------------------------
# 1. 尺寸解析与过滤逻辑测试
# ----------------------------------------------------------------------

def test_parse_dimension_value():
    # 纯数值与浮点
    assert parse_dimension_value(120) == 120.0
    assert parse_dimension_value(125.6) == 125.6
    assert parse_dimension_value("120") == 120.0
    assert parse_dimension_value(" 125.65 ") == 125.65

    # 带公差文本
    assert parse_dimension_value("120 ±0.2") == 120.0
    assert parse_dimension_value("120±0.5") == 120.0
    assert parse_dimension_value("120 (+0.1/-0.2)") == 120.0
    assert parse_dimension_value("120 +0.1/-0.2") == 120.0

    # 无效值容错
    assert parse_dimension_value(None) is None
    assert parse_dimension_value("") is None
    assert parse_dimension_value("   ") is None
    assert parse_dimension_value("待定") is None
    assert parse_dimension_value("-") is None


def test_extract_record_dimensions():
    # 从 metadata_json 的 profile_dimensions 提取
    rec1 = {
        "metadata_json": json.dumps({
            "profile_dimensions": {"width_mm": 120.5, "height_mm": 45.0}
        })
    }
    w, h = extract_record_dimensions(rec1)
    assert w == 120.5
    assert h == 45.0

    # 从 recognition_evidence 提取
    rec2 = {
        "metadata_json": json.dumps({
            "recognition_evidence": {
                "profile_dimensions": {"width_mm": 88.0, "height_mm": 32.5}
            }
        })
    }
    w, h = extract_record_dimensions(rec2)
    assert w == 88.0
    assert h == 32.5

    # 人工确认尺寸优先于提取尺寸
    rec3 = {
        "metadata_json": json.dumps({
            "profile_dimensions": {"width_mm": 88.0, "height_mm": 32.5},
            "manual_confirmed_dimensions": {"width_mm": 90.0, "height_mm": 35.0},
        })
    }
    w, h = extract_record_dimensions(rec3)
    assert w == 90.0
    assert h == 35.0

    # 从总账直接字段提取
    rec4 = {"width_mm": 150.0, "height_mm": 60.0}
    w, h = extract_record_dimensions(rec4)
    assert w == 150.0
    assert h == 60.0

    # 从总账 raw_fields_json 复合尺寸提取
    rec5 = {
        "raw_fields_json": json.dumps({"断面尺寸": "110×40"})
    }
    w, h = extract_record_dimensions(rec5)
    assert w == 110.0
    assert h == 40.0


def test_matches_dimension_filter():
    rec = {"width_mm": 120.0, "height_mm": 50.0}

    # 无任何过滤条件
    assert matches_dimension_filter(rec) is True

    # 宽单边过滤
    assert matches_dimension_filter(rec, width_min=100.0) is True
    assert matches_dimension_filter(rec, width_min=125.0) is False
    assert matches_dimension_filter(rec, width_max=130.0) is True
    assert matches_dimension_filter(rec, width_max=110.0) is False

    # 宽高双边过滤
    assert matches_dimension_filter(rec, width_min=100.0, width_max=150.0, height_min=40.0, height_max=60.0) is True
    assert matches_dimension_filter(rec, width_min=100.0, width_max=150.0, height_min=55.0, height_max=60.0) is False

    # 无尺寸记录处理：有过滤条件时不命中，无过滤条件时命中
    empty_rec = {}
    assert matches_dimension_filter(empty_rec) is True
    assert matches_dimension_filter(empty_rec, width_min=100.0) is False
    assert matches_dimension_filter(empty_rec, height_max=50.0) is False


# ----------------------------------------------------------------------
# 2. 数据层 drawing_overviews 与 ledger_overviews 真实查询测试
# ----------------------------------------------------------------------

def test_query_repository_dimension_filtering(test_db: DatabaseManager):
    lib_id = test_db.create_library("GX-DIM", "尺寸测试图库", "C:/drawings")

    # 插入 3 条图纸记录：一条大尺寸(150x80)，一条中尺寸(100x40)，一条无尺寸
    with test_db.connect() as conn:
        conn.execute(
            """
            INSERT INTO drawings (
                library_id, agent_run_id, unit_id, drawing_no, drawing_title,
                source_file_path, source_sha256, file_format,
                admission_status, void_status, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'sha1', 'dwg', 'approved', 'valid', ?, '2026-11-21', '2026-11-21')
            """,
            (
                lib_id, "run_01", "u1", "DWG-150", "大截面图纸", "C:/drawings/f1.dwg",
                json.dumps({"profile_dimensions": {"width_mm": 150.0, "height_mm": 80.0}}),
            ),
        )
        conn.execute(
            """
            INSERT INTO drawings (
                library_id, agent_run_id, unit_id, drawing_no, drawing_title,
                source_file_path, source_sha256, file_format,
                admission_status, void_status, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'sha2', 'dwg', 'approved', 'valid', ?, '2026-11-21', '2026-11-21')
            """,
            (
                lib_id, "run_01", "u2", "DWG-100", "中截面图纸", "C:/drawings/f2.dwg",
                json.dumps({"profile_dimensions": {"width_mm": 100.0, "height_mm": 40.0}}),
            ),
        )
        conn.execute(
            """
            INSERT INTO drawings (
                library_id, agent_run_id, unit_id, drawing_no, drawing_title,
                source_file_path, source_sha256, file_format,
                admission_status, void_status, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'sha3', 'dwg', 'approved', 'valid', ?, '2026-11-21', '2026-11-21')
            """,
            (
                lib_id, "run_01", "u3", "DWG-NODIM", "无尺寸图纸", "C:/drawings/f3.dwg",
                json.dumps({}),
            ),
        )

    # 1. 不设过滤条件，返回全量 3 条
    all_rows = drawing_overviews(test_db, lib_id)
    assert len(all_rows) == 3

    # 2. 过滤 宽 >= 120，仅返回 DWG-150
    w120_rows = drawing_overviews(test_db, lib_id, width_min=120.0)
    assert len(w120_rows) == 1
    assert w120_rows[0]["drawing_no"] == "DWG-150"

    # 3. 过滤 高 <= 50，仅返回 DWG-100（无尺寸不命中）
    h50_rows = drawing_overviews(test_db, lib_id, height_max=50.0)
    assert len(h50_rows) == 1
    assert h50_rows[0]["drawing_no"] == "DWG-100"

    # 4. 插入总账记录进行测试
    imp_id = test_db.save_ledger_import(
        library_id=lib_id,
        workbook_path="test_ledger.xls",
        workbook_sha256="abc",
        drawing_dir_path="C:/drawings",
        records=[
            {
                "sheet_name": "Sheet1",
                "row_index": 2,
                "raw_drawing_no": "LED-150",
                "normalized_drawing_no": "LED-150",
                "drawing_title": "总账大图",
                "width_mm": 150.0,
                "height_mm": 80.0,
            },
            {
                "sheet_name": "Sheet1",
                "row_index": 3,
                "raw_drawing_no": "LED-100",
                "normalized_drawing_no": "LED-100",
                "drawing_title": "总账中图",
                "width_mm": 100.0,
                "height_mm": 40.0,
            },
        ],
        images=[],
        unlinked_files=[],
    )

    led_all = ledger_overviews(test_db, imp_id)
    assert len(led_all) == 2

    led_w = ledger_overviews(test_db, imp_id, width_min=120.0)
    assert len(led_w) == 1
    assert led_w[0]["raw_drawing_no"] == "LED-150"


# ----------------------------------------------------------------------
# 3. DrawingProcessWorker 逐文件进度与安全取消测试
# ----------------------------------------------------------------------

def test_drawing_process_worker_safe_cancel(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])

    mock_agent = MagicMock()
    mock_db = MagicMock()
    mock_agent.db = mock_db
    mock_agent.sandbox_manager.sandbox_dir = tmp_path

    # 模拟 3 个文件的批量任务
    req = AgentTaskRequest(
        intent="测试批量导入",
        input_paths=["file1.dwg", "file2.dwg", "file3.dwg"],
        library_id=1,
        source_name="test",
        mode=AgentTaskMode.LOCAL_FIRST,
    )

    worker = DrawingProcessWorker(
        agent=mock_agent,
        request=req,
        pending_review_dir=tmp_path / "pending",
    )

    # 记录收到的信号
    started_files = []
    completed_files = []
    cancel_results = []
    normal_completed = []

    worker.file_started.connect(lambda cur, tot, name, done: started_files.append((cur, tot, name, done)))
    worker.file_completed.connect(lambda cur, tot, name, done: completed_files.append((cur, tot, name, done)))
    worker.cancelled.connect(lambda rep, done, skip: cancel_results.append((rep, done, skip)))
    worker.completed.connect(lambda rep: normal_completed.append(rep))

    # 当处理完第 1 个文件时，触发安全取消
    def fake_run(single_req):
        report = AgentExecutionReport(
            task_id="run_test_01",
            trace_id="t1",
            idempotency_key="k1",
            status="completed",
            mode="local_first",
            llm_used=False,
            llm_cost_usd=0.0,
            replayed_from_idempotency=False,
            understanding={},
            plan={},
            step_traces=[],
            tool_calls=[],
            m3_batch_summary={"total_units": 1},
            review_verdict={},
            persisted_drawing_ids=[101],
        )
        # 第一次执行完后请求取消
        if len(started_files) == 1:
            worker.request_cancel()
        return report

    mock_agent.run.side_effect = fake_run

    worker.run()

    # 验证行为：
    # 1. 只有第 1 个文件被执行，第 2、3 个文件被跳过
    assert len(started_files) == 1
    assert started_files[0][0] == 1
    assert started_files[0][1] == 3
    assert len(completed_files) == 1

    # 2. 触发了 cancelled 信号，未触发 completed 信号
    assert len(cancel_results) == 1
    rep, done_cnt, skip_cnt = cancel_results[0]
    assert done_cnt == 1
    assert skip_cnt == 2
    assert len(normal_completed) == 0

    # 3. mock_agent.run 只被调用了一次
    assert mock_agent.run.call_count == 1


# ----------------------------------------------------------------------
# 4. ImportPage 与 QueryPage 控件联动测试
# ----------------------------------------------------------------------

def test_import_page_cancel_ui_state(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from apps.desktop.views.import_page import ImportPage

    app = QApplication.instance() or QApplication([])
    mock_ctx = MagicMock()
    mock_ctx.db = MagicMock()
    mock_ctx.db.list_libraries.return_value = [{"id": 1, "code": "GX-01", "name": "测试图库"}]
    mock_ctx.db.get_state.return_value = ""
    mock_ctx.db.list_drawings_by_run.return_value = []
    mock_ctx.task_manager = MagicMock()

    page = ImportPage(mock_ctx)

    # 1. 初始状态：取消按钮不可见
    assert page.cancel_process_btn.isHidden() is True
    assert page.process_progress.isHidden() is True

    # 2. 模拟运行状态启动：取消按钮可见且使能，文案为“取消剩余任务”
    page._set_split_running(True, "⏳ 正在处理...")
    assert page.cancel_process_btn.isHidden() is False
    assert page.cancel_process_btn.isEnabled() is True
    assert page.cancel_process_btn.text() == "取消剩余任务"
    assert page.process_progress.isHidden() is False

    # 3. 模拟用户点击取消按钮（调用 request_cancel_processing）
    mock_worker = MagicMock()
    mock_worker.isRunning.return_value = True
    page._split_worker = mock_worker
    page.request_cancel_processing()

    # 取消按钮立即置灰并更新文案，且调用了 worker 的 request_cancel
    assert page.cancel_process_btn.isEnabled() is False
    assert "正在安全停止" in page.cancel_process_btn.text()
    mock_worker.request_cancel.assert_called_once()

    # 4. 模拟工作线程发出取消信号后的回调处理 _on_split_cancelled
    mock_report = MagicMock()
    mock_report.task_id = "run_cancel_01"
    page._on_split_cancelled(mock_report, completed_cnt=2, skipped_cnt=3)

    # 运行态恢复：取消按钮隐藏，文案更新为已取消提示
    assert page.cancel_process_btn.isHidden() is True
    assert "已取消：已完成 2 / 5 份，跳过剩余 3 份" in page.process_status_lbl.text()
    assert page.goto_review_btn.isEnabled() is True


def test_query_page_filter_inputs(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from apps.desktop.views.query_page import QueryPage

    app = QApplication.instance() or QApplication([])
    mock_ctx = MagicMock()
    mock_ctx.db = MagicMock()
    mock_ctx.active_library_id = 1
    mock_ctx.db.get_current_ledger_import.return_value = None
    mock_ctx.db.list_void_drawings.return_value = []
    mock_ctx.db.list_drawings_by_run.return_value = []

    page = QueryPage(mock_ctx)

    # 1. 检查宽高过滤输入框初始状态
    assert hasattr(page, "width_min_edit")
    assert hasattr(page, "width_max_edit")
    assert hasattr(page, "height_min_edit")
    assert hasattr(page, "height_max_edit")
    assert page.width_min_edit.text() == ""

    # 2. 设置数值后通过 _query_request 验证正确提取为浮点数
    page.width_min_edit.setText("100.5")
    page.width_max_edit.setText("200")
    page.height_min_edit.setText("45")
    page.height_max_edit.setText("80.2")

    req = page._query_request()
    assert req["width_min"] == 100.5
    assert req["width_max"] == 200.0
    assert req["height_min"] == 45.0
    assert req["height_max"] == 80.2

    # 3. 点击重置按钮后，输入框全部清空，请求中对应键为 None
    page.reset_filters()
    assert page.width_min_edit.text() == ""
    assert page.width_max_edit.text() == ""
    assert page.height_min_edit.text() == ""
    assert page.height_max_edit.text() == ""

    req_reset = page._query_request()
    assert req_reset["width_min"] is None
    assert req_reset["width_max"] is None
    assert req_reset["height_min"] is None
    assert req_reset["height_max"] is None

