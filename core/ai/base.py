"""独立 AI Provider 抽象契约。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0


@dataclass
class AIRequest:
    """面向工程图库场景的标准化 AI 请求对象。"""

    prompt: str
    system_prompt: str = ""
    request_type: str = "text"  # text | reasoner | vision
    structured_context: Dict[str, Any] = field(default_factory=dict)
    local_image_paths: List[str] = field(default_factory=list)
    temperature: float = 0.0
    max_tokens: int = 1024
    task_id: Optional[str] = None


@dataclass
class AIResponse:
    """标准化 AI 响应对象，支持故障降级与不确定性显式标注。"""

    ok: bool
    provider: str
    model: str
    content: str = ""
    parsed_json: Optional[Dict[str, Any]] = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    status: str = "success"  # success | not_configured | budget_blocked | failed | fallback
    error_message: str = ""
    requires_human_review: bool = False


class AIProvider(ABC):
    """抽象 AI 服务提供者基类。"""

    provider_name: str = "abstract"

    @abstractmethod
    def validate_configuration(self) -> Dict[str, Any]:
        """校验配置结构、接口可达性前置条件与预算状态（不伪造真实连通）。"""

    @abstractmethod
    def complete(self, request: AIRequest) -> AIResponse:
        """执行一次结构化推理/识别请求，禁止无限重试，异常时必须返回可控降级响应。"""
