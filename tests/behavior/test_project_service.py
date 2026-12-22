"""项目容器内运行时服务。"""
import asyncio
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from blackboard_helpers import (
    COMPANY_REPLY, FakeHub, install_fake_llm, seed_project, tool_response, wait_for,
)
from backend.core.activity_log import ActivityLog
from backend.core.blackboard import Blackboard
from backend.core.project_service import ProjectService, create_project_service_app

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = FakeHub()
    install_fake_llm(monkeypatch, hub)
    return hub


async def test_container_mode_uses_project_store_without_docker(tmp_path, monkeypatch):
    """项目服务从项目库启动，不创建嵌套 Docker 沙箱，也不依赖全局库。"""
    async def forbidden_start(self):
        raise AssertionError("容器内项目服务不应再次启动 Docker")

    monkeypatch.setattr("backend.core.sandbox_runtime.SandboxRuntime.start", forbidden_start)
    await seed_project(tmp_path)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        assert service.runtime.mode == "container"
        assert service.runtime.blackboard.db is service.store.db
        assert service.runtime.tool_registry.project_manager.db is service.store.db
        assert service.runtime.program is not None
        assert not (tmp_path / "projects.db").exists()
    finally:
        await service.stop()


async def test_user_chat_persists_only_in_project(tmp_path):
    """用户消息与公司回复写入项目库，活动日志记录协调步骤。"""
    await seed_project(tmp_path)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        result = await service.chat("请推进项目")
        assert result["content"]
        history = service.runtime.get_chat_history()
        assert [m["role"] for m in history] == ["user", "assistant"]
        conversations = await service.store.db.fetch_all("SELECT * FROM conversations")
        assert len(conversations) == 2
        assert all(row["project_id"] == "project-a" for row in conversations)
        assert all("agent_id" not in row for row in conversations)
        logs = await ActivityLog(service.store.db).list_for_project("project-a")
        assert any(row["type"] == "context_read" for row in logs)
        assert not (tmp_path / "projects.db").exists()
    finally:
        await service.stop()


async def test_tools_write_workspace_events_and_project_tool_log(tmp_path, fake_llm):
    """工具直接写项目 workspace，并产生事件与项目工具日志。"""
    await seed_project(tmp_path)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        events = service.subscribe()
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_write"]})),
            tool_response(("file_write", {"path": "output/result.txt", "content": "真实产物"})),
            COMPANY_REPLY,
        ]
        await service.chat("写入产物")
        assert (
            service.store.workspace_dir / "output" / "result.txt"
        ).read_text(encoding="utf-8") == "真实产物"
        tools = await service.store.db.fetch_all("SELECT * FROM tool_calls")
        assert len(tools) == 1
        assert tools[0]["tool_name"] == "file_write"
        assert tools[0]["execution_id"]
        messages = []
        while not events.empty():
            messages.append(events.get_nowait())
        assert any(m["type"] == "tool_call_start" for m in messages)
        assert any(m["type"] == "tool_call_done" for m in messages)
        assert not any("agent_id" in json.dumps(m) for m in messages)
        service.unsubscribe(events)
    finally:
        await service.stop()


async def test_task_executes_inside_project(tmp_path):
    """任务尝试、产出与黑板 artifacts 均在项目内完成。"""
    await seed_project(tmp_path)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        published = await service.runtime.program.tasks.publish(
            title="实现功能", description="完成一个功能", source="model",
        )
        task_id = published["task"]["id"]

        async def finished_task():
            current = await service.runtime.program.tasks.get(task_id)
            artifacts = await Blackboard("project-a", service.store.db).read(block="artifacts")
            active = await service.store.db.fetch_one(
                "SELECT COUNT(*) AS n FROM work_executions "
                "WHERE status IN ('queued', 'running')"
            )
            if (
                current["status"] == "delivered" and artifacts
                and active and active["n"] == 0
            ):
                return current, artifacts
            return None

        task, artifacts = await wait_for(finished_task)
        attempts = await service.runtime.program.tasks.detail(task_id)
        assert len(attempts["attempts"]) == 1
        assert attempts["attempts"][0]["status"] == "succeeded"
        assert len(artifacts) == 1
        logs = await ActivityLog(service.store.db).list_for_project("project-a")
        assert any(row["type"] == "task_output" and row["result"] == "success" for row in logs)
    finally:
        await service.stop()


async def test_internal_http_commands_and_queries(tmp_path):
    """内部 HTTP 接口提供项目命令与状态查询，不再暴露智能体/团队接口。"""
    await seed_project(tmp_path)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        app = create_project_service_app(service)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://project.internal"
        ) as client:
            health = await client.get("/internal/health")
            assert health.status_code == 200
            assert health.json()["project_id"] == "project-a"
            assert health.json()["mode"] == "container"
            assert health.json()["run_state"] == "working"
            chat = await client.post("/internal/chat", json={"content": "你好"})
            assert chat.status_code == 200
            assert chat.json()["content"]
            for path, key in (
                ("/internal/project", "project"),
                ("/internal/runtime", "state"),
                ("/internal/chat/history", "messages"),
                ("/internal/tasks", "tasks"),
                ("/internal/blackboard", "blackboard"),
                ("/internal/activity", "items"),
            ):
                response = await client.get(path)
                assert response.status_code == 200, (path, response.text)
                assert key in response.json()
            assert (await client.get("/internal/project")).json()["project"]["id"] == "project-a"
            state = (await client.get("/internal/state")).json()
            assert "agents" not in state
            for old in ("/internal/agents", "/internal/team"):
                assert (await client.get(old)).status_code == 404
    finally:
        await service.stop()


async def test_event_subscription_and_websocket_route(tmp_path):
    """项目事件统一发布，内部 WebSocket 端点存在。"""
    await seed_project(tmp_path)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        app = create_project_service_app(service)
        assert any(getattr(route, "path", None) == "/internal/events" for route in app.routes)
        events = service.subscribe()
        await service.chat("发事件")
        await asyncio.sleep(0)
        messages = []
        while not events.empty():
            messages.append(events.get_nowait())
        assert any(m["type"] == "chat" and m["data"]["role"] == "user" for m in messages)
        assert any(m["type"] == "chat" and m["data"]["role"] == "assistant" for m in messages)
        assert not any("agent_id" in json.dumps(m) for m in messages)
        service.unsubscribe(events)
    finally:
        await service.stop()


async def test_stop_and_recreate_service_preserves_project(tmp_path):
    """项目服务重建不丢对话、黑板任务与日志。"""
    await seed_project(tmp_path)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    await first.chat("跨重建保留")
    published = await first.runtime.program.tasks.publish(
        title="保留任务", source="model",
    )
    task_id = published["task"]["id"]

    async def delivered():
        task = await first.runtime.program.tasks.get(task_id)
        return task if task["status"] == "delivered" else None

    await wait_for(delivered)
    await Blackboard("project-a", first.store.db).write("facts", "保留事实", "事实摘要")
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        assert any(m["content"] == "跨重建保留" for m in second.runtime.get_chat_history())
        restored = await second.runtime.program.tasks.get(task_id)
        assert restored["title"] == "保留任务"
        assert restored["status"] == "delivered"
        facts = await Blackboard("project-a", second.store.db).read(key="保留事实")
        assert len(facts) == 1
        logs = await ActivityLog(second.store.db).list_for_project("project-a")
        assert any(row["type"] == "service_resumed" for row in logs)
    finally:
        await second.stop()


class _FakeContainerManager:
    """假容器管理器：不碰 Docker，只把端口映射指向测试里的本地 HTTP 服务。"""

    def __init__(self, service_url: str):
        self.service_url = service_url

    async def ensure(self, project_id: str):
        return None

    def status(self, project_id: str) -> dict:
        return {"service_url": self.service_url}

    async def stop(self, project_id: str):
        return None

    async def remove(self, project_id: str):
        return None


async def test_runtime_polling_opens_new_connection_after_idle(db, data_root):
    """宿主读取运行状态的连接闲置超过 1 秒就换新连接，避免撞上容器关闭空闲连接而偶发 500。"""
    from backend.core.project_manager import get_project_manager
    from backend.core.project_service_manager import ProjectServiceManager

    runtime_client_ports: list[int] = []
    runtime_payload = json.dumps({
        "state": "working",
        "budget": {"date": "2026-12-17", "used": 0, "limit": 10000},
    }).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/internal/runtime":
                runtime_client_ports.append(self.client_address[1])
            body = runtime_payload
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    pid = f"poll-{uuid.uuid4().hex[:6]}"
    pm = await get_project_manager()
    await pm.create_containerized_project(pid, "运行状态轮询项目", "")
    fake_containers = _FakeContainerManager(f"http://127.0.0.1:{port}")
    manager = ProjectServiceManager(
        data_root=data_root,
        use_docker=True,
        container_manager_factory=lambda _root: fake_containers,
    )
    try:
        first = await manager.get_runtime_info(pid)
        assert first["state"] == "working"
        await asyncio.sleep(1.2)
        second = await manager.get_runtime_info(pid)
        assert second["state"] == "working"
        assert len(set(runtime_client_ports)) == 2, (
            f"闲置 1.2 秒后的运行状态读取应当换用新连接；实际：{runtime_client_ports}"
        )
    finally:
        await manager._stop_transport(pid)
        await asyncio.sleep(0)
        await db.execute("DELETE FROM projects WHERE id = ?", (pid,))
        await db.commit()
        server.shutdown()
        server.server_close()


async def test_concurrent_first_access_opened_only_once(db, data_root, monkeypatch):
    """页面同时发出多个请求打开同一容器项目时，只连一次项目服务，同一条聊天只显示一次。"""
    import websockets
    from backend.core.project_manager import get_project_manager
    from backend.core.project_service_manager import ProjectServiceManager

    class _SlowContainerManager:
        async def ensure(self, project_id: str):
            await asyncio.sleep(0.05)

        def status(self, project_id: str) -> dict:
            return {"service_url": "http://127.0.0.1:1"}

        async def stop(self, project_id: str):
            return None

        async def remove(self, project_id: str):
            return None

    class _FakeSocket:
        def __init__(self, queue: asyncio.Queue):
            self.queue = queue

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self.queue.get()

    opened: list[asyncio.Queue] = []

    def fake_connect(url: str):
        queue: asyncio.Queue = asyncio.Queue()
        opened.append(queue)
        return _FakeSocket(queue)

    async def noop_wait_ready(client, timeout: float = 30.0):
        return None

    monkeypatch.setattr(websockets, "connect", fake_connect)
    monkeypatch.setattr(ProjectServiceManager, "_wait_ready", staticmethod(noop_wait_ready))

    pid = f"dup-{uuid.uuid4().hex[:6]}"
    pm = await get_project_manager()
    await pm.create_containerized_project(pid, "并发打开项目", "")
    broadcasts: list[dict] = []
    manager = ProjectServiceManager(
        data_root=data_root,
        use_docker=True,
        container_manager_factory=lambda _root: _SlowContainerManager(),
    )

    async def record(project_id: str, message: dict):
        if project_id == pid:
            broadcasts.append(message)

    manager.set_ws_broadcast(record)
    try:
        await asyncio.gather(*(manager.ensure_started(pid) for _ in range(3)))
        await asyncio.sleep(0)
        assert len(opened) == 1, f"并发首次打开只应建立一条事件连接，实际 {len(opened)}"
        event = {"type": "chat", "data": {"id": "m1", "content": "你好"}}
        for queue in opened:
            queue.put_nowait(json.dumps(event, ensure_ascii=False))
        await asyncio.sleep(0.05)
        chat_events = [m for m in broadcasts if m.get("type") == "chat"]
        assert len(chat_events) == 1, f"同一条聊天事件只应推送一次：{chat_events}"
    finally:
        await manager._stop_transport(pid)
        await asyncio.sleep(0)
        await db.execute("DELETE FROM projects WHERE id = ?", (pid,))
        await db.commit()

async def test_connection_recovers_after_container_port_changes(db, data_root):
    """容器重启换了宿主端口后，首次读取状态会自动重新发现地址并恢复，不需要重启主服务。"""
    from backend.core.project_manager import get_project_manager
    from backend.core.project_service_manager import ProjectServiceManager

    ports: list[tuple[str, int]] = []

    def make_handler(tag: str):
        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path == "/internal/state":
                    ports.append((tag, self.client_address[1]))
                body = json.dumps({
                    "started": True, "mode": "container",
                    "blackboard": {}, "chat_history": [],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def log_message(self, *args):
                pass
        return _Handler

    server_one = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("old"))
    server_two = ThreadingHTTPServer(("127.0.0.1", 0), make_handler("new"))
    threading.Thread(target=server_one.serve_forever, daemon=True).start()
    threading.Thread(target=server_two.serve_forever, daemon=True).start()

    class _MovingContainerManager:
        service_url = f"http://127.0.0.1:{server_one.server_address[1]}"

        async def ensure(self, project_id: str):
            return None

        def status(self, project_id: str) -> dict:
            return {"service_url": self.service_url}

        async def stop(self, project_id: str):
            return None

        async def remove(self, project_id: str):
            return None

    fake = _MovingContainerManager()
    pid = f"move-{uuid.uuid4().hex[:6]}"
    pm = await get_project_manager()
    await pm.create_containerized_project(pid, "端口变化项目", "")
    manager = ProjectServiceManager(
        data_root=data_root, use_docker=True,
        container_manager_factory=lambda _root: fake,
    )
    try:
        first = await manager.get_state(pid)
        assert first["started"] is True
        assert [tag for tag, _ in ports] == ["old"]

        server_one.shutdown()
        server_one.server_close()
        fake.service_url = f"http://127.0.0.1:{server_two.server_address[1]}"
        second = await manager.get_state(pid)
        assert second["started"] is True
        assert [tag for tag, _ in ports] == ["old", "new"]
    finally:
        await manager._stop_transport(pid)
        await asyncio.sleep(0)
        await db.execute("DELETE FROM projects WHERE id = ?", (pid,))
        await db.commit()
        server_two.shutdown()
        server_two.server_close()
