"""项目 Leader 自动创建与项目自动启动

测试环境固定假 LLM（monkeypatch `backend.core.project_runtime.LLMClient`），
Leader 的模型回复由本文件的 _FakeHub 脚本提供，不连接真实模型。
"""

import json
import re
import uuid
from pathlib import Path

import pytest

import backend.core.project_runtime as pr_mod
from backend.core.controller import controller
from backend.core.project_runtime import ProjectRuntime
from backend.db.database import PROJECTS_DIR
from starlette.websockets import WebSocketDisconnect

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]

LEADER_REPLY = """理解：用户希望推进项目目标。
下一步：先确认目标，再安排任务。
已安排：无
需要你决定：无

```leader-meta
{"understanding": "用户希望推进项目目标。", "next_steps": ["先确认目标", "再安排任务"], "assignments": [], "decisions_needed": []}
```"""

class _FakeHub:
    """替换 `project_runtime.LLMClient` 的工厂；所有实例共享同一份脚本与调用日志"""

    def __init__(self):
        self.script: list[str] = []
        self.calls: list[dict] = []
        self.default = LEADER_REPLY

    def reset(self, script=None, default=None):
        self.script = list(script or [])
        if default is not None:
            self.default = default

    def __call__(self, model=None):
        return _FakeClient(self)

    async def reply(self):
        return self.script.pop(0) if self.script else self.default

class _FakeClient:
    def __init__(self, hub: _FakeHub):
        self.hub = hub
        self.model = "fake"

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"messages": messages})
        return await self.hub.reply()

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"messages": messages})
        yield await self.hub.reply()

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"messages": messages, "tools": tools})
        return await self.hub.reply()

@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = _FakeHub()
    monkeypatch.setattr(pr_mod, "LLMClient", hub)
    # 本文件要用脚本回复验证解析与落库，不受全局离线开关影响
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)
    return hub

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

async def _history(client, pid: str) -> list[dict]:
    resp = await client.get(f"/projects/{pid}/chat/history")
    assert resp.status_code == 200, resp.text
    return resp.json()["messages"]

async def _activity(db, pid: str) -> list[dict]:
    rows = await db.fetch_all(
        "SELECT * FROM activity_log WHERE project_id = ? ORDER BY id ASC", (pid,)
    )
    for row in rows:
        row["detail"] = json.loads(row["detail"] or "{}")
    return rows

async def _member_card(client) -> str:
    """从默认可招聘列表里取一个非 Leader 的普通成员"""
    resp = await client.get("/talent")
    assert resp.status_code == 200, resp.text
    for item in resp.json()["agents"]:
        if not item["is_leader"]:
            return item["id_card"]
    raise AssertionError("人才库里没有普通成员")

async def _add_position(client, pid: str, title: str, responsibility: str) -> dict:
    resp = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": title, "responsibility": responsibility},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["position"]

# ─── 创建项目即生成 Leader 并自动启动 ─────────────────

@pytest.mark.smoke
async def test_create_returns_project_and_leader_and_autostarts(project, client):
    """POST /projects 返回 project + leader；status=active、started=1；
 GET state 已启动且 agents 含 Leader；不再产生 draft"""
    body = await project()
    p, leader = body["project"], body["leader"]
    assert p["status"] == "active" and p["started"] == 1
    assert {"id_card", "name", "is_leader"} <= set(leader)
    assert leader["is_leader"] is True
    assert re.fullmatch(r"\d{18}", leader["id_card"])

    state = (await client.get(f"/projects/{p['id']}/state")).json()
    assert state["started"] is True
    assert state["mode"] in ("sandbox", "local")
    assert leader["id_card"] in [a["id_card"] for a in state["agents"]]

    projects = (await client.get("/projects?status=all")).json()["projects"]
    assert [x["status"] for x in projects if x["id"] == p["id"]] == ["active"], \
        "经 POST /projects 创建的项目不再是 draft"

async def test_failure_leaves_no_project_row_or_directory(client, monkeypatch):
    """启动环节失败 → 500；不留下项目行与项目目录（创建是原子的）"""
    before_names = {p.name for p in PROJECTS_DIR.iterdir()} if PROJECTS_DIR.exists() else set()
    before_ids = {p["id"] for p in (await client.get("/projects?status=all")).json()["projects"]}

    async def boom(self, assigned):
        raise RuntimeError("启动失败")

    monkeypatch.setattr(ProjectRuntime, "start", boom)
    resp = await client.post("/projects", json={"name": "原子失败项目", "description": ""})
    assert resp.status_code == 500

    after_ids = {p["id"] for p in (await client.get("/projects?status=all")).json()["projects"]}
    assert after_ids == before_ids
    after_names = {p.name for p in PROJECTS_DIR.iterdir()} if PROJECTS_DIR.exists() else set()
    assert after_names == before_names

# ─── Leader 进入全局人才库并带标识 ─────────────────────

async def test_leader_in_talent_with_flags_and_unique_per_project(project, client, db):
    """两个项目各有独立 Leader；人才库列表与详情都带三类标识；重启不改身份证号"""
    a = await project("项目甲")
    b = await project("项目乙")
    la, lb = a["leader"], b["leader"]
    assert la["id_card"] != lb["id_card"]

    listed = (await client.get("/talent")).json()["agents"]
    by_card = {x["id_card"]: x for x in listed}
    for leader in (la, lb):
        item = by_card[leader["id_card"]]
        assert item["is_leader"] is True
        assert item["is_creator"] is False
        assert item["is_creator_generated"] is False
        detail = (await client.get(f"/talent/{leader['id_card']}")).json()
        assert detail["is_leader"] is True
        assert detail["is_creator"] is False
        assert detail["is_creator_generated"] is False

    pid = a["project"]["id"]
    controller.runtimes.pop(pid, None)
    state = (await client.get(f"/projects/{pid}/state")).json()
    assert la["id_card"] in [x["id_card"] for x in state["agents"]]
    rows = await db.fetch_all(
        "SELECT * FROM project_positions WHERE project_id = ? AND is_leader = 1", (pid,)
    )
    assert len(rows) == 1 and rows[0]["assigned_agent_card"] == la["id_card"]
    project_row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert project_row["leader_id_card"] == la["id_card"]

# ─── 每个项目一个内置 Leader 岗位 ─────────────────────

async def test_single_builtin_leader_position_is_immutable(project, client):
    """恰一个内置岗位「项目 Leader」；删除 / 改派 / 改名都 400 且不变"""
    body = await project()
    pid, leader = body["project"]["id"], body["leader"]

    positions = (await client.get(f"/projects/{pid}/team/positions")).json()["positions"]
    assert len(positions) == 1
    pos = positions[0]
    assert pos["title"] == "项目 Leader"
    assert pos["responsibility"].strip()
    assert pos["assigned_agent_card"] == leader["id_card"]

    member = await _member_card(client)
    cases = [
        client.delete(f"/projects/{pid}/team/positions/{pos['id']}"),
        client.post(
            f"/projects/{pid}/team/positions/{pos['id']}/assign",
            json={"id_card": member},
        ),
        client.put(
            f"/projects/{pid}/team/positions/{pos['id']}", json={"title": "改名"}
        ),
    ]
    for resp in cases:
        resp = await resp
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == "Leader 岗位不能变更"

    unchanged = (await client.get(f"/projects/{pid}/team/positions")).json()["positions"]
    assert len(unchanged) == 1
    assert unchanged[0]["title"] == "项目 Leader"
    assert unchanged[0]["assigned_agent_card"] == leader["id_card"]

# ─── 用户消息只发给 Leader ────────────────────────────

async def test_rest_chat_only_returns_leader_messages(project, client):
    """/chat 只产生 Leader 消息；非 Leader 单聊 400 且不产生成员回复"""
    body = await project()
    pid, leader = body["project"]["id"], body["leader"]
    member = await _member_card(client)
    pos = await _add_position(client, pid, "开发工程师", "写代码")
    assert (await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign",
        json={"id_card": member},
    )).status_code == 200

    resp = await client.post(f"/projects/{pid}/chat", json={"content": "开始干活"})
    assert resp.status_code == 200
    assert list(resp.json()["results"]) == [leader["id_card"]]

    history = await _history(client, pid)
    assistant_cards = {m["agent_id"] for m in history if m["role"] == "assistant"}
    assert assistant_cards == {leader["id_card"]}

    before = len(history)
    direct = await client.post(
        f"/projects/{pid}/agents/{member}/chat", json={"content": "私下说"}
    )
    assert direct.status_code == 400
    assert direct.json()["detail"] == "只能与项目 Leader 对话"
    assert len(await _history(client, pid)) == before

    ok = await client.post(
        f"/projects/{pid}/agents/{leader['id_card']}/chat", json={"content": "你好"}
    )
    assert ok.status_code == 200
    assert ok.json()["result"]

class _FakeWS:
    def __init__(self, incoming: list[dict]):
        self.incoming = [json.dumps(x) for x in incoming]
        self.sent: list[dict] = []

    async def accept(self):
        return None

    async def send_json(self, message):
        self.sent.append(message)

    async def receive_text(self):
        if self.incoming:
            return self.incoming.pop(0)
        raise WebSocketDisconnect()

async def test_websocket_direct_chat_to_member_is_ignored(project, client, fake_llm):
    """WS 上行 direct_chat 指向普通成员时不触发模型调用，也不产生成员回复帧"""
    body = await project()
    pid = body["project"]["id"]
    member = await _member_card(client)
    pos = await _add_position(client, pid, "开发工程师", "写代码")
    await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign", json={"id_card": member}
    )

    calls_before = len(fake_llm.calls)
    from backend.api import routes as routes_mod

    ws = _FakeWS([
        {"type": "direct_chat", "id_card": member, "content": "只对成员说"},
        {"type": "chat", "content": "对 Leader 说"},
    ])
    await routes_mod.websocket_endpoint(ws, pid)

    assert len(fake_llm.calls) == calls_before + 1
    chat_frames = [
        m for m in ws.sent
        if m["type"] == "chat" and m["data"]["role"] == "assistant"
    ]
    assert chat_frames
    assert {m["data"]["agent_id"] for m in chat_frames} == {body["leader"]["id_card"]}
    assert all(m["data"]["role"] != "assistant" or m["data"]["agent_id"] == body["leader"]["id_card"]
               for m in ws.sent if m["type"] == "chat")

# ─── 手动启动步骤移除 ─────────────────────────────────

async def test_start_is_idempotent_and_unknown_is_404(project, client, db):
    """active+started 项目再调 /start 幂等 200，不改变团队；未知项目 404"""
    body = await project()
    pid, leader = body["project"]["id"], body["leader"]
    before = (await client.get(f"/projects/{pid}/team/positions")).json()["positions"]

    resp = await client.post(f"/projects/{pid}/start")
    assert resp.status_code == 200
    after = (await client.get(f"/projects/{pid}/team/positions")).json()["positions"]
    assert after == before
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "active" and row["started"] == 1
    assert row["leader_id_card"] == leader["id_card"]

    missing = await client.post("/projects/没有这个项目/start")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "项目不存在"

# ─── 手工组队入口移除 ─────────────────────────────────

# ─── 项目状态集合与列表筛选 ───────────────────────────

async def test_status_set_and_list_filters(project, client):
    """状态集合 active/completed/archived；working 只含 active；未知筛选返回空"""
    active = await project("运行中")
    completed = await project("已完成")
    archived = await project("已归档")

    cid = completed["project"]["id"]
    assert (await controller.complete_project(cid)).get("success") is True
    aid = archived["project"]["id"]
    assert (await client.post(f"/projects/{aid}/archive")).status_code == 200

    async def rows(status: str) -> list[dict]:
        return (await client.get(f"/projects?status={status}")).json()["projects"]

    working = await rows("working")
    working_ids = {x["id"] for x in working}
    assert active["project"]["id"] in working_ids
    assert cid not in working_ids and aid not in working_ids
    assert all(x["status"] == "active" for x in working)

    mine = {active["project"]["id"], cid, aid}
    completed_rows = await rows("completed")
    assert {x["id"] for x in completed_rows if x["id"] in mine} == {cid}
    assert all(x["status"] == "completed" for x in completed_rows)
    archived_rows = await rows("archived")
    assert {x["id"] for x in archived_rows if x["id"] in mine} == {aid}
    assert all(x["status"] == "archived" for x in archived_rows)
    all_ids = {x["id"] for x in await rows("all")}
    assert mine <= all_ids
    assert await rows("不存在的状态") == []
    for row in await rows("all"):
        if row["id"] in mine:
            assert row["status"] in ("active", "completed", "archived")

# ─── 完成态对话与归档重新开启 ─────────────────────────

async def test_completed_project_chat_and_resume(project, client, db):
    """completed 项目仍可对话；Leader 可自行恢复为 active；
 completed 项目调用 reopen 返回 400 逐字文案"""
    body = await project()
    pid = body["project"]["id"]
    assert (await controller.complete_project(pid)).get("success") is True

    resp = await client.post(f"/projects/{pid}/chat", json={"content": "还能做吗"})
    assert resp.status_code == 200
    history = await _history(client, pid)
    assert history[-1]["role"] == "assistant"

    reopen = await client.post(f"/projects/{pid}/leader/reopen")
    assert reopen.status_code == 400
    assert reopen.json()["detail"] == "已完成项目不需要重新开启，请直接与 Leader 对话"

    assert (await controller.resume_completed_project(pid)).get("success") is True
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "active" and row["leader_status"] == "working"
    logs = await _activity(db, pid)
    assert any(
        x["type"] == "leader_decision"
        and x["detail"].get("action") == "resume_completed_project"
        for x in logs
    )

async def test_archived_project_reopen_preserves_everything(project, client, db):
    """只有 archived 可 reopen；成功后 active + working，Leader / 岗位 / 黑板保留，
 活动日志追加 project_reopened 并立即触发一轮推进；其它状态 400"""
    body = await project()
    pid, leader = body["project"]["id"], body["leader"]
    member = await _member_card(client)
    pos = await _add_position(client, pid, "开发工程师", "写代码")
    await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign", json={"id_card": member}
    )
    rt = controller.runtimes[pid]
    entry_id = (await rt.blackboard.write(
        "facts", "F1", "重新开启前的结论", source=member
    ))["entry_id"]

    assert (await client.post(f"/projects/{pid}/archive")).status_code == 200
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "archived" and row["started"] == 0

    resp = await client.post(f"/projects/{pid}/leader/reopen")
    assert resp.status_code == 200, resp.text
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert row["status"] == "active" and row["leader_status"] == "working"
    assert row["started"] == 1 and row["leader_id_card"] == leader["id_card"]

    positions = (await client.get(f"/projects/{pid}/team/positions")).json()["positions"]
    assert any(p["id"] == pos["id"] and p["assigned_agent_card"] == member for p in positions)
    leader_pos = [p for p in positions if p["is_leader"]]
    assert len(leader_pos) == 1 and leader_pos[0]["assigned_agent_card"] == leader["id_card"]
    entries = (await client.get(f"/projects/{pid}/blackboard")).json()["blackboard"]
    assert any(e["id"] == entry_id for e in entries["facts"]["entries"])

    logs = await _activity(db, pid)
    assert any(x["type"] == "project_reopened" for x in logs)
    assert any(
        x["type"] == "leader_decision" and x["detail"].get("trigger") == "reopen"
        for x in logs
    )

    other = await project("仍在运行")
    again = await client.post(f"/projects/{other['project']['id']}/leader/reopen")
    assert again.status_code == 400
    assert again.json()["detail"] == "项目当前不能重新开启"

# ─── Leader 可被其他项目招为普通成员 ─────────────────

async def test_leader_stays_available_and_can_join_other_project(project, client):
    """Leader 在默认列表里 is available；可被另一项目按普通成员招聘；
 普通成员被绑定后从默认列表消失；解绑只影响对方项目"""
    a = await project("项目甲")
    b = await project("项目乙")
    pid_a, leader_a = a["project"]["id"], a["leader"]
    pid_b = b["project"]["id"]

    listed = {x["id_card"]: x for x in (await client.get("/talent")).json()["agents"]}
    assert leader_a["id_card"] in listed
    detail = (await client.get(f"/talent/{leader_a['id_card']}")).json()
    assert detail["employment_status"] == "available"

    pos_b = await _add_position(client, pid_b, "开发工程师", "写代码")
    hired = await client.post(
        f"/projects/{pid_b}/team/positions/{pos_b['id']}/assign",
        json={"id_card": leader_a["id_card"]},
    )
    assert hired.status_code == 200
    # Leader 在对方项目里只能占一个岗位
    second = await _add_position(client, pid_b, "测试工程师", "做测试")
    dup = await client.post(
        f"/projects/{pid_b}/team/positions/{second['id']}/assign",
        json={"id_card": leader_a["id_card"]},
    )
    assert dup.status_code == 400
    assert dup.json()["detail"] == "该智能体已在本项目其他岗位任职"

    # 原项目的 Leader 身份与对话不受影响
    state_a = (await client.get(f"/projects/{pid_a}/state")).json()
    assert leader_a["id_card"] in [x["id_card"] for x in state_a["agents"]]
    chat = await client.post(f"/projects/{pid_a}/chat", json={"content": "原项目还在吗"})
    assert list(chat.json()["results"]) == [leader_a["id_card"]]

    # 普通成员被绑定后不出现在默认列表，按 id 查为 in_project
    member = await _member_card(client)
    pos_a = await _add_position(client, pid_a, "产品经理", "做需求")
    await client.post(
        f"/projects/{pid_a}/team/positions/{pos_a['id']}/assign",
        json={"id_card": member},
    )
    listed_after = {x["id_card"] for x in (await client.get("/talent")).json()["agents"]}
    assert member not in listed_after
    member_detail = (await client.get(f"/talent/{member}")).json()
    assert member_detail["employment_status"] == "in_project"

    # 对方项目解绑只解除对方绑定
    fired = await client.post(
        f"/projects/{pid_b}/team/positions/{pos_b['id']}/assign", json={"id_card": None}
    )
    assert fired.status_code == 200
    row = await client.get(f"/projects/{pid_a}")
    assert row.json()["project"]["leader_id_card"] == leader_a["id_card"]

# ─── 创建后立即可对话 ───────────────────────────────

@pytest.mark.smoke
async def test_chat_immediately_after_create(project, client, db):
    """创建成功后立即 /chat 能拿到 Leader 回复；历史含用户消息与回复；
 活动日志同时有 user_message 与创建轮次记录"""
    body = await project()
    pid = body["project"]["id"]
    resp = await client.post(f"/projects/{pid}/chat", json={"content": "第一个需求"})
    assert resp.status_code == 200

    history = await _history(client, pid)
    assert any(m["role"] == "user" and m["content"] == "第一个需求" for m in history)
    assert any(m["role"] == "assistant" and m["agent_id"] == body["leader"]["id_card"]
               for m in history)

    logs = await _activity(db, pid)
    assert any(x["type"] == "user_message" for x in logs)
    assert any(
        x["type"] == "leader_decision" and x["detail"].get("trigger") == "project_created"
        for x in logs
    )

# ─── Leader 结构化回复 ──────────────────────────────

async def test_leader_reply_has_meta_and_survives_restart(project, client, db):
    """Leader 回复带 understanding/next_steps/assignments/decisions_needed；
 可见文本能读出四项；服务重启（重建运行时）后历史仍返回 meta"""
    body = await project()
    pid, leader = body["project"]["id"], body["leader"]
    resp = await client.post(f"/projects/{pid}/chat", json={"content": "汇报一下"})
    assert resp.status_code == 200

    history = await _history(client, pid)
    replies = [
        m for m in history
        if m["role"] == "assistant" and m["agent_id"] == leader["id_card"]
    ]
    assert replies
    meta = replies[-1]["meta"]
    assert set(meta) >= {"understanding", "next_steps", "assignments", "decisions_needed"}
    assert isinstance(meta["assignments"], list)
    assert isinstance(meta["decisions_needed"], list)
    for needle in ("理解：", "下一步：", "已安排：", "需要你决定："):
        assert needle in replies[-1]["content"]

    # 模拟服务重启：丢掉内存运行时，重新读取历史
    rt = controller.runtimes.pop(pid)
    await rt.stop()
    state = (await client.get(f"/projects/{pid}/state")).json()
    assert state["started"] is True
    restored = await _history(client, pid)
    restored_replies = [
        m for m in restored
        if m["role"] == "assistant" and m["agent_id"] == leader["id_card"]
    ]
    assert restored_replies[-1]["meta"] == meta