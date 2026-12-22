"""控制器 - 多项目（公司）运行时管理核心。

生命周期：新建公司 → 黑板提示词片段/工作区初始化 → 建运行时 → 首轮协调；
服务重启后首次访问 active / completed 项目会 ensure_runtime 自动重建运行时。
"""

import shutil
from datetime import datetime
from typing import Optional, Callable

from backend.core.activity_log import ActivityLog
from backend.core.blackboard import Blackboard
from backend.core.project_manager import get_project_manager
from backend.core.project_runtime import ProjectRuntime
from backend.core.runtime_mode import (
    CONTAINER,
    project_runtime_mode,
    project_service_inprocess,
)


class Controller:
    """多公司运行时管理器"""

    def __init__(self):
        self.runtimes: dict[str, ProjectRuntime] = {}
        self._ws_broadcast: Optional[Callable] = None
        self.project_services = None

    def get_project_services(self):
        if self.project_services is None:
            from backend.core.project_service_manager import ProjectServiceManager

            self.project_services = ProjectServiceManager(
                use_docker=not project_service_inprocess(),
            )
            self.project_services.set_ws_broadcast(self._broadcast)
        return self.project_services

    @staticmethod
    async def _is_container_project(project_id: str) -> bool:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        return bool(project and project.get("runtime_mode") == "container")

    async def is_container_project(self, project_id: str) -> bool:
        return await self._is_container_project(project_id)

    def set_ws_broadcast(self, callback: Callable):
        self._ws_broadcast = callback
        for rt in self.runtimes.values():
            rt._broadcast_fn = callback
        if self.project_services is not None:
            self.project_services.set_ws_broadcast(callback)

    async def _broadcast(self, project_id: str, message: dict):
        if self._ws_broadcast:
            await self._ws_broadcast(project_id, message)

    # ─── 项目创建与运行时生命周期 ─────────────────────────

    async def create_project(
        self, name: str, description: str = "", template: Optional[str] = None,
    ) -> dict:
        """创建公司：初始化模板提示词与工作区 → 启动运行时 → 触发首轮协调。"""
        if project_runtime_mode() == CONTAINER:
            return await self.get_project_services().create_project(
                name, description, template=template,
            )

        from backend.core.company_templates import (
            get_company_template,
            resolve_company_description,
            seed_company_template,
        )
        from backend.core.project_manager import get_project_manager
        from backend.db.database import get_project_sandbox_dir

        template_def = get_company_template(template)
        resolved_description = resolve_company_description(template_def, description)
        pm = await get_project_manager()

        project: Optional[dict] = None
        runtime: Optional[ProjectRuntime] = None
        try:
            project = await pm.create_project(name, resolved_description)
            pid = project["id"]
            board = Blackboard(pid, pm.db)
            await seed_company_template(
                project_id=pid,
                template_id=template_def.id,
                name=name,
                description=resolved_description,
                workspace_dir=get_project_sandbox_dir(pid),
                blackboard=board,
            )
            runtime = ProjectRuntime(pid, pm, broadcast=self._broadcast)
            await runtime.start()
            self.runtimes[pid] = runtime
            await pm.update_project_started(pid, True)
            project = await pm.get_project(pid)
            await runtime.trigger_program("project_created", "")
            return {"project": project}
        except Exception:
            if runtime is not None:
                try:
                    await runtime.stop()
                except Exception:
                    pass
            if project is not None:
                self.runtimes.pop(project["id"], None)
                try:
                    await pm.delete_project(project["id"])
                except Exception:
                    try:
                        await pm.db.execute(
                            "DELETE FROM projects WHERE id = ?", (project["id"],)
                        )
                        await pm.db.commit()
                    except Exception:
                        pass
                from backend.db.database import get_project_dir
                shutil.rmtree(get_project_dir(project["id"]), ignore_errors=True)
            raise

    async def update_project(
        self,
        project_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Optional[dict]:
        """更新公司名称/描述，并同步公司资料；容器项目交给项目服务处理。"""
        pm = await get_project_manager()
        existing = await pm.get_project(project_id)
        if not existing:
            return None
        if existing.get("runtime_mode") == "container":
            return await self.get_project_services().update_project(
                project_id, name, description,
            )
        project = await pm.update_project(project_id, name, description)
        if project is None:
            return None
        from backend.core.company_templates import update_company_profile

        runtime = self.runtimes.get(project_id)
        board = (
            runtime.blackboard
            if runtime is not None
            else Blackboard(project_id, pm.db)
        )
        await update_company_profile(board, name=name, description=description)
        return project

    async def start_project(self, project_id: str) -> dict:
        from backend.core.project_manager import get_project_manager

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}

        if project.get("runtime_mode") == "container":
            services = self.get_project_services()
            await services.ensure_started(project_id)
            state = await services.get_state(project_id)
            return {
                "success": True,
                "mode": state["mode"],
            }

        existing = self.runtimes.get(project_id)
        if (
            project.get("status") in ("active", "completed")
            and project.get("started") and existing and existing.started
        ):
            return {"success": True, "mode": existing.mode}

        service_resume = bool(project.get("started")) and project_id not in self.runtimes
        runtime = ProjectRuntime(project_id, pm, broadcast=self._broadcast)
        info = await runtime.start(service_resume=service_resume)
        self.runtimes[project_id] = runtime

        await pm.update_project_started(project_id, True)
        status = project.get("status")
        run_state = project.get("run_state")
        if status == "active" and run_state in (
            "working", "waiting_user", "paused", "budget_exhausted",
        ):
            pass
        elif status == "completed":
            await runtime.set_run_state("completed")
        else:
            await pm.update_project_status(project_id, "active")
            await runtime.set_run_state("working")
        return {"success": True, **info}

    async def ensure_runtime(self, project_id: str) -> Optional[ProjectRuntime]:
        from backend.core.project_manager import get_project_manager

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project or project.get("status") not in ("active", "completed"):
            return None
        if project.get("runtime_mode") == "container":
            return None
        if project_id in self.runtimes:
            return self.runtimes[project_id]

        previous_status = project["status"]
        result = await self.start_project(project_id)
        if result.get("error"):
            return None
        if previous_status == "completed":
            await pm.update_project_status(project_id, "completed")
        return self.runtimes.get(project_id)

    def get_runtime(self, project_id: str) -> Optional[ProjectRuntime]:
        return self.runtimes.get(project_id)

    async def stop_project(self, project_id: str) -> dict:
        if await self._is_container_project(project_id):
            await self.get_project_services().stop_runtime(project_id)
            return {"success": True}

        rt = self.runtimes.get(project_id)
        if rt:
            await rt.stop()
            del self.runtimes[project_id]

        from backend.core.project_manager import get_project_manager
        pm = await get_project_manager()
        await pm.update_project_started(project_id, False)
        return {"success": True}

    # ─── 项目状态动作 ──────────────────────────

    async def reopen_project(self, project_id: str) -> dict:
        from backend.core.project_manager import get_project_manager

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("status") == "completed":
            return {
                "error": "已完成项目不需要重新开启，请直接与公司对话",
                "status_code": 400,
            }
        if project.get("status") != "archived":
            return {"error": "项目当前不能重新开启", "status_code": 400}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().reopen(project_id)

        rt = self.runtimes.get(project_id)
        await pm.update_project_status(project_id, "active")
        if rt is not None:
            await rt.set_run_state("working")
        else:
            await pm.update_run_state(project_id, "working")
        await ActivityLog(pm.db).append(
            project_id, "project_reopened", action="重新开启项目",
            result="success", actor="system", detail={},
        )

        existing = self.runtimes.get(project_id)
        if existing is not None and existing.started:
            await pm.update_project_started(project_id, True)
        else:
            result = await self.start_project(project_id)
            if result.get("error"):
                return result

        rt = self.runtimes.get(project_id)
        if rt is not None:
            await rt.trigger_program("reopen", "")
        return {
            "success": True,
            "project": await pm.get_project(project_id),
        }

    async def _get_project_row(self, project_id: str) -> Optional[dict]:
        from backend.core.project_manager import get_project_manager
        pm = await get_project_manager()
        return await pm.get_project(project_id)

    # ─── 运行状态、任务与预算 ──────────────────────

    async def get_runtime_info(self, project_id: str) -> dict:
        """GET /runtime 的数据源：运行状态 + 当日预算。"""
        from backend.core.model_budget import ModelBudget

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().get_runtime_info(project_id)

        rt = self.runtimes.get(project_id)
        budget = ModelBudget(pm.db, project_id)
        if rt is not None:
            await rt._rollover_budget_if_new_day()
        project = await pm.get_project(project_id)
        return {
            "state": project.get("run_state") or "working",
            "budget": await budget.get(),
        }

    async def list_tasks(self, project_id: str) -> dict:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().list_tasks(project_id)
        rt = await self.ensure_runtime(project_id)
        if rt is None or rt.program is None:
            return {"tasks": []}
        return {"tasks": await rt.program.tasks.list()}

    async def get_task_detail(self, project_id: str, task_id: str) -> dict:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().get_task_detail(project_id, task_id)
        rt = await self.ensure_runtime(project_id)
        if rt is None or rt.program is None:
            return {"error": "任务不存在", "status_code": 404}
        detail = await rt.program.tasks.detail(task_id)
        if detail is None:
            return {"error": "任务不存在", "status_code": 404}
        return detail

    async def get_activity(self, project_id: str, **filters) -> dict:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().get_activity(project_id, **filters)
        try:
            return await ActivityLog(pm.db).query(project_id, **filters)
        except (TypeError, ValueError):
            return {"error": "时间格式非法", "status_code": 422}

    async def pause_project(self, project_id: str) -> dict:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("status") != "active":
            return {"error": "只有进行中的项目可以暂停", "status_code": 400}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().pause(project_id)

        await self.ensure_runtime(project_id)
        rt = self.runtimes.get(project_id)
        if rt is not None:
            await rt.pause()
        else:
            await pm.update_run_state(project_id, "paused")
            await ActivityLog(pm.db).append(
                project_id, "paused", action="暂停项目", result="success",
                actor="program",
            )
        return {"success": True, "state": "paused"}

    async def resume_project(self, project_id: str) -> dict:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("run_state") != "paused":
            return {"error": "只有已暂停的项目可以继续", "status_code": 400}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().resume(project_id)

        await self.ensure_runtime(project_id)
        rt = self.runtimes.get(project_id)
        if rt is not None:
            await rt.resume()
        else:
            await pm.update_run_state(project_id, "working")
            await ActivityLog(pm.db).append(
                project_id, "resumed", action="继续项目", result="success",
                actor="program",
            )
        return {"success": True, "state": "working"}

    async def stop_project_terminal(self, project_id: str) -> dict:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("status") != "active":
            return {"error": "只有进行中的项目可以停止", "status_code": 400}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().stop_terminal(project_id)

        await ActivityLog(pm.db).append(
            project_id, "stopped", action="停止项目", result="success",
            actor="program", detail={},
        )
        rt = self.runtimes.pop(project_id, None)
        if rt is not None:
            await rt.set_run_state("stopped")
            await rt.stop()
        else:
            await pm.update_run_state(project_id, "stopped")
        await pm.update_project_status(project_id, "archived")
        await pm.update_project_started(project_id, False)
        return {"success": True, "project": await pm.get_project(project_id)}

    async def raise_daily_limit(self, project_id: str, new_limit: int) -> dict:
        from backend.core.model_budget import ModelBudget

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().raise_budget(project_id, new_limit)

        budget = ModelBudget(pm.db, project_id)
        current = await budget.get()
        if new_limit <= current["used"]:
            return {"error": "新上限必须大于今日已用次数", "status_code": 400}

        updated = await budget.set_limit(new_limit)
        await ActivityLog(pm.db).append(
            project_id, "budget_event", action="提高当日上限", result="success",
            actor="user",
            detail={
                "event": "raised",
                "date": updated["date"],
                "used": updated["used"],
                "limit": updated["limit"],
            },
        )
        if (
            project.get("status") == "active"
            and project.get("run_state") == "budget_exhausted"
        ):
            rt = self.runtimes.get(project_id)
            if rt is not None:
                await rt.set_run_state("working")
                rt._last_activity_at = datetime.now()
                if rt.program is not None:
                    await rt.program._pump()
            else:
                await pm.update_run_state(project_id, "working")
        return {"budget": await budget.get()}

    async def delete_project(self, project_id: str) -> dict:
        from backend.core.project_manager import get_project_manager

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().delete_project(project_id)
        rt = self.runtimes.pop(project_id, None)
        if rt is not None:
            await rt.stop()
        success = await pm.delete_project(project_id)
        if not success:
            return {"error": "项目不存在", "status_code": 404}
        return {"success": True}

    # ─── 会话路由 ─────────────────────────────────────────

    async def group_chat(
        self, project_id: str, content: str, attachments=None,
        client_message_id: Optional[str] = None,
    ) -> dict:
        if await self._is_container_project(project_id):
            return await self.get_project_services().chat(
                project_id, content, attachments=attachments,
                client_message_id=client_message_id,
            )
        rt = await self.ensure_runtime(project_id)
        if not rt:
            return {"error": "项目未启动，请先启动项目", "status_code": 404}
        return await rt.handle_user_message(
            content, attachments=attachments,
            client_message_id=client_message_id,
        )

    # ─── 信息查询 ─────────────────────────────────────────

    async def get_project_state(self, project_id: str) -> dict:
        if await self._is_container_project(project_id):
            return await self.get_project_services().get_state(project_id)
        rt = await self.ensure_runtime(project_id)
        if not rt:
            return {
                "started": False, "mode": "none",
                "blackboard": {}, "chat_history": [],
            }
        return {
            "started": rt.started,
            "mode": rt.mode,
            "blackboard": await rt.get_blackboard_view(),
            "chat_history": await rt.chat_history_for_init(),
        }

    async def get_project_live_state(self, project_id: str) -> dict:
        if await self._is_container_project(project_id):
            return await self.get_project_services().get_live_state(project_id)
        pm = await get_project_manager()
        row = await pm.get_project(project_id)
        return {
            "run_state": (row or {}).get("run_state")
            or ("stopped" if not row else "working"),
            "executions": [],
        }

    async def retry_execution(self, project_id: str, execution_id: str) -> dict:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") != "container":
            return {"error": "当前运行模式不支持重试执行", "status_code": 400}
        if project.get("status") not in ("active", "completed"):
            return {"error": "项目当前不可处理消息", "status_code": 400}
        run_state = project.get("run_state")
        if run_state == "paused":
            return {"error": "项目已暂停，继续项目后才能重试", "status_code": 400}
        if run_state == "budget_exhausted":
            return {"error": "今日模型调用预算已到顶，请先提高上限", "status_code": 400}
        if run_state == "stopped":
            return {"error": "项目已停止，不能重试", "status_code": 400}
        return await self.get_project_services().retry_execution(
            project_id, execution_id,
        )

    async def _resource_project_check(self, project_id: str) -> Optional[dict]:
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") != "container":
            return {"error": "项目资源仅支持容器项目", "status_code": 400}
        return None

    async def get_project_resources(self, project_id: str) -> dict:
        blocked = await self._resource_project_check(project_id)
        if blocked is not None:
            return blocked
        return await self.get_project_services().get_resources(project_id)

    async def save_project_resources(
        self, project_id: str, resources: list[dict],
    ) -> dict:
        blocked = await self._resource_project_check(project_id)
        if blocked is not None:
            return blocked
        return await self.get_project_services().save_resources(
            project_id, resources,
        )

    async def get_product(self, project_id: str) -> dict:
        if await self._is_container_project(project_id):
            return await self.get_project_services().get_product(project_id)
        rt = await self.ensure_runtime(project_id)
        if rt is None or rt.product is None:
            from backend.core.product_service import ProductUnavailable
            raise ProductUnavailable("项目产品服务未启动")
        return {"product": rt.product.info()}

    async def proxy_product(
        self, project_id: str, path: str, method: str,
        headers: dict, body: bytes, query: str = "",
    ):
        if await self._is_container_project(project_id):
            return await self.get_project_services().proxy_product(
                project_id, path, method, headers, body, query,
            )
        import httpx
        from backend.core.product_service import ProductUnavailable

        rt = await self.ensure_runtime(project_id)
        if rt is None or rt.product is None or rt.product.info()["status"] != "running":
            raise ProductUnavailable("产品当前不可访问")
        client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{rt.product.port}", timeout=60.0,
        )
        target = "/" + (path or "").lstrip("/")
        if query:
            target += "?" + query
        request_headers = {
            key: value for key, value in headers.items()
            if key.lower() not in {"host", "content-length", "connection", "transfer-encoding"}
        }
        try:
            response = await client.send(
                client.build_request(method, target, headers=request_headers, content=body),
                stream=True,
            )
        except httpx.HTTPError as exc:
            await client.aclose()
            raise ProductUnavailable(str(exc)) from exc

        async def stream():
            try:
                async for chunk in response.aiter_raw():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()

        return response.status_code, dict(response.headers), stream()

    async def get_chat_history(self, project_id: str, limit: int = 100) -> list[dict]:
        if await self._is_container_project(project_id):
            return await self.get_project_services().get_chat_history(project_id, limit)
        rt = await self.ensure_runtime(project_id)
        return rt.get_chat_history(limit) if rt else []

    async def upload_file(self, project_id: str, filename: str, chunks) -> dict:
        if await self._is_container_project(project_id):
            return await self.get_project_services().upload_file(
                project_id, filename, chunks,
            )
        rt = await self.ensure_runtime(project_id)
        if not rt:
            raise FileNotFoundError("项目未启动或不存在")
        return await rt.save_upload(filename, chunks)

    async def open_download(self, project_id: str, rel: str):
        if await self._is_container_project(project_id):
            return await self.get_project_services().open_download(project_id, rel)
        rt = await self.ensure_runtime(project_id)
        if not rt:
            raise FileNotFoundError("项目未启动或不存在")
        return rt.open_download(rel)

    async def get_blackboard_entry(self, project_id: str, entry_id: int):
        if await self._is_container_project(project_id):
            return await self.get_project_services().get_blackboard_entry(
                project_id, entry_id,
            )
        rt = await self.ensure_runtime(project_id)
        if not rt:
            return None
        return await rt.blackboard.read_detail(entry_id, viewer_role="user")

    async def get_deliveries(self, project_id: str):
        if await self._is_container_project(project_id):
            return await self.get_project_services().get_deliveries(project_id)
        rt = await self.ensure_runtime(project_id)
        if not rt:
            return {"deliveries": []}
        return await rt.get_deliveries()


controller = Controller()