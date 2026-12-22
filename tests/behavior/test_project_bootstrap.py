"""公司创建、自动启动、回复格式与生命周期入口。"""

import uuid

import pytest

from blackboard_helpers import FakeHub, install_fake_llm, tool_response
from backend.core.controller import controller
from backend.core.project_runtime import ProjectRuntime
from backend.db.database import PROJECTS_DIR

pytestmark = pytest.mark.integration

COMPANY_REPLY = """理解：用户希望推进项目目标。
下一步：先确认目标，再安排任务。
已安排：无
需要你决定：无

```company-meta
{"understanding": "用户希望推进项目目标。", "next_steps": ["先确认目标", "再安排任务"], "assignments": [], "decisions_needed": []}
```"""


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    hub.default = COMPANY_REPLY
    install_fake_llm(monkeypatch, hub)
    return hub


@pytest.fixture
async def project(client):
    created: list[str] = []

    async def _make(name: str = "项目", description: str = "spec", **extra) -> dict:
        resp = await client.post(
            "/projects",
            json={"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": description, **extra},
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


@pytest.mark.smoke
async def test_create_returns_project_and_autostarts_with_prompts(project, client):
    """POST /projects 返回项目并自动启动，黑板已播种基础提示词与公司资料。"""
    body = await project()
    p = body["project"]
    assert "leader" not in body
    assert p["status"] == "active" and p["started"] == 1
    assert p["run_state"] == "working"

    state = (await client.get(f"/projects/{p['id']}/state")).json()
    assert state["started"] is True
    assert state["mode"] in ("sandbox", "local")
    assert "agents" not in state
    prompt_keys = {e["key"] for e in state["blackboard"]["prompts"]["entries"]}
    assert {"prompt:system", "prompt:coordinator", "prompt:company:playbook"} <= prompt_keys
    assert any(m["role"] == "assistant" for m in state["chat_history"])

    projects = (await client.get("/projects?status=all")).json()["projects"]
    assert [x["status"] for x in projects if x["id"] == p["id"]] == ["active"]


async def test_failure_leaves_no_project_row_or_directory(client, monkeypatch):
    """启动环节失败 → 500；不留下项目行与项目目录（创建是原子的）。"""
    before_names = {p.name for p in PROJECTS_DIR.iterdir()} if PROJECTS_DIR.exists() else set()
    before_ids = {p["id"] for p in (await client.get("/projects?status=all")).json()["projects"]}

    async def boom(self, service_resume=False):
        raise RuntimeError("启动失败")

    monkeypatch.setattr(ProjectRuntime, "start", boom)
    resp = await client.post("/projects", json={"name": "原子失败项目", "description": ""})
    assert resp.status_code == 500

    after_ids = {p["id"] for p in (await client.get("/projects?status=all")).json()["projects"]}
    assert after_ids == before_ids
    after_names = {p.name for p in PROJECTS_DIR.iterdir()} if PROJECTS_DIR.exists() else set()
    assert after_names == before_names


async def test_start_is_idempotent_and_unknown_is_404(project, client):
    """重复启动项目幂等返回成功；不存在项目返回 404。"""
    body = await project()
    pid = body["project"]["id"]
    first = await client.post(f"/projects/{pid}/start")
    second = await client.post(f"/projects/{pid}/start")
    assert first.status_code == second.status_code == 200
    assert first.json()["success"] is True
    missing = await client.post("/projects/不存在/start")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "项目不存在"


async def test_chat_immediately_after_create_and_meta_survives_restart(project, client):
    """创建后即可对话；公司回复四段文本与 company-meta 落库，重启运行时后仍保留。"""
    body = await project()
    pid = body["project"]["id"]
    resp = await client.post(f"/projects/{pid}/chat", json={"content": "请推进"})
    assert resp.status_code == 200, resp.text
    assert "先确认目标" in resp.json()["content"]

    history = (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]
    assistant = [m for m in history if m["role"] == "assistant"][-1]
    assert assistant["meta"]["understanding"] == "用户希望推进项目目标。"
    assert assistant["meta"]["next_steps"] == ["先确认目标", "再安排任务"]
    assert assistant["meta"]["decisions_needed"] == []
    assert "agents" not in assistant

    runtime = controller.runtimes.pop(pid)
    await runtime.stop()
    state = (await client.get(f"/projects/{pid}/state")).json()
    assistant_again = [m for m in state["chat_history"] if m["role"] == "assistant"][-1]
    assert assistant_again["meta"]["understanding"] == "用户希望推进项目目标。"
    assert any(m["content"] == "请推进" for m in state["chat_history"])


async def test_completed_project_chat_reopens_and_stop_reopen_flow(project, client, fake_llm):
    """关闭公司后发消息会恢复运行；停止进入归档，重新开启恢复 active/working。"""
    body = await project()
    pid = body["project"]["id"]
    fake_llm.script = [
        tool_response(("capability_request", {"capabilities": ["complete_project"]})),
        tool_response(("complete_project", {
            "done": "本轮完成", "outputs": [], "unfinished": [], "task_stats": {},
        })),
    ]
    await client.post(f"/projects/{pid}/chat", json={"content": "关闭公司"})
    project_row = (await client.get(f"/projects/{pid}")).json()["project"]
    assert project_row["status"] == "completed"
    assert project_row["run_state"] == "completed"

    fake_llm.script = []
    await client.post(f"/projects/{pid}/chat", json={"content": "继续工作"})
    project_row = (await client.get(f"/projects/{pid}")).json()["project"]
    assert project_row["status"] == "active"
    assert project_row["run_state"] == "working"

    stop = await client.post(f"/projects/{pid}/runtime/stop")
    assert stop.status_code == 200
    archived = (await client.get(f"/projects/{pid}")).json()["project"]
    assert archived["status"] == "archived"
    assert archived["run_state"] == "stopped"

    reopen = await client.post(f"/projects/{pid}/runtime/reopen")
    assert reopen.status_code == 200
    reopened = (await client.get(f"/projects/{pid}")).json()["project"]
    assert reopened["status"] == "active"
    assert reopened["run_state"] == "working"


async def test_removed_leader_and_team_routes_are_gone(client):
    """已移除的 Leader / 人才库 / 团队接口不再出现在路由中。"""
    from backend.main import app as fastapi_app

    paths = set(fastapi_app.openapi()["paths"])
    for needle in ("/talent", "/team", "/agents", "/leader"):
        assert not any(needle in path for path in paths), needle
    for needle in ("/runtime", "/tasks"):
        assert any(needle in path for path in paths), needle