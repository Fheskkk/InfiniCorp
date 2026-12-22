"""宿主侧项目服务管理：创建容器项目、转发用户命令与事件。

生产使用 Docker 容器；测试与本地调试可注入 `use_docker=False`，直接在宿主进程内
运行 ProjectService。无论哪种后端，项目业务数据只存在项目自己的存储里。
"""

import asyncio
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Optional

import httpx

from backend.core.container_manager import ProjectContainerManager
from backend.core.project_manager import get_project_manager
from backend.core.project_service import ProjectService
from backend.core.project_store import ProjectStore
from backend.core.product_service import ProductUnavailable
from backend.db.database import DATA_ROOT


def _error_detail(body: bytes, fallback: str) -> str:
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return fallback
    if not isinstance(data, dict):
        return fallback
    detail = data.get("detail")
    if isinstance(detail, str) and detail:
        return detail
    error = data.get("error")
    if isinstance(error, str) and error:
        return error
    return fallback


PROJECT_SERVICE_KEEPALIVE_EXPIRY = 1.0


def _new_project_client(base_url: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=600.0,
        limits=httpx.Limits(keepalive_expiry=PROJECT_SERVICE_KEEPALIVE_EXPIRY),
    )


class ProjectServiceManager:
    def __init__(
        self,
        data_root: Optional[Path] = None,
        use_docker: bool = True,
        container_manager_factory=None,
    ):
        self.data_root = Path(data_root) if data_root is not None else DATA_ROOT
        self.use_docker = use_docker
        self._services: dict[str, ProjectService] = {}
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._subscriptions: dict[str, asyncio.Task] = {}
        self._start_locks: dict[str, asyncio.Lock] = {}
        self._broadcast_fn = None
        self._container_manager = None
        if use_docker:
            self._container_manager = (
                container_manager_factory(self.data_root)
                if container_manager_factory is not None
                else ProjectContainerManager(self.data_root)
            )

    def set_ws_broadcast(self, callback):
        self._broadcast_fn = callback

    async def _broadcast(self, project_id: str, message: dict):
        if self._broadcast_fn is not None:
            await self._broadcast_fn(project_id, message)

    async def _global_project(self, project_id: str) -> Optional[dict]:
        pm = await get_project_manager()
        return await pm.get_project(project_id)

    async def create_project(
        self, name: str, description: str = "", template: Optional[str] = None,
    ) -> dict:
        from backend.core.blackboard import Blackboard
        from backend.core.company_templates import (
            get_company_template,
            resolve_company_description,
            seed_company_template,
        )

        template_def = get_company_template(template)
        resolved_description = resolve_company_description(template_def, description)
        project_id = uuid.uuid4().hex[:8]
        project_dir = self.data_root / "projects" / project_id
        pm = await get_project_manager()
        try:
            store = ProjectStore(project_id, data_root=self.data_root)
            await store.initialize(
                name=name,
                description=resolved_description,
            )
            blackboard = Blackboard(project_id, store.db)
            try:
                await seed_company_template(
                    project_id=project_id,
                    template_id=template_def.id,
                    name=name,
                    description=resolved_description,
                    workspace_dir=store.workspace_dir,
                    blackboard=blackboard,
                )
            finally:
                await store.close()

            await pm.create_containerized_project(
                project_id, name, resolved_description,
            )
            await self.ensure_started(project_id)
            await self.trigger_program(project_id, "project_created", "")
            return {"project": await pm.get_project(project_id)}
        except Exception:
            await self._discard(project_id)
            try:
                await pm.delete_project(project_id)
            except Exception as exc:
                print(f"[项目服务] 回滚全局项目行失败: {exc}")
            shutil.rmtree(project_dir, ignore_errors=True)
            raise

    async def _discard(self, project_id: str):
        service = self._services.pop(project_id, None)
        if service is not None:
            await service.stop()
        client = self._clients.pop(project_id, None)
        if client is not None:
            await client.aclose()
        task = self._subscriptions.pop(project_id, None)
        if task is not None:
            task.cancel()
        if self._container_manager is not None:
            try:
                await self._container_manager.remove(project_id)
            except Exception:
                pass

    async def ensure_started(self, project_id: str) -> None:
        lock = self._start_locks.get(project_id)
        if lock is None:
            lock = asyncio.Lock()
            self._start_locks[project_id] = lock
        async with lock:
            if project_id in self._services or project_id in self._clients:
                return
            project = await self._global_project(project_id)
            if project is None or project.get("runtime_mode") != "container":
                raise RuntimeError("不是容器运行项目")
            if self.use_docker:
                await self._container_manager.ensure(project_id)
                status = self._container_manager.status(project_id)
                if not status.get("service_url"):
                    raise RuntimeError("项目服务端口未就绪")
                client = _new_project_client(status["service_url"])
                await self._wait_ready(client)
                self._clients[project_id] = client
                self._subscriptions[project_id] = asyncio.create_task(
                    self._pump_ws(project_id, status["service_url"])
                )
            else:
                service = ProjectService(project_id, data_root=self.data_root)
                await service.start()
                service.store.append_runtime_log("非容器隔离、非目标运行架构：进程内开发模式")
                self._services[project_id] = service
                self._subscriptions[project_id] = asyncio.create_task(
                    self._pump_inprocess(project_id, service)
                )
            pm = await get_project_manager()
            await pm.update_project_started(project_id, True)

    @staticmethod
    async def _wait_ready(client: httpx.AsyncClient, timeout: float = 30.0):
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                response = await client.get("/internal/health")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
        raise RuntimeError("项目服务启动超时")

    async def _pump_inprocess(self, project_id: str, service: ProjectService):
        queue = service.subscribe()
        try:
            while True:
                message = await queue.get()
                await self._broadcast(project_id, message)
        except asyncio.CancelledError:
            service.unsubscribe(queue)
            raise

    async def _pump_ws(self, project_id: str, base_url: str):
        import websockets

        ws_url = base_url.replace("http://", "ws://").rstrip("/") + "/internal/events"
        try:
            async with websockets.connect(ws_url) as socket:
                async for raw in socket:
                    await self._broadcast(project_id, json.loads(raw))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[项目服务] 事件流断开: {e}")

    def _service(self, project_id: str) -> ProjectService:
        service = self._services.get(project_id)
        if service is None:
            raise RuntimeError("项目服务未启动")
        return service

    def _client(self, project_id: str) -> httpx.AsyncClient:
        client = self._clients.get(project_id)
        if client is None:
            raise RuntimeError("项目服务未启动")
        return client

    async def _drop_client(self, project_id: str) -> None:
        """丢弃指向旧项目服务地址的连接与事件订阅；容器重启换端口后重新发现。"""
        task = self._subscriptions.pop(project_id, None)
        if task is not None:
            task.cancel()
        client = self._clients.pop(project_id, None)
        if client is not None:
            await client.aclose()

    async def _request(self, project_id: str, method: str, path: str, **kwargs):
        """向容器内项目服务发请求；连接失败（如容器重启换了宿主端口）时重新发现并重试一次。"""
        await self.ensure_started(project_id)
        try:
            return await self._client(project_id).request(method, path, **kwargs)
        except (
            httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError,
            httpx.ReadError, httpx.WriteError,
        ):
            await self._drop_client(project_id)
            await self.ensure_started(project_id)
            return await self._client(project_id).request(method, path, **kwargs)

    async def update_project(
        self,
        project_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Optional[dict]:
        """更新公司名称/描述：同步项目库、清单、黑板公司资料与全局管理行。"""
        pm = await get_project_manager()
        existing = await pm.get_project(project_id)
        if existing is None:
            return None
        service = self._services.get(project_id)
        if service is not None and service.started:
            await service.update_project(name, description)
            return await pm.update_project(project_id, name, description)

        running = False
        if self._container_manager is not None:
            try:
                running = bool(
                    self._container_manager.status(project_id).get("running")
                )
            except Exception:
                running = False
        if running:
            response = await self._request(
                project_id, "PUT", "/internal/project",
                json={"name": name, "description": description},
            )
            if response.status_code < 400:
                return await pm.update_project(project_id, name, description)

        await self._update_project_store(project_id, name, description)
        return await pm.update_project(project_id, name, description)

    async def _update_project_store(
        self,
        project_id: str,
        name: Optional[str],
        description: Optional[str],
    ) -> None:
        from backend.core.blackboard import Blackboard
        from backend.core.company_templates import update_company_profile

        store = ProjectStore(project_id, data_root=self.data_root)
        if not store.db_path.is_file():
            return
        await store.open()
        try:
            await store.update_identity(name=name, description=description)
            await update_company_profile(
                Blackboard(project_id, store.db),
                name=name,
                description=description,
            )
        finally:
            await store.close()

    async def get_state(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_state()
        response = await self._request(project_id, "GET", "/internal/state")
        return response.json()

    async def get_product(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_product()
        response = await self._request(project_id, "GET", "/internal/product")
        return response.json()

    async def product_action(self, project_id: str, payload: dict) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            runtime = self._service(project_id).runtime
            return await runtime.product.action(payload["action"], payload)
        response = await self._request(
            project_id, "POST", "/internal/product", json=payload,
        )
        return response.json()

    async def proxy_product(
        self, project_id: str, path: str, method: str,
        headers: dict, body: bytes, query: str = "",
    ):
        descriptor = await self.get_product(project_id)
        product = descriptor["product"]
        if product["status"] != "running":
            raise ProductUnavailable(
                product.get("error") or f"产品当前状态为 {product['status']}"
            )
        if project_id in self._services:
            port = self._service(project_id).runtime.product.port
            base_url = f"http://127.0.0.1:{port}"
        else:
            status = self._container_manager.status(project_id)
            base_url = status.get("product_service_url")
            if not base_url:
                raise ProductUnavailable("产品端口未就绪")
        target = "/" + (path or "").lstrip("/")
        if query:
            target += "?" + query
        excluded = {"host", "content-length", "connection", "transfer-encoding"}
        request_headers = {
            key: value for key, value in headers.items()
            if key.lower() not in excluded
        }
        client = httpx.AsyncClient(base_url=base_url, timeout=60.0)
        try:
            request = client.build_request(
                method, target, headers=request_headers, content=body,
            )
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            raise ProductUnavailable(f"产品不可达: {exc}") from exc

        async def stream():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()

        response_headers = {
            key: value for key, value in response.headers.items()
            if key.lower() not in {"content-length", "connection", "transfer-encoding"}
        }
        return response.status_code, response_headers, stream()

    async def get_chat_history(self, project_id: str, limit: int = 100) -> list[dict]:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return self._service(project_id).runtime.get_chat_history(limit)
        response = await self._request(
            project_id, "GET", "/internal/chat/history", params={"limit": limit}
        )
        return response.json()["messages"]

    async def chat(
        self, project_id: str, content: str, chat_type: str = "group",
        attachments: Optional[list] = None,
        client_message_id: Optional[str] = None,
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).chat(
                content, chat_type, attachments,
                client_message_id=client_message_id,
            )
        payload = {
            "content": content, "chat_type": chat_type,
            "attachments": list(attachments or []),
        }
        if client_message_id is not None:
            payload["client_message_id"] = client_message_id
        response = await self._request(
            project_id, "POST", "/internal/chat", json=payload,
        )
        return response.json()

    async def get_live_state(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_live_state()
        response = await self._request(project_id, "GET", "/internal/live-state")
        return response.json()

    async def retry_execution(self, project_id: str, execution_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).retry_execution(execution_id)
        response = await self._request(
            project_id, "POST", f"/internal/executions/{execution_id}/retry"
        )
        if response.status_code >= 400:
            return {
                "error": _error_detail(response.content, "重试失败"),
                "status_code": response.status_code,
            }
        return response.json()

    # ─── 文件上传与下载转发 ─────────────────────────

    async def upload_file(
        self, project_id: str, filename: str, chunks,
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).save_upload(filename, chunks)
        from urllib.parse import quote
        from backend.core.file_transfer import FileTooLarge, InvalidFilePath

        headers = {"X-Filename": quote(filename or "")}
        async with self._client(project_id).stream(
            "POST", "/internal/files", content=chunks, headers=headers,
        ) as response:
            body = await response.aread()
            if response.status_code == 413:
                raise FileTooLarge(_error_detail(body, "单个文件不能超过 100MB"))
            if response.status_code >= 400:
                raise InvalidFilePath(_error_detail(body, "文件上传失败"))
            return json.loads(body)

    async def open_download(self, project_id: str, rel: str):
        await self.ensure_started(project_id)
        if project_id in self._services:
            import mimetypes
            from backend.core.file_transfer import iter_file

            path = self._service(project_id).resolve_download(rel)
            return (
                iter_file(path),
                path.name,
                mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            )
        from backend.core.file_transfer import InvalidFilePath

        client = self._client(project_id)
        request = client.build_request(
            "GET", "/internal/files", params={"path": rel}
        )
        response = await client.send(request, stream=True)
        if response.status_code >= 400:
            body = await response.aread()
            await response.aclose()
            if response.status_code == 400:
                raise InvalidFilePath(_error_detail(body, "文件路径不合法"))
            raise FileNotFoundError(rel)

        filename = os.path.basename(rel) or "file"

        async def stream():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                await response.aclose()

        return (
            stream(),
            filename,
            response.headers.get("content-type") or "application/octet-stream",
        )

    async def trigger_program(
        self, project_id: str, trigger: str, prompt: str = "",
    ) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).trigger_program(trigger, prompt)
        response = await self._request(
            project_id, "POST", "/internal/trigger",
            json={"trigger": trigger, "prompt": prompt},
        )
        return response.json()

    async def get_resources(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_resources()
        response = await self._request(project_id, "GET", "/internal/resources")
        return response.json()

    async def save_resources(self, project_id: str, resources: list[dict]) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            from backend.core.project_resources import ResourceValidationError

            try:
                return await self._service(project_id).save_resources(resources)
            except ResourceValidationError as exc:
                return {"error": str(exc), "status_code": 400}
        response = await self._request(
            project_id, "PUT", "/internal/resources", json={"resources": resources},
        )
        if response.status_code >= 400:
            return {
                "error": _error_detail(response.content, "保存项目资源失败"),
                "status_code": response.status_code,
            }
        return response.json()

    async def get_runtime_info(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_runtime_info()
        response = await self._request(project_id, "GET", "/internal/runtime")
        return response.json()

    async def list_tasks(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_tasks()
        response = await self._request(project_id, "GET", "/internal/tasks")
        return response.json()

    async def get_task_detail(self, project_id: str, task_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_task_detail(task_id)
        response = await self._request(project_id, "GET", f"/internal/tasks/{task_id}")
        data = response.json()
        if response.status_code == 404:
            data.setdefault("status_code", 404)
        return data

    async def get_activity(self, project_id: str, **filters) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_activity(**filters)
        response = await self._request(project_id, "GET", "/internal/activity", params=filters)
        return response.json()

    async def get_deliveries(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_deliveries()
        response = await self._request(project_id, "GET", "/internal/deliveries")
        return response.json()

    async def get_blackboard_entry(self, project_id: str, entry_id: int) -> Optional[dict]:
        await self.ensure_started(project_id)
        if project_id in self._services:
            return await self._service(project_id).get_blackboard_entry(entry_id)
        response = await self._request(
            project_id, "GET", f"/internal/blackboard/entry/{entry_id}"
        )
        if response.status_code == 404:
            return None
        return response.json().get("entry")

    async def pause(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            result = await self._service(project_id).pause()
        else:
            response = await self._request(project_id, "POST", "/internal/pause")
            result = response.json()
        await self._sync_global(project_id)
        return result

    async def resume(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            result = await self._service(project_id).resume()
        else:
            response = await self._request(project_id, "POST", "/internal/resume")
            result = response.json()
        await self._sync_global(project_id)
        return result

    async def raise_budget(self, project_id: str, new_limit: int) -> dict:
        info = await self.get_runtime_info(project_id)
        if new_limit <= info["budget"]["used"]:
            return {"error": "新上限必须大于今日已用次数", "status_code": 400}
        if project_id in self._services:
            result = await self._service(project_id).raise_budget(new_limit)
        else:
            response = await self._request(
                project_id, "POST", "/internal/budget",
                json={"daily_limit": new_limit},
            )
            result = response.json()
        await self._sync_global(project_id)
        return result

    async def stop_runtime(self, project_id: str) -> dict:
        await self._stop_transport(project_id)
        return {"success": True}

    async def stop_terminal(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            await self._service(project_id).stop_terminal()
        else:
            await self._request(project_id, "POST", "/internal/stop")
        await self._sync_global(project_id)
        await self._stop_transport(project_id)
        return {"success": True, "project": await self._global_project(project_id)}

    async def reopen(self, project_id: str) -> dict:
        await self.ensure_started(project_id)
        if project_id in self._services:
            result = await self._service(project_id).reopen()
        else:
            response = await self._request(project_id, "POST", "/internal/reopen")
            result = response.json()
        await self._sync_global(project_id)
        return result

    async def delete_project(self, project_id: str) -> dict:
        await self._stop_transport(project_id)
        pm = await get_project_manager()
        success = await pm.delete_project(project_id)
        if not success:
            return {"error": "项目不存在", "status_code": 404}
        return {"success": True}

    async def _sync_global(self, project_id: str):
        """把项目库中的业务状态同步到全局管理行（只同步管理字段）。"""
        store = ProjectStore(project_id, data_root=self.data_root)
        await store.open(read_only=True)
        try:
            project = await store.get_project()
        finally:
            await store.close()
        if project is None:
            return
        pm = await get_project_manager()
        await pm.db.execute(
            "UPDATE projects SET status = ?, run_state = ?, started = ?, "
            "updated_at = ? WHERE id = ?",
            (
                project["status"],
                project["run_state"],
                project["started"],
                project["updated_at"],
                project_id,
            ),
        )
        await pm.db.commit()

    async def _stop_transport(self, project_id: str):
        task = self._subscriptions.pop(project_id, None)
        if task is not None:
            task.cancel()
        service = self._services.pop(project_id, None)
        if service is not None:
            await service.stop()
        client = self._clients.pop(project_id, None)
        if client is not None:
            await client.aclose()
        if self._container_manager is not None:
            try:
                await self._container_manager.stop(project_id)
            except Exception as e:
                print(f"[项目服务] 停止容器失败: {e}")
        pm = await get_project_manager()
        await pm.update_project_started(project_id, False)