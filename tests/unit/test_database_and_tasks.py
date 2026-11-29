"""SQLite 数据库与任务状态机单元测试。"""

from __future__ import annotations

from core.database import DatabaseManager
from core.task_manager import TaskManager


def test_sqlite_schema_tables_created(test_db: DatabaseManager) -> None:
    tables = set(test_db.list_tables())
    expected = {
        "libraries",
        "tasks",
        "task_steps",
        "drawings",
        "excel_records",
        "audit_issues",
        "file_audit_logs",
        "ai_usage_logs",
        "sandbox_experiments",
        "system_state",
    }
    assert expected.issubset(tables)


def test_library_crud_and_dashboard_stats(test_db: DatabaseManager) -> None:
    lib_id = test_db.create_library("GX-01", "电池结构图库", r"D:\Drawings\GX01")
    libs = test_db.list_libraries()
    assert len(libs) == 1
    assert libs[0]["id"] == lib_id
    assert libs[0]["code"] == "GX-01"

    test_db.set_state("data_root", r"D:\Drawings")
    assert test_db.get_state("data_root") == r"D:\Drawings"

    stats = test_db.get_dashboard_stats(lib_id)
    assert stats["libraries_count"] == 1
    assert stats["drawings_count"] == 0


def test_task_lifecycle_pause_resume_and_steps(test_db: DatabaseManager) -> None:
    tm = TaskManager(test_db)
    events = []
    tm.add_listener(lambda ev, payload: events.append((ev, payload)))

    lib_id = test_db.create_library("GX-T", "测试图库", "C:/temp")
    tid = tm.create_task("测试拆分流水线", "split", library_id=lib_id, user_prompt="拆分样本")
    tm.start_task(tid, "S1 解析中")
    tm.update_progress(tid, 45.0, "S1 已拆分半数")
    tm.pause_task(tid, "等待人工介入")
    assert tm.get_task_detail(tid)["status"] == "paused"

    tm.resume_task(tid, "继续执行 S2")
    tm.add_step(
        tid,
        1,
        "CAD 自动化工程师",
        skill_name="autocad-automation",
        tool_name="AcCoreConsoleRunner",
        status="completed",
        evidence={"layouts": ["Model", "A1-01"]},
        output_summary="提取 2 个布局",
    )
    tm.complete_task(tid, "流水线完成")

    detail = tm.get_task_detail(tid)
    assert detail is not None
    assert detail["status"] == "completed"
    assert detail["progress"] == 100.0
    assert len(detail["steps"]) == 1
    assert any(e[0] == "task_completed" for e in events)
