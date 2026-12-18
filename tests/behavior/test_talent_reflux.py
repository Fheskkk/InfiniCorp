"""人才库回流：用户主动复制当时的提示词、技能与记忆

回流接口走进程内 HTTP；原智能体继续执行任务用脚本化假 LLM 验证。
"""

import asyncio
import json
import uuid
from pathlib import Path

import pytest

import backend.core.project_runtime as pr_mod
from backend.core.controller import controller
from backend.core.leader_runtime import LEADER_TOOL_NAMES

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]

LEADER_REPLY = """理解：推进项目目标。
下一步：继续执行任务。
已安排：无
需要你决定：无

```leader-meta
{"understanding": "推进项目目标。", "next_steps": ["继续执行任务"], "assignments": [], "decisions_needed": []}
```"""

MEMBER_REPLY = "原成员继续产出的内容"

class _FakeHub:
    def __init__(self):
        self.calls: list[dict] = []
        self.gate: asyncio.Event | None = None

    def __call__(self, model=None):
        return _FakeClient(self)

    async def reply(self, tools=None):
        is_leader = any(
            t.get("function", {}).get("name") == "complete_project"
            for t in (tools or [])
        )
        if is_leader:
            return LEADER_REPLY
        if self.gate is not None:
            await self.gate.wait()
        return MEMBER_REPLY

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
async def agents(client, db):
    ids: list[str] = []

    async def _make(**payload) -> dict:
        body = {"system_prompt": "你是测试成员。", **payload}
        resp = await client.post("/talent", json=body)
        assert resp.status_code == 200, resp.text
        profile = resp.json()
        ids.append(profile["id_card"])
        return profile

    yield _make

    for id_card in ids:
        resp = await client.delete(f"/talent/{id_card}")
        if resp.status_code != 200:
            await db.execute("DELETE FROM agents WHERE id_card = ?", (id_card,))
            await db.execute("DELETE FROM skills WHERE agent_id = ?", (id_card,))
            await db.execute("DELETE FROM memories WHERE agent_id = ?", (id_card,))
            await db.commit()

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

async def _insert_skill(db, agent_id: str, project_id, name: str) -> None:
    await db.execute(
        "INSERT INTO skills (id, agent_id, project_id, name, description, content, category) "
        "VALUES (?, ?, ?, ?, '', '内容', 'coding')",
        (uuid.uuid4().hex, agent_id, project_id, name),
    )
    await db.commit()

async def _insert_memory(db, agent_id: str, project_id, content: str) -> None:
    await db.execute(
        "INSERT INTO memories (id, agent_id, project_id, category, content, importance) "
        "VALUES (?, ?, ?, 'fact', ?, 0.5)",
        (uuid.uuid4().hex, agent_id, project_id, content),
    )
    await db.commit()

async def _activity(db, pid: str) -> list[dict]:
    rows = await db.fetch_all(
        "SELECT * FROM activity_log WHERE project_id = ? ORDER BY id ASC", (pid,)
    )
    for row in rows:
        row["detail"] = json.loads(row["detail"] or "{}")
    return rows

async def _wait_for(predicate, timeout: float = 5.0):
    import inspect

    deadline = time_monotonic() + timeout
    while time_monotonic() < deadline:
        value = predicate()
        if inspect.isawaitable(value):
            value = await value
        if value:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")

def time_monotonic() -> float:
    import time
    return time.monotonic()

async def _reflux(client, pid: str, id_card: str):
    return await client.post(f"/projects/{pid}/agents/{id_card}/reflux")

async def _member(db, id_card: str) -> dict:
    return await db.fetch_one("SELECT * FROM agents WHERE id_card = ?", (id_card,))

# ─── 项目内智能体默认不回流 ─────────────────────────

async def test_fire_stop_and_complete_do_not_auto_reflux(
    client, project, agents, db
):
    """解雇、停止归档、任务完成都不会自动创建回流副本；原记录始终在人才库"""
    body = await project()
    pid = body["project"]["id"]
    member = await agents(name="默认不回流")
    pos = await _add_position(client, pid, "默认岗位", "默认职责")
    await _assign(client, pid, pos["id"], member["id_card"])
    before = (await client.get("/talent")).json()["agents"]
    before_ids = {a["id_card"] for a in before}

    await client.post(f"/projects/{pid}/team/positions/{pos['id']}/fire")
    await client.post(f"/projects/{pid}/leader/stop")
    after = (await client.get("/talent")).json()["agents"]
    new_ids = {a["id_card"] for a in after} - before_ids
    assert new_ids == {member["id_card"]}, "只有被解雇成员回到列表，没有回流副本"
    logs = await _activity(db, pid)
    assert not [x for x in logs if x["type"] == "reflux"]
    assert await _member(db, member["id_card"]) is not None

    # 被解雇成员回到默认可招聘列表，只带基线档案
    assert member["id_card"] in {a["id_card"] for a in after}

# ─── 回流只能由用户发起 ─────────────────────────────

async def test_leader_has_no_reflux_tool_and_cannot_create_copies(
    client, project, agents, db
):
    """Leader 没有回流工具；尝试调用被拒且不产生复制；唯一入口是用户 POST"""
    body = await project()
    pid = body["project"]["id"]
    member = await agents(name="Leader不能回流")
    pos = await _add_position(client, pid, "普通岗位", "普通职责")
    await _assign(client, pid, pos["id"], member["id_card"])
    rt = controller.runtimes[pid]
    before = len((await client.get("/talent")).json()["agents"])

    assert "reflux" not in LEADER_TOOL_NAMES
    output, _ = await rt.leader.handle_leader_tool("reflux", {"id_card": member["id_card"]})
    assert "未知 Leader 工具" in output
    assert len((await client.get("/talent")).json()["agents"]) == before
    assert not [x for x in await _activity(db, pid) if x["type"] == "reflux"]

    from backend.main import app
    ops = app.openapi()["paths"]["/api/projects/{project_id}/agents/{id_card}/reflux"]
    assert set(ops) == {"post"}, "回流只有一个用户入口"

# ─── 回流对象与错误返回 ─────────────────────────────

async def test_reflux_error_cases(client, project, agents, db):
    """项目不存在 404、对象不存在/不属于本项目 404、项目 Leader 400；均不复制"""
    missing_project = await _reflux(client, "从未存在的项目", "0" * 18)
    assert missing_project.status_code == 404
    assert missing_project.json()["detail"] == "项目不存在"

    body = await project()
    pid = body["project"]["id"]
    missing_agent = await _reflux(client, pid, "0" * 18)
    assert missing_agent.status_code == 404
    assert missing_agent.json()["detail"] == "智能体不存在"

    leader = await _reflux(client, pid, body["leader"]["id_card"])
    assert leader.status_code == 400
    assert leader.json()["detail"] == "Leader 已在人才库中"

    outsider = await agents(name="不属于本项目")
    resp = await _reflux(client, pid, outsider["id_card"])
    assert resp.status_code == 404
    assert resp.json()["detail"] == "智能体不存在"

    before = len((await client.get("/talent")).json()["agents"])
    assert before == len((await client.get("/talent")).json()["agents"])
    assert not [
        x for x in await _activity(db, pid)
        if x["type"] == "reflux" and x["result"] == "success"
    ]

# ─── 回流复制当时的提示词、技能与记忆 ────────────────

async def test_snapshot_copies_prompt_cards_and_project_growth(
    client, project, agents, db
):
    """system_prompt 原样、档案沿用、基线 + 本项目成长复制为新智能体的全局基线"""
    body = await project()
    pid = body["project"]["id"]
    member = await agents(
        name="快照成员",
        avatar="🐧",
        system_prompt="这是快照成员的原始身份提示词。",
        abilities=["旧能力"],
        card_front={"title": "快照岗", "summary": "快照简介", "tags": ["快照"]},
        card_back={"notes": "快照备注", "requires_tools": ["file_read"]},
    )
    pos = await _add_position(client, pid, "快照岗位", "快照职责")
    await _assign(client, pid, pos["id"], member["id_card"])
    await _insert_skill(db, member["id_card"], None, "基线技能")
    await _insert_memory(db, member["id_card"], None, "基线记忆")
    await _insert_skill(db, member["id_card"], pid, "项目技能")
    await _insert_memory(db, member["id_card"], pid, "项目记忆")

    resp = await _reflux(client, pid, member["id_card"])
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["source"] == member["id_card"]
    new_id = payload["created"]["id_card"]
    assert len(new_id) == 18 and new_id != member["id_card"]

    original = await _member(db, member["id_card"])
    created = await _member(db, new_id)
    assert created["name"] == original["name"]
    assert created["avatar"] == original["avatar"]
    assert created["system_prompt"] == original["system_prompt"]
    assert created["card_front"] == original["card_front"]
    assert created["card_back"] == original["card_back"]
    assert created["resume"] == original["resume"]
    assert created["is_leader"] == 0 and created["is_creator"] == 0
    assert created["is_creator_generated"] == 0

    skills = await db.fetch_all(
        "SELECT name, project_id FROM skills WHERE agent_id = ?", (new_id,)
    )
    assert {r["name"] for r in skills} == {"基线技能", "项目技能"}
    assert {r["project_id"] for r in skills} == {None}, "复制来的知识都作为新智能体基线"
    mems = await db.fetch_all(
        "SELECT content, project_id FROM memories WHERE agent_id = ?", (new_id,)
    )
    assert {r["content"] for r in mems} == {"基线记忆", "项目记忆"}
    assert {r["project_id"] for r in mems} == {None}

    # 时点快照：之后改原智能体不影响新智能体
    await client.put(
        f"/talent/{member['id_card']}",
        json={"system_prompt": "原智能体后来改过的提示词"},
    )
    await _insert_skill(db, member["id_card"], pid, "回流后才有的技能")
    assert (await _member(db, new_id))["system_prompt"] == "这是快照成员的原始身份提示词。"
    new_skills = await db.fetch_all(
        "SELECT name FROM skills WHERE agent_id = ?", (new_id,)
    )
    assert "回流后才有的技能" not in {r["name"] for r in new_skills}

    # 改新智能体也不影响原智能体
    await client.put(f"/talent/{new_id}", json={"system_prompt": "新智能体自己改的"})
    assert (await _member(db, member["id_card"]))["system_prompt"] == "原智能体后来改过的提示词"

# ─── 原智能体保持原样并继续执行任务 ──────────────────

async def test_original_keeps_binding_and_running_task_after_reflux(
    client, project, agents, db, fake_llm
):
    """回流后原智能体仍在岗、成员计数与并行任务数不变，正在执行的任务不中断"""
    body = await project()
    pid = body["project"]["id"]
    member = await agents(name="在岗成员")
    pos = await _add_position(client, pid, "在岗岗位", "在岗职责")
    await _assign(client, pid, pos["id"], member["id_card"])
    rt = controller.runtimes[pid]

    from backend.core.position_manager import PositionManager
    from backend.core.project_manager import get_project_manager
    pm = await get_project_manager()
    manager = PositionManager(pm.db)
    count_before = await manager.member_count(pid)

    fake_llm.gate = asyncio.Event()
    await rt.dispatch_task("回流期间的任务", "不要中断", member["id_card"])
    await _wait_for(lambda: rt._active_tasks.get(member["id_card"], 0) == 1)
    await _wait_for(lambda: len(fake_llm.calls) >= 2)

    resp = await _reflux(client, pid, member["id_card"])
    assert resp.status_code == 200, resp.text
    new_id = resp.json()["created"]["id_card"]

    slot = next(p for p in (await client.get(f"/projects/{pid}/team/positions")).json()["positions"]
                if p["id"] == pos["id"])
    assert slot["assigned_agent_card"] == member["id_card"], "回流不解除岗位绑定"
    assert await manager.member_count(pid) == count_before
    assert rt._active_tasks.get(member["id_card"]) == 1, "并行任务计数不变"
    assert member["id_card"] in rt.agents
    assert new_id not in rt.agents, "新智能体不自动加入项目"

    fake_llm.gate.set()
    await _wait_for(lambda: not rt._attempt_tasks and rt._active_tasks.get(member["id_card"], 0) == 0)
    tasks = (await client.get(f"/projects/{pid}/leader/tasks")).json()["tasks"]
    assert tasks[0]["status"] == "done"

    detail = (await client.get(f"/talent/{member['id_card']}")).json()
    assert detail["employment_status"] == "in_project", "原智能体仍在职"
    assert member["id_card"] not in {
        a["id_card"] for a in (await client.get("/talent")).json()["agents"]
    }, "在职原智能体继续不在默认可招聘列表"

# ─── 同一个智能体可以多次回流 ───────────────────────

async def test_multiple_reflux_creates_independent_snapshots(
    client, project, agents, db
):
    """同一智能体多次回流生成互不相同的新智能体，各自对应发起时刻"""
    body = await project()
    pid = body["project"]["id"]
    member = await agents(name="多次回流")
    pos = await _add_position(client, pid, "多次岗位", "多次职责")
    await _assign(client, pid, pos["id"], member["id_card"])
    await _insert_skill(db, member["id_card"], pid, "第一次技能")

    first = (await _reflux(client, pid, member["id_card"])).json()["created"]
    await _insert_skill(db, member["id_card"], pid, "第二次技能")
    second = (await _reflux(client, pid, member["id_card"])).json()["created"]
    assert first["id_card"] != second["id_card"]

    first_skills = {
        r["name"] for r in await db.fetch_all(
            "SELECT name FROM skills WHERE agent_id = ?", (first["id_card"],)
        )
    }
    second_skills = {
        r["name"] for r in await db.fetch_all(
            "SELECT name FROM skills WHERE agent_id = ?", (second["id_card"],)
        )
    }
    assert first_skills == {"第一次技能"}
    assert second_skills == {"第一次技能", "第二次技能"}
    assert await _member(db, member["id_card"]) is not None
    original_skills = {
        r["name"] for r in await db.fetch_all(
            "SELECT name FROM skills WHERE agent_id = ?", (member["id_card"],)
        )
    }
    assert original_skills == {"第一次技能", "第二次技能"}

# ─── 新智能体进入全局人才库并可被正常招聘 ────────────

async def test_new_agent_is_normal_and_can_be_hired(client, project, agents):
    """新智能体是普通成员（三个标识全 false），出现在人才库、可被招聘"""
    body = await project()
    pid = body["project"]["id"]
    member = await agents(name="可复制成员")
    pos = await _add_position(client, pid, "复制岗位", "复制职责")
    await _assign(client, pid, pos["id"], member["id_card"])
    new_id = (await _reflux(client, pid, member["id_card"])).json()["created"]["id_card"]

    listed = {a["id_card"]: a for a in (await client.get("/talent")).json()["agents"]}
    assert new_id in listed
    assert listed[new_id]["is_leader"] is False
    assert listed[new_id]["is_creator"] is False
    assert listed[new_id]["is_creator_generated"] is False

    body_b = await project("招回流体的项目")
    pid_b = body_b["project"]["id"]
    pos_b = await _add_position(client, pid_b, "新岗位", "新职责")
    await _assign(client, pid_b, pos_b["id"], new_id)
    assert (await client.get(f"/talent/{new_id}")).json()["employment_status"] == "in_project"

    # 回流体自己也可以再次被用户回流
    again = await _reflux(client, pid_b, new_id)
    assert again.status_code == 200
    assert again.json()["created"]["id_card"] != new_id

# ─── 回流响应与活动日志 ─────────────────────────────

async def test_response_and_activity_log_are_persistent(
    client, project, agents, db
):
    """响应含 source / created；日志 reflux success、actor=user、detail 三个 id；重启后可查"""
    body = await project()
    pid = body["project"]["id"]
    member = await agents(name="日志回流")
    pos = await _add_position(client, pid, "日志岗位", "日志职责")
    await _assign(client, pid, pos["id"], member["id_card"])

    payload = (await _reflux(client, pid, member["id_card"])).json()
    assert set(payload) == {"source", "created"}
    assert payload["source"] == member["id_card"]
    assert set(payload["created"]) == {"id_card", "name"}
    assert payload["created"]["name"] == member["name"]
    assert not any("status" in key for key in payload), "响应不出现原智能体状态变化字段"

    logs = await _activity(db, pid)
    record = next(x for x in logs if x["type"] == "reflux" and x["result"] == "success")
    assert record["actor"] == "user"
    assert record["agent_id"] == member["id_card"]
    assert record["position_id"] == pos["id"]
    assert record["detail"]["source_id_card"] == member["id_card"]
    assert record["detail"]["created_id_card"] == payload["created"]["id_card"]
    assert record["detail"]["position_id"] == pos["id"]

    rt = controller.runtimes.pop(pid)
    await rt.stop()
    await client.get(f"/projects/{pid}/state")
    after = await client.get(f"/projects/{pid}/activity", params={"type": "reflux"})
    assert after.status_code == 200
    assert after.json()["items"][0]["id"] == record["id"]

# ─── Leader 无权代替用户决定回流对象 ─────────────────

# ─── 回流界面入口与提示文案 ────────────────────────

