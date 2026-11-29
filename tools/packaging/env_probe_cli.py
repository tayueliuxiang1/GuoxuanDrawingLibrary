"""安装时环境探测命令行工具（供 Inno Setup 安装向导调用）。

输出两样东西：
1. 标准输出：供安装向导读取的探测结果（每行一条），首行固定为 "PROBE_OK"。
2. 可选 --out <path>：把结果写成 UTF-8 文本，供向导用 LoadStringsFromFile 展示。

本工具只读，不启动 CAD、不写注册表、不修改任何配置。失败时首行输出 "PROBE_FAIL"
并附带简短中文原因，绝不输出 Traceback / 英文异常标识符到界面。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 作为独立脚本运行时，把项目根加入 sys.path（打包后由 PyInstaller 处理，此分支无效）
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def build_lines() -> list[str]:
    from core.config import ConfigManager
    from modules.env_probe import collect_environment_report, format_setup_probe_lines

    report = collect_environment_report(ConfigManager().settings)
    return format_setup_probe_lines(report)


def main() -> int:
    parser = argparse.ArgumentParser(description="环境探测（安装向导用）")
    parser.add_argument("--out", default="", help="结果输出文件路径（可选）")
    args, _ = parser.parse_known_args()

    try:
        lines = build_lines()
    except Exception:
        # 界面不出现英文错误；探测失败不阻断安装
        safe = ["PROBE_FAIL", "环境探测未能完成，可安装完成后在设置页重新探测。"]
        print("\n".join(safe))
        return 0

    output = ["PROBE_OK"] + lines
    text = "\n".join(output)
    # 文件写入是主通道（安装向导读它），必须先做；stdout 仅调试用
    if args.out:
        try:
            # 关键：Inno Setup 6 的 TStringList.LoadFromFile 对无 BOM 文件按系统
            # ANSI(GBK) 解码，会把 UTF-8 中文显示成"澶栭儴"乱码。写入时带 UTF-8 BOM，
            # Inno 检测到 BOM 后按 UTF-8 解码，安装自检页中文即正常（已实测验证）。
            Path(args.out).write_text(text, encoding="utf-8-sig")
        except Exception:
            pass
    try:
        print(text)
    except UnicodeEncodeError:
        # 冻结程序 stdout 为 GBK，✔/✘ 无法编码，静默跳过
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
