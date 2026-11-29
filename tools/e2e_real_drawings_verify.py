"""真实翻车图纸端到端验证：导入→拆分→识别→独立审校（走到审核就停，不入库）。

对 DT2229 / DJ2106 DWG 和 DK2406 会签扫描 PDF 走 LocalFirstDrawingAgent 完整链路：
- 使用**隔离的临时 SQLite 库**，不污染工作库（主库刚清空，保持干净）；
- 不调用 AdmissionService.execute，不移动文件到 OfficialLibrary，不同步 Excel；
- 产物落 sandbox/e2e_real_drawings/<时间戳>/，采集每张的拆分数量、预览图、截面特写、
  宽高、材质、审校状态，输出 e2e_report.json 供肉眼核对。

运行：
    .venv/Scripts/python.exe tools/e2e_real_drawings_verify.py
"""

from __future__ import annotations

import json
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.agent import AgentTaskMode, AgentTaskRequest, LocalFirstDrawingAgent
from core.config import ConfigManager
from core.database import DatabaseManager
from core.sandbox_manager import SandboxManager
from core.security import SafetyGuard
from core.task_manager import TaskManager

SRC_DIR = Path(r"C:\Users\Administrator\Desktop\2025年以前库")
TARGETS = [
    SRC_DIR / "DT2229型材断面图纸.dwg",
    SRC_DIR / "DJ2106型材断面图纸 .dwg",
    SRC_DIR / "DK2406其他型材会签图纸.pdf",
]


def _extract_evidence(meta: Dict[str, Any]) -> Dict[str, Any]:
    ev = meta.get("recognition_evidence") or {}
    dims = ev.get("profile_dimensions") or {}
    sec = ev.get("section_preview") or {}
    return {
        "drawing_no_candidate": ev.get("top_candidate_no"),
        "material": ev.get("extracted_material"),
        "material_variants": ev.get("material_variants"),
        "material_conflict": ev.get("material_conflict"),
        "width_mm": dims.get("width_mm"),
        "height_mm": dims.get("height_mm"),
        "dimension_rule": dims.get("dimension_rule"),
        "section_preview_path": sec.get("path"),
        "section_verified": sec.get("verified"),
        "section_crop_bbox": sec.get("crop_bbox"),
        "integrity_ok": meta.get("integrity_ok"),
        "error_message": meta.get("error_message"),
        "is_frameless": meta.get("is_frameless"),
        "anomaly_flags": meta.get("anomaly_flags"),
    }


def build_agent(work: Path) -> LocalFirstDrawingAgent:
    cfg_mgr = ConfigManager()
    settings = cfg_mgr.settings
    settings.ai.prefer_deterministic_first = True
    db = DatabaseManager(work / "database" / "e2e.db", schema_path=REPO_ROOT / "database" / "schema.sql")
    db.initialize()
    task_mgr = TaskManager(db)
    sandbox = work / "sandbox"
    sandbox.mkdir(parents=True, exist_ok=True)
    for sub in ("runs", "PendingReview", "OfficialLibrary", "dwg_previews"):
        (sandbox / sub).mkdir(parents=True, exist_ok=True)
    (work / "production").mkdir(parents=True, exist_ok=True)
    (work / "golden_dataset").mkdir(parents=True, exist_ok=True)
    safety = SafetyGuard([work / "original_dataset", work / "golden_dataset"])
    sandbox_mgr = SandboxManager(sandbox, work / "production", work / "golden_dataset", db)
    lib_id = db.create_library("GX-E2E", "端到端验证库", str(work))
    agent = LocalFirstDrawingAgent(
        settings=settings, db=db, task_manager=task_mgr,
        sandbox_manager=sandbox_mgr, safety_guard=safety,
    )
    return agent, db, lib_id


def run_one(agent: LocalFirstDrawingAgent, db: DatabaseManager, lib_id: int,
            src: Path, out_root: Path, idx: int) -> Dict[str, Any]:
    print(f"\n{'='*70}\n[{idx}] 源文件: {src.name} ({src.stat().st_size if src.exists() else 0} 字节)")
    record: Dict[str, Any] = {
        "source_name": src.name,
        "source_path": str(src),
        "source_exists": src.exists(),
        "source_size": src.stat().st_size if src.exists() else 0,
    }
    if not src.exists():
        record["error"] = "源文件不存在"
        return record

    request = AgentTaskRequest(
        intent=f"导入并拆分识别 {src.name}，进入审核",
        input_paths=[str(src)],
        library_id=lib_id,
        source_name=src.name,
        mode=AgentTaskMode.LOCAL_FIRST,
        idempotency_key=f"e2e-{idx}-{uuid.uuid4().hex[:8]}",
        actor="e2e_verify",
        allow_network_llm=False,
    )
    report = agent.run(request)

    record["report_status"] = getattr(report, "status", None)
    record["error_code"] = getattr(report, "error_code", None)
    record["error_message"] = getattr(report, "error_message", None)
    persisted = list(getattr(report, "persisted_drawing_ids", []) or [])
    record["persisted_count"] = len(persisted)
    record["persisted_ids"] = persisted

    units: List[Dict[str, Any]] = []
    with db.connect() as conn:
        for did in persisted:
            row = conn.execute("SELECT * FROM drawings WHERE id=?", (did,)).fetchone()
            if not row:
                continue
            d = dict(row)
            meta = {}
            try:
                meta = json.loads(d.get("metadata_json") or "{}")
            except Exception:
                pass
            ev = _extract_evidence(meta)
            # 收集预览图（section_image_path）与派生 DWG/PDF 的实际落盘情况
            thumb = d.get("section_image_path") or ""
            derived = d.get("derived_file_path") or ""
            sec_path = ev.get("section_preview_path") or ""
            units.append({
                "id": d["id"],
                "drawing_no": d.get("drawing_no"),
                "review_status": d.get("review_status"),
                "admission_status": d.get("admission_status"),
                "split_location": d.get("layout_or_page"),
                "file_format": d.get("file_format"),
                "thumbnail": thumb,
                "thumbnail_exists": bool(thumb) and Path(thumb).is_file(),
                "derived": derived,
                "derived_exists": bool(derived) and Path(derived).is_file(),
                **ev,
                "section_path_exists": bool(sec_path) and Path(sec_path).is_file(),
            })
    record["units"] = units
    status_counts: Dict[str, int] = {}
    for u in units:
        status_counts[u["review_status"]] = status_counts.get(u["review_status"], 0) + 1
    record["review_status_counts"] = status_counts

    print(f"  状态: {record['report_status']} | 单元数: {len(units)} | 状态分布: {status_counts}")
    for u in units:
        print(f"    - #{u['id']} {u['review_status']:16} 宽×高={u['width_mm']}×{u['height_mm']} "
              f"材质={u['material']} 预览={'有' if u['thumbnail_exists'] else '无'} "
              f"截面={'有' if u['section_path_exists'] else '无'}")
    return record


def main() -> None:
    stamp = __import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S")
    out_root = REPO_ROOT / "sandbox" / "e2e_real_drawings" / stamp
    work = out_root / "workspace"
    work.mkdir(parents=True, exist_ok=True)
    print(f"输出目录: {out_root}")
    print(f"隔离工作库: {work / 'database' / 'e2e.db'}")

    agent, db, lib_id = build_agent(work)
    results = [run_one(agent, db, lib_id, src, out_root, i) for i, src in enumerate(TARGETS, 1)]

    report = {
        "generated_at": __import__("datetime").datetime.now().isoformat(),
        "note": "走到审核就停：未调用入库、未移动文件到 OfficialLibrary、未同步 Excel",
        "output_root": str(out_root),
        "results": results,
    }
    report_path = out_root / "e2e_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{'='*70}\n报告已写入: {report_path}")
    print(json.dumps({
        "图纸数": len(results),
        "各图单元数": {r["source_name"]: r.get("persisted_count") for r in results},
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
