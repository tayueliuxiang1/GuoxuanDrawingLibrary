"""离线诊断包一键导出工具 (tools/diagnostics/bundle_exporter.py)

功能：
1. 环境快照：调用 tools.env_check.run_env_check 生成 env_report.json
2. 数据库健康快照（严格只读）：以只读 URI 连接采集 PRAGMA user_version, quick_check 及表行数统计，写入 db_health.json
3. 近期日志收集：收集 log_dir 下最近 N 天的 .log/.txt，单文件超 5MB 时截取末尾 5MB
4. 安全脱敏红线：严禁将 .dwg, .dxf, .pdf, .xls, .xlsx, .db 原文件打入诊断包
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional, Set
import zipfile

# 确保项目根目录在 sys.path 中
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools.env_check import run_env_check
from core.sqlite_access import open_database

# 绝对禁止打入诊断包的文件扩展名（安全红线，严防机密图纸或总账泄露）
FORBIDDEN_EXTENSIONS: Set[str] = {
    ".dwg",
    ".dxf",
    ".pdf",
    ".xls",
    ".xlsx",
    ".xlsm",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db-wal",
    ".db-shm",
    ".bak",
}

# 单个日志最大提取字节数 (5MB)
MAX_LOG_SIZE_BYTES = 5 * 1024 * 1024


def is_forbidden_file(filename_or_path: str | Path) -> bool:
    """检查文件是否触碰机密数据红线"""
    ext = Path(filename_or_path).suffix.lower()
    return ext in FORBIDDEN_EXTENSIONS


def get_db_health_snapshot(db_path: Path) -> Dict[str, Any]:
    """严格以只读 URI 模式采集数据库健康指标与行数快照"""
    if not db_path or not db_path.is_file():
        return {
            "status": "not_found",
            "path": str(db_path) if db_path else None,
            "checked_at": datetime.now().isoformat(),
        }

    # 安全检查：绝不直接打包 .db 文件，仅读取结构指标
    try:
        conn = open_database(db_path, readonly=True, timeout=5)
        cur = conn.cursor()

        cur.execute("PRAGMA user_version;")
        user_version = cur.fetchone()[0]

        cur.execute("PRAGMA quick_check;")
        quick_check_res = [row[0] for row in cur.fetchall()]

        # 获取所有业务数据表行数统计
        cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
        )
        tables = [row[0] for row in cur.fetchall()]

        table_counts: Dict[str, int] = {}
        for tbl in tables:
            try:
                cur.execute(f"SELECT count(*) FROM [{tbl}];")
                table_counts[tbl] = cur.fetchone()[0]
            except Exception as e:
                table_counts[tbl] = f"error: {e}"

        conn.close()

        return {
            "status": "ok",
            "path": str(db_path.resolve()),
            "file_size_bytes": db_path.stat().st_size,
            "user_version": user_version,
            "quick_check": quick_check_res,
            "table_counts": table_counts,
            "checked_at": datetime.now().isoformat(),
        }
    except Exception as e:
        return {
            "status": "error",
            "path": str(db_path.resolve()),
            "error": str(e),
            "checked_at": datetime.now().isoformat(),
        }


def export_diagnostic_bundle(
    output_dir: Path,
    project_root: Path,
    db_path: Optional[Path] = None,
    log_dir: Optional[Path] = None,
    days: int = 3,
) -> Path:
    """一键导出离线排障诊断包 (.zip)

    :param output_dir: 输出 zip 文件目录
    :param project_root: 项目根路径
    :param db_path: 数据库文件路径 (若为空则默认 project_root/database/guoxuan_library.db)
    :param log_dir: 日志目录 (若为空则默认 project_root/logs)
    :param days: 收集最近几天内的运行日志 (默认 3 天)
    :return: 生成的 zip 诊断包绝对路径
    """
    output_dir = Path(output_dir).resolve()
    project_root = Path(project_root).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    if db_path is None:
        db_path = project_root / "database" / "guoxuan_library.db"
    else:
        db_path = Path(db_path).resolve()

    if log_dir is None:
        log_dir = project_root / "logs"
    else:
        log_dir = Path(log_dir).resolve()

    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_filename = f"guoxuan_diag_{timestamp_str}.zip"
    zip_path = output_dir / zip_filename

    # 1. 生成环境自检报告
    env_report = run_env_check(data_dir=project_root)

    # 2. 生成数据库只读健康快照
    db_health = get_db_health_snapshot(db_path)

    # 3. 收集近期日志
    collected_logs: List[Tuple[str, bytes]] = []
    cutoff_time = time.time() - (days * 86400)

    if log_dir.is_dir():
        for f in log_dir.rglob("*"):
            if not f.is_file():
                continue

            # 安全红线校验：严禁包含任何机密或数据库文件
            if is_forbidden_file(f):
                continue

            # 仅收集日志与文本类文件
            if f.suffix.lower() not in {".log", ".txt", ".jsonl"}:
                continue

            # 仅收集最近 days 天内的日志
            try:
                mtime = f.stat().st_mtime
                if mtime < cutoff_time:
                    continue

                fsize = f.stat().st_size
                rel_path = f.relative_to(log_dir).as_posix()
                arc_name = f"logs/{rel_path}"

                # 限制单文件大小不超过 5MB (防止压缩包膨胀)
                if fsize <= MAX_LOG_SIZE_BYTES:
                    with open(f, "rb") as fp:
                        data = fp.read()
                else:
                    with open(f, "rb") as fp:
                        fp.seek(fsize - MAX_LOG_SIZE_BYTES)
                        tail_data = fp.read()
                    data = (
                        f"[TRUNCATED: Only latest 5MB retained for diagnostics, original size: {fsize} bytes]\n".encode(
                            "utf-8"
                        )
                        + tail_data
                    )

                collected_logs.append((arc_name, data))
            except Exception:
                continue

    # 4. 构建打包清单 (manifest)
    manifest = {
        "bundle_version": "1.0.0",
        "exported_at": datetime.now().isoformat(),
        "project_root": str(project_root),
        "days_filter": days,
        "environment_status": env_report.get("overall_status"),
        "database_status": db_health.get("status"),
        "security_policy": {
            "redline": "Strictly excluded all .dwg, .dxf, .pdf, .xls, .xlsx and raw .db files",
            "forbidden_extensions": sorted(list(FORBIDDEN_EXTENSIONS)),
        },
        "contents": [
            "env_report.json",
            "db_health.json",
            "manifest.json",
            *[item[0] for item in collected_logs],
        ],
    }

    # 5. 写入 Zip 压缩包（二次严格校验红线）
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 写入环境报告
        zf.writestr(
            "env_report.json",
            json.dumps(env_report, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        # 写入数据库健康指标
        zf.writestr(
            "db_health.json",
            json.dumps(db_health, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        # 写入近期日志
        for arc_name, data in collected_logs:
            if not is_forbidden_file(arc_name):
                zf.writestr(arc_name, data)
        # 写入清单
        zf.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
        )

    return zip_path


def main() -> None:
    parser = argparse.ArgumentParser(description="国轩图库离线诊断包导出工具")
    parser.add_argument(
        "--output-dir",
        type=str,
        default=str(PROJECT_ROOT / "reports" / "diagnostics"),
        help="诊断包输出目录",
    )
    parser.add_argument(
        "--days", type=int, default=3, help="提取最近几天内的运行日志 (默认 3 天)"
    )
    parser.add_argument("--db-path", type=str, default=None, help="自定义数据库文件路径")
    parser.add_argument("--log-dir", type=str, default=None, help="自定义日志目录")
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    db_p = Path(args.db_path) if args.db_path else None
    log_p = Path(args.log_dir) if args.log_dir else None

    print("=" * 80)
    print(" 开始导出国轩图库离线诊断包...")
    print(f" 输出目录: {out_dir}")
    print(f" 日志范围: 最近 {args.days} 天")
    print("=" * 80)

    try:
        bundle_file = export_diagnostic_bundle(
            output_dir=out_dir,
            project_root=PROJECT_ROOT,
            db_path=db_p,
            log_dir=log_p,
            days=args.days,
        )
        print("\n[ √ PASS ] 诊断包导出成功！")
        print(f"  文件位置: {bundle_file}")
        print(f"  文件大小: {bundle_file.stat().st_size / 1024:.2f} KB")
        print("  机密脱敏: 已过滤全部 .dwg / .dxf / .pdf / .xls / .xlsx / .db 原文件")
        print("=" * 80)
    except Exception as e:
        print(f"\n[ X FAIL ] 导出诊断包失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
