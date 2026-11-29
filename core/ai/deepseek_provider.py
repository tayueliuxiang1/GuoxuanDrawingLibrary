"""DeepSeek API Provider 实现。

遵循系统工作原则：
- 不允许为了完成任务而猜测图号
- 优先传递结构化数据与文字；仅需要视觉理解且配置支持视觉模型时传入局部截图
- 限制重试次数（max_retries <= 3），禁止无限重试
- 超出月度预算或 API 故障时返回可控降级结果，保证本地确定性任务继续运行
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from core.ai.base import AIProvider, AIRequest, AIResponse, TokenUsage
from core.ai.cost_tracker import CostTracker
from core.config import AIConfig


class DeepSeekProvider(AIProvider):
    """DeepSeek OpenAI-Compatible API 适配器。"""

    provider_name = "deepseek"

    def __init__(
        self,
        config: AIConfig,
        api_key: str,
        cost_tracker: Optional[CostTracker] = None,
    ) -> None:
        self.config = config
        self.api_key = (api_key or "").strip()
        self.cost_tracker = cost_tracker

    def _select_model(self, request_type: str) -> str:
        if request_type == "reasoner":
            return self.config.reasoner_model
        if request_type == "vision":
            return self.config.vision_model.strip() or self.config.text_model
        return self.config.text_model

    def validate_configuration(self) -> Dict[str, Any]:
        """检验 DeepSeek 接口配置完整性（绝不伪造真实 API 连通状态）。"""
        endpoint = f"{self.config.base_url.rstrip('/')}/chat/completions"
        has_key = bool(self.api_key)
        monthly_spend = self.cost_tracker.get_monthly_spend() if self.cost_tracker else 0.0
        remaining = (
            self.cost_tracker.remaining_budget()
            if self.cost_tracker
            else self.config.monthly_budget_usd
        )
        return {
            "provider": self.provider_name,
            "endpoint": endpoint,
            "api_key_configured": has_key,
            "text_model": self.config.text_model,
            "reasoner_model": self.config.reasoner_model,
            "vision_model": self.config.vision_model or "未配置（按需配置支持视觉的模型）",
            "monthly_budget_usd": self.config.monthly_budget_usd,
            "monthly_spend_usd": monthly_spend,
            "remaining_budget_usd": remaining,
            "max_retries": self.config.max_retries,
            "live_connectivity_verified": False if not has_key else None,
            "note": (
                "未检测到真实 API Key，仅完成接口结构与参数校验；本地确定性引擎可正常运行。"
                if not has_key
                else "已配置 API Key，可执行真实请求。"
            ),
        }

    def build_payload(self, request: AIRequest) -> Dict[str, Any]:
        """构造符合 DeepSeek Chat Completions 规范的请求体（文本与结构化上下文优先）。"""
        model = self._select_model(request.request_type)
        messages: List[Dict[str, Any]] = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})

        user_parts: List[str] = [request.prompt]
        if request.structured_context:
            ctx_json = json.dumps(request.structured_context, ensure_ascii=False, indent=2)
            user_parts.append(f"\n[结构化上下文]\n{ctx_json}")
        user_text = "\n".join(user_parts)

        if request.request_type == "vision" and request.local_image_paths and self.config.vision_model.strip():
            content_blocks: List[Dict[str, Any]] = [{"type": "text", "text": user_text}]
            for img_path in request.local_image_paths[:2]:
                p = Path(img_path)
                if p.is_file():
                    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                    ext = p.suffix.lstrip(".").lower() or "png"
                    content_blocks.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/{ext};base64,{b64}"},
                        }
                    )
            messages.append({"role": "user", "content": content_blocks})
        else:
            messages.append({"role": "user", "content": user_text})

        return {
            "model": model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }

    def complete(self, request: AIRequest) -> AIResponse:
        model = self._select_model(request.request_type)

        # 1. 未配置 API Key 时安全降级，不盲目联网报错中断任务
        if not self.api_key:
            msg = f"未检测到环境变量 {self.config.api_key_env} 中的 API Key，已安全降级为人工审核/确定性处理。"
            if self.cost_tracker:
                self.cost_tracker.record_usage(
                    task_id=request.task_id,
                    provider=self.provider_name,
                    model=model,
                    request_type=request.request_type,
                    prompt_tokens=0,
                    completion_tokens=0,
                    estimated_cost_usd=0.0,
                    status="fallback",
                    error_message=msg,
                )
            return AIResponse(
                ok=False,
                provider=self.provider_name,
                model=model,
                status="not_configured",
                error_message=msg,
                requires_human_review=True,
            )

        # 2. 月度预算硬拦截
        if self.cost_tracker and not self.cost_tracker.can_spend():
            msg = f"已触及月度预算上限 ${self.config.monthly_budget_usd:.2f}，拒绝继续调用外部 AI。"
            self.cost_tracker.record_usage(
                task_id=request.task_id,
                provider=self.provider_name,
                model=model,
                request_type=request.request_type,
                prompt_tokens=0,
                completion_tokens=0,
                estimated_cost_usd=0.0,
                status="budget_blocked",
                error_message=msg,
            )
            return AIResponse(
                ok=False,
                provider=self.provider_name,
                model=model,
                status="budget_blocked",
                error_message=msg,
                requires_human_review=True,
            )

        # 3. 有限重试请求（禁止无限重试）
        endpoint = f"{self.config.base_url.rstrip('/')}/chat/completions"
        payload = self.build_payload(request)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        last_error = ""
        attempts = max(1, int(self.config.max_retries) + 1)

        for attempt in range(attempts):
            try:
                with httpx.Client(timeout=self.config.timeout_seconds) as client:
                    resp = client.post(endpoint, headers=headers, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    content = (
                        data.get("choices", [{}])[0]
                        .get("message", {})
                        .get("content", "")
                    )
                    usage_raw = data.get("usage", {})
                    p_tok = int(usage_raw.get("prompt_tokens", 0))
                    c_tok = int(usage_raw.get("completion_tokens", 0))
                    cost = (
                        self.cost_tracker.estimate_cost(model, p_tok, c_tok)
                        if self.cost_tracker
                        else 0.0
                    )
                    if self.cost_tracker:
                        self.cost_tracker.record_usage(
                            task_id=request.task_id,
                            provider=self.provider_name,
                            model=model,
                            request_type=request.request_type,
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                            estimated_cost_usd=cost,
                            status="success",
                        )
                    return AIResponse(
                        ok=True,
                        provider=self.provider_name,
                        model=model,
                        content=content,
                        usage=TokenUsage(p_tok, c_tok, cost),
                        status="success",
                    )

                last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if resp.status_code not in (429, 500, 502, 503, 504):
                    break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"

            if attempt + 1 < attempts:
                time.sleep(min(2.0, 0.5 * (attempt + 1)))

        if self.cost_tracker:
            self.cost_tracker.record_usage(
                task_id=request.task_id,
                provider=self.provider_name,
                model=model,
                request_type=request.request_type,
                prompt_tokens=0,
                completion_tokens=0,
                estimated_cost_usd=0.0,
                status="failed",
                error_message=last_error,
            )

        return AIResponse(
            ok=False,
            provider=self.provider_name,
            model=model,
            status="fallback" if self.config.fallback_on_api_error else "failed",
            error_message=last_error,
            requires_human_review=True,
        )
