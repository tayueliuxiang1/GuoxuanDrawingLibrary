r"""审核页「阻断退回待审」入口的界面级回归。

只验证入口存在、接线正确、无阻断时不误弹确认框；真正的状态流转由
tests/unit/test_blocked_requeue.py 在服务层覆盖，这里不重复。
"""

from __future__ import annotations

from pathlib import Path


def _make_app(isolated_workspace):
    from apps.desktop.main import create_application

    return create_application(
        project_root=isolated_workspace,
        db_path=Path(isolated_workspace) / "database" / "test_requeue_ui.db",
        skip_first_run_dialog=True,
        argv=["requeue-ui-test"],
    )


def test_requeue_button_exists_and_is_wired(isolated_workspace) -> None:
    _app, win, _ctx = _make_app(isolated_workspace)
    rp = win.review_page

    assert hasattr(rp, "requeue_blocked_btn"), "审核页缺少「阻断退回待审」入口"
    btn = rp.requeue_blocked_btn
    assert btn.text() == "阻断退回待审"
    # 提示里必须讲清"不删文件"，否则用户会把它当成清理按钮用
    tip = btn.toolTip()
    assert "不删除记录" in tip and "不移动" in tip


def test_requeue_is_disabled_while_processing(isolated_workspace) -> None:
    """后台任务运行期间必须冻结入口，避免与导入/入库事务叠加。"""
    _app, win, _ctx = _make_app(isolated_workspace)
    rp = win.review_page

    rp._set_processing_state(True, "处理中")
    try:
        assert not rp.requeue_blocked_btn.isEnabled()
    finally:
        rp._set_processing_state(False)
    assert rp.requeue_blocked_btn.isEnabled()


def test_requeue_on_clean_library_does_not_open_confirm(isolated_workspace, monkeypatch) -> None:
    """没有阻断记录时只给提示，不应弹出确认框。"""
    _app, win, _ctx = _make_app(isolated_workspace)
    rp = win.review_page

    import apps.desktop.views.workflow_actions as wa

    called = {"n": 0}

    def _boom(*args, **kwargs):
        called["n"] += 1
        return False

    monkeypatch.setattr(wa, "confirm_action", _boom)

    guidance: list[tuple] = []
    monkeypatch.setattr(rp, "_show_guidance", lambda *a, **k: guidance.append(a))

    rp.requeue_review_blocked()

    assert called["n"] == 0, "无阻断记录时不应该弹确认框"
    assert guidance, "应当给出提示"
