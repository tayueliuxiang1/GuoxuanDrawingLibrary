"""面向用户的业务异常：消息本身已是清晰、可直接展示的中文提示。

用途：区分两类 ValueError——
- 程序内部的技术性 ValueError（如 int("abc")）：展示层按类型脱敏，
  避免英文异常正文/路径泄漏到界面；
- 业务层主动抛出、已写好中文原因的 ValueError：继承本类标注，
  展示层透传其消息（仍经一次纯文本脱敏，防止夹带技术串）。

这样既不牺牲错误脱敏，也不会把"图组已在确认后发生变化"这类真实原因
错误地显示成"输入内容格式不正确"。
"""
from __future__ import annotations


class UserFacingError(ValueError):
    """消息已面向用户、可直接展示的业务错误。"""

    pass


class UserFacingFileExistsError(UserFacingError, FileExistsError):
    """目标文件重名类业务错误。

    调用方（含既有测试）按 `FileExistsError` 捕获，展示层按
    `UserFacingError` 直通中文原文；否则「整组停止：文件名冲突 X.dwg，
    请改用替换已有版本」会被压成「处理失败，请重试」。
    """

    pass
