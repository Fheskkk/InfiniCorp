"""项目资源表单：校验、存储、只读上下文与环境变量注入"""

import json
import uuid

import pytest

from blackboard_helpers import (
    FakeHub, LEADER_REPLY, install_fake_llm, running_project, tool_response,
)
from backend.core.controller import controller
from backend.core.project_resources import (
    ResourceValidationError,
    list_resources,
    readonly_summary,
    replace_resources,
    resource_env,
    validate_resources,
)
from backend.core.project_service_manager import ProjectServiceManager
from backend.core.project_store import ProjectStore
from backend.core.runtime_config import safe_child_env


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


@pytest.fixture
async def container_runtime(data_root, monkeypatch):
    manager = ProjectServiceManager(data_root=data_root, use_docker=False)
    manager.set_ws_broadcast(controller._broadcast)
    previous = controller.project_services
    controller.project_services = manager
    monkeypatch.setenv("INFINICORP_PROJECT_RUNTIME", "container")
    yield manager
    controller.project_services = previous
    for pid in list(manager._services):
        await manager._stop_transport(pid)


def test_resource_validation_rejects_invalid_keys():
    """资源表单拒绝空键、非法环境变量名、保留键与重复键"""
    ok = validate_resources([
        {"key": "LLM_API_KEY", "value": "sk-test", "note": "项目 LLM 密钥"},
        {"key": "ASR_API_KEY", "value": "asr-test", "note": ""},
    ])
    assert [row["key"] for row in ok] == ["LLM_API_KEY", "ASR_API_KEY"]

    cases = [
        ([{"key": "", "value": "x", "note": ""}], "键不能为空"),
        ([{"key": "1BAD", "value": "x", "note": ""}], "键不合法"),
        ([{"key": "BAD-KEY", "value": "x", "note": ""}], "键不合法"),
        ([{"key": "PATH", "value": "x", "note": ""}], "系统保留名称"),
        ([{"key": "INFINICORP_PROJECT_ID", "value": "x", "note": ""}], "系统保留名称"),
        ([{"key": "A", "value": "1", "note": ""}, {"key": "A", "value": "2", "note": ""}], "键重复"),
        ("not-a-list", "必须是列表"),
    ]
    for rows, message in cases:
        with pytest.raises(ResourceValidationError, match=message):
            validate_resources(rows)


async def test_resource_storage_roundtrip_and_readonly_view(tmp_path):
    """资源保存后可按用户视图读回；智能体只读视图只有键和备注，环境变量映射含值"""
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.initialize(name="资源项目", leader_id_card="123456789012345678")
    try:
        rows = [
            {"key": "LLM_API_KEY", "value": "sk-secret", "note": "纠错模型密钥"},
            {"key": "ASR_API_KEY", "value": "asr-secret", "note": "转写密钥"},
        ]
        saved = await replace_resources(store.db, "project-a", rows)
        assert saved == rows
        assert await list_resources(store.db, "project-a") == rows

        summary = await readonly_summary(store.db, "project-a")
        assert summary == [
            {"key": "LLM_API_KEY", "note": "纠错模型密钥"},
            {"key": "ASR_API_KEY", "note": "转写密钥"},
        ]
        assert all("value" not in item for item in summary)

        env = await resource_env(store.db, "project-a")
        assert env == {"LLM_API_KEY": "sk-secret", "ASR_API_KEY": "asr-secret"}

        await replace_resources(store.db, "project-a", [
            {"key": "SEARCH_API_KEY", "value": "tavily", "note": "搜索"},
        ])
        assert await resource_env(store.db, "project-a") == {"SEARCH_API_KEY": "tavily"}
    finally:
        await store.close()


async def test_project_resources_api_roundtrip_and_validation(client, container_runtime):
    """项目资源接口可读写完整表单，非法行返回 400 中文原因且不改动已有数据"""
    created = await client.post(
        "/projects",
        json={"name": f"资源接口-{uuid.uuid4().hex[:6]}", "description": "资源测试"},
    )
    assert created.status_code == 200, created.text
    pid = created.json()["project"]["id"]
    try:
        missing = await client.get("/projects/从未存在的项目/resources")
        assert (missing.status_code, missing.json()) == (404, {"detail": "项目不存在"})
        initial = await client.get(f"/projects/{pid}/resources")
        assert initial.status_code == 200, initial.text
        assert initial.json() == {"resources": []}

        rows = [
            {"key": "LLM_API_KEY", "value": "sk-api-secret", "note": "项目纠错模型"},
            {"key": "ASR_API_KEY", "value": "asr-api-secret", "note": "项目转写"},
        ]
        saved = await client.put(
            f"/projects/{pid}/resources", json={"resources": rows},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json() == {"resources": rows}
        loaded = await client.get(f"/projects/{pid}/resources")
        assert loaded.json() == {"resources": rows}

        bad = await client.put(
            f"/projects/{pid}/resources",
            json={"resources": [{"key": "1BAD", "value": "x", "note": ""}]},
        )
        assert bad.status_code == 400, bad.text
        assert "键不合法" in bad.json()["detail"]
        unchanged = await client.get(f"/projects/{pid}/resources")
        assert unchanged.json() == {"resources": rows}
    finally:
        await client.delete(f"/projects/{pid}")


def test_safe_child_env_filters_platform_model_env_and_applies_resources(monkeypatch):
    """子进程环境不继承平台模型变量；项目资源同名键可以覆盖并生效"""
    monkeypatch.setenv("LLM_API_BASE", "http://host.docker.internal:8890/v1")
    monkeypatch.setenv("LLM_API_KEY", "platform-token")
    monkeypatch.setenv("LLM_MODEL", "default")
    monkeypatch.setenv("INFINICORP_HOST_API", "http://host.docker.internal:8800")
    monkeypatch.setenv("INFINICORP_PROBE", "keep")
    monkeypatch.setenv("ASR_API_KEY", "platform-asr-old")

    env = safe_child_env({"ASR_API_KEY": "project-asr", "LLM_API_KEY": "project-llm"})
    assert env["INFINICORP_PROBE"] == "keep"
    assert env["ASR_API_KEY"] == "project-asr"
    assert env["LLM_API_KEY"] == "project-llm"
    assert "LLM_API_BASE" not in env
    assert "LLM_MODEL" not in env
    assert "INFINICORP_HOST_API" not in env


async def test_agent_sees_resource_notes_but_not_values_in_context(tmp_path, fake_llm):
    """智能体上下文显示项目资源的键和备注，不出现资源值"""
    async with running_project(tmp_path, with_member=False) as service:
        await replace_resources(service.store.db, "project-a", [
            {"key": "LLM_API_KEY", "value": "very-secret-value-123", "note": "项目纠错模型密钥"},
        ])
        await service.chat("查看当前项目资源")
        assert fake_llm.calls, "没有模型调用记录"
        text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "【项目资源】" in text
        assert "LLM_API_KEY：项目纠错模型密钥" in text
        assert "very-secret-value-123" not in text


async def test_shell_exec_gets_resource_env_and_platform_model_env_is_hidden(
    tmp_path, fake_llm,
):
    """shell_exec 能读到项目资源，但读不到平台模型网关环境变量"""
    async with running_project(tmp_path, with_member=False) as service:
        await replace_resources(service.store.db, "project-a", [
            {"key": "LLM_API_KEY", "value": "project-llm-secret", "note": "项目 LLM"},
            {"key": "ASR_API_KEY", "value": "project-asr-secret", "note": "项目 ASR"},
        ])
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["shell_exec"]})),
            tool_response(("shell_exec", {
                "command": 'printf "%s|%s|%s" "$LLM_API_KEY" "$ASR_API_KEY" "$LLM_API_BASE"',
            })),
            LEADER_REPLY,
        ]
        await service.chat("检查项目资源环境变量")
        rows = await service.store.db.fetch_all(
            "SELECT output FROM tool_calls WHERE tool_name = 'shell_exec' "
            "ORDER BY id DESC LIMIT 1"
        )
        assert rows, "shell_exec 没有执行记录"
        result = json.loads(rows[0]["output"])
        assert result["exit_code"] == 0
        assert result["stdout"] == "project-llm-secret|project-asr-secret|"
