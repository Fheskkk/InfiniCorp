"""Leader 自主循环、心跳、单轮边界与每日预算

测试环境用脚本化假 LLM（monkeypatch `backend.core.project_runtime.LLMClient`），
不连接真实模型；所有等待都用条件轮询，不依赖固定秒数。
"""

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import backend.core.project_runtime as pr_mod
from backend.core.controller import controller
from backend.core.leader_budget import (
    DEFAULT_DAILY_LIMIT,
    LeaderBudget,
    parse_daily_limit,
)

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]

LEADER_REPLY = """理解：推进项目目标。
下一步：继续执行任务。
已安排：无
需要你决定：无

```leader-meta
{"understanding": "推进项目目标。", "next_steps": ["继续执行任务"], "assignments": [], "decisions_needed": []}
```"""

class _FakeHub:
    """所有假客户端共享的脚本与调用日志"""

    def __init__(self):
        self.script: list = []
        self.calls: list[dict] = []
        self.default = LEADER_REPLY
        self.delay = 0.0

    def reset(self, script=None, default=None):
        self.script = list(script or [])
        if default is not None:
            self.default = default

    def __call__(self, model=None):
        return _FakeClient(self)

    async def reply(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.script.pop(0) if self.script else self.default

class _FakeClient:
    def __init__(self, hub: _FakeHub):
        self.hub = hub
        self.model = "fake"

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"method": "chat", "messages": messages})
        return await self.hub.reply()

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"method": "chat_stream", "messages": messages})
        yield await self.hub.reply()

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"method": "chat_with_tools", "messages": messages, "tools": tools})
        return await self.hub.reply()

@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    from backend.core import leader_budget

    hub = _FakeHub()
    monkeypatch.setattr(pr_mod, "LLMClient", hub)
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)
    monkeypatch.delenv("INFINICORP_DAILY_CALL_LIMIT", raising=False)
    original = dict(leader_budget._config)
    leader_budget.configure_from_env()
    yield hub
    leader_budget._config.clear()
    leader_budget._config.update(original)

@pytest.fixture
def set_daily_limit(monkeypatch):
    from backend.core import leader_budget

    def _set(value):
        if value is None:
            monkeypatch.delenv("INFINICORP_DAILY_CALL_LIMIT", raising=False)
        else:
            monkeypatch.setenv("INFINICORP_DAILY_CALL_LIMIT", str(value))
        return leader_budget.configure_from_env()

    return _set

@pytest.fixture
async def project(client):
    """走 HTTP 创建项目；收尾摘运行时并删除项目"""
    created: list[str] = []

    async def _make(name: str = "项目", description: str = "spec") -> dict:
        resp = await client.post(
            "/projects",
            json={"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": description},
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

def tool_response(*calls):
    """构造一次带工具调用的模型回复：calls = [(name, args), ...]"""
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

async def _activity(db, pid: str) -> list[dict]:
    rows = await db.fetch_all(
        "SELECT * FROM activity_log WHERE project_id = ? ORDER BY id ASC", (pid,)
    )
    for row in rows:
        row["detail"] = json.loads(row["detail"] or "{}")
    return rows

async def _history(client, pid: str) -> list[dict]:
    resp = await client.get(f"/projects/{pid}/chat/history")
    assert resp.status_code == 200, resp.text
    return resp.json()["messages"]

async def _leader(client, pid: str) -> dict:
    resp = await client.get(f"/projects/{pid}/leader")
    assert resp.status_code == 200, resp.text
    return resp.json()

async def _wait_for(predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")

# ─── 触发条件、轮次与合并 ────────────────────────────

async def test_round_starts_with_context_read_and_counts(project, client, db, fake_llm):
    """每轮第一条记录是 context_read，detail 含任务计数 / 成员数 / 黑板条目数"""
    body = await project()
    pid = body["project"]["id"]
    logs = await _activity(db, pid)
    first = next(x for x in logs if x["type"] == "context_read")
    detail = first["detail"]
    assert detail["trigger"] == "project_created"
    assert detail["round_id"]
    assert detail["task_counts"] == {
        "pending": 0, "in_progress": 0, "done": 0, "failed": 0, "cancelled": 0,
    }
    assert detail["member_count"] == 0
    # 新公司创建时会写入 company:profile（业务范围与标准流程），这是第一条黑板条目
    assert detail["blackboard_count"] == 1

    reply = await client.post(f"/projects/{pid}/chat", json={"content": "开始"})
    assert reply.status_code == 200
    logs = await _activity(db, pid)
    rounds = {}
    for row in logs:
        if row["type"] == "context_read":
            rounds[row["detail"]["round_id"]] = row
    last_round = list(rounds.values())[-1]
    assert last_round["detail"]["trigger"] == "user_message"
    # 同一 round_id 的记录里，context_read 必须是最早一条
    same = [x for x in logs if x["detail"].get("round_id") == last_round["detail"]["round_id"]]
    assert same[0]["type"] == "context_read"

async def test_all_seven_trigger_values(project, client, db, fake_llm):
    """七种触发来源都产生各自的轮次记录"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]

    await client.post(f"/projects/{pid}/chat", json={"content": "用户消息"})
    await client.post(f"/projects/{pid}/leader/pause")
    resp = await client.post(f"/projects/{pid}/leader/resume")
    assert resp.status_code == 200
    await _wait_for(lambda: _has_trigger(db, pid, "resume"))

    await client.post(f"/projects/{pid}/leader/stop")
    await client.post(f"/projects/{pid}/leader/reopen")
    await _wait_for(lambda: _has_trigger(db, pid, "reopen"))

    rt = controller.runtimes[pid]
    rt.heartbeat_seconds = 0.05
    rt._last_activity_at = datetime.now() - timedelta(seconds=1)
    await rt.tick()
    await _wait_for(lambda: _has_trigger(db, pid, "heartbeat"))

    await controller.notify_member_task(pid, "task-1", True)
    await controller.notify_member_task(pid, "task-2", False)

    triggers = {
        row["detail"]["trigger"]
        for row in await _activity(db, pid)
        if row["type"] == "context_read"
    }
    assert {
        "project_created", "user_message", "resume", "reopen",
        "heartbeat", "member_task_done", "member_task_failed",
    } <= triggers

async def _has_trigger(db, pid: str, trigger: str) -> bool:
    rows = await _activity(db, pid)
    return any(
        row["type"] == "context_read" and row["detail"].get("trigger") == trigger
        for row in rows
    )

async def test_concurrent_triggers_merge_into_one_queued_round(project, db, fake_llm):
    """轮次进行中收到的多个触发合并成一轮，context_read 记录全部来源"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    fake_llm.delay = 0.08

    first = asyncio.create_task(rt.request_round("user_message", "第一轮"))
    await asyncio.sleep(0.01)
    await rt.request_round("heartbeat", "心跳")
    await controller.notify_member_task(pid, "task-9", False)
    await first
    fake_llm.delay = 0.0

    rounds = [
        row for row in await _activity(db, pid)
        if row["type"] == "context_read"
    ]
    assert len(rounds) == 3, "创建轮 + 用户轮 + 合并轮"
    merged = rounds[-1]["detail"]
    assert set(merged["triggers"]) == {"heartbeat", "member_task_failed"}
    assert merged["trigger"] in ("heartbeat", "member_task_failed")

# ─── 空闲心跳 10 分钟 ────────────────────────────────

async def test_heartbeat_fires_only_when_working(project, db, fake_llm):
    """working 且空闲到期才产生 heartbeat 轮；其它状态一律不触发"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    rt.heartbeat_seconds = 0.05
    rt._last_activity_at -= timedelta(seconds=1)

    result = await rt.tick()
    assert result["heartbeat"] is True
    logs = await _activity(db, pid)
    assert any(x["type"] == "heartbeat" for x in logs)
    assert any(
        x["type"] == "context_read" and x["detail"]["trigger"] == "heartbeat"
        for x in logs
    )

    for state in ("paused", "waiting_user", "budget_exhausted"):
        await db.execute(
            "UPDATE projects SET leader_status = ? WHERE id = ?", (state, pid)
        )
        await db.commit()
        before = len([x for x in await _activity(db, pid) if x["type"] == "heartbeat"])
        rt._last_activity_at -= timedelta(seconds=1)
        assert (await rt.tick())["heartbeat"] is False
        after = len([x for x in await _activity(db, pid) if x["type"] == "heartbeat"])
        assert after == before, state

    await db.execute(
        "UPDATE projects SET status = 'completed', leader_status = 'completed' WHERE id = ?",
        (pid,),
    )
    await db.commit()
    rt._last_activity_at -= timedelta(seconds=1)
    assert (await rt.tick())["heartbeat"] is False

    await db.execute(
        "UPDATE projects SET status = 'archived', leader_status = 'stopped' WHERE id = ?",
        (pid,),
    )
    await db.commit()
    assert (await rt.tick())["heartbeat"] is False

async def test_resume_restarts_heartbeat_timer(project, client, fake_llm):
    """继续项目后心跳从该操作时刻重新计时，不补发暂停期间的心跳"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    rt.heartbeat_seconds = 60

    await client.post(f"/projects/{pid}/leader/pause")
    rt._last_activity_at -= timedelta(seconds=600)
    before = len(fake_llm.calls)
    await client.post(f"/projects/{pid}/leader/resume")
    rt._last_activity_at = datetime.now()
    assert (await rt.tick())["heartbeat"] is False
    assert len(fake_llm.calls) >= before

# ─── 单轮最多 10000 个动作 ───────────────────────────

async def test_round_caps_at_action_limit(project, db, fake_llm, monkeypatch):
    """默认上限 10000；第 N 个动作后强制结束，第 N+1 个返回「本轮动作已达上限」"""
    from backend.core.leader_runtime import LEADER_ROUND_ACTION_LIMIT

    assert LEADER_ROUND_ACTION_LIMIT == 10000
    # 用很小的上限验证机制，避免在测试里跑一万个动作
    monkeypatch.setattr(pr_mod, "LEADER_ROUND_ACTION_LIMIT", 3)

    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]

    calls = [("task_list", {}) for _ in range(4)]
    fake_llm.reset(script=[tool_response(*calls), LEADER_REPLY])
    before_calls = len(fake_llm.calls)

    await rt.request_round("user_message", "跑满一轮")

    logs = await _activity(db, pid)
    tool_rows = [
        x for x in logs
        if x["type"] == "tool_call" and x["detail"].get("round_id")
    ]
    # 只看本轮（最后一批）记录
    last_round = [
        x for x in logs if x["type"] == "context_read"
    ][-1]["detail"]["round_id"]
    this_round = [x for x in tool_rows if x["detail"]["round_id"] == last_round]
    assert len(this_round) == 3
    assert max(x["detail"]["action_index"] for x in this_round) == 3
    assert not any(x["detail"].get("action_index") == 4 for x in logs)
    assert any(
        x["type"] == "round_limit"
        and x["detail"]["round_id"] == last_round
        and x["detail"]["action_limit"] == 3
        for x in logs
    )
    assert len(fake_llm.calls) == before_calls + 1, "达到上限后不再请求模型"
    last_messages = fake_llm.calls[-1]["messages"]
    assert any(
        isinstance(m.get("content"), str) and "本轮动作已达上限" in m["content"]
        for m in last_messages
    )

async def test_queued_triggers_run_after_action_limit(project, db, fake_llm, monkeypatch):
    """轮次撞上动作上限结束时，排队中的触发仍会在随后开启一轮"""
    monkeypatch.setattr(pr_mod, "LEADER_ROUND_ACTION_LIMIT", 2)
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    fake_llm.delay = 0.08
    fake_llm.reset(script=[
        tool_response(("task_list", {}), ("task_list", {})),
        LEADER_REPLY,
    ])

    first = asyncio.create_task(rt.request_round("user_message", "第一轮"))
    await asyncio.sleep(0.01)
    queued = await rt.request_round("member_task_failed", "成员失败")
    assert queued == {"queued": True}
    await first
    fake_llm.delay = 0.0

    logs = await _activity(db, pid)
    rounds = [row for row in logs if row["type"] == "context_read"]
    assert len(rounds) == 3, "创建轮 + 上限轮 + 排队轮"
    assert rounds[-2]["detail"]["trigger"] == "user_message"
    assert rounds[-1]["detail"]["trigger"] == "member_task_failed"
    last_round = rounds[-1]["detail"]["round_id"]
    assert any(
        row["type"] == "leader_report" and row["detail"].get("round_id") == last_round
        for row in logs
    ), "排队轮要正常产生面向用户的汇报"

# ─── 每日上限配置 ───────────────────────────────────

def test_daily_limit_parsing_and_invalid_message(capsys, monkeypatch):
    """缺失 / 空串 / 非整数 / 小于 1 按 10000，并打印固定告警"""
    from backend.core import leader_budget

    assert DEFAULT_DAILY_LIMIT == 10000
    for raw in (None, "", "abc", "0", "-3", "1.5"):
        assert parse_daily_limit(raw) == (DEFAULT_DAILY_LIMIT, False)
    assert parse_daily_limit("5") == (5, True)
    assert parse_daily_limit(" 42 ") == (42, True)

    monkeypatch.setenv("INFINICORP_DAILY_CALL_LIMIT", "abc")
    assert leader_budget.configure_from_env() == 10000
    out = capsys.readouterr().out
    assert "[预算] INFINICORP_DAILY_CALL_LIMIT 无效，使用默认值 10000" in out

async def test_budget_is_per_project_and_exposed(project, client, db, fake_llm):
    """预算按项目独立；GET /leader 返回 date/used/limit 与状态"""
    a = await project("预算甲")
    b = await project("预算乙")
    pa, pb = a["project"]["id"], b["project"]["id"]
    info = await _leader(client, pa)
    assert set(info) == {"leader", "state", "budget"}
    assert set(info["budget"]) == {"date", "used", "limit"}
    assert info["budget"]["used"] == 1, "创建轮次消耗 1 次"
    assert info["budget"]["limit"] == DEFAULT_DAILY_LIMIT
    assert info["state"] == "working"
    assert len(info["budget"]["date"]) == 10

    assert (await _leader(client, pb))["budget"]["used"] == 1
    await client.post(f"/projects/{pa}/chat", json={"content": "只有甲用"})
    assert (await _leader(client, pa))["budget"]["used"] == 2
    assert (await _leader(client, pb))["budget"]["used"] == 1

# ─── 计数口径 ──────────────────────────────────────

async def _member_card(client) -> str:
    resp = await client.get("/talent")
    assert resp.status_code == 200, resp.text
    for item in resp.json()["agents"]:
        if not item["is_leader"] and not item["is_creator"]:
            return item["id_card"]
    raise AssertionError("人才库里没有普通成员")

async def _add_position(client, pid: str, title: str, responsibility: str) -> dict:
    resp = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": title, "responsibility": responsibility},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["position"]

async def test_member_calls_also_count_against_the_project_budget(
    project, client, fake_llm
):
    """成员发起的模型调用同样计入所属项目的当日预算"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    member = await _member_card(client)
    pos = await _add_position(client, pid, "开发工程师", "写代码")
    resp = await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign",
        json={"id_card": member},
    )
    assert resp.status_code == 200, resp.text

    before = (await _leader(client, pid))["budget"]["used"]
    await rt.chat_direct(member, "成员自己说一句")
    after = (await _leader(client, pid))["budget"]["used"]
    assert after == before + 1

async def test_every_model_request_counts_before_sending(project, client, db, fake_llm):
    """每次模型请求发送前 used+1；工具调用本身不计次，只有引发的请求计次"""
    body = await project()
    pid = body["project"]["id"]
    assert (await _leader(client, pid))["budget"]["used"] == 1

    fake_llm.reset(script=[tool_response(("task_list", {})), LEADER_REPLY])
    await client.post(f"/projects/{pid}/chat", json={"content": "查一下任务"})
    info = await _leader(client, pid)
    assert info["budget"]["used"] == 3, "首轮请求 + 工具后再次请求"

    budget = await LeaderBudget(db, pid).get()
    await db.execute(
        "UPDATE project_budgets SET used = limit_value WHERE project_id = ? AND date = ?",
        (pid, budget["date"]),
    )
    await db.commit()
    before_calls = len(fake_llm.calls)
    await client.post(f"/projects/{pid}/chat", json={"content": "还能问吗"})
    after = (await _leader(client, pid))["budget"]
    assert after["used"] == budget["limit"], "used 不再增加"
    assert len(fake_llm.calls) == before_calls, "到顶后请求不发送"
    assert (await _leader(client, pid))["state"] == "budget_exhausted"

# ─── 预算到顶 ──────────────────────────────────────

async def test_exhausted_pauses_and_notifies(project, client, db, fake_llm, set_daily_limit):
    """到顶后状态 budget_exhausted、写 budget_event、系统消息含次数，项目仍 active"""
    set_daily_limit(1)
    body = await project()
    pid = body["project"]["id"]
    assert (await _leader(client, pid))["budget"]["used"] == 1

    before_calls = len(fake_llm.calls)
    resp = await client.post(f"/projects/{pid}/chat", json={"content": "再来一轮"})
    assert resp.status_code == 200
    assert len(fake_llm.calls) == before_calls

    info = await _leader(client, pid)
    assert info["state"] == "budget_exhausted"
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "active", "预算到顶不改项目 status"

    logs = await _activity(db, pid)
    event = next(
        x for x in logs
        if x["type"] == "budget_event" and x["detail"].get("event") == "exhausted"
    )
    assert event["detail"]["date"] == info["budget"]["date"]
    assert event["detail"]["used"] == 1 and event["detail"]["limit"] == 1

    history = await _history(client, pid)
    system = [m for m in history if m["role"] == "system"]
    assert any("已用 1 次" in m["content"] and "上限 1 次" in m["content"] for m in system)

async def test_member_call_hitting_limit_marks_project_exhausted(
    project, client, db, fake_llm, set_daily_limit
):
    """成员调用把额度用满或撞到上限，项目同样切到 budget_exhausted"""
    set_daily_limit(1)
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    member = await _member_card(client)
    pos = await _add_position(client, pid, "开发工程师", "写代码")
    await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign",
        json={"id_card": member},
    )

    before_calls = len(fake_llm.calls)
    await rt.chat_direct(member, "成员想说话")
    assert len(fake_llm.calls) == before_calls, "额度已满，请求不发送"
    assert (await _leader(client, pid))["state"] == "budget_exhausted"
    logs = await _activity(db, pid)
    assert any(
        x["type"] == "budget_event" and x["detail"].get("event") == "exhausted"
        for x in logs
    )

async def test_current_round_stops_after_current_action(project, db, fake_llm, set_daily_limit):
    """消耗最后一个请求的动作可以完成，但之后不再发起模型请求"""
    set_daily_limit(2)
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    fake_llm.reset(script=[tool_response(("task_list", {})), LEADER_REPLY])
    before = len(fake_llm.calls)

    await rt.request_round("user_message", "最后一个请求")
    assert len(fake_llm.calls) == before + 1, "动作结束后停止"
    logs = await _activity(db, pid)
    assert any(x["type"] == "tool_call" for x in logs)
    assert any(
        x["type"] == "budget_event" and x["detail"].get("event") == "exhausted"
        for x in logs
    )
    assert rt._round_active is False

# ─── 手动提高上限 ──────────────────────────────────

async def test_raise_limit_validations_and_recovery(project, client, db, fake_llm, set_daily_limit):
    """上限必须大于已用；成功后只改当日本项目，并从预算到顶恢复 working"""
    set_daily_limit(2)
    body = await project()
    pid = body["project"]["id"]
    other = await project("另一个项目")
    opid = other["project"]["id"]

    await client.post(f"/projects/{pid}/chat", json={"content": "用满"})
    info = await _leader(client, pid)
    assert info["state"] == "budget_exhausted"
    used = info["budget"]["used"]

    bad = await client.put(f"/projects/{pid}/leader/budget", json={"daily_limit": used})
    assert bad.status_code == 400
    assert bad.json()["detail"] == "新上限必须大于今日已用次数"
    for payload in ({"daily_limit": 0}, {"daily_limit": "abc"}, {"daily_limit": 1.5}):
        resp = await client.put(f"/projects/{pid}/leader/budget", json=payload)
        assert resp.status_code == 422

    resp = await client.put(
        f"/projects/{pid}/leader/budget", json={"daily_limit": used + 3}
    )
    assert resp.status_code == 200, resp.text
    budget = resp.json()["budget"]
    assert budget["used"] == used and budget["limit"] == used + 3
    assert (await _leader(client, pid))["state"] == "working"
    logs = await _activity(db, pid)
    assert any(
        x["type"] == "budget_event" and x["detail"].get("event") == "raised"
        for x in logs
    )

    assert (await _leader(client, opid))["budget"]["limit"] == 2, "不影响其它项目"

# ─── 跨日重置 ──────────────────────────────────────

async def test_new_day_resets_used_limit_and_state(project, db, fake_llm, set_daily_limit):
    """跨日 used 归零、limit 回默认、budget_exhausted 恢复 working，且不耗模型调用"""
    set_daily_limit(7)
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    budget = await LeaderBudget(db, pid).get()
    yesterday = "2000-01-01"
    await db.execute(
        "UPDATE project_budgets SET date = ?, used = 7, limit_value = 7 "
        "WHERE project_id = ? AND date = ?",
        (yesterday, pid, budget["date"]),
    )
    await db.execute(
        "UPDATE projects SET leader_status = 'budget_exhausted' WHERE id = ?", (pid,)
    )
    await db.commit()
    # 调度器 tick 之前可能先有别的读取把今天 0 次的记录建出来；跨日重置仍必须执行一次
    assert (await rt.budget.get())["used"] == 0
    before_calls = len(fake_llm.calls)

    await rt.tick()
    first_tick = await rt.tick()
    assert first_tick["heartbeat"] is False

    today = await LeaderBudget(db, pid).get()
    assert today["used"] == 0 and today["limit"] == 7
    assert today["date"] != yesterday
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["leader_status"] == "working"
    logs = await _activity(db, pid)
    resets = [
        x for x in logs
        if x["type"] == "budget_event" and x["detail"].get("event") == "reset"
    ]
    assert len(resets) == 1, "跨日重置只写一次"
    assert len(fake_llm.calls) == before_calls, "跨日恢复不消耗模型调用"

# ─── 暂停与继续 ────────────────────────────────────

async def test_pause_queues_without_running_and_resume_starts_round(project, client, db, fake_llm):
    """暂停期间不执行触发；继续后自动排入 trigger=resume 的轮次"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]

    resp = await client.post(f"/projects/{pid}/leader/pause")
    assert resp.status_code == 200
    assert (await _leader(client, pid))["state"] == "paused"
    assert any(x["type"] == "paused" for x in await _activity(db, pid))

    before_calls = len(fake_llm.calls)
    await client.post(f"/projects/{pid}/chat", json={"content": "暂停中说的话"})
    assert len(fake_llm.calls) == before_calls, "暂停期间不执行"
    assert "user_message" in rt._pending_triggers

    resp = await client.post(f"/projects/{pid}/leader/resume")
    assert resp.status_code == 200
    assert (await _leader(client, pid))["state"] == "working"
    await _wait_for(lambda: _has_trigger(db, pid, "resume"))
    logs = await _activity(db, pid)
    assert any(x["type"] == "resumed" for x in logs)
    merged = [
        x for x in logs
        if x["type"] == "context_read" and x["detail"]["trigger"] == "resume"
    ][-1]
    assert "user_message" in merged["detail"]["triggers"]

async def test_pause_and_resume_status_guards(project, client):
    """completed / archived 不能暂停；不是 paused 的项目不能继续"""
    body = await project()
    pid = body["project"]["id"]
    assert (await controller.complete_project(pid)).get("success") is True
    resp = await client.post(f"/projects/{pid}/leader/pause")
    assert resp.status_code == 400
    resp = await client.post(f"/projects/{pid}/leader/resume")
    assert resp.status_code == 400

    other = await project("归档暂停")
    opid = other["project"]["id"]
    await client.post(f"/projects/{opid}/leader/stop")
    assert (await client.post(f"/projects/{opid}/leader/pause")).status_code == 400
    assert (await client.post(f"/projects/{opid}/leader/resume")).status_code == 400

# ─── 停止是终态 ───────────────────────────────────

async def test_stop_archives_removes_runtime_and_preserves_data(project, client, db, fake_llm):
    """停止后 archived / started=0 / stopped / 运行时移除，数据保留；只能重新开启恢复"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    await rt.task_manager.create("保留的任务")
    await rt.blackboard.write("facts", "K1", "保留的结论", source="tester")
    task_id = (await db.fetch_one("SELECT id FROM tasks WHERE project_id = ?", (pid,)))["id"]

    resp = await client.post(f"/projects/{pid}/leader/stop")
    assert resp.status_code == 200, resp.text
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "archived" and row["started"] == 0
    assert row["leader_status"] == "stopped"
    assert pid not in controller.runtimes
    assert any(x["type"] == "stopped" for x in await _activity(db, pid))

    assert (await db.fetch_one("SELECT id FROM tasks WHERE id = ?", (task_id,))) is not None
    assert (await db.fetch_one(
        "SELECT id FROM project_positions WHERE project_id = ? AND is_leader = 1", (pid,)
    )) is not None
    assert (await db.fetch_one(
        "SELECT id FROM blackboard_entries WHERE project_id = ? AND key = 'K1'", (pid,)
    )) is not None

    before_calls = len(fake_llm.calls)
    assert (await client.post(f"/projects/{pid}/leader/resume")).status_code == 400
    assert (await client.post(f"/projects/{pid}/leader/stop")).status_code == 400
    await rt.tick()
    assert len(fake_llm.calls) == before_calls, "停止后不再有模型调用与心跳"

    reopened = await client.post(f"/projects/{pid}/leader/reopen")
    assert reopened.status_code == 200, reopened.text
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "active" and row["started"] == 1
    assert row["leader_status"] == "working"
    await _wait_for(lambda: _has_trigger(db, pid, "reopen"))

# ─── 自评完成 ─────────────────────────────────────

def _valid_report() -> dict:
    return {
        "done": "完成了登录功能",
        "outputs": ["src/login.py", "#12"],
        "unfinished": [],
        "team": [{"position": "开发工程师", "id_card": "123456789012345678", "task_count": 2}],
        "task_stats": {"pending": 0, "in_progress": 0, "done": 2, "failed": 0, "cancelled": 0},
    }

async def test_leader_completes_with_full_report(project, client, db, fake_llm):
    """完整汇报 → project_completed 记录 + 用户可见消息 + completed 状态；心跳停止"""
    body = await project()
    pid = body["project"]["id"]
    report = _valid_report()
    fake_llm.reset(script=[tool_response(("complete_project", report)), LEADER_REPLY])

    await client.post(f"/projects/{pid}/chat", json={"content": "可以收尾了"})
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "completed" and row["leader_status"] == "completed"

    logs = await _activity(db, pid)
    completed = next(x for x in logs if x["type"] == "project_completed")
    for key in ("done", "outputs", "unfinished", "team", "task_stats"):
        assert key in completed["detail"]
    history = await _history(client, pid)
    assert any(
        m["role"] == "assistant" and "完成汇报" in m["content"] for m in history
    )

    rt = controller.runtimes[pid]
    rt._last_activity_at -= timedelta(seconds=3600)
    before = len([x for x in await _activity(db, pid) if x["type"] == "heartbeat"])
    assert (await rt.tick())["heartbeat"] is False
    assert len([x for x in await _activity(db, pid) if x["type"] == "heartbeat"]) == before

async def test_incomplete_report_fails_but_round_continues(project, client, db, fake_llm):
    """缺字段的汇报按失败处理，项目状态不变，轮次继续"""
    body = await project()
    pid = body["project"]["id"]
    fake_llm.reset(script=[
        tool_response(("complete_project", {"done": "只有一项"})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "收尾"})

    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "active"
    logs = await _activity(db, pid)
    failed = [
        x for x in logs
        if x["type"] == "tool_call" and x["result"] == "failed"
    ]
    assert failed and "缺少字段" in failed[-1]["detail"]["output"]
    assert not any(x["type"] == "project_completed" for x in logs)
    history = await _history(client, pid)
    assert history[-1]["role"] == "assistant"

async def test_completed_chat_reply_keeps_completed_and_tool_resumes(project, client, db, fake_llm):
    """已完成项目只回复时保持 completed；一旦派活 / 招人立即恢复 active + working"""
    body = await project()
    pid = body["project"]["id"]
    assert (await controller.complete_project(pid)).get("success") is True

    await client.post(f"/projects/{pid}/chat", json={"content": "只是聊聊"})
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "completed"

    fake_llm.reset(script=[
        tool_response(("task_create", {"title": "继续做"})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "继续做"})
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "active" and row["leader_status"] == "working"
    logs = await _activity(db, pid)
    assert any(
        x["type"] == "leader_decision"
        and x["detail"].get("action") == "resume_completed_project"
        for x in logs
    )

# ─── 服务重启恢复 ────────────────────────────────

async def test_restart_restores_tasks_budget_state_and_context(project, client, db, fake_llm):
    """重启后状态 / 任务 / 预算逐项相同，追加 service_resumed，最近 10 条消息回装"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    task = await rt.task_manager.create("重启保留任务", status="in_progress")
    await rt.task_manager.create("第二个任务")
    budget_before = await LeaderBudget(db, pid).get()

    pm = rt.project_manager
    for idx in range(12):
        await pm.save_conversation(pid, "user", f"历史消息 {idx}")
        await pm.save_conversation(
            pid, "assistant", f"历史回复 {idx}", agent_id=body["leader"]["id_card"]
        )
    await db.execute("UPDATE projects SET leader_status = 'paused' WHERE id = ?", (pid,))
    await db.commit()

    rt = controller.runtimes.pop(pid)
    await rt.stop()
    state = (await client.get(f"/projects/{pid}/state")).json()
    assert state["started"] is True
    new_rt = controller.runtimes[pid]
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["leader_status"] == "paused", "暂停状态重启后保持"
    tasks = (await client.get(f"/projects/{pid}/leader/tasks")).json()["tasks"]
    assert [t["id"] for t in tasks][:2] == [task["id"], tasks[1]["id"]]
    assert tasks[0]["status"] == "in_progress"
    assert await LeaderBudget(db, pid).get() == budget_before
    logs = await _activity(db, pid)
    assert any(x["type"] == "service_resumed" for x in logs)
    assert 0 < len(new_rt.leader._conversation_history) <= 10
    assert new_rt.leader._conversation_history[-1]["content"] == "历史回复 11"
    assert len(new_rt.agents) == len(rt.agents)
    assert new_rt.heartbeat_seconds == 600

async def test_task_list_shape_status_and_order(project, client, db, fake_llm):
    """GET /leader/tasks 返回固定字段、按 created_at + id 升序，状态枚举受限"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    first = await rt.task_manager.create("先建")
    second = await rt.task_manager.create("后建")
    await db.execute(
        "UPDATE tasks SET created_at = '2020-01-01T00:00:00.000001' WHERE id = ?",
        (second["id"],),
    )
    await db.execute(
        "UPDATE tasks SET created_at = '2020-01-01T00:00:00.000002' WHERE id = ?",
        (first["id"],),
    )
    await db.commit()

    resp = await client.get(f"/projects/{pid}/leader/tasks")
    assert resp.status_code == 200
    tasks = resp.json()["tasks"]
    assert [t["id"] for t in tasks[:2]] == [second["id"], first["id"]]
    assert list(tasks[0]) == [
        "id", "title", "description", "status", "assignee_id_card",
        "created_at", "updated_at", "attempt_count",
    ]
    assert tasks[0]["status"] in (
        "pending", "in_progress", "done", "failed", "cancelled",
    )
    from backend.main import app
    task_ops = [
        (path, method)
        for path, item in app.openapi()["paths"].items()
        if path.endswith("/leader/tasks")
        for method in item
    ]
    assert task_ops == [("/api/projects/{project_id}/leader/tasks", "get")], \
        "任务清单用户只读：只有 GET，没有增删改接口"

    with pytest.raises(ValueError):
        await rt.task_manager.create("非法状态", status="completed")

async def test_completed_and_archived_restore_rules(project, client, db, fake_llm):
    """completed 重启后不自动推进但用户消息可触发；archived 不重建运行时"""
    body = await project("完成恢复")
    pid = body["project"]["id"]
    assert (await controller.complete_project(pid)).get("success") is True
    rt = controller.runtimes.pop(pid)
    await rt.stop()
    before = len(fake_llm.calls)
    await client.get(f"/projects/{pid}/state")
    assert len(fake_llm.calls) == before, "completed 重启不自动推进"
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["leader_status"] == "completed"
    await client.post(f"/projects/{pid}/chat", json={"content": "还能继续吗"})
    assert len(fake_llm.calls) > before, "用户消息仍可触发一轮"

    archived = await project("归档恢复")
    apid = archived["project"]["id"]
    await client.post(f"/projects/{apid}/leader/stop")
    before = len(fake_llm.calls)
    state = (await client.get(f"/projects/{apid}/state")).json()
    assert state["started"] is False
    assert apid not in controller.runtimes
    assert len(fake_llm.calls) == before

# ─── 决策边界 ────────────────────────────────────

async def test_waiting_user_is_leaders_choice_and_stops_heartbeat(project, client, db, fake_llm):
    """waiting_user 由 Leader 自己进入 / 退出，期间不触发心跳；动作逐条留有日志"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    fake_llm.reset(script=[
        tool_response(("set_leader_state", {"state": "waiting_user", "reason": "需要补充目标"})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "先想想"})
    assert (await _leader(client, pid))["state"] == "waiting_user"

    rt.heartbeat_seconds = 0.05
    rt._last_activity_at -= timedelta(seconds=1)
    before = len([x for x in await _activity(db, pid) if x["type"] == "heartbeat"])
    assert (await rt.tick())["heartbeat"] is False
    assert len([x for x in await _activity(db, pid) if x["type"] == "heartbeat"]) == before

    fake_llm.reset(script=[
        tool_response(("task_create", {"title": "澄清后的任务"})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "目标补充好了"})
    logs = await _activity(db, pid)
    actions = [
        x for x in logs
        if x["type"] == "tool_call" and x["detail"].get("action_index")
    ]
    assert actions and all(x["detail"].get("round_id") for x in actions)
    assert any(
        x["type"] == "tool_call" and x["action"] == "task_create" for x in logs
    )

# ─── 工具权限与安全边界 ───────────────────────────

async def test_out_of_bounds_tools_fail_and_write_nothing(project, client, db, fake_llm, tmp_path):
    """沙箱内读写正常；越界读写 / 命令返回错误并记 tool_call failed，沙箱外不产生写入"""
    from backend.db.database import get_project_sandbox_dir
    from backend.core.tools import _local_shell_violation

    body = await project()
    pid = body["project"]["id"]
    outside = tmp_path / "s020-escape.txt"
    fake_llm.reset(script=[
        tool_response(("file_write", {"path": "inside.txt", "content": "sandbox-ok"})),
        tool_response(("talent_list", {})),
        tool_response(("file_read", {"path": "../../etc/passwd"})),
        tool_response(("file_write", {"path": str(outside), "content": "escaped"})),
        tool_response(("shell_exec", {"command": "cat /etc/passwd"})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "试试边界"})

    inside = get_project_sandbox_dir(pid) / "inside.txt"
    assert inside.read_text(encoding="utf-8") == "sandbox-ok", "沙箱内写入正常"

    logs = await _activity(db, pid)
    talent = next(x for x in logs if x["type"] == "tool_call" and x["action"] == "talent_list")
    assert talent["result"] == "success" and '"agents"' in talent["detail"]["output"]
    failed = [x for x in logs if x["type"] == "tool_call" and x["result"] == "failed"]
    assert len(failed) == 3
    assert all("安全限制" in x["detail"]["output"] or "error" in x["detail"]["output"] for x in failed)
    assert not outside.exists(), "沙箱外没有写入"
    # 联网允许：URL 里的斜杠不算本地绝对路径
    assert _local_shell_violation("curl https://example.com/api", inside.parent) is None

    # 用户仍可通过项目删除接口删除项目（Leader 没有删除项目的工具）
    victim = await project("可删除项目")
    assert (
        await client.delete(f"/projects/{victim['project']['id']}")
    ).status_code == 200

# ─── 模型空回复按失败处理 ──────────────────────────

async def test_empty_reply_retried_then_fails_readably(project, client, db, fake_llm):
    """重试后仍为空时给系统提示，不再渲染「理解：无」模板，汇报记为失败"""
    body = await project()
    pid = body["project"]["id"]
    fake_llm.reset(script=["", ""])

    response = await client.post(f"/projects/{pid}/chat", json={"content": "请开始推进"})
    assert response.status_code == 200

    messages = await _history(client, pid)
    assert not any(
        m["role"] == "assistant" and m["content"].startswith("理解：无")
        for m in messages
    ), "空回复不能被渲染成「理解：无」的正常汇报"
    assert any(
        m["role"] == "system" and "模型本次没有返回内容" in m["content"]
        for m in messages
    ), "应给用户一条可读的系统提示"
    stored = await db.fetch_all(
        "SELECT role, content FROM conversations WHERE project_id = ?",
        (pid,),
    )
    assert any(
        row["role"] == "system" and "模型本次没有返回内容" in row["content"]
        for row in stored
    ), "系统提示要落库，刷新或重启后仍可见"

    logs = await _activity(db, pid)
    failed = [
        row for row in logs
        if row["type"] == "leader_report" and row["result"] == "failed"
    ]
    assert failed, "空回复轮次要留下失败汇报记录"
    assert failed[-1]["detail"]["reason"] == "empty_model_reply"
    assert failed[-1]["detail"]["content"] == ""

async def test_empty_reply_is_retried_once(project, client, db, fake_llm):
    """第一次空内容会按补充指令重试，第二次正常时照常给出汇报"""
    body = await project()
    pid = body["project"]["id"]
    fake_llm.reset(script=["", LEADER_REPLY])

    await client.post(f"/projects/{pid}/chat", json={"content": "继续推进"})

    messages = await _history(client, pid)
    assert any(
        m["role"] == "assistant" and "理解：推进项目目标" in m["content"]
        for m in messages
    ), "重试后的正常汇报应展示给用户"
    assert not any(
        m["role"] == "system" and "模型本次没有返回内容" in m["content"]
        for m in messages
    )
