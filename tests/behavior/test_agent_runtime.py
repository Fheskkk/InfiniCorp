"""智能体与项目运行时测试。

覆盖成员身份、黑板写入、工具轮次、聊天历史、重启自愈等用户可观察行为。
测试环境使用临时数据目录、禁用 Docker、假 LLM 凭据；需要 HTTP 驱动整轮时
用 `stub_llm` 夹具打补丁。进程级单例运行时状态由本文件的夹具收尾。
"""
import asyncio
import inspect
import json
import shutil
import uuid
from datetime import datetime
from pathlib import Path

import pytest

import backend.core.project_runtime as pr_mod
import backend.core.sandbox_runtime as sb_mod
import backend.core.talent_pool as tp_mod
from backend.core.agent_base import BaseAgent
from backend.core.blackboard import BLOCK_IDS, BLOCKS, Blackboard
from backend.core.controller import controller
from backend.core.project_manager import get_project_manager
from backend.core.project_runtime import ProjectRuntime
from backend.core.runtime_agent import RuntimeAgent
from backend.core.talent_pool import TalentPool
from backend.core.tools import (
    ToolRegistry,
    create_default_registry,
)
from backend.db.database import (
    get_project_dir,
)
from backend.models.agent_profile import AgentProfile, CardFront
from backend.models.schemas import AgentStatus, ChatMessage
from helpers import assign_team, insert_project_row, start_project

pytestmark = pytest.mark.integration

CARD = "178289000000000042"        # 一个合法的 18 位身份证号（测试常量）
CARD_B = "178289000000000043"
CARD_C = "178289000000000044"
OVERFLOW_MSG = "工具调用次数超限，任务可能未完成。请检查已完成的工作并继续。"
BACKEND_DIR = Path(inspect.getsourcefile(ProjectRuntime)).resolve().parent.parent

# ─── 本文件私有辅助（样板，不含断言）────────────────────────

def new_pid() -> str:
    """够短够唯一的 project_id（projects.id 是 TEXT 主键）"""
    return "s009" + uuid.uuid4().hex[:8]

def py_sources() -> list[Path]:
    """backend/ 下全部生产源码（排除 __pycache__）"""
    return sorted(p for p in BACKEND_DIR.rglob("*.py") if "__pycache__" not in p.parts)

def grep(needle: str) -> list[str]:
    """生产源码里出现 needle 的 "相对路径:行号" 列表（缺席证明与"零调用方"用）"""
    hits: list[str] = []
    for path in py_sources():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if needle in line:
                hits.append(f"{path.relative_to(BACKEND_DIR)}:{lineno}")
    return hits

async def standalone_runtime(project_id: str, broadcast=None) -> ProjectRuntime:
    """不经 HTTP/Controller 的 ProjectRuntime（聊天循环用，不污染进程级运行时字典）"""
    pm = await get_project_manager()
    return ProjectRuntime(project_id, pm, None, broadcast=broadcast)

def make_profile(**overrides) -> AgentProfile:
    """AgentProfile 工厂（不落库；要落库用 profiles 夹具）"""
    base = {
        "id_card": CARD,
        "name": "档案成员",
        "avatar": "🧪",
        "system_prompt": "你是产品经理",
        "recommended_model": "",
        "card_front": CardFront(title="资深产品", summary="名片简介"),
    }
    base.update(overrides)
    return AgentProfile(**base)

def build_agent(profile=None, position_title="开发工程师", *, blackboard=None, llm=None,
                registry=None, project_id="s009-proj", pmm=None, pm=None,
                knowledge_store=None) -> RuntimeAgent:
    """缝隙 (a)：构造时把 `llm=` 塞成鸭子类型桩（没有 isinstance 门禁）"""
    return RuntimeAgent(
        profile or make_profile(),
        position_title,
        bb if (bb := blackboard) is not None else Blackboard(project_id, None),
        llm if llm is not None else _FakeLLM(),
        project_id,
        knowledge_store=knowledge_store,
        project_memory_manager=pmm,
        project_manager=pm,
        tool_registry=registry,
    )

def tool_call(name, arguments, raw=None, *, call_id="call-1", content=""):
    """按"有工具调用"形状造一条 LLM 返回

 预期形状：`{"tool_calls": [{"id", "type": "function",
 "function": {"name", "arguments"(已解析成 dict), "_raw_arguments"(原始字符串)}}], "content": ...}`。
 不给 raw ⇒ 故意造出"缺 `_raw_arguments`"那一型（会被重新序列化一次）。
 """
    function = {"name": name, "arguments": arguments}
    if raw is not None:
        function["_raw_arguments"] = raw
    return {
        "tool_calls": [{"id": call_id, "type": "function", "function": function}],
        "content": content,
    }

def role_of(messages, role: str) -> list[dict]:
    return [m for m in messages if m.get("role") == role]

def tool_messages(messages: list[dict]) -> list[dict]:
    return role_of(messages, "tool")

async def _coro(value):
    """把同步值包成 awaitable，喂给被 monkeypatch 的 `completions.create`"""
    return value

def chat_completion(tool_calls=None, content=""):
    """造一条 openai 形状的 chat.completion 响应（ 的两个分支都靠它取证）"""
    message = type("Msg", (), {"tool_calls": tool_calls, "content": content})()
    choice = type("Choice", (), {"message": message})()
    return type("Resp", (), {"choices": [choice]})()

class _FakeLLM:
    """两种返回形状的鸭子替身：字符串 = 没有工具调用，dict = 有工具调用。

 `chat_with_tools` 有工具调用时返回 dict（`tool_calls` / `content`），
 没有时返回**纯字符串** ⇒ `agent_base.py:185` 的 `isinstance(response, dict)` 区分两型。
 替身严格遵守这两型、不发明第三种形状，否则测的是替身而不是循环。
 脚本条目：str / dict / 异常实例 / callable(messages, tools)；`chat_stream` 额外支持 list。
 """

    def __init__(self, script=None, *, default="收到", hub=None, model=None):
        self.hub = hub
        self.model = model
        self.default = default
        self._own = list(script or [])
        self.calls: list[dict] = []

    async def _resolve(self, method, messages, tools):
        sink = self.hub.calls if self.hub is not None else self.calls
        sink.append({"method": method, "messages": messages, "tools": tools, "client": self})
        script = self.hub.script if self.hub is not None else self._own
        default = self.hub.default if self.hub is not None else self.default
        entry = script.pop(0) if script else default
        if callable(entry):
            entry = entry(messages, tools)
            if inspect.isawaitable(entry):
                entry = await entry
        if isinstance(entry, BaseException):
            raise entry
        return entry

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        return await self._resolve("chat", messages, None)

    async def chat_with_tools(self, messages, tools, temperature=0.7, max_tokens=2048):
        return await self._resolve("chat_with_tools", messages, tools)

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048):
        entry = await self._resolve("chat_stream", messages, None)
        for part in entry if isinstance(entry, list) else [entry]:
            if isinstance(part, BaseException):
                raise part          # 流到一半抛异常
            yield part

class _LLMHub:
    """替换 `backend.core.project_runtime.LLMClient` 构造点的可调用替身。

 `rt.start` 对每个成员构造 `LLMClient(model=档案推荐模型，空则回落环境默认)`。
 本 hub 记录每次构造收到的 `model` 实参，且每次 `__call__` 都返回**新对象**
 （"每人独立一个 LLMClient"），共享同一条 FIFO 脚本与调用日志
 （群聊整轮串行 ⇒ 消费顺序 = 成员顺序，可逐字断言）。
 依赖的是实现细节（模块属性 LLMClient），不是用户契约。
 """

    def __init__(self, script=None, *, default="收到"):
        self.script = list(script or [])
        self.default = default
        self.built: list[_FakeLLM] = []
        self.calls: list[dict] = []

    def __call__(self, model=None):
        client = _FakeLLM(hub=self, model=model)
        self.built.append(client)
        return client

    def reset(self, script=(), default="收到"):
        self.script = list(script)
        self.default = default
        self.calls.clear()

    @property
    def methods(self) -> list[str]:
        return [c["method"] for c in self.calls]

    @property
    def tool_messages(self) -> list[list]:
        return [c["messages"] for c in self.calls if c["method"] == "chat_with_tools"]

    @property
    def schemas(self) -> list:
        return [c["tools"] for c in self.calls if c["method"] == "chat_with_tools"]

class _SchemaRegistry:
    """只回答 schema 的注册表替身：钉"schema 与 messages 在循环外一次性取好"（/7），
 以及第三个派发分支形状 `execute(name, args)`（只收两个位置参）"""

    def __init__(self, names=()):
        self.names = list(names)
        self.calls = 0

    def get_schemas_for_agent(self, agent_id):
        self.calls += 1
        return [{"type": "function", "function": {"name": n}} for n in self.names]

    async def execute(self, tool_name, arguments):
        return json.dumps({"seen": [tool_name, arguments]}, ensure_ascii=False)

class _RecordingSandboxRegistry(_SchemaRegistry):
    """带 `sandbox` 属性的注册表 ⇒ 命中分支①；记录调用实参形状"""

    def __init__(self, names=()):
        super().__init__(names)
        self.sandbox = object()
        self.execed: list[tuple] = []

    async def execute(self, tool_name, arguments, **kwargs):
        self.execed.append((tool_name, arguments, kwargs))
        return json.dumps({"branch": "sandbox"}, ensure_ascii=False)

class _DelegatingRegistry:
    """分支③：既没有 `sandbox` 属性也不是 `ToolRegistry`，转手把**不带 agent_id** 的调用交给
 真实 ToolRegistry —— 钉"走第三个分支时 agent_id 不传、source 落到注册表默认值" """

    def __init__(self, inner: ToolRegistry, sandbox_path):
        self.inner = inner
        self.sandbox_path = sandbox_path
        self.execed: list[tuple] = []

    def get_schemas_for_agent(self, agent_id):
        return self.inner.get_schemas_for_agent(agent_id)

    async def execute(self, tool_name, arguments):
        self.execed.append((tool_name, arguments))
        return await self.inner.execute(tool_name, arguments, self.sandbox_path)

class _FakeSandbox:
    """容器分支替身（照 /文件的同名做法）：只满足 start/stop 用到的访问"""

    def __init__(self, project_id, sandbox_dir, config=None):
        self.project_id = project_id
        self.sandbox_dir = Path(sandbox_dir)
        self.config = config
        self.start_called = False
        self.stop_called = False

    async def start(self) -> bool:
        self.start_called = True
        return True

    async def stop(self) -> bool:
        self.stop_called = True
        return True

class _BoomSandbox(_FakeSandbox):
    """`stop` 抛异常的容器替身：钉 「失败只打印 `[运行时] 停止沙箱失败: {e}`」"""

    async def stop(self) -> bool:
        self.stop_called = True
        raise RuntimeError("容器还挂着")

class _SpyRuntimeAgent(RuntimeAgent):
    """把 `status` 变成可观察的写入序列，并区分"绕过 setter 的直接赋值"与 `_set_status`
 —— 钉 "最后写入者胜、两条写入风格并存"。"""

    trace: list[tuple] = []
    _inside_setter = False

    def _set_status(self, status):
        type(self)._inside_setter = True
        try:
            super()._set_status(status)
        finally:
            type(self)._inside_setter = False

    @property
    def status(self):
        return self._status_value

    @status.setter
    def status(self, value):
        self._status_value = value
        type(self).trace.append((
            value.value,
            "_set_status" if type(self)._inside_setter else "直接赋值",
        ))

# ─── 夹具 ─────────────────────────────────────────────────

@pytest.fixture(autouse=True)
async def keep_controller_clean():
    """`controller` 是进程级单例：用例漏进的运行时必须自己扫掉。

 没有 `get_controller` ⇒ 测试要隔离状态就得自己清理 `controller.runtimes` 字典。
 本夹具就是这件事的落地（conftest 与项目生命周期测试都不改）。
 """
    before = set(controller.runtimes)
    yield
    for pid in set(controller.runtimes) - before:
        rt = controller.runtimes.pop(pid)
        await rt.stop()

@pytest.fixture
async def reaper(client):
    """登记用例的 pid：摘运行时 → stop → 删项目 → rmtree（DELETE 不摘运行时，）"""
    pids: list[str] = []
    yield pids
    for pid in pids:
        rt = controller.runtimes.pop(pid, None)
        if rt is not None:
            await rt.stop()
        await client.delete(f"/projects/{pid}")
        shutil.rmtree(get_project_dir(pid), ignore_errors=True)

@pytest.fixture
async def project(client, reaper):
    """建 draft 项目的工厂（HTTP 路径）"""
    async def _make(name: str = "运行时项目") -> str:
        resp = await client.post(
            "/projects",
            json={"name": f"{name}-{uuid.uuid4().hex[:6]}", "description": "spec 测试项目"},
        )
        assert resp.status_code == 200, resp.text
        pid = resp.json()["project"]["id"]
        reaper.append(pid)
        for title in ("产品经理", "开发工程师", "测试工程师", "代码审核"):
            await client.post(
                f"/projects/{pid}/team/positions",
                json={"title": title, "responsibility": f"{title}职责"},
            )
        return pid

    yield _make

@pytest.fixture
async def bare_row(db, reaper):
    """直插一行 projects（不经 HTTP）：给要落库但没有项目的运行时用例"""
    async def _make(status: str = "draft") -> str:
        pid = new_pid()
        await insert_project_row(db, pid, name=f"裸行-{pid}", status=status)
        reaper.append(pid)
        return pid

    yield _make

@pytest.fixture
async def profiles(db):
    """AgentProfile 工厂 + `TalentPool.save()`（测试夹具），收尾删档案"""
    pool = TalentPool(db)
    saved: list[str] = []

    async def _make(**overrides) -> AgentProfile:
        profile = make_profile(**overrides)
        await pool.save(profile)
        saved.append(profile.id_card)
        return profile

    yield _make

    for card in saved:
        await pool.delete(card)

@pytest.fixture
def stub_llm(monkeypatch):
    """缝隙 (b)：打补丁 `backend.core.project_runtime.LLMClient` 后再走启动流程"""
    hub = _LLMHub()
    monkeypatch.setattr(pr_mod, "LLMClient", hub)
    return hub

@pytest.fixture
def fake_container(monkeypatch):
    """把 `SandboxRuntime` 换成容器替身 ⇒ 驱动 start() 的 Docker 分支（成员视角）

    `start()` 里是**延迟导入** `from backend.core.sandbox_runtime import SandboxRuntime`
    （`:87`），所以补丁必须打在源模块属性上、而不是 `project_runtime` 的命名空间上。
    """
    monkeypatch.setattr(sb_mod, "SandboxRuntime", _FakeSandbox)
    return _FakeSandbox

# ═══════════════════════════════════════════════════════════
# 成员身份
# ═══════════════════════════════════════════════════════════

async def test_identity_is_the_same_card_in_three_places(
    client, project, profiles, stub_llm, monkeypatch
):
    """成员身份就是身份证号，运行时不新造身份

 `RuntimeAgent.__init__` 用 `agent_id=profile.id_card` → `BaseAgent` 里 `self.id = agent_id`；
 `ProjectRuntime.agents` 的键就是这个号；`get_agents_info` 再把它同时写进 `id` 和 `id_card`
 两个键 ⇒ "前端拿到的成员对象里'身份'有两个键、值必然相同"。
 `start` 全程不调用 `generate_id_card`：`agent_identity` 在生产代码里只被
 `talent_pool.py` 一处导入。
 """
    imports = grep("agent_identity")
    assert len(imports) == 1 and imports[0].startswith("core/talent_pool.py:"), \
        "身份模块在生产代码里只被人才库一处导入"

    minted: list[str] = []

    def counting_mint():
        minted.append("x")
        return "3" * 18

    monkeypatch.setattr(tp_mod, "generate_id_card", counting_mint)

    profile = await profiles(name="身份探针", system_prompt="你是探针成员")
    pid = await project("身份三处相同")
    minted.clear()  # 项目创建时生成 Leader 用了一次；下面验证 start() 不再造身份
    await assign_team(client, pid, {"开发工程师": profile.id_card})
    body = await start_project(client, pid)

    rt = controller.runtimes[pid]
    agent = rt.agents[profile.id_card]
    assert agent.id == profile.id_card, "self.id = agent_id = profile.id_card"
    assert list(rt.agents)[-1] == profile.id_card, "agents 的键就是身份证号"
    assert body["agents"][-1]["id_card"] == profile.id_card
    info = next(i for i in rt.get_agents_info() if i["id_card"] == profile.id_card)
    assert info["id"] == info["id_card"] == profile.id_card, "两个身份键、值必然相同"
    assert minted == [], "start() 全程不调用 generate_id_card()"

# ═══════════════════════════════════════════════════════════
# BaseAgent 与上下文组装
# ═══════════════════════════════════════════════════════════

async def test_bb_write_is_the_only_member_entry_and_source_is_the_id_card(
    db, bare_row, tmp_path
):
    """成员写黑板的唯一入口是 `bb_write` 工具；
 派发时传 `agent_id=self.id` → `run_bb_tool(...)` → `blackboard.write(source=agent_id or "")`
 成员写的条目 `source` 列就是 18 位身份证号"""
    assert hasattr(BaseAgent, "write_blackboard") is False
    assert hasattr(BaseAgent, "append_blackboard") is False

    pid = await bare_row()
    bb = Blackboard(pid, db)
    registry = create_default_registry(open_access=True)
    registry.blackboard = bb
    registry.project_id = pid
    hub = _LLMHub(script=[
        tool_call("bb_write", {"block": "facts", "key": "K1", "summary": "成员写的一条"}),
        "干完了",
    ])
    agent = build_agent(blackboard=bb, llm=hub(), registry=registry, project_id=pid)
    agent._local_sandbox_path = tmp_path          # 本地模式由 rt.start 赋值
    assert await agent.execute("写一条") == "干完了"

    rows = await bb.read()
    assert [r["source"] for r in rows] == [agent.id] == [CARD], "source 列 = 18 位身份证号"
    assert rows[0]["block"] == "facts" and rows[0]["key"] == "K1"
    assert rows[0]["summary"] == "成员写的一条"
    assert tool_messages(hub.tool_messages[0])[0]["content"] == \
        json.dumps({"success": True, "entry_id": rows[0]["id"]}, ensure_ascii=False)

# ═══════════════════════════════════════════════════════════
# 工具循环与错误语义
# ═══════════════════════════════════════════════════════════

async def test_default_cap_is_six_rounds_and_overflow_string_is_verbatim(tmp_path):
    """默认上限 6 轮、跑满返回逐字常量、超限串作为 assistant 落进历史；
 实测 `llm` 被调用次数正好等于 max_iterations（默认 6 次、传 2 则 2 次）"""
    registry = create_default_registry(open_access=True)
    hub = _LLMHub(script=[tool_call("file_list", {"path": "."}) for _ in range(8)])
    agent = build_agent(llm=hub(), registry=registry, project_id="s009-loop")
    agent._local_sandbox_path = tmp_path
    assert await agent.execute("一直调工具") == OVERFLOW_MSG
    assert hub.methods.count("chat_with_tools") == 6
    assert agent._conversation_history[0] == {"role": "user", "content": "一直调工具"}
    assert agent._conversation_history[-1] == {"role": "assistant", "content": OVERFLOW_MSG}
    assert agent.status is AgentStatus.IDLE

    hub2 = _LLMHub(script=[tool_call("file_list", {"path": "."}) for _ in range(5)])
    agent2 = build_agent(llm=hub2(), registry=registry, project_id="s009-loop")
    agent2._local_sandbox_path = tmp_path
    assert await agent2.think_and_respond_with_tools("两轮就够", max_iterations=2) == OVERFLOW_MSG
    assert hub2.methods.count("chat_with_tools") == 2

# ═══════════════════════════════════════════════════════════
# 死代码与永不生效的接线
# ═══════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════
# RuntimeAgent：档案 + 岗位 → 成员
# ═══════════════════════════════════════════════════════════

async def test_profile_fields_map_onto_member_fields():
    """档案字段 → 成员字段的映射；`role = position_title or profile.card_front.title`
 （岗位标题优先，空串时才回落名片正面职称）；`description = profile.card_front.summary`；
 同一个人才换岗位 ⇒ `role` 变化，但个人 `system_prompt` 与 `id` 不变；岗位职责由执行上下文另注"""
    profile = make_profile(id_card=CARD, name="李四", avatar="🐧",
                           system_prompt="你是产品经理",
                           card_front=CardFront(title="资深后端开发", summary="十年经验"))
    placed = build_agent(profile, "开发工程师")
    assert placed.id == CARD and placed.name == "李四" and placed.avatar == "🐧"
    assert placed.role == "开发工程师", "岗位标题优先"
    assert placed.description == "十年经验"

    fallback = build_agent(profile, "")
    assert fallback.role == "资深后端开发", "position_title 为空才回落名片正面职称"
    assert fallback.id == placed.id and fallback.role != placed.role
    assert fallback.system_prompt == "你是产品经理"
    assert placed.system_prompt == fallback.system_prompt

# ═══════════════════════════════════════════════════════════
# execute() 与 ProjectRuntime：接线、启动、唤醒
# ═══════════════════════════════════════════════════════════

class _NullPM:
    """只满足 `ProjectRuntime.__init__` 对 `project_manager.db` 的一次读取"""
    db = None

def assignment(card: str, title: str = "开发工程师", position_id: str = "岗位号从不被读") -> dict:
    """按岗位的入参形状造一条岗位：`{position_id, title, id_card}`

 `position_id` 在 `start` 里从未被使用（只读 `item["id_card"]`
 与 `item.get("title", "")`）⇒ 这里故意塞一个绝不可能被用到的占位串。
 """
    return {"position_id": position_id, "title": title, "id_card": card}

# ─── ProjectRuntime 构造 ───────────────────────────

# ─── / start：接线清单与沙箱决策 ─────────

# ═══════════════════════════════════════════════════════════
# 会话存储、群聊、私聊、停止
# ═══════════════════════════════════════════════════════════

def _serial_probe(seq: list[str], index: int, reply: str):
    """脚本条目：记录"第 index 个成员的 llm 起止"，中间让出一次事件循环

 群聊是**串行**的：三个成员的 llm 起止序列是 `s0,e0,s1,e1,s2,e2`。
 只有当上一成员的协程真的被 `await` 到底时才会出现这个交错序列。
 """
    async def go():
        seq.append(f"s{index}")
        await asyncio.sleep(0)
        seq.append(f"e{index}")
        return reply

    return lambda messages, tools: go()

@pytest.mark.unit
def test_in_memory_history_is_uncapped_and_its_slice_keeps_the_newest():
    """ ①：内存 `rt.chat_history` **无上限、无落盘、从不读回**，
 `get_chat_history(limit=100)` 就是 `chat_history[-limit:]` 过 `_msg_to_dict` ——
 「实测塞 105 条默认取到 100 条、`limit=3` 取到最后 3 条（**保留最新**）」"""
    rt = ProjectRuntime("s009-22", _NullPM())
    for i in range(1, 106):
        rt.chat_history.append(ChatMessage(id=f"m{i}", role="user", content=f"第{i}条",
                                            timestamp=datetime.now()))
    assert len(rt.chat_history) == 105, "没有任何截断"
    default = rt.get_chat_history()
    assert len(default) == 100
    assert [m["id"] for m in default][:2] == ["m6", "m7"]
    assert [m["id"] for m in default][-1] == "m105"
    assert [m["id"] for m in rt.get_chat_history(limit=3)] == ["m103", "m104", "m105"]
    assert sorted(default[0]) == [
        "agent_id", "agent_name", "attachments", "avatar", "chat_type", "content",
        "id", "meta", "role", "timestamp",
    ], "`_msg_to_dict` 固定 10 键（含 meta 与 attachments）"

async def test_the_two_limit_params_point_in_opposite_directions(
    client, project, profiles, stub_llm
):
    """「读接口对得上」：`GET /chat/history` 只给内存那份（未启动时 `{"messages": []}`），
 `GET /conversations?limit=1` 给 DB 那份且 SQL 是 `ORDER BY created_at ASC LIMIT ?`
 **带 limit 拿到的是最旧的一页**；两个同名参数方向相反"""
    pid = await project("存储方向")
    profile = await profiles(name="方向成员")
    # 创建项目会先有一轮 Leader 回复
    assert (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]

    await assign_team(client, pid, {"开发工程师": profile.id_card})
    await start_project(client, pid)
    stub_llm.reset(default="回复一")
    await client.post(f"/projects/{pid}/chat", json={"content": "最早的一句话"})
    stub_llm.reset(default="回复二")
    await client.post(f"/projects/{pid}/chat", json={"content": "较新的一句话"})

    memory = (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]
    assert [m["content"] for m in memory if m["role"] == "user"] == [
        "最早的一句话", "较新的一句话",
    ]
    oldest = (await client.get(f"/projects/{pid}/conversations?limit=1")).json()
    assert len(oldest["conversations"]) == 1
    assert oldest["conversations"][0]["role"] == "assistant"
    assert oldest["conversations"][0]["content"].startswith("理解："), \
        "conversations 的 limit 取的是最早一页（创建轮次的 Leader 回复）"

# ─── 群聊 ─────────────────────────────────────────

# ─── 私聊与错误形状 ───────────────────────────────

# ─── stop ───────────────────────────────────────

# ═══════════════════════════════════════════════════════════
# 汇总缺席证明 + 前端/成员两侧形状 + 控制器与状态机（ … ）
# ═══════════════════════════════════════════════════════════

@pytest.mark.unit
def test_get_info_hardcodes_full_read_and_write_for_every_position():
    """成员侧的"权限"只剩 `get_info` 里写死的全量 ——
 `can_read == can_write == ['tasks','facts','artifacts','failures','claims','delivery']`
 （`BLOCK_IDS` 顺序即此），**每个成员对每块都可读写**；岗位不影响可用权限"""
    assert list(BLOCK_IDS) == ["tasks", "facts", "artifacts", "failures", "claims", "delivery"]
    assert len(BLOCKS) == 6 and list(BLOCKS) == list(BLOCK_IDS)

    leader = build_agent(position_title="团队 Leader")
    auditor = build_agent(position_title="代码审核")
    info = leader.get_info()
    assert info.can_read == info.can_write == list(BLOCK_IDS)
    assert auditor.get_info().can_read == info.can_read, "岗位不影响权限"
    assert set(info.model_dump()) == {
        "id", "name", "role", "description", "avatar", "status", "can_read", "can_write",
    }, "成员侧只有 8 个键，没有任何 grant/deny/phase 字段"

async def test_agents_items_are_eleven_keys_in_order_and_differ_from_member_info(
    client, project, profiles
):
    """`agents` 每项固定 11 键、顺序
 `['id','name','role','description','avatar','status','can_read','can_write','position','id_card','active_task_count']`
 （`get_agents_info` 在 `get_info.model_dump` 之后追加 `position`/`id_card`，
 再追加 `active_task_count`）；
 其中 `status` 是枚举**值**（`"idle"`）而不是 Python 枚举名（`"IDLE"`）；
 成员侧 `get_info` 只有 8 键 ⇒ **两边键名不可互用**"""
    pid = await project("两侧形状")
    prof = await profiles(name="形状成员", avatar="🐧")
    await assign_team(client, pid, {"开发工程师": prof.id_card})
    await start_project(client, pid)

    agents = (await client.get(f"/projects/{pid}/agents")).json()["agents"]
    assert len(agents) == 2, "Leader + 本用例分配的成员"
    member_entry = next(a for a in agents if a["id_card"] == prof.id_card)
    assert list(member_entry) == [
        "id", "name", "role", "description", "avatar", "status",
        "can_read", "can_write", "position", "id_card", "active_task_count",
    ]
    assert member_entry["status"] == "idle" and member_entry["status"] != "IDLE"
    assert member_entry["position"] == "开发工程师"

    member = controller.runtimes[pid].agents[prof.id_card]
    assert list(member.get_info().model_dump()) == [
        "id", "name", "role", "description", "avatar", "status", "can_read", "can_write",
    ], "成员侧没有 position/id_card 两键 ⇒ 前端键名不能喂给成员侧"

async def test_agents_and_blackboard_endpoints_are_projections_of_state(
    client, project
):
    """`GET /agents` 与 `/blackboard` 都是**从 `state` 里挑一个键**
 （`routes.py:50-61`）⇒ 未启动时分别是 `{"agents": []}` 与 `{"blackboard": {}}`，
 且两者都会顺带走一遍 `ensure_runtime`（draft 项目仍不建运行时）"""
    pid = await project("投影端点")
    state = (await client.get(f"/projects/{pid}/state")).json()
    agents = await client.get(f"/projects/{pid}/agents")
    board = await client.get(f"/projects/{pid}/blackboard")
    assert agents.status_code == 200 and agents.json() == {"agents": state["agents"]}
    assert board.status_code == 200 and board.json() == {"blackboard": state["blackboard"]}
    assert pid in controller.runtimes, "新项目创建即启动，读三个端点共用同一运行时"

async def test_entry_endpoint_is_the_only_full_text_source(client, project, profiles):
    """`blackboard` 视图里的条目**不含 `detail`**（六块骨架，
 `entries` 元数据 11 列，含可见范围但不含 detail）；`GET /blackboard/entry/{entry_id}` 是
 全文的入口；不存在 → 404 `{"detail": "条目不存在"}`"""
    pid = await project("全文懒加载")
    prof = await profiles(name="全文成员")
    await assign_team(client, pid, {"开发工程师": prof.id_card})
    await start_project(client, pid)
    rt = controller.runtimes[pid]
    await rt.blackboard.write("facts", "K1", "摘要一行", detail="全文正文", source=prof.id_card)

    view = (await client.get(f"/projects/{pid}/blackboard")).json()["blackboard"]
    assert list(view) == list(BLOCK_IDS) and list(view["facts"]) == ["id", "title", "icon", "entries"]
    entry = view["facts"]["entries"][0]
    assert list(entry) == [
        "id", "project_id", "block", "key", "summary", "status", "superseded_by",
        "source", "visibility", "owner_agent_id", "created_at",
    ]
    assert "detail" not in entry and entry["summary"] == "摘要一行"

    full = await client.get(f"/projects/{pid}/blackboard/entry/{entry['id']}")
    assert full.status_code == 200, full.text
    assert full.json()["entry"]["detail"] == "全文正文"
    missing = await client.get(f"/projects/{pid}/blackboard/entry/999999")
    assert missing.status_code == 404 and missing.json() == {"detail": "条目不存在"}

async def test_self_healing_rebuilds_amnesic_members_while_the_table_keeps_history(
    client, project, profiles, stub_llm, db
):
    """重建出来的是**全新**成员实例 —— `_conversation_history` 与 `rt.chat_history`
 归零、`id_card` 与岗位不变、`conversations` 表里的历史仍在但**没有任何代码回读它**
 成员"失忆"对 API 完全不可见（ 同源）"""
    pid = await project("自愈失忆")
    prof = await profiles(name="失忆成员", avatar="🐰")
    await assign_team(client, pid, {"开发工程师": prof.id_card})
    await start_project(client, pid)
    first = controller.runtimes[pid]
    stub_llm.reset(script=[["先说过", "，的内容"]])
    assert await first.chat_direct(prof.id_card, "第一轮") == "先说过，的内容"
    assert first.chat_history and first.agents[prof.id_card]._conversation_history

    rows_before = await db.fetch_all(
        "SELECT role FROM conversations WHERE project_id = ? ORDER BY created_at ASC", (pid,))
    assert [r["role"] for r in rows_before] == ["assistant", "user", "assistant"], \
        "创建轮次 + 本轮私聊；system 永不落库"

    assert (await client.post(f"/projects/{pid}/sandbox/stop")).status_code == 200
    assert pid not in controller.runtimes and first.started is False

    state = await client.get(f"/projects/{pid}/state")
    assert state.status_code == 200 and state.json()["started"] is True, "自愈后 API 看不出发生过重启"
    healed = controller.runtimes[pid]
    assert healed is not first
    assert [m.role for m in healed.chat_history] == ["assistant", "user", "assistant"], \
        "启动时会从 conversations 表恢复聊天历史"
    assert healed.agents[prof.id_card]._conversation_history == [], "成员进程内会话仍归零"
    assert list(healed.agents)[-1] == prof.id_card, "id_card 与岗位不变"
    assert healed.agents[prof.id_card].position_title == "开发工程师"

    rows_after = await db.fetch_all(
        "SELECT role FROM conversations WHERE project_id = ? ORDER BY created_at ASC", (pid,))
    assert [r["role"] for r in rows_after] == [r["role"] for r in rows_before], \
        "表里的历史原样还在，但没人回读"

