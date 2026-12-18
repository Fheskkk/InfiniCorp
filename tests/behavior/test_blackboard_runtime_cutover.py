"""黑板运行时、入口与恢复行为（不冒充真实 Docker 验收）。"""

import asyncio

from blackboard_helpers import running_project
from backend.core.runtime_mode import CONTAINER, HOST, project_runtime_mode

async def test_default_is_container_and_host_must_be_explicit(monkeypatch):
    """ 默认使用容器运行时，宿主模式仅在显式配置时启用。"""
    monkeypatch.delenv("INFINICORP_PROJECT_RUNTIME", raising=False)
    assert project_runtime_mode() == CONTAINER
    monkeypatch.setenv("INFINICORP_PROJECT_RUNTIME", "host")
    assert project_runtime_mode() == HOST

async def test_user_entry_reads_blackboard_and_execution_facts(tmp_path):
    """ 内部入口返回黑板任务与统一执行数据，用户提需求方式不变。"""
    import httpx

    from backend.core.project_service import create_project_service_app

    async with running_project(tmp_path) as service:
        position = await service.store.db.fetch_one(
            "SELECT id FROM project_positions WHERE project_id = 'project-a' AND title = '开发工程师'"
        )
        published = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="入口事实来源", description="返回黑板任务", position_id=position["id"],
        )
        task_id = published["task"]["id"]
        async def delivered():
            task = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
            return task if task["status"] == "delivered" else None
        from blackboard_helpers import wait_for
        await wait_for(delivered)

        app = create_project_service_app(service)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://project.internal") as client:
            tasks = (await client.get("/internal/tasks")).json()["tasks"]
            assert any(item["id"] == task_id and item["status"] == "delivered" for item in tasks)
            state = (await client.get("/internal/state")).json()
            assert "tasks" in state["blackboard"]
            activity = (await client.get("/internal/activity")).json()["items"]
            assert any(row["type"] == "task_output" for row in activity)
            chat = await client.post("/internal/chat", json={"content": "入口对话"})
            assert chat.status_code == 200
        executions = await service.store.db.fetch_all(
            "SELECT trigger_type, status FROM agent_executions WHERE trigger_type = 'user_message'"
        )
        assert executions and executions[-1]["status"] == "succeeded"

async def test_business_state_controls_recovery_without_second_leader(tmp_path, monkeypatch):
    """ paused 项目恢复后不自动执行待办；恢复 working 后才调度，且不产生第二个 Leader。"""
    from blackboard_helpers import seed_project
    from backend.core.project_store import ProjectStore

    await seed_project(tmp_path)
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.open()
    await store.db.execute(
        "UPDATE projects SET leader_status = 'paused' WHERE id = 'project-a'"
    )
    await store.db.commit()
    await store.close()

    from backend.core.project_service import ProjectService
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        position = await service.store.db.fetch_one(
            "SELECT id FROM project_positions WHERE project_id = 'project-a' AND title = '开发工程师'"
        )
        published = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="暂停期任务", description="不应执行", position_id=position["id"],
        )
        task_id = published["task"]["id"]
        task = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
        assert task["status"] == "ready"
        executions = await service.store.db.fetch_all(
            "SELECT * FROM agent_executions WHERE trigger_type = 'task_ready'"
        )
        assert executions == []
        leaders = await service.store.db.fetch_all(
            "SELECT * FROM agents WHERE is_leader = 1"
        )
        assert len(leaders) == 1

        await service.store.db.execute(
            "UPDATE projects SET leader_status = 'working' WHERE id = 'project-a'"
        )
        await service.store.db.commit()
        await service.runtime.execution_engine.blackboard_tasks.schedule_ready()
        from blackboard_helpers import wait_for
        async def delivered():
            current = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
            return current if current["status"] == "delivered" else None
        await wait_for(delivered)
    finally:
        await service.stop()

async def test_interrupted_execution_is_cancelled_not_delivered(tmp_path):
    """ 重启前 running 的执行标记取消，不产生成功交付。"""
    from blackboard_helpers import LEADER_ID, seed_project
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
        "INSERT INTO agent_executions (execution_id, project_id, agent_id, trigger_event_id, "
        "trigger_type, status, input_text, created_at, started_at) "
        "VALUES (?, 'project-a', ?, ?, 'user_message', 'running', '中断前输入', ?, ?)",
        (execution_id, LEADER_ID, event_id, now, now),
    )
    await first.store.db.commit()
    # 不经过正常 stop，直接关闭存储来模拟异常后只保留数据。
    first.runtime.started = False
    first.runtime.execution_engine.started = False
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
