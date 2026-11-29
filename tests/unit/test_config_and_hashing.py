"""配置读取、持久化与 SHA-256 哈希工具单元测试。"""

from __future__ import annotations

from pathlib import Path

from core.config import ConfigManager
from core.hashing import hash_directory, sha256_file, sha256_text


def test_config_load_and_local_override(isolated_workspace: Path) -> None:
    cfg = ConfigManager(project_root=isolated_workspace)
    assert cfg.settings.app.name == "国轩图库管理系统"
    assert cfg.settings.app.theme == "light"
    assert cfg.settings.ai.monthly_budget_usd == 10.0

    cfg.settings.app.data_root = str(isolated_workspace / "custom_data")
    cfg.settings.app.first_run_completed = True
    cfg.save_local()

    reloaded = ConfigManager(project_root=isolated_workspace)
    assert reloaded.settings.app.first_run_completed is True
    assert reloaded.settings.app.data_root == str(isolated_workspace / "custom_data")


def test_sha256_file_and_directory_manifest(tmp_path: Path) -> None:
    sub = tmp_path / "sample_dir"
    sub.mkdir()
    f1 = sub / "a.txt"
    f2 = sub / "b.bin"
    f1.write_text("GX-001", encoding="utf-8")
    f2.write_bytes(b"\x00\x01\x02")

    assert sha256_file(f1) == sha256_text("GX-001")
    manifest = hash_directory(sub)
    assert list(manifest.keys()) == ["a.txt", "b.bin"]
    assert len(manifest["b.bin"]) == 64
