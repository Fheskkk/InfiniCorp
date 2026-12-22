"""黑板提示词更新、版本历史与更新失败时的收尾行为。"""

import json

import pytest

from blackboard_helpers import (
    FakeHub, install_fake_llm, running_project, tool_response, wait_for,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_prompt_update_history_chain_and_restart_persistence(tmp_path, fake_llm):
    """多次更新提示词保留完整历史版本；重启后仍用最新版本组装提示词。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        for content in ("第一版规则", "第二版规则", "第三版规则"):
            result = await runtime.prompt_store.update(
                key="prompt:task:default", content=content, reason="逐版改进",
            )
            assert result["success"] is True
        rows = await runtime.blackboard.read(
            block="prompts", key="prompt:task:default", status=None,
        )
        assert len(rows) == 4  # 初始版本 + 3 次更新
        active = await runtime.blackboard.read(
            block="prompts", key="prompt:task:default",
        )
        detail = json.loads(
            (await runtime.blackboard.read_detail(active[0]["id"]))["detail"]
        )
        assert detail["content"] == "第三版规则"
        activity = await service.get_activity(type="prompt_updated")
        assert activity["total"] == 3


async def test_prompt_update_validation_does_not_change_active_version(tmp_path):
    """缺键、空内容、空原因都拒绝更新，当前生效版本保持不变。"""
    async with running_project(tmp_path) as service:
        runtime = service.runtime
        before = await runtime.prompt_store.get("prompt:task:default")
        cases = [
            {"key": "prompt:missing", "content": "x", "reason": "y"},
            {"key": "prompt:task:default", "content": " ", "reason": "y"},
            {"key": "prompt:task:default", "content": "x", "reason": " "},
        ]
        for args in cases:
            result = await runtime.prompt_store.update(**args)
            assert result["success"] is False
        after = await runtime.prompt_store.get("prompt:task:default")
        assert after["content"] == before["content"]
        rows = await runtime.blackboard.read(
            block="prompts", key="prompt:task:default", status=None,
        )
        assert len(rows) == 1


async def test_prompt_update_failure_keeps_execution_output_and_logs(tmp_path, fake_llm):
    """模型更新提示词失败时不影响本轮回复与执行记录，工具错误如实落黑板。"""
    async with running_project(tmp_path) as service:
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["prompt_update"]})),
            tool_response(("prompt_update", {
                "key": "prompt:not-exist", "content": "内容", "reason": "原因",
            })),
            "理解：更新没有成功，但已回复。\n下一步：无\n已安排：无\n需要你决定：无",
        ]
        result = await service.chat("尝试更新")
        assert "已回复" in result["content"]
        outputs = await service.runtime.blackboard.read_details(
            block="outputs", viewer_role="platform",
        )
        details = [json.loads(row["detail"]) for row in outputs]
        tool_results = [item for item in details if item.get("kind") == "tool"]
        assert any("提示词不存在" in item["result"] for item in tool_results)
        row = await service.store.db.fetch_one(
            "SELECT status, output_text FROM work_executions "
            "WHERE trigger_type = 'user_message'"
        )
        assert row["status"] == "succeeded"
        assert "已回复" in row["output_text"]


async def test_task_steps_cannot_update_prompts(tmp_path, fake_llm):
    """任务步骤的工具权限不含 prompt_update，无法直接修改提示词。"""
    async with running_project(tmp_path) as service:
        published = await service.runtime.program.tasks.publish(
            title="任务权限", description="不能改提示词", source="model",
        )
        task_id = published["task"]["id"]
        await wait_for(
            lambda: _task_done(service, task_id)
        )
        task_calls = [
            call for call in fake_llm.calls
            if "不能改提示词" in json.dumps(call["messages"], ensure_ascii=False)
        ]
        assert task_calls
        names = [item["function"]["name"] for item in task_calls[0]["tools"]]
        assert "prompt_update" not in names
        assert "task_publish" not in names


async def _task_done(service, task_id):
    task = await service.runtime.program.tasks.get(task_id)
    return bool(task and task["status"] in ("delivered", "failed"))