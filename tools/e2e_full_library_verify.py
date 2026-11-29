"""2025年以前库全库端到端拆分审核复跑。

复用 tools/e2e_real_drawings_verify.py 的隔离沙箱链路（build_agent / run_one）：
- 扫描 SRC_DIR 下全部 .dwg / .pdf（跳过 .dwl/.dwl2/.log 锁文件与恢复日志）；
- 每张图走 LocalFirstDrawingAgent 完整链路 S0-S4，走到审核就停；
- 不入库、不移动文件到 OfficialLibrary、不同步 Excel，全程隔离工作库；
- 每张完成即增量落盘 e2e_report.json，单张失败不影响整批；
- 支持 --resume <输出目录> 断点续跑（跳过已有结果的源文件）。

运行：
    .venv/Scripts/python.exe tools/e2e_full_library_verify.py
    .venv/Scripts/python.exe tools/e2e_full_library_verify.py --resume sandbox/e2e_full_library/<时间戳>
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from tools.e2e_real_drawings_verify import SRC_DIR, build_agent, run_one

DRAWING_EXTS = {".dwg", ".pdf"}


def collect_targets() -> List[Path]:
    files = [
        p for p in SRC_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in DRAWING_EXTS
    ]
    return sorted(files, key=lambda p: p.name.lower())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--resume", help="续跑已有输出目录（跳过已完成的源文件）")
    args = ap.parse_args()

    targets = collect_targets()

    if args.resume:
        out_root = Path(args.resume)
        if not out_root.is_absolute():
            out_root = REPO_ROOT / out_root
        report_path = out_root / "e2e_report.json"
        if not report_path.is_file():
            raise SystemExit(f"续跑目录缺少 e2e_report.json: {report_path}")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        done_names = {r.get("source_name") for r in report.get("results", [])}
        work = out_root / "workspace"
        print(f"[续跑] {out_root} | 已完成 {len(done_names)}/{len(targets)}")
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_root = REPO_ROOT / "sandbox" / "e2e_full_library" / stamp
        work = out_root / "workspace"
        work.mkdir(parents=True, exist_ok=True)
        report: Dict[str, Any] = {
            "generated_at": datetime.now().isoformat(),
            "note": "全库拆分审核复跑：走到审核就停，未调用入库、未移动文件、未同步 Excel",
            "source_dir": str(SRC_DIR),
            "total": len(targets),
            "results": [],
        }
        report_path = out_root / "e2e_report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        done_names = set()

    print(f"输出目录: {out_root}")
    print(f"隔离工作库: {work / 'database' / 'e2e.db'}")
    print(f"待处理图纸: {len(targets)} 张（已完成 {len(done_names)} 张）\n")

    agent, db, lib_id = build_agent(work)

    todo = [p for p in targets if p.name not in done_names]
    for seq, src in enumerate(todo, 1):
        t0 = time.time()
        print(f"\n{'#'*70}\n[{seq}/{len(todo)}] 源文件: {src.name}")
        try:
            rec = run_one(agent, db, lib_id, src, out_root, len(report["results"]) + 1)
            rec["elapsed_sec"] = round(time.time() - t0, 1)
        except Exception as exc:  # 单张失败不影响整批
            rec = {
                "source_name": src.name,
                "source_path": str(src),
                "report_status": "EXCEPTION",
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc()[-3000:],
                "persisted_count": 0,
                "review_status_counts": {},
                "units": [],
                "elapsed_sec": round(time.time() - t0, 1),
            }
            print(f"  单张异常（已跳过继续）: {rec['error']}")
        report["results"].append(rec)
        report["generated_at"] = datetime.now().isoformat()
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  >>> 完成: {rec.get('report_status')} | 单元 {rec.get('persisted_count')} | "
              f"耗时 {rec['elapsed_sec']}s | 累计 {len(report['results'])}/{len(targets)}")

    summary: Dict[str, Any] = {
        "图纸数": len(report["results"]),
        "各图单元数": {r.get("source_name"): r.get("persisted_count") for r in report["results"]},
        "总单元数": sum(r.get("persisted_count") or 0 for r in report["results"]),
        "状态汇总": {},
        "异常图纸": [r.get("source_name") for r in report["results"] if r.get("report_status") == "EXCEPTION"],
    }
    for r in report["results"]:
        for st, n in (r.get("review_status_counts") or {}).items():
            summary["状态汇总"][st] = summary["状态汇总"].get(st, 0) + n
    report["summary"] = summary
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n{'='*70}\n全部处理完成，报告: {report_path}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
