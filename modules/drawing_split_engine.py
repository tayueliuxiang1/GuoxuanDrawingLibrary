"""统一工程图纸智能拆分调度引擎。

整合 DWG / DXF / PDF 拆分引擎、多来源图号识别、DeepSeek 冲突辅助、
沙箱运行隔离、失败样本保留、5 类标准化文件导出与 SQLite 入库登记。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.ai.base import AIProvider
from core.config import Settings
from core.hashing import sha256_file
from core.issue_labels import format_issue_description
from core.database import DatabaseManager
from core.sandbox_manager import SandboxManager
from core.security import SafetyGuard
from core.task_manager import TaskManager
from modules.dwg_splitter import DwgSplitter
from modules.dxf_splitter import DxfSplitter
from modules.ocr_engine import LocalOcrEngine
from modules.pdf_splitter import PdfSplitter
from modules.split_exporter import finalize_and_export_batch
from modules.split_models import SplitBatchResult, SplitDrawingUnit

SUPPORTED_EXTENSIONS = {".dwg", ".dxf", ".pdf"}


class DrawingSplitPipeline:
    """沙箱内执行的工程图纸智能拆分全流程引擎。"""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        task_manager: TaskManager,
        sandbox_manager: SandboxManager,
        safety_guard: SafetyGuard,
        ai_provider: Optional[AIProvider] = None,
        ocr_engine: Optional[LocalOcrEngine] = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.task_manager = task_manager
        self.sandbox_manager = sandbox_manager
        self.safety_guard = safety_guard
        self.ai_provider = ai_provider
        self.ocr_engine = ocr_engine or LocalOcrEngine()

        self.dwg_splitter = DwgSplitter(settings.autocad)
        self.dxf_splitter = DxfSplitter()
        self.pdf_splitter = PdfSplitter(ocr_engine=self.ocr_engine)

    def collect_input_files(self, inputs: List[str | Path]) -> List[Path]:
        files: List[Path] = []
        for raw in inputs:
            p = Path(raw)
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS:
                files.append(p.resolve())
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if child.is_file() and child.suffix.lower() in SUPPORTED_EXTENSIONS:
                        files.append(child.resolve())
        # 去重保持顺序
        seen = set()
        unique: List[Path] = []
        for f in files:
            if f not in seen:
                seen.add(f)
                unique.append(f)
        return unique

    def run_batch(
        self,
        inputs: List[str | Path],
        *,
        library_id: int,
        source_name: str = "sandbox_import",
        persist_to_db: bool = True,
        pending_review_dir: Optional[str | Path] = None,
    ) -> SplitBatchResult:
        """在 Sandbox 隔离目录下运行一次完整拆分、识别与导出流水线。"""
        task_id = self.task_manager.create_task(
            f"智能图纸拆分 ({source_name})",
            "split",
            library_id=library_id,
            user_prompt=f"处理 {len(inputs)} 个输入路径",
        )
        self.task_manager.start_task(task_id, "S0 准备沙箱工作区与输入清单")

        # 所有拆分产物必须严格落在 sandbox/runs/<task_id> 内，禁止写入正式目录或原始资料区
        run_dir = (self.sandbox_manager.sandbox_dir / "runs" / task_id).resolve()
        self.safety_guard.assert_writable(run_dir, operation="sandbox_split")
        run_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = run_dir / "_staging"
        staging_dir.mkdir(parents=True, exist_ok=True)

        files = self.collect_input_files(inputs)
        self.task_manager.add_step(
            task_id,
            1,
            "流水线前置检查员",
            skill_name="drawing-library-pipeline",
            tool_name="collect_input_files",
            status="completed",
            evidence={"input_files": [str(f) for f in files]},
            output_summary=f"识别到 {len(files)} 个待拆分工程文件",
        )

        all_units: List[SplitDrawingUnit] = []
        all_filtered: List[Dict[str, Any]] = []
        total = max(1, len(files))

        for idx, file_path in enumerate(files, start=1):
            ext = file_path.suffix.lower()
            self.task_manager.update_progress(
                task_id,
                10.0 + 70.0 * (idx - 1) / total,
                f"S1 正在拆分 ({idx}/{len(files)}): {file_path.name}",
            )
            try:
                if ext == ".dwg":
                    units, filtered = self.dwg_splitter.split_file(
                        file_path,
                        staging_dir,
                        ai_provider=self.ai_provider,
                        task_id=task_id,
                    )
                elif ext == ".dxf":
                    units, filtered = self.dxf_splitter.split_file(
                        file_path,
                        staging_dir,
                        ai_provider=self.ai_provider,
                        task_id=task_id,
                    )
                elif ext == ".pdf":
                    units, filtered = self.pdf_splitter.split_file(
                        file_path,
                        staging_dir,
                        ai_provider=self.ai_provider,
                        task_id=task_id,
                        progress_cb=lambda pct, msg, tid=task_id: self.task_manager.update_progress(
                            tid, 10.0 + 0.7 * float(pct), msg
                        ),
                    )
                else:
                    continue
            except Exception as exc:
                units = [
                    SplitDrawingUnit(
                        unit_id=f"u_{uuid.uuid4().hex[:10]}",
                        original_filename=file_path.name,
                        source_file=str(file_path),
                        source_sha256="",
                        split_location="PIPELINE_ERROR",
                        file_format=ext.lstrip("."),
                        anomaly_flags=["corrupted_file"],
                        review_status="pending_review",
                        integrity_ok=False,
                        error_message=f"{type(exc).__name__}: {exc}",
                    )
                ]
                filtered = []

            all_units.extend(units)
            all_filtered.extend(filtered)

            # 自动保留失败/损坏样本至 sandbox/failure_cases/
            for u in units:
                if not u.integrity_ok or "corrupted_file" in u.anomaly_flags:
                    self.sandbox_manager.record_failure_case(
                        f"split_fail_{u.unit_id}",
                        f"拆分失败/文件损坏: {u.original_filename}",
                        u.to_dict(),
                    )

        self.task_manager.update_progress(task_id, 85.0, "生成标准化清单、识别证据、异常与哈希文件")
        batch_result = finalize_and_export_batch(task_id, run_dir, all_units, all_filtered)

        self.task_manager.add_step(
            task_id,
            2,
            "图纸智能拆分引擎",
            skill_name="drawing-split",
            tool_name="Dwg/Dxf/PdfSplitter",
            status="completed",
            evidence={
                "units_count": len(batch_result.units),
                "anomalies_count": len(batch_result.anomalies),
                "filtered_count": len(batch_result.filtered_pages_or_layouts),
                "manifest_csv": batch_result.manifest_csv_path,
            },
            output_summary=(
                f"产出 {len(batch_result.units)} 份独立图纸单元，"
                f"过滤空白/非图纸项 {len(batch_result.filtered_pages_or_layouts)} 个，"
                f"异常/待审 {len(batch_result.anomalies)} 项"
            ),
        )

        # 写入 SQLite drawings 与 audit_issues（绝不自动登记未确认图号至正式图库）
        if persist_to_db:
            self.task_manager.update_progress(task_id, 92.0, "登记拆分台账与待审核证据至 SQLite")
            for u in batch_result.units:
                meta_payload = {
                    "unit_id": u.unit_id,
                    "original_filename": u.original_filename,
                    "candidates": [c.to_dict() for c in u.candidates],
                    "recognition_evidence": u.recognition_evidence,
                    "frame_bbox": u.frame_bbox.to_dict() if u.frame_bbox else None,
                    "title_block_bbox": u.title_block_bbox,
                    "preview_size": u.preview_size,
                    "frame_norm_bbox": u.frame_norm_bbox,
                    "title_norm_bbox": u.title_norm_bbox,
                    "anomaly_flags": u.anomaly_flags,
                    "is_void": u.is_void,
                    "void_status": u.void_status,
                    "void_evidence": u.void_evidence,
                    "is_frameless": u.is_frameless,
                    "is_duplicate": u.is_duplicate,
                    "integrity_ok": u.integrity_ok,
                    "error_message": u.error_message,
                    "sandbox_run_dir": str(run_dir),
                }
                # 注意：数据库中仅记录已确认图号；未确认则 drawing_no 保持为空字符串，严禁猜号自动入库
                db_id = self.db.add_drawing_record(
                    library_id=library_id,
                    source_name=source_name,
                    source_file_path=u.source_file,
                    source_sha256=u.source_sha256,
                    derived_file_path=u.output_file_path,
                    derived_sha256=u.output_sha256,
                    file_format=u.file_format,
                    layout_or_page=u.split_location,
                    drawing_no=u.confirmed_drawing_no,
                    drawing_title=u.drawing_title,
                    revision=u.revision,
                    recognition_confidence=u.confidence,
                    recognition_method=u.recognition_method,
                    review_status=u.review_status,
                    section_image_path=u.thumbnail_path,
                    metadata_json=json.dumps(meta_payload, ensure_ascii=False),
                    agent_run_id=task_id,
                    unit_id=u.unit_id,
                    void_status=u.void_status,
                    void_evidence_json=json.dumps(u.void_evidence, ensure_ascii=False)
                    if u.void_evidence
                    else None,
                )
                batch_result.db_drawing_ids.append(db_id)

                if u.anomaly_flags or not u.integrity_ok:
                    issue_type = u.anomaly_flags[0] if u.anomaly_flags else "corrupted_file"
                    severity = "critical" if not u.integrity_ok or "duplicate_no" in u.anomaly_flags else "warning"
                    self.db.add_audit_issue(
                        library_id=library_id,
                        task_id=task_id,
                        issue_type=issue_type,
                        severity=severity,
                        drawing_no=u.confirmed_drawing_no,
                        description=u.error_message or format_issue_description(
                            f"图纸 {u.original_filename} [{u.split_location}] 触发异常: {', '.join(u.anomaly_flags)}"
                        ),
                        evidence_json=json.dumps({"unit_id": u.unit_id, "flags": u.anomaly_flags}, ensure_ascii=False),
                    )

            target_pending_dir = (
                Path(pending_review_dir).expanduser().resolve()
                if pending_review_dir
                else (self.sandbox_manager.sandbox_dir / "PendingReview").resolve()
            )
            self.db.stage_run_units_to_pending_review(
                task_id,
                target_pending_dir,
                safety_guard=self.safety_guard,
            )

        self.task_manager.complete_task(
            task_id,
            f"拆分完成：{len(batch_result.units)} 份图纸，异常/待审 {len(batch_result.anomalies)} 项",
        )
        return batch_result
