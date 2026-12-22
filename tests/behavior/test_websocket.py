"""WebSocket 协议：首帧、上行分发、失败回传与下行帧形状。"""

import asyncio
import json
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

from backend.api import routes as routes_mod
from backend.core.controller import controller
from backend.core.project_runtime import ProjectRuntime
from backend.core.tools import SandboxToolRegistry

ROOT = Path(__file__).resolve().parent.parent.parent

INIT_KEYS = [
    "project_id", "started", "mode", "blackboard",
    "chat_history", "run_state", "executions",
]
DOCUMENTED_TYPES = {
    "init", "chat", "blackboard_update", "run_state",
    "bb_entry", "tool_call_start", "tool_call_done",
    "execution_update", "execution_delta", "product_update",
}


class FakeWS:
    def __init__(self, incoming: list[str] | None = None):
        self.incoming = list(incoming or [])
        self.sent: list[dict] = []
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def send_json(self, obj):
        self.sent.append(obj)

    async def receive_text(self):
        if not self.incoming:
            raise WebSocketDisconnect()
        return self.incoming.pop(0)


class InitOrderWS(FakeWS):
    def __init__(self, project_id: str):
        super().__init__()
        self.project_id = project_id
        self.registered_when_init_sent: bool | None = None

    async def send_json(self, obj):
        if obj.get("type") == "init" and self.registered_when_init_sent is None:
            connections = routes_mod.ws_manager.connections.get(self.project_id, [])
            self.registered_when_init_sent = self in connections
        await super().send_json(obj)


class StubPM:
    def __init__(self, db):
        self.db = db

    async def save_conversation(self, **kwargs):
        pass


class StubSandbox:
    sandbox_dir = Path("/tmp")

    async def read_file(self, path):
        return {"success": True, "content": "沙箱内容"}


@pytest.fixture(autouse=True)
def _leave_no_connections_behind():
    before = set(routes_mod.ws_manager.connections)
    yield
    for pid in set(routes_mod.ws_manager.connections) - before:
        routes_mod.ws_manager.connections.pop(pid, None)


def _spied_controller(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []

    async def fake_group(project_id, content, *args, **kwargs):
        calls.append(("group", project_id, content, args, kwargs))
        return {}

    monkeypatch.setattr(controller, "group_chat", fake_group)
    return calls


async def _drive(project_id: str, incoming: list[str] | None = None) -> FakeWS:
    ws = FakeWS(incoming)
    await routes_mod.websocket_endpoint(ws, project_id)
    return ws


async def _runtime(project_id: str, capture: list) -> ProjectRuntime:
    from backend.db.database import get_db

    async def cap(pid, message):
        capture.append((pid, message))

    return ProjectRuntime(project_id, StubPM(await get_db()), broadcast=cap)


@pytest.mark.integration
@pytest.mark.smoke
async def test_first_frame_is_init_with_current_ordered_keys():
    """连上必发 init，data 恰好七键且不含 agents。"""
    ws = await _drive("s014-init")
    assert ws.accepted is True
    assert len(ws.sent) == 1
    frame = ws.sent[0]
    assert frame["type"] == "init"
    assert list(frame["data"]) == INIT_KEYS
    assert "agents" not in frame["data"]
    assert frame["data"]["project_id"] == "s014-init"


@pytest.mark.integration
async def test_unknown_project_degraded_init_frame_verbatim():
    """项目不存在时返回退化首帧（无 agents 字段）。"""
    ws = await _drive("probe-unknown")
    assert ws.sent == [{
        "type": "init",
        "data": {
            "project_id": "probe-unknown", "started": False, "mode": "none",
            "blackboard": {}, "chat_history": [],
            "run_state": "stopped", "executions": [],
        },
    }]


@pytest.mark.integration
async def test_init_is_sent_before_connection_is_registered_for_broadcasts(monkeypatch):
    """页面刚连上先收到项目现状，之后才登记广播。"""
    pid = "s014-init-order"
    ws = InitOrderWS(pid)

    async def fake_state(project_id):
        await routes_mod.ws_manager.broadcast_to_project(pid, {
            "type": "run_status", "data": {"state": "paused"},
        })
        return {
            "started": True, "mode": "container",
            "blackboard": {}, "chat_history": [],
        }

    async def fake_live(project_id):
        return {"run_state": "paused", "executions": []}

    monkeypatch.setattr(controller, "get_project_state", fake_state)
    monkeypatch.setattr(controller, "get_project_live_state", fake_live)
    await routes_mod.websocket_endpoint(ws, pid)
    assert ws.registered_when_init_sent is False
    assert [frame["type"] for frame in ws.sent] == ["init"]
    assert ws.sent[0]["data"]["run_state"] == "paused"
    assert pid not in routes_mod.ws_manager.connections


@pytest.mark.integration
async def test_degraded_init_does_not_close_the_socket(monkeypatch):
    """退化骨架不掐连接，首帧之后 chat 仍被分发。"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-survive", [json.dumps({"type": "chat", "content": "还在吗"})])
    assert [f["type"] for f in ws.sent] == ["init"]
    assert calls[0][:3] == ("group", "s014-survive", "还在吗")


@pytest.mark.integration
async def test_server_never_replies_to_bad_or_unknown_inbound_messages(monkeypatch):
    """非 JSON、未知 type、非对象 JSON 都静默跳过，不关闭连接。"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-silent", [
        "这不是 JSON", "{残缺的 JSON", "42", "[1,2]", "null", '"hello"',
        json.dumps({"type": "不认识的类型"}),
        json.dumps({"没有 type 键": 1}),
        json.dumps({"type": "direct_chat", "id_card": "A1", "content": "单聊已移除"}),
    ])
    assert [f["type"] for f in ws.sent] == ["init"]
    assert calls == []


@pytest.mark.integration
async def test_good_frame_still_dispatches_after_bad_frames(monkeypatch):
    """坏帧只丢自己那一帧，随后的 chat 照常分发。"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-recover", [
        "42",
        json.dumps({"type": "chat", "content": "坏帧之后还在"}),
        "[1,2]",
        json.dumps({"type": "chat", "content": "第二条"}),
        "null",
    ])
    assert [(call[1], call[2]) for call in calls] == [
        ("s014-recover", "坏帧之后还在"),
        ("s014-recover", "第二条"),
    ]
    assert [f["type"] for f in ws.sent] == ["init"]


@pytest.mark.integration
async def test_chat_client_message_id_is_forwarded(monkeypatch):
    """聊天消息的 client_message_id 与附件会转发到 controller。"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-client-message-id", [
        json.dumps({"type": "chat", "content": "旧格式消息"}),
        json.dumps({
            "type": "chat", "content": "新格式消息",
            "client_message_id": "cmid-1",
            "attachments": [{"name": "a.wav", "path": "uploads/a.wav", "size": 4}],
        }),
    ])
    assert calls[0][:3] == ("group", "s014-client-message-id", "旧格式消息")
    assert calls[1][0:3] == ("group", "s014-client-message-id", "新格式消息")
    assert calls[1][4]["client_message_id"] == "cmid-1"
    assert calls[1][3][0] == [{"name": "a.wav", "path": "uploads/a.wav", "size": 4}]
    assert [frame["type"] for frame in ws.sent] == ["init"]


@pytest.mark.integration
async def test_send_failure_reports_client_message_id_in_system_chat(monkeypatch):
    """消息发送失败时回传带 client_message_id 的系统提示。"""
    async def failing_group(project_id, content, *args, **kwargs):
        raise ValueError("消息内容被拒绝")

    monkeypatch.setattr(controller, "group_chat", failing_group)
    ws = await _drive("s014-send-failed", [
        json.dumps({
            "type": "chat", "content": "会被拒绝", "client_message_id": "cmid-fail",
        }),
    ])
    assert [frame["type"] for frame in ws.sent] == ["init", "chat"]
    failure = ws.sent[1]["data"]
    assert failure["role"] == "system"
    assert "消息发送失败" in failure["content"]
    assert "消息内容被拒绝" in failure["content"]
    assert failure["meta"] == {
        "kind": "send_failed", "client_message_id": "cmid-fail",
    }
    assert "agent_id" not in failure and "agent_name" not in failure


@pytest.mark.integration
async def test_new_message_is_dispatched_while_previous_round_still_running(monkeypatch):
    """上一条消息还在处理时，新消息也立即进入处理，不卡在连接里。"""
    started: list[str] = []
    release = asyncio.Event()

    async def fake_group(project_id, content, *args, **kwargs):
        started.append(content)
        if content == "第一条":
            await release.wait()
        return {}

    monkeypatch.setattr(controller, "group_chat", fake_group)
    ws = FakeWS([
        json.dumps({"type": "chat", "content": "第一条"}),
        json.dumps({"type": "chat", "content": "第二条"}),
    ])
    endpoint = asyncio.create_task(
        routes_mod.websocket_endpoint(ws, "s014-not-blocking")
    )
    try:
        for _ in range(100):
            if len(started) >= 2:
                break
            await asyncio.sleep(0.01)
        assert started == ["第一条", "第二条"]
    finally:
        release.set()
        await asyncio.wait_for(endpoint, timeout=5)
    assert [f["type"] for f in ws.sent] == ["init"]


@pytest.mark.integration
async def test_empty_payloads_never_reach_the_controller(monkeypatch):
    """缺内容或空串的 chat 不调用 controller。"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-empty", [
        json.dumps({"type": "chat"}),
        json.dumps({"type": "chat", "content": ""}),
        json.dumps({"type": "direct_chat", "agent_id": "A1", "content": "忽略"}),
    ])
    assert calls == []
    assert [f["type"] for f in ws.sent] == ["init"]


@pytest.mark.integration
async def test_chat_frame_data_is_the_current_message_dict():
    """chat 帧的 data 是当前消息字典键集（不再有 agent 字段）。"""
    seen: list[tuple] = []
    rt = await _runtime("s014-chat", seen)
    await rt._record_user_msg("你好", "group")
    await rt.emit_system_message("系统提示")
    assert [s[1]["type"] for s in seen] == ["chat", "chat"]
    assert list(seen[0][1]["data"]) == [
        "id", "role", "content", "chat_type", "meta", "attachments", "timestamp",
    ]
    assert seen[0][1]["data"]["role"] == "user"
    assert seen[1][1]["data"]["role"] == "system"


@pytest.mark.integration
async def test_bb_entry_and_blackboard_update_shapes():
    """bb_entry 的 data 是单条条目对象；blackboard_update 是 8 分区 dict。"""
    seen: list[tuple] = []
    rt = await _runtime("s014-bb", seen)
    entry = {"id": 7, "block": "tasks", "summary": "一条条目"}
    await rt._on_bb_entry({"type": "bb_entry", "entry": entry})
    assert seen[-1] == ("s014-bb", {"type": "bb_entry", "data": entry})
    await rt._on_bb_entry({})
    assert seen[-1][1] == {"type": "bb_entry", "data": None}

    await rt.broadcast("blackboard_update", await rt.get_blackboard_view())
    view = seen[-1][1]["data"]
    assert list(view) == [
        "prompts", "tasks", "outputs", "facts",
        "artifacts", "failures", "claims", "delivery",
    ]
    assert all(set(group) == {"id", "title", "icon", "entries"} for group in view.values())


@pytest.mark.integration
async def test_sandbox_registry_emits_tool_frames_with_execution_id():
    """工具帧的 data 用 execution_id 标识执行，不再带 agent_id。"""
    frames: list = []

    async def cap(message):
        frames.append(message)

    reg = SandboxToolRegistry(sandbox=StubSandbox())
    reg.set_ws_broadcast(cap)
    out = await reg.execute("file_read", {"path": "a.txt"}, execution_id="exec-1")
    assert out == "沙箱内容"
    assert [f["type"] for f in frames] == ["tool_call_start", "tool_call_done"]
    assert frames[0]["data"] == {
        "tool": "file_read", "arguments": {"path": "a.txt"}, "execution_id": "exec-1",
    }
    assert set(frames[1]["data"]) == {"tool", "success", "duration_ms", "execution_id"}
    assert frames[1]["data"]["success"] is True