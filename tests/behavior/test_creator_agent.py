"""全局创造者智能体

创造者的模型调用用独立假客户端（monkeypatch `backend.core.creator.LLMClient`），
Leader 工具路径另用脚本化假客户端驱动。
"""

import json
import uuid
from pathlib import Path

import pytest

import backend.core.creator as creator_mod
import backend.core.project_runtime as pr_mod
from backend.core.controller import controller
from backend.core.creator import CreatorService, seed_creator_if_missing
from backend.core.leader_budget import BudgetExhaustedError, LeaderBudget
from backend.core.talent_pool import TalentPool

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]

CREATOR_OUTPUT = {
    "name": "新员工",
    "system_prompt": "你是一名数据分析师，负责整理指标与结论。",
    "title": "数据分析师",
    "summary": "负责数据整理与分析",
    "tags": ["数据分析", "SQL"],
    "abilities": ["SQL", "报表"],
    "notes": "适合数据类任务",
}

LEADER_REPLY = """理解：推进项目目标。
下一步：继续执行任务。
已安排：无
需要你决定：无

```leader-meta
{"understanding": "推进项目目标。", "next_steps": ["继续执行任务"], "assignments": [], "decisions_needed": []}
```"""


class _CreatorHub:
    def __init__(self):
        self.calls: list[dict] = []
        self.reply = json.dumps(CREATOR_OUTPUT, ensure_ascii=False)
        self.error: Exception | None = None

    def __call__(self, model=None):
        return _CreatorClient(self)


class _CreatorClient:
    def __init__(self, hub: _CreatorHub):
        self.hub = hub
        self.model = "fake-creator"

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"messages": messages})
        if self.hub.error is not None:
            raise self.hub.error
        return self.hub.reply

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        yield await self.chat(messages)

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        return await self.chat(messages)


class _LeaderHub:
    def __init__(self):
        self.script: list = []
        self.calls: list[dict] = []
        self.default = LEADER_REPLY

    def reset(self, script=None):
        self.script = list(script or [])

    def __call__(self, model=None):
        return _LeaderClient(self)

    async def reply(self):
        return self.script.pop(0) if self.script else self.default


class _LeaderClient:
    def __init__(self, hub: _LeaderHub):
        self.hub = hub
        self.model = "fake-leader"

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"messages": messages})
        return await self.hub.reply()

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        yield await self.hub.reply()

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"messages": messages, "tools": tools})
        return await self.hub.reply()


@pytest.fixture
def creator_llm(monkeypatch):
    hub = _CreatorHub()
    monkeypatch.setattr(creator_mod, "LLMClient", hub)
    return hub


@pytest.fixture
def leader_llm(monkeypatch):
    hub = _LeaderHub()
    monkeypatch.setattr(pr_mod, "LLMClient", hub)
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)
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
        await client.delete(f"/projects/{pid}")


@pytest.fixture
async def agents(client, db):
    """临时智能体工厂：默认清理，失败兜底直接删库"""
    ids: list[str] = []

    async def _make(**payload) -> dict:
        body = {"system_prompt": "你是测试智能体。", **payload}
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
            await db.commit()


async def _creator(client) -> dict:
    agents = (await client.get("/talent")).json()["agents"]
    creators = [a for a in agents if a["is_creator"]]
    assert len(creators) == 1, creators
    return creators[0]


async def _activity(db, pid: str) -> list[dict]:
    rows = await db.fetch_all(
        "SELECT * FROM activity_log WHERE project_id = ? ORDER BY id ASC", (pid,)
    )
    for row in rows:
        row["detail"] = json.loads(row["detail"] or "{}")
    return rows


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


async def _service(db) -> CreatorService:
    return CreatorService(db, TalentPool(db))


def _creator_output_agent(result: dict) -> dict:
    assert result["success"] is True, result
    return result["agent"]


# ─── 全局恰好一个创造者 ──────────────────────────────


async def test_exactly_one_creator_and_reseeding_is_idempotent(client):
    """启动后恰有一个创造者（18 位身份证号、三个身份标识正确），重复播种不新增"""
    before = (await client.get("/talent")).json()["agents"]
    creators = [a for a in before if a["is_creator"]]
    assert len(creators) == 1
    creator = creators[0]
    assert len(creator["id_card"]) == 18 and creator["id_card"].isdigit()
    assert creator["is_leader"] is False and creator["is_creator_generated"] is False

    detail = (await client.get(f"/talent/{creator['id_card']}")).json()
    assert detail["is_creator"] is True
    assert detail["is_leader"] is False and detail["is_creator_generated"] is False

    await seed_creator_if_missing()
    await seed_creator_if_missing()
    after = (await client.get("/talent")).json()["agents"]
    assert len([a for a in after if a["is_creator"]]) == 1


# ─── 创造者出现在人才库并带创造者标识 ────────────────


async def test_creator_is_in_talent_with_full_profile_and_label(client):
    """创造者在人才库列表与详情里都有完整档案和 is_creator 标识；前端显示「创造者」"""
    creator = await _creator(client)
    assert {"id_card", "name", "avatar", "title", "summary", "tags"} <= set(creator)
    detail = (await client.get(f"/talent/{creator['id_card']}")).json()
    assert detail["name"] and detail["avatar"]
    assert detail["card_front"]["title"]
    assert detail["card_back"] is not None
    assert detail["resume"]["abilities"]
    assert detail["is_creator"] is True

    view = (ROOT / "frontend" / "src" / "components" / "TalentPoolView.vue").read_text(
        encoding="utf-8"
    )
    assert "创造者" in view and "is_creator" in view


# ─── 创造者不能被删除 ───────────────────────────────


async def test_creator_delete_is_rejected_and_ordinary_delete_works(
    client, agents
):
    """删除创造者 400 且记录不变；普通智能体删除规则不变"""
    creator = await _creator(client)
    resp = await client.delete(f"/talent/{creator['id_card']}")
    assert resp.status_code == 400
    assert resp.json()["detail"] == "创造者不能被删除"
    still = (await client.get(f"/talent/{creator['id_card']}")).json()
    assert still["is_creator"] is True and still["name"] == creator["name"]

    ordinary = await agents()
    assert (await client.delete(f"/talent/{ordinary['id_card']}")).status_code == 200


# ─── 创造者不能被招聘为普通成员 ──────────────────────


async def test_creator_cannot_be_hired_or_become_a_project_leader(
    client, project
):
    """招聘创造者 400，不产生绑定、不占成员数；项目 Leader 只能是项目创建时生成的那位"""
    creator = await _creator(client)
    body = await project()
    pid = body["project"]["id"]
    pos = (await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "数据分析", "responsibility": "负责数据分析"},
    )).json()["position"]

    resp = await client.post(
        f"/projects/{pid}/team/positions/{pos['id']}/assign",
        json={"id_card": creator["id_card"]},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "创造者不能被招聘为普通成员"
    from backend.core.position_manager import PositionManager
    from backend.core.project_manager import get_project_manager
    pm = await get_project_manager()
    assert await PositionManager(pm.db).member_count(pid) == 0
    assert creator["id_card"] not in controller.runtimes[pid].agents

    leader = (await client.get(f"/talent/{body['leader']['id_card']}")).json()
    assert leader["is_leader"] is True and leader["id_card"] != creator["id_card"]
    assert creator["is_leader"] is False


# ─── 创造者只接受 Leader 的创建请求 ──────────────────


async def test_user_cannot_chat_with_creator_and_no_model_call(
    client, project, creator_llm, leader_llm
):
    """用户对创造者发起聊天 400，不产生模型调用；界面没有独立提需求入口"""
    creator = await _creator(client)
    body = await project()
    pid = body["project"]["id"]
    before_leader = len(leader_llm.calls)
    before_creator = len(creator_llm.calls)

    resp = await client.post(
        f"/projects/{pid}/agents/{creator['id_card']}/chat",
        json={"content": "帮我造一个智能体"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "创造者不直接与用户对话"
    assert len(leader_llm.calls) == before_leader
    assert len(creator_llm.calls) == before_creator

    for name in ("TalentPoolView.vue", "ProjectWorkspace.vue"):
        text = (ROOT / "frontend" / "src" / "components" / name).read_text(
            encoding="utf-8"
        )
        assert "向创造者提需求" not in text


# ─── 创建请求必须带职责与能力，并先查重 ──────────────


async def test_duplicate_responsibility_is_rejected_before_creation(
    client, project, agents, db, creator_llm
):
    """职责 / 能力缺失拒绝；可招聘列表已有同职责时拒绝并提示直接招聘"""
    body = await project()
    pid = body["project"]["id"]
    service = await _service(db)

    missing = await service.create_agent(pid, "", ["SQL"])
    assert missing["success"] is False and missing["status_code"] == 400
    missing2 = await service.create_agent(pid, "数据分析", [])
    assert missing2["success"] is False

    existing = await agents(responsibilities=["  数据分析  "])
    before = (await client.get("/talent")).json()["agents"]
    result = await service.create_agent(pid, "数据分析", ["SQL"])
    assert result["success"] is False
    assert result["error"] == f"人才库已有相同职责的智能体，请直接招聘：{existing['id_card']}"
    after = (await client.get("/talent")).json()["agents"]
    assert len(after) == len(before), "拒绝时不新增智能体"

    logs = await _activity(db, pid)
    rejected = next(
        x for x in logs
        if x["type"] == "creator_request" and x["result"] == "rejected"
        and x["detail"].get("reason") == "duplicate_responsibility"
    )
    assert rejected["detail"]["existing_id_card"] == existing["id_card"]
    assert creator_llm.calls == [], "查重发生在任何模型调用之前"


# ─── 创建成功后进入人才库并带生成标识 ────────────────


async def test_created_agent_enters_talent_with_generated_flag(
    client, project, db, creator_llm
):
    """新智能体 18 位、档案完整、职责入库、带生成标识；不自动加入任何项目"""
    body = await project()
    pid = body["project"]["id"]
    service = await _service(db)
    result = await service.create_agent(pid, "数据分析", ["SQL", "报表"])
    agent = _creator_output_agent(result)

    assert len(agent["id_card"]) == 18 and agent["id_card"].isdigit()
    assert agent["name"] and agent["card_front"]["summary"]
    assert agent["resume"]["abilities"]
    assert "数据分析" in agent["responsibilities"]
    assert agent["is_creator_generated"] is True
    assert agent["is_creator"] is False and agent["is_leader"] is False

    listed = {a["id_card"] for a in (await client.get("/talent")).json()["agents"]}
    assert agent["id_card"] in listed
    assert agent["id_card"] not in controller.runtimes[pid].agents
    assert len(creator_llm.calls) == 1

    logs = await _activity(db, pid)
    success = next(
        x for x in logs
        if x["type"] == "creator_request" and x["result"] == "success"
    )
    assert success["detail"]["responsibility"] == "数据分析"
    assert success["detail"]["created_id_card"] == agent["id_card"]
    assert success["detail"]["initiating_project_id"] == pid
    await client.delete(f"/talent/{agent['id_card']}")


# ─── 创建调用计入发起项目的当日预算 ──────────────────


async def test_budget_is_charged_to_initiating_project_and_blocks_creation(
    client, project, db, creator_llm
):
    """创建调用计入发起项目；预算已到顶拒绝；调用中到顶按失败处理不留半成品"""
    a = await project("预算甲")
    b = await project("预算乙")
    pid_a, pid_b = a["project"]["id"], b["project"]["id"]
    service = await _service(db)
    budget = LeaderBudget(db, pid_a)
    used_before = (await budget.get())["used"]
    used_b_before = (await LeaderBudget(db, pid_b).get())["used"]

    result = await service.create_agent(pid_a, "数据工程", ["ETL"])
    agent = _creator_output_agent(result)
    assert (await budget.get())["used"] == used_before + 1
    assert (await LeaderBudget(db, pid_b).get())["used"] == used_b_before
    await client.delete(f"/talent/{agent['id_card']}")

    current = await budget.get()
    await db.execute(
        "UPDATE project_budgets SET used = limit_value "
        "WHERE project_id = ? AND date = ?",
        (pid_a, current["date"]),
    )
    await db.commit()
    before = (await client.get("/talent")).json()["agents"]
    rejected = await service.create_agent(pid_a, "另一个职责", ["能力"])
    assert rejected["success"] is False
    assert rejected["error"] == "今日预算已到上限，无法创建"
    assert len((await client.get("/talent")).json()["agents"]) == len(before)
    logs = await _activity(db, pid_a)
    assert any(
        x["type"] == "creator_request" and x["result"] == "rejected"
        and x["detail"].get("reason") == "budget_exhausted"
        for x in logs
    )

    # 调用过程中到顶：模拟预算在请求发出后被别的调用吃满
    await db.execute(
        "UPDATE project_budgets SET used = limit_value - 1 "
        "WHERE project_id = ? AND date = ?",
        (pid_a, current["date"]),
    )
    await db.commit()
    creator_llm.error = BudgetExhaustedError(current["date"], current["limit"], current["limit"])
    before = (await client.get("/talent")).json()["agents"]
    failed = await service.create_agent(pid_a, "第三个职责", ["能力"])
    assert failed["success"] is False
    assert len((await client.get("/talent")).json()["agents"]) == len(before)
    logs = await _activity(db, pid_a)
    assert any(
        x["type"] == "creator_request" and x["result"] == "failed"
        and x["detail"].get("reason") == "budget_exhausted"
        for x in logs
    )


# ─── Leader 提需求不需要用户逐项确认 ─────────────────


async def test_leader_creator_request_keeps_working_and_logs_leader_actor(
    client, project, db, creator_llm, leader_llm
):
    """Leader 在自主轮次内提交创建请求，状态保持 working，活动日志操作者是 Leader"""
    body = await project()
    pid = body["project"]["id"]
    leader_llm.reset(script=[
        tool_response(("creator_request", {
            "responsibility": "数据分析",
            "capabilities": ["SQL"],
        })),
        LEADER_REPLY,
    ])
    resp = await client.post(f"/projects/{pid}/chat", json={"content": "需要数据分析师"})
    assert resp.status_code == 200
    info = (await client.get(f"/projects/{pid}/leader")).json()
    assert info["state"] == "working"

    logs = await _activity(db, pid)
    success = next(
        x for x in logs
        if x["type"] == "creator_request" and x["result"] == "success"
    )
    assert success["actor"] == "leader"
    created = (await client.get(f"/talent/{success['detail']['created_id_card']}")).json()
    assert created["is_creator_generated"] is True
    await client.delete(f"/talent/{created['id_card']}")


# ─── 创建失败不产生半成品 ───────────────────────────


async def test_model_and_parse_failures_leave_no_agent_and_can_retry(
    client, project, db, creator_llm
):
    """模型失败 / 返回不可解析 / 入库失败都不新增智能体；后续可重新提交"""
    body = await project()
    pid = body["project"]["id"]
    service = await _service(db)
    before = len((await client.get("/talent")).json()["agents"])

    creator_llm.error = RuntimeError("模型炸了")
    failed = await service.create_agent(pid, "失败职责", ["能力"])
    assert failed["success"] is False
    assert len((await client.get("/talent")).json()["agents"]) == before

    creator_llm.error = None
    creator_llm.reply = "这不是 JSON"
    unparsed = await service.create_agent(pid, "失败职责", ["能力"])
    assert unparsed["success"] is False
    assert len((await client.get("/talent")).json()["agents"]) == before

    logs = await _activity(db, pid)
    failed_logs = [
        x for x in logs
        if x["type"] == "creator_request" and x["result"] == "failed"
    ]
    assert len(failed_logs) >= 2

    creator_llm.reply = json.dumps(CREATOR_OUTPUT, ensure_ascii=False)
    ok = await service.create_agent(pid, "重试职责", ["能力"])
    agent = _creator_output_agent(ok)
    assert len((await client.get("/talent")).json()["agents"]) == before + 1
    await client.delete(f"/talent/{agent['id_card']}")


# ─── 创造者生成的智能体可被用户正常管理 ─────────────


async def test_generated_agent_supports_normal_management(
    client, project, db, creator_llm
):
    """创造者生成的智能体可查看、编辑、克隆、删除；编辑不清除生成标识"""
    body = await project()
    pid = body["project"]["id"]
    service = await _service(db)
    created = _creator_output_agent(
        await service.create_agent(pid, "可管理职责", ["能力"])
    )

    detail = (await client.get(f"/talent/{created['id_card']}")).json()
    assert detail["is_creator_generated"] is True

    updated = (await client.put(
        f"/talent/{created['id_card']}", json={"name": "改名后的员工"}
    )).json()
    assert updated["name"] == "改名后的员工"
    assert updated["is_creator_generated"] is True

    cloned = (await client.post(f"/talent/{created['id_card']}/clone", json={})).json()
    assert cloned["id_card"] != created["id_card"]
    assert (await client.delete(f"/talent/{cloned['id_card']}")).status_code == 200

    assert (await client.delete(f"/talent/{created['id_card']}")).status_code == 200
    creator = await _creator(client)
    assert creator["is_creator"] is True, "删除生成体不影响创造者"