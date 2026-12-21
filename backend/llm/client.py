"""LLM 客户端 - 封装 OpenAI 兼容 API 调用"""

import inspect
import os
import json
import openai
from openai import AsyncOpenAI
from typing import AsyncGenerator, Optional, Union

from backend.core.model_config import (
    DEFAULT_MODEL_ALIAS,
    resolve_host_model,
)
from backend.core.runtime_config import load_runtime_config
from backend.llm import param_compat


MODEL_TRUNCATED_MESSAGE = "模型思考内容过长，输出达到上限被截断"


class ModelOutputTruncatedError(RuntimeError):
    """模型输出达到上限被截断（没有完整正文或工具调用）。"""


def _request_options(temperature: float, max_tokens: Optional[int]) -> dict:
    """组装模型请求的可选参数；默认不传 max_tokens，由模型服务按自身上限约束输出。"""
    options: dict = {"temperature": temperature}
    if max_tokens is not None:
        options["max_tokens"] = max_tokens
    return options


def _in_project_container() -> bool:
    return bool(os.getenv("INFINICORP_PROJECT_ID", "").strip())


def _error_text(exc: openai.APIStatusError) -> str:
    """上游错误响应的原文，用于判断是哪个参数被拒；取不到响应体时退回异常文字。"""
    response = getattr(exc, "response", None)
    try:
        body = response.text if response is not None else ""
    except Exception:
        body = ""
    return body or str(exc)


class LLMClient:
    """LLM 客户端，兼容 OpenAI 接口协议"""

    def __init__(self, model: str = None):
        # 宿主直连上游时用于记住「这个模型不接受哪个可选参数」；
        # 容器内的请求都经过网关，由网关处理，这里不重复处理。
        self._compat_key = None
        if _in_project_container():
            # 项目容器内只通过运行时私有配置连宿主网关，配置不进入容器环境变量。
            runtime = load_runtime_config()
            self.client = AsyncOpenAI(
                api_key=runtime["model_gateway_token"],
                base_url=runtime["model_gateway_url"],
            )
            self.model = model or runtime.get("model_alias") or DEFAULT_MODEL_ALIAS
        else:
            # 宿主进程（本地开发模式）直接按用户模型配置解析渠道与上游模型名。
            target = resolve_host_model(model)
            self.client = AsyncOpenAI(
                api_key=target.api_key or "not-needed",
                base_url=target.base_url,
            )
            self.model = target.model
            self._compat_key = param_compat.model_key(target.base_url, target.model)

    async def _create(self, **kwargs):
        """调用上游。宿主直连时，上游因 temperature 等可选参数返回 400，会去掉或改名后重试并记住。"""
        key = self._compat_key
        if key is None:
            return await self.client.chat.completions.create(**kwargs)
        kwargs = param_compat.apply_known(key, kwargs)
        applied: list[param_compat.Adjustment] = []
        while True:
            try:
                result = await self.client.chat.completions.create(**kwargs)
            except openai.APIStatusError as exc:
                adjustment = None
                if (
                    exc.status_code in param_compat.ADJUSTABLE_STATUSES
                    and len(applied) < param_compat.MAX_ADJUSTMENTS
                ):
                    adjustment = param_compat.next_adjustment(kwargs, _error_text(exc))
                if adjustment is None:
                    raise
                kwargs = param_compat.adjust(kwargs, adjustment)
                applied.append(adjustment)
                continue
            if applied:
                param_compat.remember(key, applied)
            return result

    async def chat(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
    ) -> str:
        """同步调用，返回完整回复"""
        response = await self._create(
            model=self.model,
            messages=messages,
            **_request_options(temperature, max_tokens),
        )
        choice = response.choices[0]
        if getattr(choice, "finish_reason", None) == "length":
            raise ModelOutputTruncatedError(MODEL_TRUNCATED_MESSAGE)
        return choice.message.content or ""

    async def chat_stream(
        self,
        messages: list[dict],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
    ) -> AsyncGenerator[str, None]:
        """流式调用，逐块返回回复"""
        stream = await self._create(
            model=self.model,
            messages=messages,
            stream=True,
            **_request_options(temperature, max_tokens),
        )
        finish_reason = None
        try:
            async for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                choice = choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason
                delta = getattr(choice, "delta", None)
                if delta is not None and delta.content:
                    yield delta.content
        finally:
            await self._close_stream(stream)
        if finish_reason == "length":
            raise ModelOutputTruncatedError(MODEL_TRUNCATED_MESSAGE)

    async def chat_with_tools(
        self,
        messages: list[dict],
        tools: list[dict],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
    ) -> Union[str, dict]:
        """
        带工具调用的对话

        Args:
            messages: 消息列表
            tools: 工具 schema 列表（OpenAI function calling 格式）
            temperature: 温度
            max_tokens: 最大 token 数

        Returns:
            如果有工具调用，返回 {"tool_calls": [...], "content": "..."}
            如果没有工具调用，返回普通文本
        """
        response = await self._create(
            model=self.model,
            messages=messages,
            tools=tools,
            **_request_options(temperature, max_tokens),
        )

        choice = response.choices[0]
        message = choice.message

        # 检查是否有工具调用
        if message.tool_calls:
            tool_calls = []
            for tc in message.tool_calls:
                # 保留原始 arguments 字符串（MiMo API 要求字符串格式）
                raw_args = tc.function.arguments or "{}"
                # 同时解析为 dict 供执行时使用
                parsed_args = self._parse_tool_arguments(raw_args)
                tool_calls.append({
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": parsed_args,
                        "_raw_arguments": raw_args,  # 保留原始字符串用于消息历史
                    },
                })
            return {
                "tool_calls": tool_calls,
                "content": message.content or "",
            }

        if getattr(choice, "finish_reason", None) == "length":
            raise ModelOutputTruncatedError(MODEL_TRUNCATED_MESSAGE)
        return message.content or ""

    async def chat_with_tools_stream(
        self,
        messages: list[dict],
        tools: list[dict],
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        on_text_delta=None,
    ) -> Union[str, dict]:
        """流式带工具调用对话：正文增量实时回调，返回与 chat_with_tools 相同结构。"""
        stream = await self._create(
            model=self.model,
            messages=messages,
            tools=tools,
            stream=True,
            **_request_options(temperature, max_tokens),
        )
        content_parts: list[str] = []
        tool_parts: dict[int, dict] = {}
        next_index = 0
        finish_reason = None
        try:
            async for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                choice = choices[0]
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue
                text = getattr(delta, "content", None)
                if text:
                    content_parts.append(text)
                    if on_text_delta is not None:
                        callback_result = on_text_delta(text)
                        if inspect.isawaitable(callback_result):
                            await callback_result
                delta_calls = getattr(delta, "tool_calls", None) or []
                for tc in delta_calls:
                    index = getattr(tc, "index", None)
                    if index is None:
                        index = next_index
                        next_index += 1
                    else:
                        next_index = max(next_index, index + 1)
                    entry = tool_parts.get(index)
                    if entry is None:
                        entry = {"id": None, "name": "", "arguments": ""}
                        tool_parts[index] = entry
                    call_id = getattr(tc, "id", None)
                    if call_id:
                        entry["id"] = call_id
                    function = getattr(tc, "function", None)
                    if function is not None:
                        name_piece = getattr(function, "name", None)
                        if name_piece:
                            entry["name"] += name_piece
                        arg_piece = getattr(function, "arguments", None)
                        if arg_piece:
                            entry["arguments"] += arg_piece
        finally:
            await self._close_stream(stream)

        content = "".join(content_parts)
        if tool_parts:
            tool_calls = []
            for index in sorted(tool_parts):
                entry = tool_parts[index]
                raw_args = entry["arguments"] or "{}"
                parsed_args = self._parse_tool_arguments(raw_args)
                tool_calls.append({
                    "id": entry["id"] or f"call_{index}",
                    "type": "function",
                    "function": {
                        "name": entry["name"],
                        "arguments": parsed_args,
                        "_raw_arguments": raw_args,
                    },
                })
            return {"tool_calls": tool_calls, "content": content}
        if finish_reason == "length":
            raise ModelOutputTruncatedError(MODEL_TRUNCATED_MESSAGE)
        return content

    @staticmethod
    async def _close_stream(stream) -> None:
        """安全关闭流对象，避免关闭异常掩盖原始错误。"""
        close = getattr(stream, "close", None)
        if not callable(close):
            close = getattr(stream, "aclose", None)
        if not callable(close):
            return
        try:
            close_result = close()
            if inspect.isawaitable(close_result):
                await close_result
        except Exception as exc:
            print(f"[LLM] 关闭流失败: {exc}")

    @staticmethod
    def _parse_tool_arguments(raw_args: str) -> dict:
        """
        解析工具调用参数，处理 LLM 可能返回的各种非标准格式。

        支持格式：
        - 标准 JSON: {"path": "."}
        - 字符串值内未转义的换行等控制字符
        - 代码块或说明文字包裹的 JSON
        - 尾随逗号
        - key=value: {path=.}
        - 混合格式: {path=".", content="hello"}
        """
        import re

        if not raw_args:
            return {}

        def try_load(text):
            """先严格解析，再允许字符串内的裸控制字符（如未转义换行）。"""
            for strict in (True, False):
                try:
                    result = json.loads(text, strict=strict)
                    if isinstance(result, dict):
                        return result
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
            return None

        # 1. 标准 JSON（含字符串值里未转义的换行）
        result = try_load(raw_args)
        if result is not None:
            return result

        # 2. 剥掉代码块或说明文字，取首尾花括号之间的内容
        start, end = raw_args.find("{"), raw_args.rfind("}")
        if start >= 0 and end > start:
            result = try_load(raw_args[start:end + 1])
            if result is not None:
                return result

        # 3. 将 key=value 格式转为 "key": "value"
        # 匹配 key=value 或 key="value" 或 key='value'
        def replace_kv(match):
            key = match.group(1)
            value = match.group(2)
            # 移除引号
            value = value.strip('"').strip("'")
            return f'"{key}": "{value}"'

        fixed = re.sub(r'(\w+)\s*=\s*("[^"]*"|\'[^\']*\'|[^,}]+)', replace_kv, raw_args)

        # 4. 确保被 {} 包裹
        if not fixed.startswith('{'):
            fixed = '{' + fixed
        if not fixed.endswith('}'):
            fixed = fixed + '}'

        # 5. 修复逗号分隔与尾随逗号
        fixed = re.sub(r'\}\s*,\s*\{', '},{', fixed)
        fixed = re.sub(r',\s*([}\]])', r'\1', fixed)

        # 6. 尝试解析修复后的内容
        result = try_load(fixed)
        if result is not None:
            return result

        # 7. 最后尝试：移除明显非 JSON 字符
        try:
            cleaned = re.sub(r'[^a-zA-Z0-9_{}":,.\s\-\'\"]', '', fixed)
            result = try_load(cleaned)
            if result is not None:
                return result
        except Exception:
            pass

        print(f"[LLM] 无法解析工具参数: {raw_args}")
        return {"_parse_error": raw_args}
