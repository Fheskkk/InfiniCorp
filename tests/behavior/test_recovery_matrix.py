"""项目容器重建后的恢复矩阵。"""
import asyncio
import time

import pytest

from blackboard_helpers import (
    FakeHub, install_fake_llm, seed_project,
)
from backend.core.activity_log import ActivityLog
from backend.core.project_service import ProjectService
from backend.core.project_store import ProjectStore

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def _seed(tmp_path, status="active", run_state="working"):
    await seed_project(tmp_path)
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.open()
    await store.db.execute(
        "UPDATE projects SET status = ?, run_state = ? WHERE id = 'project-a'",
        (status, run_state),
    )
    await store.db.commit()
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
    """working 且跑过协调步骤的项目重建后自动产生 recovery 协调步骤。"""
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
    ("status", "run_state"),
    [
        ("active", "paused"),
        ("active", "waiting_user"),
        ("active", "budget_exhausted"),
        ("completed", "completed"),
        ("archived", "stopped"),
    ],
)
async def test_non_working_states_do_not_auto_recover(
    tmp_path, status, run_state,
):
    """paused / waiting_user / budget_exhausted / completed / archived 不产生 recovery。"""
    await _seed(tmp_path, status=status, run_state=run_state)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        await asyncio.sleep(0.2)
        assert not await _has_recovery(tmp_path)
        project = await service.store.get_project()
        assert (project["status"], project["run_state"]) == (status, run_state)
    finally:
        await service.stop()


async def test_interrupted_running_execution_is_cancelled(tmp_path):
    """重启前 running 的执行被标记 cancelled，错误含容器中断。"""
    await _seed(tmp_path)
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.open()
    now = "2026-12-10T00:00:00"
    await store.db.execute(
        "INSERT INTO runtime_events (event_id, project_id, type, payload, status, "
        "attempt_count, created_at, updated_at) VALUES ('ev-1', 'project-a', "
        "'user_message', '{}', 'running', 1, ?, ?)",
        (now, now),
    )
    await store.db.execute(
        "INSERT INTO work_executions (execution_id, project_id, kind, trigger_type, "
        "trigger_event_id, status, input_text, created_at, started_at) VALUES "
        "('exec-1', 'project-a', 'coordinator', 'user_message', 'ev-1', "
        "'running', '执行中的输入', ?, ?)",
        (now, now),
    )
    await store.db.commit()
    await store.close()

    service = ProjectService("project-a", data_root=tmp_path)
    await service.start(auto_recover=False)
    try:
        loaded = await service.get_execution("exec-1")
        assert loaded["execution"]["status"] == "cancelled"
        assert "容器中断" in loaded["execution"]["error"]
    finally:
        await service.stop()


async def test_history_and_prompts_survive_restart(tmp_path):
    """恢复后对话、提示词片段与活动日志保留，不产生新的智能体数据。"""
    await _seed(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start(auto_recover=False)
    await first.chat("保留这句话")
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        await _wait_for(lambda: _has_recovery(tmp_path))
        assert any(
            message["content"] == "保留这句话"
            for message in second.runtime.get_chat_history()
        )
        prompts = await second.runtime.blackboard.read(block="prompts")
        assert any(row["key"] == "prompt:system" for row in prompts)
        tables = {
            row["name"]
            for row in await second.store.db.fetch_all(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "agents" not in tables and "project_positions" not in tables
    finally:
        await second.stop()


async def test_first_start_does_not_recover(tmp_path):
    """首次启动没有历史协调步骤，不产生 recovery。"""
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