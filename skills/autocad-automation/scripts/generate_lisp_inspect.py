"""生成安全、无界面运行的 AutoCAD 2027 探测与 DXF 导出脚本 (.scr)。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import List


def build_inspect_script(out_meta_path: str, out_dxf_path: str = "") -> List[str]:
    meta_norm = Path(out_meta_path).as_posix()
    lines = [
        '(defun gdl_get_layouts (/ d res) (setq d (dictsearch (namedobjdict) "ACAD_LAYOUT")) (foreach x d (if (= (car x) 3) (setq res (append res (list (cdr x)))))) res)',
        f'(setq gdl_f (open "{meta_norm}" "w"))',
        '(write-line (strcat "ACADVER=" (getvar "ACADVER")) gdl_f)',
        '(write-line (strcat "DWGCODEPAGE=" (getvar "DWGCODEPAGE")) gdl_f)',
        '(setq gdl_lays (gdl_get_layouts))',
        '(write-line (strcat "LAYOUT_COUNT=" (itoa (length gdl_lays))) gdl_f)',
        '(foreach lay gdl_lays (write-line (strcat "LAYOUT=" lay) gdl_f))',
        '(close gdl_f)',
    ]
    if out_dxf_path:
        dxf_norm = Path(out_dxf_path).as_posix()
        lines.append(f'_.DXFOUT "{dxf_norm}" 16')
    lines.append("_.QUIT _Y")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 AutoCAD AcCoreConsole 探测脚本")
    parser.add_argument("--meta", required=True, help="输出元数据路径")
    parser.add_argument("--dxf", default="", help="可选 DXF 导出路径")
    args = parser.parse_args()
    script_lines = build_inspect_script(args.meta, args.dxf)
    print(json.dumps({"script_lines": script_lines}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
