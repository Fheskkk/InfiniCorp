"""活动日志后端查询与界面契约。"""

import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from blackboard_helpers import FakeHub, install_fake_llm, tool_response, wait_for
from backend.core.activity_log import ACTIVITY_RESULTS, ACTIVITY_TYPES, ActivityLog
from backend.core.controller import controller

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "src" / "components"


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


@pytest.fixture
async def project(client):
    created: list[str] = []

    async def _make(name: str = "项目") -> dict:
        resp = await client.post(
            "/projects",
            json={"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": "spec"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        created.append(body["project"]["id"])
        return body

    yield _make

    for pid in created:
        rt = controller.runtimes.pop(pid, None)
        if rt is not None:
            await rt.stop()
        await client.delete(f"/projects/{pid}")


async def _activity(client, pid: str, **params) -> dict:
    resp = await client.get(f"/projects/{pid}/activity", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_activity_is_append_only_and_fields_are_current(client, project, db):
    """活动日志只有 GET；记录字段齐全、只追加不覆盖。"""
    body = await project()
    pid = body["project"]["id"]
    log = ActivityLog(db)
    first = await log.append(pid, "user_message", action="第一条", result="info", actor="user")
    second = await log.append(pid, "user_message", action="第二条", result="info", actor="user")
    assert first != second
    rows = await db.fetch_all(
        "SELECT id, action FROM activity_log WHERE project_id = ? AND id IN (?, ?)",
        (pid, first, second),
    )
    assert {r["action"] for r in rows} == {"第一条", "第二条"}

    for method in ("PUT", "PATCH", "DELETE"):
        resp = await client.request(method, f"/projects/{pid}/activity")
        assert resp.status_code == 405, (method, resp.text)
    from backend.main import app

    methods = app.openapi()["paths"]["/api/projects/{project_id}/activity"]
    assert set(methods) == {"get"}

    await log.append(
        pid, "tool_call", action="测试", result="failed", task_id=None,
        detail={"reason": "x"}, actor="model",
    )
    payload = await _activity(client, pid)
    required = {
        "id", "project_id", "occurred_at", "type", "action", "result",
        "task_id", "detail", "actor",
    }
    for item in payload["items"]:
        assert required <= set(item)
        assert not {"position_id", "agent_id"} & set(item)
        assert re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}", item["occurred_at"]
        )
        assert item["result"] in ACTIVITY_RESULTS
        assert isinstance(item["detail"], dict)
        assert item["project_id"] == pid


async def test_one_action_writes_one_user_message_record(client, project):
    """一次用户消息只追加一条 user_message，查询不重复追加。"""
    body = await project()
    pid = body["project"]["id"]
    before = (await _activity(client, pid, type="user_message"))["total"]
    await client.post(f"/projects/{pid}/chat", json={"content": "只算一条"})
    mid = (await _activity(client, pid, type="user_message"))["total"]
    assert mid == before + 1
    assert (await _activity(client, pid, type="user_message"))["total"] == mid


async def test_core_production_paths_write_expected_activity_types(
    client, project, db, fake_llm,
):
    """创建、对话、工具、任务、预算、暂停/继续/停止/重开、提示词与完成都产生对应日志。"""
    expected = {
        "user_message", "program_decision", "context_read", "program_report",
        "tool_call", "task_output", "task_failure", "budget_event",
        "paused", "resumed", "stopped", "heartbeat", "round_limit",
        "project_completed", "project_reopened", "prompt_updated", "service_resumed",
    }
    assert expected == set(ACTIVITY_TYPES)

    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    fake_llm.script = [
        tool_response(("capability_request", {"capabilities": ["task_list"]})),
        "理解：已查看。\n下一步：无\n已安排：无\n需要你决定：无",
    ]
    await client.post(f"/projects/{pid}/chat", json={"content": "查任务"})

    published = await rt.program.tasks.publish(
        title="日志任务", description="产出日志", source="model",
    )
    await wait_for(
        lambda: _task_status(rt, published["task"]["id"], "delivered")
    )
    await rt.prompt_store.update(
        key="prompt:task:default", content="日志更新规则", reason="记录",
    )
    await client.put(f"/projects/{pid}/runtime/budget", json={"daily_limit": 5000})
    await client.post(f"/projects/{pid}/runtime/pause")
    await client.post(f"/projects/{pid}/runtime/resume")
    await wait_for(lambda: _has_execution(rt, "resume", "succeeded"))
    await wait_for(lambda: _idle(rt))
    rt.heartbeat_seconds = 0.01
    rt._last_activity_at = datetime.now() - timedelta(seconds=1)
    await rt.tick()
    await client.post(f"/projects/{pid}/runtime/stop")
    await client.post(f"/projects/{pid}/runtime/reopen")
    rt = controller.runtimes[pid]
    await wait_for(lambda: _has_execution(rt, "reopen", "succeeded"))
    fake_llm.script = [
        tool_response(("capability_request", {"capabilities": ["complete_project"]})),
        tool_response(("complete_project", {
            "done": "完成", "outputs": [], "unfinished": [], "task_stats": {},
        })),
    ]
    await client.post(f"/projects/{pid}/chat", json={"content": "关闭公司"})

    produced = {
        item["type"] for item in (await _activity(client, pid, limit=500))["items"]
    }
    for kind in (
        "user_message", "program_decision", "context_read", "program_report",
        "tool_call", "task_output", "budget_event", "paused", "resumed",
        "stopped", "project_reopened", "heartbeat",
        "prompt_updated", "project_completed",
    ):
        assert kind in produced, (kind, sorted(produced))


async def _task_status(runtime, task_id, status):
    task = await runtime.program.tasks.get(task_id)
    return bool(task and task["status"] == status)


async def _idle(runtime):
    if runtime.program.running_count() > 0:
        return False
    row = await runtime.project_manager.db.fetch_one(
        "SELECT COUNT(*) AS n FROM work_executions "
        "WHERE project_id = ? AND status IN ('queued', 'running')",
        (runtime.project_id,),
    )
    return not (row and row["n"] > 0)


async def _has_execution(runtime, trigger, status):
    row = await runtime.project_manager.db.fetch_one(
        "SELECT COUNT(*) AS n FROM work_executions "
        "WHERE project_id = ? AND trigger_type = ? AND status = ?",
        (runtime.project_id, trigger, status),
    )
    return bool(row and row["n"] > 0)


async def test_query_filters_pagination_and_time_bounds(client, project, db):
    """type/actor/task 过滤、start 含 end 不含、按时间+id 升序、total 是分页前总数。"""
    body = await project()
    pid = body["project"]["id"]
    log = ActivityLog(db)
    ids = []
    for idx, moment in enumerate((
        "2020-01-01T00:00:00.000001",
        "2020-01-01T00:00:01.000002",
        "2020-01-01T00:00:02.000003",
    )):
        row_id = await log.append(
            pid, "user_message", action=f"记录{idx}", result="info",
            actor="user" if idx < 2 else "program",
            task_id="task-a" if idx == 0 else None,
        )
        ids.append(row_id)
        await db.execute(
            "UPDATE activity_log SET occurred_at = ? WHERE id = ?", (moment, row_id)
        )
    await db.commit()

    all_rows = await _activity(client, pid, limit=500)
    keys = [(r["occurred_at"], r["id"]) for r in all_rows["items"]]
    assert keys == sorted(keys)
    only_user = await _activity(client, pid, actor="user", limit=500)
    assert only_user["total"] == 2
    assert all(r["actor"] == "user" for r in only_user["items"])
    by_task = await _activity(client, pid, task_id="task-a", limit=500)
    assert [r["id"] for r in by_task["items"]] == [ids[0]]
    window = await _activity(
        client, pid,
        start="2020-01-01T00:00:01", end="2020-01-01T00:00:02", limit=500,
    )
    assert [r["id"] for r in window["items"]] == [ids[1]]
    page = await _activity(client, pid, limit=1, offset=1)
    assert page["total"] == all_rows["total"]
    assert len(page["items"]) == 1
    assert page["items"][0]["id"] == all_rows["items"][1]["id"]
    assert (await _activity(client, pid, type="不存在的类型"))["items"] == []
    for bad in (
        {"limit": 501}, {"limit": 0}, {"limit": "abc"}, {"offset": -1},
        {"start": "不是时间"}, {"end": "2020-13-40"},
    ):
        resp = await client.get(f"/projects/{pid}/activity", params=bad)
        assert resp.status_code == 422, (bad, resp.text)
    missing = await client.get("/projects/从未存在的项目/activity")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "项目不存在"


async def test_log_survives_runtime_restart_and_is_not_auto_pruned(client, project):
    """重建运行时后记录 id 与内容不变；反复查询不会清理日志。"""
    body = await project()
    pid = body["project"]["id"]
    before = await _activity(client, pid, limit=500)
    ids_before = [r["id"] for r in before["items"]]

    rt = controller.runtimes.pop(pid)
    await rt.stop()
    assert (await client.get(f"/projects/{pid}/state")).status_code == 200
    after = await _activity(client, pid, limit=500)
    assert [r["id"] for r in after["items"]][: len(ids_before)] == ids_before
    first = {r["id"]: r for r in before["items"]}
    for row in after["items"]:
        if row["id"] in first:
            assert row == first[row["id"]]
    for _ in range(3):
        await _activity(client, pid, limit=500)
    assert (await _activity(client, pid, limit=500))["total"] == after["total"]


def test_activity_panel_has_no_agent_or_position_filters():
    """活动日志界面提供执行者筛选，不再出现岗位/智能体/成员/回流入口。"""
    source = (FRONTEND / "ActivityLogPanel.vue").read_text(encoding="utf-8")
    assert "活动日志" in source and "执行者" in source
    for removed in ("岗 位", "智能体", "成员", "回流", "teamApi", "refluxApi", "agent_id"):
        assert removed not in source, removed
    assert "prompt_updated" in source and "task_output" in source