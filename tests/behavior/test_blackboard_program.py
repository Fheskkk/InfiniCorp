"""黑板程序：统一最小循环、触发与恢复、预算、暂停/继续与失败重试。"""

import json
from datetime import datetime, timedelta

import pytest

from blackboard_helpers import (
    FakeHub, install_fake_llm, running_project, tool_response, wait_for,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def _output_entries(service):
    rows = await service.store.db.fetch_all(
        "SELECT * FROM blackboard_entries WHERE project_id = 'project-a' "
        "AND block = 'outputs' AND status = 'active' ORDER BY id ASC"
    )
    return [json.loads(row["detail"]) for row in rows]


async def test_minimal_loop_writes_llm_outputs_to_blackboard_and_rebuilds_prompt(
    tmp_path, fake_llm,
):
    """每次模型输出先落黑板 outputs，再由程序执行工具并继续；下一轮提示词从黑板重建循环消息。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_write"]})),
            tool_response(("file_write", {
                "path": "outputs/a.md", "content": "内容ABC",
            })),
            "理解：文件已写好。\n下一步：无\n已安排：无\n需要你决定：无",
        ]
        result = await service.chat("请写一个文件")
        assert "文件已写好" in result["content"]
        assert len(fake_llm.calls) == 3
        first_messages = fake_llm.calls[0]["messages"]
        assert [m["role"] for m in first_messages] == ["system", "system", "user"]
        second_messages = fake_llm.calls[1]["messages"]
        assert second_messages[-2]["role"] == "assistant"
        assert second_messages[-2]["tool_calls"][0]["function"]["name"] == "capability_request"
        assert second_messages[-1]["role"] == "tool"
        assert "file_write" in second_messages[-1]["content"]
        third_messages = fake_llm.calls[2]["messages"]
        assert third_messages[-2]["role"] == "assistant"
        assert third_messages[-2]["tool_calls"][0]["function"]["name"] == "file_write"
        assert third_messages[-1]["role"] == "tool"
        assert '"success": true' in third_messages[-1]["content"]

        details = await _output_entries(service)
        kinds = [item["kind"] for item in details]
        assert kinds == ["llm", "tool", "llm", "tool", "llm"]
        assert details[0]["tool_calls"][0]["name"] == "capability_request"
        assert details[0]["prompt_entry_ids"]
        assert details[0]["prompt_keys"]
        assert details[0]["model"] == "fake"
        assert details[2]["tool_calls"][0]["name"] == "file_write"
        assert details[3]["tool"] == "file_write"
        assert '"success": true' in details[3]["result"]
        assert details[3]["arguments"]["path"] == "outputs/a.md"
        assert details[4]["content"].startswith("理解：文件已写好")
        assert (service.store.workspace_dir / "outputs" / "a.md").read_text(
            encoding="utf-8"
        ) == "内容ABC"
        execution = await service.store.db.fetch_one(
            "SELECT * FROM work_executions WHERE trigger_type = 'user_message'"
        )
        assert execution["kind"] == "coordinator"
        assert execution["status"] == "succeeded"


def test_decide_next_maps_model_output_to_program_action():
    """程序把模型输出归类为工具调用、最终回复、空回复重试或失败。"""
    from backend.core.blackboard_program import BlackboardProgram

    tool = {"tool_calls": [{"id": "1"}], "content": ""}
    assert BlackboardProgram.decide_next(tool) == "tool_calls"
    assert BlackboardProgram.decide_next("答案") == "answer"
    assert BlackboardProgram.decide_next({"content": "答案"}) == "answer"
    assert BlackboardProgram.decide_next("") == "retry_empty"
    assert BlackboardProgram.decide_next("", empty_retried=True) == "fail"
    assert BlackboardProgram.decide_next({"content": "  "}) == "retry_empty"


async def test_prompt_update_tool_updates_blackboard_and_next_call(tmp_path, fake_llm):
    """模型通过 prompt_update 更新黑板提示词片段，下一次调用组装到新内容并记录活动。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["prompt_update"]})),
            tool_response(("prompt_update", {
                "key": "prompt:coordinator",
                "content": "更新后的协调规则QQ",
                "reason": "根据上次经验修正",
            })),
            "理解：已更新。\n下一步：无\n已安排：无\n需要你决定：无",
        ]
        await service.chat("更新一下规则")
        fake_llm.script = ["理解：好的。\n下一步：无\n已安排：无\n需要你决定：无"]
        await service.chat("再试一次")
        last_text = json.dumps(fake_llm.calls[-1]["messages"], ensure_ascii=False)
        assert "更新后的协调规则QQ" in last_text
        activity = await service.get_activity(type="prompt_updated")
        assert activity["total"] == 1
        detail = activity["items"][0]["detail"]
        assert detail["key"] == "prompt:coordinator"
        assert detail["reason"] == "根据上次经验修正"


async def test_trigger_runs_heartbeat_and_recovery_are_internal(tmp_path, fake_llm):
    """用户消息/心跳/恢复各自产生统一执行记录；心跳和恢复只写活动日志不进入聊天。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        await service.chat("请处理工作")
        triggers = {
            row["trigger_type"]
            for row in await service.store.db.fetch_all(
                "SELECT trigger_type FROM work_executions"
            )
        }
        assert "user_message" in triggers
        assert any(
            row["type"] == "program_report"
            for row in (await service.get_activity()).get("items", [])
        )

        fake_llm.default = "巡检完成，无待办"
        runtime._last_activity_at = datetime.now() - timedelta(seconds=10)
        runtime.heartbeat_seconds = 0.001
        history_before = len(runtime.get_chat_history())
        assert (await runtime.tick())["heartbeat"] is True
        assert len(runtime.get_chat_history()) == history_before
        heartbeat_activity = await service.get_activity(type="program_decision")
        assert any(
            item["action"] == "内部巡检" and "巡检完成，无待办" in item["detail"].get("content", "")
            for item in heartbeat_activity["items"]
        )

        history_before = len(runtime.get_chat_history())
        await runtime.trigger_program("recovery", "")
        assert len(runtime.get_chat_history()) == history_before
        recovery_activity = await service.get_activity(type="program_decision")
        assert any(item["action"] == "重建恢复" for item in recovery_activity["items"])
        triggers = {
            row["trigger_type"]
            for row in await service.store.db.fetch_all(
                "SELECT trigger_type FROM work_executions"
            )
        }
        assert {"heartbeat", "recovery"} <= triggers


async def test_budget_exhaustion_switches_state_and_limits_calls(tmp_path, fake_llm):
    """模型调用按项目预算计数；刚好用满上限后切换到预算到顶，限制后续调用，提高上限后恢复。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        await runtime.budget.set_limit(1)
        fake_llm.script = ["理解：完成。\n下一步：无\n已安排：无\n需要你决定：无"]
        await service.chat("只用一次模型")
        project = await service.store.get_project()
        assert project["run_state"] == "budget_exhausted"
        budget = await runtime.budget.get()
        assert budget["used"] == 1 and budget["limit"] == 1
        history = runtime.get_chat_history()
        assert any("今日模型调用次数已到顶" in message["content"] for message in history)

        calls_before = len(fake_llm.calls)
        await service.chat("预算到顶后的消息")
        assert len(fake_llm.calls) == calls_before
        assert any("提高当日上限后可继续" in message["content"] for message in runtime.get_chat_history())

        await service.raise_budget(5)
        project = await service.store.get_project()
        assert project["run_state"] == "working"
        fake_llm.script = ["理解：恢复了。\n下一步：无\n已安排：无\n需要你决定：无"]
        await service.chat("提高上限后继续")
        assert len(fake_llm.calls) == calls_before + 1


async def test_budget_counts_every_model_call_in_loop(tmp_path, fake_llm):
    """一次执行内每次模型请求都记一次预算（工具调用轮次同样计次）。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_list"]})),
            "理解：完成。\n下一步：无\n已安排：无\n需要你决定：无",
        ]
        await service.chat("两步完成")
        budget = await service.runtime.budget.get()
        assert budget["used"] == 2


async def test_paused_user_message_is_queued_and_processed_after_resume(tmp_path, fake_llm):
    """暂停期间用户消息保存为排队执行，不调用模型；继续项目后自动处理。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        await runtime.pause()
        calls_before = len(fake_llm.calls)
        response = await service.chat("暂停期间提交的工作")
        assert response["content"] == ""
        assert len(fake_llm.calls) == calls_before
        queued = await service.store.db.fetch_all(
            "SELECT * FROM work_executions WHERE trigger_type = 'user_message' "
            "AND status = 'queued'"
        )
        assert len(queued) == 1
        assert any(
            "消息已保存" in message["content"]
            for message in runtime.get_chat_history()
        )

        await runtime.resume()

        async def done():
            row = await service.store.db.fetch_one(
                "SELECT status FROM work_executions WHERE execution_id = ?",
                (queued[0]["execution_id"],),
            )
            return row if row and row["status"] == "succeeded" else None

        await wait_for(done)
        assert any("暂停期间提交的工作" in message["content"] for message in runtime.get_chat_history())
        assert any(
            "暂停期间提交的工作" in json.dumps(call["messages"], ensure_ascii=False)
            for call in fake_llm.calls[calls_before:]
        )


async def test_completed_project_reopens_when_user_sends_new_work(tmp_path, fake_llm):
    """用户明确关闭项目后，再次发来新工作时自动恢复 active/working 并能继续发布任务。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["complete_project"]})),
            tool_response(("complete_project", {
                "done": "本轮工作完成", "outputs": ["outputs/a.md"],
                "unfinished": [], "task_stats": {"delivered": 1},
            })),
        ]
        await service.chat("关闭公司")
        project = await service.store.get_project()
        assert project["status"] == "completed"
        assert project["run_state"] == "completed"
        history = runtime.get_chat_history()
        assert any("完成汇报" in message["content"] for message in history)

        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["task_publish"]})),
            tool_response(("task_publish", {
                "title": "重新开工任务", "description": "处理新工作",
                "prompt_key": "prompt:task:default",
            })),
            "理解：已安排。\n下一步：等待完成。\n已安排：prompt:task:default：重新开工任务\n需要你决定：无",
            "任务完成。",
        ]
        await service.chat("再做一件事")
        project = await service.store.get_project()
        assert project["status"] == "active"
        assert project["run_state"] == "working"
        tasks = await runtime.program.tasks.list()
        assert tasks
        task_id = tasks[0]["id"]

        async def delivered():
            current = await runtime.program.tasks.get(task_id)
            return current if current and current["status"] == "delivered" else None

        await wait_for(delivered)


async def test_empty_reply_retries_once_then_fails_and_retry_execution(tmp_path, fake_llm):
    """模型空回复先重试一次；连续为空按失败收尾并显示失败面板，可重试执行成功。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        fake_llm.script = ["", ""]
        await service.chat("这次会失败")
        execution = await service.store.db.fetch_one(
            "SELECT * FROM work_executions WHERE trigger_type = 'user_message'"
        )
        assert execution["status"] == "failed"
        assert "模型本次没有返回内容" in (execution["error"] or "")
        history = runtime.get_chat_history()
        failure_messages = [
            message for message in history
            if message["role"] == "system"
            and (message.get("meta") or {}).get("kind") == "execution_failure"
        ]
        assert failure_messages
        assert failure_messages[-1]["meta"]["message_id"]
        assert failure_messages[-1]["meta"]["retryable"] is True
        details = await _output_entries(service)
        kinds = [item["kind"] for item in details]
        assert kinds == ["llm", "program", "llm"]

        fake_llm.script = ["理解：重试成功。\n下一步：无\n已安排：无\n需要你决定：无"]
        result = await runtime.retry_execution(execution["execution_id"])
        assert result.get("success") is True

        async def succeeded():
            row = await service.store.db.fetch_one(
                "SELECT status FROM work_executions WHERE execution_id = ?",
                (result["execution_id"],),
            )
            return row if row and row["status"] == "succeeded" else None

        await wait_for(succeeded)
        assert any("重试成功" in message["content"] for message in runtime.get_chat_history())


async def test_round_limit_is_logged_and_fails_execution(tmp_path, fake_llm):
    """动作轮次达到上限时记录 round_limit 活动并以失败收尾。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        runtime.program.ACTION_LIMIT = 2
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_list"]})),
            tool_response(("capability_request", {"capabilities": ["file_list"]})),
        ]
        await service.chat("一直申请能力")
        activity = await service.get_activity(type="round_limit")
        assert activity["total"] == 1
        assert activity["items"][0]["detail"]["action_limit"] == 2
        execution = await service.store.db.fetch_one(
            "SELECT * FROM work_executions WHERE trigger_type = 'user_message'"
        )
        assert execution["status"] == "failed"
        assert "动作已达上限" in (execution["error"] or "")


async def test_task_failure_notifies_coordinator_and_logs_failure(tmp_path, fake_llm):
    """任务步骤失败时写 failures 分区、记录 task_failure 活动并触发协调步骤。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        fake_llm.responder = lambda messages: (
            "" if "会失败的任务" in json.dumps(messages, ensure_ascii=False) else
            "理解：已收到。\n下一步：无\n已安排：无\n需要你决定：无"
        )
        published = await runtime.program.tasks.publish(
            title="会失败的任务", description="任务执行会返回空", source="model",
        )
        task_id = published["task"]["id"]

        async def failed():
            task = await runtime.program.tasks.get(task_id)
            return task if task and task["status"] == "failed" else None

        await wait_for(failed)
        failures = await runtime.blackboard.read(block="failures")
        assert any(f"task:{task_id}" in row["key"] for row in failures)
        activity = await service.get_activity(type="task_failure")
        assert activity["total"] == 1
        triggers = {
            row["trigger_type"]
            for row in await service.store.db.fetch_all(
                "SELECT trigger_type FROM work_executions"
            )
        }
        assert "task_failed" in triggers