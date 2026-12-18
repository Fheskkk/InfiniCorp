"""项目模型网关与令牌（假上游，不访问真实模型）"""
import json
import os

import httpx
import pytest

from backend.core.leader_budget import configure_from_env
from backend.core.model_gateway import (
    GATEWAY_HOST,
    GATEWAY_PORT,
    create_model_gateway_app,
    load_token_secret,
    project_token,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def restore_budget_config():
    from backend.core import leader_budget

    original = dict(leader_budget._config)
    yield
    leader_budget._config.clear()
    leader_budget._config.update(original)


_OPEN_DBS: list = []


@pytest.fixture(autouse=True)
async def close_databases():
    """测试结束（含失败）时关闭数据库连接，否则 pytest 打完汇总后进程退不出去。"""
    yield
    while _OPEN_DBS:
        await _OPEN_DBS.pop().close()


async def _database(data_root):
    from backend.db.database import Database

    db = Database(data_root / "projects.db")
    _OPEN_DBS.append(db)
    await db.init_tables()
    await db.execute(
        "INSERT INTO projects (id, name, description) VALUES ('project-a', '甲', '')"
    )
    await db.commit()
    return db


def _write_config(
    path,
    *,
    channels=None,
    default_model="m",
):
    if channels is None:
        channels = [{
            "id": "ch-test",
            "name": "测试渠道",
            "base_url": "http://upstream.test/v1",
            "api_key": "host-upstream-key",
            "models": [{
                "id": "m",
                "name": "测试模型",
                "model": "m",
            }],
        }]
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "default_model": default_model,
                "channels": channels,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _app(data_root, db, upstream, calls, config_path=None):
    if config_path is None:
        config_path = _write_config(data_root / "model-config.json")

    async def handler(request):
        calls.append({
            "url": str(request.url),
            "authorization": request.headers.get("authorization"),
            "body": json.loads(request.content or b"{}"),
        })
        return httpx.Response(
            upstream["status"],
            headers=upstream.get("headers", {}),
            content=upstream["content"],
        )

    return create_model_gateway_app(
        data_root=data_root,
        db=db,
        config_path=config_path,
        http_transport=httpx.MockTransport(handler),
    )


async def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway.test",
    )


async def test_valid_token_scopes_to_project_and_invalid_is_401(tmp_path, monkeypatch):
    """令牌解析到所属项目；无效令牌与不存在项目都返回 401"""
    db = await _database(tmp_path)
    calls = []
    app = _app(tmp_path, db, {"status": 200, "content": b'{"ok": true}'}, calls)
    project_token("project-a", load_token_secret(tmp_path))
    async with await _client(app) as client:
        assert (await client.post("/v1/chat/completions", json={})).status_code == 401
        bad = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer not-a-token"},
            json={},
        )
        assert bad.status_code == 401
        assert bad.json()["error"]["type"] == "invalid_project_token"
        assert (await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer unknown-project-token"},
            json={},
        )).status_code == 401
        assert calls == []


async def test_budget_is_counted_before_upstream_and_exhaustion_blocks(tmp_path, monkeypatch):
    """上游请求之前计数；到顶返回 429 且不发送上游请求"""
    monkeypatch.setenv("INFINICORP_DAILY_CALL_LIMIT", "1")
    configure_from_env()
    db = await _database(tmp_path)
    calls = []
    app = _app(tmp_path, db, {"status": 200, "content": b'{"ok": true}'}, calls)
    token = project_token("project-a", load_token_secret(tmp_path))
    headers = {"Authorization": f"Bearer {token}"}
    async with await _client(app) as client:
        first = await client.post("/v1/chat/completions", headers=headers, json={"model": "m"})
        assert first.status_code == 200
        assert len(calls) == 1
        second = await client.post("/v1/chat/completions", headers=headers, json={"model": "m"})
        assert second.status_code == 429
        assert second.json()["error"]["type"] == "budget_exhausted"
        assert second.headers.get("x-should-retry") == "false", "到顶是等用户处理的，不应让调用方白白重试"
        assert len(calls) == 1, "到顶后不得再请求上游"
    row = await db.fetch_one(
        "SELECT used, limit_value FROM project_budgets WHERE project_id = 'project-a'"
    )
    assert (row["used"], row["limit_value"]) == (1, 1)


async def test_forwards_only_chat_completions_and_passes_response(tmp_path):
    """只转发 /v1/chat/completions，路径与响应原样；其它路径 404"""
    db = await _database(tmp_path)
    calls = []
    app = _app(
        tmp_path,
        db,
        {"status": 201, "headers": {"X-Upstream": "yes"}, "content": b'{"id": "x"}'},
        calls,
    )
    token = project_token("project-a", load_token_secret(tmp_path))
    async with await _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 201
        assert response.json() == {"id": "x"}
        assert (await client.get("/v1/models")).status_code == 404
        assert (await client.post("/internal/exec", json={})).status_code == 404
    assert calls[0]["url"] == "http://upstream.test/v1/chat/completions"
    assert calls[0]["authorization"] == "Bearer host-upstream-key"
    assert calls[0]["body"]["model"] == "m"


async def test_gateway_reads_channels_from_config_file_not_env(
    tmp_path, monkeypatch
):
    """未显式注入路径时，网关从 INFINICORP_CONFIG_PATH 指向的配置读取渠道，环境变量不再生效"""
    monkeypatch.setenv("LLM_API_KEY", "env-upstream-key")
    monkeypatch.setenv("LLM_API_BASE", "http://env-upstream.test/v1")
    config_file = _write_config(
        tmp_path / "config.json",
    )
    data = json.loads(config_file.read_text(encoding="utf-8"))
    data["channels"][0]["base_url"] = "http://config-upstream.test/v1"
    data["channels"][0]["api_key"] = "config-upstream-key"
    config_file.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv("INFINICORP_CONFIG_PATH", str(config_file))
    db = await _database(tmp_path)
    calls = []

    async def handler(request):
        calls.append({
            "url": str(request.url),
            "authorization": request.headers.get("authorization"),
        })
        return httpx.Response(200, content=b"{}")

    app = create_model_gateway_app(
        data_root=tmp_path,
        db=db,
        http_transport=httpx.MockTransport(handler),
    )
    token = project_token("project-a", load_token_secret(tmp_path))
    async with await _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "m"},
        )
    assert response.status_code == 200
    assert calls[0]["url"] == "http://config-upstream.test/v1/chat/completions"
    assert calls[0]["authorization"] == "Bearer config-upstream-key"


async def test_channel_and_model_routing_with_chinese_channel_names(
    tmp_path
):
    """多个渠道按模型标识路由；渠道中文名可正常使用；default 指向默认模型并改写上游模型名"""
    db = await _database(tmp_path)
    config_file = _write_config(
        tmp_path / "config.json",
        default_model="mdl-a",
        channels=[
            {
                "id": "ch-a",
                "name": "硅基流动",
                "base_url": "http://upstream-a.test/v1",
                "api_key": "key-a",
                "models": [{
                    "id": "mdl-a",
                    "name": "深度求索 V3",
                    "model": "deepseek-ai/DeepSeek-V3",
                }],
            },
            {
                "id": "ch-b",
                "name": "本地模型",
                "base_url": "http://upstream-b.test/v1",
                "api_key": "key-b",
                "models": [{
                    "id": "mdl-b",
                    "name": "千问本地",
                    "model": "qwen-local",
                }],
            },
        ],
    )
    calls = []

    async def handler(request):
        calls.append({
            "url": str(request.url),
            "authorization": request.headers.get("authorization"),
            "body": json.loads(request.content or b"{}"),
        })
        return httpx.Response(200, content=b"{}")

    app = create_model_gateway_app(
        data_root=tmp_path,
        db=db,
        config_path=config_file,
        http_transport=httpx.MockTransport(handler),
    )
    token = project_token("project-a", load_token_secret(tmp_path))
    headers = {"Authorization": f"Bearer {token}"}
    async with await _client(app) as client:
        assert (await client.post(
            "/v1/chat/completions", headers=headers, json={"model": "mdl-b"},
        )).status_code == 200
        assert (await client.post(
            "/v1/chat/completions", headers=headers, json={"model": "default"},
        )).status_code == 200
    assert calls[0]["url"] == "http://upstream-b.test/v1/chat/completions"
    assert calls[0]["authorization"] == "Bearer key-b"
    assert calls[0]["body"]["model"] == "qwen-local"
    assert calls[1]["url"] == "http://upstream-a.test/v1/chat/completions"
    assert calls[1]["authorization"] == "Bearer key-a"
    assert calls[1]["body"]["model"] == "deepseek-ai/DeepSeek-V3"


async def test_config_change_takes_effect_without_restarting_gateway(tmp_path):
    """前端修改渠道配置后，网关下一次请求即按新配置转发，无需重启进程"""
    db = await _database(tmp_path)
    config_file = _write_config(tmp_path / "config.json")
    calls = []

    async def handler(request):
        calls.append({
            "url": str(request.url),
            "body": json.loads(request.content or b"{}"),
        })
        return httpx.Response(200, content=b"{}")

    app = create_model_gateway_app(
        data_root=tmp_path,
        db=db,
        config_path=config_file,
        http_transport=httpx.MockTransport(handler),
    )
    token = project_token("project-a", load_token_secret(tmp_path))
    headers = {"Authorization": f"Bearer {token}"}
    async with await _client(app) as client:
        await client.post(
            "/v1/chat/completions", headers=headers, json={"model": "default"},
        )
        _write_config(
            config_file,
            default_model="m2",
            channels=[{
                "id": "ch-new",
                "name": "新渠道",
                "base_url": "http://upstream-new.test/v1",
                "api_key": "key-new",
                "models": [{
                    "id": "m2",
                    "name": "新模型",
                    "model": "upstream-model-2",
                }],
            }],
        )
        response = await client.post(
            "/v1/chat/completions", headers=headers, json={"model": "default"},
        )
    assert response.status_code == 200
    assert calls[0]["url"] == "http://upstream.test/v1/chat/completions"
    assert calls[1]["url"] == "http://upstream-new.test/v1/chat/completions"
    assert calls[1]["body"]["model"] == "upstream-model-2"


async def test_empty_model_config_returns_clear_error_without_upstream_or_budget(
    tmp_path
):
    """没有任何模型配置时，网关返回明确提示且不调用上游、不消耗预算"""
    db = await _database(tmp_path)
    calls = []
    app = _app(
        tmp_path,
        db,
        {"status": 200, "content": b"{}"},
        calls,
        config_path=tmp_path / "missing-config.json",
    )
    token = project_token("project-a", load_token_secret(tmp_path))
    async with await _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "m"},
        )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "model_not_configured"
    assert "至少添加一个模型" in body["error"]["message"]
    assert calls == []
    row = await db.fetch_one(
        "SELECT used FROM project_budgets WHERE project_id = 'project-a'"
    )
    assert row is None or row["used"] == 0


async def test_broken_config_file_returns_config_error(tmp_path):
    """配置文件损坏时返回明确错误，不伪装成模型不存在或请求成功"""
    db = await _database(tmp_path)
    config_file = tmp_path / "config.json"
    config_file.write_text("{broken", encoding="utf-8")
    calls = []
    app = _app(
        tmp_path,
        db,
        {"status": 200, "content": b"{}"},
        calls,
        config_path=config_file,
    )
    token = project_token("project-a", load_token_secret(tmp_path))
    async with await _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "m"},
        )
    assert response.status_code == 500
    assert response.json()["error"]["type"] == "model_config_error"
    assert calls == []


async def test_host_bridge_token_is_not_accepted_by_model_gateway(tmp_path):
    """宿主桥令牌与模型网关令牌分开，拿宿主桥令牌调模型网关返回 401"""
    from backend.core.model_gateway import host_bridge_token

    db = await _database(tmp_path)
    calls = []
    app = _app(tmp_path, db, {"status": 200, "content": b'{"ok": true}'}, calls)
    token = host_bridge_token("project-a", load_token_secret(tmp_path))
    async with await _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "m"},
        )
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "invalid_project_token"
    assert calls == []


async def test_project_container_gets_token_not_host_key(tmp_path, monkeypatch):
    """模型网关连接信息写入私有运行时配置，不进入容器环境，也不注入宿主全局密钥"""
    monkeypatch.setenv("LLM_API_KEY", "host-secret")
    monkeypatch.setenv("LLM_MODEL", "host-model")
    from backend.core.container_manager import ProjectContainerManager
    from backend.core.project_store import ProjectStore
    from backend.core.runtime_config import RUNTIME_CONFIG_FILENAME, load_runtime_config

    fake = _FakeDocker()
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.initialize(name="甲")
    await store.close()
    manager = ProjectContainerManager(
        data_root=tmp_path, docker_client_factory=lambda: fake
    )
    await manager.ensure("project-a")
    env = fake.containers.created[0]["environment"]
    assert "LLM_API_BASE" not in env
    assert "LLM_API_KEY" not in env
    assert "LLM_MODEL" not in env
    assert "host-secret" not in str(env)
    runtime = load_runtime_config(
        tmp_path / "projects" / "project-a" / RUNTIME_CONFIG_FILENAME
    )
    assert runtime["model_gateway_url"] == "http://host.docker.internal:8890/v1"
    assert runtime["model_gateway_token"] == project_token(
        "project-a", load_token_secret(tmp_path)
    )
    assert runtime["model_alias"] == "default"


class _AsyncBytes(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


async def test_streaming_response_is_passed_through(tmp_path):
    """stream=true 时按流式字节转发，状态码与 Content-Type 保持"""
    db = await _database(tmp_path)
    calls = []

    async def handler(request):
        calls.append(json.loads(request.content or b"{}"))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_AsyncBytes(b'data: {"delta": "hi"}\n\ndata: [DONE]\n\n'),
        )

    app = create_model_gateway_app(
        data_root=tmp_path,
        db=db,
        config_path=_write_config(tmp_path / "model-config.json"),
        http_transport=httpx.MockTransport(handler),
    )
    token = project_token("project-a", load_token_secret(tmp_path))
    async with await _client(app) as client:
        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "m", "stream": True},
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert b"data: [DONE]" in response.content
    assert calls[0]["stream"] is True


def test_secret_is_persisted_with_owner_only_permissions(tmp_path):
    """密钥首次生成后持久化，0600，重启读取同一值"""
    first = load_token_secret(tmp_path)
    path = tmp_path / "model_gateway_secret"
    assert first == path.read_bytes()
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert load_token_secret(tmp_path) == first
    assert len(first) == 32


def test_gateway_listens_on_container_reachable_address():
    """网关监听 0.0.0.0:8890，项目容器经 host.docker.internal 可达"""
    assert (GATEWAY_HOST, GATEWAY_PORT) == ("0.0.0.0", 8890)


class _FakeContainer:
    status = "running"
    attrs = {"NetworkSettings": {"Ports": {}}}

    def reload(self):
        return None

    def stop(self, timeout=10):
        self.status = "exited"

    def remove(self, force=False):
        return None


class _FakeContainers:
    def __init__(self):
        self.created = []
        self.by_name = {}

    def get(self, name):
        from docker.errors import NotFound

        if name not in self.by_name:
            raise NotFound(name)
        return self.by_name[name]

    def run(self, **kwargs):
        container = _FakeContainer()
        self.created.append(kwargs)
        self.by_name[kwargs["name"]] = container
        return container


class _FakeDocker:
    def __init__(self):
        self.containers = _FakeContainers()
