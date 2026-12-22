"""用户入口由项目服务提供（进程内项目服务后端，不连 Docker）。"""
import asyncio
import uuid

import pytest

from blackboard_helpers import FakeHub, install_fake_llm
from backend.core.controller import controller
from backend.core.project_service_manager import ProjectServiceManager
from backend.core.project_store import ProjectStore

pytestmark = pytest.mark.integration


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


async def _create(client, prefix="容器项目"):
    response = await client.post(
        "/projects",
        json={"name": f"{prefix}-{uuid.uuid4().hex[:6]}", "description": "项目目标"},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _row(db, pid):
    return await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))


async def _project_row(store, pid):
    await store.open(read_only=True)
    try:
        return await store.get_project()
    finally:
        await store.close()


async def test_create_failure_rolls_back_host_records(
    client, db, container_runtime, monkeypatch,
):
    """创建中途失败时回滚全局项目行与项目目录。"""
    async def _project_ids():
        return {row["id"] for row in await db.fetch_all("SELECT id FROM projects")}

    def _project_dirs():
        root = container_runtime.data_root / "projects"
        return {path.name for path in root.iterdir()} if root.is_dir() else set()

    before_projects = await _project_ids()
    before_dirs = _project_dirs()

    async def fail(_project_id):
        raise RuntimeError("容器启动失败")

    monkeypatch.setattr(container_runtime, "ensure_started", fail)
    with pytest.raises(RuntimeError):
        await container_runtime.create_project("回滚验收", "")

    assert await _project_ids() == before_projects
    assert _project_dirs() == before_dirs


async def test_chat_and_state_come_from_project_service(
    client, db, container_runtime,
):
    """用户对话只写项目库，宿主不建运行时；状态来自项目服务。"""
    body = await _create(client)
    pid = body["project"]["id"]
    assert "leader" not in body

    chat = await client.post(f"/projects/{pid}/chat", json={"content": "开始干活"})
    assert chat.status_code == 200, chat.text
    assert chat.json()["content"]
    assert pid not in controller.runtimes

    global_conversations = await db.fetch_all(
        "SELECT * FROM conversations WHERE project_id = ?", (pid,)
    )
    assert global_conversations == []

    store = ProjectStore(pid, data_root=container_runtime.data_root)
    await store.open(read_only=True)
    try:
        rows = await store.db.fetch_all(
            "SELECT * FROM conversations WHERE project_id = ?", (pid,)
        )
        assert [row["role"] for row in rows][-2:] == ["user", "assistant"]
        assert all("agent_id" not in row for row in rows)
    finally:
        await store.close()

    state = (await client.get(f"/projects/{pid}/state")).json()
    assert state["mode"] == "container"
    assert any(m["content"] == "开始干活" for m in state["chat_history"])
    assert "agents" not in state
    await client.delete(f"/projects/{pid}")


async def test_queries_read_project_database(client, container_runtime):
    """运行状态、任务、活动日志与黑板查询来自项目服务。"""
    body = await _create(client)
    pid = body["project"]["id"]

    runtime = await client.get(f"/projects/{pid}/runtime")
    assert runtime.status_code == 200
    assert runtime.json()["state"] == "working"
    assert runtime.json()["budget"]["used"] >= 0

    tasks = await client.get(f"/projects/{pid}/tasks")
    assert tasks.json() == {"tasks": []}

    activity = await client.get(f"/projects/{pid}/activity")
    assert activity.status_code == 200
    assert any(item["type"] == "context_read" for item in activity.json()["items"])

    state = (await client.get(f"/projects/{pid}/state")).json()
    blackboard = (await client.get(f"/projects/{pid}/blackboard")).json()["blackboard"]
    assert set(blackboard) == {
        "prompts", "tasks", "outputs", "facts",
        "artifacts", "failures", "claims", "delivery",
    }
    assert blackboard == state["blackboard"]
    await client.delete(f"/projects/{pid}")


async def test_pause_resume_stop_reopen_forward_to_project_service(
    client, db, container_runtime,
):
    """暂停 / 继续 / 停止 / 重新开启写项目库并同步全局管理行。"""
    body = await _create(client)
    pid = body["project"]["id"]
    store = ProjectStore(pid, data_root=container_runtime.data_root)

    pause = await client.post(f"/projects/{pid}/runtime/pause")
    assert pause.status_code == 200
    assert (await _row(db, pid))["run_state"] == "paused"
    assert (await _project_row(store, pid))["run_state"] == "paused"

    resume = await client.post(f"/projects/{pid}/runtime/resume")
    assert resume.status_code == 200
    assert (await _row(db, pid))["run_state"] == "working"
    await asyncio.sleep(0.05)

    stop = await client.post(f"/projects/{pid}/runtime/stop")
    assert stop.status_code == 200
    stopped = await _row(db, pid)
    assert stopped["status"] == "archived"
    assert stopped["run_state"] == "stopped"
    assert stopped["started"] == 0
    assert pid not in container_runtime._services

    reopen = await client.post(f"/projects/{pid}/runtime/reopen")
    assert reopen.status_code == 200
    reopened = await _row(db, pid)
    assert reopened["status"] == "active"
    assert reopened["run_state"] == "working"
    assert pid in container_runtime._services
    await client.delete(f"/projects/{pid}")


async def test_delete_removes_service_and_project_data(
    client, db, container_runtime, data_root,
):
    """删除项目先停服务，再删全局行与项目目录。"""
    body = await _create(client, "删除项目")
    pid = body["project"]["id"]
    await client.post(f"/projects/{pid}/runtime/pause")

    deleted = await client.delete(f"/projects/{pid}")
    assert deleted.status_code == 200
    assert await _row(db, pid) is None
    assert pid not in container_runtime._services
    assert not (data_root / "projects" / pid).exists()


async def test_retry_unknown_execution_returns_404(client, container_runtime):
    """对不存在的执行调用重试，接口返回 404 且说明执行不存在。"""
    body = await _create(client, "重试不存在")
    pid = body["project"]["id"]
    response = await client.post(f"/projects/{pid}/executions/does-not-exist/retry")
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "执行不存在", response.text
    await client.delete(f"/projects/{pid}")


async def test_retry_on_stopped_project_is_rejected_without_restarting_service(
    client, container_runtime,
):
    """项目停止后重试执行会被拒绝，且不会重新拉起项目服务。"""
    body = await _create(client, "停止后重试")
    pid = body["project"]["id"]
    stop = await client.post(f"/projects/{pid}/runtime/stop")
    assert stop.status_code == 200, stop.text
    assert pid not in container_runtime._services

    response = await client.post(f"/projects/{pid}/executions/any-execution-id/retry")
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "项目当前不可处理消息", response.text
    assert pid not in container_runtime._services
    await client.delete(f"/projects/{pid}")