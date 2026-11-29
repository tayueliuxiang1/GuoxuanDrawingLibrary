"""Skills 扫描、解析与校验加载器。

同时服务于：
1. Antigravity 标准 Skill 规范校验（SKILL.md frontmatter + references/ + scripts/）
2. Python 核心流水线按需读取专业规则与调用确定性脚本
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml


@dataclass
class SkillMetadata:
    name: str
    description: str
    skill_dir: Path
    skill_md_path: Path
    references: List[Path] = field(default_factory=list)
    scripts: List[Path] = field(default_factory=list)
    body_markdown: str = ""
    validation_errors: List[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return len(self.validation_errors) == 0


def parse_frontmatter(markdown_text: str) -> tuple[Dict[str, str], str]:
    """解析 SKILL.md 顶部 YAML Frontmatter 与正文。"""
    lines = markdown_text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}, markdown_text

    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, markdown_text

    fm_text = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    parsed = yaml.safe_load(fm_text) or {}
    if not isinstance(parsed, dict):
        return {}, body
    return {str(k): str(v) for k, v in parsed.items()}, body


class SkillsLoader:
    """项目专业 Skills 发现、校验与加载管理。"""

    REQUIRED_CORE_SKILLS = [
        "drawing-library-pipeline",
        "drawing-split",
        "library-audit",
        "excel-file-match",
        "autocad-automation",
    ]

    def __init__(self, skills_root: str | Path) -> None:
        self.skills_root = Path(skills_root)

    def discover(self, include_body: bool = False) -> Dict[str, SkillMetadata]:
        """扫描 skills/ 目录下所有独立 Skill 并验证目录完整度。"""
        discovered: Dict[str, SkillMetadata] = {}
        if not self.skills_root.is_dir():
            return discovered

        for entry in sorted(p for p in self.skills_root.iterdir() if p.is_dir()):
            skill_md = entry / "SKILL.md"
            errors: List[str] = []
            name = entry.name
            description = ""
            body = ""

            if not skill_md.is_file():
                errors.append("缺少 SKILL.md")
            else:
                raw = skill_md.read_text(encoding="utf-8")
                fm, body_text = parse_frontmatter(raw)
                name = fm.get("name", "").strip()
                description = fm.get("description", "").strip()
                if not name:
                    errors.append("SKILL.md frontmatter 缺少 name")
                elif name != entry.name:
                    errors.append(f"frontmatter name ({name}) 与目录名 ({entry.name}) 不一致")
                if not description:
                    errors.append("SKILL.md frontmatter 缺少 description")
                if include_body:
                    body = body_text

            ref_dir = entry / "references"
            scr_dir = entry / "scripts"
            refs = sorted(p for p in ref_dir.rglob("*") if p.is_file()) if ref_dir.is_dir() else []
            scrs = sorted(p for p in scr_dir.rglob("*") if p.is_file()) if scr_dir.is_dir() else []

            if not ref_dir.is_dir() or not refs:
                errors.append("缺少 references/ 目录或参考文档")
            if not scr_dir.is_dir() or not scrs:
                errors.append("缺少 scripts/ 目录或可执行脚本")

            discovered[entry.name] = SkillMetadata(
                name=name or entry.name,
                description=description,
                skill_dir=entry,
                skill_md_path=skill_md,
                references=refs,
                scripts=scrs,
                body_markdown=body,
                validation_errors=errors,
            )
        return discovered

    def load_skill(self, skill_name: str) -> Optional[SkillMetadata]:
        """按需完整加载单个 Skill 的正文与文件索引。"""
        all_skills = self.discover(include_body=False)
        meta = all_skills.get(skill_name)
        if not meta:
            return None
        if meta.skill_md_path.is_file():
            _, body = parse_frontmatter(meta.skill_md_path.read_text(encoding="utf-8"))
            meta.body_markdown = body
        return meta

    def validate_core_skills(self) -> Dict[str, List[str]]:
        """校验五个项目必需专业 Skills 是否全部存在且符合规范。"""
        found = self.discover(include_body=False)
        issues: Dict[str, List[str]] = {}
        for req in self.REQUIRED_CORE_SKILLS:
            if req not in found:
                issues[req] = ["核心 Skill 目录不存在"]
            elif not found[req].is_valid:
                issues[req] = list(found[req].validation_errors)
        return issues
