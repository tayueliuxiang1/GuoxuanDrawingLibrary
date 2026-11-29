r"""勾选批量入库后台执行体（BatchAdmissionService）测试。

用户反馈的两件事在这里各锁一条：
1. 入库失败曾经统一显示"输入内容格式不正确"，看不出到底哪一条规则没过；
2. 单组失败不能中断整批，但遇到"恢复未完成"必须立刻停。
"""

from __future__ import annotations

import json

import pytest

from core.admission import AdmissionRecoveryError
from core.admission_batch import BatchAdmissionService, describe_failure


class _FakeDB:
    """只实现 BatchAdmissionService 用到的三个方法。"""

    def __init__(self, records, raise_on=None):
        self.records = records          # id -> row
        self.raise_on = raise_on or {}  # id -> Exception
        self.approved = []

    def get_drawing(self, drawing_id):
        return self.records.get(int(drawing_id))

    def get_drawing_group(self, drawing_id):
        row = self.records.get(int(drawing_id))
        return [row] if row else []

    def approve_drawing_admission(self, drawing_id, **kwargs):
        exc = self.raise_on.get(int(drawing_id))
        if exc is not None:
            raise exc
        self.approved.append(int(drawing_id))


def _row(drawing_id, *, review_status="pending_review", version=1, void="valid", meta=None):
    return {
        "id": drawing_id,
        "drawing_no": f"GX-{drawing_id}",
        "review_status": review_status,
        "void_status": void,
        "version": version,
        "metadata_json": json.dumps(meta or {"integrity_ok": True}, ensure_ascii=False),
    }


def _service(db):
    return BatchAdmissionService(db, official_library_dir="X:/official", pending_review_dir="X:/pending")


def test_describe_failure_keeps_chinese_business_message() -> None:
    assert describe_failure(ValueError("正式库与暂存区必须是独立目录")) == "正式库与暂存区必须是独立目录"


def test_describe_failure_keeps_exception_type_for_english() -> None:
    text = describe_failure(FileNotFoundError(r"C:\app\x.db"))
    assert text.startswith("FileNotFoundError:")
    assert "x.db" in text


def test_approve_reports_real_reason_and_continues() -> None:
    """一条因"图号为空"失败，其余照常入库，失败原因必须是业务原文。"""
    records = {1: _row(1), 2: _row(2), 3: _row(3)}
    db = _FakeDB(records, raise_on={2: ValueError("图号不能为空，无法通过审核正式入库")})
    result = _service(db).approve([1, 2, 3], {1: 1, 2: 1, 3: 1})

    assert result["confirmed"] == 2
    assert db.approved == [1, 3]
    assert len(result["failures"]) == 1
    assert "#2" in result["failures"][0]
    assert "图号不能为空" in result["failures"][0]
    assert result["stopped"] is False


def test_approve_stops_on_recovery_error() -> None:
    records = {1: _row(1), 2: _row(2), 3: _row(3)}
    db = _FakeDB(records, raise_on={2: AdmissionRecoveryError("上次入库未完成")})
    result = _service(db).approve([1, 2, 3], {1: 1, 2: 1, 3: 1})

    assert result["stopped"] is True
    assert result["confirmed"] == 1
    # 恢复未完成之后不允许继续写第 3 条
    assert 3 not in db.approved


def test_approve_rejects_locked_member() -> None:
    """图组里含阻断成员时整组跳过，不写入任何文件。"""
    records = {1: _row(1, review_status="review_blocked")}
    db = _FakeDB(records)
    result = _service(db).approve([1], {1: 1})

    assert result["confirmed"] == 0
    assert db.approved == []
    assert "需单独核对" in result["failures"][0]


def test_approve_rejects_version_drift() -> None:
    records = {1: _row(1, version=5)}
    db = _FakeDB(records)
    result = _service(db).approve([1], {1: 1})

    assert result["confirmed"] == 0
    assert "重新检查" in result["failures"][0]


def test_progress_callback_reaches_last_step() -> None:
    records = {1: _row(1), 2: _row(2)}
    db = _FakeDB(records)
    seen = []
    _service(db).approve([1, 2], {1: 1, 2: 1}, progress_cb=lambda d, t, m: seen.append((d, t)))

    assert seen[0][1] == 2
    assert seen[-1] == (2, 2)


def test_empty_drawing_no_is_reported_actionably() -> None:
    """阻断退回的记录图号是空的，必须直接说"去填图号"而不是笼统的格式错误。"""
    records = {1: _row(1), 2: _row(2)}
    records[1]["drawing_no"] = ""
    records[2]["drawing_no"] = ""
    db = _FakeDB(records)

    result = _service(db).approve([1, 2], {1: 1, 2: 1})

    assert result["confirmed"] == 0
    assert db.approved == []
    reasons = {d["reason"] for d in result["failure_details"]}
    assert len(reasons) == 1, "整批同一原因应只出现一种，便于界面合并展示"
    reason = reasons.pop()
    assert "图号为空" in reason
    assert "填写图号" in reason


def test_duplicate_ids_are_approved_once() -> None:
    records = {1: _row(1)}
    db = _FakeDB(records)
    result = _service(db).approve([1, 1], {1: 1})
    assert result["confirmed"] == 1
    assert db.approved == [1]
