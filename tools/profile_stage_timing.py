# -*- coding: utf-8 -*-
"""阶段计时观测（零侵入）。

用包装器给 broker 阶段方法、AutoCAD / OCR / 拆分器关键调用计时，
输出各阶段 / 调用的 inclusive 与 exclusive 耗时，用于定位真实性能瓶颈。
不修改任何业务源码；所有 patch 仅在本次进程内生效。
"""
from __future__ import annotations

import functools
import json
import sys
import threading
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from modules.autocad_bridge import AcCoreConsoleRunner
from modules.dwg_splitter import DwgSplitter
from modules.ocr_engine import LocalOcrEngine
from modules.pdf_splitter import PdfSplitter
from tools.e2e_real_drawings_verify import SRC_DIR, build_agent, run_one

_tls = threading.local()
_lock = threading.Lock()
_records: dict = {}


def _stack():
    s = getattr(_tls, "stack", None)
    if s is None:
        s = []
        _tls.stack = s
    return s


def timed(name):
    """计时装饰器：inclusive=含子调用，exclusive=扣除子调用。"""
    def deco(orig):
        @functools.wraps(orig)
        def wrapper(*args, **kwargs):
            stack = _stack()
            t0 = time.perf_counter()
            stack.append({"name": name, "child": 0.0})
            try:
                return orig(*args, **kwargs)
            finally:
                dt = time.perf_counter() - t0
                frame = stack.pop()
                excl = dt - frame["child"]
                if stack:
                    stack[-1]["child"] += dt
                with _lock:
                    r = _records.setdefault(
                        name,
                        {"calls": 0, "inclusive_s": 0.0, "exclusive_s": 0.0, "max_s": 0.0},
                    )
                    r["calls"] += 1
                    r["inclusive_s"] += dt
                    r["exclusive_s"] += max(0.0, excl)
                    r["max_s"] = max(r["max_s"], dt)
        return wrapper
    return deco


def _reset():
    with _lock:
        _records.clear()


def _snapshot():
    with _lock:
        return {k: dict(v) for k, v in _records.items()}


def build_patches(agent) -> list:
    """构造所有计时 patch；方法缺失时跳过并记录。"""
    specs = [
        (agent.broker, "stage_s1_split_recognize", "S1_split_recognize"),
        (agent.broker, "commit_s2_final_outputs", "S3_commit_outputs"),
        (agent.reviewer, "review_batch", "S2_review"),
        (agent.reviewer, "verify_finalized_artifacts", "S3_verify_artifacts"),
        (AcCoreConsoleRunner, "inspect_and_export_dxf", "ACAD_inspect_export_dxf"),
        (AcCoreConsoleRunner, "split_dwg_by_handle_sets", "ACAD_split_handles"),
        (AcCoreConsoleRunner, "split_dwg_by_layout", "ACAD_split_layout"),
        (AcCoreConsoleRunner, "render_dwg_previews_batch", "ACAD_render_preview_batch"),
        (AcCoreConsoleRunner, "run_script", "ACAD_run_script"),
        (LocalOcrEngine, "recognize_crop_multiorientation", "OCR_multiorient"),
        (LocalOcrEngine, "recognize_image", "OCR_image"),
        (PdfSplitter, "split_file", "PDF_split_file"),
        (DwgSplitter, "split_file", "DWG_split_file"),
    ]
    patches, skipped = [], []
    for obj, attr, label in specs:
        orig = getattr(obj, attr, None)
        if orig is None:
            skipped.append(label)
            continue
        patches.append(patch.object(obj, attr, timed(label)(orig)))
    return patches, skipped


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", nargs="+", help="要测的源文件名（位于 2025年以前库）")
    args = ap.parse_args()

    if args.sources:
        targets = [SRC_DIR / s for s in args.sources]
    else:
        targets = [
            SRC_DIR / "DJ2106型材断面图纸 .dwg",
            SRC_DIR / "DJ2326型材图.pdf",
        ]
    targets = [t for t in targets if t.is_file()]
    if not targets:
        raise SystemExit("没有可测的源文件")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_root = REPO_ROOT / "sandbox" / "stage_timing" / stamp
    work = out_root / "workspace"
    work.mkdir(parents=True, exist_ok=True)
    agent, db, lib_id = build_agent(work)

    patches, skipped = build_patches(agent)
    out = {
        "generated_at": datetime.now().isoformat(),
        "skipped_patches": skipped,
        "sources": [t.name for t in targets],
        "per_source": {},
    }

    with ExitStack() as es:
        for p in patches:
            es.enter_context(p)
        for i, src in enumerate(targets, 1):
            _reset()
            t0 = time.perf_counter()
            rec = run_one(agent, db, lib_id, src, out_root, i)
            wall = time.perf_counter() - t0
            out["per_source"][src.name] = {
                "wall_s": round(wall, 2),
                "report_status": rec.get("report_status"),
                "units": rec.get("persisted_count"),
                "timings": _snapshot(),
            }
            (out_root / "timing_report.json").write_text(
                json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"[timing] {src.name}: wall={wall:.1f}s 已记录")

    print(f"\n报告: {out_root / 'timing_report.json'}")
    for name, data in out["per_source"].items():
        print(f"\n=== {name} | wall={data['wall_s']}s ===")
        ranked = sorted(
            data["timings"].items(), key=lambda kv: -kv[1]["inclusive_s"]
        )
        for k, v in ranked:
            print(
                f"  {k:28} calls={v['calls']:4d} "
                f"incl={v['inclusive_s']:7.1f}s excl={v['exclusive_s']:7.1f}s "
                f"max={v['max_s']:6.1f}s"
            )


if __name__ == "__main__":
    main()
