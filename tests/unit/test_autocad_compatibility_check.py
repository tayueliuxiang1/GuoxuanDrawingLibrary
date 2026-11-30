"""AutoCAD 版本能力自检单元测试（纯函数 + 配置对象，不启动 CAD、不写注册表）。"""

from __future__ import annotations

from pathlib import Path

from apps.desktop.views.settings_page import format_probe_lines
from core.config import AutoCADConfig, Settings
from modules.env_probe import (
    VALIDATED_AUTOCAD_YEAR,
    AutocadCompatibility,
    ComponentStatus,
    EnvironmentReport,
    check_autocad_compatibility,
    format_setup_probe_lines,
    parse_autocad_year,
)


def test_parse_autocad_year_from_path_variants() -> None:
    assert parse_autocad_year(r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe") == 2027
    assert parse_autocad_year(r"C:\Program Files\Autodesk\AutoCAD 2024\acad.exe") == 2024
    assert parse_autocad_year("Autodesk/AutoCAD 2018/accoreconsole.exe") == 2018
    assert parse_autocad_year(r"C:\Program Files\Autodesk\AutoCAD\accoreconsole.exe") is None
    assert parse_autocad_year("") is None


def test_compatibility_validated_vs_other_year() -> None:
    ok = AutocadCompatibility(
        detected_year=VALIDATED_AUTOCAD_YEAR,
        path=r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe",
        com_prog_id="AutoCAD.Application.26",
        available=True,
    )
    assert ok.is_validated is True
    assert ok.warning == ""

    other = AutocadCompatibility(
        detected_year=2024,
        path=r"C:\Program Files\Autodesk\AutoCAD 2024\accoreconsole.exe",
        com_prog_id="AutoCAD.Application.25",
        available=True,
    )
    assert other.is_validated is False
    assert "AutoCAD 2024" in other.warning
    assert "AutoCAD 2027" in other.warning
    assert "人工复核" in other.warning
    assert "progid" not in other.warning.lower()
    assert "Error" not in other.warning


def test_compatibility_missing_cad() -> None:
    missing = AutocadCompatibility(detected_year=None, available=False)
    assert missing.is_validated is False
    assert "未检测到可用的 AutoCAD" in missing.warning


def test_check_compatibility_uses_configured_paths(tmp_path: Path) -> None:
    cad_dir = tmp_path / "Autodesk" / "AutoCAD 2023"
    cad_dir.mkdir(parents=True)
    console = cad_dir / "accoreconsole.exe"
    console.write_bytes(b"stub")

    settings = Settings(
        autocad=AutoCADConfig(
            accoreconsole_path=str(console),
            acad_exe_path=str(cad_dir / "acad.exe"),
            com_prog_id="AutoCAD.Application.24",
        )
    )
    result = check_autocad_compatibility(settings)
    assert result.available is True
    assert result.detected_year == 2023
    assert result.is_validated is False
    assert "AutoCAD 2023" in result.warning


def test_probe_output_shows_version_warning_for_other_year() -> None:
    compat = AutocadCompatibility(
        detected_year=2024,
        path=r"C:\Program Files\Autodesk\AutoCAD 2024\accoreconsole.exe",
        com_prog_id="AutoCAD.Application.25",
        available=True,
    )
    report = EnvironmentReport(
        os_info="", python_version="", python_executable="",
        components=[ComponentStatus(name="AutoCAD（DWG 拆分、渲染时需要）", available=True)],
        autocad_compatibility=compat,
    )
    text = "\n".join(format_probe_lines(report, Path(r"C:\data"), True))
    assert "⚠" in text
    assert "检测到 AutoCAD 2024" in text
    assert "已验证基准 AutoCAD 2027" in text
    assert "人工复核" in text


def test_probe_output_validated_year_has_no_warning() -> None:
    compat = AutocadCompatibility(
        detected_year=VALIDATED_AUTOCAD_YEAR,
        path=r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe",
        com_prog_id="AutoCAD.Application.26",
        available=True,
    )
    report = EnvironmentReport(
        os_info="", python_version="", python_executable="",
        components=[ComponentStatus(name="AutoCAD（DWG 拆分、渲染时需要）", available=True)],
        autocad_compatibility=compat,
    )
    text = "\n".join(format_probe_lines(report, Path(r"C:\data"), True))
    assert "✔ CAD 版本自检" in text
    assert "人工复核" not in text


def test_setup_probe_lines_lists_all_external_software() -> None:
    """首次启动清单覆盖全部外部软件：CAD/Excel/Node/Git/依赖，且中文可读。"""
    compat = AutocadCompatibility(
        detected_year=2024,
        path=r"C:/Program Files/Autodesk/AutoCAD 2024/accoreconsole.exe",
        com_prog_id="AutoCAD.Application.25",
        available=True,
    )
    report = EnvironmentReport(
        os_info="Windows", python_version="3.14", python_executable="python.exe",
        components=[
            ComponentStatus(name="AutoCAD（DWG 拆分、渲染时需要）", available=True, version="AutoCAD 2024"),
            ComponentStatus(name="Microsoft Excel", available=False, detail="COM ProgID 未注册"),
            ComponentStatus(name="Node.js", available=True, version="v20.0.0"),
            ComponentStatus(name="Git", available=False),
        ],
        python_packages={"ezdxf": "0.18", "PySide6": "NOT_INSTALLED"},
        autocad_compatibility=compat,
    )
    lines = format_setup_probe_lines(report)
    text = "\n".join(lines)
    assert "外部环境自动检测" in text
    for keyword in ("AutoCAD", "Microsoft Excel", "Node.js", "Git", "Python 依赖"):
        assert keyword in text, keyword
    assert "✔" in text and "✘" in text and "⚠" in text
    assert "已就绪；版本 AutoCAD 2024" in text
    assert "人工复核" in text
    assert "1/2 项已就绪" in text
    assert "缺失：PySide6" in text
    # 界面不得出现无意义英文错误标识
    for forbidden in ("NameError", "agt_", "Traceback", "Exception"):
        assert forbidden not in text


def test_setup_probe_lines_validated_cad_no_warning() -> None:
    compat = AutocadCompatibility(
        detected_year=VALIDATED_AUTOCAD_YEAR, path="", com_prog_id="", available=True
    )
    report = EnvironmentReport(
        os_info="", python_version="", python_executable="",
        components=[ComponentStatus(name="AutoCAD", available=True)],
        python_packages={"ezdxf": "0.18"},
        autocad_compatibility=compat,
    )
    text = "\n".join(format_setup_probe_lines(report))
    assert "✔ CAD 版本自检" in text
    assert "人工复核" not in text
    assert "1/1 项已就绪" in text


def _ensure_qapp():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_first_run_dialog_renders_env_probe_lines() -> None:
    """首次启动弹窗真实渲染出外部软件自检清单。"""
    from PySide6.QtWidgets import QTextEdit

    from apps.desktop.views.first_run_dialog import FirstRunDialog

    _ensure_qapp()
    dlg = FirstRunDialog(
        default_root="C:/data",
        env_probe_lines=["外部环境自动检测（本机扫描结果）：", "✔ AutoCAD：已就绪", "✘ Excel：未检测到"],
    )
    views = dlg.findChildren(QTextEdit)
    assert len(views) == 1
    text = views[0].toPlainText()
    assert "外部环境自动检测" in text
    assert "✔ AutoCAD：已就绪" in text
    assert "✘ Excel：未检测到" in text


def test_first_run_dialog_without_lines_has_no_probe_view() -> None:
    """无清单时不展示探测区（向后兼容旧调用）。"""
    from PySide6.QtWidgets import QTextEdit

    from apps.desktop.views.first_run_dialog import FirstRunDialog

    _ensure_qapp()
    dlg = FirstRunDialog(default_root="C:/data", autocad_warning="⚠ 版本不符")
    assert dlg.findChildren(QTextEdit) == []
