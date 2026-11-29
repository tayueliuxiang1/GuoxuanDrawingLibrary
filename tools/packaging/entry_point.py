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

    # 首次部署自愈：安装向导的复制若因权限/时机未生效，这里在启动前补齐，
    # 确保 PRODUCTION 严格只读模式能找到正式库。已存在的任何文件一律不动。
    _ensure_first_deploy()

    from apps.desktop.main import main as desktop_main

    try:
        return desktop_main()
    except Exception as exc:
        # 界面绝不出现英文 Traceback：统一中文提示，细节落日志供排查。
        return _show_startup_error(exc)


def _ensure_first_deploy() -> None:
    """冻结环境下首次启动自检：缺正式库时从包内模板补齐（绝不覆盖已有数据）。

    关键：PRODUCTION 模式下 get_project_root() 在 frozen 时返回 _internal，
    程序实际读取的正式库是 <bundle>/database/guoxuan_library.db。
    因此空库随包直接放入 database/（见 spec 的 datas），这里是二次兜底。
    """
    if not getattr(sys, "frozen", False):
        return
    try:
        import shutil

        # 包内 _MEIPASS（PyInstaller onedir 的 _internal 目录）
        bundle = Path(getattr(sys, "_MEIPASS", "") or "")
        if not bundle.is_dir():
            bundle = Path(sys.executable).resolve().parent / "_internal"

        # 主目标：程序真实读取的库位置 = <bundle>/database/guoxuan_library.db
        main_db = bundle / "database" / "guoxuan_library.db"
        # 模板来源：随包的 template_db（若 spec 已直接放入 database 则 template 仅作备份）
        template_db = bundle / "template_db" / "guoxuan_library.db"
        if not template_db.is_file():
            template_db = main_db

        if not main_db.is_file() and template_db.is_file() and template_db != main_db:
            main_db.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(template_db, main_db)

        # 次要：ProgramData 下的库/配置（安装向导写入；程序默认不使用，保留兼容）
        data_root = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "GuoxuanDrawingLibrary"
        pd_db = data_root / "database" / "guoxuan_library.db"
        if not pd_db.is_file() and template_db.is_file():
            pd_db.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(template_db, pd_db)
        target_cfg = data_root / "Config" / "local_settings.yaml"
        default_cfg = bundle / "config" / "default_settings.yaml"
        if not target_cfg.is_file() and default_cfg.is_file():
            target_cfg.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(default_cfg, target_cfg)
    except Exception:
        # 自愈失败不阻断启动；真实错误会由 _show_startup_error 中文提示
        pass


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
        "请重新安装本程序；若仍无法启动，请把以下目录中的 startup_error.log "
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
