"""运行环境自动探测模块。

用于系统启动自检、设置页展示与环境检查报告生成。
"""

from __future__ import annotations

import importlib
import os
import platform
import re
import shutil
import subprocess
import sys
import winreg
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List

from core.config import Settings


@dataclass
class ComponentStatus:
    name: str
    available: bool
    version: str = ""
    path: str = ""
    detail: str = ""


VALIDATED_AUTOCAD_YEAR = 2027
AUTOCAD_YEAR_RE = re.compile(r"(?:19|20)\d{2}")


def parse_autocad_year(path_or_name: str | Path) -> int | None:
    """从 AutoCAD 安装路径或目录名解析年份；解析不到返回 None。"""
    text = str(path_or_name).replace("/", "\\")
    parts = re.split(r"[\\]", text)
    for part in reversed(parts):
        if any(keyword in part.lower() for keyword in ("autocad", "accore", "acad")):
            match = AUTOCAD_YEAR_RE.search(part)
            if match:
                return int(match.group(0))
    return None


@dataclass
class AutocadCompatibility:
    """本机 AutoCAD 与已验证基准的一致性自检（只读，不启动软件）。"""

    detected_year: int | None
    validated_year: int = VALIDATED_AUTOCAD_YEAR
    path: str = ""
    com_prog_id: str = ""
    available: bool = False

    @property
    def is_validated(self) -> bool:
        return self.available and self.detected_year == self.validated_year

    @property
    def warning(self) -> str:
        if not self.available:
            return "未检测到可用的 AutoCAD，DWG 拆分与预览将无法使用。"
        if self.detected_year is None:
            return (
                f"检测到 AutoCAD 路径 {self.path}，但无法从路径确认版本；"
                f"本系统按 AutoCAD {self.validated_year} 验证，拆分结果请人工复核。"
            )
        if self.detected_year != self.validated_year:
            return (
                f"检测到 AutoCAD {self.detected_year}，本系统按 AutoCAD {self.validated_year} 验证；"
                f"该版本的拆分与预览结果请人工复核。"
            )
        return ""


def check_autocad_compatibility(settings: Settings) -> AutocadCompatibility:
    """基于已加载配置（discover_autocad 已纠正路径）生成只读兼容性自检。"""
    console = Path(settings.autocad.accoreconsole_path)
    acad = Path(settings.autocad.acad_exe_path)
    available = console.is_file() or acad.is_file()
    source = console if console.is_file() else acad
    return AutocadCompatibility(
        detected_year=parse_autocad_year(source) if available else None,
        path=str(source) if available else "",
        com_prog_id=settings.autocad.com_prog_id,
        available=available,
    )


@dataclass
class EnvironmentReport:
    os_info: str
    python_version: str
    python_executable: str
    components: List[ComponentStatus] = field(default_factory=list)
    python_packages: Dict[str, str] = field(default_factory=dict)
    autocad_compatibility: AutocadCompatibility | None = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "os_info": self.os_info,
            "python_version": self.python_version,
            "python_executable": self.python_executable,
            "components": [asdict(c) for c in self.components],
            "python_packages": self.python_packages,
            "autocad_compatibility": (
                asdict(self.autocad_compatibility) if self.autocad_compatibility else None
            ),
        }


def _run_version_cmd(cmd: List[str]) -> str:
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
        out = (p.stdout or p.stderr or "").strip()
        return out.splitlines()[0] if out else ""
    except Exception:
        return ""


def _check_com_progid(prog_id: str) -> str:
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f"{prog_id}\\CLSID") as key:
            clsid, _ = winreg.QueryValueEx(key, "")
            return str(clsid)
    except OSError:
        return ""


def collect_environment_report(settings: Settings) -> EnvironmentReport:
    """探测本机 Windows / Python / Node / Git / AutoCAD 2027 / Excel / 依赖包状态。"""
    components: List[ComponentStatus] = []

    # Node.js
    node_exe = shutil.which("node") or ""
    components.append(
        ComponentStatus(
            name="Node.js",
            available=bool(node_exe),
            version=_run_version_cmd([node_exe, "--version"]) if node_exe else "",
            path=node_exe,
        )
    )

    # Git
    git_exe = shutil.which("git") or ""
    components.append(
        ComponentStatus(
            name="Git",
            available=bool(git_exe),
            version=_run_version_cmd([git_exe, "--version"]) if git_exe else "",
            path=git_exe,
        )
    )

    # AutoCAD 2027 & AcCoreConsole
    acad_path = Path(settings.autocad.acad_exe_path)
    acad_clsid = _check_com_progid(settings.autocad.com_prog_id)
    components.append(
        ComponentStatus(
            name="AutoCAD（DWG 拆分、渲染时需要）",
            available=acad_path.is_file(),
            version=acad_path.parent.name if acad_path.is_file() else "",
            path=str(acad_path) if acad_path.is_file() else "",
            detail=f"COM CLSID={acad_clsid}" if acad_clsid else "COM ProgID 未注册",
        )
    )

    accore_path = Path(settings.autocad.accoreconsole_path)
    components.append(
        ComponentStatus(
            name="accoreconsole.exe",
            available=accore_path.is_file(),
            version=accore_path.parent.name if accore_path.is_file() else "",
            path=str(accore_path) if accore_path.is_file() else "",
            detail="支持无界面 DWG 批处理与 LISP 脚本执行" if accore_path.is_file() else "未找到",
        )
    )

    # Excel COM
    excel_clsid = _check_com_progid(settings.excel.com_prog_id)
    excel_exe = ""
    for candidate in (
        r"C:\Program Files\Microsoft Office\Root\Office16\EXCEL.EXE",
        r"C:\Program Files (x86)\Microsoft Office\Root\Office16\EXCEL.EXE",
    ):
        if Path(candidate).is_file():
            excel_exe = candidate
            break
    components.append(
        ComponentStatus(
            name="Microsoft Excel",
            available=bool(excel_clsid or excel_exe),
            version="Office 16.0" if (excel_clsid or excel_exe) else "",
            path=excel_exe,
            detail=(f"COM CLSID={excel_clsid}" if excel_clsid else "COM ProgID 未注册")+'；XLS 回写需要，查询与 PDF 预览不需要',
        )
    )

    # DeepSeek Key (不记录真实密钥值)
    key_env = settings.ai.api_key_env
    has_key = bool(os.environ.get(key_env, "").strip())
    components.append(
        ComponentStatus(
            name="DeepSeek API Key",
            available=has_key,
            detail=f"环境变量 {key_env} {'已配置' if has_key else '未配置（仅做接口结构检查）'}",
        )
    )

    # Python 关键依赖探测
    pkg_names = [
        "PySide6",
        "openpyxl",
        "xlrd",
        "xlwt",
        "pypdf",
        "pdfplumber",
        "pypdfium2",
        "ezdxf",
        "win32com",
        "PIL",
        "pydantic",
        "yaml",
        "httpx",
        "pytest",
    ]
    pkgs: Dict[str, str] = {}
    # 独立探测器与主程序使用不同的资源目录，无法据此验证主程序依赖。
    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        pkgs = dict.fromkeys(pkg_names, "UNVERIFIED")
    else:
        for mod_name in pkg_names:
            try:
                mod = importlib.import_module(mod_name)
                ver = getattr(mod, "__version__", getattr(mod, "VERSION", "installed"))
                pkgs[mod_name] = str(ver)
            except Exception:
                pkgs[mod_name] = "NOT_INSTALLED"

    return EnvironmentReport(
        os_info=f"{platform.system()} {platform.release()} ({platform.version()})",
        python_version=platform.python_version(),
        python_executable=sys.executable,
        components=components,
        python_packages=pkgs,
        autocad_compatibility=check_autocad_compatibility(settings),
    )


def installer_probe_lines(settings: Settings, autocad_sources: dict[str, str]) -> list[str]:
    """为安装页检查功能所需的外部组件，不启动 AutoCAD 或 Excel。"""
    acad = Path(settings.autocad.acad_exe_path)
    console = Path(settings.autocad.accoreconsole_path)
    acad_found, console_found = acad.is_file(), console.is_file()
    source_path = console if console_found else acad
    year = parse_autocad_year(source_path) if acad_found or console_found else None
    version = f" AutoCAD {year}" if year else " AutoCAD"
    excel = bool(_check_com_progid(settings.excel.com_prog_id))
    if acad_found and console_found:
        cad_status = f"已找到{version}及批处理组件"
    elif acad_found:
        cad_status = f"已找到{version}，缺少批处理组件，DWG 拆分与预览可能受影响"
    elif console_found:
        cad_status = f"已找到{version}批处理组件，未找到主程序，部分 CAD 功能可能受影响"
    else:
        cad_status = "未找到 AutoCAD，DWG 拆分与预览受影响"
    excel_status = ("已找到 Excel 自动化注册信息"
                    if excel else "未找到 Excel 自动化注册信息，XLS 总账回写可能受影响")
    summary = [
        f"DWG 拆分与预览：{cad_status}。",
        f"Excel 总账同步：{excel_status}。",
        "",
        "本次检查文件和注册信息。实际拆图及 Excel 写入尚未验证。",
    ]
    details = [
        f"AutoCAD 主程序：{acad}" if acad_found else "AutoCAD 主程序：未找到",
        f"批处理组件：{console}" if console_found else "批处理组件：未找到",
    ]
    if console_found:
        details.append(f"批处理组件来源：{autocad_sources.get('console', '已有配置，已确认文件存在')}")
    if year:
        details.append("显示年份取自本机路径名称。")
    details.append("Excel：已注册自动化接口" if excel else "Excel：自动化接口未注册")
    return [*summary, "PROBE_DETAILS", *details]


def format_setup_probe_lines(report: EnvironmentReport) -> list[str]:
    """把完整环境探测结果格式化为首次启动展示清单（纯函数，便于独立测试）。"""
    lines: list[str] = ["外部环境自动检测（本机扫描结果）："]
    for comp in report.components:
        flag = "✔" if comp.available else "✘"
        status = "已就绪" if comp.available else "未检测到"
        segments = [f"{flag} {comp.name}：{status}"]
        if comp.version:
            segments.append(f"版本 {comp.version}")
        if comp.detail:
            segments.append(comp.detail)
        lines.append("   " + "；".join(segments))
        if comp.path:
            lines.append(f"      路径：{comp.path}")

    compat = report.autocad_compatibility
    if compat is not None:
        # 三种情况分开写，避免"✔ + 版本不一致"这种自相矛盾的展示，
        # 也不再让 warning 与上一行重复一遍同样的话。
        if compat.is_validated:
            lines.append(f"✔ CAD 版本自检：AutoCAD {compat.detected_year}，与验证基准一致")
        elif compat.available and compat.detected_year is not None:
            lines.append(
                f"⚠ CAD 版本自检：本机是 AutoCAD {compat.detected_year}，"
                f"验证基准是 AutoCAD {compat.validated_year}"
            )
            lines.append("   版本不同，拆分与预览结果请人工复核（不影响使用）")
        else:
            lines.append(f"⚠ CAD 版本自检：{compat.warning or '未确认版本'}")

    pkgs = report.python_packages
    if pkgs:
        if all(ver == "UNVERIFIED" for ver in pkgs.values()):
            lines.append("运行库：此页面仅检测外部环境，主程序运行库尚未核验。")
            return lines
        missing = [
            name
            for name, ver in pkgs.items()
            if str(ver).upper() == "NOT_INSTALLED"
        ]
        ready = len(pkgs) - len(missing)
        lines.append(f"{'✔' if not missing else '⚠'} Python 依赖：{ready}/{len(pkgs)} 项已就绪")
        if missing:
            lines.append("   缺失：" + "、".join(missing))
    return lines
