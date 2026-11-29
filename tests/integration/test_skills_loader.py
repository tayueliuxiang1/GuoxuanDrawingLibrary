"""五个专业 Skills 加载与脚本可执行性集成测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from core.skills_loader import SkillsLoader

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_all_five_core_skills_discoverable_and_valid() -> None:
    loader = SkillsLoader(REPO_ROOT / "skills")
    issues = loader.validate_core_skills()
    assert issues == {}, f"核心 Skills 校验存在问题: {issues}"

    discovered = loader.discover(include_body=True)
    for required in SkillsLoader.REQUIRED_CORE_SKILLS:
        assert required in discovered
        meta = discovered[required]
        assert meta.is_valid
        assert len(meta.references) >= 1
        assert len(meta.scripts) >= 1
        assert len(meta.body_markdown.strip()) > 50


def test_antigravity_skills_json_points_to_skills() -> None:
    cfg_path = REPO_ROOT / ".agents" / "skills.json"
    assert cfg_path.is_file()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert {"path": "skills"} in data.get("entries", [])


def test_skill_helper_scripts_execute_cleanly(tmp_path: Path) -> None:
    py = sys.executable
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}

    p1 = subprocess.run(
        [py, str(REPO_ROOT / "skills/drawing-library-pipeline/scripts/plan_pipeline.py"), "--goal", "测试"],
        capture_output=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    assert len(json.loads(p1.stdout)["stages"]) == 5

    p2 = subprocess.run(
        [
            py,
            str(REPO_ROOT / "skills/drawing-split/scripts/inspect_split_candidates.py"),
            "--input-json",
            '[{"drawing_no": "gx-001", "text_blob": "正常"}, {"drawing_no": "GX-001", "text_blob": "作废"}]',
        ],
        capture_output=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    out2 = json.loads(p2.stdout)
    assert "GX-001" in out2["duplicate_groups"]
    assert out2["items"][1]["is_void"] is True

    p3 = subprocess.run(
        [
            py,
            str(REPO_ROOT / "skills/library-audit/scripts/cross_check_catalog.py"),
            "--input-json",
            '{"excel_nos": ["GX-01", "GX-02"], "file_entries": [{"filename_no": "GX-01", "content_no": "GX-01", "path": "a.dwg"}]}',
        ],
        capture_output=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    out3 = json.loads(p3.stdout)
    assert out3["summary"]["missing_count"] == 1

    p4 = subprocess.run(
        [
            py,
            str(REPO_ROOT / "skills/excel-file-match/scripts/detect_excel_headers.py"),
            "--rows-json",
            '[["序号", "图号", "图纸名称", "截面图"]]',
        ],
        capture_output=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    out4 = json.loads(p4.stdout)
    assert out4["header_row_index"] == 0
    assert out4["column_mapping"]["drawing_no"] == 1

    p5 = subprocess.run(
        [
            py,
            str(REPO_ROOT / "skills/autocad-automation/scripts/generate_lisp_inspect.py"),
            "--meta",
            str(tmp_path / "meta.txt"),
        ],
        capture_output=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    assert any("_.QUIT _Y" in line for line in json.loads(p5.stdout)["script_lines"])
