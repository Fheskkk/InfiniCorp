"""黑板任务的发布、调度、认领、租约与交付（不含岗位/成员概念）。"""

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from blackboard_helpers import (
    FakeHub, install_fake_llm, running_project, seed_project, wait_for,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def _wait_status(service, task_id, status):
    tasks = service.runtime.program.tasks

    async def current():
        task = await tasks.get(task_id)
        if task is None or task["status"] != status:
            return None
        if status == "ready":
            return task
        execution = await service.runtime.program.get_execution(task["execution_id"])
        return task if execution and execution["status"] in (
            "succeeded", "failed", "cancelled",
        ) else None

    return await wait_for(current)


async def test_task_publish_runs_via_program_and_delivers(tmp_path, fake_llm):
    """任务按 prompt_key 选定提示词片段，由黑板程序执行并写入交付记录。"""
    async with running_project(tmp_path, template="asr_transcribe") as service:
        raw = await service.runtime.tool_registry.execute(
            "task_publish",
            {
                "title": "制作转写稿",
                "description": "处理 uploads/a.wav，输出 outputs/a.md",
                "prompt_key": "prompt:role:transcribe",
            },
            service.store.workspace_dir,
            source="model",
            execution_id="exec-publish",
        )
        published = json.loads(raw)
        assert published["success"] is True
        task_id = published["task"]["id"]
        assert published["task"]["prompt_keys"] == ["prompt:role:transcribe"]
        assert "position_id" not in published["task"]
        assert "claimed_agent_id" not in published["task"]

        task = await _wait_status(service, task_id, "delivered")
        assert task["failure_count"] == 0
        detail = await service.runtime.program.tasks.detail(task_id)
        assert len(detail["attempts"]) == 1
        assert detail["attempts"][0]["status"] == "succeeded"

        history = await service.store.db.fetch_all(
            "SELECT detail FROM blackboard_entries WHERE project_id = ? AND key = ? "
            "ORDER BY id ASC",
            ("project-a", f"task:{task_id}"),
        )
        statuses = [json.loads(row["detail"])["status"] for row in history]
        assert statuses == ["ready", "claimed", "running", "delivered"]
        artifacts = await service.runtime.blackboard.read(block="artifacts")
        assert any(str(task_id) in row["key"] for row in artifacts)
        deliveries = await service.runtime.blackboard.read(block="delivery")
        assert any(row["key"] == f"task:{task_id}:delivery" for row in deliveries)

        task_calls = [
            call for call in fake_llm.calls
            if "处理 uploads/a.wav" in json.dumps(call["messages"], ensure_ascii=False)
        ]
        assert task_calls
        system_text = "\n".join(
            m["content"] for m in task_calls[0]["messages"] if m["role"] == "system"
        )
        assert "转写任务规则" in system_text
        tool_names = [item["function"]["name"] for item in task_calls[0]["tools"]]
        assert "file_write" in tool_names and "shell_exec" in tool_names
        assert "task_publish" not in tool_names


async def test_task_publish_rejects_unknown_prompt_key(tmp_path):
    """发布任务引用不存在的提示词片段键时直接拒绝并列出可用键。"""
    async with running_project(tmp_path, template="asr_transcribe") as service:
        raw = await service.runtime.tool_registry.execute(
            "task_publish",
            {"title": "坏任务", "prompt_key": "prompt:role:missing"},
            service.store.workspace_dir,
            source="model",
        )
        result = json.loads(raw)
        assert result["success"] is False
        assert "提示词片段不存在" in result["error"]
        assert "prompt:role:transcribe" in result["error"]
        assert await service.runtime.program.tasks.list() == []


async def test_task_prompt_can_select_qa_fragment(tmp_path, fake_llm):
    """不同 prompt_key 会组装不同提示词片段，任务步骤不带会话历史。"""
    async with running_project(tmp_path, template="asr_transcribe") as service:
        service.runtime.chat_history = []
        await service.runtime._record_user_msg("历史聊天不应进入任务步骤", "group")
        published = await service.runtime.program.tasks.publish(
            title="质检转写稿", description="检查 outputs/a.md",
            prompt_key="prompt:role:qa", source="model",
        )
        task_id = published["task"]["id"]
        await _wait_status(service, task_id, "delivered")
        task_call = next(
            call for call in fake_llm.calls
            if "检查 outputs/a.md" in json.dumps(call["messages"], ensure_ascii=False)
        )
        messages = task_call["messages"]
        system_text = "\n".join(m["content"] for m in messages if m["role"] == "system")
        assert "## 【校对质检任务规则】" in system_text
        assert "## 【转写任务规则】" not in system_text
        assert "历史聊天不应进入任务步骤" not in json.dumps(messages, ensure_ascii=False)


async def test_sixth_task_stays_ready_until_slot_frees(tmp_path, fake_llm):
    """最多同时执行 5 个任务，第 6 个保持 ready，名额释放后继续执行。"""
    async with running_project(tmp_path) as service:
        tasks = service.runtime.program.tasks
        gate = asyncio.Event()
        fake_llm.gate = gate
        published = [
            await tasks.publish(
                title=f"并行任务-{index}", description=f"任务说明-{index}",
                source="model",
            )
            for index in range(6)
        ]
        current = await tasks.list()
        assert sum(task["status"] in ("claimed", "running") for task in current) == 5
        assert sum(task["status"] == "ready" for task in current) == 1
        gate.set()
        for item in published:
            await _wait_status(service, item["task"]["id"], "delivered")


async def test_concurrent_claim_and_stale_result(tmp_path, fake_llm):
    """并发认领只成功一个；旧认领的结果不能覆盖当前交付。"""
    async with running_project(tmp_path) as service:
        program = service.runtime.program
        tasks = program.tasks
        program.started = False
        published = await tasks.publish(
            title="竞争认领", description="只允许一个执行", source="model",
        )
        task_id = published["task"]["id"]
        gate = asyncio.Event()
        fake_llm.gate = gate
        program.started = True
        first, second = await asyncio.gather(
            tasks.claim_ready(task_id),
            tasks.claim_ready(task_id),
        )
        assert bool(first) != bool(second)
        claim = first or second
        assert claim["lease_expires_at"]
        gate.set()
        delivered = await _wait_status(service, task_id, "delivered")
        metadata = {
            "task_id": task_id, "claim_id": claim["claim_id"],
        }
        await tasks.deliver(
            metadata, delivered["execution_id"], "迟到旧结果", source="program",
        )
        current = await tasks.get(task_id)
        assert current["status"] == "delivered"
        assert len((await tasks.detail(task_id))["attempts"]) == 1
        stale = await service.runtime.blackboard.read(
            block="failures", key=f"stale:{task_id}:{delivered['execution_id']}",
        )
        assert stale


async def test_expired_claim_cancels_and_marks_failed_without_second_run(tmp_path, fake_llm):
    """租约过期先取消原执行再标记失败，不启动第二个任务执行。"""
    async with running_project(tmp_path) as service:
        program = service.runtime.program
        tasks = program.tasks
        gate = asyncio.Event()
        fake_llm.gate = gate
        published = await tasks.publish(
            title="租约过期", description="不得重复执行", source="model",
        )
        task_id = published["task"]["id"]

        async def running():
            task = await tasks.get(task_id)
            return task if task["status"] == "running" else None

        task = await wait_for(running)
        task["lease_expires_at"] = (datetime.now() - timedelta(seconds=1)).isoformat()
        await tasks._write(task, "program")
        await tasks.recover_expired()
        gate.set()
        failed = await _wait_status(service, task_id, "failed")
        assert failed["failure_count"] == 1
        assert len((await tasks.detail(task_id))["attempts"]) == 1
        rows = await service.store.db.fetch_all(
            "SELECT COUNT(*) AS n FROM work_executions WHERE trigger_type = 'task_ready'"
        )
        assert rows[0]["n"] == 1


async def test_failure_requires_explicit_retry(tmp_path, fake_llm):
    """任务失败不自动重试；显式重试产生第二次尝试并重置失败计数。"""
    async with running_project(tmp_path) as service:
        tasks = service.runtime.program.tasks
        fail = {"value": True}

        def responder(messages):
            text = json.dumps(messages, ensure_ascii=False)
            if "失败任务" in text and fail["value"]:
                return ""
            return "任务完成，产物已生成。"

        fake_llm.responder = responder
        published = await tasks.publish(
            title="失败任务", description="失败后等待协调", source="model",
        )
        task_id = published["task"]["id"]
        failed = await _wait_status(service, task_id, "failed")
        assert failed["failure_count"] == 1
        assert len((await tasks.detail(task_id))["attempts"]) == 1
        fail["value"] = False
        retried = await tasks.retry(task_id, "model")
        assert retried["success"] is True
        delivered = await _wait_status(service, task_id, "delivered")
        assert delivered["failure_count"] == 0
        assert len((await tasks.detail(task_id))["attempts"]) == 2


async def test_ready_task_survives_service_restart_once(tmp_path, fake_llm):
    """ready 任务重启后仍被调度，且只形成一个有效交付。"""
    from backend.core.project_service import ProjectService

    await seed_project(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    first.runtime.program.started = False
    published = await first.runtime.program.tasks.publish(
        title="重启待办", description="恢复后只执行一次", source="model",
    )
    task_id = published["task"]["id"]
    first.runtime.program.started = True
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        await _wait_status(second, task_id, "delivered")
        assert len((await second.runtime.program.tasks.detail(task_id))["attempts"]) == 1
    finally:
        await second.stop()