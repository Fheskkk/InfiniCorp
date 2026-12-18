"""知识、成长与固化（离线 spec 测试）

断言全部来自代码实际行为：`knowledge_store.py` / `talent_pool.py` / `tools.py` /
`team_routes.py` 的 clone-out。
所有 DB 写入都走本文件自建的临时库（teardown 里 ``await db.close``，
aiosqlite 工作线程是非守护线程，漏关会让 pytest 进程跑完后永久挂死）。
"""
import json
import uuid
from pathlib import Path

import pytest

from backend.core.knowledge_store import KnowledgeStore
from backend.core.talent_pool import TalentPool
from backend.core.tools import (
    record_growth,
)
from backend.db.database import Database
from backend.models.knowledge import (
    Memory,
    Skill,
    SkillCategory,
)
from helpers import agent_id_by_title, assign_team, delete_project, make_draft_project

REPO = Path(__file__).resolve().parents[2]
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", "data",
              "dist", "build", ".venv", "venv", ".mypy_cache"}

# ─── 辅助（只在本文件内使用）────────────────────────────────

def backend_py_files() -> dict[str, str]:
    """backend/ 下所有 .py 的相对路径 → 源码"""
    out = {}
    for p in (REPO / "backend").rglob("*.py"):
        out[p.relative_to(REPO).as_posix()] = p.read_text(encoding="utf-8")
    return out

def backend_files_containing(token: str) -> list[str]:
    return sorted(rel for rel, src in backend_py_files().items() if token in src)

def make_skill(agent_id: str, name: str, **kw) -> Skill:
    return Skill(id=kw.pop("id", str(uuid.uuid4())), agent_id=agent_id,
                 name=name, description=kw.pop("description", f"{name} 的简介"),
                 content=kw.pop("content", f"{name} 的内容"), **kw)

def make_memory(agent_id: str, content: str, **kw) -> Memory:
    return Memory(id=kw.pop("id", str(uuid.uuid4())), agent_id=agent_id,
                  content=content, **kw)

async def column_names(db, table: str) -> list[str]:
    rows = await db.fetch_all(f"PRAGMA table_info({table})")
    return [r["name"] for r in rows]

async def table_names(db) -> set[str]:
    rows = await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {r["name"] for r in rows}

async def row_of(db, table: str, row_id: str) -> dict:
    row = await db.fetch_one(f"SELECT * FROM {table} WHERE id = ?", (row_id,))
    return dict(row) if row else {}

# ─── 夹具 ──────────────────────────────────────────────────

@pytest.fixture
async def tdb(tmp_path):
    """本文件专用的临时 SQLite 库（表结构齐备，用完关闭）"""
    db = Database(db_path=tmp_path / "s012.db")
    await db.connect()
    await db.init_tables()
    try:
        yield db
    finally:
        await db.close()

@pytest.fixture
async def store(tdb):
    return KnowledgeStore(tdb)

@pytest.fixture
async def pool(tdb):
    return TalentPool(tdb)

# ─── 枚举 ──────────────────────────────────────────

# ─── / 模型字段 ──────────────────────────────

# ─── 表结构 ─────────────────────────────────────────

# ─── 作用域语义 ─────────────────────────────────────

# ─── 相关性读取 ─────────────────────────────────────

async def test_scope_branch_and_composite_order_and_limit(tdb, store):
    """作用域分支 + 排序键 confidence*(usage_count+1) DESC + 切前 top_k

 本用例**故意传空 task**：它验证作用域与排序，与匹配无关；空 task 走不过滤路径。
 """
    card = "178289000000000021"
    await store.save_skill(make_skill(card, "基线高置信", confidence=0.9), project_id=None)
    await store.save_skill(make_skill(card, "本项目的常用技能", confidence=0.4,
                                      usage_count=2), project_id="p1")
    await store.save_skill(make_skill(card, "别的项目的技能", confidence=0.95),
                           project_id="p2")

    in_p1 = await store.get_relevant_skills(card, "", project_id="p1")
    # 复合排序键：本项目的 0.4*(2+1)=1.2 排在基线的 0.9*(0+1)=0.9 之前
    assert [s.name for s in in_p1] == ["本项目的常用技能", "基线高置信"]
    baseline = await store.get_relevant_skills(card, "", project_id=None)
    assert [s.name for s in baseline] == ["基线高置信"]
    assert (await store.get_relevant_skills(card, "", top_k=1, project_id="p1")) \
        == [in_p1[0]]
    # 别的项目既看不到 p1 也看不到 p2 的成长，只看得到基线
    assert [s.name for s in await store.get_relevant_skills(card, "", project_id="p9")] \
        == ["基线高置信"]
    assert [s.name for s in await store.get_relevant_skills(card, "", project_id="p2")] \
        == ["别的项目的技能", "基线高置信"]

async def test_memory_scope_branch_is_the_same_shape_as_skills(tdb, store):
    """记忆侧作用域三段分支（基线 / 本项目 / 别的项目）与技能侧逐字同形"""
    card = "178289000000000024"
    await store.save_memory(make_memory(card, "基线记忆"), project_id=None)
    await store.save_memory(make_memory(card, "本项目记忆"), project_id="p1")
    await store.save_memory(make_memory(card, "别的项目记忆"), project_id="p2")

    baseline = await store.get_relevant_memories(card, "", project_id=None)
    assert {m.content for m in baseline} == {"基线记忆"}
    assert {m.content for m in
            await store.get_relevant_memories(card, "", project_id="p1")} == \
        {"基线记忆", "本项目记忆"}
    # 隔离边界 = project_id：p2 只看得见自己的成长 + 基线
    assert {m.content for m in
            await store.get_relevant_memories(card, "", project_id="p2")} == \
        {"基线记忆", "别的项目记忆"}
    # 没写过成长的项目只剩基线
    assert {m.content for m in
            await store.get_relevant_memories(card, "", project_id="p9")} == {"基线记忆"}
    # 空串与 None 走同一条分支（`if project_id:` 是真值判断）
    assert {m.content for m in await store.get_relevant_memories(card, "", project_id="")} \
        == {"基线记忆"}

# ─── 作用域过滤的读接口 ─────────────────────────────

async def test_scope_filtered_reads_default_to_baseline(tdb, store):
    """默认只读基线；project_id 非空 ⇒ 基线 + 该项目成长（不串别的项目）"""
    card = "178289000000000030"
    await store.save_skill(make_skill(card, "基线", category=SkillCategory.CODING),
                           project_id=None)
    await store.save_skill(make_skill(card, "P1成长", category=SkillCategory.CODING),
                           project_id="p1")
    await store.save_skill(make_skill(card, "P2成长", category=SkillCategory.TESTING),
                           project_id="p2")
    assert {s.name for s in await store.get_skills_for_agent(card)} == {"基线"}
    assert {s.name for s in await store.get_skills_for_agent(card, project_id="p1")} == \
        {"基线", "P1成长"}
    assert {s.name for s in await store.get_skills_for_agent(
        card, "coding", project_id="p1")} == {"基线", "P1成长"}
    assert {s.name for s in await store.get_skills_for_agent(
        card, "testing", project_id="p1")} == set()
    assert len(await store.get_skills_for_agent(card, project_id="p1", limit=1)) == 1

    await store.save_memory(make_memory(card, "基线记忆"), project_id=None)
    await store.save_memory(make_memory(card, "P1记忆"), project_id="p1")
    await store.save_memory(make_memory(card, "P2记忆"), project_id="p2")
    assert {m.content for m in await store.get_memories_for_agent(card)} == {"基线记忆"}
    assert {m.content for m in await store.get_memories_for_agent(
        card, project_id="p1")} == {"基线记忆", "P1记忆"}

async def test_rest_agent_skills_are_scope_filtered(client, db):
    """GET /api/agents/{id}/skills?project_id=… 只回基线 + 该项目成长"""
    card = await agent_id_by_title(client, "开发工程师")
    base = make_skill(card, "REST 基线技能", category=SkillCategory.CODING)
    p1 = make_skill(card, "REST P1 技能", category=SkillCategory.CODING)
    p2 = make_skill(card, "REST P2 技能", category=SkillCategory.CODING)
    mem_base = make_memory(card, "REST 基线记忆")
    mem_p1 = make_memory(card, "REST P1 记忆")
    mem_p2 = make_memory(card, "REST P2 记忆")
    store = KnowledgeStore(db)
    try:
        await store.save_skill(base, project_id=None)
        await store.save_skill(p1, project_id="s012-scope-project")
        await store.save_skill(p2, project_id="s012-other-project")
        await store.save_memory(mem_base, project_id=None)
        await store.save_memory(mem_p1, project_id="s012-scope-project")
        await store.save_memory(mem_p2, project_id="s012-other-project")

        resp = await client.get(f"/agents/{card}/skills")
        body = resp.json()
        assert [s["name"] for s in body["skills"]] == [base.name]
        assert "project_id" not in body["skills"][0]   # 作用域由入参界定，不靠响应字段

        resp = await client.get(f"/agents/{card}/skills?project_id=s012-scope-project")
        body = resp.json()
        assert {s["name"] for s in body["skills"]} == {base.name, p1.name}
        assert p2.name not in {s["name"] for s in body["skills"]}

        resp = await client.get(f"/agents/{card}/memories")
        assert [m["content"] for m in resp.json()["memories"]] == [mem_base.content]
        resp = await client.get(f"/agents/{card}/memories?project_id=s012-scope-project")
        assert {m["content"] for m in resp.json()["memories"]} == \
            {mem_base.content, mem_p1.content}
    finally:
        for sid in (base.id, p1.id, p2.id):
            await db.execute("DELETE FROM skills WHERE id = ?", (sid,))
        for mid in (mem_base.id, mem_p1.id, mem_p2.id):
            await db.execute("DELETE FROM memories WHERE id = ?", (mid,))
        await db.commit()

# ─── 运行时读取点 ───────────────────────────────────

class _RecordingStore:
    """替身知识库：只实现 ContextBuilder 真的会调的那个读方法，并把入参记下来"""

    def __init__(self, skills):
        self._skills = skills
        self.calls: list[dict] = []

    async def list_skills(self, agent_id, project_id=None, limit=200):
        self.calls.append({"agent_id": agent_id, "project_id": project_id, "limit": limit})
        return list(self._skills)

def cb_source() -> str:
    return (REPO / "backend/core/context_builder.py").read_text(encoding="utf-8")

def ks_source() -> str:
    return (REPO / "backend/core/knowledge_store.py").read_text(encoding="utf-8")

def make_builder(store, agent_id, project_id=None, system_prompt="你是开发"):
    from backend.core.context_builder import ContextBuilder
    return ContextBuilder(system_prompt=system_prompt, knowledge_store=store,
                          agent_id=agent_id, project_id=project_id)

def menu_of(prefix: str) -> list[str]:
    """从稳定前缀里取出知识菜单那段（最后一个 ## 段落）"""
    assert "## 【知识菜单】" in prefix, prefix
    tail = prefix.split("## 【知识菜单】\n", 1)[1]
    return tail.splitlines()

# ─── list_skills（知识菜单专用的读路径）──────────────

# ─── save = INSERT OR REPLACE ───────────────────────

# ─── 唯一生产写入者 ────────────────────────────────

async def test_record_growth_writes_project_scope(tdb, store, pool):
    """learn_skill→save_skill(project_id)、remember→save_memory(project_id)"""
    agent = await pool.generate(system_prompt="你是开发")
    out = await record_growth(store, "p1", agent.id_card, "learn_skill",
                              {"name": "异步编排", "content": "用 asyncio.gather",
                               "category": "coding"})
    assert json.loads(out) == {"success": True, "learned": "异步编排"}
    rows = await tdb.fetch_all("SELECT * FROM skills WHERE agent_id=?", (agent.id_card,))
    assert len(rows) == 1 and rows[0]["project_id"] == "p1"
    assert rows[0]["category"] == "coding"

    out = await record_growth(store, "p1", agent.id_card, "remember",
                              {"content": "评审要求全绿", "category": "lesson",
                               "importance": 0.9})
    assert json.loads(out) == {"success": True, "remembered": True}
    mrows = await tdb.fetch_all("SELECT * FROM memories WHERE agent_id=?", (agent.id_card,))
    assert len(mrows) == 1 and mrows[0]["project_id"] == "p1"
    assert mrows[0]["importance"] == 0.9 and mrows[0]["source"] == "p1"

# ─── 成长行的固定取值 ──────────────────────────────

# ─── 删除能力 ─────────────────────────────────────

# ─── clone 复制/重新生成什么 ───────────────────────

# ─── 项目经历与习得技能 ────────────────────────────

async def test_clone_out_route_passes_real_project_and_role(client, db):
    """POST /team/clone-out 用真实项目名与岗位写简历，并把成长固化进新智能体"""
    pid = await make_draft_project(client, name="复制出")
    card = await agent_id_by_title(client, "开发工程师")
    growth = make_skill(card, "clone-out 成长技能")
    store = KnowledgeStore(db)
    clone_card = ""
    try:
        await client.post(f"/projects/{pid}/team/positions",
                          json={"title": "开发工程师", "responsibility": "实现"})
        await assign_team(client, pid, {"开发工程师": card})
        await store.save_skill(growth, project_id=pid)

        resp = await client.post(f"/projects/{pid}/team/clone-out", json={"id_card": card})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["success"] is True
        clone_card = body["agent"]["id_card"]
        assert clone_card and clone_card != card
        assert body["agent"]["origin"] == f"cloned:{card}"

        exp = body["agent"]["resume"]["experiences"][-1]
        assert exp["project_id"] == pid
        assert exp["project_name"].startswith("复制出")   # 真实项目名，不是 pid（对照组）
        assert exp["role"] == "开发工程师"                    # 岗位来自本项目的岗位分配
        assert "clone-out 成长技能" in exp["skills_gained"]

        rows = await db.fetch_all(
            "SELECT project_id, name FROM skills WHERE agent_id = ?", (clone_card,))
        assert growth.name in {r["name"] for r in rows}
        assert all(r["project_id"] is None for r in rows)     # 固化后全是基线
        # 原版冻结：那条成长仍留在源智能体名下、作用域不变
        src_row = await db.fetch_one("SELECT project_id FROM skills WHERE id = ?", (growth.id,))
        assert src_row["project_id"] == pid

        missing = await client.post("/projects/no-such-project-zzz/team/clone-out",
                                    json={"id_card": card})
        assert missing.status_code == 404
        assert missing.json()["detail"] == "项目不存在"
    finally:
        if clone_card:
            await db.execute("DELETE FROM skills WHERE agent_id = ?", (clone_card,))
            await db.execute("DELETE FROM memories WHERE agent_id = ?", (clone_card,))
            await db.execute("DELETE FROM agents WHERE id_card = ?", (clone_card,))
        await db.execute("DELETE FROM skills WHERE id = ?", (growth.id,))
        await db.commit()
        await delete_project(client, pid)

async def test_talent_clone_route_resolves_project_name_and_role(client, db):
    """/api/talent/{id}/clone 带 project_id 时写真实项目名与岗位；项目不存在 ⇒ 404"""
    pid = await make_draft_project(client, name="人才库克隆")
    card = await agent_id_by_title(client, "开发工程师")
    growth = make_skill(card, "talent-clone 成长技能")
    store = KnowledgeStore(db)
    clone_card = ""
    try:
        await client.post(f"/projects/{pid}/team/positions",
                          json={"title": "开发工程师", "responsibility": "实现"})
        await assign_team(client, pid, {"开发工程师": card})
        await store.save_skill(growth, project_id=pid)

        resp = await client.post(f"/talent/{card}/clone", json={"project_id": pid})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        clone_card = body["id_card"]
        assert clone_card and clone_card != card

        exp = body["resume"]["experiences"][-1]
        assert exp["project_id"] == pid
        assert exp["project_name"].startswith("人才库克隆")   # 真实项目名，不是 pid
        assert exp["role"] == "开发工程师"                        # 岗位来自本项目的岗位分配
        assert "talent-clone 成长技能" in exp["skills_gained"]

        missing = await client.post(f"/talent/{card}/clone",
                                    json={"project_id": "no-such-project-zzz"})
        assert missing.status_code == 404
        assert missing.json()["detail"] == "项目不存在"
    finally:
        if clone_card:
            await db.execute("DELETE FROM skills WHERE agent_id = ?", (clone_card,))
            await db.execute("DELETE FROM memories WHERE agent_id = ?", (clone_card,))
            await db.execute("DELETE FROM agents WHERE id_card = ?", (clone_card,))
        await db.execute("DELETE FROM skills WHERE id = ?", (growth.id,))
        await db.commit()
        await delete_project(client, pid)
