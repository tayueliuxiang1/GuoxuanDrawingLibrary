"""桌面端后台工作线程（复用现有 Agent 入口与当前总账引擎，避免阻塞 GUI 主线程）。"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional

from PySide6.QtCore import QThread, Signal

from core.agent import AgentExecutionReport, AgentTaskRequest, LocalFirstDrawingAgent
from core.database import DatabaseManager
from core.security import SafetyGuard
from modules.ledger_linker import import_and_link_ledger

from apps.desktop.error_display import friendly_exception


class FunctionWorker(QThread):
    """只在工作线程执行服务调用，所有界面处理通过信号回到 GUI 线程。"""
    completed=Signal(object)
    failed=Signal(str)
    progressed=Signal(str)

    def __init__(self,operation,parent=None):
        super().__init__(parent)
        self.operation=operation

    def run(self):
        try:self.completed.emit(self.operation(self.progressed.emit))
        except Exception as exc:self.failed.emit(friendly_exception(exc))


class DrawingProcessWorker(QThread):
    """在后台线程中执行 LocalFirstDrawingAgent.run(request)，并幂等将拆分产物置入 PendingReview 暂存区。"""

    completed = Signal(object)
    failed = Signal(str, list)
    file_started = Signal(int, int, str, int)    # current_idx (1-based), total_files, filename, completed_cnt
    file_completed = Signal(int, int, str, int)  # current_idx (1-based), total_files, filename, completed_cnt
    cancelled = Signal(object, int, int)         # last_or_aggregated_report, completed_cnt, skipped_cnt

    def __init__(
        self,
        agent: LocalFirstDrawingAgent,
        request: AgentTaskRequest,
        *,
        pending_review_dir: Optional[str | Path] = None,
        safety_guard: Optional[SafetyGuard] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.agent = agent
        self.request = request
        self.pending_review_dir = (
            Path(pending_review_dir).expanduser().resolve()
            if pending_review_dir
            else (self.agent.sandbox_manager.sandbox_dir / "PendingReview").resolve()
        )
        self.safety_guard = safety_guard or self.agent.safety_guard
        # 结果快照：供需要同步 join 的自动化路径直接取用，避免主线程靠事件泵等待信号落地
        self.result: Optional[object] = None
        self.error: Optional[str] = None
        self.error_paths: list = []
        self._cancel_requested: bool = False

    def request_cancel(self) -> None:
        """标记取消请求，当前正在处理的文件完成后安全停止后续文件。"""
        self._cancel_requested = True

    @property
    def is_cancel_requested(self) -> bool:
        return self._cancel_requested

    def run(self) -> None:
        paths = list(self.request.input_paths)
        total_files = len(paths)
        if total_files == 0:
            self.completed.emit(None)
            return

        completed_count = 0
        batch_run_id: Optional[str] = None
        aggregated_report: Optional[AgentExecutionReport] = None
        aggregated_units: list = []

        try:
            for idx, file_path in enumerate(paths):
                if self._cancel_requested:
                    break

                fname = Path(file_path).name
                self.file_started.emit(idx + 1, total_files, fname, completed_count)

                # 构建单个文件的 request
                single_req = AgentTaskRequest(
                    intent=f"{self.request.intent} [{idx + 1}/{total_files}]: {fname}",
                    input_paths=[file_path],
                    library_id=self.request.library_id,
                    source_name=self.request.source_name,
                    mode=self.request.mode,
                    allow_network_llm=self.request.allow_network_llm,
                )

                report = self.agent.run(single_req)
                if report is not None and getattr(report, "task_id", ""):
                    run_id = str(report.task_id)
                    # 先将该单文件产物 stage 到 pending_review
                    self.agent.db.stage_run_units_to_pending_review(
                        run_id,
                        self.pending_review_dir,
                        safety_guard=self.safety_guard,
                    )
                    if batch_run_id is None:
                        batch_run_id = run_id
                    else:
                        # 统一整批图纸的 agent_run_id 为 batch_run_id
                        with self.agent.db.connect() as conn:
                            conn.execute(
                                "UPDATE drawings SET agent_run_id = ? WHERE agent_run_id = ?",
                                (batch_run_id, run_id),
                            )

                    p_ids = list(getattr(report, "persisted_drawing_ids", []) or [])
                    aggregated_units.extend(p_ids)

                    if aggregated_report is None:
                        aggregated_report = report
                    else:
                        agg_summary = dict(getattr(aggregated_report, "m3_batch_summary", {}) or {})
                        rep_summary = dict(getattr(report, "m3_batch_summary", {}) or {})
                        agg_summary["total_units"] = int(agg_summary.get("total_units", 0)) + int(rep_summary.get("total_units", len(p_ids)))
                        agg_summary["source_files"] = int(agg_summary.get("source_files", 0)) + 1
                        agg_summary["blocked_count"] = int(agg_summary.get("blocked_count", 0)) + int(rep_summary.get("blocked_count", 0))
                        agg_summary["passable_count"] = int(agg_summary.get("passable_count", 0)) + int(rep_summary.get("passable_count", 0))
                        agg_units = list(agg_summary.get("units") or [])
                        rep_units = list(rep_summary.get("units") or [])
                        agg_summary["units"] = agg_units + rep_units
                        aggregated_report.m3_batch_summary = agg_summary

                        if isinstance(aggregated_report.review_verdict, dict) and isinstance(report.review_verdict, dict):
                            agg_uas = dict(aggregated_report.review_verdict.get("unit_audit_summary") or {})
                            rep_uas = dict(report.review_verdict.get("unit_audit_summary") or {})
                            for k in (
                                "total_units",
                                "auto_confirmed_count",
                                "pending_review_count",
                                "blocked_count",
                                "passable_count",
                                "corrupted_count",
                                "twin_primary_count",
                                "twin_shadow_count",
                                "cross_source_conflict_count",
                                "material_conflict_count",
                                "ocr_low_quality_count",
                                "frameless_uncertain_count",
                                "filtered_count",
                            ):
                                agg_uas[k] = int(agg_uas.get(k, 0)) + int(rep_uas.get(k, 0))
                            aggregated_report.review_verdict["unit_audit_summary"] = agg_uas
                            if "findings" in aggregated_report.review_verdict and "findings" in report.review_verdict:
                                aggregated_report.review_verdict["findings"] = list(aggregated_report.review_verdict.get("findings") or []) + list(report.review_verdict.get("findings") or [])
                            if "unit_verdicts" in aggregated_report.review_verdict and "unit_verdicts" in report.review_verdict:
                                agg_uv = dict(aggregated_report.review_verdict.get("unit_verdicts") or {})
                                agg_uv.update(dict(report.review_verdict.get("unit_verdicts") or {}))
                                aggregated_report.review_verdict["unit_verdicts"] = agg_uv

                        if report.status in ("failed", "partial_blocked", "needs_human_review"):
                            if aggregated_report.status == "completed":
                                aggregated_report.status = report.status
                        if report.error_message and not aggregated_report.error_message:
                            aggregated_report.error_message = report.error_message

                completed_count += 1
                self.file_completed.emit(idx + 1, total_files, fname, completed_count)

            if aggregated_report is not None:
                aggregated_report.task_id = batch_run_id or ""
                aggregated_report.persisted_drawing_ids = aggregated_units

            self.result = aggregated_report

            if self._cancel_requested:
                skipped_count = total_files - completed_count
                self.cancelled.emit(aggregated_report, completed_count, skipped_count)
            else:
                self.completed.emit(aggregated_report)

        except Exception as exc:
            self.error = friendly_exception(exc)
            self.error_paths = list(paths[completed_count:]) if completed_count < total_files else list(paths)
            self.failed.emit(
                self.error,
                self.error_paths,
            )


class CleanupWorker(QThread):
    """在后台线程中执行「删除所选」受控清理，避免隔离与哈希校验阻塞 GUI 主线程。

    只负责调用既有清理服务并回传结果；所有安全校验（版本比对、共享文件保护、
    OfficialLibrary 禁写）仍由 RejectedCleanupService 内部完成，本线程不做任何放宽。
    """

    progressed = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        service,
        library_id: int,
        ids: list,
        *,
        expected_versions: Optional[dict] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.library_id = int(library_id)
        self.ids = [int(i) for i in ids]
        self.expected_versions = dict(expected_versions or {})

    def run(self) -> None:
        try:
            result = self.service.clear_selected(
                self.library_id,
                list(self.ids),
                expected_versions=dict(self.expected_versions),
                progress_cb=lambda pct, msg: self.progressed.emit(int(pct), str(msg)),
            )
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(friendly_exception(exc))


class ReviewBlockedPurgeWorker(QThread):
    """在后台执行审校阻断清理（文件隔离 + 记录删除），避免阻塞 GUI 主线程。

    只调用注入的清理服务，本身不做任何状态放宽；结果与异常都通过信号回传。
    进度信号为 (pct:int, text:str)，与 ReviewBlockedCleanupService.clear_all 的
    ``progress_cb(pct, text)`` 及审核页 ``_on_cleanup_progress(pct, text)`` 一致。
    早期版本误继承 FunctionWorker（progressed 为 1 参 Signal(str)），第一次进度
    回调即抛 TypeError 被吞成 failed，导致按钮点了清不掉——勿再改回。
    """

    progressed = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, service, library_id: int, expected_versions: Dict[int, int], parent=None):
        super().__init__(parent)
        self.service = service
        self.library_id = int(library_id)
        self.expected_versions = dict(expected_versions or {})

    def run(self) -> None:
        try:
            result = self.service.clear_all(
                self.library_id,
                expected_versions=dict(self.expected_versions),
                progress_cb=lambda pct, msg: self.progressed.emit(int(pct), str(msg)),
            )
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(friendly_exception(exc))


class BlockedRequeueWorker(QThread):
    """在后台把审校阻断记录退回待审，避免逐条更新阻塞 GUI 主线程。

    只调用注入的 BlockedRequeueService，线程本身不做任何状态放宽；
    进度信号为 (pct:int, text:str)，与审核页 ``_on_cleanup_progress`` 一致。
    """

    progressed = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, service, library_id: int, expected_versions: Dict[int, int], parent=None):
        super().__init__(parent)
        self.service = service
        self.library_id = int(library_id)
        self.expected_versions = dict(expected_versions or {})

    def run(self) -> None:
        try:
            result = self.service.requeue_all(
                self.library_id,
                expected_versions=dict(self.expected_versions),
                progress_cb=lambda pct, msg: self.progressed.emit(int(pct), str(msg)),
            )
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(friendly_exception(exc))


class BatchAdmissionWorker(QThread):
    """在后台执行「勾选确认」批量入库，避免逐组移文件/校验哈希时冻住界面。

    进度信号 (done:int, total:int, text:str)；异常一律交给 failed，
    单组失败由服务内部收集成 failures 返回，不会中断整批（除非遇到恢复未完成）。
    """

    progressed = Signal(int, int, str)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, service, ready_ids, versions, parent=None):
        super().__init__(parent)
        self.service = service
        self.ready_ids = [int(i) for i in ready_ids]
        self.versions = dict(versions or {})

    def run(self) -> None:
        try:
            result = self.service.approve(
                self.ready_ids,
                self.versions,
                progress_cb=lambda done, total, msg: self.progressed.emit(int(done), int(total), str(msg)),
            )
            self.completed.emit(result)
        except Exception as exc:
            self.failed.emit(friendly_exception(exc))


class VoidWorker(CleanupWorker):
    """Use the bounded progress worker with BatchVoidService; no file deletion."""

class LedgerImportWorker(QThread):
    """在后台线程中只读解析 Excel 当前总账并关联图库原始文件。"""

    progressed = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        db: DatabaseManager,
        excel_path: str,
        drawing_dir: str,
        assets_dir: str,
        library_id: Optional[int],
        safety_guard: Optional[SafetyGuard] = None,
        inspect_material: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.excel_path = excel_path
        self.drawing_dir = drawing_dir
        self.assets_dir = assets_dir
        self.library_id = library_id
        self.safety_guard = safety_guard
        self.inspect_material = inspect_material

    def run(self) -> None:
        try:
            res = import_and_link_ledger(
                self.db,
                self.excel_path,
                self.drawing_dir,
                assets_dir=self.assets_dir,
                library_id=self.library_id,
                safety_guard=self.safety_guard,
                inspect_material=self.inspect_material,
                progress_cb=lambda pct, msg: self.progressed.emit(int(pct), str(msg)),
            )
            self.completed.emit(res)
        except Exception as exc:
            self.failed.emit(friendly_exception(exc))


class CrossFillWorker(QThread):
    """「跨表补数」专用后台线程：源表构建、写入与全量核对均在子线程完成。

    - Windows 下子线程惰性调用 ``pythoncom.CoInitialize()``，退出时按引用计数释放；
      Excel 引擎内部仍会在 ``finally`` 中 ``app.quit()``，杜绝残留 EXCEL.EXE。
    - 输出文件由页面预先指向沙箱临时目录，绝不覆盖用户原报表。
    """

    progress = Signal(str)
    finished = Signal(dict)
    failed = Signal(str)

    def __init__(self, params: Dict, parent=None) -> None:
        super().__init__(parent)
        self.params = dict(params)
        self.result: Optional[dict] = None
        self.error: Optional[str] = None
        self._owns_com = False
        self._pythoncom = None

    def run(self) -> None:
        try:
            # COM 必须在真正使用 Excel 的子线程初始化；CSV/CI 环境无 pythoncom 也可正常跑。
            try:
                import pythoncom  # type: ignore

                self._pythoncom = pythoncom
                init_result = pythoncom.CoInitialize()
                self._owns_com = init_result is None
            except ImportError:
                self._pythoncom = None

            params = dict(self.params)
            if params.get("source_mode") == "library" and not params.get("library_records"):
                from core.query_repository import drawing_overviews, ledger_overviews

                db = params.get("db")
                library_id = params.get("library_id")
                if db is None or library_id is None:
                    raise ValueError("图库模式缺少数据库上下文")
                library_id = int(library_id)
                # 正式入库图纸先入列：重复图号时 first_seen 裁决天然优先采用图纸记录。
                records = list(drawing_overviews(db, library_id))
                if params.get("include_ledger_index"):
                    latest = next(
                        (
                            row
                            for row in db.list_ledger_imports()
                            if row.get("library_id") == library_id
                        ),
                        None,
                    )
                    if latest is not None:
                        ledger_rows = ledger_overviews(db, int(latest["id"]))
                        for row in ledger_rows:
                            rec = dict(row)
                            drawing_no = str(
                                rec.get("normalized_drawing_no") or rec.get("raw_drawing_no") or ""
                            ).strip()
                            if not drawing_no:
                                continue
                            rec["drawing_no"] = drawing_no
                            records.append(rec)
                        self.progress.emit(
                            f"已合并当前总账索引，当前源记录 {len(records)} 条（图纸优先）"
                        )
                params["library_records"] = records

            from core.excel_cross_fill import execute_cross_fill

            result = execute_cross_fill(params, progress_cb=self.progress.emit)
            self.result = result
            self.finished.emit(result)
        except Exception as exc:
            self.error = friendly_exception(exc)
            self.failed.emit(self.error)
        finally:
            if self._owns_com and self._pythoncom is not None:
                try:
                    self._pythoncom.CoUninitialize()
                except Exception:
                    pass
            self._owns_com = False
