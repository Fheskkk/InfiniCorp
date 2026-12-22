"""REST API：路由集合、CORS、错误结构与静态资源兜底。"""

import re
from pathlib import Path

import pytest

from backend.core.controller import controller

ROOT = Path(__file__).resolve().parent.parent.parent
FALLBACK = "/{full_path:path}"


def flatten(app) -> list:
    out = []
    for r in app.routes:
        if type(r).__name__ == "_IncludedRouter":
            out.extend(r.original_router.routes)
        else:
            out.append(r)
    return out


def test_allowlist_regex_accepts_loopback_and_rfc1918_only(app):
    """CORS 白名单只接受本机与私网来源。"""
    mw = [m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware"]
    assert len(mw) == 1
    pattern = mw[0].kwargs["allow_origin_regex"]
    accepted = [
        "http://localhost", "http://localhost:5174", "https://localhost:8800",
        "http://127.0.0.1", "http://127.0.0.1:8000", "http://[::1]:5174",
        "http://10.0.0.5", "http://172.16.0.1:8800", "http://192.168.1.20:8000",
    ]
    rejected = [
        "http://evil.example", "https://evil.example", "http://192.168.1.1.evil.example",
        "http://172.15.0.1", "http://172.32.0.1", "http://100.64.0.1",
        "http://infinicorp.test", "//localhost", "localhost",
    ]
    assert [o for o in accepted if not re.fullmatch(pattern, o)] == []
    assert [o for o in rejected if re.fullmatch(pattern, o)] == []


async def test_preflight_and_simple_request_cors_headers(client):
    """白名单内预检/简单请求反射 Origin 且不带凭据；白名单外预检 400。"""
    origin = "http://localhost:5174"
    r = await client.options(
        "/projects", headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == origin
    assert r.headers["access-control-allow-methods"] == "DELETE, GET, HEAD, OPTIONS, PATCH, POST, PUT"
    assert "access-control-allow-credentials" not in r.headers

    simple = await client.get("/projects", headers={"Origin": origin})
    assert simple.status_code == 200
    assert simple.headers["access-control-allow-origin"] == origin
    assert "vary" in simple.headers

    rejected = await client.options(
        "/projects",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert rejected.status_code == 400
    assert "access-control-allow-origin" not in rejected.headers


def test_route_surface_is_current(app):
    """路由包含项目/运行/任务/资源/模型与内部接口，不再有人才库/团队/Leader/宿主桥接口。"""
    paths = set(app.openapi()["paths"])
    assert "/api/health" in paths
    assert "/api/projects" in paths
    assert "/api/projects/{project_id}/runtime" in paths
    assert "/api/projects/{project_id}/runtime/pause" in paths
    assert "/api/projects/{project_id}/runtime/resume" in paths
    assert "/api/projects/{project_id}/runtime/stop" in paths
    assert "/api/projects/{project_id}/runtime/reopen" in paths
    assert "/api/projects/{project_id}/runtime/budget" in paths
    assert "/api/projects/{project_id}/tasks" in paths
    assert "/api/projects/{project_id}/resources" in paths
    assert "/api/projects/{project_id}/executions/{execution_id}/retry" in paths
    for removed in (
        "/api/talent", "/team", "/agents", "/leader", "/internal/host",
        "/api/agents/{agent_id}/skills", "/api/agents/{agent_id}/memories",
    ):
        assert not any(removed in path for path in paths), removed
    route_paths = {getattr(route, "path", "") for route in flatten(app)}
    assert any(path.startswith("/ws/") for path in route_paths)


async def test_health_and_active_runtimes_counter(client, db):
    """健康检查返回两键；active_runtimes 跟随宿主运行中项目数量变化。"""
    resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"status", "active_runtimes"}
    assert body["status"] == "ok"
    assert body["active_runtimes"] == len(controller.runtimes)

    created = await client.post(
        "/projects", json={"name": "计数项目-健康", "description": "spec"},
    )
    pid = created.json()["project"]["id"]
    try:
        assert (await client.get("/health")).json()["active_runtimes"] == len(controller.runtimes)
        rt = controller.runtimes.pop(pid)
        await rt.stop()
        await controller.stop_project(pid)
    finally:
        await client.delete(f"/projects/{pid}")
    assert pid not in controller.runtimes


async def test_error_shapes_string_detail_vs_validation_array(client, make_project):
    """业务错误 detail 为字符串；请求体校验错误 detail 为数组。"""
    missing = await client.get("/projects/从未存在")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "项目不存在"}

    bad = await client.post("/projects", json={"name": ""})
    assert bad.status_code == 422
    assert isinstance(bad.json()["detail"], list)

    created = await make_project("错误形状")
    empty_chat = await client.post(f"/projects/{created}/chat", json={"content": "  "})
    assert empty_chat.status_code == 400
    assert isinstance(empty_chat.json()["detail"], str)

    unknown_chat = await client.post("/projects/不存在项目/chat", json={"content": "hi"})
    assert unknown_chat.status_code in (400, 404)
    assert isinstance(unknown_chat.json()["detail"], str)


async def test_state_blackboard_and_entry_endpoints(client, make_project):
    """状态骨架、黑板视图与条目详情接口形状；缺失条目返回 404。"""
    skeleton = (await client.get("/projects/从未存在的项目/state")).json()
    assert skeleton == {
        "started": False, "mode": "none", "blackboard": {}, "chat_history": [],
    }

    pid = await make_project("查询形状")
    state = (await client.get(f"/projects/{pid}/state")).json()
    assert "agents" not in state
    assert set(state["blackboard"]) == {
        "prompts", "tasks", "outputs", "facts",
        "artifacts", "failures", "claims", "delivery",
    }
    blackboard = (await client.get(f"/projects/{pid}/blackboard")).json()["blackboard"]
    assert blackboard == state["blackboard"]
    missing_entry = await client.get(f"/projects/{pid}/blackboard/entry/999999")
    assert missing_entry.status_code == 404
    assert missing_entry.json() == {"detail": "条目不存在"}

    runtime = (await client.get(f"/projects/{pid}/runtime")).json()
    assert set(runtime) == {"state", "budget"}
    tasks = (await client.get(f"/projects/{pid}/tasks")).json()
    assert set(tasks) == {"tasks"}


async def test_sandbox_stop_unknown_and_archive_routes(client, make_project):
    """sandbox/stop 即使无运行时也成功；未知项目 404；归档/恢复接口可用。"""
    missing = await client.post("/projects/从未存在/sandbox/stop")
    assert missing.status_code == 404
    pid = await make_project("归档路由")
    assert (await client.post(f"/projects/{pid}/sandbox/stop")).status_code == 200
    archived = await client.post(f"/projects/{pid}/archive")
    assert archived.status_code == 200
    assert archived.json()["project"]["status"] == "archived"
    restored = await client.post(f"/projects/{pid}/restore")
    assert restored.status_code == 200
    assert restored.json()["project"]["status"] == "active"


async def test_static_fallback_when_dist_exists(client, app):
    """有前端构建产物时未知路径返回 index.html，未知写方法 405。"""
    dist = ROOT / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("前端尚未构建")
    resp = await client.get("/some-client-route")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    write = await client.post("/some-client-route", json={})
    assert write.status_code == 405