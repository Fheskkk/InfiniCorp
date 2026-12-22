"""公司/项目生命周期与运行时编排。"""

import uuid

import pytest

from blackboard_helpers import FakeHub, install_fake_llm
from backend.core.controller import controller
from backend.core.project_manager import get_project_manager
from backend.core.project_runtime import ProjectRuntime
from backend.db.database import get_project_dir, get_project_sandbox_dir

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


@pytest.fixture
async def project(client):
    created: list[str] = []

    async def _make(name: str = "项目", description: str = "spec", **extra) -> dict:
        resp = await client.post(
            "/projects",
            json={"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": description, **extra},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        created.append(body["project"]["id"])
        return body["project"]

    yield _make

    for pid in created:
        rt = controller.runtimes.pop(pid, None)
        if rt is not None:
            await rt.stop()
        await client.delete(f"/projects/{pid}")


async def row(db, project_id: str) -> dict | None:
    return await db.fetch_one("SELECT * FROM projects WHERE id = ?", (project_id,))


async def test_create_response_has_current_fields_and_workspace(client, db, project):
    """创建公司返回当前项目行并自动启动，工作区与提示词已就绪，没有 Leader 字段。"""
    p = await project("生命周期", description="说明")
    assert p["status"] == "active"
    assert p["started"] == 1
    assert p["run_state"] == "working"
    assert p["runtime_mode"] == "host"
    assert "leader_id_card" not in p and "leader_status" not in p
    stored = await row(db, p["id"])
    assert stored["run_state"] == "working"
    assert get_project_dir(p["id"]).is_dir()
    assert get_project_sandbox_dir(p["id"]).is_dir()


async def test_get_unknown_404_and_list_items_are_full_rows(client, db, project):
    """不存在项目 404；列表项是完整项目行。"""
    p = await project()
    missing = await client.get("/projects/从未存在")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "项目不存在"
    listed = (await client.get("/projects?status=all")).json()["projects"]
    found = next(item for item in listed if item["id"] == p["id"])
    assert {"id", "name", "description", "status", "run_state", "started"} <= set(found)


async def test_list_status_filters_and_order_by_updated_at(client, project):
    """working 默认只返回 active；all 返回全部；按 updated_at 倒序。"""
    first = await project("甲")
    second = await project("乙")
    await client.put(f"/projects/{first['id']}", json={"description": "刚刚更新"})
    active = (await client.get("/projects")).json()["projects"]
    ids = [item["id"] for item in active]
    assert first["id"] in ids and second["id"] in ids
    assert ids.index(first["id"]) < ids.index(second["id"])
    all_items = (await client.get("/projects?status=all")).json()["projects"]
    assert {first["id"], second["id"]} <= {item["id"] for item in all_items}
    assert (await client.get("/projects?status=不存在的状态")).json()["projects"] == []


async def test_update_project_fields_and_validation(client, project):
    """PUT 更新名称与描述；名称空白 422、描述超长 422、不存在 404。"""
    p = await project("原名称")
    updated = await client.put(
        f"/projects/{p['id']}", json={"name": "新名称", "description": "新描述"},
    )
    assert updated.status_code == 200
    assert updated.json()["project"]["name"] == "新名称"
    assert updated.json()["project"]["description"] == "新描述"
    blank = await client.put(f"/projects/{p['id']}", json={"name": "   "})
    assert blank.status_code == 422
    too_long = await client.put(f"/projects/{p['id']}", json={"description": "x" * 2001})
    assert too_long.status_code == 422
    missing = await client.put("/projects/不存在", json={"name": "x"})
    assert missing.status_code == 404


async def test_rename_company_updates_profile_and_assembled_prompt(client, project):
    """公司改名后，黑板公司资料与下一次组装的提示词都使用新名称。"""
    p = await project("旧公司名")
    old_name = p["name"]
    new_name = f"新公司名-{uuid.uuid4().hex[:6]}"
    response = await client.put(f"/projects/{p['id']}", json={"name": new_name})
    assert response.status_code == 200, response.text
    assert response.json()["project"]["name"] == new_name

    runtime = controller.runtimes[p["id"]]
    profile = await runtime.get_company_profile()
    assert profile is not None, "公司资料事实不应丢失"
    assert profile["company_name"] == new_name
    profile_text = await runtime.company_profile_text()
    assert f"公司名称：{new_name}" in profile_text
    assert old_name not in profile_text

    assembled = await runtime.program.assembler.assemble(
        execution_id="rename-check",
        kind="coordinator",
        trigger="user_message",
        input_text="你好",
    )
    system_text = "\n".join(str(m.get("content", "")) for m in assembled.messages)
    assert f"公司名称：{new_name}" in system_text
    assert old_name not in system_text


async def test_create_validation_and_description_defaults(client):
    """创建校验 name 必填非空白与长度上限；description 可空；未知模板 400。"""
    for payload in ({}, {"name": ""}, {"name": "   "}, {"name": "x" * 121}):
        resp = await client.post("/projects", json=payload)
        assert resp.status_code == 422, (payload, resp.text)
    resp = await client.post(
        "/projects", json={"name": "名称保留空格 ", "description": ""},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()["project"]
    assert body["name"] == "名称保留空格 "
    await client.delete(f"/projects/{body['id']}")
    bad = await client.post("/projects", json={"name": "坏模板", "template": "nope"})
    assert bad.status_code == 400 and "未知的公司模板" in bad.json()["detail"]


async def test_stop_runtime_preserves_status_and_is_idempotent(client, project, db):
    """sandbox/stop 停止运行时但保留 active 状态；再次调用仍成功；未知项目 404。"""
    p = await project()
    stopped = await client.post(f"/projects/{p['id']}/sandbox/stop")
    assert stopped.status_code == 200
    stored = await row(db, p["id"])
    assert stored["status"] == "active"
    assert stored["started"] == 0
    again = await client.post(f"/projects/{p['id']}/sandbox/stop")
    assert again.status_code == 200
    missing = await client.post("/projects/不存在/sandbox/stop")
    assert missing.status_code == 404


async def test_ensure_runtime_rebuilds_and_logs_resume(client, project, db):
    """运行时被移除后，读取状态会按已启动项目重建并记录服务恢复日志。"""
    p = await project()
    runtime = controller.runtimes.pop(p["id"])
    await runtime.stop()
    state = (await client.get(f"/projects/{p['id']}/state")).json()
    assert state["started"] is True
    rows = await db.fetch_all(
        "SELECT * FROM activity_log WHERE project_id = ? AND type = 'service_resumed'",
        (p["id"],),
    )
    assert len(rows) == 1


async def test_state_skeleton_when_runtime_absent(client):
    """归档或无运行时的项目返回空壳状态（无 agents 字段）。"""
    state = (await client.get("/projects/从未存在的项目/state")).json()
    assert state == {
        "started": False, "mode": "none", "blackboard": {}, "chat_history": [],
    }


async def test_blackboard_endpoint_has_eight_blocks(client, project):
    """黑板接口返回 8 个分区并与状态查询一致。"""
    p = await project()
    state = (await client.get(f"/projects/{p['id']}/state")).json()
    blackboard = (await client.get(f"/projects/{p['id']}/blackboard")).json()["blackboard"]
    assert set(blackboard) == {
        "prompts", "tasks", "outputs", "facts",
        "artifacts", "failures", "claims", "delivery",
    }
    assert blackboard == state["blackboard"]


async def test_archive_and_restore_status(client, project, db):
    """归档标记 archived/started=0/stopped；恢复只把状态改回 active。"""
    p = await project("归档")
    archived = await client.post(f"/projects/{p['id']}/archive")
    assert archived.status_code == 200
    assert archived.json()["project"]["status"] == "archived"
    stored = await row(db, p["id"])
    assert (stored["status"], stored["started"], stored["run_state"]) == (
        "archived", 0, "stopped",
    )
    restored = await client.post(f"/projects/{p['id']}/restore")
    assert restored.status_code == 200
    stored = await row(db, p["id"])
    assert stored["status"] == "active"


async def test_delete_removes_row_and_tree_and_stops_runtime(client, project, db):
    """删除项目停止运行时并删除全局行与整个项目目录；不存在项目 404。"""
    p = await project("删除")
    rt = controller.runtimes.get(p["id"])
    assert rt is not None
    resp = await client.delete(f"/projects/{p['id']}")
    assert resp.status_code == 200
    assert await row(db, p["id"]) is None
    assert p["id"] not in controller.runtimes
    assert not get_project_dir(p["id"]).exists()
    missing = await client.delete("/projects/不存在")
    assert missing.status_code == 404


async def test_direct_runtime_start_uses_sandbox_or_local_and_stops(tmp_path, monkeypatch):
    """ProjectRuntime 可独立启动/停止并记录当前模式。"""
    from backend.core.project_store import ProjectStore

    store = ProjectStore("standalone", data_root=tmp_path)
    await store.initialize(name="独立运行时")
    await store.close()
    pm = await get_project_manager()
    runtime = ProjectRuntime("standalone", pm, broadcast=None)
    info = await runtime.start()
    try:
        assert info["mode"] in ("local", "sandbox")
        assert runtime.started is True
        assert runtime.program is not None
    finally:
        await runtime.stop()
        assert runtime.started is False