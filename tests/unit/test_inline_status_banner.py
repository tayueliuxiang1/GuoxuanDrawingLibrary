"""状态横幅：摘要单行、完整内容可展开。"""
from PySide6.QtWidgets import QApplication

from apps.desktop.widgets.inline_status_banner import InlineStatusBanner


def test_banner_keeps_full_text_and_short_summary():
    app = QApplication.instance() or QApplication([])
    banner = InlineStatusBanner()
    banner.setLevel("error")
    banner.setText(
        "发生了什么：入库失败\n原因：总账重号\n下一步：核对归属后重试"
        + "（这是一段很长的补充说明，用于验证超长内容会折叠进详情面板，不会把主界面撑破）" * 3
    )
    assert "入库失败" in banner.text()
    assert "总账重号" in banner.text()
    assert not banner._details_btn.isHidden()
    assert "<br" not in banner._full_text
    assert "原因：总账重号" in banner._label.text()
    assert "下一步：核对归属后重试" in banner._label.text()
    assert banner._label.wordWrap()
