"""所有 Agent 统一临时执行。"""

import asyncio

import pytest

from blackboard_helpers import (
    FakeHub, MEMBER_ID, install_fake_llm, running_project, wait_for,
)


async def _position_id(service):
    row = await service.store.db.fetch_one(
        "SELECT id FROM project_positions WHERE project_id = ? AND title = '开发工程师'",
        ("project-a",),
    )
    return row["id"]


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_leader_and_member_share_execution_records(tmp_path):
    """ 两类事件都有同形执行记录，结束后只释放执行。"""
    async with running_project(tmp_path) as service:
        await service.chat("请推进统一执行")
        published = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="执行黑板任务", description="给出结果", position_id=await _position_id(service),
            source="test",
        )
        task_id = published["task"]["id"]

        async def delivered():
            task = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
            if task["status"] != "delivered":
                return None
            execution = await service.runtime.execution_engine.get_execution(task["execution_id"])
            return task if execution["status"] == "succeeded" else None

        await wait_for(delivered)
        rows = await service.store.db.fetch_all(
            "SELECT * FROM agent_executions WHERE trigger_type IN ('user_message', 'task_ready') "
            "ORDER BY created_at ASC"
        )
        assert len(rows) >= 2
        required = {
            "execution_id", "project_id", "agent_id", "trigger_event_id",
            "trigger_type", "status", "created_at", "started_at", "finished_at",
        }
        assert all(required <= set(row) for row in rows)
        assert {row["trigger_type"] for row in rows} >= {"user_message", "task_ready"}
        assert all(row["status"] == "succeeded" for row in rows), [
            (row["trigger_type"], row["status"], row["error"]) for row in rows
        ]
        assert all(row["finished_at"] for row in rows)
        assert service.runtime.agents == {}
        assert set(service.runtime.agent_profiles) == set(service.runtime.agent_positions)
        async def no_running():
            return service.runtime.execution_engine.running_count() == 0
        await wait_for(no_running)
        assert service.runtime.execution_engine.running_count() == 0

        execution = await service.get_execution(rows[0]["execution_id"])
        assert execution["execution"]["execution_id"] == rows[0]["execution_id"]
        entries = await service.runtime.blackboard.read(block="facts", limit=1000)
        assert any(row["key"] == f"execution:{rows[0]['execution_id']}" for row in entries)


async def test_sixth_execution_waits_for_a_slot(tmp_path):
    """ 同一 Agent 最多五个运行执行，第六个排队且不额外发模型请求。"""
    async with running_project(tmp_path) as service:
        gate = asyncio.Event()
        # 成员与 Leader 共用同一个假模型，闸门只用于观察并发上限。
        import backend.core.project_runtime as runtime_module
        runtime_module.LLMClient.gate = gate
        # FakeHub 实例的 gate 才参与等待；从运行中的客户端工厂找回该实例。
        hub = runtime_module.LLMClient
        hub.gate = gate
        tasks = []
        for index in range(6):
            published = await service.runtime.execution_engine.blackboard_tasks.publish(
                title=f"并行任务-{index}", description="等待闸门",
                position_id=await _position_id(service), source="test",
            )
            tasks.append(published["task"]["id"])
        assert service.runtime.execution_engine.running_count(MEMBER_ID) == 5, await service.store.db.fetch_all(
            "SELECT status, error FROM agent_executions WHERE agent_id = ?", (MEMBER_ID,)
        )
        ready = await service.runtime.execution_engine.blackboard_tasks.list()
        assert sum(item["status"] == "ready" for item in ready) == 1
        queued = await service.store.db.fetch_all(
            "SELECT * FROM agent_executions WHERE agent_id = ? AND status = 'queued'",
            (MEMBER_ID,),
        )
        assert queued == [], "并发名额不足时岗位任务保持 ready，尚未建立认领或执行"
        member_calls_before = len(hub.calls)

        gate.set()
        async def all_delivered():
            current = await service.runtime.execution_engine.blackboard_tasks.list()
            return current if all(item["status"] == "delivered" for item in current) else None

        await wait_for(all_delivered)
        async def no_member_running():
            return service.runtime.execution_engine.running_count(MEMBER_ID) == 0
        await wait_for(no_member_running)
        assert service.runtime.execution_engine.running_count(MEMBER_ID) == 0
        assert len(hub.calls) > member_calls_before


async def test_restart_restores_identity_without_agent_objects(tmp_path):
    """ 重启后按原档案继续执行，不依赖旧 Agent 对象或生成第二身份。"""
    from backend.core.project_service import ProjectService
    from blackboard_helpers import LEADER_ID, seed_project

    await seed_project(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    await first.chat("第一次执行")
    original = first.runtime.agent_profiles[LEADER_ID]
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        await second.chat("第二次执行")
        assert second.runtime.agent_profiles[LEADER_ID].id_card == original.id_card
        assert second.runtime.agents == {}
        agents = await second.store.db.fetch_all("SELECT * FROM agents WHERE id_card = ?", (LEADER_ID,))
        assert len(agents) == 1
        triggers = await second.store.db.fetch_all(
            "SELECT * FROM agent_executions WHERE agent_id = ? AND trigger_type = 'user_message'",
            (LEADER_ID,),
        )
        assert len(triggers) == 2
        assert triggers[0]["execution_id"] != triggers[1]["execution_id"]
    finally:
        await second.stop()


async def test_terminal_execution_ignores_late_finish(tmp_path):
    """ 已进入终态的执行不能被迟到失败覆盖，也不再新增交付动作。"""
    async with running_project(tmp_path, with_member=False) as service:
        await service.chat("正常完成")
        record = await service.store.db.fetch_one(
            "SELECT * FROM agent_executions WHERE status = 'succeeded' ORDER BY created_at DESC LIMIT 1"
        )
        before = await service.runtime.blackboard.read(block="delivery")
        await service.runtime.execution_engine._finish(record, "failed", error="迟到失败")
        current = await service.runtime.execution_engine.get_execution(record["execution_id"])
        assert current["status"] == "succeeded"
        assert current["error"] is None
        assert await service.runtime.blackboard.read(block="delivery") == before


async def test_stop_cancels_inflight_without_success_delivery(tmp_path):
    """ 项目停止使在途执行取消，不生成成功交付。"""
    async with running_project(tmp_path) as service:
        import asyncio
        from blackboard_helpers import MEMBER_ID

        gate = asyncio.Event()
        import backend.core.project_runtime as runtime_module
        hub = runtime_module.LLMClient
        hub.gate = gate
        published = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="等待停止", position_id=await _position_id(service),
        )
        task_id = published["task"]["id"]
        async def running():
            return service.runtime.execution_engine.running_count(MEMBER_ID) == 1
        await wait_for(running)
        execution = await service.store.db.fetch_one(
            "SELECT * FROM agent_executions WHERE agent_id = ? AND status = 'running'",
            (MEMBER_ID,),
        )
        await service.runtime.stop()
        cancelled = await service.runtime.execution_engine.get_execution(execution["execution_id"])
        assert cancelled["status"] == "cancelled"
        task = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
        assert task["status"] == "cancelled"
        deliveries = await service.runtime.blackboard.read(block="delivery")
        assert not any(task_id in row["key"] for row in deliveries)
        gate.set()


async def test_unparsed_tool_arguments_are_not_executed(tmp_path, fake_llm):
    """ 工具参数解析失败时不执行工具、无文件副作用，错误回给模型后可重试完成。"""
    async with running_project(tmp_path) as service:
        calls = {"count": 0}
        raw_arguments = '{"path": "bad.txt", "content": "第一行\n第二行"}'

        def responder(messages):
            calls["count"] += 1
            if calls["count"] == 1:
                return {
                    "tool_calls": [{
                        "id": "call-bad-arguments",
                        "type": "function",
                        "function": {
                            "name": "file_write",
                            "arguments": {"_parse_error": raw_arguments},
                            "_raw_arguments": raw_arguments,
                        },
                    }],
                    "content": "",
                }
            return "理解：工具参数解析失败，未执行。\n下一步：重试。\n已安排：无\n需要你决定：无"

        fake_llm.responder = responder
        published = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="坏参数", description="解析失败不得执行",
            position_id=await _position_id(service), source="test",
        )
        task_id = published["task"]["id"]

        async def finished():
            task = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
            return task if task["status"] in ("delivered", "failed", "cancelled") else None

        task = await wait_for(finished)
        assert task["status"] == "delivered", task
        assert calls["count"] >= 2, "错误必须回给模型并允许重试"
        assert list(tmp_path.rglob("bad.txt")) == [], "解析失败不得执行 file_write"
        rows = await service.store.db.fetch_all(
            "SELECT * FROM activity_log WHERE type = 'tool_call'"
        )
        assert any(
            row["result"] == "failed" and "工具参数解析失败" in (row["detail"] or "")
            for row in rows
        ), [(row["action"], row["result"], row["detail"]) for row in rows]


async def test_budget_exhaustion_stops_all_agents(tmp_path, fake_llm):
    """ 预算到顶后执行失败并进入预算状态，后续事件不再发模型请求。"""
    async with running_project(tmp_path, with_member=False) as service:
        budget = await service.runtime.budget.get()
        await service.store.db.execute(
            "UPDATE project_budgets SET used = limit_value WHERE project_id = ? AND date = ?",
            ("project-a", budget["date"]),
        )
        await service.store.db.commit()
        before = len(fake_llm.calls)
        result = await service.chat("预算已经到顶")
        assert result["results"] == {}
        project = await service.store.get_project()
        assert project["leader_status"] == "budget_exhausted"
        execution = await service.store.db.fetch_one(
            "SELECT * FROM agent_executions ORDER BY created_at DESC LIMIT 1"
        )
        assert execution["status"] == "failed"
        assert "预算" in execution["error"]
        await service.chat("不能再调用")
        assert len(fake_llm.calls) == before
