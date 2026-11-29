"""PyInstaller 打包入口：冻结环境下启动桌面端。

职责：
1. 只做最小启动转发，业务逻辑全部在 apps.desktop.main。
2. 冻结环境下把只读资源根目录（_MEIPASS）注入环境变量，
   供 core.config 的 frozen 分支定位 config/database 资源。
3. 支持 --skip-wizard --smoke-ms 等原有命令行参数（原样透传）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 源码直接运行时保证项目根在 sys.path；打包后由 PyInstaller 接管，此分支不生效
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if not getattr(sys, "frozen", False) and str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def _run_env_probe(out_path: str) -> int:
    """安装向导探测模式：复用 env_probe 输出中文清单，不启动 GUI。"""
    try:
        from core.config import ConfigManager
        from modules.env_probe import collect_environment_report, format_setup_probe_lines

        report = collect_environment_report(ConfigManager().settings)
        lines = ["PROBE_OK"] + format_setup_probe_lines(report)
    except Exception:
        # 界面绝不出现英文错误串；探测失败不阻断安装
        lines = ["PROBE_FAIL", "环境探测未能完成，安装完成后可在设置页重新探测。"]
    text = "\n".join(lines)
    # 冻结程序 stdout 为 GBK，✔/✘ 无法编码；stdout 仅调试用，失败静默跳过
    try:
        print(text)
    except UnicodeEncodeError:
        pass
    if out_path:
        try:
            Path(out_path).write_text(text, encoding="utf-8")
        except Exception:
            pass
    return 0


def main() -> int:
    # PyInstaller onedir 把只读资源放在 _MEIPASS；core.config.get_project_root()
    # 在 frozen 下返回 __file__.parent.parent，即 _MEIPASS，资源目录需与之对齐。
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            os.environ.setdefault("GDL_BUNDLE_ROOT", meipass)

    # 安装向导专用：--env-probe-out=<路径>，只探测不启动 GUI
    probe_out = ""
    for arg in sys.argv[1:]:
        if arg.startswith("--env-probe-out="):
            probe_out = arg.split("=", 1)[1]
            break
        if arg == "--env-probe":
            probe_out = "--stdout--"
    if probe_out:
        return _run_env_probe("" if probe_out == "--stdout--" else probe_out)

    from apps.desktop.main import main as desktop_main

    return desktop_main()


if __name__ == "__main__":
    raise SystemExit(main())
