"""Excel 表头行与关键字段列识别脚本（纯只读）。"""

from __future__ import annotations

import argparse
import json
from typing import Dict, List

HEADER_ALIASES: Dict[str, List[str]] = {
    "drawing_no": ["图号", "图纸编号", "图样代号", "代号", "DWG NO", "DRAWING NO"],
    "drawing_title": ["图名", "图纸名称", "名称", "TITLE", "DRAWING NAME"],
    "revision": ["版本", "版次", "REV", "REVISION"],
    "section_image": ["截面图", "缩略图", "示意图", "截面", "PREVIEW", "THUMBNAIL"],
}


def map_headers(rows: List[List[str]]) -> Dict[str, object]:
    best_row = -1
    best_map: Dict[str, int] = {}
    for r_idx, row in enumerate(rows[:15]):
        current: Dict[str, int] = {}
        for c_idx, val in enumerate(row):
            cell = (val or "").strip().upper()
            if not cell:
                continue
            for field, aliases in HEADER_ALIASES.items():
                if any(a.upper() == cell or a.upper() in cell for a in aliases):
                    current.setdefault(field, c_idx)
        if len(current) > len(best_map):
            best_map = current
            best_row = r_idx
    return {"header_row_index": best_row, "column_mapping": best_map}


def main() -> int:
    parser = argparse.ArgumentParser(description="从前若干行二维数组中识别图纸目录表头映射")
    parser.add_argument("--rows-json", default="[]")
    args = parser.parse_args()
    rows = json.loads(args.rows_json)
    print(json.dumps(map_headers(rows), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
