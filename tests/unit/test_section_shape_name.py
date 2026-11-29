"""截面图形名冲突（「新增截面图锚点验证失败」的根因）。

Excel 不阻止给新图形赋已存在的名字，但随后 `Shapes.Item(name)` 只会返回原来那个，
于是"保存后按名字回读锚点"校验到的是别的行，报锚点验证失败——实际图片位置是对的。
总账经过多轮增删行后行号会被复用，这种重名必然出现。
"""
from __future__ import annotations

import types

from modules.ledger_admission import _unique_shape_name


class _FakeShapes:
    def __init__(self, names):
        self._names = list(names)

    @property
    def Count(self):
        return len(self._names)

    def Item(self, index):
        return types.SimpleNamespace(Name=self._names[index - 1])


class _FakeSheet:
    def __init__(self, names):
        self.Shapes = _FakeShapes(names)


def test_returns_base_name_when_free():
    sheet = _FakeSheet(["Picture 1", "Picture 2"])
    assert _unique_shape_name(sheet, "GX_SECTION_521") == "GX_SECTION_521"


def test_appends_suffix_when_base_taken():
    sheet = _FakeSheet(["GX_SECTION_521"])
    assert _unique_shape_name(sheet, "GX_SECTION_521") == "GX_SECTION_521_2"


def test_skips_taken_suffixes():
    sheet = _FakeSheet(["GX_SECTION_521", "GX_SECTION_521_2", "GX_SECTION_521_3"])
    assert _unique_shape_name(sheet, "GX_SECTION_521") == "GX_SECTION_521_4"


def test_empty_sheet():
    sheet = _FakeSheet([])
    assert _unique_shape_name(sheet, "GX_SECTION_3") == "GX_SECTION_3"


def test_only_exact_base_counts_as_collision():
    """GX_SECTION_5_2 存在不影响 GX_SECTION_5 的可用性。"""
    sheet = _FakeSheet(["GX_SECTION_5_2"])
    assert _unique_shape_name(sheet, "GX_SECTION_5") == "GX_SECTION_5"
