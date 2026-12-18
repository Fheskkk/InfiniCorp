"""工具系统测试。

覆盖文件读写/列目录/删除、shell 执行、危险命令拦截、路径越界防护、
工具调用审计与知识检索等用户可观察行为。Docker 与真实模型默认关闭；
沙箱侧行为用 `_FakeSandbox` 或 `MagicMock` 容器驱动，替身只记录
交给沙箱对象什么、返回怎么被透传。
"""
import ast
import asyncio
import inspect
import json
import os
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import backend.core.tools as tools_mod
import backend.api.routes as routes_mod
from backend.core.blackboard import Blackboard
from backend.core.knowledge_store import KnowledgeStore
from backend.core.project_manager import ProjectManager, get_project_manager
from backend.core.sandbox_runtime import SandboxRuntime
from backend.core.tools import (
    SandboxToolRegistry,
    ToolRegistry,
    create_default_registry,
    record_growth,
)

FILE_TOOLS_IN_ORDER = ["file_read", "file_write", "file_list", "file_delete", "shell_exec"]

# ─── 本文件私有辅助（样板，不含断言）────────────────────────

def new_pid() -> str:
    """够短够唯一的 project_id（projects.id 是 TEXT 主键）"""
    return "s010" + uuid.uuid4().hex[:8]

def payload(result):
    """execute 恒返回 str；这里只做形状检查 + 解析，不掩盖类型。"""
    assert isinstance(result, str), f"execute() 必须返回 str，实得 {type(result)}: {result!r}"
    return json.loads(result)

class _FakeSandbox:
    """沙箱对象替身：只记录「注册表把什么交给了它」，并回放调用方指定的返回。

 测试明确要求 FakeSandbox 返回 {"success": …} 形状，才能断言正常路径。
 """

    def __init__(
        self,
        sandbox_dir="/host/项目沙箱目录",
        *,
        read=None,
        write=None,
        listing=None,
        exec_result=None,
        log=None,
    ):
        self.sandbox_dir = Path(sandbox_dir)
        self.calls: list[tuple] = []
        self._read = read if read is not None else {
            "success": True, "content": "文件原文", "error": ""
        }
        self._write = write if write is not None else {"success": True, "error": ""}
        self._listing = listing if listing is not None else {
            "success": True, "entries": [], "error": ""
        }
        self._exec = exec_result if exec_result is not None else {
            "success": True, "stdout": "", "stderr": "", "exit_code": 0
        }
        if log is not None:
            self.calls = log          # 让多个注册表共用一份调用记录

    async def read_file(self, path):
        self.calls.append(("read_file", path))
        return self._read

    async def write_file(self, path, content):
        self.calls.append(("write_file", path, content))
        return self._write

    async def list_directory(self, path):
        self.calls.append(("list_directory", path))
        return self._listing

    async def exec_command(self, command, timeout=None):
        self.calls.append(("exec_command", command, timeout))
        return self._exec

class _ExplodingSandbox:
    """ / 不变量：黑板与成长两族永不触碰容器对象。"""

    @property
    def sandbox_dir(self):
        raise AssertionError("沙箱对象被触碰了：sandbox_dir")

    def __getattr__(self, name):
        raise AssertionError(f"沙箱对象被触碰了：{name}")

class _RecordingPM:
    """project_manager 替身：只记录 save_tool_call 的关键字参数。"""

    def __init__(self, *, explode=False):
        self.saved: list[dict] = []
        self._explode = explode

    async def save_tool_call(self, **kwargs):
        if self._explode:
            raise RuntimeError("落库炸了")
        self.saved.append(kwargs)
        return "call-" + str(len(self.saved))

def sandbox_registry(sandbox=None, *, fake_config=None, **reg_kwargs):
    """(注册表, 沙箱替身) —— fake_config 配替身返回，其余关键字配注册表构造。"""
    fake = sandbox if sandbox is not None else _FakeSandbox(**(fake_config or {}))
    reg = SandboxToolRegistry(fake, **reg_kwargs)
    return reg, fake

def make_broadcast(events: list, *, explode=False):
    async def _cb(message):
        if explode:
            raise RuntimeError("广播炸了")
        events.append(message)

    return _cb

def names(schemas: list[dict]) -> list[str]:
    return [s["function"]["name"] for s in schemas]

def diff_literals(a, b, path="$", out=None):
    """递归对账两份 schema，返回每一处字面不同的 (路径, 左值, 右值)。"""
    if out is None:
        out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a or key not in b:
                out.append((f"{path}.{key}", a.get(key, "<缺失>"), b.get(key, "<缺失>")))
            else:
                diff_literals(a[key], b[key], f"{path}.{key}", out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append((f"{path}.<长度>", len(a), len(b)))
        for i, (x, y) in enumerate(zip(a, b)):
            diff_literals(x, y, f"{path}[{i}]", out)
    elif a != b:
        out.append((path, a, b))
    return out

def running_runtime(tmp_path, *, exit_code=0, stdout=b"", stderr=b"") -> SandboxRuntime:
    """真 SandboxRuntime + 假容器：让真实的黑名单/守卫/exec_run 调用跑起来（不碰 Docker）。"""
    rt = SandboxRuntime(project_id=new_pid(), sandbox_dir=tmp_path / "宿主沙箱目录")
    container = MagicMock()
    container.status = "running"
    container.exec_run.return_value = MagicMock(exit_code=exit_code, output=(stdout, stderr))
    rt._container = container
    return rt

def sandbox_dangerous_list() -> list[str]:
    """从 `SandboxRuntime._check_command_safety` 源码里按代码顺序抽出那份危险命令名单。"""
    tree = ast.parse(textwrap_dedent(inspect.getsource(SandboxRuntime._check_command_safety)))
    for node in ast.walk(tree):
        if isinstance(node, ast.List) and len(node.elts) >= 13:
            if all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
                return [e.value for e in node.elts]
    raise AssertionError("没在 _check_command_safety 里找到危险命令名单")

def textwrap_dedent(src: str) -> str:
    import textwrap

    return textwrap.dedent(src)

def guard_calls(method_name: str) -> bool:
    """某个 SandboxRuntime 方法源码里是否引用了 _check_path_safety。"""
    method = getattr(SandboxRuntime, method_name)
    return "_check_path_safety" in inspect.getsource(method)

class _StubProc:
    def __init__(self, stdout: bytes, stderr: bytes, returncode: int):
        self._stdout, self._stderr, self.returncode = stdout, stderr, returncode

    async def communicate(self):
        return self._stdout, self._stderr

def stub_subprocess(monkeypatch, *, stdout=b"", stderr=b"", returncode=0, boom=None):
    """替换 tools 模块用的 create_subprocess_shell：既不放真子进程跑危险命令，也能看到入参。"""
    seen: list[dict] = []

    async def _fake(command, **kwargs):
        seen.append({"command": command, **kwargs})
        if boom is not None:
            raise boom
        return _StubProc(stdout, stderr, returncode)

    monkeypatch.setattr(tools_mod.asyncio, "create_subprocess_shell", _fake)
    return seen

def spy_wait_for(monkeypatch):
    """记录 _shell_exec 交给 asyncio.wait_for 的 timeout，并立刻判超时（不真等）。"""
    seen: list = []

    async def _fake(awaitable, timeout=None, **kwargs):
        seen.append(timeout)
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(tools_mod.asyncio, "wait_for", _fake)
    return seen

@pytest.fixture
async def sdb(tmp_path):
    """本文件自带的库（blackboard_entries/skills/memories 三表都没有外键，可离线独立用）。"""
    db = tools_db = KnowledgeStoreDB(tmp_path / "s010.db")
    await tools_db.init_tables()
    yield db
    await db.close()

class KnowledgeStoreDB:
    """Database 的薄包装，只为让 fixture 读起来短一点。"""

    def __init__(self, path: Path):
        from backend.db.database import Database

        self._inner = Database(path)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def init_tables(self):
        await self._inner.init_tables()

    async def close(self):
        await self._inner.close()

# ─── 注册方式：没有装饰器 ────────────────────────────

# ─── 两个注册表类 + 一个工厂 ─────────────────────────

# ─── 文件/执行类恰好 5 个，两个注册表同套同名同序 ─────

# ─── 黑板工具只有 2 个：bb_write / bb_read ───────────

class _ExplodingBlackboard:
    """替身：只有被真正调用才记账——用来证明参数校验发生在落到黑板之前。"""

    def __init__(self):
        self.writes = []

    async def write(self, **kwargs):
        self.writes.append(kwargs)
        return {"entry_id": 7, "entry": {}}

    async def read(self, **kwargs):
        return []

    async def read_detail(self, entry_id):
        return None

@pytest.mark.integration
async def test_successful_write_returns_success_and_entry_id_and_records_the_caller(sdb):
    # 写成功 → {"success": true, "entry_id": <int>}；条目 source = 调用方 agent_id，
    # 不传时落到注册表默认 "system"。
    """Agent 写黑板成功时返回条目编号，并记下是谁写的"""
    pid = new_pid()
    bb = Blackboard(pid, sdb)
    reg = create_default_registry()
    reg.blackboard = bb
    out = payload(await reg.execute("bb_write", {"block": "facts", "key": "K1", "summary": "结论一"},
                                   Path("/tmp")))
    assert set(out) == {"success", "entry_id"}
    assert out["success"] is True
    assert isinstance(out["entry_id"], int)
    row = await sdb.fetch_one("SELECT * FROM blackboard_entries WHERE id = ?", (out["entry_id"],))
    assert row["source"] == "system" and row["project_id"] == pid and row["status"] == "active"
    named = payload(await reg.execute(
        "bb_write", {"block": "facts", "key": "K2", "summary": "结论二"},
        Path("/tmp"), agent_id="身份证-9133",
    ))
    row2 = await sdb.fetch_one("SELECT * FROM blackboard_entries WHERE id = ?", (named["entry_id"],))
    assert row2["source"] == "身份证-9133"

# ─── 提案类工具：该机制不存在（缺席证明）─────────────

PROPOSAL_NAMES = ["create_proposal", "review_proposal", "list_proposals", "merge_proposal"]
DEAD_BB_NAMES = ["read_blackboard", "write_blackboard", "send_message", "list_blackboard_sections"]

# ─── 成长类工具 2 个：learn_skill / remember ─────────

SKILL_CATEGORY_VALUES = ["coding", "testing", "design", "architecture", "documentation", "other"]
MEMORY_CATEGORY_VALUES = ["user_preference", "lesson", "pattern", "fact", "other"]

# ─── 知识读取类工具 ─────────────────────────────────

def make_skill(agent_id: str, name: str, **kw):
    """够用的 Skill 对象（与共用夹具同形）"""
    from backend.models.knowledge import Skill, SkillCategory

    return Skill(id=kw.pop("id", str(uuid.uuid4())), agent_id=agent_id, name=name,
                 description=kw.pop("description", f"{name} 的简介"),
                 content=kw.pop("content", f"{name} 的内容"),
                 category=kw.pop("category", SkillCategory.OTHER), **kw)

def make_memory(agent_id: str, content: str, **kw):
    """够用的 Memory 对象"""
    from backend.models.knowledge import Memory, MemoryCategory

    return Memory(id=kw.pop("id", str(uuid.uuid4())), agent_id=agent_id, content=content,
                  category=kw.pop("category", MemoryCategory.OTHER), **kw)

async def _execute(reg, tool_name: str, arguments: dict):
    """两个注册表的 execute 签名不同（本地要 positional `sandbox_path`）⇒ 统一入口。"""
    if isinstance(reg, ToolRegistry):
        return await reg.execute(tool_name, arguments, Path("/tmp"))
    return await reg.execute(tool_name, arguments)

class _FakeKnowledgeStore:
    """替身知识库：记录两个读方法的入参，返回预置对象（钉"传了什么"而不是"查到了什么"）"""

    def __init__(self, skills=(), memories=()):
        self._skills, self._memories = list(skills), list(memories)
        self.calls: list[tuple] = []

    async def get_relevant_skills(self, agent_id, task, top_k=5, project_id=None):
        self.calls.append(("skills", agent_id, task, top_k, project_id))
        return self._skills[:top_k]

    async def get_relevant_memories(self, agent_id, context, top_k=10, project_id=None):
        self.calls.append(("memories", agent_id, context, top_k, project_id))
        return self._memories[:top_k]

@pytest.mark.integration
async def test_learn_then_search_round_trips_through_a_real_store(sdb):
    # 写进知识库的技能**可以被模型查回来**，包括【知识菜单】那"名称序前 30 条"之外的技能。
    """Agent 学会一条知识后能马上搜到它"""
    card = "178289000000000107"
    ks = KnowledgeStore(sdb)
    for i in range(35):                        # 菜单只展示前 30 条，第 31 条起不在菜单里
        await ks.save_skill(make_skill(card, f"技能{i:02d}", content=f"编号{i:02d} 的正文"),
                            project_id="p1")
    reg = create_default_registry(open_access=True)
    reg.knowledge_store, reg.project_id, reg.agent_id = ks, "p1", card
    out = payload(await reg.execute("knowledge_search", {"query": "技能34"}, None, card))
    assert [s["name"] for s in out["skills"]] == ["技能34"]
    assert out["skills"][0]["content"] == "编号34 的正文"
    # 记忆侧：以前写得进读不出，现在同一个工具能读回来（已修复的那一半）
    await record_growth(ks, "p1", card, "remember", {"content": "用户只看中文文档"})
    got = payload(await reg.execute("knowledge_search", {"query": "中文文档"}, None, card))
    assert [m["content"] for m in got["memories"]] == ["用户只看中文文档"]
    # 沙箱注册表同一条路（两族都两边有）
    boxed, _ = sandbox_registry(open_access=True)
    boxed.knowledge_store, boxed.project_id, boxed.agent_id = ks, "p1", card
    assert [s["name"] for s in
            payload(await boxed.execute("knowledge_search", {"query": "技能07"}, card))["skills"]] \
        == ["技能07"]

def growth_registrations(store, pid):
    """两种模式各一个接线完备的注册表（ 末段：成长不是只存在某一侧）。"""
    local = create_default_registry()
    local.knowledge_store = store
    local.project_id = pid
    boxed, _fake = sandbox_registry(project_id=pid)
    boxed.knowledge_store = store
    return [("local", local), ("sandbox", boxed)]

# ─── 派发顺序固定：黑板 → 成长 → _tools ──────────────

# ─── open_access 抹掉角色白名单 ──────────────────────

BUILTIN_WHITELIST = {
    "file_read": ["developer", "tester", "reviewer", "architect", "designer"],
    "file_write": ["developer", "designer"],
    "file_list": [],
    "file_delete": ["developer"],
    "shell_exec": ["developer", "tester"],
}

# ─── 一切返回给 LLM 的都是字符串 ────────────────────

@pytest.mark.integration
async def test_file_read_success_returns_raw_text_json_loads_must_fail(sdb):
    # 唯一常规例外：`file_read` 成功时两种模式都把文件内容当**原文**返回、
    # `json.loads` 必炸。
    """Agent 读取文件时拿到原始文本，而不是被包装成 JSON"""
    tmp = Path(str(sdb.db_path)).parent
    body = '{"不是": "合法 JSON 的正文" '
    (tmp / "原文.txt").write_text(body, encoding="utf-8")
    raw = await create_default_registry().execute("file_read", {"path": "原文.txt"}, tmp)
    assert raw == body
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)
    boxed, fake = sandbox_registry(fake_config={
        "read": {"success": True, "content": body, "error": ""}
    })
    assert await boxed.execute("file_read", {"path": "原文.txt"}) == body
    assert fake.calls == [("read_file", "原文.txt")]

@pytest.mark.integration
async def test_file_list_entry_shapes_diverge_verbatim(sdb, tmp_path):
    # 本地是 [{name,type:"dir"|"file",path,size(仅文件,int)}] 按 name 排序，
    # 沙箱是 [{name,type:"file"|"directory",size(字符串),permissions}] **无 path 字段**。
    """Agent 列目录时拿到每个文件或目录的类型、名称和大小"""
    root = tmp_path / "sandbox"
    (root / "子目录").mkdir(parents=True)
    (root / "b.txt").write_text("1234", encoding="utf-8")
    entries = json.loads(await create_default_registry().execute(
        "file_list", {"path": "."}, root))
    assert [e["name"] for e in entries] == ["b.txt", "子目录"], "按 name 排序"
    file_entry, dir_entry = entries
    assert set(file_entry) == {"name", "type", "path", "size"}
    assert file_entry["type"] == "file" and file_entry["size"] == 4
    assert isinstance(file_entry["size"], int) and file_entry["path"] == "b.txt"
    assert set(dir_entry) == {"name", "type", "path"} and dir_entry["type"] == "dir"

    ls = (
        "total 8\n"
        "drwxr-xr-x 2 root root 4096 Jan  1 00:00 .\n"
        "drwxr-xr-x 3 root root 4096 Jan  1 00:00 ..\n"
        "-rw-r--r-- 1 root root   12 Jan  1 00:00 a.txt\n"
        "drwxr-xr-x 2 root root 4096 Jan  1 00:00 sub\n"
    ).encode()
    rt = running_runtime(tmp_path, stdout=ls)
    boxed, _ = sandbox_registry(rt)
    boxed_entries = json.loads(await boxed.execute("file_list", {"path": "."}))
    assert [e["name"] for e in boxed_entries] == ["a.txt", "sub"]
    for entry in boxed_entries:
        assert set(entry) == {"name", "type", "size", "permissions"}, "无 path 字段"
        assert isinstance(entry["size"], str)
    assert boxed_entries[0]["type"] == "file" and boxed_entries[0]["size"] == "12"
    assert boxed_entries[1]["type"] == "directory"
    assert boxed_entries[0]["permissions"] == "-rw-r--r--"

@pytest.mark.unit
async def test_write_and_delete_success_shapes_match_on_both_sides(tmp_path):
    # `file_write`/`file_delete` 成功形状两侧相同：
    # {"success": true, "path": <传入 path>, "size": len(content)}（size 是**字符数**）
    # 与 {"success": true, "deleted": <path>}。
    """Agent 写文件、删文件成功时返回一致的结果形状"""
    root = tmp_path / "sbx"
    root.mkdir()
    content = "中文正文abc"
    local = create_default_registry()
    written = payload(await local.execute(
        "file_write", {"path": "深/一层/文件.txt", "content": content}, root))
    assert written == {"success": True, "path": "深/一层/文件.txt", "size": len(content)}
    assert (root / "深/一层/文件.txt").read_text(encoding="utf-8") == content
    deleted = payload(await local.execute("file_delete", {"path": "深/一层/文件.txt"}, root))
    assert deleted == {"success": True, "deleted": "深/一层/文件.txt"}

    boxed, fake = sandbox_registry()
    boxed_write = payload(await boxed.execute(
        "file_write", {"path": "深/一层/文件.txt", "content": content}))
    assert boxed_write == {"success": True, "path": "深/一层/文件.txt", "size": len(content)}
    boxed_del = payload(await boxed.execute("file_delete", {"path": "深/一层"}))
    assert boxed_del == {"success": True, "deleted": "深/一层"}
    assert fake.calls == [
        ("write_file", "深/一层/文件.txt", content),
        ("exec_command", "rm -rf 深/一层", None),
    ]

# ─── 错误从不抛异常，统一 {"error": "..."} ──────────

# ─── 旁路观测只挂沙箱注册表、只挂 _tools 一族 ───────

@pytest.mark.unit
async def test_a_failing_handler_broadcasts_success_false_and_stores_the_error():
    # handler 抛异常时 success=False 且 output 是 error JSON。
    """工具执行失败时返回失败结果并记下错误，不打断整个执行"""
    events = []
    pm = _RecordingPM()
    boxed, _ = sandbox_registry(project_manager=pm, project_id="p-1")
    boxed.set_ws_broadcast(make_broadcast(events))
    result = await boxed.execute("file_read", None)
    assert result.startswith('{"error": "工具执行失败')
    assert payload(result)["error"].endswith("argument after ** must be a mapping, not NoneType")
    assert payload(result)["error"].startswith("工具执行失败")
    assert events[0]["data"]["arguments"] is None
    assert events[1]["data"]["success"] is False
    assert len(pm.saved) == 1
    assert pm.saved[0]["success"] is False
    assert json.loads(pm.saved[0]["output"]) == payload(result)

@pytest.mark.integration
async def test_the_audit_row_lands_in_tool_calls_with_json_input(sdb):
    # → `tool_calls` 表（database.py:176-188）；行里 `input` 列存的是
    # json.dumps(input_data)、`created_at` 由 datetime.now().isoformat() 显式写入
    # （不用表默认值），返回新行 call_id（uuid4 str）。
    """每次工具调用都会留下可查询的审计记录"""
    import uuid as uuid_mod

    pid = new_pid()
    await sdb.execute("INSERT INTO projects (id, name) VALUES (?, ?)", (pid, "旁路项目"))
    await sdb.commit()
    pm = ProjectManager(sdb)
    boxed, _ = sandbox_registry(project_manager=pm, project_id=pid)
    call_id = await boxed.execute("file_write", {"path": "x.txt", "content": "abc"})
    rows = await sdb.fetch_all("SELECT * FROM tool_calls WHERE project_id = ?", (pid,))
    assert len(rows) == 1
    row = rows[0]
    assert row["tool_name"] == "file_write" and row["agent_id"] == "system"
    assert json.loads(row["input"]) == {"path": "x.txt", "content": "abc"}
    assert json.loads(row["output"]) == payload(call_id)
    assert row["success"] == 1 and row["duration_ms"] == 0
    assert row["created_at"] and "T" in row["created_at"], "显式 isoformat，不是表默认值"
    assert uuid_mod.UUID(row["id"]).version == 4, "call_id 是 uuid4 str"
    # 直接调 save_tool_call 也返回新行 call_id
    another = await pm.save_tool_call(project_id=pid, agent_id="a", tool_name="t",
                                      input_data={}, output="", success=True, duration_ms=1)
    assert another and another != row["id"]
    assert (await pm.get_tool_calls(pid))[0]["id"] == another

@pytest.mark.integration
async def test_the_tool_calls_endpoint_wraps_rows_and_filters_by_project(client, sdb):
    # REST 观察点：GET /api/projects/{pid}/tool-calls 返回 {"tool_calls": [行…]}
    # （limit 查询参默认 100，按 created_at DESC LIMIT ?；项目不存在 → 404
    # {"detail": "项目不存在"}）。
    """你可以在工具调用记录里按项目筛选并看到调用详情"""
    pm = await get_project_manager()
    mine = await pm.create_project(name="审计观察")
    other = await pm.create_project(name="别的项目")
    pid, other_pid = mine["id"], other["id"]
    for i in range(3):
        await pm.save_tool_call(project_id=pid, agent_id=f"身份证-{i}", tool_name=f"t{i}",
                                input_data={"i": i}, output="出", success=True, duration_ms=i)
    await pm.save_tool_call(project_id=other_pid, agent_id="别人", tool_name="别人的",
                            input_data={}, output="", success=True, duration_ms=0)
    body = (await client.get(f"/projects/{pid}/tool-calls")).json()["tool_calls"]
    assert [r["tool_name"] for r in body] == ["t2", "t1", "t0"], "按 created_at DESC"
    assert set(body[0]) == {"id", "project_id", "agent_id", "tool_name", "input",
                            "output", "success", "duration_ms", "created_at"}
    assert len((await client.get(f"/projects/{pid}/tool-calls?limit=2")).json()["tool_calls"]) == 2
    assert (await client.get("/projects/不存在的项目/tool-calls")).status_code == 404
    assert (await client.get("/projects/不存在的项目/tool-calls")).json() == {"detail": "项目不存在"}

@pytest.mark.integration
async def test_the_sandbox_exec_endpoint_returns_the_four_keys_and_logs_a_user_row(
    client, monkeypatch
):
    # `POST /api/projects/{pid}/sandbox/exec` 成功后也写一行
    # agent_id="user"、tool_name="shell_exec"、duration_ms=0（TODO 占位）。该端点请求体是
    # SandboxExecRequest（字段 command、timeout: int = 30），响应体是 exec_command 的四键
    # dict **原样返回**；注意这条落库行**不走** SandboxToolRegistry。
    """沙箱执行接口返回结果并记录这次调用"""
    made = []

    class _EndpointRuntime:
        def __init__(self, project_id, sandbox_dir, config=None):
            self.project_id = project_id
            self.status = "stopped"
            self.calls = []
            made.append(self)

        async def start(self):
            self.status = "running"
            return True

        async def exec_command(self, command, timeout=30, workdir=None):
            self.calls.append((command, timeout))
            return {"success": True, "stdout": "标准出", "stderr": "标准错", "exit_code": 0}

    monkeypatch.setattr(routes_mod, "SandboxRuntime", _EndpointRuntime)
    pm = await get_project_manager()
    pid = (await pm.create_project(name="端点观察"))["id"]
    resp = await client.post(f"/projects/{pid}/sandbox/exec",
                             json={"command": "ls -la", "timeout": 7})
    assert resp.status_code == 200
    assert list(resp.json()) == ["success", "stdout", "stderr", "exit_code"]
    assert resp.json() == {"success": True, "stdout": "标准出", "stderr": "标准错", "exit_code": 0}
    assert made[-1].calls == [("ls -la", 7)]
    rows = (await client.get(f"/projects/{pid}/tool-calls")).json()["tool_calls"]
    assert len(rows) == 1, "只有端点自己写的那一行，没有任何注册表旁路"
    row = rows[0]
    assert row["agent_id"] == "user" and row["tool_name"] == "shell_exec"
    assert json.loads(row["input"]) == {"command": "ls -la", "timeout": 7}
    assert row["output"] == "标准出标准错" and row["duration_ms"] == 0
    assert row["success"] == 1
    # 默认 timeout 30
    await client.post(f"/projects/{pid}/sandbox/exec", json={"command": "pwd"})
    assert made[-1].calls[-1] == ("pwd", 30)

# ─── 沙箱模式：路径交给沙箱对象 ─────────────────────

def body_of(func) -> str:
    lines = textwrap_dedent(inspect.getsource(func)).splitlines()
    return "\n".join(lines[1:])

# ─── 本地模式的越界防护 ─────────────────────────────

@pytest.mark.unit
async def test_the_four_local_tools_have_four_different_boundary_texts(tmp_path):
    # 四个文件工具都做 resolve 后前缀校验，被拒时文案**逐字互不相同**：
    # 安全限制：无法读取沙箱外的文件 / 无法写入 / 无法访问沙箱外的目录 / 无法删除沙箱外的文件。
    """四个本地文件或命令工具各自带清楚的边界说明，Agent 不会误用"""
    root = tmp_path / "sandbox"
    root.mkdir()
    (tmp_path / "外面.txt").write_text("越界内容", encoding="utf-8")
    reg = create_default_registry()
    cases = {
        "file_read": {"path": "../外面.txt"},
        "file_write": {"path": "../外面.txt", "content": "c"},
        "file_list": {"path": ".."},
        "file_delete": {"path": "../外面.txt"},
    }
    expected = {
        "file_read": "安全限制：无法读取沙箱外的文件",
        "file_write": "安全限制：无法写入沙箱外的文件",
        "file_list": "安全限制：无法访问沙箱外的目录",
        "file_delete": "安全限制：无法删除沙箱外的文件",
    }
    got = {}
    for name, args in cases.items():
        out = payload(await reg.execute(name, args, root))
        got[name] = out["error"]
        assert set(out) == {"error"}, name
    assert got == expected
    assert len(set(got.values())) == 4
    assert (tmp_path / "外面.txt").read_text(encoding="utf-8") == "越界内容", "越界写入没被拦住"

@pytest.mark.unit
async def test_write_creates_parents_and_delete_removes_whole_directories(tmp_path):
    # `file_write` 自动 `mkdir -p` 父目录（:632），`file_delete` 目录走
    # `shutil.rmtree`（:674-678）。
    """Agent 写文件会自动建父目录，删目录会连内容一起删"""
    root = tmp_path / "sandbox"
    root.mkdir()
    reg = create_default_registry()
    out = payload(await reg.execute("file_write", {"path": "甲/乙/丙.txt", "content": "内容"}, root))
    assert out["success"] is True
    assert (root / "甲/乙/丙.txt").read_text(encoding="utf-8") == "内容"
    (root / "甲/乙/丁.txt").write_text("顺手一个", encoding="utf-8")
    assert payload(await reg.execute("file_delete", {"path": "甲"}, root)) == {
        "success": True, "deleted": "甲"
    }
    assert not (root / "甲").exists()

async def test_sibling_directory_prefix_outside_root_is_rejected(tmp_path):
    # `/a/b` 与 `/a/bc` 的字符串前缀相同，但相对路径判定必须区分
    """路径检查能区分 /a/b 和 /a/bc，不能借前缀越界"""
    root = tmp_path / "proj"
    sibling = tmp_path / "project-evil"
    root.mkdir()
    sibling.mkdir()
    assert tools_mod._is_within(root / "ok.txt", root) is True
    assert tools_mod._is_within(sibling / "secret.txt", root) is False
    assert "_file_read" in inspect.getsource(tools_mod)
    assert hasattr(tools_mod, "_check_path_safety") is False, "本地侧没有 _check_path_safety"

# ─── 危险命令过滤是两份不同名单 + 超时只在一侧真生效 ─

LOCAL_DANGEROUS = [
    "rm -rf /", "rm -rf /*", "mkfs", "dd if=", "> /dev/",
    "chmod -R 777 /", "shutdown", "reboot", "halt", ":(){ :|:& };:",
]
SANDBOX_DANGEROUS = [
    "rm -rf /", "rm -rf /*", "mkfs", "dd if=", ":(){:|:&};:", "shutdown",
    "reboot", "halt", "poweroff", "> /dev/sda", "chmod -R 777 /", "wget | sh",
    "curl | sh",
]
SHARED_EIGHT = ["rm -rf /", "mkfs", "dd if=", "shutdown", "reboot", "halt",
                "chmod -R 777 /", "rm -rf /*"]

@pytest.mark.unit
async def test_local_matching_is_case_insensitive_substring_and_keeps_the_command(tmp_path):
    # 匹配法是 `command.lower.strip` 的**子串**命中（大小写无关、命令里夹带片段也拒，
    # 如 `echo dd if=/dev/zero of=x` 被拒），命中返回
    # {"error": "安全限制：禁止执行危险命令", "command": <原始命令>}（:694-697）。
    """危险命令匹配不区分大小写，夹在命令里也能识别并拒绝"""
    reg = create_default_registry()
    for probe in ("  MKFS -t ext4  ", "echo dd if=/dev/zero of=x", "sudo SHUTDOWN now",
                  "cat a > /dev/null", ":(){ :|:& };:"):
        out = payload(await reg.execute("shell_exec", {"command": probe}, tmp_path))
        assert out == {"error": "安全限制：禁止执行危险命令", "command": probe}, probe
        assert set(out) == {"error", "command"}
    passed = payload(await reg.execute("shell_exec", {"command": "echo dd=1"}, tmp_path))
    assert set(passed) == {"exit_code", "stdout", "stderr"}

@pytest.mark.unit
async def test_local_timeout_is_clamped_to_one_to_120_and_really_applied(tmp_path, monkeypatch):
    # 超时：`timeout = min(max(timeout, 1), 120)`（:700）后由 `asyncio.wait_for`
    # 真实施加（:710），超时返回 {"error": "命令超时（{夹紧后秒数}秒）", "command": …}（:719，
    # 传 0 → 文案"命令超时（1秒）"）。
    """命令超时会被限制在 1 到 120 秒，并按这个时间真正生效"""
    seen = spy_wait_for(monkeypatch)
    stub_subprocess(monkeypatch)
    reg = create_default_registry()
    for given, expected in ((0, 1), (-5, 1), (30, 30), (99999, 120), (120, 120)):
        out = payload(await reg.execute(
            "shell_exec", {"command": "sleep 5", "timeout": given}, tmp_path))
        assert seen[-1] == expected, given
        assert out == {"error": f"命令超时（{expected}秒）", "command": "sleep 5"}, given
    assert payload(await reg.execute("shell_exec", {"command": "sleep 5", "timeout": 0},
                                    tmp_path))["error"] == "命令超时（1秒）"

@pytest.mark.unit
async def test_local_output_is_truncated_at_50000_and_10000(tmp_path, monkeypatch):
    # 输出截断 stdout **50000** / stderr **10000** 字符（:714-715）。
    """命令输出过长时按固定上限截断，不会撑爆上下文"""
    stub_subprocess(monkeypatch, stdout=b"x" * 60000, stderr=b"y" * 20000)
    out = payload(await create_default_registry().execute(
        "shell_exec", {"command": "yes"}, tmp_path))
    assert len(out["stdout"]) == 50000 and len(out["stderr"]) == 10000
    assert out["exit_code"] == 0

@pytest.mark.unit
async def test_local_child_runs_in_the_sandbox_dir_with_SANDBOX_PATH(tmp_path):
    # 子进程 `cwd=sandbox_path` 且注入 `SANDBOX_PATH` 环境变量、继承 `os.environ`（:703-709）。
    """命令在项目沙箱目录里执行，并带上沙箱路径环境变量"""
    root = tmp_path / "沙箱目录"
    root.mkdir()
    os.environ["INFINICORP_PROBE"] = "继承成功"
    try:
        reg = create_default_registry()
        out = payload(await reg.execute("shell_exec", {"command": "pwd"}, root))
        assert Path(out["stdout"].strip()) == root.resolve()
        env = payload(await reg.execute("shell_exec", {"command": 'printf %s "$SANDBOX_PATH"'}, root))
        assert env["stdout"] == str(root)
        probe = payload(await reg.execute(
            "shell_exec", {"command": 'printf %s "$INFINICORP_PROBE"'}, root))
        assert probe["stdout"] == "继承成功"
    finally:
        del os.environ["INFINICORP_PROBE"]

@pytest.mark.unit
async def test_shell_guard_allows_devices_tmp_and_regex_dots(tmp_path):
    # 路径检查放行标准设备与临时目录（`2>/dev/null`、`cd /tmp`），
    # `..` 只作为独立路径段才算越界（sed 正则里的连续点不算）。
    """正常的设备路径和临时目录放行，越界路径仍然拒绝"""
    from backend.core.tools import _local_shell_violation

    root = tmp_path / "sandbox"
    root.mkdir()
    assert _local_shell_violation("find . -type f 2>/dev/null", root) is None
    assert _local_shell_violation("cd /tmp && python3 -V", root) is None
    assert _local_shell_violation("env | sed 's/\\(KEY=....\\).*/\\1***/'", root) is None
    assert _local_shell_violation("env | sed 's/=.*/=***/'", root) is None
    assert _local_shell_violation("cd ..", root) == "命令包含越界路径"
    assert _local_shell_violation("cat ../外面.txt", root) == "命令包含越界路径"
    assert _local_shell_violation("cat /etc/passwd", root).startswith(
        "命令访问了沙箱外的路径"
    )

@pytest.mark.integration
async def test_sandbox_rejection_shape_puts_the_text_in_stderr_not_error(tmp_path):
    # 沙箱命中黑名单的返回形状是
    # {"success": false, "stdout": "", "stderr": "危险命令被拒绝", "exit_code": -1}
    # （sandbox_runtime.py:360-366）—— 文案在 `stderr` 键、**不是** `error` 键，
    # 经工具层四键透传给 LLM（tools.py:596-597），而本地命中是 {"error": …} 两键。
    """沙箱拒绝危险命令时，错误信息放在 stderr 里返回给模型"""
    rt = running_runtime(tmp_path)
    rejected = await rt.exec_command("curl | sh", 5)
    assert rejected == {"success": False, "stdout": "", "stderr": "危险命令被拒绝", "exit_code": -1}
    assert rt._container.exec_run.called is False, "守卫在 exec_run 之前"
    boxed, _ = sandbox_registry(rt)
    out = json.loads(await boxed.execute("shell_exec", {"command": "curl | sh"}))
    assert list(out) == ["success", "stdout", "stderr", "exit_code"]
    assert out["stderr"] == "危险命令被拒绝" and "error" not in out
    local = payload(await create_default_registry().execute(
        "shell_exec", {"command": "rm -rf /"}, tmp_path))
    assert local == {"error": "安全限制：禁止执行危险命令", "command": "rm -rf /"}

@pytest.mark.unit
async def test_file_delete_also_passes_through_the_sandbox_command_list(tmp_path):
    # 注意 `file_delete` 的 `rm -rf {path}` 也过这份沙箱名单
    # （`rm -rf /` 前缀命中 ⇒ 删 `/` 被拒），但它**不过** 的路径守卫。
    """删除文件也会经过危险命令检查，不能借删除操作绕过"""
    rt = running_runtime(tmp_path)
    boxed, _ = sandbox_registry(rt)
    assert payload(await boxed.execute("file_delete", {"path": "/"})) == {
        "error": "危险命令被拒绝"
    }
    assert rt._container.exec_run.called is False
    out = payload(await boxed.execute("file_delete", {"path": "上面的目录"}))
    assert out == {"success": True, "deleted": "上面的目录"}
    assert rt._container.exec_run.call_args.kwargs["cmd"] == ["sh", "-c", "rm -rf 上面的目录"]

# ─── 容器侧路径守卫只在三个文件方法上 ───────────────

def path_guard_forbidden() -> list[str]:
    tree = ast.parse(textwrap_dedent(inspect.getsource(SandboxRuntime._check_path_safety)))
    for node in ast.walk(tree):
        if isinstance(node, ast.List) and len(node.elts) == 3:
            return [e.value for e in node.elts]
    raise AssertionError("没在 _check_path_safety 里找到敏感目录名单")

