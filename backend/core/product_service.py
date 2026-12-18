"""项目产品服务：固定地址、进程托管、健康检查与版本状态。

产品服务与 Agent 的一次执行无关。Agent 只负责配置和部署，项目服务负责让产品在
执行结束后继续运行；容器或项目服务重建时再从持久配置恢复。
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx

from backend.core.runtime_config import safe_child_env


PRODUCT_PORT = 8000
PRODUCT_STATUSES = ("not_configured", "starting", "running", "stopped", "failed")


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


class ProductUnavailable(RuntimeError):
    """产品当前不可访问。"""


class ProductService:
    """单个项目的产品进程与持久状态。"""

    def __init__(
        self,
        project_id: str,
        project_dir: Path,
        workspace_dir: Path,
        *,
        execution_mode: str = "container",
        event_sink=None,
        resource_env_provider=None,
        _port: int = PRODUCT_PORT,
        _startup_timeout: float = 30.0,
    ):
        self.project_id = project_id
        self.project_dir = Path(project_dir)
        self.workspace_dir = Path(workspace_dir)
        self.execution_mode = execution_mode
        self.event_sink = event_sink
        self.resource_env_provider = resource_env_provider
        self.port = _port
        self.startup_timeout = _startup_timeout
        self.state_path = self.project_dir / "product_service.json"
        self.log_path = self.project_dir / "logs" / "product.log"
        self._process: Optional[asyncio.subprocess.Process] = None
        self._monitor_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._action_execution_id: Optional[str] = None
        self._state = self._load_state()

    @property
    def url(self) -> str:
        return f"/products/{self.project_id}/"

    def _default_state(self) -> dict:
        return {
            "url": self.url,
            "status": "not_configured",
            "version": 0,
            "updated_at": None,
            "error": None,
            "start_command": None,
            "health_path": "/",
            "desired_running": False,
        }

    def _load_state(self) -> dict:
        state = self._default_state()
        if self.state_path.is_file():
            try:
                saved = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    state.update(saved)
            except (OSError, ValueError):
                state["status"] = "failed"
                state["error"] = "产品配置读取失败"
        state["url"] = self.url
        if state["status"] not in PRODUCT_STATUSES:
            state["status"] = "failed"
            state["error"] = "产品状态无效"
        return state

    def _save_state(self) -> None:
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state["updated_at"] = _now()
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.state_path)

    def info(self) -> dict:
        """对外描述不暴露启动命令等内部配置。"""
        return {
            "url": self.url,
            "status": self._state["status"],
            "version": int(self._state["version"]),
            "updated_at": self._state.get("updated_at"),
            "error": self._state.get("error"),
        }

    def configuration(self) -> dict:
        return dict(self._state)

    async def _emit(self, event: str) -> None:
        if self.event_sink is not None:
            payload = self.info()
            payload["execution_id"] = self._action_execution_id or "system"
            await self.event_sink(event, payload)

    async def configure(self, start_command: str, health_path: str = "/") -> dict:
        command = (start_command or "").strip()
        if not command:
            return {"success": False, "error": "启动命令不能为空", **self.info()}
        path = health_path or "/"
        if not path.startswith("/") or path.startswith("//"):
            return {"success": False, "error": "健康检查路径必须是站内绝对路径", **self.info()}
        async with self._lock:
            self._state["start_command"] = command
            self._state["health_path"] = path
            if self._state["status"] == "not_configured":
                self._state["status"] = "stopped"
            self._state["error"] = None
            self._save_state()
        await self._emit("configured")
        return {"success": True, **self.info()}

    async def action(self, action: str, arguments: Optional[dict] = None) -> dict:
        arguments = arguments or {}
        self._action_execution_id = arguments.get("_execution_id")
        try:
            return await self._action(action, arguments)
        finally:
            self._action_execution_id = None

    async def _action(self, action: str, arguments: Optional[dict] = None) -> dict:
        arguments = arguments or {}
        if action == "configure":
            return await self.configure(
                arguments.get("start_command", ""),
                arguments.get("health_path", "/"),
            )
        if action == "start":
            async with self._lock:
                return await self._start_locked(increment=self._state["version"] == 0)
        if action == "restart":
            async with self._lock:
                await self._terminate_locked()
                return await self._start_locked(increment=True)
        if action == "stop":
            async with self._lock:
                self._state["desired_running"] = False
                await self._terminate_locked()
                self._state["status"] = "stopped"
                self._state["error"] = None
                self._save_state()
            await self._emit("stopped")
            return {"success": True, **self.info()}
        if action == "status":
            return {"success": True, **self.info()}
        return {"success": False, "error": f"不支持的产品操作: {action}", **self.info()}

    async def _start_locked(self, *, increment: bool, allow_restart: bool = True) -> dict:
        if not self._state.get("start_command"):
            return {"success": False, "error": "产品尚未配置启动命令", **self.info()}
        if self._process is not None and self._process.returncode is None:
            if await self.health_check():
                self._state["status"] = "running"
                self._state["desired_running"] = True
                self._state["error"] = None
                self._save_state()
                return {"success": True, **self.info()}
            await self._terminate_locked()

        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._state["status"] = "starting"
        self._state["desired_running"] = True
        self._state["error"] = None
        self._save_state()
        extra_env = {}
        if self.resource_env_provider is not None:
            try:
                extra_env = await self.resource_env_provider() or {}
            except Exception as exc:
                print(f"[产品服务] 读取项目资源失败: {exc}")
        environment = safe_child_env(extra_env)
        environment["PORT"] = str(self.port)
        environment["HOST"] = "0.0.0.0" if self.execution_mode == "container" else "127.0.0.1"
        try:
            with self.log_path.open("a", encoding="utf-8") as output:
                self._process = await asyncio.create_subprocess_shell(
                    self._state["start_command"],
                    cwd=str(self.workspace_dir),
                    env=environment,
                    stdout=output,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
        except Exception as exc:
            self._process = None
            self._state["status"] = "failed"
            self._state["desired_running"] = False
            self._state["error"] = f"产品进程启动失败: {exc}"
            self._save_state()
            await self._emit("failed")
            return {"success": False, **self.info()}

        deadline = asyncio.get_running_loop().time() + self.startup_timeout
        while asyncio.get_running_loop().time() < deadline:
            if self._process.returncode is not None:
                break
            if await self.health_check():
                self._state["status"] = "running"
                self._state["error"] = None
                if increment:
                    self._state["version"] += 1
                self._save_state()
                self._monitor_task = asyncio.create_task(
                    self._monitor(self._process, allow_restart=allow_restart)
                )
                await self._emit("running")
                return {"success": True, **self.info()}
            await asyncio.sleep(0.1)

        error = "产品进程在健康检查前退出"
        if self._process.returncode is None:
            error = "产品健康检查超时"
        await self._terminate_locked()
        self._state["status"] = "failed"
        self._state["desired_running"] = False
        self._state["error"] = error
        self._save_state()
        await self._emit("failed")
        return {"success": False, **self.info()}

    async def health_check(self) -> bool:
        path = self._state.get("health_path") or "/"
        try:
            async with httpx.AsyncClient(timeout=1.0) as client:
                response = await client.get(
                    f"http://127.0.0.1:{self.port}{path}",
                    follow_redirects=False,
                )
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    async def _monitor(
        self, process: asyncio.subprocess.Process, allow_restart: bool
    ) -> None:
        try:
            await process.wait()
        except asyncio.CancelledError:
            raise
        if self._process is not process or not self._state.get("desired_running"):
            return
        self._process = None
        self._state["status"] = "failed"
        self._state["error"] = f"产品进程异常退出（exit_code={process.returncode}）"
        self._save_state()
        await self._emit("failed")
        # 异常退出只自动恢复一次；再次失败保持 failed，避免无限重启消耗资源。
        async with self._lock:
            if allow_restart and self._state.get("desired_running"):
                await self._start_locked(increment=False, allow_restart=False)

    async def _terminate_locked(self) -> None:
        monitor, self._monitor_task = self._monitor_task, None
        if monitor is not None and monitor is not asyncio.current_task():
            monitor.cancel()
        process, self._process = self._process, None
        if process is None or process.returncode is not None:
            return
        try:
            if hasattr(os, "killpg"):
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            try:
                if hasattr(os, "killpg"):
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
            await process.wait()

    async def recover(self) -> dict:
        """项目服务重建后恢复此前期望运行的产品，不增加部署版本。"""
        if not self._state.get("desired_running"):
            return {"success": True, **self.info()}
        async with self._lock:
            return await self._start_locked(increment=False)

    async def shutdown(self) -> None:
        """项目服务停止时结束本进程内的子进程，但保留恢复意图与版本。"""
        async with self._lock:
            desired = bool(self._state.get("desired_running"))
            await self._terminate_locked()
            self._state["desired_running"] = desired
            if desired:
                self._state["status"] = "stopped"
                self._save_state()
