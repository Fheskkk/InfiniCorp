"""统一执行记录：协调步骤与任务步骤共用同一套执行、进度与收尾语义。"""

import asyncio
import json

import pytest

from blackboard_helpers import FakeHub, install_fake_llm, running_project, tool_response, wait_for


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_coordinator_and_task_share_execution_records(tmp_path, fake_llm):
    """协调步骤与任务步骤写同一张 work_executions 表并各自写黑板执行事实。"""
    async with running_project(tmp_path) as service:
        await service.chat("协调工作")
        published = await service.runtime.program.tasks.publish(
            title="任务步骤", description="执行任务", source="model",
        )
        task_id = published["task"]["id"]

        async def delivered():
            task = await service.runtime.program.tasks.get(task_id)
            return task if task["status"] == "delivered" else None

        await wait_for(delivered)

        async def settled():
            active = await service.store.db.fetch_one(
                "SELECT COUNT(*) AS n FROM work_executions "
                "WHERE status IN ('queued', 'running')"
            )
            return bool(active and active["n"] == 0)

        await wait_for(settled)
        rows = await service.store.db.fetch_all(
            "SELECT execution_id, kind, trigger_type, status FROM work_executions "
            "ORDER BY created_at ASC"
        )
        kinds = {row["kind"] for row in rows}
        assert {"coordinator", "task"} <= kinds
        assert all(row["status"] == "succeeded" for row in rows), rows
        facts = await service.runtime.blackboard.read(
            block="facts", key=f"execution:{rows[0]['execution_id']}"
        )
        assert facts
        blocks = await service.runtime.blackboard.read(block="outputs")
        assert blocks


async def test_terminal_execution_ignores_late_finish(tmp_path):
    """执行已到终态后再次收尾不改变状态与输出。"""
    async with running_project(tmp_path) as service:
        program = service.runtime.program
        result = await program.invoke("user_message", "测试", wait=True)
        execution_id = result["execution_id"]
        row = await program.get_execution(execution_id)
        assert row["status"] == "succeeded"
        await program._finish(row, "failed", error="迟到失败")
        row = await program.get_execution(execution_id)
        assert row["status"] == "succeeded"
        assert row["error"] is None


async def test_stop_cancels_inflight_without_success_delivery(tmp_path, fake_llm):
    """停止项目会取消在途执行，不产生助手成功交付。"""
    from backend.core.project_store import ProjectStore

    async with running_project(tmp_path) as service:
        runtime = service.runtime
        gate = asyncio.Event()
        fake_llm.gate = gate
        chat_task = asyncio.create_task(service.chat("在途工作"))
        await wait_for(
            lambda: _has_running(service, "user_message")
        )
        await service.stop()
        gate.set()
        result = await chat_task
        assert result["content"] == ""
        store = ProjectStore("project-a", data_root=tmp_path)
        await store.open(read_only=True)
        try:
            row = await store.db.fetch_one(
                "SELECT * FROM work_executions WHERE trigger_type = 'user_message'"
            )
        finally:
            await store.close()
        assert row["status"] == "cancelled"
        assert not any(
            message["role"] == "assistant"
            for message in runtime.get_chat_history()
        )


async def _has_running(service, trigger_type):
    row = await service.store.db.fetch_one(
        "SELECT COUNT(*) AS n FROM work_executions "
        "WHERE trigger_type = ? AND status = 'running'",
        (trigger_type,),
    )
    return bool(row and row["n"] > 0)


async def test_unparsed_tool_arguments_are_not_executed(tmp_path, fake_llm):
    """工具参数解析失败时只返回错误结果，不执行工具也不写文件。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_write"]})),
            {
                "tool_calls": [{
                    "id": "bad-call",
                    "type": "function",
                    "function": {
                        "name": "file_write",
                        "arguments": {"_parse_error": "not json"},
                        "_raw_arguments": "not json",
                    },
                }],
                "content": "",
            },
            "理解：参数有误。\n下一步：无\n已安排：无\n需要你决定：无",
        ]
        await service.chat("写文件")
        assert not (service.store.workspace_dir / "unexpected.txt").exists()
        outputs = await service.runtime.blackboard.read_details(
            block="outputs", viewer_role="platform",
        )
        details = [json.loads(row["detail"]) for row in outputs]
        tool_results = [item for item in details if item.get("kind") == "tool"]
        assert tool_results
        assert "参数解析失败" in tool_results[-1]["result"]
        assert tool_results[-1]["failed"] is True


async def test_budget_exhaustion_fails_task_and_stops_further_calls(tmp_path, fake_llm):
    """任务执行中预算到顶会标记失败并停止后续模型调用，项目切入预算到顶状态。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        await runtime.budget.set_limit(1)
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_list"]})),
        ]
        published = await runtime.program.tasks.publish(
            title="预算任务", description="预算到顶", source="model",
        )
        task_id = published["task"]["id"]

        async def failed():
            task = await runtime.program.tasks.get(task_id)
            return task if task and task["status"] == "failed" else None

        await wait_for(failed)
        task = await runtime.program.tasks.get(task_id)
        assert task["failure_count"] == 1
        project = await service.store.get_project()
        assert project["run_state"] == "budget_exhausted"
        budget = await runtime.budget.get()
        assert budget["used"] == 1
        calls = len(fake_llm.calls)
        assert calls == 1
        await service.chat("预算到顶后的消息")
        assert len(fake_llm.calls) == calls