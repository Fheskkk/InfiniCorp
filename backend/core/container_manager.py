"""宿主项目容器生命周期：每项目一个容器，只挂载本项目持久存储。"""

import os
from pathlib import Path
from typing import Optional

from backend.core.env_flags import DockerUnavailable, docker_disabled
from backend.core.host_bridge import host_api_url
from backend.core.model_gateway import (
    GATEWAY_URL,
    host_bridge_token,
    load_token_secret,
    project_token,
)
from backend.core.product_service import PRODUCT_PORT
from backend.core.runtime_config import write_runtime_config
from backend.db.database import DATA_ROOT

PROJECT_SERVICE_PORT = 8811
DEFAULT_PROJECT_IMAGE = "infinicorp/project:latest"


def project_image() -> str:
    return os.getenv("INFINICORP_PROJECT_IMAGE", DEFAULT_PROJECT_IMAGE)


class ProjectContainerManager:
    """创建、启动、停止、删除与重建项目容器；不删除项目存储。"""

    def __init__(
        self,
        data_root: Optional[Path] = None,
        docker_client_factory=None,
        model_gateway_url: Optional[str] = None,
    ):
        self.data_root = Path(data_root) if data_root is not None else DATA_ROOT
        self._factory = docker_client_factory
        self._client = None
        self.model_gateway_url = model_gateway_url or GATEWAY_URL

    def _docker(self):
        if self._client is None:
            if self._factory is not None:
                self._client = self._factory()
            else:
                if docker_disabled():
                    raise DockerUnavailable(
                        "Docker 沙箱已被 INFINICORP_DISABLE_DOCKER 禁用"
                    )
                try:
                    import docker
                    self._client = docker.from_env()
                except DockerUnavailable:
                    raise
                except Exception as e:
                    raise DockerUnavailable(f"无法连接到 Docker: {e}")
        return self._client

    @staticmethod
    def container_name(project_id: str) -> str:
        return f"infinicorp-project-{project_id}"

    def project_dir(self, project_id: str) -> Path:
        return self.data_root / "projects" / project_id

    def get(self, project_id: str):
        from docker.errors import NotFound

        try:
            return self._docker().containers.get(self.container_name(project_id))
        except NotFound:
            return None
        except DockerUnavailable:
            raise

    async def ensure(self, project_id: str):
        """确保项目容器运行；项目存储不存在时明确失败。"""
        project_dir = self.project_dir(project_id)
        if not project_dir.is_dir():
            raise FileNotFoundError(project_dir)
        self.write_runtime_config(project_id, project_dir)
        container = self.get(project_id)
        if container is not None:
            if container.status != "running":
                container.start()
            return container
        return self._create(project_id, project_dir)

    def write_runtime_config(self, project_id: str, project_dir: Optional[Path] = None):
        """把模型网关与宿主受控接口连接信息写到项目目录私有文件。

        这些信息不放进容器环境变量，项目内命令和产品进程看不到；只有项目服务
        进程读取该文件。
        """
        directory = Path(project_dir) if project_dir is not None else self.project_dir(project_id)
        secret = load_token_secret(self.data_root)
        return write_runtime_config(
            directory,
            project_id=project_id,
            model_gateway_url=self.model_gateway_url,
            model_gateway_token=project_token(project_id, secret),
            host_api_url=host_api_url(),
            host_bridge_token=host_bridge_token(project_id, secret),
        )

    def _create(self, project_id: str, project_dir: Path):
        environment = {
            "INFINICORP_PROJECT_ID": project_id,
            "INFINICORP_PROJECT_SERVICE_PORT": str(PROJECT_SERVICE_PORT),
        }
        # 以宿主当前用户身份运行：容器写入工作区的文件归宿主用户所有，
        # 项目删除时不需要 sudo。HOME 指向可写临时目录，避免写 /root 失败。
        user = None
        if hasattr(os, "getuid"):
            user = f"{os.getuid()}:{os.getgid()}"
            environment["HOME"] = "/tmp"
        return self._docker().containers.run(
            image=project_image(),
            name=self.container_name(project_id),
            detach=True,
            volumes={str(project_dir): {"bind": "/infinicorp", "mode": "rw"}},
            working_dir="/infinicorp",
            environment=environment,
            user=user,
            extra_hosts={"host.docker.internal": "host-gateway"},
            ports={
                f"{PROJECT_SERVICE_PORT}/tcp": ("127.0.0.1", 0),
                f"{PRODUCT_PORT}/tcp": ("127.0.0.1", 0),
            },
            labels={"infinicorp.project_id": project_id},
            security_opt=["no-new-privileges"],
            mem_limit="1g",
            nano_cpus=2_000_000_000,
            auto_remove=False,
        )

    async def stop(self, project_id: str) -> bool:
        container = self.get(project_id)
        if container is None:
            return False
        container.stop(timeout=15)
        return True

    async def remove(self, project_id: str) -> bool:
        container = self.get(project_id)
        if container is None:
            return False
        container.remove(force=True)
        return True

    async def recreate(self, project_id: str):
        await self.remove(project_id)
        return await self.ensure(project_id)

    def status(self, project_id: str) -> dict:
        container = self.get(project_id)
        result = {
            "project_id": project_id,
            "container_name": self.container_name(project_id),
            "exists": container is not None,
            "running": False,
            "host_port": None,
            "service_url": None,
            "product_host_port": None,
            "product_service_url": None,
        }
        if container is None:
            return result
        container.reload()
        result["running"] = container.status == "running"
        ports = (container.attrs.get("NetworkSettings") or {}).get("Ports") or {}
        bindings = ports.get(f"{PROJECT_SERVICE_PORT}/tcp") or []
        if bindings:
            host_port = bindings[0].get("HostPort")
            result["host_port"] = int(host_port) if host_port else None
        if result["running"] and result["host_port"]:
            result["service_url"] = f"http://127.0.0.1:{result['host_port']}"
        product_bindings = ports.get(f"{PRODUCT_PORT}/tcp") or []
        if product_bindings:
            product_port = product_bindings[0].get("HostPort")
            result["product_host_port"] = int(product_port) if product_port else None
        if result["running"] and result["product_host_port"]:
            result["product_service_url"] = (
                f"http://127.0.0.1:{result['product_host_port']}"
            )
        return result