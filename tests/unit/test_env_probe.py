"""纯单元测试：环境探针逻辑，使用可控模拟环境，不依赖真实主机安装状态。"""
from __future__ import annotations

from types import SimpleNamespace
from pathlib import Path

import modules.env_probe as env_probe


class _FakePath:
    def __init__(self, value: str, exists: bool):
        self._value = value
        self._exists = exists
        self.parent = SimpleNamespace(name=Path(value).parent.name)

    def is_file(self) -> bool:
        return self._exists

    def __str__(self) -> str:
        return self._value


def _fake_settings(acad_exists: bool, accore_exists: bool, excel_registered: bool):
    return SimpleNamespace(
        autocad=SimpleNamespace(
            acad_exe_path=r"C:\Program Files\Autodesk\AutoCAD 2027\acad.exe",
            accoreconsole_path=r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe",
            com_prog_id="AutoCAD.Application.26",
        ),
        excel=SimpleNamespace(com_prog_id="Excel.Application"),
        ai=SimpleNamespace(api_key_env="GX_UNIT_TEST_KEY"),
    )


def _collect(monkeypatch, *, acad_exists=True, accore_exists=True, excel_registered=True):
    settings = _fake_settings(acad_exists, accore_exists, excel_registered)
    files = {
        settings.autocad.acad_exe_path: acad_exists,
        settings.autocad.accoreconsole_path: accore_exists,
    }
    excel_path = r"C:\Program Files\Microsoft Office\Root\Office16\EXCEL.EXE"

    def fake_path(value):
        return _FakePath(str(value), files.get(str(value), False))

    monkeypatch.setattr(env_probe, "Path", fake_path)
    monkeypatch.setattr(env_probe, "_run_version_cmd", lambda cmd: "vUnit")
    monkeypatch.setattr(env_probe, "shutil", SimpleNamespace(which=lambda name: f"C:\\tools\\{name}.exe"))
    monkeypatch.setattr(
        env_probe,
        "_check_com_progid",
        lambda prog_id: "{TEST-CLSID}" if prog_id == "Excel.Application" else "",
    )
    monkeypatch.setenv("GX_UNIT_TEST_KEY", "unit-value")
    return env_probe.collect_environment_report(settings)


def test_probe_reports_autocl_generic_name_with_real_version(monkeypatch):
    report = _collect(monkeypatch)
    by_name = {c.name: c for c in report.components}
    acad = by_name["AutoCAD（DWG 拆分、渲染时需要）"]
    assert acad.available is True
    assert acad.version == "AutoCAD 2027"
    assert acad.path == r"C:\Program Files\Autodesk\AutoCAD 2027\acad.exe"
    assert by_name["accoreconsole.exe"].available is True
    assert by_name["Microsoft Excel"].available is True
    # API key is reported as presence only; value is never exposed.
    assert by_name["DeepSeek API Key"].available is True
    assert "unit-value" not in str(report.to_dict())


def test_probe_marks_missing_autocad_unavailable(monkeypatch):
    report = _collect(monkeypatch, acad_exists=False, accore_exists=False)
    by_name = {c.name: c for c in report.components}
    assert by_name["AutoCAD（DWG 拆分、渲染时需要）"].available is False
    assert by_name["AutoCAD（DWG 拆分、渲染时需要）"].version == ""
    assert by_name["accoreconsole.exe"].available is False


def test_probe_host_fields_are_present(monkeypatch):
    report = _collect(monkeypatch)
    assert report.os_info
    assert report.python_version
    assert report.python_executable


def test_probe_distinguishes_wps_from_microsoft_excel(monkeypatch):
    from apps.desktop.views.settings_page import format_probe_lines

    settings = _fake_settings(True, True, True)
    monkeypatch.setattr(env_probe, "_run_version_cmd", lambda cmd: "vUnit")
    monkeypatch.setattr(env_probe, "shutil", SimpleNamespace(which=lambda name: f"C:\\tools\\{name}.exe"))
    monkeypatch.setattr(
        env_probe,
        "_check_com_progid",
        lambda prog_id: "{WPS-CLSID}" if prog_id == "Excel.Application" else "",
    )
    monkeypatch.setattr(
        env_probe,
        "_read_clsid_local_server",
        lambda clsid: r"C:\Users\Admin\AppData\Local\Kingsoft\WPS Office\et.exe",
    )
    monkeypatch.setattr(
        env_probe,
        "Path",
        lambda value: _FakePath(str(value), False),
    )

    report = env_probe.collect_environment_report(settings)
    excel_comp = next(c for c in report.components if c.name == "Microsoft Excel")
    assert excel_comp.available is True
    assert "WPS" in excel_comp.version
    assert "WPS" in excel_comp.detail
    assert excel_comp.path.endswith("et.exe")

    probe_text = "\n".join(format_probe_lines(report, Path(r"C:\data"), True))
    assert "WPS 兼容模式" in probe_text
    assert "真 Microsoft Excel 优先" in probe_text

    installer_text = "\n".join(env_probe.installer_probe_lines(settings, {}))
    assert "WPS 表格接管 Excel 自动化接口" in installer_text


def test_env_check_flags_wps_and_residual_et(monkeypatch):
    import tools.env_check as env_check

    monkeypatch.setattr(
        env_check,
        "_inspect_excel_com",
        lambda: {"registered": True, "is_wps": True, "server_path": r"C:\WPS\et.exe"},
    )
    monkeypatch.setattr(env_check, "_detect_residual_excel_processes", lambda: [])
    res = env_check.check_excel_environment()
    assert res["status"] == "WARN"
    assert res["is_wps"] is True
    assert "WPS" in res["detail"]

    monkeypatch.setattr(env_check, "_detect_residual_excel_processes", lambda: ["et.exe:4321"])
    res_proc = env_check.check_excel_environment()
    assert res_proc["status"] == "WARN"
    assert "et.exe:4321" in res_proc["detail"]
