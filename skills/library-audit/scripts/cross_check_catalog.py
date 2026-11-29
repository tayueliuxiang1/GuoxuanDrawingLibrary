"""图库目录与文件清单确定性交叉核对脚本。"""

from __future__ import annotations

import argparse
import json
from typing import Any, Dict, List


def cross_check(excel_nos: List[str], file_entries: List[Dict[str, str]]) -> Dict[str, Any]:
    excel_set = {x.strip().upper() for x in excel_nos if x.strip()}
    file_map: Dict[str, List[Dict[str, str]]] = {}
    mismatches: List[Dict[str, str]] = []

    for entry in file_entries:
        fname_no = entry.get("filename_no", "").strip().upper()
        content_no = entry.get("content_no", "").strip().upper()
        if fname_no and content_no and fname_no != content_no:
            mismatches.append(
                {
                    "path": entry.get("path", ""),
                    "filename_no": fname_no,
                    "content_no": content_no,
                }
            )
        key = content_no or fname_no
        if key:
            file_map.setdefault(key, []).append(entry)

    file_set = set(file_map.keys())
    matched = sorted(excel_set & file_set)
    missing_files = sorted(excel_set - file_set)
    orphan_files = sorted(file_set - excel_set)
    duplicates = {k: v for k, v in file_map.items() if len(v) > 1}

    return {
        "summary": {
            "matched_count": len(matched),
            "missing_count": len(missing_files),
            "orphan_count": len(orphan_files),
            "duplicate_count": len(duplicates),
            "mismatch_count": len(mismatches),
        },
        "matched": matched,
        "missing_files": missing_files,
        "orphan_files": orphan_files,
        "duplicates": duplicates,
        "mismatches": mismatches,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="执行图库 Excel 与文件清单交叉核对")
    parser.add_argument("--input-json", default='{"excel_nos": [], "file_entries": []}')
    args = parser.parse_args()
    payload = json.loads(args.input_json)
    res = cross_check(payload.get("excel_nos", []), payload.get("file_entries", []))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
