"""前置检查的失败原因不能被脱敏成「输入内容格式不正确」。

现场：批量入库提示「#2：输入内容格式不正确，请检查后重试」，
而真实原因是业务中文（图组已入库 / 关联成员图号不一致 等）。
根因是 `confirm_admission` 里用 friendly_exception 把 ValueError 统一泛化了。
"""
from __future__ import annotations

from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "apps" / "desktop" / "views" / "workflow_actions.py"


def _blocked_append_line() -> str:
    for line in SOURCE.read_text(encoding="utf-8").splitlines():
        if "result['blocked'].append(" in line.replace(" ", ""):
            return line
    raise AssertionError("没有找到 blocked 追加语句，检查是否重构了")


def test_blocked_reason_keeps_business_chinese():
    line = _blocked_append_line()
    assert "describe_failure(" in line, "前置检查应保留业务原文，而不是走 friendly_exception"


def test_blocked_reason_does_not_use_friendly_exception():
    line = _blocked_append_line()
    assert "friendly_exception(" not in line
