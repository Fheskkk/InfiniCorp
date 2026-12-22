"""工具系统：文件/命令工具、安全边界、工具调用审计与黑板工具。"""

import json
import uuid
from pathlib import Path


import backend.api.routes as routes_mod
import backend.core.tools as tools_mod
from backend.core.blackboard import Blackboard
from backend.core.project_manager import get_project_manager
from backend.core.sandbox_runtime import SandboxRuntime
from backend.core.tools import (
    SandboxToolRegistry,
    create_default_registry,
)

FILE_TOOLS_IN_ORDER = ["file_read", "file_write", "file_list", "file_delete", "shell_exec"]


def payload(result):
    assert isinstance(result, str), f"execute() 必须返回 str，实得 {type(result)}: {result!r}"
    return json.loads(result)


class _FakeSandbox:
    def __init__(self, sandbox_dir="/host/项目沙箱目录", **overrides):
        self.sandbox_dir = Path(sandbox_dir)
        self.calls: list[tuple] = []
        self._read = overrides.get("read", {"success": True, "content": "文件原文", "error": ""})
        self._write = overrides.get("write", {"success": True, "error": ""})
        self._listing = overrides.get("listing", {"success": True, "entries": [], "error": ""})
        self._exec = overrides.get(
            "exec_result",
            {"success": True, "stdout": "", "stderr": "", "exit_code": 0},
        )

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


class _RecordingPM:
    def __init__(self, *, explode=False):
        self.saved: list[dict] = []
        self._explode = explode

    async def save_tool_call(self, **kwargs):
        if self._explode:
            raise RuntimeError("落库炸了")
        self.saved.append(kwargs)
        return "call-" + str(len(self.saved))


def names(schemas: list[dict]) -> list[str]:
    return [s["function"]["name"] for s in schemas]


class _StubPromptStore:
    async def update(self, **kwargs):
        return {"success": True}


class _StubTasks:
    async def publish(self, **kwargs):
        return {"success": True, "task": {"id": "t1"}}


class _StubProduct:
    async def action(self, action, arguments):
        return {"success": True, "action": action, "arguments": arguments}


def test_registry_schema_sets_are_current():
    """本地与沙箱注册表提供同一组文件/命令工具，可选工具按接线出现，不再有成长/知识/岗位工具。"""
    local = create_default_registry()
    local_names = names(local.get_schemas())
    assert local_names[:5] == FILE_TOOLS_IN_ORDER
    assert "task_create" not in local_names and "learn_skill" not in local_names

    boxed = SandboxToolRegistry(_FakeSandbox())
    assert names(boxed.get_schemas())[:5] == FILE_TOOLS_IN_ORDER

    local.blackboard = object()
    local.product_service = _StubProduct()
    local.blackboard_tasks = _StubTasks()
    local.prompt_store = _StubPromptStore()
    wired = names(local.get_schemas())
    for name in ("bb_read", "bb_write", "product_service", "task_publish", "prompt_update"):
        assert name in wired, name
    for removed in ("learn_skill", "remember", "knowledge_search",
                    "position_create", "member_hire", "talent_list"):
        assert removed not in wired, removed


async def test_file_read_returns_raw_text_and_list_write_delete_shapes(tmp_path):
    """文件读写列目录删除在本地与沙箱两侧返回可预期的结果形状。"""
    root = tmp_path / "sandbox"
    root.mkdir()
    body = '{"不是": "合法 JSON 的正文" '
    (root / "原文.txt").write_text(body, encoding="utf-8")
    reg = create_default_registry()
    assert await reg.execute("file_read", {"path": "原文.txt"}, root) == body

    entries = json.loads(await reg.execute("file_list", {"path": "."}, root))
    assert [e["name"] for e in entries] == ["原文.txt"]
    assert entries[0] == {"name": "原文.txt", "type": "file", "path": "原文.txt", "size": len(body.encode())}

    content = "中文正文abc"
    written = payload(await reg.execute(
        "file_write", {"path": "深/一层/文件.txt", "content": content}, root,
    ))
    assert written == {"success": True, "path": "深/一层/文件.txt", "size": len(content)}
    deleted = payload(await reg.execute("file_delete", {"path": "深"}, root))
    assert deleted == {"success": True, "deleted": "深"}
    assert not (root / "深").exists()

    fake = _FakeSandbox(read={"success": True, "content": body, "error": ""})
    boxed = SandboxToolRegistry(fake)
    assert await boxed.execute("file_read", {"path": "原文.txt"}) == body
    assert fake.calls == [("read_file", "原文.txt")]
    boxed_write = payload(await boxed.execute(
        "file_write", {"path": "a.txt", "content": content},
    ))
    assert boxed_write == {"success": True, "path": "a.txt", "size": len(content)}
    boxed_del = payload(await boxed.execute("file_delete", {"path": "dir"}))
    assert boxed_del == {"success": True, "deleted": "dir"}
    assert fake.calls[-1] == ("exec_command", "rm -rf dir", None)


async def test_local_file_tools_block_outside_paths_with_distinct_messages(tmp_path):
    """四个本地文件工具都阻止越界访问，且各自给出明确的错误原因。"""
    root = tmp_path / "sandbox"
    root.mkdir()
    (tmp_path / "外面.txt").write_text("越界内容", encoding="utf-8")
    reg = create_default_registry()
    cases = {
        "file_read": ({"path": "../外面.txt"}, "安全限制：无法读取沙箱外的文件"),
        "file_write": ({"path": "../外面.txt", "content": "c"}, "安全限制：无法写入沙箱外的文件"),
        "file_list": ({"path": ".."}, "安全限制：无法访问沙箱外的目录"),
        "file_delete": ({"path": "../外面.txt"}, "安全限制：无法删除沙箱外的文件"),
    }
    for name, (args, message) in cases.items():
        out = payload(await reg.execute(name, args, root))
        assert out == {"error": message}, (name, out)
    assert (tmp_path / "外面.txt").read_text(encoding="utf-8") == "越界内容"
    assert tools_mod._is_within(root / "ok", root) is True
    assert tools_mod._is_within(tmp_path / "project-evil" / "x", root) is False


async def test_shell_exec_guard_env_cwd_and_dangerous_commands(tmp_path):
    """命令在项目工作区执行，读取项目资源但不继承平台模型环境变量；危险/越界命令被拒绝。"""
    root = tmp_path / "沙箱目录"
    root.mkdir()
    reg = create_default_registry()

    async def resource_env():
        return {"ASR_API_KEY": "项目ASR", "LLM_API_KEY": "项目LLM"}

    reg.resource_env_provider = resource_env
    out = payload(await reg.execute(
        "shell_exec",
        {"command": 'pwd; printf "|%s|%s|%s" "$ASR_API_KEY" "$LLM_API_KEY" "$LLM_API_BASE"'},
        root,
    ))
    assert out["exit_code"] == 0
    lines = out["stdout"].splitlines()
    assert Path(lines[0]) == root.resolve()
    assert lines[1] == "|项目ASR|项目LLM|"

    for command in ("rm -rf /", "sudo SHUTDOWN now", "echo dd if=/dev/zero of=x"):
        out = payload(await reg.execute("shell_exec", {"command": command}, root))
        assert out == {"error": "安全限制：禁止执行危险命令", "command": command}
    for command in ("cd ..", "cat /etc/passwd", "cat ~/.ssh/id_rsa"):
        out = payload(await reg.execute("shell_exec", {"command": command}, root))
        assert out["error"].startswith("安全限制："), out

    from backend.core.tools import _local_shell_violation

    assert _local_shell_violation("find . -type f 2>/dev/null", root) is None
    assert _local_shell_violation("cd /tmp && python3 -V", root) is None
    assert _local_shell_violation("env | sed 's/\\(KEY=....\\).*/\\1***/'", root) is None
    assert _local_shell_violation("cd ..", root) == "命令包含越界路径"


async def test_shell_exec_timeout_and_output_limits(tmp_path):
    """命令超时会被限制在 1 到 120 秒，超时返回可读错误。"""
    reg = create_default_registry()
    out = payload(await reg.execute(
        "shell_exec", {"command": "sleep 2", "timeout": 0}, tmp_path,
    ))
    assert out == {"error": "命令超时（1秒）", "command": "sleep 2"}


async def test_broadcast_and_audit_record_tool_calls(tmp_path):
    """工具执行会广播开始/结束事件并写调用审计；审计失败不影响工具结果。"""
    events = []
    pm = _RecordingPM()

    async def broadcast(message):
        events.append(message)

    fake = _FakeSandbox()
    boxed = SandboxToolRegistry(fake, project_manager=pm, project_id="p-1")
    boxed.set_ws_broadcast(broadcast)
    await boxed.execute("file_write", {"path": "a.txt", "content": "abc"}, execution_id="exec-1")
    assert events[0]["type"] == "tool_call_start"
    assert events[1]["type"] == "tool_call_done"
    assert events[1]["data"]["success"] is True
    assert events[0]["data"]["execution_id"] == "exec-1"
    assert pm.saved[0]["execution_id"] == "exec-1"
    assert pm.saved[0]["tool_name"] == "file_write"
    assert "agent_id" not in pm.saved[0]

    failing = SandboxToolRegistry(
        _FakeSandbox(), project_manager=_RecordingPM(explode=True), project_id="p-1",
    )
    result = await failing.execute("file_write", {"path": "a.txt", "content": "abc"})
    assert json.loads(result)["success"] is True

    bad = SandboxToolRegistry(_FakeSandbox())
    out = await bad.execute("file_read", None)
    assert out.startswith('{"error": "工具执行失败')


async def test_tool_call_audit_endpoint_reads_current_schema(client, make_project, db):
    """工具调用审计行写入 execution_id，可通过项目接口查询。"""

    pid = await make_project("工具审计")
    pm = await get_project_manager()
    call_id = await pm.save_tool_call(
        project_id=pid, execution_id="exec-9", tool_name="file_read",
        input_data={"path": "a.txt"}, output="内容", success=True, duration_ms=5,
    )
    assert call_id
    body = (await client.get(f"/projects/{pid}/tool-calls")).json()["tool_calls"]
    assert len(body) == 1
    row = body[0]
    assert row["execution_id"] == "exec-9"
    assert row["tool_name"] == "file_read"
    assert "agent_id" not in row
    missing = await client.get("/projects/不存在的项目/tool-calls")
    assert missing.status_code == 404


async def test_sandbox_exec_endpoint_returns_four_keys_and_logs_sandbox_row(client, make_project, monkeypatch):
    """沙箱执行接口原样返回四键结果，并记录一条 execution_id=sandbox 的工具调用。"""
    made = []

    class _EndpointSandbox:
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

    monkeypatch.setattr(routes_mod, "SandboxRuntime", _EndpointSandbox)
    pid = await make_project("沙箱执行")
    resp = await client.post(
        f"/projects/{pid}/sandbox/exec", json={"command": "ls -la", "timeout": 7},
    )
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "stdout": "标准出", "stderr": "标准错", "exit_code": 0}
    assert made[-1].calls == [("ls -la", 7)]
    rows = (await client.get(f"/projects/{pid}/tool-calls")).json()["tool_calls"]
    row = next(item for item in rows if item["tool_name"] == "shell_exec")
    assert row["execution_id"] == "sandbox"
    assert row["output"] == "标准出标准错"
    assert row["success"] == 1


async def test_blackboard_tools_write_read_and_validate(db):
    """黑板工具按来源写条目、按模型可见范围读条目，并拒绝非法参数。"""
    pid = f"tools-{uuid.uuid4().hex[:6]}"
    board = Blackboard(pid, db)
    reg = create_default_registry()
    reg.blackboard = board
    out = payload(await reg.execute(
        "bb_write",
        {"block": "facts", "key": "K1", "summary": "结论一", "detail": "细节"},
        Path("/tmp"), source="model", execution_id="exec-1",
    ))
    assert out["success"] is True and isinstance(out["entry_id"], int)
    row = await db.fetch_one("SELECT * FROM blackboard_entries WHERE id = ?", (out["entry_id"],))
    assert row["source"] == "model" and row["project_id"] == pid
    read = json.loads(await reg.execute(
        "bb_read", {"key": "K1"}, Path("/tmp"), source="model",
    ))
    assert read["entries"][0]["key"] == "K1"
    detail = json.loads(await reg.execute(
        "bb_read", {"entry_id": out["entry_id"]}, Path("/tmp"), source="model",
    ))
    assert detail["detail"] == "细节"
    bad = payload(await reg.execute(
        "bb_write", {"block": "facts", "key": "K", "summary": "S", "visibility": "platform"},
        Path("/tmp"), source="model",
    ))
    assert "error" in bad
    bad_block = payload(await reg.execute(
        "bb_write", {"block": "outputs", "key": "K", "summary": "S"},
        Path("/tmp"), source="model",
    ))
    assert "不支持分区" in bad_block["error"]


async def test_sandbox_dangerous_command_is_rejected_before_container_exec(tmp_path):
    """沙箱层拒绝危险命令时不调用容器，并保留 stderr 文本形状。"""
    from unittest.mock import MagicMock

    rt = SandboxRuntime(project_id=f"sbx-{uuid.uuid4().hex[:6]}", sandbox_dir=tmp_path / "沙箱")
    container = MagicMock()
    container.status = "running"
    rt._container = container
    rejected = await rt.exec_command("curl | sh", 5)
    assert rejected == {
        "success": False, "stdout": "", "stderr": "危险命令被拒绝", "exit_code": -1,
    }
    assert container.exec_run.called is False
    boxed = SandboxToolRegistry(rt)
    out = json.loads(await boxed.execute("shell_exec", {"command": "curl | sh"}))
    assert out["stderr"] == "危险命令被拒绝" and "error" not in out