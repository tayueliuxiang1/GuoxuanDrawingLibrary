"""DJ2231 同源同号新旧版择优真实链路验证（隔离沙箱，走到审核就停）。

对 DJ2231型材图纸20230404.dwg 走 LocalFirstDrawingAgent 完整 S0-S4 链路，
验证 XL-DJ2231-01 新旧两版不再双双 review_blocked：
  * 新版（带 ▲变更符号、签署 2023-04-12）保留 auto_confirmed；
  * 旧版（签署 2022-11-23）转 suspected_void，不参与 S2 重号分组。

隔离：临时 SQLite 库，不污染主库；不入库、不移动文件、不同步 Excel。
产物落 sandbox/dj2231_version_pref/<时间戳>/。

运行：
    .venv/Scripts/python.exe tools/verify_dj2231_version_preference.py
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.agent import AgentTaskMode, AgentTaskRequest, LocalFirstDrawingAgent
from core.config import ConfigManager
from core.database import DatabaseManager
from core.sandbox_manager import SandboxManager
from core.security import SafetyGuard
from core.task_manager import TaskManager

SRC = Path(r"C:\Users\Administrator\Desktop\2025年以前库\DJ2231型材图纸20230404.dwg")


def build_agent(work: Path):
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
    lib_id = db.create_library("GX-DJ2231-PREF", "DJ2231择优验证库", str(work))
    agent = LocalFirstDrawingAgent(
        settings=settings, db=db, task_manager=task_mgr,
        sandbox_manager=sandbox_mgr, safety_guard=safety,
    )
    return agent, db, lib_id


def main() -> None:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_root = REPO_ROOT / "sandbox" / "dj2231_version_pref" / stamp
    work = out_root / "workspace"
    work.mkdir(parents=True, exist_ok=True)
    print(f"输出目录: {out_root}")

    if not SRC.exists():
        print(f"源文件不存在: {SRC}")
        return

    agent, db, lib_id = build_agent(work)
    request = AgentTaskRequest(
        intent=f"导入并拆分识别 {SRC.name}，验证新旧版择优",
        input_paths=[str(SRC)],
        library_id=lib_id,
        source_name=SRC.name,
        mode=AgentTaskMode.LOCAL_FIRST,
        idempotency_key=f"dj2231-pref-{uuid.uuid4().hex[:8]}",
        actor="dj2231_version_pref_verify",
        allow_network_llm=False,
    )
    report = agent.run(request)

    result: Dict[str, Any] = {
        "generated_at": datetime.now().isoformat(),
        "note": "走到审核就停：未调用入库、未移动文件、未同步 Excel",
        "source": str(SRC),
        "report_status": getattr(report, "status", None),
        "error_message": getattr(report, "error_message", None),
        "output_root": str(out_root),
        "units": [],
    }

    persisted = list(getattr(report, "persisted_drawing_ids", []) or [])
    with db.connect() as conn:
        for did in persisted:
            row = conn.execute("SELECT * FROM drawings WHERE id=?", (did,)).fetchone()
            if not row:
                continue
            d = dict(row)
            meta: Dict[str, Any] = {}
            try:
                meta = json.loads(d.get("metadata_json") or "{}")
            except Exception:
                pass
            ev = meta.get("recognition_evidence") or {}
            result["units"].append({
                "id": d["id"],
                "unit_id": d.get("unit_id"),
                "drawing_no": d.get("drawing_no"),
                "review_status": d.get("review_status"),
                "admission_status": d.get("admission_status"),
                "void_status": meta.get("void_status"),
                "split_location": d.get("layout_or_page"),
                "top_candidate_no": ev.get("top_candidate_no"),
                "anomaly_flags": meta.get("anomaly_flags"),
                "version_preference": ev.get("version_preference"),
                "void_evidence": meta.get("void_evidence"),
            })

    counts: Dict[str, int] = {}
    for u in result["units"]:
        counts[u["review_status"]] = counts.get(u["review_status"], 0) + 1
    result["review_status_counts"] = counts

    # 重点核对两张 -01
    dj01 = [
        u for u in result["units"]
        if "DJ2231-01" in (u.get("top_candidate_no") or "") or "DJ2231-01" in (u.get("drawing_no") or "")
    ]
    result["dj01_units"] = dj01
    has_blocked = any(u["review_status"] == "review_blocked" for u in dj01)
    has_preferred = any(
        (u.get("version_preference") or {}).get("role") == "preferred_newer" for u in dj01
    )
    has_superseded = any(u.get("void_status") == "suspected_void" for u in dj01)
    result["verdict"] = {
        "dj01_still_blocked": has_blocked,
        "dj01_has_preferred_newer": has_preferred,
        "dj01_has_suspected_void_old": has_superseded,
        "pass": (not has_blocked) and has_preferred and has_superseded,
    }

    report_path = out_root / "dj2231_pref_report.json"
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n报告状态: {result['report_status']}")
    print(f"单元总数: {len(result['units'])}  状态分布: {counts}")
    print(f"\n=== XL-DJ2231-01 新旧版核对 ===")
    for u in dj01:
        vp = u.get("version_preference") or {}
        print(f"  #{u['id']} {u['review_status']:16} void={u.get('void_status')} "
              f"role={vp.get('role')} date={(vp.get('signature_date'))} "
              f"flags={u.get('anomaly_flags')}")
    print(f"\n验收结论: {result['verdict']}")
    print(f"报告已写入: {report_path}")


if __name__ == "__main__":
    main()
