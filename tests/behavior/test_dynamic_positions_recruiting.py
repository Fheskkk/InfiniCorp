"""Leader 动态岗位、招聘、解雇与替换

服务端 400 语义走 `/api/projects/{pid}/team/...` 接口验证；Leader 自主动作走脚本化假 LLM
（monkeypatch `backend.core.project_runtime.LLMClient`）驱动工具调用来验证。
"""

import json
import uuid
from pathlib import Path

import pytest

import backend.core.project_runtime as pr_mod
from backend.core.agent_templates import LEADER_TEMPLATE
from backend.core.controller import controller
from backend.core.leader_runtime import LeaderRuntime
from backend.core.runtime_agent import RuntimeAgent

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
    def __init__(self):
        self.script: list = []
        self.calls: list[dict] = []
        self.default = LEADER_REPLY

    def reset(self, script=None):
        self.script = list(script or [])

    def __call__(self, model=None):
        return _FakeClient(self)

    async def reply(self):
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
    original = dict(leader_budget._config)
    leader_budget.configure_from_env()
    yield hub
    leader_budget._config.clear()
    leader_budget._config.update(original)

@pytest.fixture
async def project(client):
    """走 HTTP 创建项目；收尾删除项目（重复删除的 404 忽略）"""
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
async def talent(client, db):
    """在共享人才库造成员；清理时先走接口，接口拒绝（如创造者保护）则直接删库"""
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
            await db.execute(
                "DELETE FROM skills WHERE agent_id = ? AND project_id IS NULL", (id_card,)
            )
            await db.execute(
                "DELETE FROM memories WHERE agent_id = ? AND project_id IS NULL", (id_card,)
            )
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

async def _activity(db, pid: str) -> list[dict]:
    rows = await db.fetch_all(
        "SELECT * FROM activity_log WHERE project_id = ? ORDER BY id ASC", (pid,)
    )
    for row in rows:
        row["detail"] = json.loads(row["detail"] or "{}")
    return rows

async def _positions(client, pid: str) -> list[dict]:
    resp = await client.get(f"/projects/{pid}/team/positions")
    assert resp.status_code == 200, resp.text
    return resp.json()["positions"]

async def _position(client, pid: str, title: str) -> dict:
    return next(p for p in await _positions(client, pid) if p["title"] == title)

async def _create_position(client, pid: str, title: str, responsibility: str) -> dict:
    resp = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": title, "responsibility": responsibility},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["position"]

async def _assign(client, pid: str, position_id: str, id_card: str) -> None:
    resp = await client.post(
        f"/projects/{pid}/team/positions/{position_id}/assign",
        json={"id_card": id_card},
    )
    assert resp.status_code == 200, resp.text

async def _state(client, pid: str) -> dict:
    resp = await client.get(f"/projects/{pid}/state")
    assert resp.status_code == 200, resp.text
    return resp.json()

async def _history(client, pid: str) -> list[dict]:
    resp = await client.get(f"/projects/{pid}/chat/history")
    assert resp.status_code == 200, resp.text
    return resp.json()["messages"]

def _leader(rt) -> LeaderRuntime:
    leader = rt.leader
    assert isinstance(leader, LeaderRuntime)
    return leader

# ─── 创建岗位必须同时声明名称与职责 ────────────────────

async def test_create_position_requires_title_and_responsibility(
    client, project, db
):
    """名称 / 职责任一为空返回 400，不新增岗位并记录 rejected；成功岗位带原样职责"""
    body = await project()
    pid = body["project"]["id"]
    before = await _positions(client, pid)

    for payload in (
        {"title": "", "responsibility": "写代码"},
        {"title": "   ", "responsibility": "写代码"},
        {"title": "开发工程师", "responsibility": ""},
        {"title": "开发工程师", "responsibility": "   "},
        {"title": "开发工程师"},
        {"responsibility": "写代码"},
    ):
        resp = await client.post(f"/projects/{pid}/team/positions", json=payload)
        assert resp.status_code == 400, (payload, resp.text)
        assert resp.json()["detail"] == "岗位名称和职责不能为空"

    assert await _positions(client, pid) == before, "拒绝不新增岗位行"
    rejected = [
        x for x in await _activity(db, pid)
        if x["type"] == "position_created" and x["result"] == "rejected"
    ]
    assert len(rejected) == 6
    assert all(x["detail"]["reason"] == "missing_responsibility" for x in rejected)

    created = await _create_position(client, pid, "开发工程师", "负责写代码")
    assert created["responsibility"] == "负责写代码"
    listed = await _position(client, pid, "开发工程师")
    assert listed["responsibility"] == "负责写代码"
    success = next(
        x for x in await _activity(db, pid)
        if x["type"] == "position_created" and x["result"] == "success"
    )
    assert success["position_id"] == created["id"]
    assert success["detail"]["responsibility"] == "负责写代码"

# ─── 同名或同职责的岗位由系统拒绝 ─────────────────────

async def test_duplicate_title_and_responsibility_are_rejected(
    client, project, db
):
    """同名 / 同职责分别返回固定文案，不新增岗位，日志 reason 可区分；提示词保持职责边界中立"""
    body = await project()
    pid = body["project"]["id"]
    await _create_position(client, pid, "开发工程师", "负责写代码")

    dup_title = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": " 开发工程师 ", "responsibility": "负责别的"},
    )
    assert dup_title.status_code == 400
    assert dup_title.json()["detail"] == "已存在同名岗位：开发工程师"

    dup_resp = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "后端工程师", "responsibility": " 负责写代码 "},
    )
    assert dup_resp.status_code == 400
    assert dup_resp.json()["detail"] == "已存在相同职责的岗位：负责写代码"

    titles = [p["title"] for p in await _positions(client, pid)]
    assert titles == ["项目 Leader", "开发工程师"]

    logs = await _activity(db, pid)
    reasons = [
        x["detail"]["reason"] for x in logs
        if x["type"] == "position_created" and x["result"] == "rejected"
    ]
    assert reasons == ["duplicate_title", "duplicate_responsibility"]
    assert "职责边界" in LEADER_TEMPLATE
    assert "按执行者与技能认领" not in LEADER_TEMPLATE

# ─── 一个岗位一个智能体、一个智能体一个岗位 ────────────

async def test_one_position_one_agent_and_one_agent_one_position(
    client, project, talent, db
):
    """已占岗位拒绝、同项目第二岗位拒绝、同岗位重复分配幂等；在职成员不再出现在默认列表"""
    body = await project()
    pid = body["project"]["id"]
    member = await talent()
    p1 = await _create_position(client, pid, "开发工程师", "负责写代码")
    p2 = await _create_position(client, pid, "测试工程师", "负责测试")

    await _assign(client, pid, p1["id"], member["id_card"])

    other = await talent()
    occupied = await client.post(
        f"/projects/{pid}/team/positions/{p1['id']}/assign",
        json={"id_card": other["id_card"]},
    )
    assert occupied.status_code == 400
    assert occupied.json()["detail"] == "岗位已有成员"

    second = await client.post(
        f"/projects/{pid}/team/positions/{p2['id']}/assign",
        json={"id_card": member["id_card"]},
    )
    assert second.status_code == 400
    assert second.json()["detail"] == "该智能体已在本项目其他岗位任职"

    again = await client.post(
        f"/projects/{pid}/team/positions/{p1['id']}/assign",
        json={"id_card": member["id_card"]},
    )
    assert again.status_code == 200, "同岗位重复分配同一智能体是幂等成功"
    success_logs = [
        x for x in await _activity(db, pid)
        if x["type"] == "member_hired" and x["result"] == "success"
    ]
    assert len(success_logs) == 1, "幂等不产生第二条绑定 / 第二条成功日志"
    assert (await _position(client, pid, "开发工程师"))["assigned_agent_card"] \
        == member["id_card"]
    assert (await _position(client, pid, "测试工程师"))["assigned_agent_card"] is None

    listed = (await client.get("/talent")).json()["agents"]
    assert member["id_card"] not in {a["id_card"] for a in listed}
    detail = (await client.get(f"/talent/{member['id_card']}")).json()
    assert detail["employment_status"] == "in_project"

async def test_ordinary_member_cannot_be_hired_by_another_project(
    client, project, talent
):
    """普通成员被任一项目绑定期间不能被其他项目招聘；解绑后回到默认列表"""
    body_a = await project("甲项目")
    body_b = await project("乙项目")
    pid_a, pid_b = body_a["project"]["id"], body_b["project"]["id"]
    member = await talent()

    pos_a = await _create_position(client, pid_a, "开发工程师", "负责写代码")
    await _assign(client, pid_a, pos_a["id"], member["id_card"])

    pos_b = await _create_position(client, pid_b, "开发工程师", "负责写代码")
    resp = await client.post(
        f"/projects/{pid_b}/team/positions/{pos_b['id']}/assign",
        json={"id_card": member["id_card"]},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]  # 未规定文案，只要求拒绝
    assert (await _position(client, pid_b, "开发工程师"))["assigned_agent_card"] is None
    assert member["id_card"] not in {
        a["id_card"] for a in (await client.get("/talent")).json()["agents"]
    }

    # 解除绑定后重新可招聘
    fired = await client.post(f"/projects/{pid_a}/team/positions/{pos_a['id']}/fire")
    assert fired.status_code == 200
    assert member["id_card"] in {
        a["id_card"] for a in (await client.get("/talent")).json()["agents"]
    }
    assert (await client.get(f"/talent/{member['id_card']}")).json()[
        "employment_status"
    ] == "available"
    assert (await client.post(
        f"/projects/{pid_b}/team/positions/{pos_b['id']}/assign",
        json={"id_card": member["id_card"]},
    )).status_code == 200

# ─── 项目成员上限 10 名（不含 Leader）─────────────────

async def test_member_limit_blocks_eleventh_hire_and_notifies(
    client, project, talent, db, fake_llm
):
    """10 名成员后第 11 次招聘 400，不绑定，日志 reason=member_limit，并给用户说明"""
    body = await project()
    pid = body["project"]["id"]
    rt = controller.runtimes[pid]
    assert rt.task_manager is not None

    positions = []
    for idx in range(10):
        positions.append(
            await _create_position(client, pid, f"岗位{idx}", f"职责{idx}")
        )
        member = await talent(name=f"成员{idx}")
        await _assign(client, pid, positions[-1]["id"], member["id_card"])

    from backend.core.position_manager import PositionManager
    from backend.core.project_manager import get_project_manager
    pm = await get_project_manager()
    assert await PositionManager(pm.db).member_count(pid) == 10

    p11 = await _create_position(client, pid, "第十一个岗位", "第十一份职责")
    m11 = await talent(name="第十一人")
    resp = await client.post(
        f"/projects/{pid}/team/positions/{p11['id']}/assign",
        json={"id_card": m11["id_card"]},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "项目成员已达上限 10 个（不含 Leader）"
    assert (await _position(client, pid, "第十一个岗位"))["assigned_agent_card"] is None

    logs = await _activity(db, pid)
    rejected = [
        x for x in logs if x["type"] == "member_hired" and x["result"] == "rejected"
        and x["detail"].get("reason") == "member_limit"
    ]
    assert len(rejected) == 1
    assert rejected[0]["detail"]["member_count"] == 10
    assert rejected[0]["detail"]["limit"] == 10

    # Leader 自己尝试招聘时，系统向用户发一条含当前成员数与上限的说明
    fake_llm.reset(script=[
        tool_response(("member_hire", {"position_id": p11["id"], "id_card": m11["id_card"]})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "再招一个"})
    history = await _history(client, pid)
    notices = [
        m for m in history
        if m["role"] == "system" and "10" in m["content"] and "成员" in m["content"]
    ]
    assert notices, [m["content"] for m in history]

    # 解雇一人后名额释放
    fired = await client.post(
        f"/projects/{pid}/team/positions/{positions[0]['id']}/fire"
    )
    assert fired.status_code == 200
    assert await PositionManager(pm.db).member_count(pid) == 9
    assert (await client.post(
        f"/projects/{pid}/team/positions/{p11['id']}/assign",
        json={"id_card": m11["id_card"]},
    )).status_code == 200
    assert await PositionManager(pm.db).member_count(pid) == 10

# ─── 只从全局人才库招聘 ──────────────────────────────

async def test_hire_only_from_talent_and_creator_is_not_hireable(
    client, project, talent, db
):
    """不存在 / 创造者拒绝；候选人档案可读；默认列表排除在职普通成员但含 Leader 与创造者"""
    body = await project()
    pid = body["project"]["id"]
    pos = await _create_position(client, pid, "开发工程师", "负责写代码")

    missing = await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign",
        json={"id_card": "0" * 18},
    )
    assert missing.status_code == 400
    assert missing.json()["detail"] == "人才库中不存在该智能体"

    candidate = await talent(
        name="候选甲",
        card_front={"title": "开发工程师", "summary": "会写代码", "tags": ["Python"]},
        card_back={"notes": "可靠", "requires_tools": ["file_read"]},
        abilities=["Python"],
    )
    detail = (await client.get(f"/talent/{candidate['id_card']}")).json()
    for key in ("name", "avatar", "card_front", "card_back", "resume"):
        assert key in detail
    assert detail["card_front"]["tags"] == ["Python"]
    assert detail["employment_status"] == "available"
    listed = {a["id_card"] for a in (await client.get("/talent")).json()["agents"]}
    assert candidate["id_card"] in listed
    assert body["leader"]["id_card"] in listed, "项目 Leader 始终出现在默认可招聘列表"

    creator = await talent(name="临时创造者")
    await db.execute(
        "UPDATE agents SET is_creator = 1 WHERE id_card = ?", (creator["id_card"],)
    )
    await db.commit()
    rejected = await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign",
        json={"id_card": creator["id_card"]},
    )
    assert rejected.status_code == 400
    assert rejected.json()["detail"] == "创造者不能被招聘为普通成员"
    assert (await _position(client, pid, "开发工程师"))["assigned_agent_card"] is None
    assert (await client.get(f"/talent/{creator['id_card']}")).json()[
        "employment_status"
    ] == "available"

    await _assign(client, pid, pos["id"], candidate["id_card"])
    fetched = (await client.get(f"/talent/{candidate['id_card']}")).json()
    assert fetched["employment_status"] == "in_project"
    assert candidate["id_card"] not in {
        a["id_card"] for a in (await client.get("/talent")).json()["agents"]
    }

# ─── 新成员立即参与后续任务 ───────────────────────────

async def test_new_member_joins_immediately_and_can_take_tasks(
    client, project, talent, db, fake_llm
):
    """招聘后下一次 /state 即含新成员，Leader 同轮即可派任务，成功日志 actor=leader"""
    body = await project()
    pid = body["project"]["id"]
    pos = await _create_position(client, pid, "开发工程师", "负责写代码")
    member = await talent(name="新成员")
    rt = controller.runtimes[pid]
    before = len((await _state(client, pid))["agents"])

    fake_llm.reset(script=[
        tool_response(("member_hire", {"position_id": pos["id"], "id_card": member["id_card"]})),
        tool_response(("task_dispatch", {
            "title": "写登录模块",
            "assignee_id_card": member["id_card"],
        })),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "招人并派活"})

    state = await _state(client, pid)
    assert len(state["agents"]) == before + 1
    assert member["id_card"] in {a["id_card"] for a in state["agents"]}
    assert member["id_card"] in rt.agents

    tasks = (await client.get(f"/projects/{pid}/leader/tasks")).json()["tasks"]
    assert tasks[-1]["assignee_id_card"] == member["id_card"]
    assert tasks[-1]["attempt_count"] == 1, "派给新成员的任务立即执行"

    logs = await _activity(db, pid)
    hired = next(
        x for x in logs
        if x["type"] == "member_hired" and x["result"] == "success"
        and x["agent_id"] == member["id_card"]
    )
    assert hired["actor"] == "leader"
    assert hired["position_id"] == pos["id"]

# ─── 解雇只解除绑定，成员重新可招聘 ──────────────────

async def test_fire_keeps_project_growth_and_rehire_restores_it(
    client, project, talent, db, fake_llm
):
    """解雇后岗位空缺、运行时移除、技能留在本项目；重新招回同一项目恢复成长"""
    body = await project()
    pid = body["project"]["id"]
    pos = await _create_position(client, pid, "开发工程师", "负责写代码")
    member = await talent(name="老成员")
    await _assign(client, pid, pos["id"], member["id_card"])
    rt = controller.runtimes[pid]
    assert member["id_card"] in rt.agents

    await db.execute(
        "INSERT INTO skills (id, agent_id, project_id, name, description, content, category) "
        "VALUES (?, ?, ?, ?, '', '内容', 'coding')",
        (uuid.uuid4().hex, member["id_card"], pid, "项目内技能"),
    )
    await db.commit()

    fake_llm.reset(script=[
        tool_response(("member_fire", {"position_id": pos["id"]})),
        tool_response(("task_create", {
            "title": "不能再派给他",
            "assignee_id_card": member["id_card"],
        })),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "解雇他"})

    slot = await _position(client, pid, "开发工程师")
    assert slot["assigned_agent_card"] is None
    assert member["id_card"] not in rt.agents, "被解雇成员不再接受本项目任务"
    tasks = (await client.get(f"/projects/{pid}/leader/tasks")).json()["tasks"]
    assert all(t["title"] != "不能再派给他" for t in tasks), "非在职成员不能接新任务"

    logs = await _activity(db, pid)
    fired = next(
        x for x in logs
        if x["type"] == "member_fired" and x["agent_id"] == member["id_card"]
    )
    assert fired["actor"] == "leader"
    assert fired["position_id"] == pos["id"]
    assert member["id_card"] in {
        a["id_card"] for a in (await client.get("/talent")).json()["agents"]
    }
    assert (await client.get(f"/talent/{member['id_card']}")).json()[
        "employment_status"
    ] == "available"

    growth = await db.fetch_all(
        "SELECT name FROM skills WHERE agent_id = ? AND project_id = ?",
        (member["id_card"], pid),
    )
    assert [r["name"] for r in growth] == ["项目内技能"], "解雇不删除本项目内成长"

    await _assign(client, pid, pos["id"], member["id_card"])
    assert member["id_card"] in rt.agents, "重新招回后恢复运行时成员"
    again = await db.fetch_all(
        "SELECT name FROM skills WHERE agent_id = ? AND project_id = ?",
        (member["id_card"], pid),
    )
    assert [r["name"] for r in again] == ["项目内技能"]
    assert (await client.get(f"/talent/{member['id_card']}")).json()[
        "employment_status"
    ] == "in_project"

# ─── 替换是一次改派动作 ─────────────────────────────

async def test_replace_swaps_old_and_new_member_in_one_action(
    client, project, talent, db
):
    """一次替换解除旧成员并绑定新成员，日志含 position/from/to；约束同招聘"""
    body = await project()
    pid = body["project"]["id"]
    pos = await _create_position(client, pid, "开发工程师", "负责写代码")
    other_pos = await _create_position(client, pid, "测试工程师", "负责测试")
    old = await talent(name="旧成员")
    new = await talent(name="新成员")
    held = await talent(name="别处任职")
    await _assign(client, pid, pos["id"], old["id_card"])
    await _assign(client, pid, other_pos["id"], held["id_card"])

    resp = await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/replace",
        json={"id_card": new["id_card"]},
    )
    assert resp.status_code == 200, resp.text
    slot = await _position(client, pid, "开发工程师")
    assert slot["assigned_agent_card"] == new["id_card"]

    log = next(
        x for x in await _activity(db, pid)
        if x["type"] == "member_replaced"
    )
    assert log["detail"]["position_id"] == pos["id"]
    assert log["detail"]["from_agent_id"] == old["id_card"]
    assert log["detail"]["to_agent_id"] == new["id_card"]
    rt = controller.runtimes[pid]
    assert old["id_card"] not in rt.agents and new["id_card"] in rt.agents

    in_other = await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/replace",
        json={"id_card": held["id_card"]},
    )
    assert in_other.status_code == 400
    assert in_other.json()["detail"] == "该智能体已在本项目其他岗位任职"
    assert (await _position(client, pid, "开发工程师"))["assigned_agent_card"] \
        == new["id_card"]

    missing = await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/replace",
        json={"id_card": "0" * 18},
    )
    assert missing.status_code == 400
    assert missing.json()["detail"] == "人才库中不存在该智能体"

    # 先解雇再招聘等价，但留下两条独立日志
    await client.post(f"/projects/{pid}/team/positions/{pos['id']}/fire")
    await _assign(client, pid, pos["id"], old["id_card"])
    types = [x["type"] for x in await _activity(db, pid)]
    assert types.count("member_fired") >= 1 and types.count("member_hired") >= 2

# ─── Leader 在其它项目里是普通成员 ───────────────────

async def test_project_leader_can_be_hired_as_ordinary_member(
    client, project, db
):
    """项目 Leader 可被其他项目招聘并计上限，以普通成员身份执行；原项目不受影响"""
    body_a = await project("甲项目")
    body_b = await project("乙项目")
    pid_a, pid_b = body_a["project"]["id"], body_b["project"]["id"]
    leader_a = body_a["leader"]["id_card"]
    pos_b = await _create_position(client, pid_b, "开发工程师", "负责写代码")

    resp = await client.post(
        f"/projects/{pid_b}/team/positions/{pos_b['id']}/assign",
        json={"id_card": leader_a},
    )
    assert resp.status_code == 200, resp.text
    from backend.core.position_manager import PositionManager
    from backend.core.project_manager import get_project_manager
    pm = await get_project_manager()
    assert await PositionManager(pm.db).member_count(pid_b) == 1

    rt_a = controller.runtimes[pid_a]
    rt_b = controller.runtimes[pid_b]
    assert leader_a in rt_a.agents and isinstance(rt_a.agents[leader_a], LeaderRuntime)
    assert leader_a in rt_b.agents and isinstance(rt_b.agents[leader_a], RuntimeAgent)
    assert not isinstance(rt_b.agents[leader_a], LeaderRuntime)

    leader_pos = next(
        p for p in await _positions(client, pid_a) if p["is_leader"]
    )
    assert leader_pos["assigned_agent_card"] == leader_a
    assert rt_a.leader is not None and rt_a.leader.id == leader_a
    row = await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid_a,))
    assert row["leader_status"] == "working" and row["status"] == "active"

    fired = await client.post(f"/projects/{pid_b}/team/positions/{pos_b['id']}/fire")
    assert fired.status_code == 200
    assert leader_a not in rt_b.agents
    assert leader_a in rt_a.agents and rt_a.leader is not None
    assert (await db.fetch_one("SELECT * FROM projects WHERE id = ?", (pid_a,)))[
        "leader_status"
    ] == "working"

# ─── 岗位列表可读 ─────────────────────────────────

async def test_position_list_shape_and_order_are_read_only(
    client, project, talent
):
    """列表含固定字段、Leader 最前、其余按创建顺序；空缺 agent=null，绑定给摘要"""
    body = await project()
    pid = body["project"]["id"]
    first = await _create_position(client, pid, "开发工程师", "负责写代码")
    await _create_position(client, pid, "测试工程师", "负责测试")
    member = await talent(name="列表成员")
    await _assign(client, pid, first["id"], member["id_card"])

    before = await _positions(client, pid)
    assert [p["title"] for p in before] == ["项目 Leader", "开发工程师", "测试工程师"]
    assert [p["order"] for p in before] == [0, 1, 2]
    for item in before:
        assert {"id", "title", "responsibility", "order",
                "assigned_agent_card", "agent"} <= set(item)
    dev = before[1]
    assert dev["agent"]["id_card"] == member["id_card"]
    assert dev["agent"]["name"] == "列表成员"
    test = before[2]
    assert test["assigned_agent_card"] is None and test["agent"] is None

    again = await _positions(client, pid)
    assert again == before, "GET 只读，不改变岗位或绑定"

# ─── 团队变更只能由 Leader 动作产生 ─────────────────

async def test_every_team_change_is_logged_with_actor_and_result(
    client, project, talent, db, fake_llm
):
    """Leader 的创建 / 招聘 / 替换 / 解雇 / 删除都有一条含操作者、岗位、智能体、动作、结果的记录"""
    body = await project()
    pid = body["project"]["id"]
    member = await talent(name="日志成员")
    other = await talent(name="替补成员")

    fake_llm.reset(script=[
        tool_response(("position_create", {"title": "开发工程师", "responsibility": "负责写代码"})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "建岗位"})
    pos = await _position(client, pid, "开发工程师")

    fake_llm.reset(script=[
        tool_response(("member_hire", {"position_id": pos["id"], "id_card": member["id_card"]})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "招人"})

    fake_llm.reset(script=[
        tool_response(("member_replace", {"position_id": pos["id"], "id_card": other["id_card"]})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "换人"})

    fake_llm.reset(script=[
        tool_response(("member_fire", {"position_id": pos["id"]})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "解雇"})

    fake_llm.reset(script=[
        tool_response(("position_delete", {"position_id": pos["id"]})),
        LEADER_REPLY,
    ])
    await client.post(f"/projects/{pid}/chat", json={"content": "删岗"})

    logs = await _activity(db, pid)
    wanted = [
        "position_created", "member_hired", "member_replaced",
        "member_fired", "position_deleted",
    ]
    for type_name in wanted:
        record = next(
            x for x in logs if x["type"] == type_name and x["result"] == "success"
        )
        assert record["actor"] == "leader", type_name
        assert record["action"], type_name
        assert "position_id" in record, type_name
        if type_name in ("member_hired", "member_replaced", "member_fired"):
            assert record["agent_id"], type_name

# ─── 删除仍有成员的岗位时自动解雇成员 ────────────────

async def test_delete_position_with_member_fires_first_then_deletes(
    client, project, talent, db
):
    """删除有成员的岗位先记 member_fired 再记 position_deleted；任务与日志保留原岗位 id"""
    body = await project()
    pid = body["project"]["id"]
    pos = await _create_position(client, pid, "开发工程师", "负责写代码")
    member = await talent(name="被解绑成员")
    await _assign(client, pid, pos["id"], member["id_card"])

    rt = controller.runtimes[pid]
    task = await rt.task_manager.create(
        "保留任务", assignee_id_card=member["id_card"], position_id=pos["id"]
    )
    assert member["id_card"] in rt.agents

    resp = await client.delete(f"/projects/{pid}/team/positions/{pos['id']}")
    assert resp.status_code == 200, resp.text
    assert "开发工程师" not in [p["title"] for p in await _positions(client, pid)]
    assert member["id_card"] not in rt.agents

    logs = await _activity(db, pid)
    fired = [
        x for x in logs
        if x["type"] == "member_fired" and x["position_id"] == pos["id"]
    ]
    deleted = [
        x for x in logs
        if x["type"] == "position_deleted" and x["position_id"] == pos["id"]
    ]
    assert len(fired) == 1 and len(deleted) == 1
    assert fired[0]["id"] < deleted[0]["id"], "先解雇后删除"
    assert fired[0]["agent_id"] == member["id_card"]

    kept = await db.fetch_one("SELECT * FROM tasks WHERE id = ?", (task["id"],))
    assert kept is not None and kept["position_id"] == pos["id"], "任务保留原岗位 id"

    leader_pos = next(p for p in await _positions(client, pid) if p["is_leader"])
    leader_delete = await client.delete(
        f"/projects/{pid}/team/positions/{leader_pos['id']}"
    )
    assert leader_delete.status_code == 400
    assert leader_delete.json()["detail"] == "Leader 岗位不能变更"