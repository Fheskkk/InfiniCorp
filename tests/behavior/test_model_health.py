"""模型不可用提示：额度用完、模型下架、密钥失效时页面能知道，恢复后自动消失（假上游，不访问真实模型）"""
import json

import httpx
import pytest

from backend.core import model_health
from backend.core.model_gateway import (
    create_model_gateway_app,
    load_token_secret,
    project_token,
)

UPSTREAM_KEY = "host-upstream-key-9f3a7c1d2e"

QUOTA_BODY = {
    "code": "API_KEY_QUOTA_EXHAUSTED",
    "error": {
        "code": "insufficient_quota",
        "message": f"【API Key 额度已用完】密钥「tianjiang」已用 $1000.05 / $1000.00（{UPSTREAM_KEY}）",
        "type": "insufficient_quota",
    },
}
MODEL_GONE_BODY = {
    "error": {
        "message": 'Model "deepseek-flash" is not supported by any configured account in this group',
        "type": "model_not_found",
    }
}
BAD_KEY_BODY = {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error"}}
OVERLOAD_BODY = {"error": {"message": "upstream overloaded", "type": "server_error"}}
TOO_LONG_BODY = {"error": {"message": "context length exceeded", "type": "context_length_exceeded"}}
NO_TOOLS_BODY = {
    "error": {
        "message": "registry.ollama.ai/library/mymodel:latest does not support tools",
        "type": "api_error", "param": None, "code": None,
    }
}
NO_CHANNEL_BODY = {
    "error": {
        "message": "当前分组 default 下对于模型 gpt-4o 无可用渠道 (request id: 20261216)",
        "type": "new_api_error", "param": "", "code": "model_not_found",
    }
}
DETAIL_ONLY_BODY = {"detail": "Unsupported parameter: tools"}
OK_BODY = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}


_OPEN_DBS: list = []


@pytest.fixture
async def health_root(tmp_path, monkeypatch):
    """每条测试独立的状态目录：网关写入的位置和接口读取的位置是同一处。"""
    monkeypatch.setattr(model_health, "DATA_ROOT", tmp_path)
    yield tmp_path
    while _OPEN_DBS:  # 测试失败时也要关掉数据库连接，否则 pytest 汇总后进程退不出去
        await _OPEN_DBS.pop().close()


async def _gateway(health_root, upstream):
    """网关指向假上游；upstream 是 {"status": int, "body": dict} 或抛出异常的函数。"""
    from backend.db.database import Database

    db = Database(health_root / "projects.db")
    _OPEN_DBS.append(db)
    await db.init_tables()
    await db.execute("INSERT INTO projects (id, name, description) VALUES ('project-a', '甲', '')")
    await db.commit()
    config_path = health_root / "model-config.json"
    config_path.write_text(json.dumps({
        "version": 1, "default_model": "m",
        "channels": [{
            "id": "ch-test", "name": "测试渠道", "base_url": "http://upstream.test/v1",
            "api_key": UPSTREAM_KEY,
            "models": [{"id": "m", "name": "测试模型", "model": "deepseek-flash"}],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    calls = []

    async def handler(request):
        calls.append(request)
        if callable(upstream.get("raises")):
            raise upstream["raises"](request)
        return httpx.Response(upstream["status"], json=upstream["body"])

    app = create_model_gateway_app(
        data_root=health_root, db=db, config_path=config_path,
        http_transport=httpx.MockTransport(handler),
    )
    token = project_token("project-a", load_token_secret(health_root))
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.test",
        headers={"Authorization": f"Bearer {token}"},
    )
    return client, calls


async def _call(client):
    return await client.post("/v1/chat/completions", json={
        "model": "default", "messages": [{"role": "user", "content": "你好"}],
        "tools": [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}],
        "temperature": 0.7, "max_tokens": 2048,
    })


async def _status(client):
    response = await client.get("/model-status")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("failure, expected_category, expected_title", [
    ((429, QUOTA_BODY), "quota_exhausted", "模型额度已用完"),
    ((404, MODEL_GONE_BODY), "model_unavailable", "当前模型不可用"),
    ((401, BAD_KEY_BODY), "auth_failed", "API 密钥无效或没有权限"),
])
async def test_unrecoverable_failures_show_prominent_notice_and_are_not_retried(
    client, health_root, failure, expected_category, expected_title,
):
    """ 额度用完、模型下架、密钥失效时页面立刻出现提示，且调用方不会再白白重试"""
    status_code, body = failure
    gateway, calls = await _gateway(health_root, {"status": status_code, "body": body})
    async with gateway:
        response = await _call(gateway)
    assert response.status_code == status_code, response.text
    assert response.headers.get("x-should-retry") == "false"
    assert len(calls) == 1

    status = await _status(client)
    assert status["visible"] is True, status
    assert status["severity"] == "error"
    assert status["category"] == expected_category
    assert status["title"] == expected_title
    assert status["advice"]
    assert status["channel"] == "测试渠道"
    assert status["model"] == "deepseek-flash"
    assert status["last_error_at"]


async def test_status_never_exposes_the_api_key(client, health_root):
    """ 上游错误信息里带出密钥时，页面状态里看不到密钥"""
    gateway, _ = await _gateway(health_root, {"status": 429, "body": QUOTA_BODY})
    async with gateway:
        await _call(gateway)
    status = await _status(client)
    assert "tianjiang" in status["detail"]
    assert UPSTREAM_KEY not in json.dumps(status, ensure_ascii=False)
    assert UPSTREAM_KEY not in (health_root / model_health.HEALTH_FILENAME).read_text(encoding="utf-8")


async def test_notice_disappears_after_model_works_again(client, health_root):
    """ 充值或换模型之后，下一次模型调用成功，页面上的提示自动消失"""
    upstream = {"status": 429, "body": QUOTA_BODY}
    gateway, _ = await _gateway(health_root, upstream)
    async with gateway:
        await _call(gateway)
        assert (await _status(client))["visible"] is True
        upstream.update(status=200, body=OK_BODY)
        assert (await _call(gateway)).status_code == 200
    status = await _status(client)
    assert status["visible"] is False, status
    assert status["status"] == "ok"


async def test_temporary_failures_only_show_after_they_persist(client, health_root, monkeypatch):
    """ 限流、上游临时故障不会一次抖动就报警，持续两分钟以上才提示"""
    from datetime import datetime, timedelta

    clock = {"now": datetime(2026, 12, 16, 10, 0, 0)}
    monkeypatch.setattr(model_health, "_now", lambda: clock["now"])
    gateway, calls = await _gateway(health_root, {"status": 503, "body": OVERLOAD_BODY})
    async with gateway:
        response = await _call(gateway)
        assert "x-should-retry" not in response.headers, "暂时性故障仍允许调用方重试"
        first = await _status(client)
        assert first["status"] == "failing"
        assert first["visible"] is False, first

        clock["now"] += timedelta(minutes=3)
        await _call(gateway)
    later = await _status(client)
    assert later["visible"] is True, later
    assert later["severity"] == "warning"
    assert later["category"] == "upstream_unavailable"
    assert len(calls) == 2


async def test_unreachable_upstream_is_reported_as_unavailable(client, health_root, monkeypatch):
    """ 连不上模型服务（断网、域名错误）时，持续出现会提示无法访问"""
    from datetime import datetime, timedelta

    clock = {"now": datetime(2026, 12, 16, 10, 0, 0)}
    monkeypatch.setattr(model_health, "_now", lambda: clock["now"])

    def refuse(request):
        return httpx.ConnectError("connection refused", request=request)

    gateway, _ = await _gateway(health_root, {"raises": refuse})
    async with gateway:
        assert (await _call(gateway)).status_code == 502
        clock["now"] += timedelta(minutes=5)
        await _call(gateway)
    status = await _status(client)
    assert status["visible"] is True, status
    assert status["category"] == "upstream_unavailable"


async def test_rejected_requests_only_alarm_when_they_keep_failing(client, health_root, monkeypatch):
    """ 单条请求被拒（如上下文太长）不会立刻报警，一直被拒才提示，成功一次就消失"""
    from datetime import datetime, timedelta

    clock = {"now": datetime(2026, 12, 16, 10, 0, 0)}
    monkeypatch.setattr(model_health, "_now", lambda: clock["now"])
    upstream = {"status": 400, "body": TOO_LONG_BODY}
    gateway, _ = await _gateway(health_root, upstream)
    async with gateway:
        assert (await _call(gateway)).status_code == 400
        first = await _status(client)
        assert first["status"] == "failing"
        assert first["visible"] is False, first

        clock["now"] += timedelta(minutes=3)
        await _call(gateway)
        later = await _status(client)
        assert later["visible"] is True, later
        assert later["category"] == "request_rejected"
        assert later["severity"] == "warning"

        upstream.update(status=200, body=OK_BODY)
        await _call(gateway)
    assert (await _status(client))["visible"] is False


async def test_model_that_cannot_do_what_agents_need_is_reported_immediately(client, health_root):
    """ 换成不支持平台必需能力（如工具调用）的模型时，页面立刻提示，Leader 不会一直沉默"""
    gateway, calls = await _gateway(health_root, {"status": 400, "body": NO_TOOLS_BODY})
    async with gateway:
        response = await _call(gateway)
    assert response.status_code == 400
    assert response.headers.get("x-should-retry") == "false"
    assert len(calls) == 1, "工具调用没法去掉，不应重试"
    status = await _status(client)
    assert status["visible"] is True, status
    assert status["severity"] == "error"
    assert status["category"] == "request_unsupported"
    assert status["title"] == "模型不接受当前的调用参数"
    assert "tools" in status["detail"]


async def test_no_available_channel_for_the_model_is_reported_as_model_unavailable(client, health_root):
    """ 中转站提示“该分组下这个模型没有可用渠道”（503）时，按模型不可用立刻提示，不当成临时故障"""
    gateway, _ = await _gateway(health_root, {"status": 503, "body": NO_CHANNEL_BODY})
    async with gateway:
        response = await _call(gateway)
    assert response.headers.get("x-should-retry") == "false"
    status = await _status(client)
    assert status["visible"] is True and status["severity"] == "error", status
    assert status["category"] == "model_unavailable"


async def test_error_reported_only_as_detail_text_is_still_understood(client, health_root):
    """ 报错只有 {"detail": "..."} 这种简单结构（部分中转站）时，也能读懂原因"""
    gateway, _ = await _gateway(health_root, {"status": 400, "body": DETAIL_ONLY_BODY})
    async with gateway:
        await _call(gateway)
    status = await _status(client)
    assert status["visible"] is True, status
    assert status["category"] == "request_unsupported"
    assert "Unsupported parameter" in status["detail"]


async def test_timestamps_carry_a_timezone_so_the_browser_shows_local_time(client, health_root):
    """ 失败时间带时区偏移，浏览器按本地时间显示，不会和服务器所在时区错开几小时"""
    from datetime import datetime

    gateway, _ = await _gateway(health_root, {"status": 429, "body": QUOTA_BODY})
    async with gateway:
        await _call(gateway)
    status = await _status(client)
    assert datetime.fromisoformat(status["last_error_at"]).tzinfo is not None, status
    assert datetime.fromisoformat(status["since"]).tzinfo is not None, status


async def test_known_secret_patterns_are_masked_but_model_names_are_kept(client, health_root):
    """ 上游错误里出现别的密钥样式（sk-、Bearer）时被遮盖，带日期的模型名和渠道提示原样保留"""
    leaked = (
        "Incorrect API key provided: sk-proj-abcdefghijklmnop1234. "
        "Authorization: Bearer abcdef0123456789abcdef0123456789abcd. "
        "model claude-sonnet-4-5-20250929 is not available for this account"
    )
    gateway, _ = await _gateway(health_root, {
        "status": 401, "body": {"error": {"message": leaked, "type": "invalid_request_error"}},
    })
    async with gateway:
        await _call(gateway)
    detail = (await _status(client))["detail"]
    assert "sk-proj-abcdefghijklmnop1234" not in detail, detail
    assert "abcdef0123456789abcdef0123456789abcd" not in detail, detail
    assert "claude-sonnet-4-5-20250929" in detail, "带日期的模型名对排查有用，不应被当成密钥遮盖"


async def test_recheck_button_probes_the_default_model(client, health_root, monkeypatch):
    """ 点「重新检测」会立刻向默认模型发一条最小请求：仍不可用就保持提示，可用了提示消失"""
    upstream = {"status": 404, "body": MODEL_GONE_BODY}
    probes = []

    async def handler(request):
        probes.append(json.loads(request.content))
        return httpx.Response(upstream["status"], json=upstream["body"])

    monkeypatch.setattr(model_health, "PROBE_TRANSPORT", httpx.MockTransport(handler))

    response = await client.post("/model-status/check")
    assert response.status_code == 200, response.text
    failing = response.json()
    assert failing["checked"] is True
    assert failing["visible"] is True, failing
    assert failing["category"] == "model_unavailable"
    assert probes[0]["max_tokens"] <= 16, "检测请求要尽量小，不能花掉大量额度"
    assert probes[0]["tools"] and probes[0]["temperature"] == 0.7, (
        "检测请求要和智能体的真实调用同形状，否则检测通过、实际调用却被拒"
    )

    upstream.update(status=400, body=TOO_LONG_BODY)
    rejected = (await client.post("/model-status/check")).json()
    assert rejected["visible"] is True, "用户主动检测时，失败要立刻显示，不用等持续两分钟"
    assert rejected["category"] == "request_rejected"

    upstream.update(status=200, body=OK_BODY)
    recovered = (await client.post("/model-status/check")).json()
    assert recovered["checked"] is True
    assert recovered["visible"] is False, recovered
    assert (await _status(client))["status"] == "ok"


async def test_recheck_without_any_model_clears_the_stale_failure(client, health_root, monkeypatch, tmp_path_factory):
    """ 渠道被删光后点「重新检测」不报错，也不会继续显示已经不存在的渠道的失败提示"""
    stale_gateway, _ = await _gateway(health_root, {"status": 429, "body": QUOTA_BODY})
    async with stale_gateway:
        await _call(stale_gateway)
    assert (await _status(client))["visible"] is True
    empty = tmp_path_factory.mktemp("empty-config") / "config.json"
    empty.write_text(json.dumps({"version": 1, "default_model": None, "channels": []}), encoding="utf-8")
    monkeypatch.setenv("INFINICORP_CONFIG_PATH", str(empty))

    response = await client.post("/model-status/check")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["checked"] is False
    assert "尚未配置" in data["error"]
    assert data["visible"] is False


# ─── 各家真实报错的归类、隐私与容错 ─────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("status, body, expected, immediate", [
    (503, {"error": {"message": "当前分组 default 下对于模型 gpt-4o 无可用渠道", "type": "one_api_error"}},
     "model_unavailable", True),
    (400, {"error": {"code": "1211", "message": "模型不存在，请检查模型代码。"}}, "model_unavailable", True),
    (400, {"error": {"message": "Model Not Exist", "type": "invalid_request_error"}}, "model_unavailable", True),
    (400, [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                      "status": "INVALID_ARGUMENT"}}], "auth_failed", True),
    (400, {"type": "error", "error": {"type": "invalid_request_error",
                                      "message": "Your credit balance is too low to access the Anthropic API."}},
     "quota_exhausted", True),
    (429, [{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                      "message": "You exceeded your current quota. Quota exceeded for metric: per minute. "
                                 "Please retry in 12s."}}], "rate_limited", False),
    (400, {"error": {"message": "Invalid parameter: messages with role 'tool' must be a response to a "
                                "preceeding message with 'tool_calls'.", "type": "invalid_request_error"}},
     "request_rejected", False),
])
def test_real_world_wordings_are_explained_with_the_right_reason(status, body, expected, immediate):
    """ 各家服务商、中转站的真实报错（含中文）都归到正确的原因，需要用户处理的立即提示，临时的和单次请求问题的不立即报警"""
    category, _ = model_health.classify(status, json.dumps(body, ensure_ascii=False))
    assert category == expected, f"{status} {body}"
    assert model_health.CATEGORIES[category]["action_required"] is immediate


async def test_echoed_chat_content_never_reaches_the_status_or_the_banner(client, health_root):
    """ 上游报错里回显了用户的对话内容时，状态接口和页面提示里不会出现这些内容"""
    secret_text = "我们公司的内部报价是 98 万，不要外传"
    body = {"detail": [{
        "type": "string_type", "loc": ["body", "messages", 0, "content"],
        "msg": "Input should be a valid string",
        "input": [{"type": "text", "text": f"{secret_text} tools unsupported"}],
    }]}
    gateway, _ = await _gateway(health_root, {"status": 422, "body": body})
    async with gateway:
        await _call(gateway)
    status = await _status(client)
    assert secret_text not in json.dumps(status, ensure_ascii=False), status
    assert "Input should be a valid string" in status["detail"]
    assert status["category"] != "request_unsupported", "回显里碰巧有 tools、unsupported 字样不能触发“模型不兼容”"
    assert secret_text not in (health_root / model_health.HEALTH_FILENAME).read_text(encoding="utf-8")


@pytest.mark.unit
def test_old_and_new_timestamp_formats_in_the_state_file_do_not_break_the_status(tmp_path):
    """ 升级前后写入的失败时间格式不一致（有无时区）时，状态接口仍能正常返回"""
    state = {
        "status": "failing", "category": "rate_limited", "detail": "x",
        "since": "2026-12-16T03:00:00", "last_error_at": "2026-12-16T03:05:00+08:00",
    }
    (tmp_path / model_health.HEALTH_FILENAME).write_text(json.dumps(state), encoding="utf-8")
    snapshot = model_health.snapshot(tmp_path)
    assert snapshot["status"] == "failing"
    assert snapshot["visible"] is False


async def test_state_file_is_private_to_the_current_user(client, health_root):
    """ 记录模型状态的文件只有当前用户能读写"""
    gateway, _ = await _gateway(health_root, {"status": 429, "body": QUOTA_BODY})
    async with gateway:
        await _call(gateway)
    mode = (health_root / model_health.HEALTH_FILENAME).stat().st_mode & 0o777
    assert mode == 0o600, oct(mode)


@pytest.mark.unit
def test_long_opaque_keys_are_masked_but_long_model_names_are_kept():
    """ 看起来像密钥的长字符串被遮盖，带连字符的长模型名保留，页面上仍能看出是哪个模型出了问题"""
    key_like = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    google_key = "AIzaSyD4mKq9ZxR2tLwVbN7pYcHfJsEoUaGgXiQ"
    models = "gemini-2.5-flash-preview-native-audio-dialog deepseek-ai-DeepSeek-R1-Distill-Qwen-32B-0528"
    scrubbed = model_health.scrub(f"{key_like} {google_key} {models}")
    assert key_like not in scrubbed and google_key not in scrubbed
    assert models in scrubbed


@pytest.mark.unit
def test_half_an_emoji_in_an_upstream_message_cannot_break_the_status(tmp_path):
    """ 上游报错里带着被截断的表情符号（孤立代理字符）时，也能正常记录，不会让请求出错"""
    body = json.dumps({"error": {"message": "Rate limit reached for \ud83d", "type": "tokens",
                                 "code": "rate_limit_exceeded"}})
    category = model_health.observe(429, body, data_root=tmp_path)
    assert category == "rate_limited"
    assert model_health.snapshot(tmp_path)["status"] == "failing"
    (tmp_path / model_health.HEALTH_FILENAME).read_text(encoding="utf-8")  # 文件能被正常读取


@pytest.mark.unit
def test_timeout_without_a_message_still_names_the_cause(tmp_path):
    """ 超时这类没有说明文字的网络错误，页面提示里也会写出是哪一种（如读取超时）"""
    model_health.observe_transport_error(httpx.ReadTimeout(""), data_root=tmp_path)
    assert "ReadTimeout" in model_health.snapshot(tmp_path)["detail"]


async def test_recheck_with_an_unsendable_api_key_explains_instead_of_failing(client, health_root, monkeypatch, tmp_path_factory):
    """ API 密钥里混入中文标点时，点「重新检测」直接指出这个问题，而不是报服务器错误"""
    config = tmp_path_factory.mktemp("bad-key-config") / "config.json"
    config.write_text(json.dumps({
        "version": 1, "default_model": "m0",
        "channels": [{"id": "c", "name": "渠道", "base_url": "http://upstream.test/v1",
                      "api_key": "sk-abc，def-1234567890",
                      "models": [{"id": "m0", "name": "m", "model": "m"}]}],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("INFINICORP_CONFIG_PATH", str(config))
    monkeypatch.setattr(model_health, "PROBE_TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(200, json=OK_BODY)))

    response = await client.post("/model-status/check")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["checked"] is True
    assert data["visible"] is True and data["category"] == "auth_failed", data
    assert "sk-abc" not in json.dumps(data, ensure_ascii=False)


async def test_upstream_message_with_half_an_emoji_still_reaches_the_project(client, health_root):
    """ 上游限流报错里带着被截断的表情符号时，调用方照常收到原来的 429，不会被误报成密钥问题"""
    raw = b'{"error":{"message":"Rate limit reached \\ud83d","type":"tokens","code":"rate_limit_exceeded"}}'

    def handler(request):
        return httpx.Response(429, content=raw, headers={"content-type": "application/json"})

    from backend.db.database import Database

    db = Database(health_root / "projects.db")
    _OPEN_DBS.append(db)
    await db.init_tables()
    await db.execute("INSERT INTO projects (id, name, description) VALUES ('project-a', '甲', '')")
    await db.commit()
    config_path = health_root / "model-config.json"
    config_path.write_text(json.dumps({
        "version": 1, "default_model": "m",
        "channels": [{"id": "c", "name": "渠道", "base_url": "http://upstream.test/v1", "api_key": UPSTREAM_KEY,
                      "models": [{"id": "m", "name": "m", "model": "m"}]}],
    }), encoding="utf-8")
    app = create_model_gateway_app(
        data_root=health_root, db=db, config_path=config_path, http_transport=httpx.MockTransport(handler),
    )
    token = project_token("project-a", load_token_secret(health_root))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.test",
        headers={"Authorization": f"Bearer {token}"},
    ) as gateway:
        response = await _call(gateway)
    assert response.status_code == 429, response.text
    assert (await _status(client))["category"] in ("rate_limited", None)
