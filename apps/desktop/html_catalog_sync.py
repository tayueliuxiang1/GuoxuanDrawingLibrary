"""Start the configured HTML catalogue publisher from the desktop application."""
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any, Dict, Optional

from core.path_policy import AccessMode, PathScope

_PUBLISH_LOCK = threading.Lock()
_PUBLISH_RUNNING = False
_PUBLISH_PENDING = False


def resolve_active_ledger_excel(ctx) -> Optional[Path]:
    """查找当前工作库关联的总账 Excel 路径（优先最近导入记录，其次记忆状态）。"""
    db = getattr(ctx, "db", None)
    if db is None:
        return None
    active_lib = getattr(ctx, "active_library_id", None)

    def norm_dir(value: object) -> str:
        return str(value or "").strip().rstrip("\\/").lower()

    try:
        imports = [
            rec for rec in db.list_ledger_imports()
            if active_lib is None or rec.get("library_id") == active_lib
        ]
        # 优先选与当前正式库目录一致的总账。替换旧批次会刷新 updated_at，
        # 只按时间排序会把旧总账误当成当前总账，导致截面图/HTML 图库丢失。
        official = norm_dir(getattr(ctx, "official_library_dir", None))
        if official:
            for rec in imports:
                cand = str(rec.get("workbook_path") or "").strip()
                if not cand or not Path(cand).is_file():
                    continue
                if (norm_dir(rec.get("drawing_dir_path")) == official
                        or norm_dir(Path(cand).parent) == official):
                    return Path(cand).resolve()
        for rec in imports:
            cand = str(rec.get("workbook_path") or "").strip()
            if cand and Path(cand).is_file():
                return Path(cand).resolve()
    except Exception:
        pass
    try:
        saved = str(db.get_state("last_ledger_excel_path", "") or "").strip()
        if saved and Path(saved).is_file():
            return Path(saved).resolve()
    except Exception:
        pass
    return None


def publish_html_catalog_from_ctx(ctx) -> Optional[Dict[str, Any]]:
    """使用内置 Python 发布器在总账同目录生成/刷新「型材图库查询.html」与「_同步工具」。"""
    excel_path = resolve_active_ledger_excel(ctx)
    if excel_path is None:
        return None
    official_dir = getattr(ctx, "official_library_dir", None)
    if official_dir is None:
        return None
    from modules.html_catalog_publisher import publish_html_catalog

    guard = None if getattr(ctx, "is_isolated_db", False) else getattr(ctx, "safety_guard", None)
    result = publish_html_catalog(
        official_dir=official_dir,
        excel_path=excel_path,
        safety_guard=guard,
    )
    emit_event = getattr(ctx, "emit_event", None)
    if callable(emit_event):
        try:
            emit_event(
                "HTML_CATALOG_PUBLISHED",
                f"已同步网页查图页：{result['html_path']}（{result['item_count']} 条）",
                extra=result,
            )
        except Exception:
            pass
    return result


def schedule_html_catalog_publish(ctx) -> None:
    """在后台单线程串行刷新网页查图页，合并连续高频触发，绝不卡顿界面。"""
    global _PUBLISH_RUNNING, _PUBLISH_PENDING
    if ctx is None or getattr(ctx, "is_isolated_db", False):
        return
    try:
        if getattr(ctx, "db", None) is not None and ctx.db.get_state("auto_publish_html_catalog", "1") == "0":
            return
    except Exception:
        pass
    if resolve_active_ledger_excel(ctx) is None:
        return

    with _PUBLISH_LOCK:
        if _PUBLISH_RUNNING:
            _PUBLISH_PENDING = True
            return
        _PUBLISH_RUNNING = True

    def _worker() -> None:
        global _PUBLISH_RUNNING, _PUBLISH_PENDING
        try:
            while True:
                try:
                    publish_html_catalog_from_ctx(ctx)
                except Exception as error:
                    emit_event = getattr(ctx, "emit_event", None)
                    if callable(emit_event):
                        try:
                            emit_event(
                                "HTML_CATALOG_SYNC_START_FAILED",
                                f"刷新网页图库失败：{error}",
                                level="WARNING",
                            )
                        except Exception:
                            pass
                with _PUBLISH_LOCK:
                    if _PUBLISH_PENDING:
                        _PUBLISH_PENDING = False
                        continue
                    _PUBLISH_RUNNING = False
                    break
        except BaseException:
            with _PUBLISH_LOCK:
                _PUBLISH_RUNNING = False
                _PUBLISH_PENDING = False

    threading.Thread(target=_worker, name="gdl-html-catalog-sync", daemon=True).start()


def _resolve_windows_powershell() -> Path:
    """Resolve the full path to Windows PowerShell instead of passing a bare executable name."""
    resolved_which = shutil.which("powershell.exe")
    if resolved_which:
        candidate = Path(resolved_which).resolve(strict=False)
        if candidate.is_file():
            return candidate
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return (Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe").resolve(strict=False)


def start_html_catalog_sync(ctx):
    runtime = getattr(ctx, "runtime", None)
    if ctx.is_isolated_db:
        return
    configured = ctx.settings.paths.html_catalog_sync
    if os.name != "nt" or not configured or (runtime is not None and not runtime.identity.allow_html_sync):
        schedule_html_catalog_publish(ctx)
        return

    script = ctx.config_manager.resolve_path(configured).resolve()
    try:
        if runtime is not None:
            script = runtime.services.path_policy.authorize(
                script,
                scope=PathScope.HTML_SYNC,
                access=AccessMode.READ,
                must_exist=True,
            ).path
        elif not script.is_file():
            raise FileNotFoundError(script)
        journal = ctx.db_path.parent / (ctx.db_path.name + ".admission-journal")
        powershell = _resolve_windows_powershell()
        cmd = [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-AdmissionJournal",
            str(journal),
        ]
        if runtime is not None:
            runtime.services.gateway.processes.popen(
                cmd,
                scope=PathScope.HTML_SYNC,
                cwd=script.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            subprocess.Popen(
                cmd,
                cwd=script.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
    except (OSError, PermissionError) as error:
        ctx.emit_event("HTML_CATALOG_SYNC_START_FAILED", f"无法启动网页图库同步：{error}", level="WARNING")
