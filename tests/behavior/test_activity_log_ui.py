"""活动日志与界面调整

后端查询走进程内 HTTP；界面部分读取前端源码做静态契约断言（本机没有 JS 运行器）。
"""

import json
import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import backend.core.project_runtime as pr_mod
from backend.core.activity_log import ACTIVITY_RESULTS, ACTIVITY_TYPES, ActivityLog
from backend.core.controller import controller

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "src" / "components"

LEADER_REPLY = """理解：推进项目目标。
下一步：继续执行任务。
已安排：无
需要你决定：无

```leader-meta
{"understanding": "推进项目目标。", "next_steps": ["继续执行任务"], "assignments": [], "decisions_needed": []}
```"""

MEMBER_REPLY = "成员产出：日志用。"

class _FakeHub:
    def __init__(self):
        self.script: list = []
        self.calls: list[dict] = []
        self.default = LEADER_REPLY

    def reset(self, script=None):
        self.script = list(script or [])

    def __call__(self, model=None):
        return _FakeClient(self)

    async def reply(self, tools=None):
        return self.script.pop(0) if self.script else self.default

class _FakeClient:
    def __init__(self, hub: _FakeHub):
        self.hub = hub
        self.model = "fake"

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"messages": messages})
        return await self.hub.reply()

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        yield await self.hub.reply()

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"messages": messages, "tools": tools})
        is_leader = any(
            t.get("function", {}).get("name") == "complete_project"
            for t in (tools or [])
        )
        if not is_leader:
            return MEMBER_REPLY
        return await self.hub.reply(tools=tools)

@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    from backend.core import leader_budget

    hub = _FakeHub()
    monkeypatch.setattr(pr_mod, "LLMClient", hub)
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)
    original = dict(leader_budget._config)
    leader_budget.configure_from_env()
    yield hub
    leader_budget._config.clear()
    leader_budget._config.update(original)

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
        await client.delete(f"/projects/{pid}")

@pytest.fixture
async def members(client, db):
    ids: list[str] = []

    async def _make(name: str = "日志成员") -> dict:
        resp = await client.post(
            "/talent", json={"system_prompt": "你是测试成员。", "name": name}
        )
        assert resp.status_code == 200, resp.text
        profile = resp.json()
        ids.append(profile["id_card"])
        return profile

    yield _make

    for id_card in ids:
        resp = await client.delete(f"/talent/{id_card}")
        if resp.status_code != 200:
            await db.execute("DELETE FROM agents WHERE id_card = ?", (id_card,))
            await db.commit()

def tool_response(*calls):
    tool_calls = []
    for idx, (name, args) in enumerate(calls):
        tool_calls.append({
            "id": f"call-{idx}-{uuid.uuid4().hex[:4]}",
            "type": "function",
            "function": {
                "name": name,
                "arguments": args,
                "_raw_arguments": json.dumps(args, ensure_ascii=False),
            },
        })
    return {"tool_calls": tool_calls, "content": ""}

async def _wait_for(predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio_sleep()
    raise AssertionError("等待条件超时")

async def asyncio_sleep():
    import asyncio
    await asyncio.sleep(0.01)

async def _activity(client, pid: str, **params) -> dict:
    resp = await client.get(f"/projects/{pid}/activity", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()

async def _add_position(client, pid: str, title: str, responsibility: str) -> dict:
    resp = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": title, "responsibility": responsibility},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["position"]

async def _assign(client, pid: str, pos_id: str, id_card: str) -> None:
    resp = await client.post(
        f"/projects/{pid}/team/positions/{pos_id}/assign",
        json={"id_card": id_card},
    )
    assert resp.status_code == 200, resp.text

# ─── 只追加、不可编辑 ───────────────────────────────

async def test_activity_is_append_only_and_write_verbs_are_405(
    client, project, db
):
    """活动日志只有 GET；PUT/PATCH/DELETE 405；重复追加不会覆盖已有记录"""
    body = await project()
    pid = body["project"]["id"]
    log = ActivityLog(db)
    first = await log.append(pid, "user_message", action="第一条", result="info")
    second = await log.append(pid, "user_message", action="第二条", result="info")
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

async def test_one_action_writes_one_record(client, project, db):
    """一次用户消息只追加一条 user_message，不因查询重复追加"""
    body = await project()
    pid = body["project"]["id"]
    before = (await _activity(client, pid, type="user_message"))["total"]
    await client.post(f"/projects/{pid}/chat", json={"content": "只算一条"})
    mid = (await _activity(client, pid, type="user_message"))["total"]
    assert mid == before + 1
    again = (await _activity(client, pid, type="user_message"))["total"]
    assert again == mid

# ─── 每条记录的字段 ─────────────────────────────────

async def test_every_record_has_all_fields_and_allowed_result(
    client, project, db
):
    """字段齐全、occurred_at 为微秒 ISO、result 限定四种、detail 是对象"""
    body = await project()
    pid = body["project"]["id"]
    log = ActivityLog(db)
    await log.append(pid, "tool_call", action="测试", result="failed",
                     position_id=None, agent_id=None, task_id=None,
                     detail={"reason": "x"})
    payload = await _activity(client, pid)
    assert payload["total"] >= 1
    required = {
        "id", "project_id", "occurred_at", "type", "position_id", "agent_id",
        "action", "result", "task_id", "detail",
    }
    for item in payload["items"]:
        assert required <= set(item)
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}", item["occurred_at"])
        assert item["result"] in ACTIVITY_RESULTS
        assert isinstance(item["detail"], dict)
        assert item["project_id"] == pid

# ─── 记录类型覆盖需求列出的全部动作 ─────────────────

async def test_activity_type_set_and_core_production_paths(
    client, project, members, db, fake_llm
):
    """类型常量覆盖需求清单；团队 / 任务 / 生命周期动作都真的产生对应记录"""
    expected = {
        "user_message", "leader_decision", "position_created", "position_deleted",
        "member_hired", "member_fired", "member_replaced", "creator_request",
        "task_assigned", "task_output", "tool_call", "budget_event",
        "paused", "resumed", "stopped", "heartbeat", "round_limit",
        "task_failure", "project_completed", "project_reopened", "reflux",
        "service_resumed",
    }
    assert expected <= set(ACTIVITY_TYPES)

    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    member = await members("甲成员")
    replacement = await members("乙成员")
    pos = await _add_position(client, pid, "日志岗位", "负责日志")
    await _assign(client, pid, pos["id"], member["id_card"])

    # 任务派发与成员产出（在成员仍任职时执行）
    await rt.dispatch_task("日志任务", "", member["id_card"])
    await _wait_for(lambda: _attempts_idle(rt))
    await _wait_until_round_idle(rt)

    await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/replace",
        json={"id_card": replacement["id_card"]},
    )
    await client.post(f"/projects/{pid}/team/positions/{pos['id']}/fire")
    await client.delete(f"/projects/{pid}/team/positions/{pos['id']}")

    # Leader 工具调用
    fake_llm.reset(script=[tool_response(("task_list", {})), LEADER_REPLY])
    await client.post(f"/projects/{pid}/chat", json={"content": "查任务"})

    await client.put(f"/projects/{pid}/leader/budget", json={"daily_limit": 2000})
    await client.post(f"/projects/{pid}/leader/pause")
    await client.post(f"/projects/{pid}/leader/resume")

    async def _triggered(trigger: str) -> bool:
        rows = (await _activity(client, pid, type="context_read", limit=500))["items"]
        return any(row["detail"].get("trigger") == trigger for row in rows)

    await _wait_for(lambda: _triggered("resume"))
    await _wait_until_round_idle(rt)
    rt.heartbeat_seconds = 0.05
    rt._last_activity_at = datetime.now() - timedelta(seconds=1)
    await rt.tick()
    await _wait_until_round_idle(rt)
    await client.post(f"/projects/{pid}/leader/stop")
    await client.post(f"/projects/{pid}/leader/reopen")
    await controller.complete_project(pid)

    produced = {
        item["type"] for item in (await _activity(client, pid, limit=500))["items"]
    }
    core = {
        "user_message", "leader_decision", "position_created", "position_deleted",
        "member_hired", "member_fired", "member_replaced", "task_assigned",
        "task_output", "tool_call", "budget_event", "paused", "resumed",
        "stopped", "heartbeat", "project_completed", "project_reopened",
    }
    assert core <= produced, sorted(core - produced)

async def _attempts_idle(rt) -> bool:
    return not rt._attempt_tasks and all(v == 0 for v in rt._active_tasks.values())

async def _wait_until_round_idle(rt) -> None:
    await _wait_for(lambda: _round_idle(rt))

async def _round_idle(rt) -> bool:
    return not rt._round_active

# ─── 按条件查询 ─────────────────────────────────────

async def test_query_filters_pagination_and_time_bounds(client, project, db):
    """type/position/agent/task 过滤、start 含 end 不含、按时间+id 升序、total 是分页前总数"""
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
            pid, "user_message",
            action=f"记录{idx}", result="info",
            position_id="pos-a" if idx < 2 else "pos-b",
            agent_id="agent-a" if idx != 1 else "agent-b",
            task_id="task-a" if idx == 0 else None,
        )
        ids.append(row_id)
        await db.execute(
            "UPDATE activity_log SET occurred_at = ? WHERE id = ?", (moment, row_id)
        )
    await db.commit()

    all_rows = await _activity(client, pid, limit=500)
    assert all_rows["total"] >= 3
    keys = [(r["occurred_at"], r["id"]) for r in all_rows["items"]]
    assert keys == sorted(keys), "按 occurred_at 升序、同一时间按 id 升序"

    only_a = await _activity(client, pid, position_id="pos-a", limit=500)
    assert only_a["total"] == 2
    assert all(r["position_id"] == "pos-a" for r in only_a["items"])

    by_agent = await _activity(client, pid, agent_id="agent-b", limit=500)
    assert [r["id"] for r in by_agent["items"]] == [ids[1]]

    by_task = await _activity(client, pid, task_id="task-a", limit=500)
    assert [r["id"] for r in by_task["items"]] == [ids[0]]

    window = await _activity(
        client, pid,
        start="2020-01-01T00:00:01", end="2020-01-01T00:00:02",
        limit=500,
    )
    assert [r["id"] for r in window["items"]] == [ids[1]], "start 含、end 不含"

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

# ─── 日志持久化且重启后可查 ─────────────────────────

async def test_log_survives_runtime_restart_and_is_not_auto_pruned(
    client, project, db
):
    """重建运行时后记录 id 与内容不变；反复查询不会清理日志"""
    body = await project()
    pid = body["project"]["id"]
    before = await _activity(client, pid, limit=500)
    ids_before = [r["id"] for r in before["items"]]

    rt = controller.runtimes.pop(pid)
    await rt.stop()
    assert (await client.get(f"/projects/{pid}/state")).status_code == 200

    after = await _activity(client, pid, limit=500)
    assert [r["id"] for r in after["items"]][:len(ids_before)] == ids_before
    first = {r["id"]: r for r in before["items"]}
    for row in after["items"]:
        if row["id"] in first:
            assert row == first[row["id"]]

    for _ in range(3):
        await _activity(client, pid, limit=500)
    assert (await _activity(client, pid, limit=500))["total"] == after["total"]

# ─── 团队面板移除 ──────────────────────────────────

# ─── 活动日志界面可查询团队变化 ─────────────────────

# ─── 只读成员列表与回流入口 ─────────────────────────

# ─── 运行状态与预算展示 ─────────────────────────────

# ─── 人才库标识 ────────────────────────────────────

# ─── 项目创建流程与 Leader 对话主界面 ───────────────

# ─── 黑板保持只读展示 ──────────────────────────────

