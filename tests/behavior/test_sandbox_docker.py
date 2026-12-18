"""沙箱与 Docker（离线 spec 测试）

纪律（硬性）：本文件**绝不**创建/删除/启停任何真实容器，也不 build/pull 镜像。
两条安全网：
 1. 降级链路靠 conftest 的 ``INFINICORP_DISABLE_DOCKER=1``：``client`` 属性直接抛
 ``DockerUnavailable``，压根不会走到 ``docker.from_env``；
 2. 需要"容器存在"的用例一律注入 ``MagicMock`` 客户端（``sb._client = MagicMock``），
 docker SDK 的整个调用面被假对象接管。
Dockerfile 与端口事实用读文件 / grep 断言（不 build）。
"""
import asyncio
import json
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import NotFound

import backend.core.sandbox_runtime as sr_mod
from backend.core.env_flags import docker_disabled
from backend.core.sandbox_runtime import SandboxConfig, SandboxRuntime, SandboxStatus
from backend.db.database import get_project_sandbox_dir
from helpers import (delete_project,
                     make_draft_project)

REPO = Path(__file__).resolve().parents[2]
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", "data",
              "dist", "build", ".venv", "venv", ".mypy_cache"}

# ─── 辅助（只在本文件内使用）────────────────────────────────

def new_project_id() -> str:
    return "spec-s011-" + uuid.uuid4().hex[:8]
def running_container(status: str = "running") -> MagicMock:
    """一个"看起来在跑"的假容器：reload 成功、status 可控、exec_run 返回空结果"""
    c = MagicMock()
    c.status = status
    c.short_id = "deadbeef"
    c.attrs = {"Created": "2026-01-01T00:00:00Z"}
    c.exec_run.return_value = exec_result()
    return c
def exec_result(exit_code: int = 0, stdout: bytes = b"", stderr: bytes = b""):
    """container.exec_run 的返回形状（.exit_code / .output=(out, err)）"""
    r = MagicMock()
    r.exit_code = exit_code
    r.output = (stdout, stderr)
    return r
def offline_runtime(tmp_path: Path, project_id: str = None) -> SandboxRuntime:
    """注入 mock 客户端的项目级沙箱（镜像视为已存在）"""
    pid = project_id or new_project_id()
    sb = SandboxRuntime(pid, tmp_path / "sandbox")
    client = MagicMock()
    client.images.get.return_value = MagicMock()
    client.containers.get.side_effect = NotFound("no such container")
    created = running_container()
    client.containers.run.return_value = created
    sb._client = client
    return sb
def repo_text_files(roots=(".",), suffixes=None):
    """遍历仓库文本文件（跳过 node_modules/.git/data/dist 等），返回相对路径→内容"""
    prefixes = tuple(r.rstrip("/") for r in roots if r.rstrip("/") not in ("", "."))
    out = {}
    for p in REPO.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(REPO).as_posix()
        if any(part in _SKIP_DIRS for part in p.relative_to(REPO).parts):
            continue
        if prefixes and not any(rel == pf or rel.startswith(pf + "/") for pf in prefixes):
            continue
        if suffixes is not None:
            ext = "Dockerfile" if p.name == "Dockerfile" else p.suffix.lstrip(".")
            if ext not in suffixes:
                continue
        try:
            out[rel] = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
    return out
def files_containing(token: str, roots=(".",), suffixes=None) -> list[str]:
    return sorted(rel for rel, text in repo_text_files(roots, suffixes).items()
                  if token in text)

# ─── 显式禁用开关 ───────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("1", True), ("true", True), ("True", True), ("YES", True), (" on ", True),
    ("0", False), ("false", False), ("", False), ("nope", False), ("  ", False),
])
def test_docker_disabled_truthiness(monkeypatch, raw, expected):
    """INFINICORP_DISABLE_DOCKER 接受 1/true/yes/on，大小写与空白不敏感"""
    monkeypatch.setenv("INFINICORP_DISABLE_DOCKER", raw)
    assert docker_disabled() is expected
def test_unset_env_means_not_disabled(monkeypatch):
    """环境变量未设置时 docker_disabled 为假（默认不降级）"""
    monkeypatch.delenv("INFINICORP_DISABLE_DOCKER", raising=False)
    assert docker_disabled() is False

# ─── 三层降级点 ─────────────────────────────────────

# ─── 降级不是错误 ───────────────────────────────────

async def test_rest_still_answers_when_docker_off(client):
    """禁用 Docker 后沙箱状态端点仍 200（只是 status=stopped），不是 500"""
    pid = await make_draft_project(client, name="降级")
    try:
        resp = await client.get(f"/projects/{pid}/sandbox/status")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # 端点现场构造 SandboxRuntime，返回体只有 status + info 两键（没有 mode）
        assert set(body) == {"status", "info"}
        assert body["status"] == "stopped"
        assert body["info"]["container_name"] == f"infinicorp-sandbox-{pid}"
        assert body["info"]["sandbox_dir"] == str(get_project_sandbox_dir(pid))
    finally:
        await delete_project(client, pid)
async def test_local_runtime_files_land_on_host(local_runtime):
    """mode=local 时文件真的落在宿主 data/projects/{pid}/sandbox/ ——无隔离"""
    rt, _info, sandbox_dir, agent = local_runtime
    out = await rt.tool_registry.execute(
        "file_write", {"path": "note.txt", "content": "宿主可见"}, sandbox_dir
    )
    assert json.loads(out)["success"] is True
    landed = sandbox_dir / "note.txt"
    assert landed.read_text(encoding="utf-8") == "宿主可见"
    # 宿主目录就是 get_project_sandbox_dir 语义下的项目沙箱目录（本项目里被指到 tmp）
    assert sandbox_dir.exists() and sandbox_dir.is_dir()
    # 工具面照常可用（降级只是换了执行后端，没有砍功能）
    tool_names = set(rt.tool_registry.get_tool_names_for_agent(agent.id))
    assert {"file_read", "file_write", "file_list"} <= tool_names
    # 黑板照常用（降级不影响协作）：本地模式的黑板同样是 append-only 条目流
    entry = await rt.blackboard.write("tasks", "本地模式", "降级不砍协作", source=agent.id)
    rows = await rt.blackboard.read(block="tasks", key="本地模式")
    assert [r["id"] for r in rows] == [entry["entry_id"]]
    assert rows[0]["project_id"] == rt.project_id

# ─── 唯一不降级的入口 ───────────────────────────────

async def test_exec_endpoint_has_no_local_fallback(client):
    """POST /sandbox/exec 起不了容器就 500 "沙箱启动失败"，没有本地回退"""
    pid = await make_draft_project(client, name="exec")
    try:
        resp = await client.post(f"/projects/{pid}/sandbox/exec",
                                 json={"command": "echo hi", "timeout": 5})
        assert resp.status_code == 500, resp.text
        assert resp.json()["detail"] == "沙箱启动失败"
        # 同项目上"唯一不降级"的对比：销毁与状态都不报错
        destroyed = await client.post(f"/projects/{pid}/sandbox/destroy")
        assert destroyed.status_code == 200, destroyed.text
        assert destroyed.json() == {"success": True}
    finally:
        await delete_project(client, pid)
async def test_exec_unknown_project_is_404(client):
    """该端点先校验项目存在（404），起不来的 500 只发生在真实项目上"""
    resp = await client.post("/projects/no-such-project-zzz/sandbox/exec",
                             json={"command": "echo hi"})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "项目不存在"

# ─── / 构造、配置默认值与命名 ─────────────────

# ─── start 顺序与 run 参数 ─────────────────────────

def test_start_creates_container_with_expected_kwargs(tmp_path):
    """start 先 ensure_image，再 run(...)：挂载/资源/安全/tty 形状逐项核对"""
    sb = offline_runtime(tmp_path)
    with patch("time.sleep") as sleep:
        ok = asyncio.run(sb.start())

    assert ok is True
    sb._client.images.get.assert_called_once_with("infinicorp/sandbox:latest")
    kwargs = sb._client.containers.run.call_args.kwargs
    assert kwargs["image"] == sb.config.image
    assert kwargs["name"] == sb.container_name
    assert kwargs["detach"] is True
    assert kwargs["volumes"] == {str(sb.sandbox_dir): {"bind": "/workspace", "mode": "rw"}}
    assert kwargs["working_dir"] == "/workspace"
    assert kwargs["nano_cpus"] == 2 * 1_000_000_000
    assert kwargs["mem_limit"] == "512m"
    assert kwargs["network_disabled"] is True
    assert kwargs["security_opt"] == ["no-new-privileges"]
    assert kwargs["read_only"] is False
    assert kwargs["auto_remove"] is False
    assert kwargs["tty"] is True and kwargs["stdin_open"] is True
    # 项目级容器没有任何端口映射
    assert "ports" not in kwargs
    sleep.assert_called_once_with(2)          # 同步 time.sleep 会阻塞事件循环
    assert sb.sandbox_dir.is_dir()            # mkdir 宿主目录
    assert sb._container is sb._client.containers.run.return_value

# ─── 停止 / 销毁 / 暂停 ─────────────────────────────

# ─── 状态机 ─────────────────────────────────────────

@pytest.mark.parametrize("docker_state,expected", [
    ("running", SandboxStatus.RUNNING),
    ("paused", SandboxStatus.PAUSED),
    ("created", SandboxStatus.STARTING),
    ("restarting", SandboxStatus.STARTING),
    ("exited", SandboxStatus.STOPPED),
    ("dead", SandboxStatus.STOPPED),
])
def test_docker_state_mapping(tmp_path, docker_state, expected):
    """created/restarting 归并为 starting，其余非 running 落到 stopped"""
    sb = offline_runtime(tmp_path)
    sb._container = running_container(status=docker_state)
    assert sb.status is expected
def test_status_clears_externally_removed_container(tmp_path):
    """外部删掉容器后 reload 抛 NotFound → 状态 STOPPED 且缓存被清"""
    sb = offline_runtime(tmp_path)
    c = running_container()
    c.reload.side_effect = NotFound("外部删除")
    sb._container = c
    assert sb.status is SandboxStatus.STOPPED
    assert sb._container is None

# ─── exec_command ──────────────────────────────────

def test_refuses_when_not_running_or_dangerous(tmp_path, monkeypatch):
    """容器没起来 / 危险命令都给出结构化拒绝，不抛异常"""
    monkeypatch.setenv("INFINICORP_DISABLE_DOCKER", "1")
    sb = SandboxRuntime(new_project_id(), tmp_path / "sandbox")
    assert asyncio.run(sb.exec_command("ls")) == {
        "success": False, "stdout": "", "stderr": "沙箱未运行", "exit_code": -1}

    sb2 = offline_runtime(tmp_path)
    c = running_container()
    sb2._container = c
    res = asyncio.run(sb2.exec_command("rm -rf /"))
    assert res["stderr"] == "危险命令被拒绝" and res["exit_code"] == -1
    c.exec_run.assert_not_called()

# ─── 文件面是 exec 的包装 ──────────────────────────

def test_file_apis_refuse_when_not_running(tmp_path, monkeypatch):
    """容器不在/未 running 时三个文件方法都返回各自形状的错误键"""
    monkeypatch.setenv("INFINICORP_DISABLE_DOCKER", "1")
    sb = SandboxRuntime(new_project_id(), tmp_path / "sandbox")
    assert asyncio.run(sb.read_file("a")) == {"success": False, "content": "", "error": "沙箱未运行"}
    assert asyncio.run(sb.write_file("a", "b")) == {"success": False, "error": "沙箱未运行"}
    assert asyncio.run(sb.list_directory("a")) == {
        "success": False, "entries": [], "error": "沙箱未运行"}

    sb2 = offline_runtime(tmp_path)
    sb2._container = running_container(status="exited")
    assert asyncio.run(sb2.read_file("a"))["error"] == "沙箱未运行"
    # 路径不安全是另一条独立分支
    sb3 = offline_runtime(tmp_path)
    sb3._container = running_container()
    assert asyncio.run(sb3.read_file("../x"))["error"] == "路径不安全"
    assert asyncio.run(sb3.write_file("../x", "y"))["error"] == "路径不安全"
    assert asyncio.run(sb3.list_directory("../x"))["error"] == "路径不安全"

# ─── get_info 的键集 ─────────────────────────────

def test_get_info_without_container(tmp_path, monkeypatch):
    """没有容器时只有五键，config 回显四键（不含 disk_limit）"""
    monkeypatch.setenv("INFINICORP_DISABLE_DOCKER", "1")
    pid = new_project_id()
    sb = SandboxRuntime(pid, tmp_path / "sandbox")
    info = sb.get_info()
    assert set(info) == {"project_id", "container_name", "status", "sandbox_dir", "config"}
    assert info["project_id"] == pid
    assert info["container_name"] == f"infinicorp-sandbox-{pid}"
    assert info["status"] == "stopped"
    assert info["sandbox_dir"] == str(tmp_path / "sandbox")
    assert set(info["config"]) == {"image", "cpu_count", "memory_limit", "network_disabled"}
    assert "disk_limit" not in info["config"]           # 声明了不使用也不回显

def test_get_info_with_container_adds_two_keys(tmp_path):
    """容器存在时才追加 container_id / created"""
    sb = offline_runtime(tmp_path)
    c = running_container()
    sb._container = c
    info = sb.get_info()
    assert info["container_id"] == "deadbeef"
    assert info["created"] == "2026-01-01T00:00:00Z"
    assert info["status"] == "running"
    assert c.reload.called

# ─── 公司级沙箱无法构造（缺席证明）─────────────────

# ─── 8801 从未存在（缺席证明）─────────────────────

# ─── 镜像的真实内容 ────────────────────────────────

# ─── 端口分工现实 ──────────────────────────────────

def test_app_port_defaults_to_8800():
    """应用服务端口是 8800（main.py 默认、.env.example、vite 代理目标）"""
    assert 'os.getenv("PORT", "8800")' in (REPO / "backend" / "main.py").read_text(encoding="utf-8")
    assert "PORT=8800" in (REPO / ".env.example").read_text(encoding="utf-8")
    vite = (REPO / "frontend" / "vite.config.ts").read_text(encoding="utf-8")
    assert "port: 5174" in vite
    assert "http://localhost:8800" in vite and "ws://localhost:8800" in vite

# ─── 运行时的注入方式 ──────────────────────────────

# ─── 五个沙箱端点 ─────────────────────────────────

async def test_three_endpoints_404_before_doing_anything(client):
    """status/stop/destroy 先查项目，不存在一律 404「项目不存在」"""
    for verb, path in (("get", "sandbox/status"), ("post", "sandbox/stop"),
                       ("post", "sandbox/destroy")):
        resp = await getattr(client, verb)(f"/projects/no-such-zzz/{path}")
        assert resp.status_code == 404, (verb, path, resp.text)
        assert resp.json() == {"detail": "项目不存在"}

async def test_full_http_lifecycle_offline(client):
    """start→status→stop→destroy 四步在离线（禁 Docker）下都能走完且形状固定"""
    pid = await make_draft_project(client, name="全流程")
    try:
        started = await client.post(f"/projects/{pid}/start")
        assert started.status_code == 200, started.text
        body = started.json()
        assert body["success"] is True and body["mode"] == "local"
        assert [a["position"] for a in body["agents"]] == ["项目 Leader"]

        status = await client.get(f"/projects/{pid}/sandbox/status")
        assert set(status.json()) == {"status", "info"}
        assert status.json()["info"]["project_id"] == pid

        stopped = await client.post(f"/projects/{pid}/sandbox/stop")
        assert stopped.json() == {"success": True}
        destroyed = await client.post(f"/projects/{pid}/sandbox/destroy")
        assert destroyed.json() == {"success": True}
    finally:
        await delete_project(client, pid)

class _ExecFakeSandbox:
    """只够骗过 exec 端点的假沙箱：状态是 running，exec_command 回固定结果"""

    def __init__(self, project_id, sandbox_dir, config=None):
        self.project_id = project_id
        self.sandbox_dir = sandbox_dir
        self.status = "running"
        self.commands: list[tuple[str, int]] = []

    async def start(self) -> bool:
        return True

    async def exec_command(self, command: str, timeout: int = 30, workdir=None) -> dict:
        self.commands.append((command, timeout))
        return {"success": True, "stdout": "hello\n", "stderr": "", "exit_code": 0}

# ─── 需要 ProjectRuntime 的夹具─────────

async def _build_runtime(tmp_path, monkeypatch, *, docker_ok: bool):
    """真实降级（不猴补 start()）：禁 Docker → mode=local；注入假沙箱 → mode=sandbox"""
    from backend.core.knowledge_store import KnowledgeStore
    from backend.core.position_manager import PositionManager
    from backend.core.project_manager import ProjectManager
    from backend.core.project_runtime import ProjectRuntime
    from backend.core.talent_pool import TalentPool
    from backend.db.database import Database
    import backend.core.project_memory_manager as pmm_mod

    db = Database(db_path=tmp_path / "rt.db")
    await db.connect()
    await db.init_tables()
    pid = "spec-s011-rt"
    sandbox_dir = tmp_path / "host-sandbox"
    monkeypatch.setattr("backend.core.project_runtime.get_project_sandbox_dir",
                        lambda p: sandbox_dir)
    monkeypatch.setattr(pmm_mod, "get_project_memory_dir", lambda p: tmp_path / "memory")
    monkeypatch.setenv("INFINICORP_DISABLE_DOCKER", "1")

    await db.execute("INSERT INTO projects (id, name, status) VALUES (?, ?, 'draft')",
                     (pid, "运行时"))
    await db.commit()
    pool = TalentPool(db)
    agent = await pool.generate(system_prompt="你是开发", name="开发甲")
    pos_mgr = PositionManager(db)
    dev = await pos_mgr.add_position(pid, "开发工程师", "实现")
    await pos_mgr.assign_agent(dev["id"], agent.id_card)

    if docker_ok:
        # 只把"容器起得来"这一步换掉，其余（注册表选择、mode 判定）走真实代码
        monkeypatch.setattr(sr_mod, "SandboxRuntime", _FakeStartableSandbox)
    rt = ProjectRuntime(pid, ProjectManager(db), KnowledgeStore(db), broadcast=None)
    info = await rt.start(await pos_mgr.get_assigned_agents(pid))
    return db, rt, info, sandbox_dir, agent

class _FakeStartableSandbox:
    """冒充起得来的沙箱：ProjectRuntime 只用到 start() 与构造参数"""

    def __init__(self, project_id, sandbox_dir, config=None):
        self.project_id = project_id
        self.sandbox_dir = sandbox_dir
        self.config = config or SandboxConfig()

    async def start(self) -> bool:
        return True

@pytest.fixture
async def local_runtime(tmp_path, monkeypatch):
    """降级链路的终点：Docker 被禁 → ProjectRuntime 走 mode=local"""
    db, rt, info, sandbox_dir, _agent = await _build_runtime(
        tmp_path, monkeypatch, docker_ok=False)
    assert rt.mode == "local"
    try:
        yield rt, info, sandbox_dir, next(iter(rt.agents.values()))
    finally:
        await db.close()

@pytest.fixture
async def sandbox_runtime(tmp_path, monkeypatch):
    """沙箱模式：注入"能起来的" SandboxRuntime，验证交接与 mode"""
    db, rt, info, sandbox_dir, _agent = await _build_runtime(
        tmp_path, monkeypatch, docker_ok=True)
    assert rt.mode == "sandbox"
    try:
        yield rt, info, sandbox_dir, next(iter(rt.agents.values()))
    finally:
        await db.close()
