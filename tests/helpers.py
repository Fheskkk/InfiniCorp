"""测试公共辅助函数

tests/conftest.py 会把 tests/ 加入 sys.path，测试文件用 `from helpers import ...` 取用。
这里只放"构造/清理/查询"样板，断言留在测试里，保证每条 spec 用例可读。

字段来源（与代码一致，勿凭文档臆造）：
- GET /api/talent 返回的每一项是 AgentProfile.to_summary()：
  {id_card, name, avatar, title, summary, tags, origin}
  其中 title 即工种名（产品经理 / 规划师 / 架构师 / 设计师 / 开发工程师 / 评审官 …）
- GET /api/projects/{id}/team 返回 {positions, team_ready}
  positions 每项含 {id, title, position_order, assigned_agent_card, ...}
"""
import uuid


async def make_draft_project(client, name: str = "测试项目", **extra) -> str:
    """建一个 draft 项目，返回 project_id（调用方负责删除）"""
    payload = {"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": "spec 测试项目", **extra}
    resp = await client.post("/projects", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["project"]["id"]


async def delete_project(client, project_id: str) -> None:
    await client.delete(f"/projects/{project_id}")


async def list_talent(client) -> list[dict]:
    resp = await client.get("/talent")
    assert resp.status_code == 200, resp.text
    return resp.json()["agents"]


async def agent_id_by_title(client, title: str) -> str:
    """按工种名取人才库里第一个匹配成员的身份证号"""
    agents = await list_talent(client)
    assert agents, "人才库为空，播种未生效"
    for a in agents:
        if a["title"] == title:
            return a["id_card"]
    raise AssertionError(
        f"人才库里没有工种「{title}」，实际工种: {sorted({a['title'] for a in agents})}"
    )


async def positions(client, project_id: str) -> list[dict]:
    resp = await client.get(f"/projects/{project_id}/team")
    assert resp.status_code == 200, resp.text
    return resp.json()["positions"]


async def position_by_title(client, project_id: str, title: str) -> dict:
    """取项目岗位框架里某个预置岗位"""
    ps = await positions(client, project_id)
    for p in ps:
        if p["title"] == title:
            return p
    raise AssertionError(f"岗位「{title}」不存在，实际: {[p['title'] for p in ps]}")


async def assign_team(client, project_id: str, mapping: dict[str, str]) -> None:
    """把人才库成员按岗位名分配上去：mapping = {岗位名: 身份证号}"""
    for title, id_card in mapping.items():
        pos = await position_by_title(client, project_id, title)
        resp = await client.post(
            f"/projects/{project_id}/team/positions/{pos['id']}/assign",
            json={"id_card": id_card},
        )
        assert resp.status_code == 200, resp.text


async def start_project(client, project_id: str) -> dict:
    """启动项目，返回 /start 响应体（离线测试下断言由调用方做）"""
    resp = await client.post(f"/projects/{project_id}/start")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def insert_project_row(db, project_id: str, name: str = "行内项目",
                             status: str = "draft") -> str:
    """直接往 projects 表插一行，供不经 HTTP 的单元测试满足外键。

    blackboard_entries.project_id 有 FK → projects(id) ON DELETE CASCADE，
    所以任何要落黑板库的测试都得先有这一行。
    """
    await db.execute(
        "INSERT OR IGNORE INTO projects (id, name, status) VALUES (?, ?, ?)",
        (project_id, name, status),
    )
    await db.commit()
    return project_id
