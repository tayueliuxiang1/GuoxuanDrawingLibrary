"""总账私有图片流闸门：插图引起的 WPS 流变化必须放行，丢流必须拦。

现场背景（2026-11-30）：测试机只装 WPS、没有 Excel，向一张本来没有图片的总账插入
第一张截面图后，WPS 新建/改写 ETCellImageData、ETExtData，旧闸门把整批入库判成
「总账旧图片索引或工作表变化，禁止写回」，2 组全失败。
"""
from __future__ import annotations

import pytest

from modules.ledger_admission import (
    _cell_business_equal, _cell_change_allowed_for_guard, classify_stream_change,
)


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
    assert diff["lost"] == []
    assert "ETCellImageData=300B" in diff["detail"]


def test_wps_stream_rewrite_with_identical_picture_manifest_is_accepted():
    """WPS 保存会重写私有流字节；真实图片清单不变时必须放行。"""
    diff = {"same": True, "before_count": 2, "after_count": 2, "missing": [], "added": []}
    allowed, result = classify_stream_change(
        {"ETCellImageData": b"a" * 10, "ETExtData": b"meta-a"},
        {"ETCellImageData": b"b" * 10, "ETExtData": b"meta-b"}, False,
        picture_manifest_diff=diff,
    )
    assert allowed is True
    assert result["rewritten"] == ["ETCellImageData", "ETExtData"]
    assert result["picture_manifest"] is diff


def test_stream_change_with_lost_picture_is_rejected():
    """真实图片清单丢失时，即使改写流也不能放行。"""
    diff = {"same": False, "before_count": 2, "after_count": 1,
            "missing": ["dispimg:R3C5:abc"], "added": []}
    allowed, result = classify_stream_change(
        {"ETExtData": b"old"}, {"ETExtData": b"new-bytes"}, False,
        picture_manifest_diff=diff,
    )
    assert allowed is False
    assert diff["missing"] == ["dispimg:R3C5:abc"]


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


def test_wps_cell_normalization_is_not_treated_as_data_loss():
    """WPS 保存会把带格式空格归一成真空白、100.0 归一成 100。"""
    assert _cell_business_equal((6, "", None), (0, "", None))
    assert _cell_business_equal((2, 100.0, None), (2, 100, None))
    assert _cell_business_equal((1, " AP-DJ2413 ", None), (1, "AP-DJ2413", None))


def test_real_cell_content_change_is_still_detected():
    assert not _cell_business_equal((1, "6061", None), (1, "6063", None))
    assert not _cell_business_equal((6, "", None), (1, "S", None))
    assert not _cell_business_equal((1, "001", None), (2, 1, None))
    # WPS 重写 DISPIMG 内部 ID 不应误判为业务内容变化；真实图片变化由图片清单闸门负责。
    assert _cell_business_equal(
        (1, '=DISPIMG("ID_OLD",1)', None), (1, '=DISPIMG("ID_NEW",1)', None)
    )
    # 截面图列：公式被 WPS 读回数字缓存时放行，真实图片由图片清单闸门校验。
    assert _cell_change_allowed_for_guard(4, (1, '=DISPIMG("ID",1)', None), (2, 29, None))
    assert not _cell_change_allowed_for_guard(3, (1, "AL6061-T6", None), (1, "6063-T5", None))
