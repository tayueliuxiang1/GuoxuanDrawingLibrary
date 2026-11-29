"""确定性图纸拆分候选查重与作废关键词检查辅助脚本。"""

from __future__ import annotations

import argparse
import json
import re
from typing import Any, Dict, List

VOID_KEYWORDS = ("作废", "取消", "作废图", "OBSOLETE", "VOID", "CANCELLED")


def normalize_drawing_no(raw: str) -> str:
    """标准化图号（去除首尾空白与全角连字符，统一大写）。"""
    text = (raw or "").strip().replace("—", "-").replace("－", "-")
    text = re.sub(r"\s+", "", text)
    return text.upper()


def classify_candidates(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    seen: Dict[str, List[int]] = {}
    results: List[Dict[str, Any]] = []
    for idx, item in enumerate(items):
        raw_no = str(item.get("drawing_no", ""))
        norm_no = normalize_drawing_no(raw_no)
        text_blob = str(item.get("text_blob", ""))
        is_void = any(kw in text_blob.upper() or kw in text_blob for kw in VOID_KEYWORDS)
        if norm_no:
            seen.setdefault(norm_no, []).append(idx)
        results.append(
            {
                "index": idx,
                "normalized_drawing_no": norm_no,
                "is_void": is_void,
                "uncertain": not bool(norm_no),
            }
        )
    duplicates = {k: v for k, v in seen.items() if len(v) > 1}
    return {"items": results, "duplicate_groups": duplicates}


def main() -> int:
    parser = argparse.ArgumentParser(description="检查拆分候选图纸的图号重复与作废特征")
    parser.add_argument("--input-json", help="包含待检列表的 JSON 字符串", default="[]")
    args = parser.parse_args()
    items = json.loads(args.input_json)
    print(json.dumps(classify_candidates(items), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
