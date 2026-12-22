"""并行任务隔离：提示词稳定、上下文互不串扰、失败互不影响。"""

import asyncio
import json

import pytest

from blackboard_helpers import (
    COMPANY_REPLY, FakeHub, install_fake_llm, running_project, wait_for,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def _settled(service, task_ids):
    async def check():
        tasks = [await service.runtime.program.tasks.get(task_id) for task_id in task_ids]
        if not all(task and task["status"] in ("delivered", "failed", "cancelled") for task in tasks):
            return None
        active = await service.store.db.fetch_one(
            "SELECT COUNT(*) AS n FROM work_executions "
            "WHERE status IN ('queued', 'running')"
        )
        if active and active["n"] > 0:
            return None
        return tasks

    return await wait_for(check)


async def test_parallel_tasks_share_byte_identical_system_prompt(tmp_path, fake_llm):
    """并行执行的同一类任务拥有逐字节一致的稳定系统提示词，任务差异只在用户消息。"""
    async with running_project(tmp_path) as service:
        gate = asyncio.Event()
        fake_llm.gate = gate
        first = await service.runtime.program.tasks.publish(
            title="并行任务甲", description="处理甲文件", source="model",
        )
        second = await service.runtime.program.tasks.publish(
            title="并行任务乙", description="处理乙文件", source="model",
        )
        await wait_for(lambda: _calls_ready(fake_llm, 2))
        calls = list(fake_llm.calls[:2])
        gate.set()
        await _settled(service, [first["task"]["id"], second["task"]["id"]])
        system_prefixes = [
            [m["content"] for m in call["messages"] if m["role"] == "system"]
            for call in calls
        ]
        assert system_prefixes[0] == system_prefixes[1]
        user_messages = [
            next(m["content"] for m in call["messages"] if m["role"] == "user")
            for call in calls
        ]
        assert "处理甲文件" in user_messages[0] and "处理乙文件" not in user_messages[0]
        assert "处理乙文件" in user_messages[1] and "处理甲文件" not in user_messages[1]


async def _calls_ready(hub, count):
    return len(hub.calls) >= count


async def test_retry_context_contains_prior_attempt_and_independent_attempts(tmp_path, fake_llm):
    """任务失败后重试能看到之前尝试摘要，两次尝试各自保存记录与输出。"""
    async with running_project(tmp_path) as service:
        fail = {"value": True}

        def responder(messages):
            text = json.dumps(messages, ensure_ascii=False)
            if "第一次会失败" in text:
                if fail["value"]:
                    return ""
                if "此前尝试" in text:
                    return "第二次尝试成功，产物完成。"
            return COMPANY_REPLY

        fake_llm.responder = responder
        published = await service.runtime.program.tasks.publish(
            title="需要重试的任务", description="第一次会失败", source="model",
        )
        task_id = published["task"]["id"]
        await _settled(service, [task_id])
        task = await service.runtime.program.tasks.get(task_id)
        assert task["status"] == "failed"

        fail["value"] = False
        retried = await service.runtime.program.tasks.retry(task_id, "model")
        assert retried["success"] is True
        await _settled(service, [task_id])
        task = await service.runtime.program.tasks.get(task_id)
        assert task["status"] == "delivered"
        detail = await service.runtime.program.tasks.detail(task_id)
        assert [item["status"] for item in detail["attempts"]] == ["failed", "succeeded"]
        retry_calls = [
            call for call in fake_llm.calls
            if "此前尝试" in json.dumps(call["messages"], ensure_ascii=False)
            and "第一次会失败" in json.dumps(call["messages"], ensure_ascii=False)
        ]
        assert retry_calls
        retry_user_text = json.dumps(retry_calls[0]["messages"], ensure_ascii=False)
        assert "模型本次没有返回内容" in retry_user_text


async def test_one_task_failure_does_not_change_other_tasks(tmp_path, fake_llm):
    """一个任务失败不影响同时运行的另一个任务交付。"""
    async with running_project(tmp_path) as service:
        def responder(messages):
            text = json.dumps(messages, ensure_ascii=False)
            if "失败描述" in text:
                return ""
            return "任务完成。"

        fake_llm.responder = responder
        bad = await service.runtime.program.tasks.publish(
            title="会失败的任务", description="失败描述", source="model",
        )
        good = await service.runtime.program.tasks.publish(
            title="正常任务", description="正常描述", source="model",
        )
        tasks = await _settled(service, [bad["task"]["id"], good["task"]["id"]])
        statuses = {task["id"]: task["status"] for task in tasks}
        assert statuses[bad["task"]["id"]] == "failed"
        assert statuses[good["task"]["id"]] == "delivered"


async def test_user_chat_is_independent_of_running_task(tmp_path, fake_llm):
    """任务在等待模型时，用户对话仍可独立完成。"""
    async with running_project(tmp_path) as service:
        gate = asyncio.Event()

        async def responder(messages):
            text = json.dumps(messages, ensure_ascii=False)
            if "等待门闩" in text:
                await gate.wait()
                return "任务完成。"
            return COMPANY_REPLY

        fake_llm.responder = responder
        published = await service.runtime.program.tasks.publish(
            title="长时间任务", description="等待门闩", source="model",
        )
        await wait_for(lambda: _calls_ready(fake_llm, 1))
        result = await asyncio.wait_for(service.chat("同时提问"), timeout=3)
        assert result["content"] == COMPANY_REPLY
        gate.set()
        await _settled(service, [published["task"]["id"]])


async def test_outputs_keep_each_attempt_until_detail_endpoint(tmp_path, fake_llm):
    """任务尝试记录可由详情接口读取，黑板 outputs 保留执行过程条目。"""
    async with running_project(tmp_path) as service:
        published = await service.runtime.program.tasks.publish(
            title="记录尝试", description="成功一次", source="model",
        )
        task_id = published["task"]["id"]
        await _settled(service, [task_id])
        detail = await service.runtime.program.tasks.detail(task_id)
        assert len(detail["attempts"]) == 1
        assert detail["attempts"][0]["output"]
        outputs = await service.runtime.blackboard.read(block="outputs")
        assert outputs
        rows = await service.runtime.blackboard.read_details(
            block="outputs", viewer_role="platform",
        )
        assert any(json.loads(row["detail"]).get("kind") == "llm" for row in rows)