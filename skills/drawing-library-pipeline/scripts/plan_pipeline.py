"""确定性流水线阶段计划生成工具。"""

from __future__ import annotations

import argparse
import json
from typing import Any, Dict, List


STAGES: List[Dict[str, Any]] = [
    {"id": "S0", "name": "前置检查与原始资料哈希锁定", "depends_on": [], "skills": []},
    {
        "id": "S1",
        "name": "多来源图纸转换与智能拆分",
        "depends_on": ["S0"],
        "skills": ["autocad-automation", "drawing-split"],
    },
    {"id": "S2", "name": "图库完整性与目录交叉核对", "depends_on": ["S1"], "skills": ["library-audit"]},
    {"id": "S3", "name": "人工审核与疑义图号确认", "depends_on": ["S2"], "skills": []},
    {
        "id": "S4",
        "name": "Excel 匹配写回与二次复核",
        "depends_on": ["S3"],
        "skills": ["excel-file-match", "library-audit"],
    },
]


def build_pipeline_plan(task_goal: str, library_code: str = "default") -> Dict[str, Any]:
    return {
        "task_goal": task_goal,
        "library_code": library_code,
        "stages": STAGES,
        "require_human_gate": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="生成国轩图库标准流水线阶段计划")
    parser.add_argument("--goal", default="图库导入与核对", help="任务目标描述")
    parser.add_argument("--library", default="default", help="目标图库编码")
    args = parser.parse_args()
    print(json.dumps(build_pipeline_plan(args.goal, args.library), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
