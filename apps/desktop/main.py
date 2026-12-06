"""国轩图库管理系统桌面应用启动入口。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QLibraryInfo, QLockFile, QStandardPaths, QTranslator
from PySide6.QtWidgets import QApplication

from apps.desktop.context import AppContext
from apps.desktop.html_catalog_sync import start_html_catalog_sync
from apps.desktop.theme import LIGHT_WORKBENCH_QSS
from apps.desktop.views.first_run_dialog import FirstRunDialog
from apps.desktop.views.main_window import MainWindow


def create_application(
    *,
    project_root: Optional[Path] = None,
    db_path: Optional[str | Path] = None,
    sandbox_dir: Optional[str | Path] = None,
    data_root: Optional[str | Path] = None,
    mode: Optional[str] = None,
    skip_first_run_dialog: bool = False,
    argv: Optional[list[str]] = None,
    progress: Optional[Callable[[str], None]] = None,
    before_modal: Optional[Callable[[], None]] = None,
) -> tuple[QApplication, MainWindow, AppContext]:
    """初始化 QApplication、AppContext 与主窗口（同时供正式启动和 GUI 自动化测试复用）。

    ``progress`` 是可选的启动进度回调（供启动画面显示文字）。默认 None，
    自动化测试与嵌入式调用完全不受影响；回调自身抛异常也不会影响启动。
    ``before_modal`` 在弹出模态对话框（首次启动向导）之前调用，供启动画面让位；
    否则启动画面会盖在向导上面，用户看到的顺序是反的。
    """

    def _report(text: str) -> None:
        if progress is None:
            return
        try:
            progress(text)
        except Exception:
            pass

    from core.runtime import RuntimeMode

    parsed_mode = RuntimeMode(mode) if mode is not None else None
    ctx = AppContext(
        project_root=project_root,
        db_path=db_path,
        sandbox_dir=sandbox_dir,
        data_root=data_root,
        mode=parsed_mode,
    )
    app = QApplication.instance() or QApplication(argv or sys.argv)
    if app.findChild(QTranslator, "QtSimplifiedChinese") is None:
        translator = QTranslator(app)
        if translator.load("qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
            translator.setObjectName("QtSimplifiedChinese")
            app.installTranslator(translator)
        else:
            translator.deleteLater()

    # 样式、字体与翻译一样对整个 QApplication 只需应用一次。重复应用会让 Qt 重新
    # polish 进程内所有存活控件——包括已关闭但未销毁的旧主窗口（每次构造约留 15 个
    # 顶层控件）。同一进程里多次调用 create_application（GUI 自动化测试、嵌入式复用）
    # 时，这段代价随窗口数线性增长，实测 12 次构造后单次设样式已从 0.01s 涨到 4.5s+。
    if not app.property("gdl_workbench_theme_applied"):
        app.setStyle("Fusion")
        font = app.font()
        font.setFamilies(["Microsoft YaHei", "PingFang SC", "Segoe UI"])
        app.setFont(font)
        app.setStyleSheet(LIGHT_WORKBENCH_QSS)
        app.setProperty("gdl_workbench_theme_applied", True)
    _report("正在初始化数据库…")

    ctx.emit_event(
        "APP_START",
        "桌面端启动",
        extra={
            "runtime_id": ctx.runtime.identity.runtime_id,
            "runtime_mode": ctx.runtime.mode.value,
            "db_path": str(ctx.db_path),
            "sandbox_dir": str(ctx.sandbox_dir),
            "logs_dir": str(ctx.logs_dir),
            "isolated_db": ctx.is_isolated_db,
        },
    )

    # 首次启动选择数据根目录引导（隔离测试模式禁止弹出并写回仓库配置）
    if not ctx.settings.app.first_run_completed and not skip_first_run_dialog and not ctx.is_isolated_db:
        default_root = ctx.settings.app.data_root or str(ctx.project_root)
        # 首次启动自动扫描本机外部软件（CAD/Excel/依赖等），把清单交给引导弹窗展示；
        # 探测异常不能阻断启动，失败时退化为只显示 CAD 兼容提示。
        from modules.env_probe import (
            check_autocad_compatibility,
            collect_environment_report,
            format_setup_probe_lines,
        )

        _cad_warning = check_autocad_compatibility(ctx.settings).warning
        _env_lines: list[str] | None = None
        _report("正在检测本机环境…")
        try:
            _env_lines = format_setup_probe_lines(collect_environment_report(ctx.settings))
        except Exception:
            _env_lines = None
        # 正式入库目录与当前总账默认指向桌面（兼容 OneDrive 重定向）
        _desktop = ctx.project_root.parent  # 兜底，下面会优先用真实桌面
        try:
            _desk = Path.home() / "Desktop"
            if _desk.is_dir():
                _desktop = _desk
            else:
                import os

                _od = os.environ.get("OneDrive", "").strip()
                if _od and (Path(_od) / "Desktop").is_dir():
                    _desktop = Path(_od) / "Desktop"
        except Exception:
            pass
        _default_official = str(Path(_desktop) / "国轩图库_正式入库")
        _default_ledger = ""

        dlg = FirstRunDialog(
            default_root=default_root,
            autocad_warning=_cad_warning,
            env_probe_lines=_env_lines,
            default_official_library=ctx.settings.paths.official_library or _default_official,
            default_ledger_xls=ctx.db.get_state("last_ledger_excel_path", "") or _default_ledger,
        )
        # 先让启动画面退场，再弹模态向导，保证"先选目录、后进主界面"的顺序
        if before_modal is not None:
            try:
                before_modal()
            except Exception:
                pass
        if dlg.exec():
            selected_root_path = Path(dlg.selected_root).expanduser().resolve()
            ctx.settings.app.data_root = dlg.selected_root
            if (selected_root_path / "database" / "guoxuan_library.db").is_file():
                ctx.settings.app.separate_data_directory = (selected_root_path != ctx.project_root.resolve())
            ctx.settings.app.first_run_completed = True
            # 正式入库目录：既写入配置（下次启动生效），也立即授权并更新运行时 ctx
            if dlg.selected_official_library:
                try:
                    official_target = Path(dlg.selected_official_library).expanduser().resolve()
                    official_target.mkdir(parents=True, exist_ok=True)
                    ctx.official_library_dir = official_target
                    ctx.settings.paths.official_library = str(official_target)
                except Exception as exc:
                    from PySide6.QtWidgets import QMessageBox
                    from apps.desktop.error_display import friendly_exception

                    QMessageBox.warning(
                        None,
                        "正式入库目录设置未生效",
                        f"未能启用所选正式入库目录（{dlg.selected_official_library}）：{friendly_exception(exc)}\n"
                        f"当前仍使用：{ctx.official_library_dir}",
                    )
            if dlg.selected_ledger_xls:
                ctx.db.set_state("last_ledger_excel_path", dlg.selected_ledger_xls)
            ctx.db.set_state(
                "auto_publish_html_catalog",
                "1" if getattr(dlg, "auto_publish_html_catalog", True) else "0",
            )
            ctx.config_manager.save_local(ctx.settings)
            ctx.db.set_state("data_root", dlg.selected_root)

    # 启动时自动重定位失效的源文件路径：安装包换机器/移动图纸后，
    # source_file_path 存的旧绝对路径会失效，导致独立审校误判"源文件不存在"
    # 而把图纸锁成审核阻断。按 source_name + SHA256 校验后仅更新路径字段。
    # 失败绝不阻断启动（relocate_broken_sources 内部已吞异常）。
    if not ctx.is_isolated_db:
        try:
            from core.source_relocator import relocate_broken_sources

            _report("正在校验图纸源文件…")
            _reloc = relocate_broken_sources(
                ctx.db,
                data_root=ctx.settings.app.data_root or str(ctx.project_root),
                audit_dir=ctx.logs_dir,
            )
            if _reloc.relocated:
                ctx.logger.info(
                    "源文件路径自动重定位：%s 项已恢复，%s 项解除阻断重新待审",
                    _reloc.relocated,
                    _reloc.re_reviewed,
                )
        except Exception:
            pass

    _report("正在准备工作台…")
    win = MainWindow(ctx)
    return app, win, ctx


def main() -> int:
    parser = argparse.ArgumentParser(description="启动国轩图库管理系统桌面端")
    parser.add_argument(
        "--skip-wizard",
        action="store_true",
        help="跳过首次启动数据根目录选择弹窗（使用默认根目录）",
    )
    parser.add_argument(
        "--project-root",
        default=None,
        help="覆盖工作区根目录（可选，默认使用正式仓库根目录）",
    )
    parser.add_argument(
        "--data-root",
        default=None,
        help="指定独立运行数据根目录（等同 GDL_DATA_ROOT）",
    )
    parser.add_argument(
        "--mode",
        default=None,
        choices=["PRODUCTION", "LOCAL_TEST", "VM_TEST", "MAINTENANCE", "RESTORE"],
        help="显式指定运行环境模式",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="指定独立隔离 SQLite 数据库路径（如用于真实图纸试跑与隔离验收，避免写入正式库）",
    )
    parser.add_argument(
        "--sandbox-dir",
        default=None,
        help="指定独立沙箱输出目录（如用于试跑导出文件与临时运行日志隔离）",
    )
    parser.add_argument(
        "--smoke-ms",
        type=int,
        default=0,
        help="冒烟测试模式：显示窗口指定毫秒后自动退出（0 表示正常交互运行）",
    )
    args, unknown = parser.parse_known_args()

    # 使用固定的每用户目录，安装版与源码版共用同一把锁。
    app_data = os.environ.get("LOCALAPPDATA") or QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.GenericDataLocation
    )
    if not app_data:
        raise RuntimeError("无法确定本机应用数据目录，无法安全启动桌面端。")
    lock_path = Path(app_data) / "GuoxuanDrawingLibrary" / "desktop.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    instance_lock = QLockFile(str(lock_path))
    # 由进程身份识别异常退出的锁，不按存活时长判定。
    instance_lock.setStaleLockTime(0)
    if not instance_lock.tryLock(0):
        if instance_lock.error() == QLockFile.LockError.LockFailedError:
            return 0
        raise RuntimeError("无法建立桌面程序运行锁，请检查本机应用数据目录权限。")
    try:
        return _run_desktop(args, unknown)
    finally:
        instance_lock.unlock()


def _run_desktop(args: argparse.Namespace, unknown: list[str]) -> int:
    # 先把 QApplication 建起来：启动画面与窗口图标都必须在任何耗时初始化之前就位，
    # 否则用户看到的是"双击后几秒钟什么都不发生"。
    from core import __version__ as app_version
    from apps.desktop.splash import (
        apply_window_icon,
        make_progress_reporter,
        show_startup_splash,
    )

    app = QApplication.instance() or QApplication([sys.argv[0]] + unknown)
    apply_window_icon(app)
    splash = show_startup_splash(app)
    report = make_progress_reporter(splash)
    report(f"v{app_version} · 正在加载配置…")

    app, win, ctx = create_application(
        project_root=Path(args.project_root).resolve() if args.project_root else None,
        db_path=args.db_path,
        sandbox_dir=args.sandbox_dir,
        data_root=args.data_root,
        mode=args.mode,
        skip_first_run_dialog=args.skip_wizard,
        argv=[sys.argv[0]] + unknown,
        progress=report,
        before_modal=(splash.hide if splash is not None else None),
    )
    win.show()
    if splash is not None:
        splash.finish(win)
    if args.smoke_ms <= 0:
        start_html_catalog_sync(ctx)

    if args.smoke_ms > 0:
        from PySide6.QtCore import QTimer

        QTimer.singleShot(args.smoke_ms, app.quit)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
