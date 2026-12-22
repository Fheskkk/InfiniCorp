"""黑板运行时、内部入口与恢复行为（无智能体/Leader 概念）。"""

import asyncio

import pytest

from blackboard_helpers import FakeHub, install_fake_llm, running_project, seed_project, wait_for
from backend.core.runtime_mode import CONTAINER, HOST, project_runtime_mode


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_default_is_container_and_host_must_be_explicit(monkeypatch):
    """默认使用容器运行时，宿主模式仅在显式配置时启用。"""
    monkeypatch.delenv("INFINICORP_PROJECT_RUNTIME", raising=False)
    assert project_runtime_mode() == CONTAINER
    monkeypatch.setenv("INFINICORP_PROJECT_RUNTIME", "host")
    assert project_runtime_mode() == HOST


async def test_user_entry_reads_blackboard_and_execution_facts(tmp_path):
    """内部入口返回黑板任务、统一执行与活动日志，用户对话入口可用。"""
    import httpx

    from backend.core.project_service import create_project_service_app

    async with running_project(tmp_path) as service:
        published = await service.runtime.program.tasks.publish(
            title="入口事实来源", description="返回黑板任务", source="model",
        )
        task_id = published["task"]["id"]

        async def delivered():
            task = await service.runtime.program.tasks.get(task_id)
            return task if task["status"] == "delivered" else None

        await wait_for(delivered)
        app = create_project_service_app(service)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://project.internal"
        ) as client:
            tasks = (await client.get("/internal/tasks")).json()["tasks"]
            assert any(
                item["id"] == task_id and item["status"] == "delivered"
                for item in tasks
            )
            state = (await client.get("/internal/state")).json()
            assert "prompts" in state["blackboard"]
            assert "tasks" in state["blackboard"]
            assert "outputs" in state["blackboard"]
            activity = (await client.get("/internal/activity")).json()["items"]
            assert any(row["type"] == "task_output" for row in activity)
            chat = await client.post("/internal/chat", json={"content": "入口对话"})
            assert chat.status_code == 200
        executions = await service.store.db.fetch_all(
            "SELECT trigger_type, status FROM work_executions "
            "WHERE trigger_type = 'user_message'"
        )
        assert executions and executions[-1]["status"] == "succeeded"


async def test_paused_state_holds_tasks_until_resumed(tmp_path):
    """暂停时任务不被调度，恢复 working 后才执行。"""
    from backend.core.project_service import ProjectService

    await seed_project(tmp_path)
    store = __import__("backend.core.project_store", fromlist=["ProjectStore"]).ProjectStore(
        "project-a", data_root=tmp_path,
    )
    await store.open()
    await store.db.execute("UPDATE projects SET run_state = 'paused' WHERE id = 'project-a'")
    await store.db.commit()
    await store.close()

    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        published = await service.runtime.program.tasks.publish(
            title="暂停期任务", description="不应执行", source="model",
        )
        task_id = published["task"]["id"]
        task = await service.runtime.program.tasks.get(task_id)
        assert task["status"] == "ready"
        executions = await service.store.db.fetch_all(
            "SELECT * FROM work_executions WHERE trigger_type = 'task_ready'"
        )
        assert executions == []

        await service.store.db.execute(
            "UPDATE projects SET run_state = 'working' WHERE id = 'project-a'"
        )
        await service.store.db.commit()
        await service.runtime.program.tasks.schedule_ready()

        async def delivered():
            current = await service.runtime.program.tasks.get(task_id)
            return current if current["status"] == "delivered" else None

        await wait_for(delivered)
    finally:
        await service.stop()


async def test_interrupted_execution_is_cancelled_not_delivered(tmp_path):
    """重启前 running 的统一执行标记取消，不产生成功交付。"""
    from backend.core.project_service import ProjectService

    await seed_project(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    execution_id = "interrupted-execution"
    event_id = "interrupted-event"
    now = "2026-12-10T00:00:00"
    await first.store.db.execute(
        "INSERT INTO runtime_events (event_id, project_id, type, payload, status, "
        "attempt_count, created_at, updated_at) VALUES (?, 'project-a', 'user_message', '{}', "
        "'running', 1, ?, ?)",
        (event_id, now, now),
    )
    await first.store.db.execute(
        "INSERT INTO work_executions (execution_id, project_id, kind, trigger_type, "
        "trigger_event_id, status, input_text, created_at, started_at) "
        "VALUES (?, 'project-a', 'coordinator', 'user_message', ?, 'running', "
        "'中断前输入', ?, ?)",
        (execution_id, event_id, now, now),
    )
    await first.store.db.commit()
    first.runtime.started = False
    first.runtime.program.started = False
    if first.runtime._scheduler_task is not None:
        first.runtime._scheduler_task.cancel()
        try:
            await first.runtime._scheduler_task
        except asyncio.CancelledError:
            pass
    await first.store.close()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        restored = await second.get_execution(execution_id)
        assert restored["execution"]["status"] == "cancelled"
        assert "容器中断" in restored["execution"]["error"]
        deliveries = await second.runtime.blackboard.read(block="delivery")
        assert not any(execution_id in row["key"] for row in deliveries)
    finally:
        await second.stop()