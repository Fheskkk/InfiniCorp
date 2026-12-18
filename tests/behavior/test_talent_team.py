"""人才库与智能体身份 + 岗位框架与组队

断言一律取自代码实际行为（backend/core/{agent_identity,talent_pool,agent_templates,
position_manager}.py 与 backend/api/{talent_routes,team_routes}.py）。与预期不符之处
在测试内用注释标出，汇总见交付报告。

分层：
- 纯函数/直连临时库（ldb fixture）—— 身份、档案结构、播种、克隆语义
- 进程内 HTTP（session 级 client/app）—— 人才库与组队的路由契约
在共享人才库上造出来的成员/项目都在 fixture teardown 清干净，避免污染同会话的其它 spec 测试。
"""
import uuid
from datetime import datetime

import pytest
from pydantic import ValidationError

from backend.core.agent_identity import (
    generate_id_card, generate_name, _AVATARS, _ZH_GIVEN_CHARS, _ZH_SURNAMES,
)
from backend.core.agent_templates import AGENT_TEMPLATES
from backend.core.position_manager import (
    LEADER_POSITION_TITLE, PositionManager,
)
from backend.core.talent_pool import TalentPool
from backend.db.database import Database
from helpers import (
    assign_team, delete_project, list_talent, make_draft_project,
    position_by_title, positions, insert_project_row,
)

# 6 类工种头衔（AGENT_TEMPLATES 里出现的全集）
ROLE_TITLES = {"产品经理", "规划师", "架构师", "设计师", "开发工程师", "评审官"}

# ─── 本地辅助（不放进 helpers.py，避免影响别的测试文件）───────

async def _insert_skill(db, agent_id: str, project_id, name: str) -> str:
    """插一条技能；project_id=None 即人才库基线"""
    sid = uuid.uuid4().hex
    await db.execute(
        "INSERT INTO skills (id, agent_id, project_id, name, description, content, category) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (sid, agent_id, project_id, name, "", f"{name} 的内容", "coding"),
    )
    await db.commit()
    return sid

async def _insert_memory(db, agent_id: str, project_id, content: str) -> str:
    mid = uuid.uuid4().hex
    await db.execute(
        "INSERT INTO memories (id, agent_id, project_id, category, content, importance) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (mid, agent_id, project_id, "fact", content, 0.5),
    )
    await db.commit()
    return mid

async def _skill_names(db, agent_id: str) -> dict[str, str | None]:
    rows = await db.fetch_all(
        "SELECT name, project_id FROM skills WHERE agent_id = ?", (agent_id,)
    )
    return {r["name"]: r["project_id"] for r in rows}

class _TalentFactory:
    """在共享人才库里造手工成员，teardown 逐个删掉"""

    def __init__(self, client):
        self._client = client
        self._ids: list[str] = []

    def keep(self, id_card: str) -> str:
        self._ids.append(id_card)
        return id_card

    def own(self, profile: dict) -> str:
        """登记一个由被测代码产生（而非本工厂创建）的成员，teardown 一并删除"""
        id_card = profile["id_card"]
        assert id_card not in self._ids, "own() 用于尚未 keep 的新成员"
        return self.keep(id_card)

    async def make(self, **payload) -> dict:
        body = {"system_prompt": "你是 spec 测试成员。", **payload}
        resp = await self._client.post("/talent", json=body)
        assert resp.status_code == 200, resp.text
        profile = resp.json()
        self.keep(profile["id_card"])
        return profile

    async def cleanup(self):
        for id_card in self._ids:
            await self._client.delete(f"/talent/{id_card}")

@pytest.fixture
async def ldb(tmp_path):
    """独立临时库。必须在 teardown 里 close —— aiosqlite 工作线程非守护线程，
    漏关会让 pytest 进程在结束时永久挂住。"""
    database = Database(db_path=tmp_path / "s003_s004.db")
    await database.connect()
    await database.init_tables()
    yield database
    await database.close()

@pytest.fixture
async def talent(client):
    factory = _TalentFactory(client)
    yield factory
    await factory.cleanup()

# 测试夹具补齐的普通岗位（真实产品里由 Leader 按需创建，）
FIXTURE_POSITIONS = [
    ("产品经理", "负责需求与优先级"),
    ("开发工程师", "负责实现"),
    ("测试工程师", "负责验证"),
    ("代码审核", "负责质量把关"),
]

async def add_position(client, project_id: str, title: str,
                       responsibility: str = "") -> dict:
    resp = await client.post(
        f"/projects/{project_id}/team/positions",
        json={"title": title, "responsibility": responsibility or f"{title}职责"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["position"]

@pytest.fixture
async def project(client):
    """建项目的工厂：项目创建自带 Leader 岗位，再补 4 个普通岗位供旧组队用例使用"""
    created: list[str] = []

    async def _make(name: str = "组队测试项目") -> str:
        pid = await make_draft_project(client, name)
        created.append(pid)
        for title, responsibility in FIXTURE_POSITIONS:
            await add_position(client, pid, title, responsibility)
        return pid

    yield _make
    for pid in created:
        await delete_project(client, pid)

class _SkillScratch:
    """直接往 skills 表插行的登记簿，teardown 按 agent_id 清干净"""

    def __init__(self, db):
        self._db = db
        self._agents: list[str] = []

    def own(self, agent_id: str) -> str:
        """把该 agent 的技能行纳入清理范围（例如克隆体复制出来的副本）"""
        if agent_id not in self._agents:
            self._agents.append(agent_id)
        return agent_id

    async def add(self, agent_id: str, project_id, name: str) -> str:
        sid = await _insert_skill(self._db, agent_id, project_id, name)
        self.own(agent_id)
        return sid

    async def cleanup(self):
        for agent_id in self._agents:
            await self._db.execute("DELETE FROM skills WHERE agent_id = ?", (agent_id,))
            await self._db.commit()

@pytest.fixture
async def skills(db):
    scratch = _SkillScratch(db)
    yield scratch
    await scratch.cleanup()

# ═══ 身份：18 位身份证号 ═══════════════════════════

def test_generated_ids_do_not_collide():
    """连续 5000 次生成无碰撞"""
    cards = [generate_id_card() for _ in range(5000)]
    assert len(set(cards)) == 5000
    assert all(len(c) == 18 for c in cards)

# ═══ 姓名与头像 ═══════════════════════════════════

def test_generate_name_zh_is_two_or_three_chars():
    """generate_name("zh") 产出 2–3 字中文姓名，name_lang 记语言"""
    for _ in range(200):
        name, lang = generate_name("zh")
        assert lang == "zh"
        assert 2 <= len(name) <= 3, name
        assert name[0] in _ZH_SURNAMES, name
        assert set(name[1:]) <= set(_ZH_GIVEN_CHARS), name

def test_generate_name_en_and_random_lang():
    """英文名为 "First Last"；不传 lang 时随机中英（name_lang 记录实际语言）"""
    name, lang = generate_name("en")
    assert lang == "en" and name.count(" ") == 1
    assert all(part.isalpha() for part in name.split(" "))

    langs: set[str] = set()
    for _ in range(300):
        got, lang = generate_name()
        langs.add(lang)
        assert lang in {"zh", "en"}
        assert (got.count(" ") == 1) == (lang == "en"), (got, lang)
    assert langs == {"zh", "en"}, "未指定语言时两种都该出现"

# ═══ 档案结构 ═════════════════════════════════════

# ═══ 列表摘要 ═════════════════════════════════════

async def test_list_items_are_exactly_to_summary(client):
    """GET /api/talent 每项是 to_summary 的 10 个键（含三类身份标识），没有 role/key 字段"""
    agents = await list_talent(client)
    assert agents, "人才库应已被 lifespan 播种"
    expected = {
        "id_card", "name", "avatar", "title", "summary", "tags", "origin",
        "is_leader", "is_creator", "is_creator_generated",
    }
    for a in agents:
        assert set(a) == expected, a
        assert "role" not in a and "key" not in a
        assert "system_prompt" not in a and "card_back" not in a

    one = agents[0]
    full = (await client.get(f"/talent/{one['id_card']}")).json()
    assert one["title"] == full["card_front"]["title"]
    assert one["summary"] == full["card_front"]["summary"]
    assert one["tags"] == full["card_front"]["tags"]
    assert (one["name"], one["avatar"], one["origin"]) == (
        full["name"], full["avatar"], full["origin"]
    )

# ═══ 模板播种 ═════════════════════════════════════

async def test_app_lifespan_seeds_the_shared_pool(client):
    """app lifespan 播种后共享人才库非空，6 类工种头衔都能按 title 取到"""
    agents = await list_talent(client)
    assert len(agents) >= 10, f"lifespan 播种后至少应有 10 个成员，实际 {len(agents)}"
    assert ROLE_TITLES <= {a["title"] for a in agents}

# ═══ 播种幂等 ═════════════════════════════════════

async def test_seed_returns_zero_on_non_empty_pool(ldb):
    """非空人才库再播种返回 0 且不追加任何成员"""
    pool = TalentPool(ldb)
    first = await pool.seed_templates_if_empty()
    ids_before = {a.id_card for a in await pool.list_all()}
    assert first == len(AGENT_TEMPLATES) and len(ids_before) == first

    assert await pool.seed_templates_if_empty() == 0
    assert await pool.count() == first
    assert {a.id_card for a in await pool.list_all()} == ids_before

# ═══ 手工生成 ═════════════════════════════════════

async def test_manual_generate_is_purely_local(client, talent):
    """POST /api/talent 不调 LLM —— 提示词原样入库、名片由请求体直接构造、origin="manual" """
    front = {"title": "手工会", "summary": "手工创建", "tags": ["手工", "契约"]}
    back = {"notes": "需要多模态", "requires_vision": True, "requires_tools": ["file_read"]}
    p = await talent.make(
        system_prompt="你是一名手工创建的成员。",
        name="手工甲", name_lang="zh", avatar="🧪", recommended_model="m-1",
        abilities=["能1", "能2"], card_front=front, card_back=back,
    )
    assert p["origin"] == "manual", "手工成员必须与播种的 template 区分"
    assert len(p["id_card"]) == 18 and p["id_card"].isdigit()
    # LLM 未参与：提示词一字不改
    assert p["system_prompt"] == "你是一名手工创建的成员。"
    assert p["name"] == "手工甲" and p["name_lang"] == "zh" and p["avatar"] == "🧪"
    assert p["card_front"] == {"title": "手工会", "summary": "手工创建", "tags": ["手工", "契约"]}
    assert p["card_back"]["notes"] == "需要多模态"
    assert p["card_back"]["requires_vision"] is True
    assert p["card_back"]["requires_tools"] == ["file_read"]
    assert p["resume"]["abilities"] == ["能1", "能2"]
    assert p["resume"]["experiences"] == [] and p["resume"]["created_at"]
    # 已入库；注意 save() 会用它自己的写入时刻覆盖 updated_at（与响应体里那份相差数微秒）
    fetched = (await client.get(f"/talent/{p['id_card']}")).json()
    assert fetched == {
        **p, "updated_at": fetched["updated_at"], "employment_status": "available",
    }
    assert datetime.fromisoformat(fetched["updated_at"]) >= datetime.fromisoformat(p["updated_at"])
    assert fetched["created_at"] == p["created_at"]

async def test_defaults_when_name_avatar_and_card_back_omitted(client, talent):
    """姓名/头像未给则随机；card_back 未给时用 recommended_model 兜底构造"""
    p = await talent.make(system_prompt="只有提示词", recommended_model="兜底模型")
    assert p["name"] and p["avatar"] in _AVATARS and p["name_lang"] in {"zh", "en"}
    assert p["card_front"] == {"title": "", "summary": "", "tags": []}
    # 代码行为：未传 card_back 时 CardBack(recommended_model=请求里的模型)，名片背面不是全空
    assert p["card_back"] == {
        "notes": "", "recommended_model": "兜底模型", "requires_vision": False,
        "requires_tools": [],
    }
    assert p["resume"]["abilities"] == []

async def test_card_front_validation(client, talent):
    """CardFront(**card_front) 字段不合法直接抛 pydantic 校验错（ASGI 里冒泡为 500），未知键被默认忽略"""
    with pytest.raises(ValidationError):
        await client.post(
            "/talent", json={"system_prompt": "x", "card_front": {"tags": "不是列表"}}
        )
    # 未知键 pydantic 不报错 → 200，且未知键不入库
    resp = await client.post(
        "/talent",
        json={"system_prompt": "x", "card_front": {"title": "带野字段", "bogus": 1}},
    )
    assert resp.status_code == 200
    body = resp.json()
    talent.keep(body["id_card"])
    assert body["card_front"] == {"title": "带野字段", "summary": "", "tags": []}

async def test_missing_system_prompt_is_422(client):
    """system_prompt 是必填请求字段，缺失由 FastAPI 请求体校验判 422（不是 500）"""
    resp = await client.post("/talent", json={"name": "没有提示词"})
    assert resp.status_code == 422
    assert any(err["loc"][-1] == "system_prompt" for err in resp.json()["detail"])

# ═══ 复制（HTTP clone 端点）════════════════════════

async def test_clone_endpoint_new_identity_origin(client, talent):
    """POST /api/talent/{id}/clone 深拷贝档案 → 新身份证号 + origin="cloned:{源}"，原版不受影响"""
    src = await talent.make(
        system_prompt="源提示词", name="源氏", avatar="🐧",
        card_front={"title": "T", "summary": "S", "tags": ["a", "b"]},
        card_back={"notes": "N", "requires_tools": ["file_read"]},
    )
    before = (await client.get(f"/talent/{src['id_card']}")).json()

    resp = await client.post(f"/talent/{src['id_card']}/clone", json={})
    assert resp.status_code == 200
    clone = resp.json()
    talent.keep(clone["id_card"])

    assert clone["id_card"] != src["id_card"]
    assert len(clone["id_card"]) == 18 and clone["id_card"].isdigit()
    assert clone["origin"] == f"cloned:{src['id_card']}"
    assert clone["system_prompt"] == before["system_prompt"]
    assert clone["avatar"] == before["avatar"]
    assert clone["card_front"] == before["card_front"]
    assert clone["card_back"] == before["card_back"]
    assert clone["resume"]["abilities"] == before["resume"]["abilities"]
    # 克隆体的简历另起炉灶：不继承原版的 created_at，也不带项目经历
    assert clone["resume"]["experiences"] == []
    assert datetime.fromisoformat(clone["created_at"]) >= datetime.fromisoformat(before["created_at"])
    assert clone["resume"]["created_at"] == clone["created_at"]
    assert before["resume"]["created_at"] == before["created_at"]

    # 原版一行不动
    assert (await client.get(f"/talent/{src['id_card']}")).json() == before

async def test_clone_new_name_and_independent_card(client, talent):
    """clone 可指定 new_name（name_lang 沿用源）；改克隆体名片不影响原版"""
    src = await talent.make(system_prompt="x", name="原本", card_front={"tags": ["a", "b"]})
    resp = await client.post(f"/talent/{src['id_card']}/clone", json={"new_name": "复制名"})
    clone = resp.json()
    talent.keep(clone["id_card"])
    assert clone["name"] == "复制名"
    assert clone["name_lang"] == src["name_lang"]

    upd = await client.put(
        f"/talent/{clone['id_card']}",
        json={"card_front": {"title": "只改克隆体", "summary": "", "tags": ["独立"]}},
    )
    assert upd.status_code == 200
    assert upd.json()["card_front"]["tags"] == ["独立"]
    original = (await client.get(f"/talent/{src['id_card']}")).json()
    assert original["card_front"]["tags"] == ["a", "b"]
    assert original["card_front"]["title"] == ""

async def test_clone_unknown_source_is_404(client):
    """源身份证号不存在 → pool.clone 返回 None，路由转 404 源智能体不存在"""
    resp = await client.post("/talent/000000000000000000/clone", json={})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "源智能体不存在"

# ═══ clone 语义（项目成长固化）════════════════════

async def test_clone_without_project_freezes_baseline_only(ldb):
    """project_id=None 的 clone 只固化基线知识，简历不追加项目经历"""
    pool = TalentPool(ldb)
    src = await pool.generate(system_prompt="x", name="源")
    await _insert_skill(ldb, src.id_card, None, "基线技能")
    await _insert_skill(ldb, src.id_card, "projA", "项目习得")
    await _insert_memory(ldb, src.id_card, None, "基线记忆")

    clone = await pool.clone(src.id_card)
    assert clone is not None and clone.id_card != src.id_card
    skills = await _skill_names(ldb, clone.id_card)
    assert set(skills) == {"基线技能"}, "只复制 project_id IS NULL 的基线"
    assert skills["基线技能"] is None
    mems = await ldb.fetch_all(
        "SELECT content, project_id FROM memories WHERE agent_id = ?", (clone.id_card,))
    assert [(m["content"], m["project_id"]) for m in mems] == [("基线记忆", None)]
    assert clone.resume.experiences == []

# ═══ 删除 ═════════════════════════════════════════

async def test_delete_does_not_check_position_occupancy(client, talent, project):
    """删除成员不检查是否仍被岗位占用 —— 岗位行残留悬空 assigned_agent_card"""
    pid = await project()
    dev = await position_by_title(client, pid, "开发工程师")
    member = await talent.make(system_prompt="x")
    await assign_team(client, pid, {"开发工程师": member["id_card"]})

    resp = await client.delete(f"/talent/{member['id_card']}")
    assert resp.status_code == 200 and resp.json() == {"success": True}
    assert (await client.get(f"/talent/{member['id_card']}")).status_code == 404

    slot = await position_by_title(client, pid, "开发工程师")
    assert slot["id"] == dev["id"]
    assert slot["assigned_agent_card"] == member["id_card"], "岗位行不会被清理"
    assert slot["agent"] is None, "成员已删，名片取不到"
    body = (await client.get(f"/projects/{pid}/team")).json()
    assert body["team_ready"] is True, "就绪判定不看成员是否还存在"
    conf = await client.post(f"/projects/{pid}/team/confirm")
    assert conf.status_code == 200
    leader_card = (await client.get(f"/projects/{pid}")).json()["project"]["leader_id_card"]
    leader_pos = await position_by_title(client, pid, LEADER_POSITION_TITLE)
    assert conf.json()["team"] == [
        {"position_id": leader_pos["id"], "title": LEADER_POSITION_TITLE,
         "id_card": leader_card},
        {"position_id": dev["id"], "title": "开发工程师", "id_card": member["id_card"]},
    ]
    # 删除不存在的成员 → 404
    assert (await client.delete(f"/talent/{member['id_card']}")).json()["detail"] == "智能体不存在"

# ═══ 预置岗位 ═════════════════════════════════════

async def test_project_creation_writes_one_builtin_leader_position(client, db):
    """建项目只自动写入一个内置岗位「项目 Leader」，绑定 Leader、职责非空、order=0"""
    resp = await client.post(
        "/projects", json={"name": f"单岗项目-{uuid.uuid4().hex[:6]}", "description": ""}
    )
    assert resp.status_code == 200, resp.text
    pid, leader = resp.json()["project"]["id"], resp.json()["leader"]
    try:
        ps = await positions(client, pid)
        assert len(ps) == 1
        assert ps[0]["title"] == LEADER_POSITION_TITLE
        assert ps[0]["is_leader"] is True and ps[0]["preset"] is True
        assert ps[0]["responsibility"].strip()
        assert ps[0]["assigned_agent_card"] == leader["id_card"]
        assert ps[0]["order"] == 0

        rows = await db.fetch_all(
            "SELECT title, preset, is_leader, assigned_agent_card, position_order "
            "FROM project_positions WHERE project_id = ?", (pid,))
        assert [(r["title"], r["preset"], r["is_leader"], r["position_order"]) for r in rows] == [
            (LEADER_POSITION_TITLE, 1, 1, 0)
        ]
        assert rows[0]["assigned_agent_card"] == leader["id_card"]
    finally:
        await delete_project(client, pid)

# ═══ 岗位是槽位不是人 ═════════════════════════════

# ═══ 增删改 ═══════════════════════════════════════

async def test_add_position_preset_zero_and_max_order(client, project):
    """新增岗位 preset=0、position_order = MAX+1、id 为 12 位短 uuid，排在列表末尾"""
    pid = await project()
    resp = await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "运维工程师", "responsibility": "负责运维"},
    )
    assert resp.status_code == 200
    new = resp.json()["position"]
    assert new["title"] == "运维工程师"
    assert new["preset"] is False and new["is_leader"] is False
    assert new["order"] == 5 and new["agent"] is None and new["assigned_agent_card"] is None
    assert set(new) == {
        "id", "title", "responsibility", "preset", "is_leader",
        "assigned_agent_card", "order", "agent",
    }
    assert len(new["id"]) == 12

    second = (await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "文档工程师", "responsibility": "负责文档"},
    )).json()["position"]
    assert second["order"] == 6, "MAX(position_order)+1 而非 COUNT"
    ps = await positions(client, pid)
    assert [p["order"] for p in ps] == [0, 1, 2, 3, 4, 5, 6]
    assert [p["title"] for p in ps][-2:] == ["运维工程师", "文档工程师"]
    assert [p["preset"] for p in ps] == [True] + [False] * 6

async def test_rename_and_delete_position(client, project):
    """改名/删除按 position_id 生效，改名不改 id 与 order"""
    pid = await project()
    added = (await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "运维工程师", "responsibility": "负责运维"},
    )).json()["position"]
    resp = await client.put(f"/projects/{pid}/team/positions/{added['id']}",
                            json={"title": "SRE"})
    assert resp.status_code == 200 and resp.json() == {"success": True}
    renamed = await position_by_title(client, pid, "SRE")
    assert renamed["id"] == added["id"] and renamed["order"] == 5

    assert (await client.delete(f"/projects/{pid}/team/positions/{added['id']}")).json() \
        == {"success": True}
    titles = {p["title"] for p in await positions(client, pid)}
    assert "SRE" not in titles and "运维工程师" not in titles
    assert titles == {LEADER_POSITION_TITLE, *(t for t, _ in FIXTURE_POSITIONS)}

async def test_unknown_position_id_is_404(client, project):
    """改名/删除不存在的 position_id → 404 岗位不存在"""
    pid = await project()
    r_put = await client.put(f"/projects/{pid}/team/positions/nosuch", json={"title": "x"})
    assert r_put.status_code == 404 and r_put.json()["detail"] == "岗位不存在"
    r_del = await client.delete(f"/projects/{pid}/team/positions/nosuch")
    assert r_del.status_code == 404 and r_del.json()["detail"] == "岗位不存在"

async def test_position_ops_are_not_scoped_by_project_id(client, project):
    """代码只用 position_id 定位，路径里的 pid 不参与校验 —— 可用 A 项目的 URL 改/删 B 项目的岗位（未写入预期，实为代码行为）"""
    pid_a, pid_b = await project("甲项目"), await project("乙项目")
    pos_b = await position_by_title(client, pid_b, "代码审核")

    resp = await client.put(f"/projects/{pid_a}/team/positions/{pos_b['id']}",
                            json={"title": "被串改的审核岗"})
    assert resp.status_code == 200
    titles_b = {p["title"] for p in await positions(client, pid_b)}
    titles_a = {p["title"] for p in await positions(client, pid_a)}
    assert "被串改的审核岗" in titles_b and "代码审核" not in titles_b
    assert "被串改的审核岗" not in titles_a and "代码审核" in titles_a

# ═══ 分配规则 ═════════════════════════════════════

async def test_assign_null_clears_and_unknown_agent_rejected(client, project, talent):
    """id_card=null 清空岗位；身份证号不在 agents 里 → 400 智能体不存在"""
    pid = await project()
    dev = await position_by_title(client, pid, "开发工程师")
    url = f"/projects/{pid}/team/positions/{dev['id']}/assign"
    member = await talent.make(system_prompt="x", name="在岗者")

    assert (await client.post(url, json={"id_card": member["id_card"]})).status_code == 200
    slot = await position_by_title(client, pid, "开发工程师")
    assert slot["assigned_agent_card"] == member["id_card"]
    assert slot["agent"]["name"] == "在岗者" and slot["agent"]["id_card"] == member["id_card"]

    # 空 body 等价于 id_card=null（AssignAgentRequest.id_card 默认 None）
    assert (await client.post(url, json={})).status_code == 200
    slot = await position_by_title(client, pid, "开发工程师")
    assert slot["assigned_agent_card"] is None and slot["agent"] is None

    bad = await client.post(url, json={"id_card": "0" * 18})
    assert bad.status_code == 400 and bad.json()["detail"] == "人才库中不存在该智能体"
    assert (await position_by_title(client, pid, "开发工程师"))["assigned_agent_card"] is None

async def test_assign_to_unknown_position_is_400(client, project, talent):
    """assign 走的是 400 而非 404 —— 岗位不存在时路由把 {"success": false, "error": "岗位不存在"} 统一映射成 HTTP 400"""
    pid = await project()
    member = await talent.make(system_prompt="x")
    resp = await client.post(f"/projects/{pid}/team/positions/nosuch/assign",
                             json={"id_card": member["id_card"]})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "岗位不存在"

async def test_one_member_one_position_per_project(client, project, talent):
    """同一项目内一个成员只能占一个岗位 → 400 该智能体已在本项目其他岗位任职；重复分配到同一岗位幂等"""
    pid = await project()
    member = await talent.make(system_prompt="x")
    await assign_team(client, pid, {"产品经理": member["id_card"]})

    dev = await position_by_title(client, pid, "开发工程师")
    dup = await client.post(f"/projects/{pid}/team/positions/{dev['id']}/assign",
                            json={"id_card": member["id_card"]})
    assert dup.status_code == 400
    assert dup.json()["detail"] == "该智能体已在本项目其他岗位任职"
    # 失败无副作用
    assert (await position_by_title(client, pid, "开发工程师"))["assigned_agent_card"] is None
    assert (await position_by_title(client, pid, "产品经理"))["assigned_agent_card"] == member["id_card"]

    # 同岗位重复分配自身不报错（占用查询排除 id != 自身）
    pm_url = f"/projects/{pid}/team/positions/{(await position_by_title(client, pid, '产品经理'))['id']}/assign"
    assert (await client.post(pm_url, json={"id_card": member["id_card"]})).status_code == 200
    assert (await client.post(pm_url, json={"id_card": member["id_card"]})).status_code == 200

    # 腾空后才能换岗
    await assign_team(client, pid, {"产品经理": None})
    await assign_team(client, pid, {"开发工程师": member["id_card"]})
    assert (await position_by_title(client, pid, "开发工程师"))["assigned_agent_card"] \
        == member["id_card"]

async def test_cross_project_reuse_is_limited_to_project_leaders(
    client, project, talent
):
    """普通成员不能被其他项目招聘；项目 Leader 可以被其他项目招为普通成员"""
    pid1, pid2 = await project("甲项目"), await project("乙项目")
    member = await talent.make(system_prompt="x")
    pos = await position_by_title(client, pid1, "产品经理")
    assert (await client.post(f"/projects/{pid1}/team/positions/{pos['id']}/assign",
                              json={"id_card": member["id_card"]})).status_code == 200

    other = await position_by_title(client, pid2, "代码审核")
    rejected = await client.post(f"/projects/{pid2}/team/positions/{other['id']}/assign",
                                 json={"id_card": member["id_card"]})
    assert rejected.status_code == 400
    assert (await position_by_title(client, pid2, "代码审核"))["assigned_agent_card"] is None

    leader = (await client.get(f"/projects/{pid1}")).json()["project"]["leader_id_card"]
    allowed = await client.post(f"/projects/{pid2}/team/positions/{other['id']}/assign",
                                json={"id_card": leader})
    assert allowed.status_code == 200, allowed.text
    assert (await position_by_title(client, pid2, "代码审核"))["assigned_agent_card"] == leader
    # 第三个岗位仍受同项目唯一约束管辖
    pos = await position_by_title(client, pid1, "开发工程师")
    resp = await client.post(f"/projects/{pid1}/team/positions/{pos['id']}/assign",
                             json={"id_card": member["id_card"]})
    assert resp.status_code == 400

# ═══ 就绪判定 ═════════════════════════════════════

async def test_team_ready_needs_at_least_one_assignment(client, project, talent, ldb):
    """is_team_ready = 至少一个岗位有绑定；新项目因 Leader 绑定恒为 True，
 清空普通岗位不改变就绪状态；完全没有岗位的裸项目为 False"""
    pid = await project()
    body = (await client.get(f"/projects/{pid}/team")).json()
    assert len(body["positions"]) == 5 and body["team_ready"] is True

    member = await talent.make(system_prompt="x")
    await assign_team(client, pid, {"测试工程师": member["id_card"]})
    assert (await client.get(f"/projects/{pid}/team")).json()["team_ready"] is True
    await assign_team(client, pid, {"测试工程师": None})
    assert (await client.get(f"/projects/{pid}/team")).json()["team_ready"] is True

    await insert_project_row(ldb, "s0045-empty")
    mgr = PositionManager(ldb)
    assert await mgr.is_team_ready("s0045-empty") is False

# ═══ 确认组队 ═════════════════════════════════════

async def test_confirm_validates_and_echoes_without_persisting(
        client, project, talent, db):
    """/team/confirm 只校验 + 回显名单，不落任何状态；新项目已因 Leader 就绪；
 完全没有岗位的裸项目仍未就绪 400"""
    empty_pid = "s0046-empty"
    await insert_project_row(db, empty_pid)
    unready = await client.post(f"/projects/{empty_pid}/team/confirm")
    assert unready.status_code == 400
    assert unready.json()["detail"] == "人员未就绪：请至少为一个岗位分配智能体"
    await client.delete(f"/projects/{empty_pid}")

    pid = await project()
    body = (await client.get(f"/projects/{pid}")).json()["project"]
    dev = await talent.make(system_prompt="y", name="码农")
    await assign_team(client, pid, {"开发工程师": dev["id_card"]})

    resp = await client.post(f"/projects/{pid}/team/confirm")
    assert resp.status_code == 200
    payload = resp.json()
    assert set(payload) == {"success", "team", "team_size"}
    assert payload["success"] is True and payload["team_size"] == 2
    assert all(set(e) == {"position_id", "title", "id_card"} for e in payload["team"])
    assert [(e["title"], e["id_card"]) for e in payload["team"]] == [
        (LEADER_POSITION_TITLE, body["leader_id_card"]), ("开发工程师", dev["id_card"])]
    # 回显，不是新状态：再调一次完全相同，项目状态字段纹丝不动
    assert (await client.post(f"/projects/{pid}/team/confirm")).json() == payload
    proj = (await client.get(f"/projects/{pid}")).json()["project"]
    assert proj["status"] == "active" and proj["started"] == 1
    # 岗位分配信息里没有因 confirm 而多出来的列
    assert set((await position_by_title(client, pid, LEADER_POSITION_TITLE))) == {
        "id", "project_id", "title", "responsibility", "preset", "is_leader",
        "assigned_agent_card", "order", "agent",
    }

async def test_confirm_unknown_project_is_404(client):
    """confirm 的项目不存在 → 404 项目不存在"""
    resp = await client.post("/projects/nosuchproject/team/confirm")
    assert resp.status_code == 404 and resp.json()["detail"] == "项目不存在"

# ═══ 顺序即协作顺序 ═══════════════════════════════

async def test_assigned_agents_follow_position_order(client, project, talent):
    """已分配名单按 position_order ASC 返回，与分配先后无关；新增岗位恒排最后"""
    pid = await project()
    leader_card = (await client.get(f"/projects/{pid}")).json()["project"]["leader_id_card"]
    cards: dict[str, str] = {}
    # 故意按 position_order 倒序分配（4 → 3 → 2）
    for title in ("代码审核", "测试工程师", "开发工程师"):
        cards[title] = (await talent.make(system_prompt=title))["id_card"]
    await assign_team(client, pid, cards)

    team = (await client.post(f"/projects/{pid}/team/confirm")).json()["team"]
    assert [e["title"] for e in team] == [
        LEADER_POSITION_TITLE, "开发工程师", "测试工程师", "代码审核"]
    assert [e["id_card"] for e in team] == [leader_card, cards["开发工程师"],
                                            cards["测试工程师"], cards["代码审核"]]

    add = (await client.post(
        f"/projects/{pid}/team/positions",
        json={"title": "文档工程师", "responsibility": "负责文档"},
    )).json()["position"]
    assert add["order"] == 5
    cards["文档工程师"] = (await talent.make(system_prompt="doc"))["id_card"]
    await assign_team(client, pid, {"文档工程师": cards["文档工程师"]})
    team = (await client.post(f"/projects/{pid}/team/confirm")).json()["team"]
    assert [e["title"] for e in team] == [
        LEADER_POSITION_TITLE, "开发工程师", "测试工程师", "代码审核", "文档工程师"]

# ═══ 复制出 ═══════════════════════════════════════

async def test_clone_out_snapshots_growth_and_freezes_original(
        client, project, talent, db, skills):
    """/team/clone-out 把项目内成员（基线 + 本项目成长）快照为新人才库成员，简历追加本项目经历，原版冻结"""
    pid = await project("复制出沙箱")
    src = await talent.make(
        system_prompt="x", name="原版", abilities=["基线能力"],
        card_front={"title": "开发工程师", "summary": "s", "tags": ["t"]},
    )
    await assign_team(client, pid, {"开发工程师": src["id_card"]})
    await skills.add(src["id_card"], pid, "项目内习得")
    await _insert_skill(db, src["id_card"], None, "基线技能")
    skills.own(src["id_card"])
    before = (await client.get(f"/talent/{src['id_card']}")).json()
    proj_name = (await client.get(f"/projects/{pid}")).json()["project"]["name"]

    resp = await client.post(f"/projects/{pid}/team/clone-out",
                             json={"id_card": src["id_card"], "new_name": "复制体"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    clone = body["agent"]
    talent.own(clone)
    skills.own(clone["id_card"])

    assert clone["id_card"] != src["id_card"]
    assert clone["name"] == "复制体" and clone["name_lang"] == src["name_lang"]
    assert clone["origin"] == f"cloned:{src['id_card']}"
    assert clone["card_front"] == before["card_front"]
    assert clone["system_prompt"] == before["system_prompt"]
    exp = clone["resume"]["experiences"][-1]
    assert exp["project_id"] == pid and exp["project_name"] == proj_name
    assert exp["role"] == "开发工程师", "岗位名来自项目内分配关系"
    assert exp["summary"] == f"在项目「{proj_name}」担任开发工程师"
    assert exp["skills_gained"] == ["项目内习得"]

    # 新成员的知识：基线 + 本项目成长，全部作为新基线
    cloned_skills = await _skill_names(db, clone["id_card"])
    assert set(cloned_skills) == {"基线技能", "项目内习得"}
    assert set(cloned_skills.values()) == {None}
    # 原版冻结：档案与技能归属都不变
    assert (await client.get(f"/talent/{src['id_card']}")).json() == before
    src_skills = await _skill_names(db, src["id_card"])
    assert src_skills == {"基线技能": None, "项目内习得": pid}
    # 新成员进了人才库列表
    assert clone["id_card"] in {a["id_card"] for a in await list_talent(client)}

async def test_clone_out_without_role_falls_back_to_member(client, project, talent):
    """clone-out 的成员没在任何岗位任职时 role 为空串，简历摘要退化为「担任成员」"""
    pid = await project("未组队")
    member = await talent.make(system_prompt="x", name="无岗者")
    proj_name = (await client.get(f"/projects/{pid}")).json()["project"]["name"]

    resp = await client.post(f"/projects/{pid}/team/clone-out", json={"id_card": member["id_card"]})
    assert resp.status_code == 200, resp.text
    clone = resp.json()["agent"]
    talent.own(clone)
    exp = clone["resume"]["experiences"][0]
    assert exp["role"] == ""
    assert exp["summary"] == f"在项目「{proj_name}」担任成员"
    assert exp["project_id"] == pid and exp["project_name"] == proj_name
    assert exp["skills_gained"] == [], "该项目里没有习得技能时为空列表"
    assert clone["origin"] == f"cloned:{member['id_card']}"
    # 未指定 new_name 时由 generate_name 随机取名（不要求与原版不同，但必须有名字）
    assert clone["name"]
    assert clone["name_lang"] in {"zh", "en"}

async def test_clone_out_404s(client, project):
    """clone-out 项目不存在 → 404 项目不存在；源成员不存在 → 404 源智能体不存在"""
    r_missing_project = await client.post("/projects/nosuchproject/team/clone-out",
                                          json={"id_card": "0" * 18})
    assert r_missing_project.status_code == 404
    assert r_missing_project.json()["detail"] == "项目不存在"

    pid = await project()
    pool_before = {a["id_card"] for a in await list_talent(client)}
    r_missing_agent = await client.post(f"/projects/{pid}/team/clone-out",
                                        json={"id_card": "0" * 18})
    assert r_missing_agent.status_code == 404
    assert r_missing_agent.json()["detail"] == "源智能体不存在"
    # 失败没往人才库塞人
    assert {a["id_card"] for a in await list_talent(client)} == pool_before
