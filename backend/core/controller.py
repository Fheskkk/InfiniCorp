"""控制器 - 多项目运行时管理核心

架构：Controller 按 project_id 分桶管理 ProjectRuntime。

生命周期：
- 新建项目 → 生成 Leader → 建项目行 + 内置 Leader 岗位 → 建 ProjectRuntime 并自动启动
- 用户消息只进入 Leader；成员不直接出现在用户对话里
- 服务重启后，首次访问 active / completed 项目会 ensure_runtime 自动重建运行时
"""

import asyncio
import shutil
from datetime import datetime
from typing import Optional, Callable

from backend.core.activity_log import ActivityLog
from backend.core.project_manager import get_project_manager
from backend.core.project_runtime import ProjectRuntime
from backend.core.runtime_mode import (
    CONTAINER,
    project_runtime_mode,
    project_service_inprocess,
)


class Controller:
    """多项目运行时管理器"""

    def __init__(self):
        self.runtimes: dict[str, ProjectRuntime] = {}
        self._ws_broadcast: Optional[Callable] = None  # async (project_id, message) -> None
        self.project_services = None  # 容器运行项目的前端（延迟创建，测试可注入）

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

    async def get_team_manager(self, project_id: str):
        """岗位管理入口：宿主项目用全局库，容器项目用项目服务。"""
        if await self._is_container_project(project_id):
            return self.get_project_services().team_manager(project_id)
        from backend.core.position_manager import get_position_manager

        return await get_position_manager()

    def set_ws_broadcast(self, callback: Callable):
        """设置 WebSocket 广播回调（带 project_id 分发）"""
        self._ws_broadcast = callback
        # 更新已有运行时的广播回调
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
        """创建项目：生成 Leader → 建行 + Leader 岗位 → 按模板初始化 → 启动 → 首轮推进。

        任一环节失败都回滚：不留下项目行、项目目录与 Leader 档案。
        """
        if project_runtime_mode() == CONTAINER:
            return await self.get_project_services().create_project(
                name, description, template=template,
            )

        from backend.core.company_templates import (
            COMPANY_CREATED_PROMPT,
            get_company_template,
            resolve_company_description,
            seed_company_template,
        )
        from backend.core.knowledge_store import get_knowledge_store
        from backend.core.position_manager import get_position_manager
        from backend.core.project_manager import get_project_manager
        from backend.core.talent_pool import get_talent_pool
        from backend.db.database import get_project_sandbox_dir

        template_def = get_company_template(template)
        resolved_description = resolve_company_description(template_def, description)
        pm = await get_project_manager()
        pool = await get_talent_pool()
        leader = await pool.create_leader(name)

        project: Optional[dict] = None
        runtime: Optional[ProjectRuntime] = None
        try:
            project = await pm.create_project(
                name, resolved_description, leader.id_card,
            )
            pid = project["id"]

            pos_mgr = await get_position_manager()
            await pos_mgr.create_leader_position(pid, leader.id_card)
            await seed_company_template(
                project_id=pid,
                template_id=template_def.id,
                name=name,
                description=resolved_description,
                workspace_dir=get_project_sandbox_dir(pid),
                positions=pos_mgr,
                pool=pool,
                blackboard_db=pm.db,
            )
            assigned = await pos_mgr.get_assigned_agents(pid)
            ks = await get_knowledge_store()

            runtime = ProjectRuntime(pid, pm, ks, broadcast=self._broadcast)
            await runtime.start(assigned)
            self.runtimes[pid] = runtime

            await pm.update_project_started(pid, True)
            project = await pm.get_project(pid)

            # 首轮由创建事件触发；模型不可用时 Leader 会给出可读兜底回复
            await runtime.trigger_leader_round(
                "project_created", COMPANY_CREATED_PROMPT,
            )

            return {"project": project, "leader": leader.to_summary()}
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
            await pool.delete(leader.id_card)
            raise

    async def start_project(self, project_id: str) -> dict:
        """启动（或重建）项目运行时；已 active 且 started 的项目是幂等 200。

        失败时返回 {"error": …, "status_code": 4xx}，由路由翻译成 HTTP 错误。
        """
        from backend.core.knowledge_store import get_knowledge_store
        from backend.core.position_manager import get_position_manager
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
                "agents": state["agents"],
            }

        existing = self.runtimes.get(project_id)
        if project.get("status") in ("active", "completed") and project.get("started") and existing and existing.started:
            # 已启动项目再次调用 start 不产生任何第二次启动副作用
            return {
                "success": True,
                "mode": existing.mode,
                "agents": existing.get_agents_info(),
            }

        pos_mgr = await get_position_manager()
        if not await pos_mgr.is_team_ready(project_id):
            return {"error": "团队未就绪：请至少为一个岗位分配智能体", "status_code": 400}

        assigned = await pos_mgr.get_assigned_agents(project_id)
        ks = await get_knowledge_store()

        # 服务重启后的首次访问：started 持久化为 1、但内存里没有运行时
        service_resume = bool(project.get("started")) and project_id not in self.runtimes
        runtime = ProjectRuntime(project_id, pm, ks, broadcast=self._broadcast)
        info = await runtime.start(assigned, service_resume=service_resume)
        self.runtimes[project_id] = runtime

        await pm.update_project_started(project_id, True)
        status = project.get("status")
        leader_status = project.get("leader_status")
        if status == "active" and leader_status in (
            "working", "waiting_user", "paused", "budget_exhausted",
        ):
            # 保持重启前 / 休息前状态，不把暂停或预算到顶悄悄改成 working
            pass
        elif status == "completed":
            await runtime.set_leader_status("completed")
        else:
            await pm.update_project_status(project_id, "active")
            await runtime.set_leader_status("working")
        return {"success": True, **info}

    async def ensure_runtime(self, project_id: str) -> Optional[ProjectRuntime]:
        """
        获取项目运行时；若项目为 active / completed 但运行时不在内存，自动重建。
        archived 或不存在时返回 None。
        """
        from backend.core.project_manager import get_project_manager
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project or project.get("status") not in ("active", "completed"):
            return None
        if project.get("runtime_mode") == "container":
            # 容器项目由项目服务管理，不使用宿主 ProjectRuntime
            return None

        if project_id in self.runtimes:
            return self.runtimes[project_id]

        previous_status = project["status"]
        result = await self.start_project(project_id)
        if result.get("error"):
            return None
        if previous_status == "completed":
            # 重建运行时不能把已完成项目重新激活；start_project 已同步过状态
            await pm.update_project_status(project_id, "completed")
        return self.runtimes.get(project_id)

    def get_runtime(self, project_id: str) -> Optional[ProjectRuntime]:
        """获取内存中的项目运行时（不自动重建）"""
        return self.runtimes.get(project_id)

    async def stop_project(self, project_id: str) -> dict:
        """停止项目运行时（持久化停止状态）"""
        if await self._is_container_project(project_id):
            await self.get_project_services().stop_runtime(project_id)
            return {"success": True}

        rt = self.runtimes.get(project_id)
        if rt:
            await rt.stop()
            del self.runtimes[project_id]

        # 持久化：标记为未启动，服务重启后仍可区分
        from backend.core.project_manager import get_project_manager
        pm = await get_project_manager()
        await pm.update_project_started(project_id, False)

        return {"success": True}

    async def sync_runtime_members(self, project_id: str) -> None:
        """让运行中的项目成员列表跟随岗位绑定变化（招聘 / 解绑即时生效）"""
        rt = self.runtimes.get(project_id)
        if rt is None:
            return
        from backend.core.position_manager import get_position_manager
        pos_mgr = await get_position_manager()
        await rt.sync_members(await pos_mgr.get_assigned_agents(project_id))

    # ─── 项目状态动作 ──────────────────────────

    async def reopen_project(self, project_id: str) -> dict:
        """已归档项目重新开启：恢复 active + working，保留团队 / 黑板，立即触发一轮推进。"""
        from backend.core.project_manager import get_project_manager

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("status") == "completed":
            return {
                "error": "已完成项目不需要重新开启，请直接与 Leader 对话",
                "status_code": 400,
            }
        if project.get("status") != "archived":
            return {"error": "项目当前不能重新开启", "status_code": 400}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().reopen(project_id)

        rt = self.runtimes.get(project_id)
        await pm.update_project_status(project_id, "active")
        if rt is not None:
            await rt.set_leader_status("working")
        else:
            await pm.update_leader_status(project_id, "working")
        await ActivityLog(pm.db).append(
            project_id,
            "project_reopened",
            action="重新开启项目",
            result="success",
            detail={},
        )

        existing = self.runtimes.get(project_id)
        if existing is not None and existing.started:
            # 仅归档、运行时还活着：直接复用，不重建也不补 service_resumed
            await pm.update_project_started(project_id, True)
        else:
            result = await self.start_project(project_id)
            if result.get("error"):
                return result

        rt = self.runtimes.get(project_id)
        if rt is not None:
            await rt.trigger_leader_round(
                "reopen",
                "项目已被重新开启。请向用户说明当前进展、下一步计划与需要决定的事项。",
            )

        return {
            "success": True,
            "project": await pm.get_project(project_id),
            "leader": rt.leader.get_info().model_dump() if rt and rt.leader else None,
        }

    async def complete_project(self, project_id: str, report: Optional[dict] = None) -> dict:
        """Leader 自评完成（内部入口；完成汇报字段由汇报链路定义）。"""
        rt = await self.ensure_runtime(project_id)
        if rt is None or rt.leader is None:
            return {"error": "项目不存在或没有 Leader", "status_code": 404}
        if report is None:
            # 内部 / 测试入口的兜底汇报；Leader 自己必须给全五个字段才允许完成
            report = {
                "done": "项目完成",
                "outputs": [],
                "unfinished": [],
                "team": [],
                "task_stats": await rt.task_manager.counts(),
            }
        await rt.leader.complete_project(report)
        return {"success": True, "project": await self._get_project_row(project_id)}

    async def resume_completed_project(self, project_id: str) -> dict:
        """Leader 决定继续推进已完成项目（内部动作，不是用户接口）"""
        rt = await self.ensure_runtime(project_id)
        if rt is None or rt.leader is None:
            return {"error": "项目不存在或没有 Leader", "status_code": 404}
        await rt.leader.resume_completed_project()
        await rt.trigger_leader_round(
            "reopen",
            "项目已恢复为进行中。请继续推进，并向用户汇报下一步计划。",
        )
        return {"success": True}

    async def _get_project_row(self, project_id: str) -> Optional[dict]:
        from backend.core.project_manager import get_project_manager
        pm = await get_project_manager()
        return await pm.get_project(project_id)

    # ─── 运行状态、任务与预算 ──────────────────────

    async def get_leader_info(self, project_id: str) -> dict:
        """GET /leader 的数据源：Leader 身份 + 运行状态 + 当日预算。"""
        from backend.core.leader_budget import LeaderBudget
        from backend.core.talent_pool import get_talent_pool

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().get_leader_info(project_id)

        leader = None
        if project.get("leader_id_card"):
            pool = await get_talent_pool()
            profile = await pool.get(project["leader_id_card"])
            if profile:
                leader = {"id_card": profile.id_card, "name": profile.name}

        rt = self.runtimes.get(project_id)
        budget = LeaderBudget(pm.db, project_id)
        if rt is not None:
            await rt._rollover_budget_if_new_day()
        project = await pm.get_project(project_id)
        return {
            "leader": leader,
            "state": project.get("leader_status") or "working",
            "budget": await budget.get(),
        }

    async def list_tasks(self, project_id: str) -> dict:
        """GET /leader/tasks：任务清单只读视图（按 created_at、id 升序）。"""
        from backend.core.task_manager import TaskManager

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().list_tasks(project_id)
        tasks = await TaskManager(pm.db, project_id).list()
        return {"tasks": tasks}

    async def reflux_member(self, project_id: str, id_card: str) -> dict:
        """用户主动回流：复制成员当时的提示词、技能与记忆，原智能体不变。"""
        from backend.core.talent_pool import RefluxError, get_talent_pool

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            from backend.models.agent_profile import AgentProfile

            services = self.get_project_services()
            exported = await services.export_member(project_id, id_card)
            if exported.get("error"):
                return exported
            pool = await get_talent_pool()
            baseline_skills = await pm.db.fetch_all(
                "SELECT * FROM skills WHERE agent_id = ? AND project_id IS NULL",
                (id_card,),
            )
            baseline_memories = await pm.db.fetch_all(
                "SELECT * FROM memories WHERE agent_id = ? AND project_id IS NULL",
                (id_card,),
            )
            result = await pool.reflux_snapshot(
                AgentProfile(**exported["profile"]),
                exported["position_id"],
                baseline_skills + exported["skills"],
                baseline_memories + exported["memories"],
            )
            created = result["created"]
            await services.record_reflux(
                project_id, id_card, created.id_card, result["position_id"],
            )
            return {
                "source": id_card,
                "created": {"id_card": created.id_card, "name": created.name},
            }
        pool = await get_talent_pool()
        log = ActivityLog(pm.db)
        try:
            result = await pool.reflux(project_id, id_card)
        except RefluxError as e:
            await log.append(
                project_id, "reflux",
                action="用户回流", result="rejected", actor="user",
                agent_id=id_card, detail={"reason": e.message},
            )
            return {"error": e.message, "status_code": e.status_code}

        created = result["created"]
        detail = {
            "source_id_card": id_card,
            "created_id_card": created.id_card,
            "position_id": result["position_id"],
        }
        await log.append(
            project_id, "reflux",
            action="用户回流", result="success", actor="user",
            agent_id=id_card, position_id=result["position_id"], detail=detail,
        )
        return {
            "source": id_card,
            "created": {"id_card": created.id_card, "name": created.name},
        }

    async def get_activity(self, project_id: str, **filters) -> dict:
        """GET /projects/{pid}/activity：活动日志查询。"""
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

    async def get_task_detail(self, project_id: str, task_id: str) -> dict:
        """GET /leader/tasks/{task_id}：任务与它全部执行尝试（按 attempt 升序）。"""
        from backend.core.task_manager import TaskManager

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().get_task_detail(project_id, task_id)
        manager = TaskManager(pm.db, project_id)
        task = await manager.get(task_id)
        if task is None:
            return {"error": "任务不存在", "status_code": 404}
        return {
            "task": task,
            "attempts": await manager.list_attempts(task_id),
        }

    async def pause_project(self, project_id: str) -> dict:
        """暂停：只允许进行中的项目。"""
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("status") != "active":
            return {"error": "只有进行中的项目可以暂停", "status_code": 400}
        if project.get("runtime_mode") == "container":
            result = await self.get_project_services().pause(project_id)
            return result

        await self.ensure_runtime(project_id)
        rt = self.runtimes.get(project_id)
        if rt is not None:
            await rt.pause()
        else:
            await pm.update_leader_status(project_id, "paused")
            await ActivityLog(pm.db).append(
                project_id, "paused", action="暂停项目", result="success",
            )
        return {"success": True, "state": "paused"}

    async def resume_project(self, project_id: str) -> dict:
        """继续：只允许已暂停的项目；排入一轮 trigger=resume 的推进。"""
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("leader_status") != "paused":
            return {"error": "只有已暂停的项目可以继续", "status_code": 400}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().resume(project_id)

        await self.ensure_runtime(project_id)
        rt = self.runtimes.get(project_id)
        if rt is not None:
            await rt.resume()
        else:
            await pm.update_leader_status(project_id, "working")
            await ActivityLog(pm.db).append(
                project_id, "resumed", action="继续项目", result="success",
            )
        return {"success": True, "state": "working"}

    async def stop_project_terminal(self, project_id: str) -> dict:
        """停止：终态。归档项目、移除运行时，团队 / 任务 / 黑板 / 日志保留。"""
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
            agent_id=project.get("leader_id_card"), detail={},
        )
        rt = self.runtimes.pop(project_id, None)
        if rt is not None:
            await rt.set_leader_status("stopped")
            await rt.stop()
        else:
            await pm.update_leader_status(project_id, "stopped")
        await pm.update_project_status(project_id, "archived")
        await pm.update_project_started(project_id, False)
        return {"success": True, "project": await pm.get_project(project_id)}

    async def raise_daily_limit(self, project_id: str, new_limit: int) -> dict:
        """用户手动提高当日上限。"""
        from backend.core.leader_budget import LeaderBudget

        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") == "container":
            return await self.get_project_services().raise_budget(project_id, new_limit)

        budget = LeaderBudget(pm.db, project_id)
        current = await budget.get()
        if new_limit <= current["used"]:
            return {"error": "新上限必须大于今日已用次数", "status_code": 400}

        updated = await budget.set_limit(new_limit)
        await ActivityLog(pm.db).append(
            project_id, "budget_event",
            action="提高当日上限", result="success",
            agent_id=project.get("leader_id_card"),
            detail={
                "event": "raised",
                "date": updated["date"],
                "used": updated["used"],
                "limit": updated["limit"],
            },
        )
        if (
            project.get("status") == "active"
            and project.get("leader_status") == "budget_exhausted"
        ):
            rt = self.runtimes.get(project_id)
            if rt is not None:
                await rt.set_leader_status("working")
                rt._last_activity_at = datetime.now()
                if rt._pending_triggers:
                    try:
                        asyncio.create_task(rt.request_round(
                            "resume", rt._pending_prompt,
                        ))
                    except RuntimeError:
                        pass
            else:
                await pm.update_leader_status(project_id, "working")
        return {"budget": await budget.get()}

    async def notify_member_task(
        self, project_id: str, task_id: str, success: bool, detail: Optional[dict] = None,
    ) -> dict:
        """成员任务完成 / 失败的事件入口（实际执行由执行引擎接入）。"""
        rt = await self.ensure_runtime(project_id)
        if rt is None:
            return {"error": "项目不存在或未启动", "status_code": 404}
        trigger = "member_task_done" if success else "member_task_failed"
        prompt = (
            f"成员任务 {task_id} 已{'完成' if success else '失败'}，"
            "请检查产出并决定下一步。"
        )
        result = await rt.request_round(trigger, prompt)
        return {"trigger": trigger, "result": result}

    async def delete_project(self, project_id: str) -> dict:
        """删除项目（用户操作）：先停运行时再删数据。"""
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
        """项目对话：用户消息只由 Leader 接收与回复"""
        if await self._is_container_project(project_id):
            return await self.get_project_services().chat(
                project_id, content, attachments=attachments,
                client_message_id=client_message_id,
            )
        rt = await self.ensure_runtime(project_id)
        if not rt:
            return {"error": "项目未启动，请先安排岗位并启动项目", "status_code": 404}
        return await rt.leader_chat(
            content, attachments=attachments,
            client_message_id=client_message_id,
        )

    async def chat_direct(
        self, project_id: str, id_card: str, content: str, attachments=None,
        client_message_id: Optional[str] = None,
    ) -> dict:
        """与项目内智能体单聊；只有 Leader 可以对话；创造者不直接对话。"""
        from backend.core.talent_pool import get_talent_pool

        pool = await get_talent_pool()
        profile = await pool.get(id_card)
        if profile is not None and profile.is_creator:
            # 先于运行时自愈判断：不产生模型调用，也不重建运行时
            return {"error": "创造者不直接与用户对话", "status_code": 400}

        if await self._is_container_project(project_id):
            return await self.get_project_services().chat_direct(
                project_id, id_card, content, attachments=attachments,
                client_message_id=client_message_id,
            )
        rt = await self.ensure_runtime(project_id)
        if not rt:
            return {"error": "项目未启动，请先安排岗位并启动项目", "status_code": 404}
        if id_card != rt.leader_id_card:
            return {"error": "只能与项目 Leader 对话", "status_code": 400}
        result = await rt.leader_chat_direct(
            id_card, content, attachments=attachments,
            client_message_id=client_message_id,
        )
        return {"result": result}

    # ─── 信息查询 ─────────────────────────────────────────

    async def get_project_state(self, project_id: str) -> dict:
        """获取项目运行时状态（智能体/黑板/聊天历史），用于前端初始化"""
        if await self._is_container_project(project_id):
            return await self.get_project_services().get_state(project_id)
        rt = await self.ensure_runtime(project_id)
        if not rt:
            return {
                "started": False, "mode": "none",
                "agents": [], "blackboard": {}, "chat_history": [],
            }
        return {
            "started": rt.started,
            "mode": rt.mode,
            "agents": rt.get_agents_info(),
            "blackboard": await rt.get_blackboard_view(),
            "chat_history": await rt.chat_history_for_init(),
        }

    async def get_project_live_state(self, project_id: str) -> dict:
        """获取项目实时状态：Leader 状态与正在进行的执行快照。"""
        if await self._is_container_project(project_id):
            return await self.get_project_services().get_live_state(project_id)
        pm = await get_project_manager()
        row = await pm.get_project(project_id)
        return {
            "leader_state": (row or {}).get("leader_status")
            or ("stopped" if not row else "working"),
            "executions": [],
        }

    async def retry_execution(self, project_id: str, execution_id: str) -> dict:
        """重试一条失败的用户消息执行；在启动项目服务前先拦截不可处理状态。"""
        pm = await get_project_manager()
        project = await pm.get_project(project_id)
        if not project:
            return {"error": "项目不存在", "status_code": 404}
        if project.get("runtime_mode") != "container":
            return {"error": "当前运行模式不支持重试执行", "status_code": 400}
        if project.get("status") not in ("active", "completed"):
            return {"error": "项目当前不可处理消息", "status_code": 400}
        leader_status = project.get("leader_status")
        if leader_status == "paused":
            return {"error": "项目已暂停，继续项目后才能重试", "status_code": 400}
        if leader_status == "budget_exhausted":
            return {"error": "今日模型调用预算已到顶，请先提高上限", "status_code": 400}
        if leader_status == "stopped":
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
        """读取项目资源（用户填写的键值对与备注）。"""
        blocked = await self._resource_project_check(project_id)
        if blocked is not None:
            return blocked
        return await self.get_project_services().get_resources(project_id)

    async def save_project_resources(
        self, project_id: str, resources: list[dict],
    ) -> dict:
        """整表保存项目资源。"""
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

    # ─── 项目文件上传与下载 ─────────────────────────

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


# 全局单例（轻量：仅管理运行时字典，不再在导入时创建智能体）
controller = Controller()