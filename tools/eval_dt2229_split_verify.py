"""DT2229型材断面图纸.dwg 拆分修复后的真实环境只读验证脚本。

严格约束：
- 不连接/不修改数据库（纯沙箱独立运行）；
- 验证产物输出到 sandbox/eval_dt2229_staging；
- 采集并汇报拆分单元数、integrity_ok 状态、DWG 文件存在与魔数、PNG 缩略图存在与尺寸。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.config import ConfigManager
from modules.autocad_bridge import is_valid_dwg_header
from modules.dwg_splitter import DwgSplitter


def main() -> None:
    src_file = Path(r"C:\Users\Administrator\Desktop\2025年以前库\DT2229型材断面图纸.dwg")
    staging_dir = REPO_ROOT / "sandbox" / "eval_dt2229_staging"
    if staging_dir.exists():
        shutil.rmtree(staging_dir, ignore_errors=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    print(f"=== 验证开始 ===")
    print(f"源文件: {src_file} (存在: {src_file.is_file()}, 大小: {src_file.stat().st_size if src_file.is_file() else 0} 字节)")
    print(f"临时暂存目录: {staging_dir}")

    config = ConfigManager().settings.autocad
    splitter = DwgSplitter(config)

    units, filtered = splitter.split_file(src_file, staging_dir)

    print(f"\n--- 拆分结果摘要 ---")
    print(f"产出单元数: {len(units)}")
    print(f"过滤丢弃项数: {len(filtered)}")

    for idx, u in enumerate(units, start=1):
        print(f"\n[单元 {idx}]")
        print(f"  unit_id: {u.unit_id}")
        print(f"  split_location: {u.split_location}")
        print(f"  confirmed_drawing_no: {u.confirmed_drawing_no}")
        print(f"  drawing_title: {u.drawing_title}")
        print(f"  is_frameless: {u.is_frameless}")
        print(f"  review_status: {u.review_status}")
        print(f"  integrity_ok: {u.integrity_ok}")
        print(f"  error_message: {u.error_message}")
        print(f"  anomaly_flags: {u.anomaly_flags}")

        # 检查 DWG
        dwg_p = Path(u.output_file_path) if u.output_file_path else None
        if dwg_p and dwg_p.is_file():
            ok_hdr, hdr_ver = is_valid_dwg_header(dwg_p)
            print(f"  DWG 产物: {dwg_p.name} | 存在: True | 大小: {dwg_p.stat().st_size} 字节 | 校验: {ok_hdr} ({hdr_ver})")
        else:
            print(f"  DWG 产物: 不存在 (路径: {u.output_file_path})")

        # 检查 PNG
        png_p = Path(u.thumbnail_path) if u.thumbnail_path else None
        if png_p and png_p.is_file():
            with Image.open(png_p) as im:
                w, h = im.size
            print(f"  PNG 预览: {png_p.name} | 存在: True | 大小: {png_p.stat().st_size} 字节 | 尺寸: {w}x{h}")
        else:
            print(f"  PNG 预览: 不存在 (路径: {u.thumbnail_path})")

    if filtered:
        print(f"\n--- 过滤记录 ---")
        for f in filtered:
            print(f"  {f}")

    print("\n=== 验证完成 ===")


if __name__ == "__main__":
    main()
