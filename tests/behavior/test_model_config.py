"""用户级模型渠道配置：文件存储、前端接口与宿主演解析。"""
import os

import pytest

from backend.core.model_config import (
    ChannelEntry,
    ModelConfig,
    ModelConfigError,
    ModelEntry,
    config_path,
    load_config,
    resolve_model,
    save_config,
)


# ─── 配置文件与解析（纯本地） ─────────────────────────────

@pytest.mark.unit
def test_default_config_path_is_inside_infinicorp_dir_under_home(tmp_path, monkeypatch):
    """默认配置在 ~/.infinicorp/config.json，不是用户主目录下的单个文件"""
    monkeypatch.delenv("INFINICORP_CONFIG_PATH", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    assert config_path() == home / ".infinicorp" / "config.json"
    override = tmp_path / "custom" / "model.json"
    monkeypatch.setenv("INFINICORP_CONFIG_PATH", str(override))
    assert config_path() == override


@pytest.mark.unit
def test_missing_config_loads_empty_without_creating_files(tmp_path):
    """初始没有配置文件时返回空配置：无渠道、无默认模型；读取不创建目录"""
    path = tmp_path / ".infinicorp" / "config.json"
    config = load_config(path)
    assert config.version == 1
    assert config.channels == []
    assert config.default_model is None
    assert not path.parent.exists()


@pytest.mark.unit
def test_save_creates_private_dir_and_utf8_file_with_chinese_channel_name(tmp_path):
    """保存后目录 0700、文件 0600；中文渠道名以 UTF-8 原样写入且可无损读回"""
    home = tmp_path / "home"
    home.mkdir()
    path = home / ".infinicorp" / "config.json"
    config = ModelConfig(
        version=1,
        default_model="mdl-1",
        channels=[
            ChannelEntry(
                id="ch-1",
                name="硅基流动·旗舰渠道",
                base_url="https://api.example.com/v1/",
                api_key="sk-secret-测试",
                models=[
                    ModelEntry(
                        id="mdl-1",
                        name="深度求索 V3",
                        model="deepseek-ai/DeepSeek-V3",
                    )
                ],
            )
        ],
    )
    save_config(config, path)

    assert os.stat(path.parent).st_mode & 0o777 == 0o700
    assert os.stat(path).st_mode & 0o777 == 0o600
    raw = path.read_text(encoding="utf-8")
    assert "硅基流动·旗舰渠道" in raw
    assert "深度求索 V3" in raw
    assert list(path.parent.glob("*.tmp")) == []

    loaded = load_config(path)
    channel = loaded.channels[0]
    assert channel.name == "硅基流动·旗舰渠道"
    assert channel.base_url == "https://api.example.com/v1"
    assert channel.api_key == "sk-secret-测试"
    assert channel.models[0].name == "深度求索 V3"
    assert loaded.default_model == "mdl-1"


@pytest.mark.unit
def test_resolve_model_default_alias_and_errors():
    """default 解析到默认模型；只接受模型标识，未知引用给出明确中文错误"""
    config = ModelConfig(
        version=1,
        default_model="mdl-a",
        channels=[
            ChannelEntry(
                id="ch-a",
                name="渠道甲",
                base_url="https://a.example/v1",
                api_key="key-a",
                models=[
                    ModelEntry(id="mdl-a", name="模型甲", model="shared-name")
                ],
            ),
            ChannelEntry(
                id="ch-b",
                name="渠道乙",
                base_url="https://b.example/v1",
                api_key="key-b",
                models=[
                    ModelEntry(id="mdl-b", name="模型乙", model="shared-name")
                ],
            ),
        ],
    )
    resolved = resolve_model(config, "default")
    assert resolved.channel.id == "ch-a"
    assert resolved.model.id == "mdl-a"
    assert resolve_model(config, None).model.id == "mdl-a"
    assert resolve_model(config, "mdl-b").channel.id == "ch-b"
    with pytest.raises(ModelConfigError, match="模型未配置"):
        resolve_model(config, "shared-name")
    with pytest.raises(ModelConfigError, match="模型未配置"):
        resolve_model(config, "不存在")
    with pytest.raises(ModelConfigError, match="至少添加一个模型"):
        resolve_model(ModelConfig(version=1, default_model=None, channels=[]), None)


@pytest.mark.unit
def test_host_llm_client_resolves_channel_and_upstream_model_not_env(tmp_path, monkeypatch):
    """宿主进程（本地模式）按模型配置取渠道、密钥与上游模型名，忽略旧 LLM_* 环境变量"""
    from backend.llm.client import LLMClient

    path = tmp_path / "config.json"
    save_config(
        ModelConfig(
            version=1,
            default_model="mdl-x",
            channels=[
                ChannelEntry(
                    id="ch-x",
                    name="本地中文渠道",
                    base_url="https://configured.example/v1",
                    api_key="configured-key",
                    models=[
                        ModelEntry(id="mdl-x", name="上游模型", model="upstream-model-x")
                    ],
                )
            ],
        ),
        path,
    )
    monkeypatch.setenv("INFINICORP_CONFIG_PATH", str(path))
    monkeypatch.delenv("INFINICORP_PROJECT_ID", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "env-key")
    monkeypatch.setenv("LLM_API_BASE", "http://env.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "env-model")

    client = LLMClient("mdl-x")
    assert str(client.client.base_url).rstrip("/") == "https://configured.example/v1"
    assert client.client.api_key == "configured-key"
    assert client.model == "upstream-model-x"

    default_client = LLMClient()
    assert default_client.model == "upstream-model-x"


@pytest.mark.unit
def test_project_container_llm_client_uses_runtime_config(tmp_path, monkeypatch):
    """项目容器内只按私有运行时配置连宿主网关，不读 LLM_* 环境变量，也不读用户配置文件"""
    from backend.core.runtime_config import (
        RUNTIME_CONFIG_FILENAME,
        write_runtime_config,
    )
    from backend.llm.client import LLMClient

    monkeypatch.setenv("INFINICORP_PROJECT_ID", "p-container")
    monkeypatch.setenv("INFINICORP_RUNTIME_CONFIG", str(tmp_path / RUNTIME_CONFIG_FILENAME))
    monkeypatch.setenv("LLM_API_BASE", "http://env.invalid/v1")
    monkeypatch.setenv("LLM_API_KEY", "env-token-should-not-use")
    monkeypatch.setenv("LLM_MODEL", "env-model-should-not-use")
    write_runtime_config(
        tmp_path,
        project_id="p-container",
        model_gateway_url="http://host.docker.internal:8890/v1",
        model_gateway_token="runtime-token-xyz",
        model_alias="default",
        host_api_url="http://host.docker.internal:8800",
        host_bridge_token="host-token-xyz",
    )

    client = LLMClient("mdl-abc")
    assert str(client.client.base_url).rstrip("/") == "http://host.docker.internal:8890/v1"
    assert client.client.api_key == "runtime-token-xyz"
    assert client.model == "mdl-abc"
    assert LLMClient().model == "default"


# ─── 前端调用的配置接口（ASGI） ───────────────────────────

@pytest.mark.integration
async def test_model_config_api_starts_empty_and_crud_roundtrip(
    client, tmp_path, monkeypatch
):
    """前端接口初始为空；增改删支持中文渠道名，密钥不回传，默认模型自动维护"""
    path = tmp_path / ".infinicorp" / "config.json"
    monkeypatch.setenv("INFINICORP_CONFIG_PATH", str(path))

    initial = await client.get("/model-config")
    assert initial.status_code == 200, initial.text
    assert initial.json() == {"version": 1, "default_model": None, "channels": []}

    created = await client.post(
        "/model-config/channels",
        json={
            "name": "硅基流动主渠道",
            "base_url": "https://api.siliconflow.cn/v1/",
            "api_key": "sk-secret-key-123",
            "models": [
                {"name": "深度求索 V3", "model": "deepseek-ai/DeepSeek-V3"}
            ],
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert "sk-secret-key-123" not in created.text
    assert len(body["channels"]) == 1
    channel = body["channels"][0]
    assert channel["name"] == "硅基流动主渠道"
    assert channel["base_url"] == "https://api.siliconflow.cn/v1"
    assert channel["has_api_key"] is True
    assert "api_key" not in channel
    assert channel["id"].startswith("ch_")
    assert channel["models"][0]["id"].startswith("mdl_")
    model_id = channel["models"][0]["id"]
    assert body["default_model"] == model_id

    assert path.exists()
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert os.stat(path.parent).st_mode & 0o777 == 0o700
    raw = path.read_text(encoding="utf-8")
    assert "硅基流动主渠道" in raw
    assert "深度求索 V3" in raw

    second = await client.post(
        "/model-config/channels",
        json={
            "name": "本地 Ollama",
            "base_url": "http://127.0.0.1:11434/v1",
            "models": [{"name": "千问", "model": "qwen2.5"}],
        },
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["default_model"] == model_id
    assert [c["name"] for c in second_body["channels"]] == [
        "硅基流动主渠道",
        "本地 Ollama",
    ]

    updated = await client.put(
        f"/model-config/channels/{channel['id']}",
        json={
            "name": "硅基流动（备用）",
            "base_url": "https://api.siliconflow.cn/v1",
            "models": [
                {"id": model_id, "name": "深度求索 V3", "model": "deepseek-ai/DeepSeek-V3"},
                {"name": "深度求索 R1", "model": "deepseek-ai/DeepSeek-R1"},
            ],
        },
    )
    assert updated.status_code == 200, updated.text
    updated_body = updated.json()
    updated_channel = updated_body["channels"][0]
    assert updated_channel["name"] == "硅基流动（备用）"
    assert updated_channel["has_api_key"] is True
    assert updated_channel["models"][0]["id"] == model_id
    assert len(updated_channel["models"]) == 2
    assert "sk-secret-key-123" in path.read_text(encoding="utf-8")

    other_model_id = updated_body["channels"][1]["models"][0]["id"]
    default_changed = await client.put(
        "/model-config/default-model", json={"model_id": other_model_id}
    )
    assert default_changed.status_code == 200, default_changed.text
    assert default_changed.json()["default_model"] == other_model_id

    deleted = await client.delete(f"/model-config/channels/{channel['id']}")
    assert deleted.status_code == 200, deleted.text
    remaining = deleted.json()
    assert len(remaining["channels"]) == 1
    assert remaining["channels"][0]["name"] == "本地 Ollama"
    assert remaining["default_model"] == other_model_id

    deleted_second = await client.delete(
        f"/model-config/channels/{remaining['channels'][0]['id']}"
    )
    assert deleted_second.status_code == 200, deleted_second.text
    assert deleted_second.json() == {
        "version": 1,
        "default_model": None,
        "channels": [],
    }


@pytest.mark.integration
async def test_model_config_api_validates_and_reports_broken_file(
    client, tmp_path, monkeypatch
):
    """非法地址、空名称与损坏的配置文件都返回可读错误，不悄悄破坏已有配置"""
    path = tmp_path / "config.json"
    monkeypatch.setenv("INFINICORP_CONFIG_PATH", str(path))

    bad_url = await client.post(
        "/model-config/channels",
        json={
            "name": "中文渠道",
            "base_url": "not-a-url",
            "models": [{"name": "模型", "model": "m"}],
        },
    )
    assert bad_url.status_code == 400
    assert "接口地址" in bad_url.json()["detail"]

    blank_name = await client.post(
        "/model-config/channels",
        json={
            "name": "   ",
            "base_url": "https://api.example.com/v1",
            "models": [{"name": "模型", "model": "m"}],
        },
    )
    assert blank_name.status_code == 400
    assert "渠道名称不能为空" in blank_name.json()["detail"]
    assert not path.exists()

    path.write_text("{broken", encoding="utf-8")
    broken = await client.get("/model-config")
    assert broken.status_code == 500
    assert "不是合法 JSON" in broken.json()["detail"]
