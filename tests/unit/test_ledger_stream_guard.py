"""总账私有图片流闸门：插图引起的 WPS 流变化必须放行，丢流必须拦。

现场背景（2026-11-30）：测试机只装 WPS、没有 Excel，向一张本来没有图片的总账插入
第一张截面图后，WPS 新建/改写 ETCellImageData、ETExtData，旧闸门把整批入库判成
「总账旧图片索引或工作表变化，禁止写回」，2 组全失败。
"""
from __future__ import annotations

import pytest

from modules.ledger_admission import classify_stream_change


def test_unchanged_streams_pass():
    allowed, diff = classify_stream_change({"ETExtData": b"a" * 10}, {"ETExtData": b"a" * 10}, False)
    assert allowed is True
    assert diff == {}


def test_picture_added_streams_are_accepted():
    """插图后 WPS 新增私有流：允许，并记录新增了哪个流。"""
    allowed, diff = classify_stream_change(
        {"ETExtData": b"old"},
        {"ETExtData": b"old", "ETCellImageData": b"img" * 100},
        True,
    )
    assert allowed is True
    assert diff["added"] == ["ETCellImageData"]
    assert "lost" not in diff
    assert "ETCellImageData=300B" in diff["detail"]


def test_stream_change_without_picture_is_rejected():
    """没动图片却出现流变化，说明保存过程改坏了东西，必须拒绝。"""
    allowed, diff = classify_stream_change({"ETExtData": b"old"}, {"ETExtData": b"new-bytes"}, False)
    assert allowed is False
    assert diff["rewritten"] == ["ETExtData"]


def test_lost_stream_is_rejected_even_when_picture_touched():
    """原有流消失 = 旧内嵌图可能被抹掉，即使本次插了图也不能放行。"""
    allowed, diff = classify_stream_change(
        {"ETExtData": b"old", "ETCellImageData": b"img"},
        {"ETExtData": b"old"},
        True,
    )
    assert allowed is False
    assert diff["lost"] == ["ETCellImageData"]


def test_empty_before_creating_first_stream():
    """原本没有任何私有流，插入首图后新建流：放行（本次现场的真实情形）。"""
    allowed, diff = classify_stream_change({}, {"ETExtData": b"x" * 674}, True)
    assert allowed is True
    assert diff["added"] == ["ETExtData"]
