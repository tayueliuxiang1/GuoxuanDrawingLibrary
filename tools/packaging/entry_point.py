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
            # 带 UTF-8 BOM：Inno Setup 安装向导按 ANSI 读取无 BOM 文件会乱码，
            # 检测到 BOM 后才按 UTF-8 解码（已用最小 Inno 脚本实测）。
            Path(out_path).write_text(text, encoding="utf-8-sig")
        except Exception:
            pass
    return 0


def _run_self_check(argv: list[str]) -> int:
    """安装版自检：在冻结进程内跑 tools.functional_check 的全部链路。

    冻结的 GUI 程序没有控制台（stdout 为 None），所以把输出统一写进日志文件，
    默认落在 ProgramData\\GuoxuanDrawingLibrary\\logs，可用 --self-check-out= 覆盖。
    这样任何一台装机现场都能对“安装后的 exe 自己”跑真实 Excel 写回、替换归档、
    拆分识别与页面构造，不依赖源码 venv，也不需要在桌面上点鼠标。
    """
    import traceback
    from datetime import datetime

    out_path, rest = "", []
    for arg in argv:
        if arg.startswith("--self-check-out="):
            out_path = arg.split("=", 1)[1]
        elif arg == "--self-check":
            continue
        else:
            rest.append(arg)

    if not out_path:
        log_dir = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "GuoxuanDrawingLibrary" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(log_dir / f"self_check_{datetime.now():%Y%m%d_%H%M%S}.log")

    stream = open(out_path, "w", encoding="utf-8", buffering=1)
    # 自检要构造真实窗口，但不应弹到使用者桌面上；强制离屏渲染。
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    saved_stdout, saved_stderr, saved_argv = sys.stdout, sys.stderr, sys.argv
    sys.stdout = sys.stderr = stream
    try:
        from tools.functional_check import main as functional_main

        sys.argv = [saved_argv[0], *rest]
        try:
            code = functional_main()
        finally:
            sys.argv = saved_argv
        print(f"SELF_CHECK_LOG={out_path}")
        print(f"SELF_CHECK_EXIT={code}")
        return code
    except Exception:
        traceback.print_exc()
        print(f"SELF_CHECK_LOG={out_path}")
        print("SELF_CHECK_EXIT=1")
        return 1
    finally:
        try:
            stream.close()
        except Exception:
            pass
        sys.stdout, sys.stderr = saved_stdout, saved_stderr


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

    # 安装版自检：--self-check [--with-dwg] [--keep] [--dir=…] [--self-check-out=…]
    if any(arg == "--self-check" for arg in sys.argv[1:]):
        return _run_self_check(sys.argv[1:])

    try:
        from apps.desktop.main import main as desktop_main

        return desktop_main()
    except Exception as exc:
        # 界面绝不出现英文 Traceback：统一中文提示，细节落日志供排查。
        return _show_startup_error(exc)


def _show_startup_error(exc: BaseException) -> int:
    """启动失败时弹中文提示框，不向使用者暴露英文异常串。"""
    import traceback

    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        log_dir = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "GuoxuanDrawingLibrary" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "startup_error.log").write_text(detail, encoding="utf-8")
    except Exception:
        pass

    message = (
        "程序启动失败。\n\n"
        "常见原因：\n"
        "1. 正式图库尚未初始化，或安装目录数据不完整；\n"
        "2. 本机缺少必要的运行环境。\n\n"
        "如果已有业务数据，请先核对图库位置与备份。请把以下目录中的 startup_error.log "
        "提供给管理员：\n"
        f"{os.environ.get('PROGRAMDATA', 'C:/ProgramData')}\\GuoxuanDrawingLibrary\\logs"
    )
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance() or QApplication([])
        QMessageBox.critical(None, "启动失败", message)
    except Exception:
        # 连 Qt 都起不来时，退回纯文本（仍为中文，无英文异常串）
        try:
            print(message)
        except Exception:
            pass
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
