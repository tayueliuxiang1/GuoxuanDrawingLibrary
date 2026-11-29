"""审校阻断清理 worker 的信号契约回归测试。

历史 bug：ReviewBlockedPurgeWorker 曾继承 FunctionWorker（progressed=Signal(str) 一参），
但 ReviewBlockedCleanupService.clear_all 的 progress_cb(pct, text) 是两参，
第一次进度回调即抛 TypeError 被吞成 failed，导致界面「清理审校阻断」按钮点了清不掉。
本测试锁定：进度两参、完成/失败信号正常，且真实走一遍两参回调不抛异常。
"""

from __future__ import annotations

import pytest

from apps.desktop.views.workers import ReviewBlockedPurgeWorker

pytest.importorskip("PySide6.QtCore")


class _FakeCleanupService:
    """模拟清理服务：progress_cb 严格按 (pct, text) 两参调用。"""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.progress_calls: list[tuple] = []

    def clear_all(self, library_id, *, expected_versions=None, progress_cb=None):
        progress_cb(0, "正在检查处理任务…")
        progress_cb(50, "正在隔离文件")
        progress_cb(100, "清理完成")
        if self.fail:
            raise RuntimeError("模拟清理失败")
        return {"deleted_records": 3, "purged_files": 2}


def _run_worker(service) -> dict:
    from PySide6.QtCore import QCoreApplication

    app = QCoreApplication.instance() or QCoreApplication([])
    worker = ReviewBlockedPurgeWorker(service, 1, {1: 1, 2: 1})
    result: dict = {"progress": [], "completed": {}, "failed": None}
    worker.progressed.connect(lambda pct, text: result["progress"].append((pct, text)))
    worker.completed.connect(lambda r: result["completed"].update(r or {}))
    worker.failed.connect(lambda msg: result.update(failed=msg))

    from PySide6.QtCore import QEventLoop
    loop = QEventLoop()

    def _done():
        loop.quit()

    worker.finished.connect(_done)
    worker.start()
    loop.exec()
    worker.wait(2000)
    return result


def test_progress_callback_is_two_arg_and_no_typeerror() -> None:
    service = _FakeCleanupService()
    result = _run_worker(service)

    assert result["failed"] is None, f"清理不应失败，实际: {result['failed']}"
    assert result["completed"] == {"deleted_records": 3, "purged_files": 2}
    assert result["progress"] == [
        (0, "正在检查处理任务…"),
        (50, "正在隔离文件"),
        (100, "清理完成"),
    ]


def test_service_exception_reaches_failed_signal() -> None:
    service = _FakeCleanupService(fail=True)
    result = _run_worker(service)

    assert result["completed"] == {}
    # friendly_exception 会按设计把内部异常脱敏成通用中文提示，此处只断言 failed 有值。
    assert result["failed"]
    assert "模拟清理失败" not in result["failed"]  # 内部异常明文不得泄漏到界面
