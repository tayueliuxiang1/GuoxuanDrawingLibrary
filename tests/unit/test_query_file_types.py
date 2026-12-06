"""查询列表类别合并：替换后不能丢掉总账里原有的文件类别。"""
from apps.desktop.views.query_page import _merge_file_types


def test_merge_keeps_ledger_roles_after_replacing_one_file():
    # 与当前总账「图纸类别」列同口径：cad / pdf / 会签版
    assert _merge_file_types("dwg", "cad+pdf+会签") == "cad+pdf+会签版"
    assert _merge_file_types("会签", "dwg+pdf+会签") == "cad+pdf+会签版"


def test_merge_normalizes_order_and_empty_values():
    assert _merge_file_types("pdf+dwg", "") == "cad+pdf"
    assert _merge_file_types("", "") == ""
