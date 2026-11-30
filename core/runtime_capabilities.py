"""只读发现 CAD 安装，不启动外部软件、不写注册表。

设计要点：
- 不绑定任何单一版本（2027/2025/2024 等均可），每次加载配置都主动探测本机真实安装；
- 多源探测：标准安装目录 glob + 注册表 AutoCAD.Application 的 LocalServer32 安装路径；
- 探测失败时保留配置中的原值（例如用户显式指定的非标准路径），绝不写死某版本。
"""
import os
import re
from pathlib import Path

_YEAR_RE = re.compile(r"(?:19|20)\d{2}")


def _version_key(path: Path) -> tuple:
    """按目录名中的年份倒序，年份越大越优先。"""
    m = _YEAR_RE.search(path.parent.name)
    return (int(m.group(0)) if m else 0, str(path))


def _registry_console_candidates():
    """从注册表 AutoCAD.Application.N 的 CLSID\\LocalServer32 反推 accoreconsole.exe 路径。"""
    found = []
    try:
        import winreg

        def reg_default(key_path: str) -> str:
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, key_path) as key:
                    return str(winreg.QueryValueEx(key, "")[0])
            except OSError:
                return ""

        proids = ["AutoCAD.Application"]
        for number in range(40, 17, -1):
            proids.append(f"AutoCAD.Application.{number}")
        for progid in proids:
            clsid = reg_default(progid + r"\CLSID")
            if not clsid:
                continue
            local_server = reg_default(rf"CLSID\{clsid}\LocalServer32")
            if not local_server:
                continue
            command = local_server.strip()
            executable = re.match(r'^"([^"]+)"|^(.+?\.exe)(?:\s|$)', command, re.IGNORECASE)
            if executable is None:
                continue
            exe = Path(executable.group(1) or executable.group(2))
            if exe.is_file() and exe.name.lower() == "acad.exe":
                console = exe.parent / "accoreconsole.exe"
                if console.is_file():
                    found.append(console)
    except (ImportError, OSError):
        pass
    return found


def discover_autocad(config, *, source_out=None):
    """探测本机 AutoCAD 安装，返回更新后的配置（任何版本均可，不写死 2027）。"""
    updates = {}
    candidates = []

    # 源 1：标准安装目录
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        root = Path(os.environ.get(variable, "C:/Program Files")) / "Autodesk"
        try:
            if root.is_dir():
                candidates.extend(root.glob("AutoCAD */accoreconsole.exe"))
        except OSError:
            continue

    # 源 2：注册表反推的安装路径（覆盖非标准安装）
    registry_candidates = _registry_console_candidates()
    standard_paths = {str(path).casefold() for path in candidates}
    candidates.extend(registry_candidates)

    # 去重并按版本倒序
    seen = set()
    unique = []
    for path in candidates:
        key = str(path).lower()
        if key not in seen:
            seen.add(key)
            unique.append(path)
    unique.sort(key=_version_key, reverse=True)

    configured = Path(config.accoreconsole_path) if config.accoreconsole_path else None

    # 总是优先使用探测到的安装（本机真实版本），仅当探测不到时保留配置值
    console = unique[0] if unique else (configured if configured and configured.is_file() else None)
    if source_out is not None and console is not None:
        if not unique:
            source_out["console"] = "已有配置，已确认文件存在"
        elif str(console).casefold() in standard_paths:
            source_out["console"] = "扫描标准安装目录"
        else:
            source_out["console"] = "根据 Windows 注册表定位"
    if console is not None and str(console) != (str(configured) if configured else ""):
        updates["accoreconsole_path"] = str(console)

    # acad.exe 从 accoreconsole 同目录推导：只要探测到的 console 与配置的 acad.exe 不同目录就纠正，
    # 避免「装了 2025、acad.exe 却仍指向 2027」的版本错配。
    effective_console = (
        Path(updates["accoreconsole_path"])
        if "accoreconsole_path" in updates
        else (Path(config.accoreconsole_path) if config.accoreconsole_path else None)
    )
    configured_acad = Path(config.acad_exe_path) if config.acad_exe_path else None
    if effective_console and effective_console.is_file():
        acad = effective_console.parent / "acad.exe"
        different_dir = configured_acad is None or configured_acad.parent.resolve() != effective_console.parent.resolve()
        if acad.is_file() and (different_dir or not configured_acad.is_file()):
            updates["acad_exe_path"] = str(acad)

    # COM ProgID：优先注册表里真实存在的版本
    try:
        import winreg

        def registered(progid):
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid + r"\CLSID"):
                    return True
            except OSError:
                return False

        if not registered(config.com_prog_id or ""):
            versions = []
            for number in range(40, 17, -1):
                for suffix in ("", ".4", ".3", ".2", ".1", ".0"):
                    progid = f"AutoCAD.Application.{number}{suffix}"
                    if registered(progid):
                        versions.append(progid)
            updates["com_prog_id"] = versions[0] if versions else "AutoCAD.Application"
    except ImportError:
        pass
    return config.model_copy(update=updates)
