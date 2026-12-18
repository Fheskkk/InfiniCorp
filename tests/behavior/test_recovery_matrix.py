"""项目容器重建后的恢复矩阵"""
import asyncio
import time

import pytest

import backend.core.project_runtime as pr_mod
from backend.core.activity_log import ActivityLog
from backend.core.position_manager import PositionManager
from backend.core.project_service import ProjectService
from backend.core.project_store import ProjectStore
from backend.core.task_manager import TaskManager
from backend.models.agent_profile import AgentProfile

pytestmark = pytest.mark.integration

LEADER_ID = "123456789012345678"
LEADER_REPLY = """理解：继续推进。
下一步：继续。
已安排：无
需要你决定：无"""


class _FakeHub:
    def __call__(self, model=None):
        return _FakeClient()

    async def reply(self):
        return LEADER_REPLY


class _FakeClient:
    model = "fake"

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        return LEADER_REPLY

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        yield LEADER_REPLY

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        return LEADER_REPLY


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    monkeypatch.setattr(pr_mod, "LLMClient", _FakeHub())
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)


async def _seed(tmp_path, status="active", leader_status="working"):
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.initialize(
        name="恢复项目",
        leader_id_card=LEADER_ID,
        status=status,
        leader_status=leader_status,
    )
    await store.save_agent_snapshot(AgentProfile(
        id_card=LEADER_ID, name="Leader", system_prompt="负责", is_leader=True,
    ))
    await PositionManager(store.db).create_leader_position("project-a", LEADER_ID)
    await store.close()


async def _logs(tmp_path):
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.open(read_only=True)
    try:
        return await ActivityLog(store.db).list_for_project("project-a")
    finally:
        await store.close()


async def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


async def _has_recovery(tmp_path):
    return any(
        row["type"] == "context_read" and row["detail"].get("trigger") == "recovery"
        for row in await _logs(tmp_path)
    )


async def test_working_project_auto_recovers_after_restart(tmp_path):
    """working 且跑过轮次的项目重建后自动产生 recovery 轮"""
    await _seed(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start(auto_recover=False)
    await first.chat("先跑一轮")
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        await _wait_for(lambda: _has_recovery(tmp_path))
        logs = await _logs(tmp_path)
        assert sum(1 for row in logs if row["type"] == "context_read") >= 2
    finally:
        await second.stop()


@pytest.mark.parametrize(
    ("status", "leader_status"),
    [
        ("active", "paused"),
        ("active", "waiting_user"),
        ("active", "budget_exhausted"),
        ("completed", "completed"),
        ("archived", "stopped"),
    ],
)
async def test_non_working_states_do_not_auto_recover(
    tmp_path, status, leader_status
):
    """paused / waiting_user / budget_exhausted / completed / archived 不产生 recovery 轮"""
    await _seed(tmp_path, status=status, leader_status=leader_status)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        await asyncio.sleep(0.2)
        assert not await _has_recovery(tmp_path)
        project = await service.store.get_project()
        assert (project["status"], project["leader_status"]) == (status, leader_status)
    finally:
        await service.stop()


async def test_interrupted_running_attempt_is_cancelled(tmp_path):
    """重启前 running 的尝试被标记 cancelled，错误含容器中断"""
    await _seed(tmp_path)
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.open()
    manager = TaskManager(store.db, "project-a")
    task = await manager.create(title="执行中的任务", assignee_id_card=LEADER_ID)
    attempt = await manager.start_attempt(task["id"], LEADER_ID)
    await store.close()

    service = ProjectService("project-a", data_root=tmp_path)
    await service.start(auto_recover=False)
    try:
        store = ProjectStore("project-a", data_root=tmp_path)
        await store.open(read_only=True)
        try:
            loaded = await TaskManager(store.db, "project-a").get_attempt(attempt["attempt_id"])
        finally:
            await store.close()
        assert loaded["status"] == "cancelled"
        assert "容器中断" in loaded["error"]
    finally:
        await service.stop()


async def test_identity_team_and_history_survive_restart(tmp_path):
    """恢复后 Leader、岗位、对话与日志保留，不新增 Leader"""
    await _seed(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start(auto_recover=False)
    await first.chat("保留这句话")
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        await _wait_for(lambda: _has_recovery(tmp_path))
        assert len([c for c in second.runtime.agent_profiles if c == LEADER_ID]) == 1
        assert any(
            message["content"] == "保留这句话"
            for message in second.runtime.get_chat_history()
        )
        store = ProjectStore("project-a", data_root=tmp_path)
        await store.open(read_only=True)
        try:
            leaders = await store.db.fetch_all(
                "SELECT * FROM agents WHERE is_leader = 1"
            )
            positions = await store.db.fetch_all(
                "SELECT * FROM project_positions WHERE project_id = 'project-a'"
            )
        finally:
            await store.close()
        assert len(leaders) == 1
        assert len(positions) == 1
    finally:
        await second.stop()


async def test_first_start_does_not_recover(tmp_path):
    """首次启动没有历史轮次，不产生 recovery 轮"""
    await _seed(tmp_path)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        await asyncio.sleep(0.2)
        assert not await _has_recovery(tmp_path)
        logs = await _logs(tmp_path)
        assert all(row["type"] != "context_read" for row in logs)
    finally:
        await service.stop()