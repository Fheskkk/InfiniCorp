"""
沙箱运行时 - 管理 Docker 容器生命周期
"""
import asyncio
import docker
from docker.errors import DockerException, NotFound, APIError
from typing import Optional
from pathlib import Path
from dataclasses import dataclass
from enum import Enum

from backend.core.env_flags import DockerUnavailable, docker_disabled


class SandboxStatus(str, Enum):
    """沙箱状态"""
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    ERROR = "error"


@dataclass
class SandboxConfig:
    """沙箱配置"""
    image: str = "infinicorp/sandbox:latest"
    cpu_count: int = 2
    memory_limit: str = "512m"
    disk_limit: str = "1g"
    network_disabled: bool = True
    workspace_dir: str = "/workspace"


class SandboxRuntime:
    """沙箱运行时 - 管理 Docker 容器"""

    def __init__(self, project_id: str, sandbox_dir: Path, config: Optional[SandboxConfig] = None):
        """
        初始化沙箱运行时

        Args:
            project_id: 项目 ID
            sandbox_dir: 沙箱目录路径（宿主机）
            config: 沙箱配置
        """
        self.project_id = project_id
        self.sandbox_dir = sandbox_dir
        self.config = config or SandboxConfig()
        self.container_name = f"infinicorp-sandbox-{project_id}"
        self._container: Optional[docker.models.containers.Container] = None
        self._client: Optional[docker.DockerClient] = None

    @property
    def client(self) -> docker.DockerClient:
        """获取 Docker 客户端"""
        if self._client is None:
            if docker_disabled():
                raise DockerUnavailable("Docker 沙箱已被 INFINICORP_DISABLE_DOCKER 禁用")
            try:
                self._client = docker.from_env()
            except DockerException as e:
                raise DockerUnavailable(f"无法连接到 Docker: {e}")
        return self._client

    @property
    def container(self) -> Optional[docker.models.containers.Container]:
        """获取容器实例"""
        if self._container is None:
            try:
                self._container = self.client.containers.get(self.container_name)
            except NotFound:
                self._container = None
            except DockerUnavailable:
                self._container = None
            except APIError as e:
                print(f"[沙箱] 获取容器失败: {e}")
                self._container = None
        return self._container

    @property
    def status(self) -> SandboxStatus:
        """获取沙箱状态"""
        container = self.container
        if container is None:
            return SandboxStatus.STOPPED

        try:
            container.reload()
        except NotFound:
            # 容器已被外部删除
            self._container = None
            return SandboxStatus.STOPPED
        state = container.status

        if state == "running":
            return SandboxStatus.RUNNING
        elif state == "paused":
            return SandboxStatus.PAUSED
        elif state in ["created", "restarting"]:
            return SandboxStatus.STARTING
        else:
            return SandboxStatus.STOPPED

    async def ensure_image(self) -> bool:
        """
        确保沙箱镜像存在

        Returns:
            镜像是否可用
        """
        try:
            self.client.images.get(self.config.image)
            print(f"[沙箱] 镜像已存在: {self.config.image}")
            return True
        except DockerUnavailable as e:
            print(f"[沙箱] Docker 不可用，回退本地模式: {e}")
            return False
        except NotFound:
            print(f"[沙箱] 镜像不存在，开始构建: {self.config.image}")
            return await self._build_image()

    async def _build_image(self) -> bool:
        """构建沙箱镜像"""
        dockerfile_path = Path(__file__).parent.parent.parent / "docker" / "sandbox"

        if not dockerfile_path.exists():
            print(f"[沙箱] Dockerfile 不存在: {dockerfile_path}")
            return False

        try:
            # 在后台线程中执行构建
            loop = asyncio.get_event_loop()
            image, build_logs = await loop.run_in_executor(
                None,
                lambda: self.client.images.build(
                    path=str(dockerfile_path),
                    tag=self.config.image,
                    rm=True,
                ),
            )

            for log in build_logs:
                if "stream" in log:
                    print(f"[构建] {log['stream'].strip()}")

            print(f"[沙箱] 镜像构建成功: {self.config.image}")
            return True

        except APIError as e:
            print(f"[沙箱] 镜像构建失败: {e}")
            return False

    async def start(self) -> bool:
        """
        启动沙箱容器

        Returns:
            是否启动成功
        """
        # 检查镜像
        if not await self.ensure_image():
            return False

        # 如果容器已存在且运行中，直接返回
        if self.status == SandboxStatus.RUNNING:
            print(f"[沙箱] 容器已在运行: {self.container_name}")
            return True

        # 如果容器存在但已停止，尝试直接重启（保留容器内已装环境）
        if self.container is not None:
            try:
                self.container.start()
                print(f"[沙箱] 容器已启动: {self.container_name}")
                return True
            except (APIError, NotFound) as e:
                print(f"[沙箱] 重启旧容器失败，将重建: {e}")
                # 重启失败，删除旧容器后走重建流程
                await self._remove_container()

        # 创建新容器
        try:
            # 确保沙箱目录存在
            self.sandbox_dir.mkdir(parents=True, exist_ok=True)

            # 防御性清理：移除任何同名残留容器，避免 409 名称冲突
            # （数据在 bind mount 宿主目录，删除容器不丢数据）
            await self._remove_stale_container()

            # 创建容器
            self._container = self.client.containers.run(
                image=self.config.image,
                name=self.container_name,
                detach=True,
                volumes={
                    str(self.sandbox_dir): {
                        "bind": self.config.workspace_dir,
                        "mode": "rw",
                    }
                },
                working_dir=self.config.workspace_dir,
                nano_cpus=self.config.cpu_count * 1_000_000_000,
                mem_limit=self.config.memory_limit,
                network_disabled=self.config.network_disabled,
                # 安全配置
                security_opt=["no-new-privileges"],
                read_only=False,
                # 自动删除
                auto_remove=False,
                # 保持容器运行
                tty=True,
                stdin_open=True,
            )

            # 等待容器启动
            import time
            time.sleep(2)
            self._container.reload()

            print(f"[沙箱] 容器创建成功: {self.container_name}")
            print(f"[沙箱] 容器状态: {self._container.status}")
            return True

        except APIError as e:
            print(f"[沙箱] 创建容器失败: {e}")
            return False

    async def stop(self) -> bool:
        """
        停止沙箱容器

        Returns:
            是否停止成功
        """
        container = self.container
        if container is None:
            return True

        try:
            container.stop(timeout=10)
            print(f"[沙箱] 容器已停止: {self.container_name}")
            return True
        except NotFound:
            # 容器已不存在，视为已停止
            self._container = None
            return True
        except APIError as e:
            print(f"[沙箱] 停止容器失败: {e}")
            return False

    async def pause(self) -> bool:
        """暂停沙箱容器"""
        container = self.container
        if container is None:
            return False

        try:
            container.pause()
            print(f"[沙箱] 容器已暂停: {self.container_name}")
            return True
        except APIError as e:
            print(f"[沙箱] 暂停容器失败: {e}")
            return False

    async def unpause(self) -> bool:
        """恢复沙箱容器"""
        container = self.container
        if container is None:
            return False

        try:
            container.unpause()
            print(f"[沙箱] 容器已恢复: {self.container_name}")
            return True
        except APIError as e:
            print(f"[沙箱] 恢复容器失败: {e}")
            return False

    async def destroy(self) -> bool:
        """
        销毁沙箱容器

        Returns:
            是否销毁成功
        """
        return await self._remove_container()

    async def _remove_container(self) -> bool:
        """删除容器"""
        container = self.container
        if container is None:
            return True

        try:
            container.remove(force=True)
            self._container = None
            print(f"[沙箱] 容器已删除: {self.container_name}")
            return True
        except NotFound:
            # 已经不存在，视为删除成功
            self._container = None
            return True
        except APIError as e:
            print(f"[沙箱] 删除容器失败: {e}")
            return False

    async def _remove_stale_container(self) -> None:
        """
        创建新容器前，清理任何同名残留容器（stopped/dead/异常状态）。

        容器名由 project_id 唯一确定，同名残留只可能是本项目上一次运行遗留。
        数据全部落在 bind mount 的宿主沙箱目录，删除容器不会丢数据。
        直连 daemon 按名查询，不依赖 self._container 缓存，确保幂等。
        """
        try:
            stale = self.client.containers.get(self.container_name)
        except NotFound:
            return
        except APIError as e:
            print(f"[沙箱] 查询残留容器失败（忽略）: {e}")
            return

        try:
            stale.remove(force=True)
            print(f"[沙箱] 已清理残留容器: {self.container_name}")
        except NotFound:
            pass
        except APIError as e:
            print(f"[沙箱] 清理残留容器失败（忽略）: {e}")
        finally:
            self._container = None

    async def exec_command(
        self,
        command: str,
        timeout: int = 30,
        workdir: Optional[str] = None,
        env: Optional[dict] = None,
    ) -> dict:
        """
        在沙箱内执行命令

        Args:
            command: 要执行的命令
            timeout: 超时时间（秒）
            workdir: 工作目录
            env: 额外注入的环境变量（项目资源）

        Returns:
            执行结果字典：{success, stdout, stderr, exit_code}
        """
        container = self.container
        if container is None or self.status != SandboxStatus.RUNNING:
            return {
                "success": False,
                "stdout": "",
                "stderr": "沙箱未运行",
                "exit_code": -1,
            }

        # 安全检查
        if not self._check_command_safety(command):
            return {
                "success": False,
                "stdout": "",
                "stderr": "危险命令被拒绝",
                "exit_code": -1,
            }

        try:
            # 执行命令
            exec_instance = container.exec_run(
                cmd=["sh", "-c", command],
                workdir=workdir or self.config.workspace_dir,
                environment=env or None,
                stdout=True,
                stderr=True,
                demux=True,
            )

            # 等待执行完成
            exit_code = exec_instance.exit_code
            stdout = exec_instance.output[0] or b""
            stderr = exec_instance.output[1] or b""

            return {
                "success": exit_code == 0,
                "stdout": stdout.decode("utf-8", errors="replace")[:50000],  # 限制输出大小
                "stderr": stderr.decode("utf-8", errors="replace")[:10000],
                "exit_code": exit_code,
            }

        except Exception as e:
            return {
                "success": False,
                "stdout": "",
                "stderr": str(e),
                "exit_code": -1,
            }

    def _check_command_safety(self, command: str) -> bool:
        """检查命令安全性"""
        # 危险命令黑名单
        dangerous_patterns = [
            "rm -rf /",
            "rm -rf /*",
            "mkfs",
            "dd if=",
            ":(){:|:&};:",  # fork bomb
            "shutdown",
            "reboot",
            "halt",
            "poweroff",
            "> /dev/sda",
            "chmod -R 777 /",
            "wget | sh",
            "curl | sh",
        ]

        command_lower = command.lower().strip()
        for pattern in dangerous_patterns:
            if pattern in command_lower:
                print(f"[沙箱] 危险命令被拒绝: {command}")
                return False

        return True

    async def read_file(self, path: str) -> dict:
        """
        读取沙箱内文件

        Args:
            path: 文件路径（相对于 /workspace）

        Returns:
            {success, content, error}
        """
        container = self.container
        if container is None or self.status != SandboxStatus.RUNNING:
            return {"success": False, "content": "", "error": "沙箱未运行"}

        # 安全检查
        if not self._check_path_safety(path):
            return {"success": False, "content": "", "error": "路径不安全"}

        try:
            # 使用 cat 命令读取文件
            result = await self.exec_command(f"cat {path}")
            if result["success"]:
                return {"success": True, "content": result["stdout"], "error": ""}
            else:
                return {"success": False, "content": "", "error": result["stderr"]}
        except Exception as e:
            return {"success": False, "content": "", "error": str(e)}

    async def write_file(self, path: str, content: str) -> dict:
        """
        写入沙箱内文件

        Args:
            path: 文件路径（相对于 /workspace）
            content: 文件内容

        Returns:
            {success, error}
        """
        container = self.container
        if container is None or self.status != SandboxStatus.RUNNING:
            return {"success": False, "error": "沙箱未运行"}

        # 安全检查
        if not self._check_path_safety(path):
            return {"success": False, "error": "路径不安全"}

        try:
            # 创建目录
            dir_path = str(Path(path).parent)
            if dir_path and dir_path != ".":
                await self.exec_command(f"mkdir -p {dir_path}")

            # 写入文件（使用 heredoc）
            command = f"cat > {path} << 'INFINICORP_EOF'\n{content}\nINFINICORP_EOF"
            result = await self.exec_command(command)

            if result["success"]:
                return {"success": True, "error": ""}
            else:
                return {"success": False, "error": result["stderr"]}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def list_directory(self, path: str = ".") -> dict:
        """
        列出沙箱内目录内容

        Args:
            path: 目录路径（相对于 /workspace）

        Returns:
            {success, entries, error}
        """
        container = self.container
        if container is None or self.status != SandboxStatus.RUNNING:
            return {"success": False, "entries": [], "error": "沙箱未运行"}

        # 安全检查
        if not self._check_path_safety(path):
            return {"success": False, "entries": [], "error": "路径不安全"}

        try:
            # 使用 ls 命令列出目录
            command = f"ls -la {path}"
            result = await self.exec_command(command)

            if result["success"]:
                entries = self._parse_ls_output(result["stdout"])
                return {"success": True, "entries": entries, "error": ""}
            else:
                return {"success": False, "entries": [], "error": result["stderr"]}
        except Exception as e:
            return {"success": False, "entries": [], "error": str(e)}

    def _parse_ls_output(self, output: str) -> list:
        """解析 ls -la 输出"""

        entries = []
        lines = output.strip().split("\n")

        for line in lines[1:]:  # 跳过 total 行
            if not line.strip():
                continue

            parts = line.split()
            if len(parts) < 9:
                continue

            # 解析权限、大小、文件名
            permissions = parts[0]
            size = parts[4]
            name = parts[8]

            # 跳过 . 和 ..
            if name in [".", ".."]:
                continue

            entry_type = "directory" if permissions.startswith("d") else "file"

            entries.append({
                "name": name,
                "type": entry_type,
                "size": size,
                "permissions": permissions,
            })

        return entries

    def _check_path_safety(self, path: str) -> bool:
        """检查路径安全性"""
        # 规范化路径
        normalized = str(Path(path))

        # 禁止路径穿越
        if ".." in normalized:
            print(f"[沙箱] 路径穿越被拒绝: {path}")
            return False

        # 禁止访问敏感目录
        forbidden = [".git", "node_modules", "__pycache__"]
        for f in forbidden:
            if f in normalized:
                print(f"[沙箱] 禁止访问目录: {path}")
                return False

        return True

    def get_info(self) -> dict:
        """获取沙箱信息"""
        status = self.status
        container = self.container

        info = {
            "project_id": self.project_id,
            "container_name": self.container_name,
            "status": status.value,
            "sandbox_dir": str(self.sandbox_dir),
            "config": {
                "image": self.config.image,
                "cpu_count": self.config.cpu_count,
                "memory_limit": self.config.memory_limit,
                "network_disabled": self.config.network_disabled,
            },
        }

        if container is not None:
            container.reload()
            info["container_id"] = container.short_id
            info["created"] = container.attrs.get("Created", "")

        return info
