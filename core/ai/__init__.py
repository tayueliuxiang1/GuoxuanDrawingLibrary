"""独立 AI Provider 接口与 DeepSeek 适配包。

核心原则：
1. 核心引擎仅依赖 AIProvider 抽象契约，不绑定特定大模型厂商。
2. Python 确定性逻辑优先；仅模糊图号或复杂图纸判断调用 AI。
3. 优先结构化数据与文本；需视觉理解时仅传入局部截图。
4. 严格记账与预算拦截（月度 10 美元），禁止无限重试，API 故障自动降级不阻断本地任务。
"""

from core.ai.base import AIProvider, AIRequest, AIResponse, TokenUsage
from core.ai.cost_tracker import CostTracker
from core.ai.deepseek_provider import DeepSeekProvider

__all__ = [
    "AIProvider",
    "AIRequest",
    "AIResponse",
    "TokenUsage",
    "CostTracker",
    "DeepSeekProvider",
]
