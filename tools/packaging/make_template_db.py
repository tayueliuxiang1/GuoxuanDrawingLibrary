"""生成首次安装用的合规空库模板。

背景：PRODUCTION 模式按治理设计严格只读，要求正式库必须已存在；
全新部署时 ProgramData 下无库会直接抛错。本脚本用受控的
DatabaseManager.initialize() 生成一个完全符合 schema_manifest 的空库，
随安装包分发，安装时仅在目标库不存在时复制过去（绝不覆盖使用者数据）。

用法：
    .venv/Scripts/python.exe tools/packaging/make_template_db.py [--out <路径>]

默认输出：tools/packaging/template/guoxuan_library.db
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 源码直接运行时保证项目根在 sys.path
_ROOT = Path(__file__).resolve().parent.parent.parent
if not getattr(sys, "frozen", False) and str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

DEFAULT_OUT = Path(__file__).resolve().parent / "template" / "guoxuan_library.db"


def build_template_db(out_path: str | Path | None = None) -> Path:
    """生成并通过 PRODUCTION 全量校验的空库模板，返回其路径。"""
    from core.database import DatabaseManager

    out = Path(out_path).resolve() if out_path else DEFAULT_OUT.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()

    schema = _ROOT / "database" / "schema.sql"
    manifest = _ROOT / "database" / "schema_manifest.json"

    # 生成：与隔离模式同一条受控初始化链路
    maker = DatabaseManager(
        out,
        schema_path=schema,
        schema_manifest_path=manifest,
        allow_auto_schema_init=True,
    )
    maker.initialize(production=False)

    # 自检：用 PRODUCTION 严格口径核验（表/列/索引/user_version 全匹配）
    checker = DatabaseManager(
        out,
        schema_path=schema,
        schema_manifest_path=manifest,
        allow_auto_schema_init=False,
    )
    checker.check_production_schema()
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="生成首次安装用的合规空库模板")
    parser.add_argument("--out", default=None, help="输出路径（默认 tools/packaging/template/guoxuan_library.db）")
    args = parser.parse_args()
    out = build_template_db(args.out)
    print(f"空库模板已生成并通过 PRODUCTION 校验: {out} ({out.stat().st_size} 字节)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
