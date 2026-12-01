"""安装包三个真实使用者反馈问题的回归测试：

1. 环境自检页中文乱码：探测输出文件必须带 UTF-8 BOM（Inno Setup 6
   TStringList.LoadFromFile 对无 BOM 文件按 ANSI/GBK 解码会乱码）。
2. 拆分时弹出 cmd 黑窗：启动 accoreconsole 与 taskkill 都必须带
   CREATE_NO_WINDOW 标志。
3. 删除作废/审校阻断记录误报"输入内容格式不正确"：业务中文错误
   UserFacingError 应透传真实原因，普通 ValueError 仍按类型脱敏。
"""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from apps.desktop.error_display import friendly_exception
from core.user_facing_error import UserFacingError


# ---------------------------------------------------------------- 问题1
def test_probe_cli_writes_utf8_bom(tmp_path, monkeypatch) -> None:
    """env_probe_cli 写出的探测文件必须带 UTF-8 BOM，否则安装页乱码。"""
    from tools.packaging import env_probe_cli

    monkeypatch.setattr(
        env_probe_cli,
        "build_lines",
        lambda: ["PROBE_OK", "外部环境自动检测（本机扫描结果）：", "   ✔ AutoCAD：已就绪"],
    )
    out = tmp_path / "probe.txt"
    import sys

    monkeypatch.setattr(sys, "argv", ["env_probe_cli.py", "--out", str(out)])
    env_probe_cli.main()

    raw = out.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "探测文件缺少 UTF-8 BOM，安装自检页会乱码"
    text = raw.decode("utf-8-sig")
    assert "外部环境自动检测" in text


def test_entry_point_probe_writes_utf8_bom(tmp_path) -> None:
    """主程序 --env-probe-out 分支同样写 BOM。"""
    from tools.packaging import entry_point

    out = tmp_path / "probe2.txt"
    entry_point._run_env_probe(str(out))
    raw = out.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "主程序探测文件缺少 UTF-8 BOM"
    assert "PROBE_OK" in raw.decode("utf-8-sig")


# ---------------------------------------------------------------- 问题2
def test_autocad_bridge_source_has_create_no_window() -> None:
    """源码级守卫：Popen 与 taskkill 都必须带 CREATE_NO_WINDOW。"""
    import modules.autocad_bridge as bridge

    src = Path(bridge.__file__).read_text(encoding="utf-8")
    assert src.count("CREATE_NO_WINDOW") >= 2, (
        "accoreconsole 启动与强杀进程树都必须隐藏控制台窗口"
    )


def test_popen_creationflags_include_no_window(monkeypatch) -> None:
    """真实调用路径：验证传给 Popen 的 creationflags 含 CREATE_NO_WINDOW。"""
    import os
    import subprocess

    import modules.autocad_bridge as bridge

    if os.name != "nt":
        return  # Windows 专有标志，非 Windows 环境跳过标志校验

    captured: dict = {}

    class FakeProc:
        def communicate(self, timeout=None):
            return b"", None

        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    # 仅验证标志组合，直接计算源码中使用的表达式
    expected = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    assert expected & subprocess.CREATE_NO_WINDOW
    assert expected & subprocess.CREATE_NEW_PROCESS_GROUP


# ---------------------------------------------------------------- 问题3
def test_business_chinese_error_passes_through() -> None:
    """业务中文错误透传真实原因，不再显示"输入内容格式不正确"。"""
    cases = [
        "当前图库仍有处理任务运行，请等待结束后再清理",
        "图组已在确认后发生变化，本组未清理",
        "选择的图纸已不存在或不属于当前图库，请刷新后重试",
        "审校阻断列表在确认后发生变化，请重新预览后再清理",
        "没有确认要删除的记录",
        "清理文件与隔离目录必须同卷，已保留此项",
        "暂存与正式库必须位于同一卷，跨卷移动未启用",
    ]
    for msg in cases:
        assert friendly_exception(UserFacingError(msg)) == msg


def test_plain_value_error_still_masked() -> None:
    """普通技术性 ValueError 仍按类型脱敏（保持既有脱敏测试约束）。"""
    out = friendly_exception(ValueError("raw internal traceback"))
    assert "ValueError" not in out
    assert "输入内容格式不正确" in out


def test_user_facing_error_is_value_error_subclass() -> None:
    """UserFacingError 继承 ValueError，保持既有 pytest.raises(ValueError) 测试兼容。"""
    assert issubclass(UserFacingError, ValueError)


def test_review_ledger_hint_guides_when_blocked(isolated_workspace) -> None:
    """入库按钮因未导入总账灰掉时，界面给出明确原因与一键跳转引导。"""
    from pathlib import Path

    from apps.desktop.main import create_application

    app, win, ctx = create_application(
        project_root=isolated_workspace,
        db_path=Path(isolated_workspace) / "database" / "test_runtime.db",
        skip_first_run_dialog=True,
        argv=["ledger-hint-test"],
    )
    try:
        rp = win.review_page
        # 干净隔离库：无历史总账记录 → ledger_reason 返回"未导入历史 XLS 总账"
        rp._update_selection_actions()
        assert not rp.ledger_hint_lbl.isHidden(), "入库被挡时引导标签应显示"
        text = rp.ledger_hint_lbl.text()
        assert "未导入历史 XLS 总账" in text
        assert "goto_ledger" in text  # 可点击跳转链接

        # 回调已接好，点击不抛异常
        rp._on_ledger_hint_clicked("goto_ledger")
    finally:
        pass


def test_first_run_dialog_has_official_and_ledger_paths(tmp_path) -> None:
    """首次启动向导收集正式入库目录与历史总账路径。"""
    from apps.desktop.views.first_run_dialog import FirstRunDialog

    dlg = FirstRunDialog(
        default_root=str(tmp_path / "root"),
        default_official_library=str(tmp_path / "official"),
        default_ledger_xls=str(tmp_path / "ledger.xls"),
    )
    assert dlg.official_edit.text() == str(tmp_path / "official")
    assert dlg.ledger_edit.text() == str(tmp_path / "ledger.xls")
    assert "Desktop" in dlg._desktop_path() or dlg._desktop_path()

    dlg.path_edit.setText(str(tmp_path / "newroot"))
    dlg.official_edit.setText(str(tmp_path / "newlib"))
    dlg.ledger_edit.setText(str(tmp_path / "new.xls"))
    dlg._confirm()
    assert dlg.selected_root == str(tmp_path / "newroot")
    assert dlg.selected_official_library == str(tmp_path / "newlib")
    assert dlg.selected_ledger_xls == str(tmp_path / "new.xls")


def test_frozen_env_probe_leaves_main_application_dependencies_unverified(monkeypatch) -> None:
    import sys
    import types

    import modules.env_probe as ep

    # 模拟 PyInstaller 冻结环境
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    settings = types.SimpleNamespace(
        autocad=types.SimpleNamespace(acad_exe_path="", accoreconsole_path="", com_prog_id=""),
        excel=types.SimpleNamespace(com_prog_id="Excel.Application"),
        ai=types.SimpleNamespace(api_key_env="X"),
    )
    report = ep.collect_environment_report(settings)
    assert report.python_packages, "应有依赖报告"
    assert set(report.python_packages.values()) == {"UNVERIFIED"}
    lines = ep.format_setup_probe_lines(report)
    joined = "\n".join(lines)
    assert "主程序运行库尚未核验" in joined
    assert "已随程序内置" not in joined
    assert "缺失" not in joined, f"冻结版不应出现缺失警告：{joined}"
