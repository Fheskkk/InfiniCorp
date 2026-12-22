"""项目共享的 LLM 资源调用。

LLM 不再挂在某个智能体档案上：项目按全局模型配置调用模型（容器内经模型网关），
由项目每日调用预算统一计数。每次调用由黑板程序发起，提示词由 PromptAssembler
从黑板现场组装。
"""

from __future__ import annotations

import os
from typing import Optional

from backend.core.model_budget import BudgetedLLMClient
from backend.llm.client import LLMClient


def llm_disabled() -> bool:
    """离线开关（唯一读取点）：不发起真实模型请求，直接走可读兜底。"""
    return os.getenv("INFINICORP_DISABLE_LLM", "").lower() in (
        "1", "true", "yes", "on",
    )


class LLMResource:
    """一个项目内共享的模型调用入口（带预算与流式输出）。"""

    def __init__(self, runtime, client_factory=None):
        self.runtime = runtime
        self._client_factory = client_factory or LLMClient
        self._client: Optional[BudgetedLLMClient] = None

    def reset_client(self) -> None:
        """每次执行开始时重建客户端，确保运行中修改的模型配置下一次生效。"""
        self._client = None

    def client(self) -> BudgetedLLMClient:
        if self._client is None:
            inner = self._client_factory(model=None)
            self._client = BudgetedLLMClient(
                inner, self.runtime.budget, on_limit=self.runtime._mark_budget_limit,
            )
        return self._client

    @property
    def model(self) -> Optional[str]:
        return getattr(self.client(), "model", None)

    async def call_with_tools(
        self, messages: list[dict], tool_schemas: list[dict],
        on_text_delta=None,
    ):
        """调用模型；支持流式时使用流式，测试替身只有 chat_with_tools 时自动回退。"""
        client = self.client()
        stream_fn = getattr(client, "chat_with_tools_stream", None)
        if callable(stream_fn):
            return await stream_fn(
                messages, tool_schemas, on_text_delta=on_text_delta,
            )
        return await client.chat_with_tools(messages, tool_schemas)
