"""失败提示的三段式呈现测试。"""
from apps.desktop.error_display import explain_failure


def test_duplicate_ledger_error_explains_what_why_and_next():
    text = explain_failure("同图号在总账中存在多条记录，无法判断归属")
    assert "发生了什么" in text
    assert "原因" in text
    assert "下一步" in text
    assert "当前总账" in text


def test_rule_conflict_error_keeps_plain_next_step():
    text = explain_failure("材质与总账不一致：MAT-001", next_step="核对材质后重试")
    assert "核对材质后重试" in text
    assert "MAT-001" in text


def test_no_old_version_does_not_get_misread_as_duplicate_ledger():
    text = explain_failure(
        "没有同类别旧版本，不能替换；若普通入库提示总账存在多条同图号记录，请先确认归属"
    )
    assert "没有可替换的旧版本" in text
    assert "新增角色" in text
    assert "同一图号在总账中存在多行" not in text


def test_ledger_row_replacement_needs_unique_mould_number():
    text = explain_failure("替换需要唯一同模具编号的原总账行，不追加或猜测目标")
    assert "不是唯一一行" in text
    assert "重新导入索引" in text
    assert "原 Excel 总账无法在当前状态下安全写回" not in text


def test_dispimg_internal_id_is_hidden_from_summary():
    text = explain_failure(
        '总账旧单元格内容变化，禁止写回（Sheet1!R3C5: \'=DISPIMG("ID_1F8AA25B",1)\'）'
    )
    assert "ID_1F8AA25B" not in text
    assert "DISPIMG(截面图)" in text
    assert "截面图单元格" in text
    assert "关闭 Excel 后重新导入当前总账" in text


def test_error_text_never_leaks_html_entities():
    text = explain_failure("单元格 &#x27;=&DISPIMG(&quot;X&quot;) 内容变化，禁止写回")
    assert "&#x27;" not in text
    assert "&quot;" not in text
    assert "禁止写回" in text
