"""测试公共辅助函数（只放构造/清理/查询样板，断言留在测试里）。"""
import uuid


async def make_draft_project(client, name: str = "测试项目", **extra) -> str:
    """建一个项目并返回 project_id（调用方负责删除）。"""
    payload = {"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": "spec 测试项目", **extra}
    resp = await client.post("/projects", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["project"]["id"]


async def delete_project(client, project_id: str) -> None:
    await client.delete(f"/projects/{project_id}")


async def start_project(client, project_id: str) -> dict:
    """启动项目，返回 /start 响应体（离线测试下断言由调用方做）。"""
    resp = await client.post(f"/projects/{project_id}/start")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def insert_project_row(db, project_id: str, name: str = "行内项目",
                             status: str = "active") -> str:
    """直接往 projects 表插一行，供不经 HTTP 的单元测试满足外键。"""
    await db.execute(
        "INSERT OR IGNORE INTO projects (id, name, status) VALUES (?, ?, ?)",
        (project_id, name, status),
    )
    await db.commit()
    return project_id