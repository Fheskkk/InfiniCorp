"""项目容器内运行时服务"""
import asyncio
import json
import threading
import time
import uuid
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

import backend.core.project_runtime as pr_mod
from backend.core.activity_log import ActivityLog
from backend.core.blackboard import Blackboard
from backend.core.position_manager import PositionManager
from backend.core.project_service import ProjectService, create_project_service_app
from backend.core.project_store import ProjectStore
from backend.core.task_manager import TaskManager
from backend.models.agent_profile import AgentProfile

pytestmark = pytest.mark.integration

LEADER_ID = "123456789012345678"
MEMBER_ID = "223456789012345678"
LEADER_REPLY = """理解：推进项目。
下一步：继续。
已安排：无
需要你决定：无"""


class _FakeHub:
    def __init__(self):
        self.script = []
        self.default = LEADER_REPLY
        self.calls = []

    def __call__(self, model=None):
        return _FakeClient(self)


class _FakeClient:
    def __init__(self, hub):
        self.hub = hub
        self.model = "fake"

    async def _reply(self):
        return self.hub.script.pop(0) if self.hub.script else self.hub.default

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"method": "chat", "messages": messages})
        return await self._reply()

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        yield await self._reply()

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        self.hub.calls.append({"method": "chat_with_tools", "messages": messages})
        return await self._reply()


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    hub = _FakeHub()
    monkeypatch.setattr(pr_mod, "LLMClient", hub)
    monkeypatch.delenv("INFINICORP_DISABLE_LLM", raising=False)
    return hub


def tool_response(*calls):
    return {
        "tool_calls": [
            {
                "id": f"call-{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": arguments,
                    "_raw_arguments": json.dumps(arguments, ensure_ascii=False),
                },
            }
            for name, arguments in calls
        ],
        "content": "",
    }


async def _seed(tmp_path, with_member=False):
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.initialize(name="容器项目", leader_id_card=LEADER_ID)
    await store.save_agent_snapshot(AgentProfile(
        id_card=LEADER_ID, name="Leader", system_prompt="负责", is_leader=True,
    ))
    positions = PositionManager(store.db)
    await positions.create_leader_position("project-a", LEADER_ID)
    if with_member:
        await store.save_agent_snapshot(AgentProfile(
            id_card=MEMBER_ID, name="开发", system_prompt="执行开发任务",
        ))
        created = await positions.create_position("project-a", "开发工程师", "实现项目功能")
        hired = await positions.hire_member(
            "project-a", created["position"]["id"], MEMBER_ID,
        )
        assert hired["success"], hired
    await store.close()


@asynccontextmanager
async def _running(tmp_path, with_member=False):
    await _seed(tmp_path, with_member=with_member)
    service = ProjectService("project-a", data_root=tmp_path)
    await service.start()
    try:
        yield service
    finally:
        await service.stop()


async def _wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(0.01)
    raise AssertionError("等待条件超时")


async def _member_position(service):
    row = await service.store.db.fetch_one(
        "SELECT id FROM project_positions WHERE project_id = ? AND title = '开发工程师'",
        ("project-a",),
    )
    return row["id"]


async def test_container_mode_uses_project_store_without_docker(tmp_path, monkeypatch):
    """项目服务从项目库启动 Leader 与成员，不创建嵌套 Docker 沙箱"""
    async def forbidden_start(self):
        raise AssertionError("容器内项目服务不应再次启动 Docker")

    monkeypatch.setattr("backend.core.sandbox_runtime.SandboxRuntime.start", forbidden_start)
    async with _running(tmp_path, with_member=True) as service:
        assert service.runtime.mode == "container"
        assert service.runtime.leader.id == LEADER_ID
        assert set(service.runtime.agent_profiles) == {LEADER_ID, MEMBER_ID}
        assert service.runtime.blackboard.db is service.store.db
        assert service.runtime.tool_registry.project_manager.db is service.store.db
        assert not (tmp_path / "projects.db").exists()


async def test_user_chat_persists_only_in_project(tmp_path):
    """用户只与 Leader 对话，消息和轮次写入项目库"""
    async with _running(tmp_path) as service:
        result = await service.chat("请推进项目")
        assert result["results"][LEADER_ID]
        history = service.runtime.get_chat_history()
        assert [(m["role"], m["agent_id"]) for m in history] == [
            ("user", None), ("assistant", LEADER_ID),
        ]
        conversations = await service.store.db.fetch_all("SELECT * FROM conversations")
        assert len(conversations) == 2
        assert all(row["project_id"] == "project-a" for row in conversations)
        logs = await ActivityLog(service.store.db).list_for_project("project-a")
        assert any(row["type"] == "context_read" for row in logs)
        assert not (tmp_path / "projects.db").exists()


async def test_tools_write_workspace_events_and_project_tool_log(tmp_path, fake_llm):
    """Leader 工具直接写项目 workspace，并产生事件与项目工具日志"""
    async with _running(tmp_path) as service:
        events = service.subscribe()
        fake_llm.script = [
            tool_response(("capability_request", {"capabilities": ["file_write"]})),
            tool_response(("file_write", {"path": "output/result.txt", "content": "真实产物"})),
            LEADER_REPLY,
        ]
        await service.chat("写入产物")
        assert (service.store.workspace_dir / "output" / "result.txt").read_text(encoding="utf-8") == "真实产物"
        tools = await service.store.db.fetch_all("SELECT * FROM tool_calls")
        assert len(tools) == 1
        assert tools[0]["tool_name"] == "file_write"
        messages = []
        while not events.empty():
            messages.append(events.get_nowait())
        assert any(m["type"] == "tool_call_start" for m in messages)
        assert any(m["type"] == "tool_call_done" for m in messages)
        service.unsubscribe(events)


async def test_member_task_executes_inside_project(tmp_path):
    """成员任务尝试、产出与黑板 artifacts 均在项目内完成"""
    async with _running(tmp_path, with_member=True) as service:
        dispatched = await service.runtime.execution_engine.blackboard_tasks.publish(
            title="实现功能", description="完成一个功能", position_id=await _member_position(service),
        )
        task_id = dispatched["task"]["id"]
        async def finished_task():
            current = await service.runtime.execution_engine.blackboard_tasks.get(task_id)
            current_artifacts = await Blackboard("project-a", service.store.db).read(block="artifacts")
            if current["status"] == "delivered" and current_artifacts:
                return current, current_artifacts
            return None

        task, artifacts = await _wait_for(finished_task)
        attempts = await TaskManager(service.store.db, "project-a").list_attempts(task_id)
        assert len(attempts) == 1
        assert attempts[0]["status"] == "success"
        assert len(artifacts) == 1
        logs = await ActivityLog(service.store.db).list_for_project("project-a")
        assert any(row["type"] == "task_output" and row["result"] == "success" for row in logs)


async def test_internal_http_commands_and_queries(tmp_path):
    """内部 HTTP 接口提供项目命令与完整状态查询"""
    async with _running(tmp_path) as service:
        app = create_project_service_app(service)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://project.internal") as client:
            health = await client.get("/internal/health")
            assert health.status_code == 200
            assert health.json()["project_id"] == "project-a"
            assert health.json()["mode"] == "container"
            chat = await client.post("/internal/chat", json={"content": "你好"})
            assert chat.status_code == 200
            assert chat.json()["results"][LEADER_ID]
            for path, key in (
                ("/internal/project", "project"),
                ("/internal/agents", "agents"),
                ("/internal/chat/history", "messages"),
                ("/internal/tasks", "tasks"),
                ("/internal/blackboard", "blackboard"),
                ("/internal/activity", "items"),
            ):
                response = await client.get(path)
                assert response.status_code == 200, (path, response.text)
                assert key in response.json()
            assert (await client.get("/internal/project")).json()["project"]["id"] == "project-a"


async def test_event_subscription_and_websocket_route(tmp_path):
    """项目事件统一发布，内部 WebSocket 端点存在"""
    async with _running(tmp_path) as service:
        app = create_project_service_app(service)
        assert any(getattr(route, "path", None) == "/internal/events" for route in app.routes)
        events = service.subscribe()
        await service.chat("发事件")
        await asyncio.sleep(0)
        messages = []
        while not events.empty():
            messages.append(events.get_nowait())
        assert any(m["type"] == "chat" and m["data"]["role"] == "user" for m in messages)
        assert any(m["type"] == "chat" and m["data"]["agent_id"] == LEADER_ID for m in messages)
        service.unsubscribe(events)


async def test_stop_and_recreate_service_preserves_project(tmp_path):
    """项目服务重建不丢身份、团队、对话、黑板任务与日志"""
    await _seed(tmp_path, with_member=True)
    first = ProjectService("project-a", data_root=tmp_path)
    await first.start()
    await first.chat("跨重建保留")
    published = await first.runtime.execution_engine.blackboard_tasks.publish(
        title="保留任务", position_id=await _member_position(first),
    )
    task_id = published["task"]["id"]
    async def delivered():
        task = await first.runtime.execution_engine.blackboard_tasks.get(task_id)
        return task if task["status"] == "delivered" else None
    await _wait_for(delivered)
    await Blackboard("project-a", first.store.db).write("facts", "保留事实", "事实摘要")
    leader_position_id = first.runtime.leader_id_card
    await first.stop()

    second = ProjectService("project-a", data_root=tmp_path)
    await second.start()
    try:
        assert second.runtime.leader_id_card == leader_position_id == LEADER_ID
        assert set(second.runtime.agent_profiles) == {LEADER_ID, MEMBER_ID}
        assert any(m["content"] == "跨重建保留" for m in second.runtime.get_chat_history())
        restored = await second.runtime.execution_engine.blackboard_tasks.get(task_id)
        assert restored["title"] == "保留任务"
        assert restored["status"] == "delivered"
        facts = await Blackboard("project-a", second.store.db).read(key="保留事实")
        assert len(facts) == 1
        logs = await ActivityLog(second.store.db).list_for_project("project-a")
        assert len([row for row in logs if row["type"] == "service_resumed"]) == 2
        assert len(await second.store.db.fetch_all("SELECT * FROM agents WHERE is_leader = 1")) == 1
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


async def test_leader_polling_opens_new_connection_after_idle(db, data_root):
    """ 宿主读取 Leader 状态的连接闲置超过 1 秒就换新连接，避免撞上容器关闭空闲连接而偶发 500 """
    from backend.core.project_manager import get_project_manager
    from backend.core.project_service_manager import ProjectServiceManager

    leader_client_ports: list[int] = []
    leader_payload = json.dumps({
        "leader": {"id_card": LEADER_ID, "name": "Leader"},
        "state": "working",
        "budget": {"date": "2026-12-17", "used": 0, "limit": 10000},
    }).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/internal/leader":
                leader_client_ports.append(self.client_address[1])
            body = leader_payload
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
    await pm.create_containerized_project(pid, "Leader 轮询项目", "", LEADER_ID)
    fake_containers = _FakeContainerManager(f"http://127.0.0.1:{port}")
    manager = ProjectServiceManager(
        data_root=data_root,
        use_docker=True,
        container_manager_factory=lambda _root: fake_containers,
    )
    try:
        first = await manager.get_leader_info(pid)
        assert first["state"] == "working"
        await asyncio.sleep(1.2)
        second = await manager.get_leader_info(pid)
        assert second["state"] == "working"
        assert len(set(leader_client_ports)) == 2, (
            "闲置 1.2 秒后的 Leader 状态读取应当换用新连接，避免复用容器刚好要关闭的"
            f"空闲连接；实际使用的连接端口：{leader_client_ports}"
        )
    finally:
        await manager._stop_transport(pid)
        await asyncio.sleep(0)
        await db.execute("DELETE FROM projects WHERE id = ?", (pid,))
        await db.commit()
        server.shutdown()
        server.server_close()


async def test_concurrent_first_access_opened_only_once(db, data_root, monkeypatch):
    """页面同时发出多个请求打开同一容器项目时，只连一次项目服务，同一条聊天只显示一次"""
    import websockets
    from backend.core.project_manager import get_project_manager
    from backend.core.project_service_manager import ProjectServiceManager

    class _SlowContainerManager:
        async def ensure(self, project_id: str):
            # 模拟容器拉起的耗时，让并发请求确实同时进入 ensure_started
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
    await pm.create_containerized_project(pid, "并发打开项目", "", LEADER_ID)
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
        assert len(opened) == 1, (
            f"并发首次打开同一个项目只应建立一条事件连接，实际建立了 {len(opened)} 条"
        )
        event = {"type": "chat", "data": {"id": "m1", "content": "你好"}}
        for queue in opened:
            queue.put_nowait(json.dumps(event, ensure_ascii=False))
        await asyncio.sleep(0.05)
        chat_events = [m for m in broadcasts if m.get("type") == "chat"]
        assert len(chat_events) == 1, (
            f"同一条聊天事件只应推送给页面一次，实际推送了 {len(chat_events)} 次：{chat_events}"
        )
    finally:
        await manager._stop_transport(pid)
        await asyncio.sleep(0)
        await db.execute("DELETE FROM projects WHERE id = ?", (pid,))
        await db.commit()
