"""AutoCAD 任意版本探测测试：不写死 2027，装 2025/2024 都能自动找到。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.config import AutoCADConfig
from core.runtime_capabilities import discover_autocad


def _make_install(tmp_path: Path, version: str) -> Path:
    d = tmp_path / "Autodesk" / f"AutoCAD {version}"
    d.mkdir(parents=True, exist_ok=True)
    console = d / "accoreconsole.exe"
    console.write_bytes(b"MZ")
    (d / "acad.exe").write_bytes(b"MZ")
    return console


def test_discovers_installed_2025_even_if_config_points_to_2027(tmp_path, monkeypatch) -> None:
    """装 2025、配置却写死 2027 → 应自动纠正为 2025（核心回归）。"""
    real_2025 = _make_install(tmp_path, "2025")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "nonexistent"))
    monkeypatch.setattr("core.runtime_capabilities._registry_console_candidates", lambda: [])

    config = AutoCADConfig(accoreconsole_path=r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe")
    result = discover_autocad(config)
    assert Path(result.accoreconsole_path).resolve() == real_2025.resolve()
    assert Path(result.acad_exe_path).resolve() == (real_2025.parent / "acad.exe").resolve()


def test_picks_latest_version_when_multiple_installed(tmp_path, monkeypatch) -> None:
    """多版本共存时取最新版本。"""
    _make_install(tmp_path, "2022")
    real_2024 = _make_install(tmp_path, "2024")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "nonexistent"))
    monkeypatch.setattr("core.runtime_capabilities._registry_console_candidates", lambda: [])

    result = discover_autocad(AutoCADConfig())
    assert Path(result.accoreconsole_path).resolve() == real_2024.resolve()


def test_nonstandard_install_via_registry(tmp_path, monkeypatch) -> None:
    """非标准路径安装：注册表 LocalServer32 反推的 accoreconsole 也能被找到。"""
    d = tmp_path / "CustomCAD" / "AutoCAD 2023"
    d.mkdir(parents=True)
    console = d / "accoreconsole.exe"
    console.write_bytes(b"MZ")
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "nonexistent"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "nonexistent"))
    monkeypatch.setattr(
        "core.runtime_capabilities._registry_console_candidates",
        lambda: [console],
    )

    result = discover_autocad(AutoCADConfig())
    assert Path(result.accoreconsole_path).resolve() == console.resolve()


def test_keeps_config_when_nothing_detected(tmp_path, monkeypatch) -> None:
    """本机未装任何 CAD 时保留配置原值，不凭空改路径。"""
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "nonexistent"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "nonexistent"))
    monkeypatch.setattr("core.runtime_capabilities._registry_console_candidates", lambda: [])
    original = AutoCADConfig(accoreconsole_path=r"D:\Custom\accoreconsole.exe")
    result = discover_autocad(original)
    assert result.accoreconsole_path == original.accoreconsole_path
