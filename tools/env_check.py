"""新工位环境自检脚本 (tools/env_check.py)

面向 Windows 离线工位装机前排障，纯标准库 + 轻量检测（不弹窗、不启动完整 CAD/Excel 界面）。
支持 CLI 运行（带终端格式化或 --json 输出），并暴露 run_env_check(data_dir: Path | None = None) -> dict 供诊断包复用。

检测项：
1. Python 与核心依赖 (PySide6, yaml, win32com)
2. AutoCAD 2027 环境 (AcCoreConsole.exe 及 COM 注册，严禁启动进程)
3. Excel 环境与残留进程 (Excel.Application COM 注册与后台残留 EXCEL.EXE 检测)
4. 编码与路径环境 (控制台编码, PYTHONUTF8, 数据目录读写权限与磁盘空间阈值)
5. SQLite 能力 (WAL 模式测试)
"""

from __future__ import annotations

import argparse
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

# 尝试导入 winreg (仅 Windows 平台可用)
try:
    import winreg
except ImportError:
    winreg = None


def check_python_and_dependencies() -> Dict[str, Any]:
    """1. 校验 Python 版本及核心依赖包"""
    py_ver = sys.version_info
    major = getattr(py_ver, "major", py_ver[0])
    minor = getattr(py_ver, "minor", py_ver[1])
    micro = getattr(py_ver, "micro", py_ver[2] if len(py_ver) > 2 else 0)
    ver_str = f"{major}.{minor}.{micro}"

    # 检查核心库导入可用性
    has_pyside6 = importlib.util.find_spec("PySide6") is not None
    has_yaml = importlib.util.find_spec("yaml") is not None
    has_win32com = importlib.util.find_spec("win32com") is not None

    missing_core = []
    if not has_pyside6:
        missing_core.append("PySide6")
    if not has_yaml:
        missing_core.append("PyYAML(yaml)")

    if py_ver < (3, 10):
        return {
            "status": "FAIL",
            "detail": f"Python 版本过低 ({ver_str})，项目要求 Python >= 3.10",
            "fix_hint": "请安装 Python 3.10 或更高版本的 64 位环境",
        }

    if missing_core:
        return {
            "status": "FAIL",
            "detail": f"缺失必要核心依赖: {', '.join(missing_core)} (当前 Python: {ver_str})",
            "fix_hint": f"请在当前虚拟环境中安装缺失库: pip install {' '.join(missing_core)}",
        }

    if not has_win32com:
        return {
            "status": "WARN",
            "detail": f"Python {ver_str} 核心组件齐全，但未安装 pywin32(win32com)",
            "fix_hint": "建议安装 pywin32 以提升 Windows COM 进程自动化稳定性: pip install pywin32",
        }

    return {
        "status": "PASS",
        "detail": f"Python {ver_str} 运行环境及 PySide6, PyYAML, win32com 核心依赖正常可用",
        "fix_hint": "",
    }


def _find_accoreconsole() -> Optional[str]:
    """探测 AcCoreConsole.exe 路径（无阻塞静默检测）"""
    # 1. 优先检查环境变量
    custom_path = os.environ.get("AUTOCAD_PATH") or os.environ.get("ACCORECONSOLE_PATH")
    if custom_path:
        p = Path(custom_path)
        if p.is_file() and p.name.lower() == "accoreconsole.exe":
            return str(p.resolve())
        candidate = p / "accoreconsole.exe"
        if candidate.is_file():
            return str(candidate.resolve())

    # 2. PATH 环境变量检索
    which_path = shutil.which("accoreconsole") or shutil.which("accoreconsole.exe")
    if which_path:
        return str(Path(which_path).resolve())

    # 3. 常见默认安装路径探测
    candidates = [
        r"C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe",
        r"C:\Program Files\Autodesk\AutoCAD 2026\accoreconsole.exe",
        r"C:\Program Files\Autodesk\AutoCAD 2025\accoreconsole.exe",
        r"C:\Program Files\Autodesk\AutoCAD 2024\accoreconsole.exe",
        r"D:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe",
        r"D:\Autodesk\AutoCAD 2027\accoreconsole.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return str(Path(c).resolve())

    # 4. 从注册表检索 AutoCAD 安装根目录（仅读注册表）
    if winreg:
        reg_keys = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Autodesk\AutoCAD"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Autodesk\AutoCAD"),
        ]
        for root, key_path in reg_keys:
            try:
                with winreg.OpenKey(root, key_path) as k:
                    num_subkeys = winreg.QueryInfoKey(k)[0]
                    for i in range(num_subkeys):
                        sub_name = winreg.EnumKey(k, i)
                        try:
                            with winreg.OpenKey(k, sub_name) as ver_key:
                                # 枚举语言版本（如 ACAD-0001:804）
                                num_lang = winreg.QueryInfoKey(ver_key)[0]
                                for j in range(num_lang):
                                    lang_name = winreg.EnumKey(ver_key, j)
                                    with winreg.OpenKey(ver_key, lang_name) as lang_key:
                                        install_dir, _ = winreg.QueryValueEx(
                                            lang_key, "AcadLocation"
                                        )
                                        acc_cand = Path(install_dir) / "accoreconsole.exe"
                                        if acc_cand.is_file():
                                            return str(acc_cand.resolve())
                        except Exception:
                            continue
            except Exception:
                continue

    return None


def _check_autocad_com_registered() -> bool:
    """仅通过注册表静默检测 AutoCAD COM 是否注册，严禁启动实际 CAD 进程"""
    if not winreg:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "AutoCAD.Application"):
            return True
    except Exception:
        return False


def check_autocad_environment() -> Dict[str, Any]:
    """2. 检测 AutoCAD 2027 环境与 AcCoreConsole.exe"""
    acc_path = _find_accoreconsole()
    com_ok = _check_autocad_com_registered()

    if acc_path:
        is_2027 = "2027" in acc_path
        detail_msg = f"检测到 AutoCAD 控制台引擎: {acc_path}"
        if not is_2027:
            detail_msg += " (非 2027 版本，但 accoreconsole 可用)"
        return {
            "status": "PASS",
            "detail": detail_msg,
            "fix_hint": "",
            "accoreconsole_path": acc_path,
            "com_registered": com_ok,
        }

    if com_ok:
        return {
            "status": "WARN",
            "detail": "检测到 AutoCAD COM 组件已注册，但未在常规路径定位到 accoreconsole.exe",
            "fix_hint": "请设置环境变量 AUTOCAD_PATH 指向包含 accoreconsole.exe 的安装目录",
            "accoreconsole_path": None,
            "com_registered": True,
        }

    return {
        "status": "FAIL",
        "detail": "未检测到 AutoCAD 2027 或 AcCoreConsole.exe 控制台引擎",
        "fix_hint": "离线工程拆图工位需安装 AutoCAD 2027，并配置 AUTOCAD_PATH 环境变量",
        "accoreconsole_path": None,
        "com_registered": False,
    }


def _inspect_excel_com() -> Dict[str, Any]:
    """检查 Excel.Application COM 注册及实际指向的服务进程（Microsoft Excel 或 WPS）。"""
    if not winreg:
        return {"registered": False, "is_wps": False, "server_path": ""}
    try:
        root_dir = str(Path(__file__).resolve().parents[1])
        if root_dir not in sys.path:
            sys.path.insert(0, root_dir)
        from modules.env_probe import _inspect_excel_com_server

        info = _inspect_excel_com_server("Excel.Application")
        return {
            "registered": bool(info["clsid"]),
            "is_wps": bool(info["is_wps"]),
            "server_path": str(info["server_path"] or ""),
        }
    except Exception:
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "Excel.Application"):
                return {"registered": True, "is_wps": False, "server_path": ""}
        except Exception:
            return {"registered": False, "is_wps": False, "server_path": ""}


def _check_excel_com_registered() -> bool:
    """检查 Excel.Application COM 注册"""
    return bool(_inspect_excel_com()["registered"])


def _detect_residual_excel_processes() -> List[str]:
    """静默检测当前系统是否存在异常残留的 EXCEL.EXE / et.exe 后台进程（不强杀）"""
    pids = []
    if sys.platform != "win32":
        return pids

    for image_name in ("EXCEL.EXE", "et.exe"):
        try:
            res = subprocess.run(
                ["tasklist", "/fi", f"imagename eq {image_name}", "/fo", "csv", "/nh"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            for line in res.stdout.strip().splitlines():
                line = line.strip()
                if not line or "没有运行的任务" in line or "No tasks are running" in line:
                    continue
                parts = [p.strip('"\r\n ') for p in line.split(",")]
                if len(parts) >= 2 and parts[0].lower() == image_name.lower():
                    pids.append(f"{parts[0]}:{parts[1]}")
        except Exception:
            pass
    return pids


def check_excel_environment() -> Dict[str, Any]:
    """3. 检测 Excel 环境与后台残留进程"""
    com_info = _inspect_excel_com()
    com_ok = bool(com_info["registered"])
    is_wps = bool(com_info["is_wps"])
    server_path = str(com_info["server_path"] or "")
    residual_pids = _detect_residual_excel_processes()

    if not com_ok:
        return {
            "status": "WARN",
            "detail": "未检测到 Excel.Application COM 注册（Microsoft Excel 可能未安装或未注册）",
            "fix_hint": "建议安装 Microsoft Excel 以便进行高保真写回，或确保系统支持 openpyxl/xlwings",
            "com_registered": False,
            "is_wps": False,
            "server_path": "",
            "residual_pids": residual_pids,
        }

    if residual_pids:
        return {
            "status": "WARN",
            "detail": f"检测到 {len(residual_pids)} 个后台残留表格进程 ({', '.join(residual_pids)})",
            "fix_hint": "建议在任务管理器中结束残留的 EXCEL.EXE / et.exe 进程，防止文件锁定冲突",
            "com_registered": True,
            "is_wps": is_wps,
            "server_path": server_path,
            "residual_pids": residual_pids,
        }

    if is_wps:
        return {
            "status": "WARN",
            "detail": f"检测到 WPS 接管 Excel.Application COM（{server_path or 'et.exe'}），真 Microsoft Excel 优先",
            "fix_hint": "WPS 兼容模式下建议在回写后抽样核对原总账格式与截面图锚点",
            "com_registered": True,
            "is_wps": True,
            "server_path": server_path,
            "residual_pids": [],
        }

    return {
        "status": "PASS",
        "detail": "Microsoft Excel COM 注册正常，且无后台异常残留进程",
        "fix_hint": "",
        "com_registered": True,
        "is_wps": False,
        "server_path": server_path,
        "residual_pids": [],
    }


def check_encoding_and_path(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """4. 检查控制台编码、PYTHONUTF8、数据目录读写权限与磁盘空间阈值"""
    enc = sys.stdout.encoding or "unknown"
    py_utf8 = os.environ.get("PYTHONUTF8", "0")

    target_path = Path(data_dir) if data_dir else Path.cwd()
    target_path = target_path.resolve()

    # 1. 验证目录可写性
    can_write = False
    write_err = ""
    try:
        target_path.mkdir(parents=True, exist_ok=True)
        test_file = target_path / f".perm_check_{os.getpid()}.tmp"
        with open(test_file, "w", encoding="utf-8") as f:
            f.write("guoxuan_perm_test")
        with open(test_file, "r", encoding="utf-8") as f:
            content = f.read()
        test_file.unlink(missing_ok=True)
        if content == "guoxuan_perm_test":
            can_write = True
    except Exception as e:
        write_err = str(e)

    if not can_write:
        return {
            "status": "FAIL",
            "detail": f"目标数据目录无正常读写权限: {target_path} (错误: {write_err})",
            "fix_hint": "请检查该目录访问权限或以管理员权限运行",
        }

    # 2. 检查磁盘剩余空间
    usage = shutil.disk_usage(target_path)
    free_gb = usage.free / (1024**3)

    if free_gb < 1.0:
        return {
            "status": "FAIL",
            "detail": f"数据目录磁盘空间严重不足: 仅剩 {free_gb:.2f} GB (< 1.0 GB 阈值)",
            "fix_hint": "工程图库拆分与缓存需要足够磁盘空间，请立即清理磁盘释放空间",
        }

    if free_gb < 5.0:
        return {
            "status": "WARN",
            "detail": f"数据目录磁盘空间预警: 剩余 {free_gb:.2f} GB (< 5.0 GB 推荐阈值)",
            "fix_hint": "建议清理磁盘释放至少 5GB 空间，以避免大批量图纸处理中断",
        }

    return {
        "status": "PASS",
        "detail": f"控制台编码: {enc}, PYTHONUTF8: {py_utf8}, 目标目录正常可写, 磁盘剩余 {free_gb:.2f} GB",
        "fix_hint": "",
    }


def check_sqlite_capability() -> Dict[str, Any]:
    """5. 临时目录验证 SQLite WAL 模式读写能力"""
    try:
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "wal_test.db"
            conn = sqlite3.connect(str(db_file))
            cur = conn.cursor()

            # 设置并验证 WAL 模式
            cur.execute("PRAGMA journal_mode=WAL;")
            journal_mode = cur.fetchone()[0]

            # 读写测试
            cur.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT);")
            cur.execute("INSERT INTO t (v) VALUES ('ok');")
            conn.commit()

            cur.execute("SELECT v FROM t WHERE id=1;")
            row = cur.fetchone()
            conn.close()

            if str(journal_mode).lower() == "wal" and row and row[0] == "ok":
                return {
                    "status": "PASS",
                    "detail": "SQLite WAL 模式读写验证通过",
                    "fix_hint": "",
                }
            return {
                "status": "WARN",
                "detail": f"SQLite 读写正常，但 WAL 模式返回: {journal_mode}",
                "fix_hint": "若当前工位处于网络共享盘，WAL 模式可能降级为 DELETE",
            }
    except Exception as e:
        return {
            "status": "FAIL",
            "detail": f"SQLite WAL 模式能力验证失败: {e}",
            "fix_hint": "请检查文件系统锁定支持或防病毒软件拦截策略",
        }


def run_env_check(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """面向诊断包与外部调用的统一入口函数"""
    checks = {
        "python_and_dependencies": check_python_and_dependencies(),
        "autocad_environment": check_autocad_environment(),
        "excel_environment": check_excel_environment(),
        "encoding_and_path": check_encoding_and_path(data_dir),
        "sqlite_capability": check_sqlite_capability(),
    }

    # 综合状态判断
    statuses = [c["status"] for c in checks.values()]
    if "FAIL" in statuses:
        overall_status = "FAIL"
    elif "WARN" in statuses:
        overall_status = "WARN"
    else:
        overall_status = "PASS"

    return {
        "overall_status": overall_status,
        "timestamp": datetime.now().isoformat(),
        "data_dir": str(Path(data_dir).resolve()) if data_dir else str(Path.cwd().resolve()),
        "checks": checks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="国轩图库工位环境自检工具")
    parser.add_argument("--json", action="store_true", help="以标准 JSON 格式输出诊断结果")
    parser.add_argument("--data-dir", type=str, default=None, help="指定待检查的数据/图库根目录")
    args = parser.parse_args()

    data_dir_path = Path(args.data_dir) if args.data_dir else None
    report = run_env_check(data_dir_path)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        sys.exit(0 if report["overall_status"] != "FAIL" else 1)

    # 终端美化输出
    print("=" * 80)
    print(" 国轩图库工位装机排障环境自检 (Guoxuan Station Environment Preflight)")
    print(f" 检测时间: {report['timestamp']}")
    print(f" 数据目录: {report['data_dir']}")
    print("=" * 80)

    icon_map = {
        "PASS": "[ √ PASS ]",
        "WARN": "[ ! WARN ]",
        "FAIL": "[ X FAIL ]",
    }

    for name, item in report["checks"].items():
        st = item["status"]
        badge = icon_map.get(st, f"[ {st} ]")
        print(f"\n{badge} {name}:")
        print(f"    详情: {item['detail']}")
        if item.get("fix_hint"):
            print(f"    指引: {item['fix_hint']}")

    print("\n" + "=" * 80)
    print(f" 综合判定: {icon_map.get(report['overall_status'], report['overall_status'])}")
    print("=" * 80)

    sys.exit(0 if report["overall_status"] != "FAIL" else 1)


if __name__ == "__main__":
    main()
