"""换成不接受 temperature 等参数的模型后公司照常调用（假上游，不访问真实模型）"""
import json
from pathlib import Path

import httpx
import pytest
from openai import AsyncOpenAI

from backend.core import model_health
from backend.core.model_gateway import (
    create_model_gateway_app,
    load_token_secret,
    project_token,
)
from backend.llm import param_compat
from backend.llm.client import LLMClient

TEMPERATURE_BODY = {
    "error": {
        "message": "claude-sonnet-5-5 does not support non-default temperature",
        "type": "invalid_request_error",
    }
}
MAX_TOKENS_BODY = {
    "error": {
        "message": "Unsupported parameter: 'max_tokens' is not supported with this model. "
                   "Use 'max_completion_tokens' instead.",
        "type": "invalid_request_error", "param": "max_tokens", "code": "unsupported_parameter",
    }
}
TOO_LONG_BODY = {
    "error": {
        "message": "This model's maximum context length is 8192 tokens. "
                   "However, your messages resulted in 9000 tokens.",
        "type": "invalid_request_error", "code": "context_length_exceeded",
    }
}
OK_BODY = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
REQUEST = {
    "model": "default",
    "messages": [{"role": "user", "content": "你好"}],
    "temperature": 0.7,
    "max_tokens": 2048,
}


_OPEN_DBS: list = []


@pytest.fixture(autouse=True)
async def clean_memory(tmp_path, monkeypatch):
    """每条测试从「还没学到任何模型的限制」开始，状态文件写到各自的临时目录。"""
    param_compat.forget_all()
    monkeypatch.setattr(model_health, "DATA_ROOT", tmp_path)
    yield
    param_compat.forget_all()
    while _OPEN_DBS:  # 测试失败时也要关掉数据库连接，否则 pytest 汇总后进程退不出去
        await _OPEN_DBS.pop().close()


class Upstream:
    """假上游：记录收到的每个请求体，由 rule(payload) 决定回什么。"""

    def __init__(self, rule):
        self.rule = rule
        self.payloads: list[dict] = []

    async def __call__(self, request):
        payload = json.loads(request.content)
        self.payloads.append(payload)
        return self.rule(payload)


def json_response(status, body):
    return httpx.Response(status, json=body)


UPSTREAM_KEY = "upstream-key-123456"


async def _gateway_with_transport(
    tmp_path, transport, models=("claude-sonnet-5-5",),
    base_url="http://upstream.test/v1", api_key=UPSTREAM_KEY,
):
    """用任意传输层搭一个指向假上游的网关；数据库在测试结束时统一关闭。"""
    from backend.db.database import Database

    tmp_path.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "projects.db")
    _OPEN_DBS.append(db)
    await db.init_tables()
    await db.execute("INSERT INTO projects (id, name, description) VALUES ('project-a', '甲', '')")
    await db.commit()
    config_path = tmp_path / "model-config.json"
    config_path.write_text(json.dumps({
        "version": 1, "default_model": "m0",
        "channels": [{
            "id": "ch-test", "name": "测试渠道", "base_url": base_url,
            "api_key": api_key,
            "models": [
                {"id": f"m{index}", "name": name, "model": name}
                for index, name in enumerate(models)
            ],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    app = create_model_gateway_app(
        data_root=tmp_path, db=db, config_path=config_path, http_transport=transport,
    )
    token = project_token("project-a", load_token_secret(tmp_path))
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.test",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _gateway(tmp_path, upstream, **kwargs):
    return await _gateway_with_transport(tmp_path, httpx.MockTransport(upstream), **kwargs)


async def _call(gateway, **overrides):
    return await gateway.post("/v1/chat/completions", json={**REQUEST, **overrides})


def rejects_temperature(payload):
    if "temperature" in payload:
        return json_response(400, TEMPERATURE_BODY)
    return json_response(200, OK_BODY)


async def test_gateway_drops_rejected_temperature_and_remembers_the_model(tmp_path):
    """ 模型不接受 temperature 时请求照常成功：第一次自动去掉重试，之后直接不带"""
    upstream = Upstream(rejects_temperature)
    async with await _gateway(tmp_path, upstream) as gateway:
        first = await _call(gateway)
        assert first.status_code == 200, first.text
        assert [("temperature" in p) for p in upstream.payloads] == [True, False]

        second = await _call(gateway)
        assert second.status_code == 200, second.text
        assert len(upstream.payloads) == 3, "已经学会的模型不应再试错"
        assert "temperature" not in upstream.payloads[2]
        assert upstream.payloads[2]["max_tokens"] == 2048, "只去掉被拒的参数，其他参数保持不变"

        health = model_health.snapshot(tmp_path)
        assert health["visible"] is False and health["status"] == "ok", health


async def test_gateway_renames_max_tokens_for_models_that_want_max_completion_tokens(tmp_path):
    """ 要求用 max_completion_tokens 的模型（如 OpenAI 推理模型）照常成功"""
    def rule(payload):
        if "max_tokens" in payload:
            return json_response(400, MAX_TOKENS_BODY)
        return json_response(200, OK_BODY)

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway)
    assert response.status_code == 200, response.text
    retried = upstream.payloads[1]
    assert "max_tokens" not in retried
    assert retried["max_completion_tokens"] == 2048
    assert retried["temperature"] == 0.7


async def test_streaming_requests_are_adjusted_too(tmp_path):
    """ 流式请求被拒绝同样会自动调整，并把流原样转回"""
    sse = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'

    class SSEStream(httpx.AsyncByteStream):
        """真正的流式响应：内容在读取前不会被 httpx 预先读完。"""

        async def __aiter__(self):
            yield sse

    def rule(payload):
        if "temperature" in payload:
            return json_response(400, TEMPERATURE_BODY)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=SSEStream(),
        )

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway, stream=True)
    assert response.status_code == 200, response.text
    assert response.content == sse
    assert len(upstream.payloads) == 2 and "temperature" not in upstream.payloads[1]


async def test_what_was_learned_applies_only_to_that_model(tmp_path):
    """ 只对出问题的那个模型去掉参数，其他模型照常带 temperature"""
    def rule(payload):
        if payload["model"] == "claude-sonnet-5-5" and "temperature" in payload:
            return json_response(400, TEMPERATURE_BODY)
        return json_response(200, OK_BODY)

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream, models=("claude-sonnet-5-5", "gpt-4o")) as gateway:
        assert (await _call(gateway, model="m0")).status_code == 200
        assert (await _call(gateway, model="m1")).status_code == 200
    gpt_requests = [p for p in upstream.payloads if p["model"] == "gpt-4o"]
    assert len(gpt_requests) == 1
    assert gpt_requests[0]["temperature"] == 0.7


async def test_failed_retry_is_reported_and_not_remembered(tmp_path):
    """ 去掉参数后仍然失败：把最后的错误交回，不记住，页面照常提示真正的原因"""
    def rule(payload):
        if "temperature" in payload:
            return json_response(400, TEMPERATURE_BODY)
        return json_response(401, {"error": {"message": "Incorrect API key provided"}})

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway)
        assert response.status_code == 401, response.text
        await _call(gateway)
    assert [("temperature" in p) for p in upstream.payloads] == [True, False, True, False]
    status = model_health.snapshot(tmp_path)
    assert status["category"] == "auth_failed" and status["visible"] is True, status


async def test_unrelated_bad_requests_are_not_retried(tmp_path):
    """ 与可选参数无关的 400（如上下文太长）原样返回，不会多发请求"""
    upstream = Upstream(lambda payload: json_response(400, TOO_LONG_BODY))
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway)
    assert response.status_code == 400
    assert len(upstream.payloads) == 1


async def test_gateway_stops_when_the_same_complaint_remains(tmp_path):
    """ 去掉参数后上游仍然报同一个参数时不再重试，把错误原样交回，也不记住"""
    def rule(payload):
        return json_response(400, {"error": {"message": "Unsupported parameter: temperature"}})

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway)
        assert response.status_code == 400
        assert len(upstream.payloads) == 2, "去掉 temperature 后上游仍报错，不应继续重试"
        await _call(gateway)
    assert upstream.payloads[2].get("temperature") == 0.7, "没有成功的调整不能被记住"


async def test_gateway_never_adjusts_more_than_four_parameters(tmp_path):
    """ 上游一直点名各种参数时，最多调整四次，最后的错误原样交回，不无限重试"""
    def rule(payload):
        message = (
            "Unsupported parameter: temperature, top_p, presence_penalty, frequency_penalty, "
            "max_tokens. Use 'max_completion_tokens' instead."
        )
        return json_response(400, {"error": {"message": message}})

    upstream = Upstream(rule)
    request = {
        "temperature": 0.7, "top_p": 0.9, "presence_penalty": 0.1,
        "frequency_penalty": 0.1, "max_tokens": 2048,
    }
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway, **request)
    assert response.status_code == 400
    assert len(upstream.payloads) == 5, "首次请求加最多四次调整"
    assert "frequency_penalty" in upstream.payloads[-1], "超过上限后不再继续调整"


async def test_recheck_button_adjusts_like_real_calls(tmp_path, monkeypatch):
    """ 点「重新检测」时，模型只是不接受 temperature 就不应被误判为不可用"""
    upstream = Upstream(rejects_temperature)
    monkeypatch.setattr(model_health, "PROBE_TRANSPORT", httpx.MockTransport(upstream))
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "version": 1, "default_model": "m0",
        "channels": [{
            "id": "ch", "name": "渠道", "base_url": "http://upstream.test/v1", "api_key": "k-123456",
            "models": [{"id": "m0", "name": "claude-sonnet-5-5", "model": "claude-sonnet-5-5"}],
        }],
    }), encoding="utf-8")

    result = await model_health.probe(config_path=config, data_root=tmp_path)
    assert result["checked"] is True
    assert result["visible"] is False and result["status"] == "ok", result
    assert [("temperature" in p) for p in upstream.payloads] == [True, False]
    assert upstream.payloads[1]["tools"], "调整时不能丢掉工具定义"


def _host_client(upstream):
    client = LLMClient()
    client.client = AsyncOpenAI(
        api_key="k", base_url="http://upstream.test/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    return client


async def test_host_client_retries_without_rejected_temperature():
    """ 宿主直连模型时，同样会自动去掉被拒的 temperature"""
    upstream = Upstream(rejects_temperature)
    client = _host_client(upstream)
    assert await client.chat([{"role": "user", "content": "你好"}]) == "ok"
    assert [("temperature" in p) for p in upstream.payloads] == [True, False]
    assert await client.chat([{"role": "user", "content": "再来一次"}]) == "ok"
    assert len(upstream.payloads) == 3 and "temperature" not in upstream.payloads[2]
    assert "max_tokens" not in upstream.payloads[2], "默认不额外限制输出上限"
    assert upstream.payloads[2]["messages"] == [{"role": "user", "content": "再来一次"}]


async def test_host_client_renames_max_tokens_and_keeps_tools():
    """ 宿主直连的带工具调用也能改用 max_completion_tokens，且不丢工具定义"""
    def rule(payload):
        if "max_tokens" in payload:
            return json_response(400, MAX_TOKENS_BODY)
        return json_response(200, OK_BODY)

    upstream = Upstream(rule)
    client = _host_client(upstream)
    tools = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
    assert await client.chat_with_tools(
        [{"role": "user", "content": "你好"}], tools, max_tokens=2048,
    ) == "ok"
    retried = upstream.payloads[1]
    assert retried["max_completion_tokens"] == 2048 and "max_tokens" not in retried
    assert retried["tools"] == tools


async def test_host_client_does_not_hide_unrelated_errors():
    """ 与参数无关的 400 仍然原样抛出，不被吞掉"""
    from openai import BadRequestError

    upstream = Upstream(lambda payload: json_response(400, TOO_LONG_BODY))
    client = _host_client(upstream)
    with pytest.raises(BadRequestError):
        await client.chat([{"role": "user", "content": "你好"}])
    assert len(upstream.payloads) == 1


FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "llm_param_errors.json").read_text(encoding="utf-8")
)
FULL_PAYLOAD = {
    "model": "m", "messages": [{"role": "user", "content": "你好"}],
    "tools": [{"type": "function", "function": {"name": "t"}}],
    "temperature": 0.7, "top_p": 0.9, "presence_penalty": 0.1,
    "frequency_penalty": 0.1, "max_tokens": 2048,
}


@pytest.mark.unit
@pytest.mark.parametrize("case", FIXTURES, ids=lambda case: f"{case['id']}-{case['provider'][:28]}")
def test_real_world_error_bodies_are_recognized_correctly(case):
    """ 各家服务商真实的“不支持某参数”报错都能认出来；上下文超长、取值范围错误、工具不支持等不会被误处理"""
    adjustment = None
    if case["status"] in param_compat.ADJUSTABLE_STATUSES:
        adjustment = param_compat.next_adjustment(FULL_PAYLOAD, case["body"])
    where = f"{case['provider']} | {case['source_url']} | 实际判断: {adjustment}"
    if case["expected_fix"] == "rename":
        assert adjustment == ("max_tokens", "max_completion_tokens"), where
    elif case["expected_fix"] == "drop":
        assert adjustment is not None and adjustment[1] is None, where
        assert adjustment[0] in case["param"], where
    else:
        assert adjustment is None, where


@pytest.mark.unit
def test_echoed_request_in_error_body_is_not_mistaken_for_the_complaint():
    """ 报错里回显了用户的请求内容时，回显里的字样不会被当成上游的抱怨而去掉无关参数"""
    echo_body = json.dumps({"detail": [{
        "type": "value_error", "loc": ["body"], "msg": "Value error, prompt too long",
        "input": {"messages": [{"role": "user", "content": "what is the temperature? this is unsupported"}]},
    }]})
    assert param_compat.next_adjustment(FULL_PAYLOAD, echo_body) is None
    # 对照：同样的文字出现在说明字段里才会被认
    real_body = json.dumps({"detail": [{"msg": "Unsupported parameter: temperature"}]})
    assert param_compat.next_adjustment(FULL_PAYLOAD, real_body) == ("temperature", None)


@pytest.mark.unit
@pytest.mark.parametrize("echo_key", ["input", "ctx", "url", "request", "body"])
def test_every_kind_of_echoed_request_field_is_ignored(echo_key):
    """ 报错里无论用哪种字段回显请求内容（input、ctx、url、request、body），都不会影响判断"""
    body = json.dumps({"error": {
        "message": "Value error",
        echo_key: {"note": "temperature is unsupported here"},
    }})
    assert param_compat.next_adjustment(FULL_PAYLOAD, body) is None


@pytest.mark.unit
def test_max_tokens_is_only_renamed_when_upstream_names_the_replacement():
    """ 只有上游明确说“请改用 max_completion_tokens”才改名；仅仅说 max_tokens 太大或不支持时不动它"""
    too_large = json.dumps({"error": {"message": "'max_tokens' or 'max_completion_tokens' is too large: 99999"}})
    assert param_compat.next_adjustment(FULL_PAYLOAD, too_large) is None
    no_hint = json.dumps({"error": {"message": "Unsupported parameter: 'max_tokens' is not supported"}})
    assert param_compat.next_adjustment(FULL_PAYLOAD, no_hint) is None, "没有替代写法时不能直接去掉输出长度上限"


@pytest.mark.unit
def test_parameter_names_inside_longer_identifiers_are_not_matched():
    """ 报错里的 get_temperature、temperature_unit 等更长的名字不会被当成 temperature"""
    for message in (
        "Tool 'get_temperature' is not supported by this model",
        "'temperature_unit' format is not supported",
        "unsupported value for stop_pattern; top_p_extra is not supported",
    ):
        body = json.dumps({"error": {"message": message}})
        assert param_compat.next_adjustment(FULL_PAYLOAD, body) is None, message


@pytest.mark.unit
def test_each_learned_rule_expires_on_its_own_clock(monkeypatch):
    """ 学到的每条限制各自保留 24 小时：后学到的不会让更早学到的一直不过期"""
    now = {"t": 0.0}
    monkeypatch.setattr(param_compat, "_clock", lambda: now["t"])
    key = param_compat.model_key("http://x/v1", "m")
    param_compat.remember(key, [("max_tokens", "max_completion_tokens")])
    now["t"] = 23 * 3600
    param_compat.remember(key, [("temperature", None)])
    now["t"] = 25 * 3600
    adjusted = param_compat.apply_known(key, {"max_tokens": 5, "temperature": 0.7})
    assert adjusted == {"max_tokens": 5}, "25 小时后改名已过期，temperature 的限制还有效"


@pytest.mark.unit
def test_parameter_that_was_not_sent_is_never_adjusted():
    """ 上游点名的参数我们根本没发（如 Azure 报 max_tokens 但请求里没有）时，原样返回错误"""
    body = json.dumps({"error": {"message": "Unsupported parameter: 'temperature' is not supported."}})
    assert param_compat.next_adjustment({"model": "m", "messages": []}, body) is None


async def test_learned_adjustment_expires_and_is_learned_again(tmp_path, monkeypatch):
    """ 学到的限制只保留一天：服务商升级支持后，第二天会重新试一次，不会永远少带参数"""
    now = {"t": 1000.0}
    monkeypatch.setattr(param_compat, "_clock", lambda: now["t"])
    upstream = Upstream(rejects_temperature)
    async with await _gateway(tmp_path, upstream) as gateway:
        await _call(gateway)
        assert len(upstream.payloads) == 2
        await _call(gateway)
        assert len(upstream.payloads) == 3, "一天之内直接不带 temperature"
        now["t"] += param_compat.REMEMBER_SECONDS + 1
        await _call(gateway)
    assert "temperature" in upstream.payloads[3], "过期后重新带上 temperature 试一次"
    assert len(upstream.payloads) == 5


# ─── 网关转发的健壮性：422、记忆范围、流式、密钥处理 ──────────────────────

async def test_gateway_also_adjusts_on_422_validation_errors(tmp_path):
    """ 有的上游把“不接受这个参数”报成 422（校验错误），同样自动去掉重试"""
    def rule(payload):
        if "temperature" in payload:
            return json_response(422, {"detail": [{
                "type": "extra_forbidden", "loc": ["body", "temperature"],
                "msg": "Extra inputs are not permitted", "input": 0.7,
            }]})
        return json_response(200, OK_BODY)

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway)
    assert response.status_code == 200, response.text
    assert [("temperature" in p) for p in upstream.payloads] == [True, False]


async def test_what_was_learned_is_specific_to_the_upstream_address(tmp_path):
    """ 同名模型在另一个上游地址上不受影响：只对学到限制的那个地址去掉参数"""
    upstream_a = Upstream(rejects_temperature)
    upstream_b = Upstream(lambda payload: json_response(200, OK_BODY))
    async with await _gateway(tmp_path / "a", upstream_a, base_url="http://a.test/v1") as gateway_a:
        await _call(gateway_a)
    async with await _gateway(tmp_path / "b", upstream_b, base_url="http://b.test/v1") as gateway_b:
        assert (await _call(gateway_b)).status_code == 200
    assert upstream_b.payloads[0]["temperature"] == 0.7, "另一个上游地址的同名模型仍带 temperature"


async def test_learned_max_tokens_rename_is_applied_to_later_requests(tmp_path):
    """ 学会“要用 max_completion_tokens”之后，后面的请求一次就成功，不再试错"""
    def rule(payload):
        if "max_tokens" in payload:
            return json_response(400, MAX_TOKENS_BODY)
        return json_response(200, OK_BODY)

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        await _call(gateway)
        assert len(upstream.payloads) == 2
        assert (await _call(gateway)).status_code == 200
    assert len(upstream.payloads) == 3, "第二次请求直接用对的写法，只发一次"
    assert upstream.payloads[2]["max_completion_tokens"] == 2048
    assert "max_tokens" not in upstream.payloads[2]


async def test_learned_rename_is_forgotten_when_upstream_stops_accepting_it(tmp_path):
    """ 学到的改名后来被上游拒绝（例如中转站换了后端）：这次如实报错，下次重新学，不会一直失败"""
    mode = {"backend": "wants_completion_tokens"}

    def rule(payload):
        if mode["backend"] == "wants_completion_tokens":
            if "max_tokens" in payload:
                return json_response(400, MAX_TOKENS_BODY)
            return json_response(200, OK_BODY)
        if "max_completion_tokens" in payload:
            return json_response(400, {"error": {
                "message": "Unrecognized request argument supplied: max_completion_tokens",
            }})
        return json_response(200, OK_BODY)

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        assert (await _call(gateway)).status_code == 200
        mode["backend"] = "wants_max_tokens"
        assert (await _call(gateway)).status_code == 400, "后端换了，这次的改名被拒绝，如实返回"
        recovered = await _call(gateway)
    assert recovered.status_code == 200, "忘掉旧的改名后，下一次按原样发送就成功"
    assert "max_tokens" in upstream.payloads[-1]


async def test_successful_stream_clears_the_failure_notice(tmp_path):
    """ 流式调用成功同样会让“模型不可用”的提示消失"""
    sse = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'

    class SSEStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse

    state = {"ok": False}

    def rule(payload):
        if not state["ok"]:
            return json_response(429, {"error": {"code": "insufficient_quota", "message": "quota"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SSEStream())

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        await _call(gateway, stream=True)
        assert model_health.snapshot(tmp_path)["visible"] is True
        state["ok"] = True
        response = await _call(gateway, stream=True)
    assert response.content == sse
    assert model_health.snapshot(tmp_path)["visible"] is False


async def test_stream_error_response_is_classified_and_not_streamed(tmp_path):
    """ 流式请求被上游拒绝（额度用完）时同样给出明确原因、提示页面，并让调用方不要重试"""
    upstream = Upstream(lambda payload: json_response(
        429, {"error": {"code": "insufficient_quota", "message": "You exceeded your quota"}},
    ))
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway, stream=True)
    assert response.status_code == 429
    assert response.headers.get("x-should-retry") == "false"
    assert model_health.snapshot(tmp_path)["category"] == "quota_exhausted"


async def test_redirect_on_a_stream_request_is_a_failure_too(tmp_path):
    """ 上游地址被重定向（如 http 写成了应当是 https）时，流式请求和普通请求一样报“模型不可用”"""
    upstream = Upstream(lambda payload: httpx.Response(307, headers={"location": "https://x/"}))
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway, stream=True)
    assert response.status_code == 307
    status = model_health.snapshot(tmp_path)
    assert status["visible"] is True and status["category"] == "model_unavailable", status


async def test_gzip_compressed_stream_reaches_the_project_readable(tmp_path):
    """ 上游把流式回复压缩了，项目容器收到的仍是能直接读的文字"""
    import gzip

    plain = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'

    class GzipStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield gzip.compress(plain)

    upstream = Upstream(lambda payload: httpx.Response(
        200, headers={"content-type": "text/event-stream", "content-encoding": "gzip"},
        stream=GzipStream(),
    ))
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway, stream=True)
    assert response.content == plain


async def test_upstream_error_never_hands_the_host_api_key_to_the_project(tmp_path):
    """ 上游报错里回显了宿主的 API 密钥时，转给项目容器的内容里密钥已被遮盖"""
    upstream = Upstream(lambda payload: json_response(
        401, {"error": {"message": f"Incorrect API key provided: {UPSTREAM_KEY}"}},
    ))
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await _call(gateway)
    assert response.status_code == 401
    assert UPSTREAM_KEY not in response.text, response.text
    assert "***" in response.text


async def test_api_key_with_unsendable_characters_is_explained_not_leaked(tmp_path):
    """ API 密钥里混入中文标点等字符时，明确告诉用户重新填写，不返回 500，也不把密钥带出来"""
    bad_key = "sk-abc，def-1234567890"
    upstream = Upstream(lambda payload: json_response(200, OK_BODY))
    async with await _gateway(tmp_path, upstream, api_key=bad_key) as gateway:
        response = await _call(gateway)
    assert response.status_code == 502, response.text
    assert response.json()["error"]["type"] == "invalid_api_key"
    assert response.headers.get("x-should-retry") == "false"
    assert bad_key not in response.text
    assert upstream.payloads == [], "密钥无效时不应向上游发出任何请求"
    status = model_health.snapshot(tmp_path)
    assert status["category"] == "auth_failed" and status["visible"] is True, status
    assert bad_key not in json.dumps(status, ensure_ascii=False)


async def test_key_with_a_newline_does_not_leak_through_the_error_message(tmp_path):
    """ 密钥里混进换行（多行粘贴）导致请求发不出去时，报错信息里不会出现完整密钥，并提示重新填写"""
    bad_key = "sk-line1\nline2-secretpart-9999"

    class IllegalHeaderTransport(httpx.AsyncBaseTransport):
        """模拟真实网络层：HTTP 库发送时发现请求头不合法，报错文字里带着整个密钥。"""

        async def handle_async_request(self, request):
            raise httpx.LocalProtocolError(f"Illegal header value b'Bearer {bad_key}'")

    gateway = await _gateway_with_transport(tmp_path, IllegalHeaderTransport(), api_key=bad_key)
    async with gateway:
        response = await _call(gateway)
    assert response.status_code == 502, response.text
    assert response.json()["error"]["type"] == "invalid_api_key"
    assert "secretpart" not in response.text, response.text
    assert response.headers.get("x-should-retry") == "false"
    status = model_health.snapshot(tmp_path)
    assert status["category"] == "auth_failed" and "secretpart" not in json.dumps(status, ensure_ascii=False)


async def test_unexpected_gateway_error_is_reported_without_retries_or_leaks(tmp_path):
    """ 网关处理上游请求时出现意外错误：返回明确的 502，不让调用方重试，错误文字里不带密钥"""
    class BoomTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise RuntimeError(f"unexpected failure with {UPSTREAM_KEY}")

    gateway = await _gateway_with_transport(tmp_path, BoomTransport())
    async with gateway:
        response = await _call(gateway)
    assert response.status_code == 502, response.text
    assert response.json()["error"]["type"] == "gateway_error"
    assert response.headers.get("x-should-retry") == "false"
    assert UPSTREAM_KEY not in response.text


async def test_unencodable_request_text_is_a_bad_request_not_a_key_problem(tmp_path):
    """ 请求内容里有无法编码的字符（如被截断的表情符号）时，按请求有问题处理，不会怪到密钥头上"""
    upstream = Upstream(lambda payload: json_response(200, OK_BODY))
    raw = b'{"model":"default","messages":[{"role":"user","content":"half emoji \\ud83d"}]}'
    async with await _gateway(tmp_path, upstream) as gateway:
        response = await gateway.post(
            "/v1/chat/completions", content=raw, headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "invalid_request"
    assert model_health.snapshot(tmp_path)["status"] == "unknown", "与模型是否可用无关，不记录失败"


async def test_host_client_does_not_adjust_on_other_statuses():
    """ 宿主直连时，只有 400/422 才会去掉参数重试；别的错误（如 500）原样抛出"""
    from openai import InternalServerError

    upstream = Upstream(lambda payload: json_response(
        500, {"error": {"message": "unsupported: temperature handling crashed"}},
    ))
    client = _host_client(upstream)
    client.client = AsyncOpenAI(
        api_key="k", base_url="http://upstream.test/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    with pytest.raises(InternalServerError):
        await client.chat([{"role": "user", "content": "你好"}])
    assert len(upstream.payloads) == 1


async def test_all_adjustments_of_one_request_are_remembered_together(tmp_path):
    """ 一个请求需要连续调整两处（如 OpenAI 推理模型要改 max_tokens 又要去掉 temperature）时，两处都记住，下次一次成功"""
    def rule(payload):
        if "max_tokens" in payload:
            return json_response(400, MAX_TOKENS_BODY)
        if "temperature" in payload:
            return json_response(400, TEMPERATURE_BODY)
        return json_response(200, OK_BODY)

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        assert (await _call(gateway)).status_code == 200
        assert len(upstream.payloads) == 3, "首次请求：原样、改名后、再去掉 temperature"
        assert (await _call(gateway)).status_code == 200
    assert len(upstream.payloads) == 4, "第二次请求两处都已经按记住的写法发送，只发一次"
    final = upstream.payloads[3]
    assert "temperature" not in final and "max_tokens" not in final
    assert final["max_completion_tokens"] == 2048


async def test_gateway_does_not_charge_budget_for_parameter_compat_retries(tmp_path):
    """参数兼容自动重试不重复记账；网关本身不扣每日预算（由项目运行时统一记账）"""
    def rule(payload):
        if "max_tokens" in payload:
            return json_response(400, MAX_TOKENS_BODY)
        if "temperature" in payload:
            return json_response(400, TEMPERATURE_BODY)
        return json_response(200, OK_BODY)

    upstream = Upstream(rule)
    async with await _gateway(tmp_path, upstream) as gateway:
        assert (await _call(gateway)).status_code == 200
    assert len(upstream.payloads) == 3
    row = await _OPEN_DBS[-1].fetch_one(
        "SELECT used FROM project_budgets WHERE project_id = 'project-a'"
    )
    assert row is None, "网关不重复扣除项目每日预算"
