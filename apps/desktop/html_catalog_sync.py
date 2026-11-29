"""Start the configured HTML catalogue publisher from the desktop application."""
import os
from pathlib import Path
import shutil
import subprocess

from core.path_policy import AccessMode, PathScope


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
    if runtime is not None and not runtime.identity.allow_html_sync:
        return
    configured = ctx.settings.paths.html_catalog_sync
    if os.name != "nt" or ctx.is_isolated_db or not configured:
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
