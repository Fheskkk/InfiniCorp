"""WebSocket 测试。

覆盖连接初始化首帧（八键且先于广播登记发出）、chat/direct_chat 分发与
client_message_id 转发及发送失败回传、坏帧不断线、空消息不触发，
以及 chat / 黑板 / 成员状态 / 工具调用下行帧的内容。

测量口径：直接驱动 `routes_mod.websocket_endpoint` 协程，不用 Starlette
`TestClient`，避免另起事件循环与 SQLite 连接冲突。未知项目的 `blackboard`
是空 dict；`tool_call_*` 只在 Docker 分支接线，本地模式不会产生这类帧。
"""
import asyncio
import json
import re
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

from backend.api import routes as routes_mod
from backend.core.controller import controller
from backend.core.project_runtime import ProjectRuntime
from backend.core.tools import SandboxToolRegistry

ROOT = Path(__file__).resolve().parent.parent.parent

# 首帧 data 的八键与顺序（routes.py 中 init 数据的字面量顺序，json 序列化保持插入序）
INIT_KEYS = [
    "project_id", "started", "mode", "agents", "blackboard",
    "chat_history", "leader_state", "executions",
]
# 约定的下行帧类型
DOCUMENTED_TYPES = {
    "init", "chat", "blackboard_update", "agent_status",
    "bb_entry", "tool_call_start", "tool_call_done",
    "execution_update", "execution_delta", "leader_status", "product_update",
}

class FakeWS:
    """最小可用的 WebSocket 替身：只实现端点真正用到的三个方法"""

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

class BoomWS(FakeWS):
    """send_json 总是失败，用来验证广播剔除逻辑"""

    async def send_json(self, obj):
        raise RuntimeError("连接已死")

class StubPM:
    """ProjectRuntime.__init__ 立刻取 project_manager.db（project_runtime.py:45），
    传 None 会 AttributeError；save_conversation 给个空实现，免得聊天路径打错误日志"""

    def __init__(self, db):
        self.db = db

    async def save_conversation(self, **kwargs):
        pass

class InitOrderWS(FakeWS):
    """记录发送 init 时连接是否已经登记到 ws_manager"""

    def __init__(self, project_id: str):
        super().__init__()
        self.project_id = project_id
        self.registered_when_init_sent: bool | None = None

    async def send_json(self, obj):
        if obj.get("type") == "init" and self.registered_when_init_sent is None:
            connections = routes_mod.ws_manager.connections.get(self.project_id, [])
            self.registered_when_init_sent = self in connections
        await super().send_json(obj)

class StubSandbox:
    """SandboxToolRegistry 需要的沙箱：read_file 恒成功，让工具走完整执行路径"""

    sandbox_dir = Path("/tmp")

    async def read_file(self, path):
        return {"success": True, "content": "沙箱内容"}

def backend_src() -> str:
    """全后端源码拼接（必须剪 __pycache__：backend/ 有 92 个 .pyc，文本计数会失真）"""
    return "".join(
        p.read_text(encoding="utf-8")
        for p in sorted((ROOT / "backend").rglob("*.py"))
        if "__pycache__" not in p.parts
    )

def frontend_src() -> str:
    return (ROOT / "frontend" / "src" / "composables" / "useProjectSocket.ts").read_text(
        encoding="utf-8"
    )

def produced_frame_types() -> set[str]:
    """源码里的 WS 帧类型生产点（文本口径，与路由对象计数、运行时实测是三种不同计数）"""
    src = backend_src()
    types = set(re.findall(r'\.broadcast\(\s*"([a-z_]+)"', src))          # 包装路径四类
    types |= set(re.findall(r'"type":\s*"(tool_call_[a-z]+)"', src))      # 透传路径两类
    if re.search(r'"type":\s*"init"', src):
        types.add("init")                                                 # 首帧由端点自己发
    return types

def frontend_case_types() -> set[str]:
    return set(re.findall(r"case\s+'([a-z_]+)'", frontend_src()))

async def _drive(project_id: str, incoming: list[str] | None = None) -> FakeWS:
    """起一次端点协程：没有上行消息时 receive_text 抛 WebSocketDisconnect，走正常收尾"""
    ws = FakeWS(incoming)
    await routes_mod.websocket_endpoint(ws, project_id)
    return ws

def _spied_controller(monkeypatch) -> list[tuple]:
    """把两个会话入口换成探针：只记调用序列，不碰 LLM、不花钱"""
    calls: list[tuple] = []

    async def fake_group(project_id, content):
        calls.append(("group", project_id, content))
        return {}

    async def fake_direct(project_id, id_card, content):
        calls.append(("direct", project_id, id_card, content))
        return {}

    monkeypatch.setattr(controller, "group_chat", fake_group)
    monkeypatch.setattr(controller, "chat_direct", fake_direct)
    return calls

async def _runtime(project_id: str, capture: list) -> ProjectRuntime:
    """构造一个真 ProjectRuntime：广播回调换成捕获函数（签名 (project_id, message)）"""
    from backend.db.database import get_db

    async def cap(pid, message):
        capture.append((pid, message))

    return ProjectRuntime(project_id, StubPM(await get_db()), None, broadcast=cap)

@pytest.fixture(autouse=True)
def _leave_no_connections_behind():
    """ws_manager 是 session 级单例：本文件造的替身连接/空桶 key 都不许带出用例"""
    before = set(routes_mod.ws_manager.connections)
    yield
    for pid in set(routes_mod.ws_manager.connections) - before:
        routes_mod.ws_manager.connections.pop(pid, None)

# ─── 只有一条通道 ──────────────────────────────────

# ─── 连接管理器 ────────────────────────────────────

# ─── 广播回调接线 ──────────────────────────────────

# ─── 首帧 init ─────────────────────────────────────

@pytest.mark.integration
@pytest.mark.smoke
async def test_first_frame_is_init_with_eight_ordered_keys():
    """ 连上必发 init，data 恰好八键且顺序固定，project_id 等于路径参数"""
    ws = await _drive("s014-init")
    assert ws.accepted is True
    assert len(ws.sent) == 1
    frame = ws.sent[0]
    assert frame["type"] == "init"
    assert list(frame["data"]) == INIT_KEYS
    assert frame["data"]["project_id"] == "s014-init"

@pytest.mark.integration
async def test_unknown_project_degraded_init_frame_verbatim():
    """ 项目不存在时 ensure_runtime 返回 None，拿到退化骨架：实测首帧逐字如下，blackboard 是 {}（按 block 分组的 dict 视图）而不是旧契约的 []"""
    ws = await _drive("probe-unknown")
    assert ws.sent == [{
        "type": "init",
        "data": {
            "project_id": "probe-unknown", "started": False, "mode": "none",
            "agents": [], "blackboard": {}, "chat_history": [],
            "leader_state": "stopped", "executions": [],
        },
    }]
    bb = ws.sent[0]["data"]["blackboard"]
    assert isinstance(bb, dict) and bb == {}

@pytest.mark.integration
async def test_init_is_sent_before_connection_is_registered_for_broadcasts(monkeypatch):
    """ 页面刚连上时一定先收到项目现状，不会先收到半路状态更新"""
    pid = "s014-init-order"
    ws = InitOrderWS(pid)

    async def fake_state(project_id):
        assert project_id == pid
        await routes_mod.ws_manager.broadcast_to_project(pid, {
            "type": "leader_status", "data": {"state": "paused"},
        })
        return {
            "started": True, "mode": "container", "agents": [],
            "blackboard": {}, "chat_history": [],
        }

    async def fake_live(project_id):
        assert project_id == pid
        return {"leader_state": "paused", "executions": []}

    monkeypatch.setattr(controller, "get_project_state", fake_state)
    monkeypatch.setattr(controller, "get_project_live_state", fake_live)
    await routes_mod.websocket_endpoint(ws, pid)
    assert ws.registered_when_init_sent is False, "首帧 init 发出时连接不应已登记广播"
    assert [frame["type"] for frame in ws.sent] == ["init"], (
        f"初始化期间触发的广播不能出现在 init 之前：{ws.sent}"
    )
    assert ws.sent[0]["data"]["leader_state"] == "paused", ws.sent[0]
    assert ws.sent[0]["data"]["executions"] == [], ws.sent[0]
    assert pid not in routes_mod.ws_manager.connections, "端点结束后连接应被清理"

@pytest.mark.integration
async def test_degraded_init_does_not_close_the_socket(monkeypatch):
    """ 退化骨架不掐连接：首帧之后照常进入 receive_text 循环，chat 照样被分发"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-survive", [json.dumps({"type": "chat", "content": "还在吗"})])
    assert [f["type"] for f in ws.sent] == ["init"]
    assert calls == [("group", "s014-survive", "还在吗")]

# ─── 上行协议 ──────────────────────────────────────

@pytest.mark.integration
async def test_server_never_replies_to_any_inbound_message(monkeypatch):
    """ 非 JSON 文本、未知 type、没有 type 键的对象全都静默：服务端一帧都不回（没有 ACK/ERROR 帧）"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-silent", [
        "这不是 JSON",
        "{残缺的 JSON",
        json.dumps({"type": "不认识的类型"}),
        json.dumps({"type": "ping"}),
        json.dumps({"没有 type 键": 1}),
    ])
    assert [f["type"] for f in ws.sent] == ["init"], "上行消息不该触发任何下行帧"
    assert calls == []

@pytest.mark.integration
async def test_chat_and_direct_chat_dispatch_in_order(monkeypatch):
    """ 上行只认两种 type：chat→group_chat；direct_chat 取 agent_id，为空才回退 id_card（回退字段确实是 id_card）"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-dispatch", [
        json.dumps({"type": "chat", "content": "干活"}),
        json.dumps({"type": "direct_chat", "agent_id": "A1", "content": "看一下"}),
        json.dumps({"type": "direct_chat", "id_card": "A2", "content": "再看"}),
        json.dumps({"type": "direct_chat", "agent_id": "A3", "id_card": "A4", "content": "两个都给"}),
        json.dumps({"type": "direct_chat", "agent_id": "", "id_card": "A5", "content": "agent_id 空串"}),
    ])
    assert calls == [
        ("group", "s014-dispatch", "干活"),
        ("direct", "s014-dispatch", "A1", "看一下"),
        ("direct", "s014-dispatch", "A2", "再看"),
        ("direct", "s014-dispatch", "A3", "两个都给"),
        ("direct", "s014-dispatch", "A5", "agent_id 空串"),
    ]
    assert [f["type"] for f in ws.sent] == ["init"], "分发成功也不回帧"

@pytest.mark.integration
async def test_chat_client_message_id_is_forwarded_to_controller(monkeypatch):
    """ 页面发出的客户端消息标识会随消息送到项目，不带标识的旧消息也照常发送"""
    calls: list[tuple] = []

    async def fake_group(project_id, content, *args, **kwargs):
        calls.append(("group", project_id, content, args, kwargs))
        return {}

    async def fake_direct(project_id, id_card, content, *args, **kwargs):
        calls.append(("direct", project_id, id_card, content, args, kwargs))
        return {}

    monkeypatch.setattr(controller, "group_chat", fake_group)
    monkeypatch.setattr(controller, "chat_direct", fake_direct)
    ws = await _drive("s014-client-message-id", [
        json.dumps({"type": "chat", "content": "旧格式消息"}),
        json.dumps({
            "type": "chat", "content": "新格式消息", "client_message_id": "cmid-1",
        }),
        json.dumps({
            "type": "direct_chat", "agent_id": "A1", "content": "单聊旧格式",
        }),
        json.dumps({
            "type": "direct_chat", "agent_id": "A1", "content": "单聊新格式",
            "client_message_id": "cmid-2",
        }),
    ])
    assert calls[0] == ("group", "s014-client-message-id", "旧格式消息", (), {}), calls
    assert calls[1] == (
        "group", "s014-client-message-id", "新格式消息", (),
        {"client_message_id": "cmid-1"},
    ), calls
    assert calls[2] == (
        "direct", "s014-client-message-id", "A1", "单聊旧格式", (), {},
    ), calls
    assert calls[3] == (
        "direct", "s014-client-message-id", "A1", "单聊新格式", (),
        {"client_message_id": "cmid-2"},
    ), calls
    assert [frame["type"] for frame in ws.sent] == ["init"]

@pytest.mark.integration
async def test_send_failure_reports_client_message_id_in_system_chat(monkeypatch):
    """ 消息发送失败时，页面能收到对应消息标识的失败提示，用来标出哪条没送达"""
    async def failing_group(project_id, content, client_message_id=None):
        raise ValueError("消息内容被拒绝")

    monkeypatch.setattr(controller, "group_chat", failing_group)
    ws = await _drive("s014-send-failed", [
        json.dumps({
            "type": "chat", "content": "会被拒绝", "client_message_id": "cmid-fail",
        }),
    ])
    assert [frame["type"] for frame in ws.sent] == ["init", "chat"], ws.sent
    failure = ws.sent[1]["data"]
    assert failure["role"] == "system", failure
    assert "消息发送失败" in failure["content"], failure
    assert "消息内容被拒绝" in failure["content"], failure
    assert failure["meta"] == {
        "kind": "send_failed", "client_message_id": "cmid-fail",
    }, failure

@pytest.mark.integration
async def test_non_object_json_is_skipped_without_killing_the_connection():
    """ 合法但非对象的 JSON 四种都不许打死连接：端点不抛、init 之后没有下行、finally 把自己摘干净（这是契约）"""
    pid = "s014-nonobject"
    for payload in ("42", "[1,2]", "null", '"hello"'):
        ws = FakeWS([payload])
        await routes_mod.websocket_endpoint(ws, pid)          # 旧现状：这里抛 AttributeError
        assert [f["type"] for f in ws.sent] == ["init"], f"{payload} 只该被跳过这一帧"
        assert pid not in routes_mod.ws_manager.connections, "退出后不许留下这个桶"

@pytest.mark.integration
async def test_a_good_frame_still_dispatches_after_the_bad_ones(monkeypatch):
    """ 同一轮里先收坏帧再收好帧：坏帧只丢自己那一帧，随后的 chat / direct_chat 照常分发（旧现状是第一帧坏的就再也读不到）"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-recover", [
        "42",
        json.dumps({"type": "chat", "content": "坏帧之后还在"}),
        "[1,2]",
        "null",
        json.dumps({"type": "direct_chat", "agent_id": "A9", "content": "再见"}),
        '"hello"',
    ])
    assert calls == [
        ("group", "s014-recover", "坏帧之后还在"),
        ("direct", "s014-recover", "A9", "再见"),
    ]
    assert [f["type"] for f in ws.sent] == ["init"]

@pytest.mark.integration
async def test_new_message_is_dispatched_while_previous_round_still_running(monkeypatch):
    """ 上一条消息的 Leader 轮次还没结束时，新发送的消息也会立刻进入处理，不会卡在连接里 """
    started: list[str] = []
    release = asyncio.Event()

    async def fake_group(project_id, content):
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
        assert started == ["第一条", "第二条"], (
            f"第二条消息应在上一条处理完成前就被送出；实际已进入处理的：{started}"
        )
    finally:
        release.set()
        await asyncio.wait_for(endpoint, timeout=5)
    assert [f["type"] for f in ws.sent] == ["init"]
    assert "s014-not-blocking" not in routes_mod.ws_manager.connections

# ─── 空内容不发 ────────────────────────────────────

@pytest.mark.integration
async def test_empty_payloads_never_reach_the_controller(monkeypatch):
    """ 缺 content / 空串 / 缺收件人：条件在 routes.py:162 与:167，controller 一次都不被调用，下行仍只有 init"""
    calls = _spied_controller(monkeypatch)
    ws = await _drive("s014-empty", [
        json.dumps({"type": "chat"}),
        json.dumps({"type": "chat", "content": ""}),
        json.dumps({"type": "direct_chat", "content": "只有内容没有对象"}),
        json.dumps({"type": "direct_chat", "agent_id": "A1"}),
        json.dumps({"type": "direct_chat", "agent_id": "", "content": ""}),
    ])
    assert calls == []
    assert [f["type"] for f in ws.sent] == ["init"]

# ─── 下行帧类型清单 ────────────────────────────────

@pytest.mark.integration
async def test_chat_frame_data_is_the_message_dict():
    """ chat 帧的 data 是 _msg_to_dict 的键集（含 Leader 的 meta；三条路径共用同一形状）"""
    seen: list[tuple] = []
    rt = await _runtime("s014-chat", seen)
    await rt._record_user_msg("你好", "group")
    await rt._emit_system_msg("系统提示")
    assert [s[1]["type"] for s in seen] == ["chat", "chat"]
    assert list(seen[0][1]["data"]) == [
        "id", "role", "content", "agent_id", "agent_name", "avatar", "chat_type",
        "meta", "attachments", "timestamp",
    ]
    assert seen[0][1]["data"]["role"] == "user"
    assert seen[1][1]["data"]["role"] == "system"

@pytest.mark.integration
async def test_bb_entry_data_is_a_single_entry_object():
    """ bb_entry 的 data 就是黑板订阅回调里的 event["entry"] 本身：单条条目对象，不是列表、也不是全量视图"""
    seen: list[tuple] = []
    rt = await _runtime("s014-bb", seen)
    entry = {"id": 7, "block": "tasks", "title": "一条条目"}
    # blackboard.py 的唤醒载荷字面量：{"type": "bb_entry", "entry": entry}
    assert 'self._notify({"type": "bb_entry", "entry": entry})' in (
        ROOT / "backend" / "core" / "blackboard.py"
    ).read_text(encoding="utf-8")
    await rt._on_bb_entry({"type": "bb_entry", "entry": entry})
    assert seen[-1] == ("s014-bb", {"type": "bb_entry", "data": entry})
    assert not isinstance(seen[-1][1]["data"], list)
    # event 里没有 entry 键时不做兜底：data 就是 None
    await rt._on_bb_entry({})
    assert seen[-1][1] == {"type": "bb_entry", "data": None}

@pytest.mark.integration
async def test_agent_status_is_a_list_and_blackboard_update_is_a_grouped_dict():
    """ 另两类包装事件：agent_status 的 data 是 get_agents_info 的列表，blackboard_update 是 read_all_for_ui 的按 block 分组 dict"""
    seen: list[tuple] = []
    rt = await _runtime("s014-shapes", seen)
    await rt.broadcast("agent_status", rt.get_agents_info())
    assert seen[-1][1] == {"type": "agent_status", "data": []}
    assert isinstance(seen[-1][1]["data"], list)

    await rt.broadcast("blackboard_update", await rt.get_blackboard_view())
    view = seen[-1][1]["data"]
    assert isinstance(view, dict)
    assert list(view) == ["tasks", "facts", "artifacts", "failures", "claims", "delivery"]
    assert all(set(group) == {"id", "title", "icon", "entries"} for group in view.values())

# ─── 断开处理 ──────────────────────────────────────

# ─── 工具帧只在 Docker 分支接线 ────────────────────

@pytest.mark.integration
async def test_sandbox_registry_emits_start_and_done_frames():
    """ 唯一能产出 tool_call_* 的路径：start 的 data 三键 tool/arguments/agent_id，done 的四键 tool/success/duration_ms/agent_id"""
    frames: list = []

    async def cap(message):
        frames.append(message)

    reg = SandboxToolRegistry(sandbox=StubSandbox(), open_access=True)
    reg.set_ws_broadcast(cap)
    out = await reg.execute("file_read", {"path": "a.txt"}, agent_id="身份证")
    assert out == "沙箱内容"
    assert [f["type"] for f in frames] == ["tool_call_start", "tool_call_done"]
    assert frames[0]["data"] == {
        "tool": "file_read", "arguments": {"path": "a.txt"}, "agent_id": "身份证",
    }
    assert set(frames[1]["data"]) == {"tool", "success", "duration_ms", "agent_id"}
    assert frames[1]["data"]["success"] is True
    assert isinstance(frames[1]["data"]["duration_ms"], int)

