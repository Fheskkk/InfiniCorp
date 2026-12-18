"""宿主项目容器生命周期（假 Docker 客户端，不连真实 daemon）"""

import pytest

from backend.core.container_manager import ProjectContainerManager
from backend.core.project_store import ProjectStore

pytestmark = pytest.mark.unit

class _FakeContainer:
    def __init__(self, name, status="running", host_port="49152", registry=None):
        self.name = name
        self.status = status
        self.registry = registry
        self.attrs = {
            "NetworkSettings": {
                "Ports": {
                    "8811/tcp": [{"HostIp": "127.0.0.1", "HostPort": host_port}],
                    "8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49153"}],
                }
            }
        }
        self.started = 0
        self.stopped = 0
        self.removed = 0

    def reload(self):
        return None

    def start(self):
        self.started += 1
        self.status = "running"

    def stop(self, timeout=10):
        self.stopped += 1
        self.status = "exited"

    def remove(self, force=False):
        self.removed += 1
        if self.registry is not None:
            self.registry.pop(self.name, None)

class _FakeContainers:
    def __init__(self):
        self.by_name = {}
        self.created = []

    def get(self, name):
        from docker.errors import NotFound

        if name not in self.by_name:
            raise NotFound(name)
        return self.by_name[name]

    def run(self, **kwargs):
        container = _FakeContainer(kwargs["name"], registry=self.by_name)
        self.by_name[kwargs["name"]] = container
        self.created.append(kwargs)
        return container

class _FakeClient:
    def __init__(self):
        self.containers = _FakeContainers()

@pytest.fixture
def fake_docker():
    return _FakeClient()

@pytest.fixture
async def project_dir(tmp_path):
    store = ProjectStore("project-a", data_root=tmp_path)
    await store.initialize(name="项目甲", leader_id_card="123456789012345678")
    await store.close()
    return tmp_path / "projects" / "project-a"

async def test_container_identity_and_isolated_mount(fake_docker, project_dir):
    """容器身份固定，只挂载本项目目录，不挂数据根与全局库"""
    manager = ProjectContainerManager(
        data_root=project_dir.parent.parent,
        docker_client_factory=lambda: fake_docker,
    )
    await manager.ensure("project-a")
    run = fake_docker.containers.created[0]
    assert run["name"] == "infinicorp-project-project-a"
    assert run["volumes"] == {
        str(project_dir): {"bind": "/infinicorp", "mode": "rw"}
    }
    assert run["labels"] == {"infinicorp.project_id": "project-a"}
    assert set(run["volumes"]) == {str(project_dir)}, "只允许本项目目录这一个挂载点"

async def test_ensure_is_idempotent_and_restarts_stopped_container(
    fake_docker, project_dir
):
    """运行中直接返回；停止的容器启动原实例；只有不存在才创建"""
    manager = ProjectContainerManager(
        data_root=project_dir.parent.parent,
        docker_client_factory=lambda: fake_docker,
    )
    first = await manager.ensure("project-a")
    again = await manager.ensure("project-a")
    assert first is again
    assert len(fake_docker.containers.created) == 1

    first.status = "exited"
    restarted = await manager.ensure("project-a")
    assert restarted is first
    assert first.started == 1
    assert len(fake_docker.containers.created) == 1

async def test_service_port_is_loopback_only(fake_docker, project_dir):
    """管理端口 8811 与产品端口 8000 都只映射到回环临时端口"""
    manager = ProjectContainerManager(
        data_root=project_dir.parent.parent,
        docker_client_factory=lambda: fake_docker,
    )
    await manager.ensure("project-a")
    run = fake_docker.containers.created[0]
    assert run["ports"] == {
        "8811/tcp": ("127.0.0.1", 0),
        "8000/tcp": ("127.0.0.1", 0),
    }
    status = manager.status("project-a")
    assert status["host_port"] == 49152
    assert status["service_url"] == "http://127.0.0.1:49152"
    assert status["product_host_port"] == 49153
    assert status["product_service_url"] == "http://127.0.0.1:49153"

async def test_stop_remove_recreate_keep_project_data(fake_docker, project_dir):
    """停止 / 删除 / 重建都不动项目目录，重建仍挂同一目录"""
    manager = ProjectContainerManager(
        data_root=project_dir.parent.parent,
        docker_client_factory=lambda: fake_docker,
    )
    container = await manager.ensure("project-a")
    (project_dir / "workspace" / "keep.txt").write_text("保留", encoding="utf-8")

    await manager.stop("project-a")
    assert container.stopped == 1
    assert (project_dir / "workspace" / "keep.txt").read_text(encoding="utf-8") == "保留"

    await manager.remove("project-a")
    assert container.removed == 1
    assert (project_dir / "workspace" / "keep.txt").exists()

    recreated = await manager.ensure("project-a")
    assert recreated is not container
    assert len(fake_docker.containers.created) == 2
    assert fake_docker.containers.created[1]["volumes"] == {
        str(project_dir): {"bind": "/infinicorp", "mode": "rw"}
    }
    assert (project_dir / "workspace" / "keep.txt").read_text(encoding="utf-8") == "保留"

async def test_environment_has_project_identity_and_no_global_secret(
    fake_docker, project_dir, monkeypatch
):
    """容器环境只保留项目身份，不暴露模型网关/宿主接口地址与令牌；连接信息写入私有运行时配置"""
    monkeypatch.setenv("INFINICORP_PROJECT_IMAGE", "infinicorp/project:test")
    monkeypatch.setenv("LLM_API_KEY", "host-secret")
    monkeypatch.setenv("LLM_MODEL", "host-model")
    manager = ProjectContainerManager(
        data_root=project_dir.parent.parent,
        docker_client_factory=lambda: fake_docker,
    )
    await manager.ensure("project-a")
    run = fake_docker.containers.created[0]
    assert run["image"] == "infinicorp/project:test"
    from backend.core.model_gateway import (
        host_bridge_token,
        load_token_secret,
        project_token,
    )
    from backend.core.runtime_config import (
        RUNTIME_CONFIG_FILENAME,
        load_runtime_config,
    )

    assert run["environment"] == {
        "INFINICORP_PROJECT_ID": "project-a",
        "INFINICORP_PROJECT_SERVICE_PORT": "8811",
        "HOME": "/tmp",
    }
    assert "LLM_API_KEY" not in run["environment"]
    assert "LLM_API_BASE" not in run["environment"]
    secret = load_token_secret(project_dir.parent.parent)
    runtime_path = project_dir / RUNTIME_CONFIG_FILENAME
    assert runtime_path.is_file()
    runtime = load_runtime_config(runtime_path)
    assert runtime["project_id"] == "project-a"
    assert runtime["model_gateway_url"] == "http://host.docker.internal:8890/v1"
    assert runtime["model_gateway_token"] == project_token("project-a", secret)
    assert runtime["host_api_url"] == "http://host.docker.internal:8800"
    assert runtime["host_bridge_token"] == host_bridge_token("project-a", secret)
    assert runtime["model_alias"] == "default"
    assert runtime["model_gateway_token"] != runtime["host_bridge_token"]
    assert "host-secret" not in runtime_path.read_text(encoding="utf-8")

async def test_container_runs_as_host_user(fake_docker, project_dir):
    """容器以宿主 UID/GID 运行，HOME 指向可写临时目录"""
    import os

    if not hasattr(os, "getuid"):
        pytest.skip("当前平台没有 POSIX UID")
    manager = ProjectContainerManager(
        data_root=project_dir.parent.parent,
        docker_client_factory=lambda: fake_docker,
    )
    await manager.ensure("project-a")
    run = fake_docker.containers.created[0]
    assert run["user"] == f"{os.getuid()}:{os.getgid()}"
    assert run["environment"]["HOME"] == "/tmp"
    assert run["extra_hosts"] == {"host.docker.internal": "host-gateway"}
    assert "host-secret" not in str(run)

async def test_missing_storage_raises_and_creates_nothing(fake_docker, tmp_path):
    """项目存储不存在时明确失败，不创建容器"""
    manager = ProjectContainerManager(
        data_root=tmp_path,
        docker_client_factory=lambda: fake_docker,
    )
    with pytest.raises(FileNotFoundError):
        await manager.ensure("missing")
    assert fake_docker.containers.created == []

async def test_docker_disabled_raises_instead_of_local_fallback(project_dir):
    """Docker 被禁用时明确抛错，不静默改用宿主本地模式"""
    from backend.core.env_flags import DockerUnavailable

    manager = ProjectContainerManager(data_root=project_dir.parent.parent)
    with pytest.raises(DockerUnavailable):
        await manager.ensure("project-a")

