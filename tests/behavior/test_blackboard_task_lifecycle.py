"""岗位任务发布、调度、认领与交付。"""

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from blackboard_helpers import (
    FakeHub, MEMBER_ID, install_fake_llm, running_project, wait_for,
)


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def _position_id(service, title="开发工程师"):
    row = await service.store.db.fetch_one(
        "SELECT id FROM project_positions WHERE project_id = ? AND title = ?",
        ("project-a", title),
    )
    assert row is not None
    return row["id"]


async def _wait_status(service, task_id, status):
    async def current():
        task = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
        if task is None or task["status"] != status:
            return None
        if status == "ready":
            return task
        execution = await service.runtime.execution_engine.get_execution(task["execution_id"])
        return task if execution and execution["status"] in ("succeeded", "failed", "cancelled") else None
    return await wait_for(current)


async def test_position_delivery_flow(tmp_path):
    """ 岗位任务经唯一认领执行并由宿主交付。"""
    async with running_project(tmp_path) as service:
        position_id = await _position_id(service)
        raw = await service.runtime.tool_registry.execute(
            "task_publish",
            {"title": "制作测试报告", "description": "输出测试结论", "position_id": position_id},
            service.store.workspace_dir,
            agent_id=MEMBER_ID,
        )
        published = json.loads(raw)
        assert published["success"] is True
        task_id = published["task"]["id"]
        assert published["task"]["position_id"] == position_id
        assert "assignee_id_card" not in published["task"]
        task = await _wait_status(service, task_id, "delivered")
        assert task["claimed_agent_id"] == MEMBER_ID
        detail = await service.runtime.execution_engine.blackboard_tasks.detail(task_id)
        assert len(detail["attempts"]) == 1
        assert detail["attempts"][0]["status"] == "success"
        history = await service.store.db.fetch_all(
            "SELECT detail FROM blackboard_entries WHERE project_id = ? AND key = ? ORDER BY id ASC",
            ("project-a", f"task:{task_id}"),
        )
        statuses = [json.loads(row["detail"])["status"] for row in history]
        assert statuses == ["ready", "claimed", "running", "delivered"]
        artifacts = await service.runtime.blackboard.read(block="artifacts")
        assert any(str(task_id) in row["key"] for row in artifacts)
        deliveries = await service.runtime.blackboard.read(block="delivery")
        assert any(row["key"] == f"task:{task_id}:delivery" for row in deliveries)
        legacy = await service.store.db.fetch_one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        assert legacy is None


async def test_vacant_position_waits_without_model_call(tmp_path, fake_llm):
    """ 岗位空缺保持 ready 并记录 position_unstaffed，不按技能改选其他 Agent。"""
    async with running_project(tmp_path) as service:
        from backend.core.position_manager import PositionManager

        positions = PositionManager(service.store.db)
        created = await positions.create_position("project-a", "空缺岗位", "只负责空缺岗位任务")
        before = len(fake_llm.calls)
        published = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="等待到岗", description="不要改派", position_id=created["position"]["id"], source="test",
        )
        task_id = published["task"]["id"]
        task = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
        assert task["status"] == "ready"
        failures = await service.runtime.blackboard.read(block="failures")
        row = next(row for row in failures if row["key"] == f"task-position:{task_id}")
        detail = await service.runtime.blackboard.read_detail(row["id"])
        assert json.loads(detail["detail"])["event"] == "position_unstaffed"
        assert len(fake_llm.calls) == before


async def test_same_position_over_limit_stays_ready_then_drains(tmp_path, fake_llm):
    """ 同岗第 6 条任务不找第二名 Agent，名额释放后继续执行。"""
    async with running_project(tmp_path) as service:
        engine = service.runtime.execution_engine
        position_id = await _position_id(service)
        gate = asyncio.Event()
        fake_llm.gate = gate
        tasks = [
            await engine.blackboard_tasks.publish(
                title=f"同岗任务-{index}", description="同岗顺序执行", position_id=position_id,
            )
            for index in range(6)
        ]
        current = await engine.blackboard_tasks.list()
        assert sum(task["status"] in ("claimed", "running") for task in current) == 5
        assert sum(task["status"] == "ready" for task in current) == 1
        assert len({task["position_id"] for task in current}) == 1
        gate.set()
        for item in tasks:
            await _wait_status(service, item["task"]["id"], "delivered")
        attempts = await service.store.db.fetch_all("SELECT DISTINCT agent_id FROM task_attempts")
        assert {row["agent_id"] for row in attempts} == {MEMBER_ID}


async def test_hire_and_replace_rescan_only_pending_tasks(tmp_path, fake_llm):
    """ 招聘触发空缺岗位待办，替换只改变未开始任务，不改在途认领。"""
    from backend.core.position_manager import PositionManager
    from backend.core.project_store import save_agent_snapshot
    from backend.models.agent_profile import AgentProfile, Resume

    async with running_project(tmp_path) as service:
        engine = service.runtime.execution_engine
        positions = PositionManager(service.store.db)
        created = await positions.create_position("project-a", "新岗位", "负责独立的新职责")
        position_id = created["position"]["id"]
        published = await engine.blackboard_tasks.publish(
            title="等待新成员", description="到岗后执行", position_id=position_id,
        )
        task_id = published["task"]["id"]
        new_agent = AgentProfile(id_card="323456789012345678", name="新成员", resume=Resume(abilities=["testing"]))
        await save_agent_snapshot(service.store.db, new_agent)
        hired = await positions.hire_member("project-a", position_id, new_agent.id_card)
        assert hired["success"] is True
        await service.runtime.sync_members_from_positions()
        delivered = await _wait_status(service, task_id, "delivered")
        assert delivered["claimed_agent_id"] == new_agent.id_card


async def test_concurrent_claim_and_stale_result(tmp_path, fake_llm):
    """ 认领包含岗位与租约，旧结果不能覆盖当前交付。"""
    async with running_project(tmp_path) as service:
        engine = service.runtime.execution_engine
        engine.started = False
        position_id = await _position_id(service)
        published = await engine.blackboard_tasks.publish(
            title="竞争认领", description="只允许一个执行", position_id=position_id,
        )
        task_id = published["task"]["id"]
        gate = asyncio.Event()
        fake_llm.gate = gate
        engine.started = True
        first, second = await asyncio.gather(
            engine.blackboard_tasks.claim_ready(task_id),
            engine.blackboard_tasks.claim_ready(task_id),
        )
        assert bool(first) != bool(second)
        claim = first or second
        assert claim["position_id"] == position_id
        assert claim["lease_expires_at"]
        task = await engine.blackboard_tasks.get(task_id)
        metadata = {"task_id": task_id, "claim_id": task["claim_id"], "attempt": 1}
        gate.set()
        delivered = await _wait_status(service, task_id, "delivered")
        await engine.blackboard_tasks.deliver(metadata, delivered["execution_id"], "迟到旧结果", MEMBER_ID)
        current = await engine.blackboard_tasks.get(task_id)
        assert current["status"] == "delivered"
        assert len((await engine.blackboard_tasks.detail(task_id))["attempts"]) == 1
        stale = await service.runtime.blackboard.read(
            block="failures", key=f"stale:{task_id}:{delivered['execution_id']}",
        )
        assert stale


async def test_expired_claim_cancels_before_failure_without_second_execution(tmp_path, fake_llm):
    """ 过期认领先取消原执行再记 claim_expired，不启动第二个执行。"""
    async with running_project(tmp_path) as service:
        engine = service.runtime.execution_engine
        position_id = await _position_id(service)
        gate = asyncio.Event()
        fake_llm.gate = gate
        published = await engine.blackboard_tasks.publish(
            title="租约过期", description="不得重复执行", position_id=position_id,
        )
        task_id = published["task"]["id"]
        async def running():
            task = await engine.blackboard_tasks.get(task_id)
            return task if task["status"] == "running" else None
        task = await wait_for(running)
        task["lease_expires_at"] = (datetime.now() - timedelta(seconds=1)).isoformat()
        await engine.blackboard_tasks._write(task, "test")
        await engine.blackboard_tasks.recover_expired()
        gate.set()
        failed = await _wait_status(service, task_id, "failed")
        assert failed["failure_count"] == 1
        attempts = await engine.blackboard_tasks.detail(task_id)
        assert len(attempts["attempts"]) == 1
        rows = await service.store.db.fetch_all(
            "SELECT COUNT(*) AS n FROM agent_executions WHERE trigger_type = 'task_ready'"
        )
        assert rows[0]["n"] == 1


async def test_failure_requires_explicit_retry(tmp_path, fake_llm):
    """ 失败不自动重试，显式重试才产生新尝试并重置连续计数。"""
    async with running_project(tmp_path) as service:
        engine = service.runtime.execution_engine
        position_id = await _position_id(service)
        fail = {"value": True}

        def responder(messages):
            text = json.dumps(messages, ensure_ascii=False)
            if "失败任务" in text and fail["value"]:
                return ""
            from blackboard_helpers import LEADER_REPLY
            return LEADER_REPLY

        fake_llm.responder = responder
        published = await engine.blackboard_tasks.publish(
            title="失败任务", description="失败后等待协调", position_id=position_id,
        )
        task_id = published["task"]["id"]
        failed = await _wait_status(service, task_id, "failed")
        assert failed["failure_count"] == 1
        await asyncio.sleep(0.05)
        assert len((await engine.blackboard_tasks.detail(task_id))["attempts"]) == 1
        fail["value"] = False
        retried = await engine.blackboard_tasks.retry(task_id, "test")
        assert retried["success"] is True
        delivered = await _wait_status(service, task_id, "delivered")
        assert delivered["failure_count"] == 0
        assert len((await engine.blackboard_tasks.detail(task_id))["attempts"]) == 2


async def test_ready_task_survives_service_restart_once(tmp_path, fake_llm):
    """ ready 任务重启后仍被发现，重放只形成一个有效交付。"""
    from blackboard_helpers import seed_project
    from backend.core.project_service import ProjectService

    await seed_project(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    engine = first.runtime.execution_engine
    engine.started = False
    position_id = await _position_id(first)
    published = await engine.blackboard_tasks.publish(
        title="重启待办", description="恢复后只执行一次", position_id=position_id,
    )
    task_id = published["task"]["id"]
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        await _wait_status(second, task_id, "delivered")
        assert len((await second.runtime.execution_engine.blackboard_tasks.detail(task_id))["attempts"]) == 1
    finally:
        await second.stop()
