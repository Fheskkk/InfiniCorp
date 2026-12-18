"""产品服务的核心行为：配置、启动、健康检查、固定地址与恢复。"""

import socket
import sys
from pathlib import Path

import httpx
import pytest

from backend.core.product_service import ProductService


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _server_command(port: int) -> str:
    return f'"{sys.executable}" -m http.server {port} --bind 127.0.0.1'


def _manager(tmp_path: Path, port: int, events=None) -> ProductService:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "index.html").write_text(
        "<!doctype html><title>周报产品</title><h1>团队周报</h1>",
        encoding="utf-8",
    )
    return ProductService(
        "project-a",
        tmp_path,
        workspace,
        execution_mode="local",
        event_sink=events,
        _port=port,
        _startup_timeout=4.0,
    )


@pytest.mark.asyncio
async def test_initial_product_descriptor(tmp_path):
    """ 初始描述有固定地址、未配置状态与零版本。"""
    service = _manager(tmp_path, _free_port())
    assert service.info() == {
        "url": "/products/project-a/",
        "status": "not_configured",
        "version": 0,
        "updated_at": None,
        "error": None,
    }


@pytest.mark.asyncio
async def test_configure_is_persistent_and_validated(tmp_path):
    """ 配置启动命令后持久保存，非法命令或路径不会启动产品。"""
    port = _free_port()
    service = _manager(tmp_path, port)
    bad = await service.action("configure", {"start_command": " ", "health_path": "/"})
    assert bad["success"] is False
    assert bad["status"] == "not_configured"

    configured = await service.action("configure", {
        "start_command": _server_command(port),
        "health_path": "/index.html",
    })
    assert configured["success"] is True
    assert configured["status"] == "stopped"

    restored = _manager(tmp_path, port)
    assert restored.configuration()["start_command"] == _server_command(port)
    assert restored.configuration()["health_path"] == "/index.html"
    missing = await restored.action("start")
    assert missing["status"] in ("starting", "running", "failed")
    await restored.shutdown()


@pytest.mark.asyncio
async def test_start_health_and_versions(tmp_path):
    """ 健康检查通过才运行，地址不变且部署版本递增。"""
    port = _free_port()
    service = _manager(tmp_path, port)
    await service.configure(_server_command(port), "/index.html")
    started = await service.action("start")
    assert started["success"] is True
    assert started["status"] == "running"
    assert started["version"] == 1

    # 不经过任何 Agent 调用，产品进程仍能独立返回真实页面。
    async with httpx.AsyncClient(timeout=2.0) as client:
        response = await client.get(f"http://127.0.0.1:{port}/index.html")
    assert response.status_code == 200
    assert "团队周报" in response.text

    restarted = await service.action("restart")
    assert restarted["success"] is True
    assert restarted["url"] == started["url"]
    assert restarted["version"] == 2
    unchanged = await service.action("status")
    assert unchanged["version"] == 2
    await service.shutdown()


@pytest.mark.asyncio
async def test_product_process_gets_project_resources_not_platform_env(tmp_path, monkeypatch):
    """产品进程拿到项目资源环境变量，不继承平台模型网关环境变量"""
    monkeypatch.setenv("LLM_API_KEY", "platform-secret")
    monkeypatch.setenv("LLM_API_BASE", "http://platform.invalid/v1")
    port = _free_port()
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "probe.py").write_text(
        "import http.server, os, pathlib\n"
        "pathlib.Path('env.txt').write_text('|'.join([\n"
        "    os.environ.get('LLM_API_KEY', ''),\n"
        "    os.environ.get('ASR_API_KEY', ''),\n"
        "    os.environ.get('LLM_API_BASE', ''),\n"
        "]), encoding='utf-8')\n"
        "server = http.server.ThreadingHTTPServer(\n"
        "    ('127.0.0.1', int(os.environ['PORT'])), http.server.SimpleHTTPRequestHandler)\n"
        "server.serve_forever()\n",
        encoding="utf-8",
    )

    async def provider():
        return {"LLM_API_KEY": "project-llm", "ASR_API_KEY": "project-asr"}

    service = ProductService(
        "project-a", tmp_path, workspace, execution_mode="local",
        resource_env_provider=provider, _port=port, _startup_timeout=4.0,
    )
    try:
        await service.configure(f'"{sys.executable}" probe.py', "/")
        started = await service.action("start")
        assert started["success"] is True, started
        assert (workspace / "env.txt").read_text(encoding="utf-8") == "project-llm|project-asr|"
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_failed_health_never_reports_running(tmp_path):
    """ 启动命令不能提供健康页面时返回 failed，版本保持为零。"""
    port = _free_port()
    service = _manager(tmp_path, port)
    await service.configure(f'"{sys.executable}" -c "pass"', "/")
    result = await service.action("start")
    assert result["success"] is False
    assert result["status"] == "failed"
    assert result["version"] == 0
    assert result["error"]
    await service.shutdown()


@pytest.mark.asyncio
async def test_recovery_keeps_url_command_and_version(tmp_path):
    """ 项目服务重建按原配置恢复，固定地址与部署版本不变。"""
    port = _free_port()
    first = _manager(tmp_path, port)
    await first.configure(_server_command(port), "/index.html")
    started = await first.action("start")
    await first.shutdown()

    second = _manager(tmp_path, port)
    recovered = await second.recover()
    assert recovered["success"] is True
    assert recovered["status"] == "running"
    assert recovered["version"] == started["version"] == 1
    assert recovered["url"] == started["url"]
    assert second.configuration()["start_command"] == _server_command(port)
    await second.shutdown()


@pytest.mark.asyncio
async def test_business_stop_is_explicit_and_reversible(tmp_path):
    """ 业务停止将产品置为 stopped，之后可以按原配置恢复且地址不变。"""
    port = _free_port()
    service = _manager(tmp_path, port)
    await service.configure(_server_command(port), "/index.html")
    await service.action("start")
    stopped = await service.action("stop")
    assert stopped["status"] == "stopped"
    assert await service.health_check() is False

    restored = await service.action("start")
    assert restored["status"] == "running"
    assert restored["url"] == "/products/project-a/"
    assert restored["version"] == 1
    await service.shutdown()


@pytest.mark.asyncio
async def test_fixed_url_proxy_only_serves_product(client, db, data_root):
    """ 固定地址只代理产品，失败不回落管理页，也不暴露管理接口。"""
    from backend.core.controller import controller
    from backend.core.project_manager import ProjectManager
    from backend.core.project_service_manager import ProjectServiceManager
    from backend.core.project_store import ProjectStore

    pid = "product-proxy"
    port = _free_port()
    store = ProjectStore(pid, data_root=data_root)
    await store.initialize(name="固定产品", leader_id_card="123456789012345678")
    await store.close()
    pm = ProjectManager(db)
    await pm.create_containerized_project(pid, "固定产品", "", "123456789012345678")
    manager = ProjectServiceManager(data_root=data_root, use_docker=False)
    previous = controller.project_services
    controller.project_services = manager
    try:
        await manager.ensure_started(pid)
        runtime = manager._service(pid).runtime
        runtime.product.port = port
        runtime.product.workspace_dir.joinpath("index.html").write_text(
            "<h1>固定地址上的团队周报</h1>", encoding="utf-8",
        )
        await runtime.product.configure(_server_command(port), "/index.html")
        started = await runtime.product.action("start")
        assert started["status"] == "running"

        descriptor = await client.get(f"/projects/{pid}/product")
        assert descriptor.status_code == 200
        assert descriptor.json()["product"]["url"] == f"/products/{pid}/"
        page = await client.get(f"http://infinicorp.test/products/{pid}/index.html")
        assert page.status_code == 200
        assert "固定地址上的团队周报" in page.text

        management = await client.get(f"http://infinicorp.test/products/{pid}/internal/health")
        assert management.status_code == 404
        await runtime.product.action("stop")
        unavailable = await client.get(f"http://infinicorp.test/products/{pid}/")
        assert unavailable.status_code == 503
        assert "团队周报" not in unavailable.text
    finally:
        controller.project_services = previous
        if pid in manager._services or pid in manager._clients:
            await manager._stop_transport(pid)
        await db.execute("DELETE FROM projects WHERE id = ?", (pid,))
        await db.commit()


@pytest.mark.asyncio
async def test_pause_does_not_stop_running_product(tmp_path):
    """ 暂停与继续只影响 Agent 执行，已上线产品地址、进程和版本保持不变。"""
    from blackboard_helpers import running_project

    port = _free_port()
    async with running_project(tmp_path, with_member=False) as service:
        service.runtime.product.port = port
        service.runtime.product.workspace_dir.joinpath("index.html").write_text(
            "<h1>暂停期间仍可访问</h1>", encoding="utf-8",
        )
        await service.runtime.product.configure(_server_command(port), "/index.html")
        await service.runtime.product.action("start")
        before = service.runtime.product.info()
        await service.pause()
        assert service.runtime.product.info()["status"] == "running"
        assert service.runtime.product.info()["version"] == before["version"]
        assert await service.runtime.product.health_check() is True
        await service.resume()
        assert service.runtime.product.info()["url"] == before["url"]
        assert service.runtime.product.info()["version"] == before["version"]
        assert await service.runtime.product.health_check() is True
