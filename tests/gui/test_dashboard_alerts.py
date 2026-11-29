"""首页异常提醒的日期展示与人工忽略入口回归（右键忽略此条/全部）。"""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt

from apps.desktop.main import create_application


@pytest.fixture
def app_env(isolated_workspace: Path):
    app, win, ctx = create_application(
        project_root=isolated_workspace, db_path=isolated_workspace / "database" / "test_runtime.db",
        skip_first_run_dialog=True,
        argv=["dashboard-alerts"],
    )
    try:
        yield app, win, ctx
    finally:
        win.close()
        app.processEvents()


def _add_open_issue(ctx, issue_type="material_conflict", drawing_no="GX-A", unit_id="u1",
                    created_at="2026-11-16T08:46:03.261330+08:00"):
    """直接插入 open issue，并回填指定创建时间（便于断言日期展示）。"""
    iid = ctx.db.add_audit_issue(
        library_id=ctx.active_library_id, task_id=None, issue_type=issue_type,
        severity="warning", drawing_no=drawing_no, description="测试异常描述",
    )
    with ctx.db.connect() as conn:
        conn.execute("UPDATE audit_issues SET created_at=? WHERE id=?", (created_at, iid))
    return iid


def test_alert_rows_show_date_and_carry_issue_id(app_env):
    app, win, ctx = app_env
    iid = _add_open_issue(ctx, created_at="2026-11-16T08:46:03+08:00")
    page = win.dashboard_page
    page.refresh()
    app.processEvents()

    rows = [page.alerts_list.item(i) for i in range(page.alerts_list.count())]
    match = [it for it in rows if it.data(Qt.UserRole + 1) == iid]
    assert len(match) == 1
    assert "2026-11-16" in match[0].text()
    assert "材质冲突" in match[0].text()  # issue_type_cn 中文标签
    assert match[0].data(Qt.UserRole) == "review"  # 双击仍跳审核页


def test_context_menu_ignore_single_closes_only_that_issue(app_env):
    app, win, ctx = app_env
    iid1 = _add_open_issue(ctx, "material_conflict", "GX-A", "u1")
    iid2 = _add_open_issue(ctx, "void_drawing", "GX-B", "u2")
    page = win.dashboard_page
    page.refresh()
    app.processEvents()

    # 右键菜单动作落到 ignore_alert(issue_id=...)；直接验证动作逻辑，避免菜单弹窗阻塞
    assert page.ignore_alert(issue_id=iid1) == 1
    app.processEvents()

    def status_of(iid):
        with ctx.db.connect() as conn:
            return conn.execute("SELECT status FROM audit_issues WHERE id=?", (iid,)).fetchone()[0]

    assert status_of(iid1) == "ignored"
    assert status_of(iid2) == "open"
    # 首页刷新后仅剩 iid2 的提醒
    remaining_ids = [
        page.alerts_list.item(i).data(Qt.UserRole + 1)
        for i in range(page.alerts_list.count())
    ]
    assert iid1 not in remaining_ids and iid2 in remaining_ids


def test_context_menu_ignore_all_closes_all_open(app_env):
    app, win, ctx = app_env
    iid1 = _add_open_issue(ctx, "material_conflict", "GX-A", "u1")
    iid2 = _add_open_issue(ctx, "void_drawing", "GX-B", "u2")
    page = win.dashboard_page
    page.refresh()
    app.processEvents()

    assert page.ignore_alert(ignore_all=True) == 2
    app.processEvents()

    with ctx.db.connect() as conn:
        statuses = [r[0] for r in conn.execute("SELECT status FROM audit_issues ORDER BY id")]
    assert statuses == ["ignored", "ignored"]
    assert all(
        page.alerts_list.item(i).data(Qt.UserRole + 1) is None
        for i in range(page.alerts_list.count())
    )


def test_restore_alert_brings_ignored_back(app_env):
    app, win, ctx = app_env
    iid = _add_open_issue(ctx)
    page = win.dashboard_page
    page.refresh()
    app.processEvents()
    assert page.ignore_alert(issue_id=iid) == 1
    assert page.restore_alert(restore_all=True) == 1

    with ctx.db.connect() as conn:
        status = conn.execute("SELECT status FROM audit_issues WHERE id=?", (iid,)).fetchone()[0]
    assert status == "open"
    ids = [page.alerts_list.item(i).data(Qt.UserRole + 1) for i in range(page.alerts_list.count())]
    assert iid in ids  # 首页重新显示该提醒
