"""环境自检与离线诊断包导出单元测试 (test_diagnostics_and_env_check.py)

覆盖用例：
1. env_check:
   - 真实环境自检数据结构完整性
   - 磁盘空间不足阈值 (500MB -> FAIL, 2GB -> WARN, 10GB -> PASS)
   - AutoCAD / AcCoreConsole 缺失报 FAIL 及综合状态判定
   - Python 版本及依赖缺失判定
   - CLI 命令行 --json 输出解析
2. bundle_exporter:
   - 完整打包流程与 zip 生成
   - 数据库只读健康指标与表行数检查
   - 近期日志与超过指定天数的旧日志过滤
   - 关键安全脱敏红线：严禁打包 .dwg, .dxf, .pdf, .xls, .xlsx, .db 原文件
   - 超大日志 (>5MB) 截断保护
"""

from collections import namedtuple
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
import pytest

from tools import env_check
from tools.diagnostics.bundle_exporter import (
    FORBIDDEN_EXTENSIONS,
    export_diagnostic_bundle,
    is_forbidden_file,
)

Usage = namedtuple("Usage", ["total", "used", "free"])


class TestEnvCheck:
    """环境自检脚本测试"""

    def test_env_check_structure_real_environment(self):
        """测试真实环境下自检返回字典的合法性"""
        res = env_check.run_env_check()
        assert "overall_status" in res
        assert res["overall_status"] in {"PASS", "WARN", "FAIL"}
        assert "checks" in res
        assert "timestamp" in res
        assert "data_dir" in res

        expected_checks = {
            "python_and_dependencies",
            "autocad_environment",
            "excel_environment",
            "encoding_and_path",
            "sqlite_capability",
        }
        assert expected_checks.issubset(res["checks"].keys())

        for name, item in res["checks"].items():
            assert item["status"] in {"PASS", "WARN", "FAIL"}
            assert "detail" in item
            assert "fix_hint" in item

    def test_disk_space_thresholds(self, monkeypatch, tmp_path):
        """测试磁盘空间告警阈值分支 (<1GB FAIL, <5GB WARN, >=5GB PASS)"""
        # 1. 模拟剩余 500MB (<1GB) -> FAIL
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda p: Usage(total=100 * 1024**3, used=99.5 * 1024**3, free=500 * 1024**2),
        )
        res_fail = env_check.check_encoding_and_path(data_dir=tmp_path)
        assert res_fail["status"] == "FAIL"
        assert "< 1.0 GB" in res_fail["detail"]

        # 2. 模拟剩余 2.5GB (<5GB) -> WARN
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda p: Usage(total=100 * 1024**3, used=97.5 * 1024**3, free=int(2.5 * 1024**3)),
        )
        res_warn = env_check.check_encoding_and_path(data_dir=tmp_path)
        assert res_warn["status"] == "WARN"
        assert "< 5.0 GB" in res_warn["detail"]

        # 3. 模拟剩余 10GB (>=5GB) -> PASS
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda p: Usage(total=100 * 1024**3, used=90 * 1024**3, free=10 * 1024**3),
        )
        res_pass = env_check.check_encoding_and_path(data_dir=tmp_path)
        assert res_pass["status"] == "PASS"

    def test_autocad_missing_fail(self, monkeypatch):
        """测试当未找到 AcCoreConsole 且无 COM 时报 FAIL"""
        monkeypatch.setattr(env_check, "_find_accoreconsole", lambda: None)
        monkeypatch.setattr(env_check, "_check_autocad_com_registered", lambda: False)

        res = env_check.check_autocad_environment()
        assert res["status"] == "FAIL"
        assert "未检测到 AutoCAD" in res["detail"]
        assert res["accoreconsole_path"] is None
        assert res["fix_hint"] != ""

        # 验证综合判定会联动为 FAIL
        overall = env_check.run_env_check()
        assert overall["overall_status"] == "FAIL"

    def test_python_version_too_low(self, monkeypatch):
        """测试 Python 版本低于 3.10 触发 FAIL"""
        monkeypatch.setattr(sys, "version_info", (3, 8, 10))
        res = env_check.check_python_and_dependencies()
        assert res["status"] == "FAIL"
        assert "Python 版本过低" in res["detail"]

    def test_cli_json_output(self):
        """测试命令行 tools/env_check.py --json 能正常输出合规 JSON"""
        cli_script = Path(env_check.__file__).resolve()
        proc = subprocess.run(
            [sys.executable, str(cli_script), "--json"],
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            check=False,
        )
        # 即使 overall_status 为 FAIL，输出也必须是合法 JSON
        data = json.loads(proc.stdout)
        assert "overall_status" in data
        assert "checks" in data
        assert len(data["checks"]) == 5


class TestDiagnosticBundleExporter:
    """离线诊断包导出测试"""

    def test_forbidden_extension_detection(self):
        """测试机密数据扩展名红线判定"""
        assert is_forbidden_file("drawing.dwg") is True
        assert is_forbidden_file("drawing.DXF") is True
        assert is_forbidden_file("release.pdf") is True
        assert is_forbidden_file("ledger.xlsx") is True
        assert is_forbidden_file("ledger.xls") is True
        assert is_forbidden_file("guoxuan.db") is True
        assert is_forbidden_file("guoxuan.db-wal") is True
        assert is_forbidden_file("app.log") is False
        assert is_forbidden_file("notes.txt") is False

    def test_bundle_exporter_full_flow_and_security_redline(self, tmp_path):
        """测试诊断包完整打包流程：包含健康报告，过滤旧日志，严密阻绝机密文件"""
        project_dir = tmp_path / "project"
        log_dir = project_dir / "logs"
        log_dir.mkdir(parents=True)
        out_dir = tmp_path / "diagnostics_out"

        now = time.time()

        # 1. 创建近期日志 (1 天前)
        recent_log = log_dir / "recent.log"
        recent_log.write_text("Recent log message line 1\nRecent log line 2", encoding="utf-8")
        os.utime(recent_log, (now - 86400, now - 86400))

        # 2. 创建过期日志 (10 天前)
        old_log = log_dir / "old_expired.log"
        old_log.write_text("Old log message that should be skipped", encoding="utf-8")
        os.utime(old_log, (now - 10 * 86400, now - 10 * 86400))

        # 3. 混入机密图纸/Excel/数据库（模拟误存或恶意注入，必须被安全红线拦截）
        confidential_dwg = log_dir / "secret_part.dwg"
        confidential_dwg.write_bytes(b"DWG_BINARY_CONTENT")

        confidential_pdf = log_dir / "secret_drawing.pdf"
        confidential_pdf.write_bytes(b"PDF_BINARY_CONTENT")

        confidential_xlsx = log_dir / "financial_ledger.xlsx"
        confidential_xlsx.write_bytes(b"XLSX_BINARY_CONTENT")

        confidential_db = log_dir / "embedded.db"
        confidential_db.write_bytes(b"SQLITE_DB_CONTENT")

        # 4. 创建测试 SQLite 数据库并写入真实数据
        db_file = project_dir / "test.db"
        conn = sqlite3.connect(str(db_file))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE parts (id INT, code TEXT);")
        conn.execute("INSERT INTO parts VALUES (1, 'GX-001'), (2, 'GX-002');")
        conn.commit()
        conn.close()

        # 5. 执行导出
        zip_path = export_diagnostic_bundle(
            output_dir=out_dir,
            project_root=project_dir,
            db_path=db_file,
            log_dir=log_dir,
            days=3,
        )

        assert zip_path.is_file()
        assert zip_path.suffix == ".zip"

        # 6. 解压核查 zip 包内容
        with zipfile.ZipFile(zip_path, "r") as zf:
            namelist = zf.namelist()

            # (A) 必须包含环境快照与只读数据库健康报告
            assert "env_report.json" in namelist
            assert "db_health.json" in namelist
            assert "manifest.json" in namelist

            # (B) 验证数据库健康快照数据
            db_health_data = json.loads(zf.read("db_health.json"))
            assert db_health_data["status"] == "ok"
            assert db_health_data["table_counts"]["parts"] == 2
            assert "quick_check" in db_health_data

            # (C) 验证近期日志包含，过期日志已排除
            assert "logs/recent.log" in namelist
            assert "logs/old_expired.log" not in namelist

            # (D) 【安全红线绝对门禁】验证绝密文件绝对未被打包
            assert "secret_part.dwg" not in namelist
            assert "logs/secret_part.dwg" not in namelist
            assert "secret_drawing.pdf" not in namelist
            assert "logs/secret_drawing.pdf" not in namelist
            assert "financial_ledger.xlsx" not in namelist
            assert "logs/financial_ledger.xlsx" not in namelist
            assert "embedded.db" not in namelist
            assert "logs/embedded.db" not in namelist

            # 遍历所有 entry，确保没有任意一项触碰违规扩展名
            for entry in namelist:
                for bad_ext in FORBIDDEN_EXTENSIONS:
                    assert not entry.lower().endswith(bad_ext), f"机密文件泄露违规: {entry}"

    def test_log_truncation_large_file(self, tmp_path):
        """测试单日志超过 5MB 时截取末尾 5MB"""
        project_dir = tmp_path / "project2"
        log_dir = project_dir / "logs"
        log_dir.mkdir(parents=True)
        out_dir = tmp_path / "diag_out2"

        # 构造 6MB 的日志文件
        huge_log = log_dir / "app_huge.log"
        target_size = 6 * 1024 * 1024  # 6MB
        chunk = b"X" * 1024 * 1024  # 1MB
        with open(huge_log, "wb") as f:
            for _ in range(6):
                f.write(chunk)
            f.write(b"\nFINAL_IMPORTANT_LOG_LINE\n")

        zip_path = export_diagnostic_bundle(
            output_dir=out_dir,
            project_root=project_dir,
            db_path=None,
            log_dir=log_dir,
            days=3,
        )

        with zipfile.ZipFile(zip_path, "r") as zf:
            assert "logs/app_huge.log" in zf.namelist()
            content = zf.read("logs/app_huge.log")
            # 验证截断后大小在 5MB 左右并带有提示标记
            assert b"[TRUNCATED: Only latest 5MB retained" in content
            assert b"FINAL_IMPORTANT_LOG_LINE" in content
            assert len(content) < target_size
