"""模型推理输出截断与回复稳定性：不会把思考占满额度的空结果当正常回复。"""

from types import SimpleNamespace

import pytest

from backend.llm.client import (
    LLMClient,
    MODEL_TRUNCATED_MESSAGE,
    ModelOutputTruncatedError,
)


class FakeStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self):
        self._iterator = iter(self._chunks)
        return self

    async def __anext__(self):
        try:
            return next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration

    async def close(self):
        self.closed = True


class FakeCompletions:
    def __init__(self, *, stream=None, response=None):
        self.stream = stream
        self.response = response
        self.payloads = []

    async def create(self, **kwargs):
        self.payloads.append(kwargs)
        if kwargs.get("stream"):
            return self.stream
        return self.response


def make_client(*, stream=None, response=None):
    client = LLMClient()
    completions = FakeCompletions(stream=stream, response=response)
    client.client = SimpleNamespace(
        chat=SimpleNamespace(completions=completions),
    )
    return client, completions


def chunk(*, content=None, reasoning=None, tool_calls=None, finish_reason=None):
    delta = SimpleNamespace(
        content=content, reasoning_content=reasoning, tool_calls=tool_calls,
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)],
    )


def text_response(content):
    message = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


async def test_streaming_reasoning_only_truncation_is_reported_not_empty():
    """模型把输出额度都用在思考上时，用户看到明确的截断原因而不是空回复"""
    stream = FakeStream([
        chunk(reasoning="先仔细分析一下", finish_reason=None),
        chunk(finish_reason="length"),
    ])
    client, completions = make_client(stream=stream)

    with pytest.raises(ModelOutputTruncatedError) as excinfo:
        await client.chat_with_tools_stream(
            [{"role": "user", "content": "分析这个需求"}], [],
        )

    assert MODEL_TRUNCATED_MESSAGE in str(excinfo.value), excinfo.value
    assert "max_tokens" not in completions.payloads[0], (
        f"默认不额外限制输出上限，交给模型服务自身约束：{completions.payloads[0]}"
    )
    assert completions.payloads[0]["stream"] is True, completions.payloads[0]
    assert stream.closed, "截断后也要安全关闭上游流"


async def test_streaming_reply_emits_visible_text_deltas():
    """流式调用照常把正文增量交给进度展示，并在正常结束时返回全文"""
    stream = FakeStream([
        chunk(content="理解：", finish_reason=None),
        chunk(content="正在处理。", finish_reason="stop"),
    ])
    client, _ = make_client(stream=stream)
    deltas = []

    async def on_delta(text):
        deltas.append(text)

    result = await client.chat_with_tools_stream(
        [{"role": "user", "content": "你好"}], [], on_text_delta=on_delta,
    )

    assert result == "理解：正在处理。", result
    assert deltas == ["理解：", "正在处理。"], deltas
    assert stream.closed, stream.closed


async def test_streaming_tool_call_fragments_are_merged():
    """流式分片返回的工具调用能合并成完整参数并执行，不因分片丢内容"""
    stream = FakeStream([
        chunk(finish_reason=None),
        chunk(tool_calls=[SimpleNamespace(
            index=0, id="call-1",
            function=SimpleNamespace(name="shell_exec", arguments='{"command": '),
        )], finish_reason=None),
        chunk(tool_calls=[SimpleNamespace(
            index=0, id=None,
            function=SimpleNamespace(name=None, arguments='"ls"}'),
        )], finish_reason="tool_calls"),
    ])
    client, _ = make_client(stream=stream)
    tools = [{
        "type": "function",
        "function": {"name": "shell_exec", "parameters": {"type": "object"}},
    }]

    result = await client.chat_with_tools_stream(
        [{"role": "user", "content": "列文件"}], tools,
    )

    assert isinstance(result, dict), result
    assert len(result["tool_calls"]) == 1, result
    call = result["tool_calls"][0]
    assert call["id"] == "call-1", call
    assert call["function"]["name"] == "shell_exec", call
    assert call["function"]["arguments"] == {"command": "ls"}, call


async def test_non_streaming_length_truncation_raises():
    """非流式调用遇到输出截断时同样报明确原因，不会当成空回复"""
    response = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content="", tool_calls=None),
        finish_reason="length",
    )])
    client, completions = make_client(response=response)

    with pytest.raises(ModelOutputTruncatedError) as excinfo:
        await client.chat_with_tools(
            [{"role": "user", "content": "分析这个需求"}], [],
        )

    assert MODEL_TRUNCATED_MESSAGE in str(excinfo.value), excinfo.value
    assert "max_tokens" not in completions.payloads[0], completions.payloads[0]


async def test_explicit_max_tokens_is_forwarded_when_caller_sets_it():
    """调用方明确要求输出上限时，请求照常带上该字段"""
    client, completions = make_client(response=text_response("好的"))

    assert await client.chat_with_tools(
        [{"role": "user", "content": "你好"}], [], max_tokens=512,
    ) == "好的"
    assert completions.payloads[0]["max_tokens"] == 512, completions.payloads[0]


async def test_plain_chat_truncation_raises_and_normal_reply_returns():
    """普通对话遇到截断时明确报错，正常回复保持原样返回"""
    truncated, _ = make_client(response=SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content="半截"), finish_reason="length",
    )]))
    with pytest.raises(ModelOutputTruncatedError):
        await truncated.chat([{"role": "user", "content": "写长文"}])

    normal, completions = make_client(response=text_response("好的"))
    assert await normal.chat([{"role": "user", "content": "你好"}]) == "好的"
    assert "max_tokens" not in completions.payloads[0], completions.payloads[0]