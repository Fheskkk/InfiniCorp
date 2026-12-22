"""
项目运行时 - 每个项目独立的运行上下文

每个已启动的项目拥有自己独立的
- 黑板（append-only 条目流，团队内共享，项目间隔离，隔离边界=project_id）
- 智能体实例集合（由用户组队时选定的智能体复制而来，agent_id=身份证号）
- 聊天历史
- 沙箱（Docker 容器 或 本地目录回退）
- 工具注册表

"复制智能体进沙箱"的语义：
- 文件改动：全部落在沙箱目录（Docker volume 或本地 sandbox 目录），不动沙箱外文件。
- 智能体成长：记忆/技能写到 (project_id, 身份证号) 作用域，人才库原版基线冻结不变。
- 读取知识：基线 + 本项目成长；写入：只写本项目作用域。
"""

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Callable

from backend.core.activity_log import ActivityLog
from backend.core.blackboard import BLOCK_IDS, Blackboard
from backend.core.file_transfer import (
    InvalidFilePath,
    attachment_meta,
    clean_display_name,
    iter_file,
    normalize_attachments,
    resolve_within,
    unique_upload_path,
    write_stream,
)
from backend.core.host_bridge import HostBridgeClient
from backend.core.leader_budget import (
    BudgetedLLMClient,
    BudgetExhaustedError,
    LeaderBudget,
)
from backend.core.leader_runtime import (
    LEADER_ROUND_ACTION_LIMIT,
    LEADER_TOOL_SCHEMAS,
    LeaderRuntime,
    llm_disabled,
    parse_leader_reply,
)
from backend.core.execution_engine import AgentExecutionEngine
from backend.core.execution_progress import result_failed
from backend.core.product_service import ProductService
from backend.core.prompt_versions import PromptVersionStore
from backend.core.skill_versions import SkillVersionStore
from backend.core.runtime_agent import RuntimeAgent
from backend.core.task_manager import TaskManager
from backend.core.tools import SandboxToolRegistry, create_default_registry
from backend.llm.client import LLMClient
from backend.models.schemas import ChatMessage, AgentStatus
from backend.db.database import get_project_sandbox_dir


def _tool_result_failed(result) -> bool:
    """工具结果是否是错误（用于活动日志的 result 字段）。"""
    return result_failed(result)


HEARTBEAT_PROMPT = (
    "内部巡检：检查公司是否有未完成的工作（待处理/运行中/失败的任务、未交付的用户请求、"
    "未验收的产物、需要返工的阻塞）。只在确实需要处理时调用工具推进；如果没有需要处理的"
    "事项，直接用一行「巡检完成，无待办」结束。不要列出需要用户决定的事项，不要要求用户"
    "确认，不要在回复里向用户汇报巡检过程。"
)


class ProjectRuntime:
    """单个项目的运行时上下文"""

    def __init__(
        self,
        project_id: str,
        project_manager,
        knowledge_store=None,
        broadcast: Optional[Callable] = None,
        execution_mode: str = "auto",
        workspace_path: Optional[Path] = None,
        memory_path: Optional[Path] = None,
    ):
        self.project_id = project_id
        if execution_mode not in ("auto", "container"):
            raise ValueError(f"不支持的项目执行模式: {execution_mode}")
        self._execution_mode = execution_mode
        self._workspace_path = Path(workspace_path) if workspace_path is not None else None
        self._memory_path = Path(memory_path) if memory_path is not None else None
        self.project_manager = project_manager
        self.knowledge_store = knowledge_store
        self._broadcast_fn = broadcast   # async (project_id, message) -> None
        self.leader_id_card: Optional[str] = None
        self.activity_log = ActivityLog(
            project_manager.db if project_manager is not None else None
        )
        # 任务清单、每日预算、轮次调度
        self.task_manager = TaskManager(project_manager.db, project_id)
        self.budget = LeaderBudget(project_manager.db, project_id)
        self._round_lock = asyncio.Lock()
        self._round_active = False
        self._pending_triggers: list[str] = []
        self._pending_prompt = ""
        self._scheduler_task: Optional[asyncio.Task] = None
        self.heartbeat_seconds = self._read_heartbeat_seconds()
        self._last_activity_at = datetime.now()
        self._round_seq = 0
        self._budget_limit_reached = False
        # 每个成员当前执行中的任务数与后台执行协程
        self._active_tasks: dict[str, int] = {}
        self._attempt_tasks: set[asyncio.Task] = set()

        # 每个项目一个 append-only 黑板，落库到共享 SQLite（隔离边界=project_id）
        self.blackboard = Blackboard(project_id, project_manager.db)
        # 黑板写入时增量推送 bb_entry 事件到本项目客户端
        self.blackboard.subscribe(self._on_bb_entry)
        self.agents: dict[str, RuntimeAgent] = {}       # 宿主模式的常驻实例；容器模式不使用
        self.agent_profiles: dict[str, object] = {}      # 容器项目的持久档案快照，不含临时对话
        self.agent_positions: dict[str, str] = {}
        self.agent_position_ids: dict[str, str] = {}
        self.execution_engine: Optional[AgentExecutionEngine] = None
        self.chat_history: list[ChatMessage] = []
        self.sandbox = None
        self.tool_registry = None
        self.mode = "none"                               # none | sandbox | local | container
        self._local_sandbox_path = None
        self.project_memory_manager = None
        self.product: Optional[ProductService] = None
        self.prompt_store: Optional[PromptVersionStore] = None
        self.skill_store: Optional[SkillVersionStore] = None
        self.started = False
        # 容器项目访问宿主人才库的受控客户端（宿主项目为 None）
        self._host_bridge: Optional[HostBridgeClient] = None

    # ─── 广播 ─────────────────────────────────────────────

    async def broadcast(self, msg_type: str, data):
        """广播消息到订阅本项目的 WebSocket 客户端"""
        if self._broadcast_fn:
            await self._broadcast_fn(self.project_id, {"type": msg_type, "data": data})

    async def _ws_tool_broadcast(self, message: dict):
        """工具调用广播（透传给本项目的客户端）"""
        if self._broadcast_fn:
            await self._broadcast_fn(self.project_id, message)

    async def set_leader_status(self, state: str) -> None:
        """更新项目 Leader 运行状态，并实时广播给前端。"""
        if self.project_manager is not None:
            await self.project_manager.update_leader_status(self.project_id, state)
        try:
            await self.broadcast("leader_status", {"state": state})
        except Exception:
            pass

    def note_activity(self) -> None:
        """记录最近一次真实活动时间；空闲心跳据此判断是否真正空闲。"""
        self._last_activity_at = datetime.now()

    async def get_company_profile(self) -> Optional[dict]:
        """读取公司业务与标准流程（company:profile 事实）。"""
        from backend.core.company_templates import load_company_profile

        return await load_company_profile(self.blackboard)

    async def company_profile_text(self) -> str:
        from backend.core.company_templates import format_company_profile

        try:
            profile = await self.get_company_profile()
        except Exception:
            return ""
        return format_company_profile(profile)

    async def _has_active_execution(self) -> bool:
        """当前是否有排队/运行中的执行或轮次；有就不触发心跳。"""
        if self._round_active or self._pending_triggers:
            return True
        if self.execution_engine is not None:
            if self.execution_engine.running_count() > 0:
                return True
            row = await self.project_manager.db.fetch_one(
                "SELECT COUNT(*) AS n FROM agent_executions "
                "WHERE project_id = ? AND status IN ('queued', 'running')",
                (self.project_id,),
            )
            return bool(row and int(row["n"]) > 0)
        return False

    # ─── 启动：建沙箱 + 复制智能体进沙箱 ────────────────────

    async def start(self, assigned_agents: list[dict], service_resume: bool = False) -> dict:
        """
        启动项目运行时。

        Args:
            assigned_agents: [{position_id, title, id_card}, ...]（已分配智能体的岗位）
            service_resume: 是否为服务重启后的运行时重建（会追加 service_resumed 活动日志）

        Returns:
            {mode, agents: [...]}
        """
        from backend.core.project_memory_manager import ProjectMemoryManager
        from backend.core.talent_pool import TalentPool
        from backend.core.sandbox_runtime import SandboxRuntime

        self.project_memory_manager = ProjectMemoryManager(
            self.project_id, memory_dir=self._memory_path
        )

        # 1) 构建执行环境：容器内模式直接使用项目目录；宿主模式保留自动沙箱选择
        sandbox_dir = self._workspace_path or get_project_sandbox_dir(self.project_id)
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        self.product = ProductService(
            self.project_id,
            sandbox_dir.parent,
            sandbox_dir,
            execution_mode=self._execution_mode,
            event_sink=self._on_product_event,
            resource_env_provider=self.load_resource_env,
        )

        if self._execution_mode == "container":
            self.sandbox = None
            self.tool_registry = create_default_registry(open_access=True)
            self.tool_registry.knowledge_store = self.knowledge_store
            self.tool_registry.blackboard = self.blackboard
            self.tool_registry.project_id = self.project_id
            self.tool_registry.project_manager = self.project_manager
            self.tool_registry.set_ws_broadcast(self._ws_tool_broadcast)
            self._local_sandbox_path = sandbox_dir
            self.mode = "container"
            bridge = HostBridgeClient()
            self._host_bridge = bridge if bridge.configured else None
            print(f"[运行时] 项目 {self.project_id} 使用容器内项目工作区: {sandbox_dir}")
        else:
            sandbox = SandboxRuntime(self.project_id, sandbox_dir)
            docker_ok = False
            try:
                docker_ok = await sandbox.start()
            except Exception as e:
                print(f"[运行时] Docker 沙箱启动异常，回退本地模式: {e}")
                docker_ok = False

            if docker_ok:
                self.sandbox = sandbox
                self.tool_registry = SandboxToolRegistry(
                    sandbox=sandbox,
                    project_manager=self.project_manager,
                    project_id=self.project_id,
                    open_access=True,
                )
                self.tool_registry.set_ws_broadcast(self._ws_tool_broadcast)
                self.tool_registry.knowledge_store = self.knowledge_store
                self.tool_registry.blackboard = self.blackboard
                self.mode = "sandbox"
                print(f"[运行时] 项目 {self.project_id} 使用 Docker 沙箱")
            else:
                # 本地模式：工具直接操作宿主沙箱目录
                self.tool_registry = create_default_registry(open_access=True)
                self.tool_registry.knowledge_store = self.knowledge_store
                self.tool_registry.blackboard = self.blackboard
                self.tool_registry.project_id = self.project_id
                self._local_sandbox_path = sandbox_dir
                self.mode = "local"
                print(f"[运行时] 项目 {self.project_id} 使用本地文件模式: {sandbox_dir}")

        self.tool_registry.resource_env_provider = self.load_resource_env
        self.tool_registry.product_service = self.product
        self.prompt_store = PromptVersionStore(self)
        self.tool_registry.prompt_store = self.prompt_store
        self.skill_store = SkillVersionStore(self)
        self.tool_registry.skill_store = self.skill_store

        # 2) 加载持久档案；容器项目不再为每个 Agent 保留常驻对话对象
        pool = TalentPool(self.project_manager.db)
        await self._resolve_leader()
        loaded = []
        for item in assigned_agents:
            profile = await pool.get(item["id_card"])
            if not profile:
                print(f"[运行时] 跳过不存在的智能体: {item['id_card']}")
                continue
            active_prompt = await self.prompt_store.active(profile.id_card)
            if active_prompt is not None:
                profile = profile.model_copy(
                    update={"system_prompt": active_prompt["content"]}
                )
            self.agent_profiles[profile.id_card] = profile
            self.agent_positions[profile.id_card] = item.get("title", "")
            self.agent_position_ids[profile.id_card] = item.get("position_id", "")
            if self._execution_mode != "container":
                agent = self._construct_agent(profile, item.get("title", ""), "legacy")
                self.agents[profile.id_card] = agent
            loaded.append({
                "id_card": profile.id_card,
                "name": profile.name,
                "avatar": profile.avatar,
                "position": item.get("title", ""),
            })

        self.started = True
        if self._execution_mode == "container":
            self.execution_engine = AgentExecutionEngine(self)
            self.tool_registry.blackboard_tasks = self.execution_engine.blackboard_tasks
        # 服务重启 / 重建运行时：遗留的 running 尝试收尾，不会自动重试
        await self.task_manager.cancel_running_attempts()
        self._active_tasks.clear()
        await self._load_chat_history()
        self._restore_leader_conversation()
        await self._restore_leader_state(service_resume)
        if self.product is not None:
            await self.product.recover()
        if self.execution_engine is not None:
            await self.execution_engine.start()
        self._start_scheduler()
        return {"mode": self.mode, "agents": loaded}

    async def _resolve_leader(self):
        """从 projects.leader_id_card 或内置 Leader 岗位解析本项目 Leader 身份证号"""
        if self.leader_id_card:
            return
        try:
            row = await self.project_manager.db.fetch_one(
                "SELECT leader_id_card FROM projects WHERE id = ?", (self.project_id,)
            )
            if row and row["leader_id_card"]:
                self.leader_id_card = row["leader_id_card"]
                return
            row = await self.project_manager.db.fetch_one(
                "SELECT assigned_agent_card FROM project_positions "
                "WHERE project_id = ? AND is_leader = 1 LIMIT 1",
                (self.project_id,),
            )
            if row and row["assigned_agent_card"]:
                self.leader_id_card = row["assigned_agent_card"]
        except Exception as e:
            print(f"[运行时] 解析 Leader 失败: {e}")

    async def _load_chat_history(self, limit: int = 1000):
        """从 conversations 表恢复聊天历史（含 Leader 的 meta），重启后仍可读"""
        if self.project_manager is None or getattr(self.project_manager, "db", None) is None:
            return
        try:
            rows = await self.project_manager.db.fetch_all(
                "SELECT * FROM (SELECT * FROM conversations WHERE project_id = ? "
                "ORDER BY created_at DESC LIMIT ?) ORDER BY created_at ASC",
                (self.project_id, limit),
            )
        except Exception as e:
            print(f"[运行时] 加载聊天历史失败: {e}")
            return
        history = []
        for row in rows:
            meta = None
            attachments = None
            if row.get("metadata"):
                try:
                    meta = json.loads(row["metadata"])
                except (TypeError, json.JSONDecodeError):
                    meta = None
            if isinstance(meta, dict):
                attachments = meta.pop("__attachments__", None)
                if not meta:
                    meta = None
            try:
                timestamp = datetime.fromisoformat(row["created_at"])
            except (TypeError, ValueError):
                timestamp = datetime.now()
            history.append(ChatMessage(
                id=row["id"],
                role=row["role"],
                content=row["content"],
                agent_id=row.get("agent_id"),
                chat_type="direct" if row.get("agent_id") else "group",
                meta=meta,
                attachments=attachments,
                timestamp=timestamp,
            ))
        self.chat_history = history

    # ─── 预算、任务与轮次调度 ───────────────────────

    @staticmethod
    def _read_heartbeat_seconds() -> float:
        """空闲心跳间隔：固定 600 秒；测试直接改实例字段缩短。"""
        return 600.0

    async def load_resource_env(self) -> dict[str, str]:
        """读取用户配置的项目资源，供容器命令与产品进程作为环境变量使用。"""
        db = getattr(self.project_manager, "db", None)
        if db is None:
            return {}
        from backend.core.project_resources import resource_env

        try:
            return await resource_env(db, self.project_id)
        except Exception as exc:
            print(f"[运行时] 读取项目资源失败: {exc}")
            return {}

    def _make_llm(self, profile) -> BudgetedLLMClient:
        """每位智能体独立客户端，外面统一套项目预算计数。"""
        return BudgetedLLMClient(
            LLMClient(model=profile.recommended_model or None),
            self.budget,
            on_limit=self._mark_budget_limit,
        )

    def _construct_agent(self, profile, position_title: str, execution_id: str):
        """按持久档案构造一次执行对象；容器执行结束后不保存该对象。"""
        agent_cls = LeaderRuntime if profile.id_card == self.leader_id_card else RuntimeAgent
        agent = agent_cls(
            profile=profile,
            position_title=position_title,
            blackboard=self.blackboard,
            llm=self._make_llm(profile),
            project_id=self.project_id,
            knowledge_store=self.knowledge_store,
            project_memory_manager=self.project_memory_manager,
            project_manager=self.project_manager,
            tool_registry=self.tool_registry,
        )
        if self.mode in ("local", "container"):
            agent._local_sandbox_path = self._local_sandbox_path
        if self._execution_mode == "container":
            agent._execution_id = execution_id
        if isinstance(agent, LeaderRuntime):
            agent.task_manager = self.task_manager
            agent.project_runtime = self
            agent.host_bridge = self._host_bridge
            from backend.core.position_manager import PositionManager
            agent.position_manager = PositionManager(self.project_manager.db)
        return agent

    def _create_execution_agent(self, id_card: str, execution_id: str):
        profile = self.agent_profiles.get(id_card)
        if profile is None:
            raise RuntimeError("执行者不在本项目")
        return self._construct_agent(
            profile, self.agent_positions.get(id_card, ""), execution_id,
        )

    async def _mark_budget_limit(self):
        """某次请求刚好用满当日额度：先记标记，由入口在动作结束时统一收尾。"""
        self._budget_limit_reached = True

    def _restore_leader_conversation(self, limit: int = 10):
        """把最近 10 条 Leader / 用户消息装回 Leader 上下文。"""
        leader = self.leader
        if leader is None:
            return
        messages = [m for m in self.chat_history if m.role in ("user", "assistant")][-limit:]
        leader._conversation_history = [
            {"role": m.role, "content": m.content} for m in messages
        ]

    async def _restore_leader_state(self, service_resume: bool):
        """服务重启后按项目状态恢复 Leader 运行状态；不自动推进。"""
        db = getattr(self.project_manager, "db", None)
        if db is None:
            return
        row = await db.fetch_one(
            "SELECT status, leader_status FROM projects WHERE id = ?",
            (self.project_id,),
        )
        if not row:
            return
        status = row.get("status")
        leader_status = row.get("leader_status") or "working"
        if status == "completed":
            desired = "completed"
        elif status == "archived":
            desired = "stopped"
        elif status == "active" and leader_status in (
            "working", "waiting_user", "paused", "budget_exhausted",
        ):
            desired = leader_status
        else:
            desired = "working"
        if desired != leader_status:
            await self.set_leader_status(desired)
        if service_resume:
            await self.activity_log.append(
                self.project_id,
                "service_resumed",
                action="服务重启恢复",
                result="success",
                agent_id=self.leader_id_card,
                detail={"state": desired},
            )

    def _start_scheduler(self):
        if not self.started or self._scheduler_task is not None:
            return
        if getattr(self.project_manager, "db", None) is None:
            return
        try:
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        except RuntimeError:
            # 没有运行中的事件循环（纯同步单元测试）时不启动调度
            self._scheduler_task = None

    async def _scheduler_loop(self):
        interval = min(30.0, max(0.05, self.heartbeat_seconds / 2))
        while self.started:
            await asyncio.sleep(interval)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[运行时] 调度 tick 失败: {e}")

    def _heartbeat_due(self, now: Optional[datetime] = None) -> bool:
        now = now or datetime.now()
        return now - self._last_activity_at >= timedelta(seconds=self.heartbeat_seconds)

    async def tick(self, now: Optional[datetime] = None) -> dict:
        """调度器一次心跳检查：先处理跨日预算，再看是否该触发心跳轮次。"""
        if not self.started:
            return {"heartbeat": False}
        now = now or datetime.now()
        row = await self.project_manager.get_project(self.project_id)
        if not row:
            return {"heartbeat": False}

        rolled = await self._rollover_budget_if_new_day(now)
        if rolled:
            row = await self.project_manager.get_project(self.project_id)

        if (
            row.get("status") == "active"
            and row.get("leader_status") == "working"
            and self._heartbeat_due(now)
        ):
            if await self._has_active_execution():
                self.note_activity()
                return {"heartbeat": False}
            await self.activity_log.append(
                self.project_id,
                "heartbeat",
                action="空闲心跳",
                result="success",
                agent_id=self.leader_id_card,
                detail={"interval_seconds": self.heartbeat_seconds},
            )
            self._last_activity_at = now
            await self.request_round("heartbeat", HEARTBEAT_PROMPT)
            return {"heartbeat": True}
        return {"heartbeat": False}

    async def _rollover_budget_if_new_day(self, now: Optional[datetime] = None) -> bool:
        rolled = await self.budget.rollover_if_new_day(now)
        if not rolled:
            return False
        row = await self.project_manager.get_project(self.project_id)
        if (
            row
            and row.get("status") == "active"
            and row.get("leader_status") == "budget_exhausted"
        ):
            await self.set_leader_status("working")
            self._last_activity_at = now or datetime.now()
        await self.activity_log.append(
            self.project_id,
            "budget_event",
            action="跨日预算重置",
            result="info",
            agent_id=self.leader_id_card,
            detail={
                "event": "reset",
                "previous_date": rolled["previous"]["date"],
                "date": rolled["budget"]["date"],
                "used": rolled["budget"]["used"],
                "limit": rolled["budget"]["limit"],
            },
        )
        return True

    # ─── 信息查询 ─────────────────────────────────────────

    def get_agents_info(self) -> list[dict]:
        """项目内智能体信息（含岗位、名片摘要与执行中的任务数）"""
        if self._execution_mode == "container":
            result = []
            for id_card, profile in self.agent_profiles.items():
                running = (
                    self.execution_engine.running_count(id_card)
                    if self.execution_engine is not None else 0
                )
                result.append({
                    "id": id_card,
                    "id_card": id_card,
                    "name": profile.name,
                    "role": self.agent_positions.get(id_card, ""),
                    "position": self.agent_positions.get(id_card, ""),
                    "description": profile.card_front.summary,
                    "avatar": profile.avatar,
                    "status": "working" if running else "idle",
                    "can_read": list(BLOCK_IDS),
                    "can_write": list(BLOCK_IDS),
                    "active_task_count": running,
                })
            return result
        result = []
        for agent in self.agents.values():
            info = agent.get_info().model_dump()
            info["position"] = agent.position_title
            info["id_card"] = agent.id
            info["active_task_count"] = self._active_tasks.get(agent.id, 0)
            result.append(info)
        return result

    @property
    def leader(self) -> Optional[LeaderRuntime]:
        """本项目 Leader；容器路径按档案创建临时执行对象。"""
        if self.leader_id_card:
            if self._execution_mode == "container" and self.leader_id_card in self.agent_profiles:
                return self._create_execution_agent(self.leader_id_card, "leader-preview")
            agent = self.agents.get(self.leader_id_card)
            if isinstance(agent, LeaderRuntime):
                return agent
        return None

    async def _instantiate_agent(self, item: dict) -> Optional[RuntimeAgent]:
        """按岗位绑定创建运行时智能体（Leader 用 LeaderRuntime）"""
        from backend.core.talent_pool import TalentPool

        pool = TalentPool(self.project_manager.db)
        profile = await pool.get(item["id_card"])
        if not profile:
            print(f"[运行时] 跳过不存在的智能体: {item['id_card']}")
            return None
        llm = self._make_llm(profile)
        agent_cls = LeaderRuntime if profile.id_card == self.leader_id_card else RuntimeAgent
        agent = agent_cls(
            profile=profile,
            position_title=item.get("title", ""),
            blackboard=self.blackboard,
            llm=llm,
            project_id=self.project_id,
            knowledge_store=self.knowledge_store,
            project_memory_manager=self.project_memory_manager,
            project_manager=self.project_manager,
            tool_registry=self.tool_registry,
        )
        if self.mode in ("local", "container"):
            agent._local_sandbox_path = self._local_sandbox_path
        if isinstance(agent, LeaderRuntime):
            agent.task_manager = self.task_manager
            agent.project_runtime = self
            from backend.core.position_manager import PositionManager
            agent.position_manager = PositionManager(self.project_manager.db)
        self.agents[profile.id_card] = agent
        return agent

    async def attach_agent(self, item: dict) -> Optional[RuntimeAgent]:
        """向运行中的项目追加一名成员（招聘 / 手工绑定的即时生效）"""
        if item["id_card"] in self.agents:
            return self.agents[item["id_card"]]
        return await self._instantiate_agent(item)

    def detach_agent(self, id_card: str) -> None:
        """从运行中的项目移除一名成员（解雇 / 解绑）"""
        self.agents.pop(id_card, None)

    async def sync_members(self, assigned_agents: list[dict]) -> None:
        """让运行时成员集合与数据库岗位绑定保持一致"""
        if self._execution_mode == "container":
            from backend.core.talent_pool import TalentPool

            wanted = {item["id_card"]: item for item in assigned_agents}
            pool = TalentPool(self.project_manager.db)
            for card in list(self.agent_profiles):
                if card not in wanted:
                    self.agent_profiles.pop(card, None)
                    self.agent_positions.pop(card, None)
                    self.agent_position_ids.pop(card, None)
            for card, item in wanted.items():
                profile = await pool.get(card)
                if profile is not None:
                    active_prompt = await self.prompt_store.active(card)
                    if active_prompt is not None:
                        profile = profile.model_copy(
                            update={"system_prompt": active_prompt["content"]}
                        )
                    self.agent_profiles[card] = profile
                    self.agent_positions[card] = item.get("title", "")
                    self.agent_position_ids[card] = item.get("position_id", "")
            if self.execution_engine is not None:
                await self.execution_engine.blackboard_tasks.schedule_ready()
            return
        wanted = {item["id_card"]: item for item in assigned_agents}
        for card in list(self.agents):
            if card not in wanted:
                self.detach_agent(card)
        for card, item in wanted.items():
            if card not in self.agents:
                await self.attach_agent(item)

    async def sync_members_from_positions(self) -> None:
        """按岗位表刷新运行时成员（Leader 招聘 / 解雇后立即生效，）。"""
        from backend.core.position_manager import PositionManager

        pos_mgr = PositionManager(self.project_manager.db)
        await self.sync_members(await pos_mgr.get_assigned_agents(self.project_id))

    # ─── 任务派发与并行执行 ─────────────────────────

    async def _position_of(self, id_card: str) -> Optional[str]:
        if getattr(self.project_manager, "db", None) is None or not id_card:
            return None
        row = await self.project_manager.db.fetch_one(
            "SELECT id FROM project_positions "
            "WHERE project_id = ? AND assigned_agent_card = ? LIMIT 1",
            (self.project_id, id_card),
        )
        return row["id"] if row else None

    @staticmethod
    def _member_limit_error() -> dict:
        return {
            "success": False,
            "error": "单个智能体最多同时执行 5 个任务",
            "status_code": 400,
            "reason": "parallel_limit",
        }

    async def dispatch_task(
        self,
        title: str = "",
        description: str = "",
        assignee_id_card: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> dict:
        """派发任务：创建（或复用）任务并开启一次执行尝试。

 同一智能体同时最多 5 个执行中任务；超限时返回 400 语义的失败结果，
 且不为新任务创建任务记录或执行尝试。
 """
        if self.execution_engine is not None:
            return {
                "success": False,
                "error": "unsupported_legacy_runtime：请使用 task_publish 发布黑板任务",
                "status_code": 410,
            }
        if not self.started:
            return {"success": False, "error": "项目未启动", "status_code": 400}

        task: Optional[dict] = None
        if task_id:
            task = await self.task_manager.get(task_id)
            if task is None:
                return {"success": False, "error": "任务不存在", "status_code": 404}
            if task["status"] in ("done", "cancelled"):
                return {
                    "success": False,
                    "error": "任务已结束，不能再次派发",
                    "status_code": 400,
                }
            assignee = task["assignee_id_card"]
            if not assignee:
                return {
                    "success": False,
                    "error": "任务没有执行者",
                    "status_code": 400,
                }
            if assignee not in self.agents:
                return {
                    "success": False,
                    "error": "执行者不在本项目",
                    "status_code": 400,
                }
        else:
            assignee = assignee_id_card or ""
            if not assignee:
                return {
                    "success": False,
                    "error": "任务需要执行者",
                    "status_code": 400,
                }
            if assignee not in self.agents:
                return {
                    "success": False,
                    "error": "执行者不在本项目",
                    "status_code": 400,
                }
            if isinstance(self.agents[assignee], LeaderRuntime):
                return {
                    "success": False,
                    "error": "Leader 不能作为任务执行者",
                    "status_code": 400,
                }

        if await self.task_manager.running_count(assignee) >= 5:
            await self.activity_log.append(
                self.project_id, "task_assigned",
                action="派发任务", result="rejected",
                actor="leader", agent_id=assignee, task_id=task_id,
                detail={
                    "reason": "parallel_limit",
                    "assignee_id_card": assignee,
                    "title": title or (task or {}).get("title", ""),
                },
            )
            return self._member_limit_error()

        if task is None:
            task = await self.task_manager.create(
                title=title,
                description=description,
                assignee_id_card=assignee,
                status="pending",
                position_id=await self._position_of(assignee),
            )
        elif await self.task_manager.failure_count(task["id"]) >= 10:
            # Leader 显式重试：新的连续失败计数从 0 开始
            await self.task_manager.reset_failure(task["id"])

        attempt = await self.task_manager.start_attempt(task["id"], assignee)
        task = await self.task_manager.get(task["id"])
        self._active_tasks[assignee] = self._active_tasks.get(assignee, 0) + 1
        agent = self.agents.get(assignee)
        if agent is not None:
            agent.status = AgentStatus.WORKING
        await self.activity_log.append(
            self.project_id, "task_assigned",
            action="派发任务", result="success",
            actor="leader", agent_id=assignee, task_id=task["id"],
            position_id=task.get("position_id") or await self._position_of(assignee),
            detail={
                "task_id": task["id"],
                "attempt_id": attempt["attempt_id"],
                "attempt": attempt["attempt"],
                "title": task["title"],
            },
        )
        await self.broadcast("agent_status", self.get_agents_info())

        background = asyncio.create_task(self._run_task_attempt(task, attempt))
        self._attempt_tasks.add(background)
        background.add_done_callback(self._attempt_tasks.discard)
        return {"success": True, "task": task, "attempt": attempt}

    async def correct_task(self, task_id: str, output: str) -> dict:
        """Leader 自己修正任务产出：保存为一条新的成功尝试，不覆盖旧尝试。

 Leader 的执行不占成员并行名额，因此这里只记录尝试，不检查 5 个上限。
 """
        task = await self.task_manager.get(task_id)
        if task is None:
            return {"success": False, "error": "任务不存在", "status_code": 404}
        if not (output or "").strip():
            return {"success": False, "error": "修正产出不能为空", "status_code": 400}
        attempt = await self.task_manager.start_attempt(task_id, self.leader_id_card)
        await self.task_manager.finish_attempt(
            attempt["attempt_id"], "success", output=output, failure_count=0
        )
        await self.task_manager.update(task_id, status="done")
        await self.task_manager.reset_failure(task_id)
        await self.activity_log.append(
            self.project_id, "task_output",
            action="Leader 修正产出", result="success",
            actor="leader", agent_id=self.leader_id_card, task_id=task_id,
            position_id=task.get("position_id"),
            detail={
                "task_id": task_id,
                "attempt_id": attempt["attempt_id"],
                "agent_id": self.leader_id_card,
                "output": output,
            },
        )
        await self.blackboard.write(
            "artifacts",
            f"task:{task_id}:{attempt['attempt_id']}",
            (output.strip().replace("\n", " ")[:120] or "Leader 修正产出"),
            detail=json.dumps({
                "task_id": task_id,
                "attempt_id": attempt["attempt_id"],
                "agent_id": self.leader_id_card,
                "output": output,
            }, ensure_ascii=False),
            source=self.leader_id_card,
        )
        return {
            "success": True,
            "task": await self.task_manager.get(task_id),
            "attempt": await self.task_manager.get_attempt(attempt["attempt_id"]),
        }

    def _build_task_instruction(self, task: dict, prior_attempts: list[dict]) -> str:
        """本任务自己的指令 + 它自己此前尝试的摘要；不掺入其它并行任务的内容。"""
        parts = [
            f"任务 id：{task['id']}",
            f"任务标题：{task['title']}",
        ]
        if task.get("description"):
            parts.append(f"任务说明：{task['description']}")
        if prior_attempts:
            lines = []
            for item in prior_attempts:
                text = (item.get("output") or item.get("error") or "").strip()
                if len(text) > 500:
                    text = text[:500] + "…"
                lines.append(
                    f"- 第 {item['attempt']} 次（{item['status']}）：{text or '无产出'}"
                )
            parts.append("你此前在本任务上的尝试：\n" + "\n".join(lines))
        parts.append(
            "交付要求：必须产出真实产物，并在回复里给出产物相对路径、关键结果和可核查证据；"
            "文件类成果保存到工作区任务指定的路径。完成前自检产物存在且非空，"
            "不得用口头说明代替产物；任务是否通过由后续独立质检/验收决定。"
        )
        parts.append("请开始执行这个任务。")
        return "\n\n".join(parts)

    async def _finish_task_attempt_success(
        self, task: dict, attempt: dict, agent, output: str
    ) -> None:
        await self.task_manager.finish_attempt(
            attempt["attempt_id"], "success", output=output, failure_count=0
        )
        await self.task_manager.update(task["id"], status="done")
        await self.task_manager.reset_failure(task["id"])
        await self.activity_log.append(
            self.project_id, "task_output",
            action="成员产出", result="success",
            actor="member", agent_id=attempt["agent_id"], task_id=task["id"],
            position_id=(await self._position_of(attempt["agent_id"])),
            detail={
                "task_id": task["id"],
                "attempt_id": attempt["attempt_id"],
                "agent_id": attempt["agent_id"],
                "output": output,
            },
        )
        summary = (output or "").strip().replace("\n", " ")[:120] or "任务已完成"
        await self.blackboard.write(
            "artifacts",
            f"task:{task['id']}:{attempt['attempt_id']}",
            summary,
            detail=json.dumps({
                "task_id": task["id"],
                "attempt_id": attempt["attempt_id"],
                "agent_id": attempt["agent_id"],
                "output": output,
            }, ensure_ascii=False),
            source=attempt["agent_id"],
        )

    async def _finish_task_attempt_failure(
        self, task: dict, attempt: dict, error: str
    ) -> int:
        count = await self.task_manager.record_failure(task["id"])
        await self.task_manager.finish_attempt(
            attempt["attempt_id"], "failed", output="", error=error,
            failure_count=count,
        )
        if count >= 10:
            await self.task_manager.update(task["id"], status="failed")
        else:
            await self.task_manager.update(task["id"], status="in_progress")
        await self.activity_log.append(
            self.project_id, "task_output",
            action="成员产出", result="failed",
            actor="member", agent_id=attempt["agent_id"], task_id=task["id"],
            position_id=(await self._position_of(attempt["agent_id"])),
            detail={
                "task_id": task["id"],
                "attempt_id": attempt["attempt_id"],
                "agent_id": attempt["agent_id"],
                "output": "",
                "error": error,
            },
        )
        if count >= 10:
            await self.activity_log.append(
                self.project_id, "task_failure",
                action="任务连续失败", result="failed",
                actor="member", agent_id=attempt["agent_id"], task_id=task["id"],
                position_id=(await self._position_of(attempt["agent_id"])),
                detail={
                    "task_id": task["id"],
                    "attempt_id": attempt["attempt_id"],
                    "failure_count": 10,
                    "error": error,
                },
            )
        return count

    async def _run_task_attempt(self, task: dict, attempt: dict) -> None:
        """后台执行一次任务尝试：产出独立记录，失败计数按任务累计。"""
        agent = self.agents.get(attempt["agent_id"])
        agent_id = attempt["agent_id"]
        try:
            if agent is None or not hasattr(agent, "execute_task"):
                raise RuntimeError("执行者不在本项目")
            prior = [
                item for item in await self.task_manager.list_attempts(task["id"])
                if item["attempt_id"] != attempt["attempt_id"]
                and item["status"] != "running"
            ]
            instruction = self._build_task_instruction(task, prior)
            output, had_tool_error = await agent.execute_task(instruction)
            if had_tool_error:
                raise RuntimeError("任务执行中出现工具错误")
            if not (output or "").strip():
                raise RuntimeError("任务执行没有产出")
            await self._finish_task_attempt_success(task, attempt, agent, output)
            trigger = "member_task_done"
            prompt = f"成员任务 {task['id']} 已完成，请检查产出并决定下一步。"
        except asyncio.CancelledError:
            await self.task_manager.finish_attempt(
                attempt["attempt_id"], "cancelled", output="",
                error="项目停止，执行尝试被取消",
            )
            raise
        except Exception as e:
            count = await self._finish_task_attempt_failure(task, attempt, str(e))
            trigger = "member_task_failed"
            if count >= 10:
                prompt = (
                    f"成员任务 {task['id']} 已连续失败 10 次并停止。"
                    "请决定重试、换人、改方案或放弃。"
                )
            else:
                prompt = (
                    f"成员任务 {task['id']} 执行失败（连续失败 {count} 次），"
                    "请决定是否重试或调整。"
                )
        finally:
            remaining = max(0, self._active_tasks.get(agent_id, 1) - 1)
            self._active_tasks[agent_id] = remaining
            if agent is not None:
                agent.status = (
                    AgentStatus.WORKING if remaining else AgentStatus.IDLE
                )
            await self.broadcast("agent_status", self.get_agents_info())

        try:
            asyncio.create_task(self.request_round(trigger, prompt))
        except RuntimeError:
            pass

    async def get_blackboard_view(self) -> dict:
        """给前端的黑板完整视图（按 6 个 block 分组的条目流，含历史版本）"""
        return await self.blackboard.read_all_for_ui(viewer_role="user")

    async def get_deliveries(self) -> dict:
        rows = await self.blackboard.read(
            block="delivery", status=None, limit=1000, viewer_role="user",
        )
        deliveries = []
        for row in rows:
            full = await self.blackboard.read_detail(row["id"], viewer_role="user")
            try:
                detail = json.loads((full or {}).get("detail") or "{}")
            except (TypeError, ValueError):
                detail = {}
            deliveries.append({
                "entry_id": row["id"], "summary": row["summary"],
                "detail_index": row["id"],
                "source_execution": detail.get("execution_id"),
                "created_at": row["created_at"],
            })
        return {"deliveries": deliveries}

    async def _on_product_event(self, event: str, info: dict) -> None:
        """产品运行变化进入项目黑板，后续临时执行可以据此恢复产品现状。"""
        existing = await self.blackboard.read(block="facts", key="product:runtime")
        detail = dict(info)
        detail["event"] = event
        await self.blackboard.write(
            "facts",
            "product:runtime",
            f"产品 {info['status']}，版本 {info['version']}，地址 {info['url']}",
            detail=json.dumps(detail, ensure_ascii=False),
            source="system",
            supersedes=existing[0]["id"] if existing else None,
        )
        if event == "running" and info["version"] > 0:
            await self.blackboard.write(
                "delivery",
                f"product:{info['version']}:event:{info.get('execution_id', 'system')}",
                f"产品版本 {info['version']} 已运行：{info['url']}",
                detail=json.dumps({
                    "product_url": info["url"],
                    "version": info["version"],
                    "summary": "产品运行检查通过",
                    "health_status": info["status"],
                    "execution_id": info.get("execution_id", "system"),
                    "task_id": None,
                }, ensure_ascii=False),
                source=info.get("execution_id", "system"),
            )
        public_info = {
            key: info.get(key)
            for key in ("url", "status", "version", "updated_at", "error")
        }
        try:
            await self.broadcast("product_update", public_info)
        except Exception:
            pass

    async def _on_bb_entry(self, event: dict):
        """只向项目管理用户推送其可见条目；内部订阅仍保留完整事实。"""
        entry = event.get("entry")
        if entry is None:
            await self.broadcast("bb_entry", None)
            return
        if entry.get("visibility", "project") not in ("project", "delivery"):
            return
        await self.broadcast("bb_entry", entry)

    def get_chat_history(self, limit: int = 100) -> list[dict]:
        return [self._msg_to_dict(m) for m in self.chat_history[-limit:]]

    async def chat_history_for_init(self, limit: int = 100) -> list[dict]:
        """初始化用的聊天历史：给已经被后续成功重试处理的失败提示补上已解决标记。"""
        messages = self.get_chat_history(limit)
        has_failure = any(
            message.get("role") == "system"
            and isinstance(message.get("meta"), dict)
            and message["meta"].get("kind") == "execution_failure"
            for message in messages
        )
        if not has_failure:
            return messages
        db = getattr(self.project_manager, "db", None)
        if db is None:
            return messages
        try:
            rows = await db.fetch_all(
                "SELECT e.execution_id, re.payload FROM agent_executions e "
                "JOIN runtime_events re ON re.event_id = e.trigger_event_id "
                "WHERE e.project_id = ? AND e.status = 'succeeded' "
                "AND e.trigger_type = 'user_message'",
                (self.project_id,),
            )
        except Exception as exc:
            print(f"[运行时] 读取消息处理结果失败: {exc}")
            return messages
        resolved: dict[str, str] = {}
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except (TypeError, ValueError):
                continue
            meta = payload.get("metadata") if isinstance(payload, dict) else None
            if not isinstance(meta, dict):
                continue
            execution_id = row["execution_id"]
            message_id = meta.get("message_id")
            client_message_id = meta.get("client_message_id")
            if message_id:
                resolved[message_id] = execution_id
            if client_message_id:
                resolved.setdefault(client_message_id, execution_id)
        if not resolved:
            return messages
        annotated: list[dict] = []
        for message in messages:
            meta = message.get("meta")
            if (
                message.get("role") == "system"
                and isinstance(meta, dict)
                and meta.get("kind") == "execution_failure"
            ):
                key = meta.get("message_id") or meta.get("client_message_id")
                resolved_by = resolved.get(key)
                if resolved_by:
                    message = dict(message)
                    meta = dict(meta)
                    meta["resolved"] = True
                    meta["resolved_execution_id"] = resolved_by
                    message["meta"] = meta
            annotated.append(message)
        return annotated

    def _msg_to_dict(self, msg: ChatMessage) -> dict:
        return {
            "id": msg.id, "role": msg.role, "content": msg.content,
            "agent_id": msg.agent_id, "agent_name": msg.agent_name,
            "avatar": msg.avatar, "chat_type": msg.chat_type,
            "meta": msg.meta,
            "attachments": msg.attachments or [],
            "timestamp": msg.timestamp.isoformat(),
        }

    # 会话方法见下方续写
    # __RUNTIME_CHAT_PLACEHOLDER__

    async def _update_conversation_state(
        self, content: str, attachments: Optional[list] = None,
        message_id: Optional[str] = None,
    ) -> None:
        """把目标连续性与用户工作请求保存为独立事实，不依赖最近消息窗口推算。"""
        rows = await self.blackboard.read(block="facts", key="project:conversation")
        previous = {}
        if rows:
            detail = await self.blackboard.read_detail(rows[0]["id"])
            try:
                previous = json.loads(detail.get("detail") or "{}")
            except (TypeError, ValueError):
                previous = {}
        attachments = list(attachments or [])
        summary = (content or "").strip()
        if not summary and attachments:
            names = "、".join(
                str(item.get("name") or item.get("path") or "")
                for item in attachments if isinstance(item, dict)
            )
            summary = f"用户上传了文件：{names or '未命名文件'}"
        project = None
        try:
            project = await self.project_manager.get_project(self.project_id)
        except Exception:
            project = None
        orders = list(previous.get("work_orders") or [])
        if summary or attachments:
            orders.append({
                "message_id": message_id,
                "content": (content or "").strip(),
                "summary": summary,
                "attachments": [
                    {
                        "name": item.get("name") or "",
                        "path": item.get("path") or "",
                        "size": item.get("size"),
                    }
                    for item in attachments if isinstance(item, dict)
                ],
                "created_at": datetime.now().isoformat(timespec="seconds"),
            })
            orders = orders[-20:]
        state = {
            "original_goal": (
                previous.get("original_goal")
                or summary
                or (project or {}).get("description")
                or ""
            ),
            "current_need": summary or previous.get("current_need", ""),
            "unresolved_feedback": summary or previous.get("unresolved_feedback", ""),
            "work_orders": orders,
        }
        await self.blackboard.write(
            "facts", "project:conversation", "项目目标与当前用户需求",
            detail=json.dumps(state, ensure_ascii=False), source="system",
            supersedes=rows[0]["id"] if rows else None,
        )

    async def _record_user_msg(
        self, content: str, chat_type: str,
        attachments: Optional[list] = None,
        client_message_id: Optional[str] = None,
    ) -> ChatMessage:
        """记录并广播用户消息，同时持久化（含附件与客户端消息标识）"""
        msg = ChatMessage(
            id=uuid.uuid4().hex, role="user", content=content,
            chat_type=chat_type, attachments=attachments or None,
            meta={"client_message_id": client_message_id} if client_message_id else None,
            timestamp=datetime.now(),
        )
        self.chat_history.append(msg)
        await self.broadcast("chat", self._msg_to_dict(msg))
        if self.project_manager:
            metadata = None
            if attachments or client_message_id:
                metadata = {}
                if client_message_id:
                    metadata["client_message_id"] = client_message_id
                if attachments:
                    metadata["__attachments__"] = list(attachments)
            try:
                await self.project_manager.save_conversation(
                    project_id=self.project_id, role="user", content=content,
                    metadata=metadata, conversation_id=msg.id,
                )
            except Exception as e:
                print(f"[运行时] 保存用户消息失败: {e}")
        await self.activity_log.append(
            self.project_id,
            "user_message",
            action="用户消息",
            result="info",
            detail={
                "content": content,
                "chat_type": chat_type,
                "attachments": list(attachments or []),
            },
        )
        return msg

    async def _emit_agent_msg(
        self, agent: RuntimeAgent, content: str, chat_type: str,
        meta: Optional[dict] = None,
        attachments: Optional[list] = None,
    ) -> ChatMessage:
        """记录、广播并持久化某智能体的回复（Leader 的 meta 与附件一并落库）"""
        msg = ChatMessage(
            id=uuid.uuid4().hex, role="assistant", content=content,
            agent_id=agent.id, agent_name=agent.name, avatar=agent.avatar,
            chat_type=chat_type, meta=meta, attachments=attachments or None,
            timestamp=datetime.now(),
        )
        self.chat_history.append(msg)
        await self.broadcast("chat", self._msg_to_dict(msg))
        if self.project_manager:
            metadata = dict(meta) if meta else None
            if attachments:
                metadata = dict(metadata or {})
                metadata["__attachments__"] = list(attachments)
            try:
                await self.project_manager.save_conversation(
                    project_id=self.project_id, role="assistant",
                    content=content, agent_id=agent.id, metadata=metadata,
                    conversation_id=msg.id,
                )
            except Exception as e:
                print(f"[运行时] 保存智能体回复失败: {e}")
        return msg

    async def _emit_system_msg(
        self, content: str, meta: Optional[dict] = None,
        chat_type: str = "group",
    ):
        """记录、广播并持久化系统消息（刷新后仍能看到上限 / 空回复等提示）"""
        msg = ChatMessage(
            id=uuid.uuid4().hex, role="system", content=content,
            chat_type=chat_type, meta=meta, timestamp=datetime.now(),
        )
        self.chat_history.append(msg)
        await self.broadcast("chat", self._msg_to_dict(msg))
        if self.project_manager:
            try:
                await self.project_manager.save_conversation(
                    project_id=self.project_id, role="system", content=content,
                    metadata=dict(meta) if meta else None,
                    conversation_id=msg.id,
                )
            except Exception as e:
                print(f"[运行时] 保存系统消息失败: {e}")

    def _workspace_root(self) -> Optional[Path]:
        if self._local_sandbox_path:
            return Path(self._local_sandbox_path)
        # Docker 沙箱模式：沙箱目录是从宿主 bind mount 进去的，宿主可直接读写
        if self.mode == "sandbox":
            return get_project_sandbox_dir(self.project_id)
        return None

    def _normalize_user_attachments(self, attachments) -> list[dict]:
        if not attachments:
            return []
        workspace = self._workspace_root()
        if workspace is None:
            raise InvalidFilePath("项目工作区不可用")
        return normalize_attachments(workspace, attachments, user_upload_only=True)

    @staticmethod
    def _prompt_with_attachments(content: str, attachments: list[dict]) -> str:
        text = (content or "").strip()
        if not attachments:
            return text
        lines = ["用户上传了以下文件（已放在项目工作区，可直接用 file_list / file_read 查看）："]
        for item in attachments:
            lines.append(f"- {item['name']}（{item['size']} 字节，路径：{item['path']}）")
        block = "\n".join(lines)
        return f"{text}\n\n{block}" if text else block

    async def leader_chat(
        self, content: str, chat_type: str = "group",
        attachments: Optional[list] = None,
        client_message_id: Optional[str] = None,
    ) -> dict:
        """用户消息只交给 Leader；按轮次执行。"""
        normalized = self._normalize_user_attachments(attachments)
        if not (content or "").strip() and not normalized:
            raise ValueError("消息内容不能为空")
        msg = await self._record_user_msg(
            content, chat_type, attachments=normalized,
            client_message_id=client_message_id,
        )
        await self._update_conversation_state(
            content, attachments=normalized, message_id=msg.id,
        )
        self.note_activity()
        leader = self.leader
        if leader is None:
            await self._emit_system_msg("⚠️ 本项目还没有 Leader，无法对话。")
            return {"results": {}}

        prompt = self._prompt_with_attachments(content, normalized)
        row = await self.project_manager.get_project(self.project_id)
        state = (row or {}).get("leader_status")
        if state == "paused":
            self._pending_triggers.append("user_message")
            self._pending_prompt = prompt
            await self._emit_system_msg("项目已暂停，消息已保留；继续项目后会交给 Leader 处理。")
            return {"results": {}}
        if state == "budget_exhausted":
            budget = await self.budget.get()
            await self._emit_system_msg(
                f"今日模型调用预算已到顶：已用 {budget['used']} 次，"
                f"上限 {budget['limit']} 次。提高当日上限后可继续。"
            )
            return {"results": {}}

        metadata = {"message_id": msg.id, "chat_type": chat_type}
        if client_message_id:
            metadata["client_message_id"] = client_message_id
        result = await self.request_round("user_message", prompt, metadata=metadata)
        text = result.get("content") or ""
        return {"results": {leader.id: text}} if text else {"results": {}}

    async def leader_chat_direct(
        self, id_card: str, content: str,
        attachments: Optional[list] = None,
        client_message_id: Optional[str] = None,
    ) -> str:
        """与 Leader 单聊；调用方负责先校验 id_card 是否为本项目 Leader"""
        leader = self.leader
        if leader is None or id_card != leader.id:
            return "只能与项目 Leader 对话"
        normalized = self._normalize_user_attachments(attachments)
        if not (content or "").strip() and not normalized:
            raise ValueError("消息内容不能为空")
        msg = await self._record_user_msg(
            content, "direct", attachments=normalized,
            client_message_id=client_message_id,
        )
        await self._update_conversation_state(
            content, attachments=normalized, message_id=msg.id,
        )
        self.note_activity()
        prompt = self._prompt_with_attachments(content, normalized)
        row = await self.project_manager.get_project(self.project_id)
        state = (row or {}).get("leader_status")
        if state == "paused":
            self._pending_triggers.append("user_message")
            self._pending_prompt = prompt
            await self._emit_system_msg("项目已暂停，消息已保留；继续项目后会交给 Leader 处理。")
            return ""
        if state == "budget_exhausted":
            budget = await self.budget.get()
            await self._emit_system_msg(
                f"今日模型调用预算已到顶：已用 {budget['used']} 次，"
                f"上限 {budget['limit']} 次。提高当日上限后可继续。"
            )
            return ""
        metadata = {"message_id": msg.id, "chat_type": "direct"}
        if client_message_id:
            metadata["client_message_id"] = client_message_id
        result = await self.request_round("user_message", prompt, metadata=metadata)
        return result.get("content") or ""

    # ─── 项目文件上传、下载与 Leader 回传 ─────────────

    async def save_upload(self, filename: str, chunks) -> dict:
        """把上传流写入项目工作区 uploads/，返回附件元数据。"""
        workspace = self._workspace_root()
        if workspace is None:
            raise InvalidFilePath("当前运行模式不支持文件上传")
        workspace.mkdir(parents=True, exist_ok=True)
        display = clean_display_name(filename)
        target = unique_upload_path(workspace, display)
        await write_stream(target, chunks)
        return {"file": attachment_meta(workspace, target, display_name=display)}

    def resolve_download(self, rel: str) -> Path:
        workspace = self._workspace_root()
        if workspace is None:
            raise InvalidFilePath("当前运行模式不支持文件下载")
        path = resolve_within(workspace, rel)
        if not path.is_file():
            raise FileNotFoundError(rel)
        return path

    def open_download(self, rel: str):
        """返回 (异步字节流, 文件名, MIME)，供宿主以流式响应下载。"""
        import mimetypes

        path = self.resolve_download(rel)
        return (
            iter_file(path),
            path.name,
            mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        )

    async def send_file_to_user(
        self, agent: RuntimeAgent, rel_path: str, note: str = "",
    ) -> dict:
        """Leader 把工作区内文件作为聊天附件发给用户。"""
        workspace = self._workspace_root()
        if workspace is None:
            return {"success": False, "error": "当前运行模式不支持发送文件"}
        try:
            path = resolve_within(workspace, rel_path)
        except InvalidFilePath as e:
            return {"success": False, "error": str(e)}
        if not path.is_file():
            return {"success": False, "error": f"文件不存在: {rel_path}"}
        meta = attachment_meta(workspace, path)
        msg = await self._emit_agent_msg(agent, note, "group", attachments=[meta])
        return {"success": True, "message_id": msg.id, "file": meta}

    async def trigger_leader_round(
        self, trigger: str, prompt: str, metadata: Optional[dict] = None,
    ) -> dict:
        """由创建 / 重新开启等事件触发一轮 Leader 推进。"""
        result = await self.request_round(trigger, prompt, metadata=metadata)
        leader = self.leader
        text = result.get("content") or ""
        return {"results": {leader.id: text}} if leader and text else {"results": {}}

    async def active_execution_snapshots(self) -> list[dict]:
        """当前项目排队或运行中的执行进度快照。"""
        if self.execution_engine is None:
            return []
        return await self.execution_engine.active_snapshots()

    async def retry_execution(self, execution_id: str) -> dict:
        """重试一次失败或已取消的用户消息执行。"""
        if self.execution_engine is None:
            return {"error": "当前项目不支持重试", "status_code": 400}
        return await self.execution_engine.retry(execution_id)

    # ─── 轮次调度 ───────────────────────────────────

    async def request_round(
        self, trigger: str, prompt: str, metadata: Optional[dict] = None,
    ) -> dict:
        """请求一次 Leader 执行；容器路径与成员任务共用统一临时执行入口。"""
        self.note_activity()
        if self.execution_engine is not None:
            if not self.leader_id_card:
                return {"queued": False, "content": "", "error": "Leader 不存在"}
            return await self.execution_engine.invoke(
                trigger, prompt, self.leader_id_card, metadata=metadata, wait=True,
            )
        self._pending_triggers.append(trigger)
        self._pending_prompt = prompt
        self._last_activity_at = datetime.now()

        async with self._round_lock:
            if self._round_active:
                return {"queued": True}
            self._round_active = True
        try:
            last: dict = {"queued": False}
            while self._pending_triggers:
                if not await self._can_start_round():
                    break
                triggers = list(dict.fromkeys(self._pending_triggers))
                # 继续项目的轮次必须以 resume 为主 trigger（暂停期间的触发合并进来）
                if "resume" in triggers:
                    triggers.remove("resume")
                    triggers.insert(0, "resume")
                self._pending_triggers.clear()
                prompt_now = self._pending_prompt
                last = await self._run_round(triggers[0], prompt_now, triggers)
                if last.get("stop_queue"):
                    break
            return last
        finally:
            self._round_active = False
            self._last_activity_at = datetime.now()

    async def _can_start_round(self) -> bool:
        row = await self.project_manager.get_project(self.project_id)
        if not row:
            return False
        status = row.get("status")
        state = row.get("leader_status")
        if status not in ("active", "completed"):
            return False
        if state in ("paused", "budget_exhausted", "stopped", "completed"):
            return status == "completed" and "user_message" in self._pending_triggers
        if status == "completed":
            return "user_message" in self._pending_triggers
        return True

    async def _blackboard_entry_count(self) -> int:
        db = getattr(self.project_manager, "db", None)
        if db is None:
            return 0
        row = await db.fetch_one(
            "SELECT COUNT(*) AS n FROM blackboard_entries "
            "WHERE project_id = ? AND status = 'active'",
            (self.project_id,),
        )
        return int(row["n"]) if row else 0

    @staticmethod
    def _llm_disabled() -> bool:
        return llm_disabled()

    async def _run_round(self, trigger: str, prompt: str, triggers: list[str]) -> dict:
        """执行一轮：context_read → 最多 LEADER_ROUND_ACTION_LIMIT 个动作 → 最终汇报。"""
        leader = self.leader
        if leader is None:
            return {"queued": False, "content": ""}

        round_id = uuid.uuid4().hex
        self._round_seq += 1
        task_counts = await self.task_manager.counts()
        member_count = len([c for c in self.agents if c != self.leader_id_card])
        detail = {
            "round_id": round_id,
            "round_seq": self._round_seq,
            "trigger": trigger,
            "triggers": list(triggers),
            "task_counts": task_counts,
            "member_count": member_count,
            "blackboard_count": await self._blackboard_entry_count(),
        }
        await self.activity_log.append(
            self.project_id, "context_read",
            action="读取上下文", result="success",
            agent_id=self.leader_id_card, detail=detail,
        )
        # 保留轮次记录形状，便于既有查询与测试继续工作
        await self.activity_log.append(
            self.project_id, "leader_decision",
            action="Leader 轮次", result="info",
            agent_id=self.leader_id_card,
            detail={"trigger": trigger, "triggers": list(triggers),
                    "round_id": round_id, "action": "leader_round"},
        )

        if self._llm_disabled():
            # 离线开关：不发起真实模型请求、不计预算，直接给可读兜底汇报
            visible, meta = parse_leader_reply(
                f"理解：{prompt}\n下一步：无\n已安排：无\n需要你决定：无"
            )
            if trigger == "heartbeat":
                await self.activity_log.append(
                    self.project_id, "leader_decision",
                    action="内部巡检", result="info",
                    agent_id=self.leader_id_card,
                    detail={"round_id": round_id, "content": visible, "meta": meta},
                )
            else:
                await self._emit_agent_msg(leader, visible, "group", meta=meta)
                leader._conversation_history.append({"role": "user", "content": prompt})
                leader._conversation_history.append({"role": "assistant", "content": visible})
            return {"round_id": round_id, "content": visible, "stop_queue": True}

        messages = await leader.context_builder.build(prompt, leader._conversation_history)
        schemas: list[dict] = list(LEADER_TOOL_SCHEMAS)
        if self.tool_registry is not None:
            try:
                schemas.extend(self.tool_registry.get_schemas_for_agent(leader.id))
            except Exception as e:
                print(f"[运行时] 获取工具清单失败: {e}")

        action_index = 0
        final_text: Optional[str] = None
        completion_text: Optional[str] = None
        limit_hit = False
        budget_hit = False
        hard_stop = False
        empty_retries = 0
        empty_failed = False
        sent_file = False

        leader.status = AgentStatus.THINKING
        await self.broadcast("agent_status", self.get_agents_info())
        try:
            while True:
                if not self.started:
                    hard_stop = True
                    break
                try:
                    response = await leader.llm.chat_with_tools(messages, schemas)
                except BudgetExhaustedError:
                    budget_hit = True
                    break
                except Exception as e:
                    final_text = (
                        f"理解：处理出错：{e}\n下一步：无\n已安排：无\n需要你决定：无"
                    )
                    break

                if not self.started:
                    # 用户在等待模型回复期间停止了项目：不再执行任何后续动作
                    hard_stop = True
                    break

                if not isinstance(response, dict) or not response.get("tool_calls"):
                    candidate = (
                        response if isinstance(response, str)
                        else (response.get("content") or "")
                    )
                    if not (candidate or "").strip():
                        # 模型返回空内容：先补一次明确指令重试；仍为空则按失败收尾，
                        # 不再套用「理解：无…」模板冒充正常汇报。
                        if empty_retries < 1:
                            empty_retries += 1
                            messages.append({
                                "role": "user",
                                "content": (
                                    "请立即给出本轮面向用户的最终汇报，至少包含"
                                    "理解 / 下一步 / 已安排 / 需要你决定 四项；"
                                    "不要返回空内容。"
                                ),
                            })
                            continue
                        empty_failed = True
                        break
                    final_text = candidate
                    if action_index >= LEADER_ROUND_ACTION_LIMIT:
                        limit_hit = True
                        break
                    action_index += 1
                    await self.activity_log.append(
                        self.project_id, "leader_report",
                        action="面向用户汇报", result="success",
                        agent_id=self.leader_id_card,
                        detail={"round_id": round_id, "action_index": action_index,
                                "content": final_text},
                    )
                    break

                history_tool_calls = []
                for tc in response["tool_calls"]:
                    raw_args = tc["function"].get(
                        "_raw_arguments",
                        json.dumps(tc["function"].get("arguments", {}), ensure_ascii=False),
                    )
                    history_tool_calls.append({
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": raw_args,
                        },
                    })
                messages.append({"role": "assistant", "tool_calls": history_tool_calls})

                for tc in response["tool_calls"]:
                    name = tc["function"]["name"]
                    arguments = tc["function"].get("arguments", {})
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except (json.JSONDecodeError, TypeError):
                            arguments = {}

                    if action_index >= LEADER_ROUND_ACTION_LIMIT:
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(
                                {"error": "本轮动作已达上限"}, ensure_ascii=False
                            ),
                        })
                        limit_hit = True
                        continue

                    action_index += 1
                    await self._maybe_resume_completed(name)
                    result, effect = await self._execute_round_action(name, arguments)
                    failed = _tool_result_failed(result)
                    await self.activity_log.append(
                        self.project_id, "tool_call",
                        action=name,
                        result="failed" if failed else "success",
                        agent_id=self.leader_id_card,
                        detail={
                            "round_id": round_id,
                            "action_index": action_index,
                            "tool": name,
                            "arguments": arguments,
                            "output": result[:2000] if isinstance(result, str) else result,
                        },
                    )
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": result,
                    })
                    if name == "send_file" and not failed:
                        sent_file = True

                    if effect == "completed":
                        from backend.core.leader_runtime import render_completion_report
                        completion_text = render_completion_report(arguments)
                        break
                    if await self._round_should_stop():
                        hard_stop = True
                        break
                    if await self.budget.is_at_limit():
                        budget_hit = True
                        break

                if limit_hit:
                    await self.activity_log.append(
                        self.project_id, "round_limit",
                        action="轮次动作上限", result="info",
                        agent_id=self.leader_id_card,
                        detail={
                            "event": "round_limit",
                            "round_id": round_id,
                            "action_limit": LEADER_ROUND_ACTION_LIMIT,
                            "actions": action_index,
                        },
                    )
                    break
                if completion_text is not None or hard_stop or budget_hit:
                    break
        finally:
            leader.status = AgentStatus.IDLE

        content = ""
        internal_trigger = trigger in ("heartbeat", "task_delivered", "task_failed", "recovery")
        if budget_hit:
            await self._handle_budget_exhausted(round_id)
        elif completion_text is not None:
            content = completion_text
            await self._emit_agent_msg(leader, content, "group")
            leader._conversation_history.append({"role": "user", "content": prompt})
            leader._conversation_history.append({"role": "assistant", "content": content})
        elif empty_failed:
            # 重试后仍为空，明确告知用户本轮没有产出，不再展示「理解：无」
            await self.activity_log.append(
                self.project_id, "leader_report",
                action="面向用户汇报", result="failed",
                agent_id=self.leader_id_card,
                detail={
                    "round_id": round_id,
                    "reason": "empty_model_reply",
                    "content": "",
                },
            )
            if not internal_trigger:
                await self._emit_system_msg(
                    "⚠️ 模型本次没有返回内容，本轮已结束；请重试或继续对话。"
                )
        elif final_text is not None:
            visible, meta = parse_leader_reply(final_text)
            content = visible
            if trigger == "heartbeat":
                await self.activity_log.append(
                    self.project_id, "leader_decision",
                    action="内部巡检", result="info",
                    agent_id=self.leader_id_card,
                    detail={"round_id": round_id, "content": visible, "meta": meta},
                )
            elif internal_trigger and sent_file:
                await self.activity_log.append(
                    self.project_id, "leader_decision",
                    action="任务跟进", result="info",
                    agent_id=self.leader_id_card,
                    detail={"round_id": round_id, "content": visible, "meta": meta},
                )
            else:
                await self._emit_agent_msg(leader, visible, "group", meta=meta)
                leader._conversation_history.append({"role": "user", "content": prompt})
                leader._conversation_history.append(
                    {"role": "assistant", "content": visible}
                )
            # 最后一个请求刚好用满当日额度：汇报动作结束后进入 budget_exhausted
            if await self.budget.is_at_limit():
                budget_hit = True
                await self._handle_budget_exhausted(round_id)
        elif limit_hit:
            if trigger == "heartbeat":
                await self.activity_log.append(
                    self.project_id, "round_limit",
                    action="内部巡检轮次动作上限", result="info",
                    agent_id=self.leader_id_card,
                    detail={"round_id": round_id, "trigger": trigger},
                )
            else:
                await self._emit_system_msg("本轮动作已达上限，已停止；下一次触发会开启新的一轮。")

        await self.broadcast("blackboard_update", await self.get_blackboard_view())
        await self.broadcast("agent_status", self.get_agents_info())
        return {
            "round_id": round_id,
            "content": content,
            # 达到动作上限只结束本轮，不丢弃排队中的触发：
            # 成员任务完成 / 失败等事件仍会开启下一轮。
            "stop_queue": (
                budget_hit or hard_stop
                or completion_text is not None or empty_failed
            ),
        }

    async def _maybe_resume_completed(self, tool_name: str):
        """已完成项目里 Leader 决定继续推进时，先恢复 active + working。"""
        row = await self.project_manager.get_project(self.project_id)
        if not row or row.get("status") != "completed":
            return
        if tool_name in ("task_list",):
            return
        await self.project_manager.update_project_status(self.project_id, "active")
        await self.set_leader_status("working")
        self._last_activity_at = datetime.now()
        await self.activity_log.append(
            self.project_id, "leader_decision",
            action="恢复已完成项目", result="success",
            agent_id=self.leader_id_card,
            detail={"action": "resume_completed_project", "trigger_tool": tool_name},
        )

    async def _execute_round_action(self, name: str, arguments: dict) -> tuple[str, Optional[str]]:
        """执行一个 Leader 动作：Leader 专属工具优先，其余落到项目工具注册表。"""
        leader = self.leader
        if leader is None:
            return json.dumps({"error": "Leader 不存在"}, ensure_ascii=False), None
        from backend.core.leader_runtime import LEADER_TOOL_NAMES

        if name in LEADER_TOOL_NAMES:
            return await leader.handle_leader_tool(name, arguments)

        if self.tool_registry is None:
            return json.dumps({"error": f"工具未就绪: {name}"}, ensure_ascii=False), None

        try:
            if hasattr(self.tool_registry, "sandbox"):
                result = await self.tool_registry.execute(name, arguments, agent_id=leader.id)
            else:
                path = self._local_sandbox_path
                if not path:
                    return json.dumps({"error": "本地沙箱路径未设置"}, ensure_ascii=False), None
                result = await self.tool_registry.execute(
                    name, arguments, path, agent_id=leader.id
                )
        except Exception as e:
            result = json.dumps({"error": f"工具执行失败: {e}"}, ensure_ascii=False)
        return result, None

    async def _round_should_stop(self) -> bool:
        row = await self.project_manager.get_project(self.project_id)
        if not row:
            return True
        if row.get("status") not in ("active", "completed"):
            return True
        return row.get("leader_status") in ("paused", "budget_exhausted", "stopped")

    async def _flush_budget_limit(self, round_id: str = "member_call"):
        """成员调用用满当日额度时，在动作结束后统一切到 budget_exhausted。"""
        if self._budget_limit_reached:
            await self._handle_budget_exhausted(round_id)

    async def _handle_budget_exhausted(self, round_id: str):
        """预算到顶：状态切 budget_exhausted，写日志并发用户可见系统消息。"""
        self._budget_limit_reached = False
        if not self.started:
            # 已停止 / 已移除的运行时不再改写状态
            return
        budget = await self.budget.get()
        row = await self.project_manager.get_project(self.project_id)
        if row and row.get("leader_status") == "budget_exhausted":
            return
        await self.set_leader_status("budget_exhausted")
        await self.activity_log.append(
            self.project_id, "budget_event",
            action="预算到顶", result="info",
            agent_id=self.leader_id_card,
            detail={
                "event": "exhausted",
                "round_id": round_id,
                "date": budget["date"],
                "used": budget["used"],
                "limit": budget["limit"],
            },
        )
        await self._emit_system_msg(
            f"今日模型调用次数已到顶：已用 {budget['used']} 次，上限 {budget['limit']} 次。"
            "请提高当日上限后再继续。"
        )

    async def chat_direct(self, id_card: str, content: str) -> str:
        """与项目内指定智能体单聊（流式）"""
        agent = self.agents.get(id_card)
        if not agent:
            return f"错误：本项目中不存在智能体 {id_card}"

        await self._record_user_msg(content, "direct")
        agent.status = AgentStatus.THINKING
        await self.broadcast("agent_status", self.get_agents_info())

        full = ""
        try:
            async for chunk in agent.think_and_respond_stream(content):
                full += chunk
            await self._emit_agent_msg(agent, full, "direct")
        except Exception as e:
            full = f"处理出错：{str(e)}"
            await self._emit_agent_msg(agent, full, "direct")
        finally:
            agent.status = AgentStatus.IDLE

        await self._flush_budget_limit("member_call")
        await self.broadcast("blackboard_update", await self.get_blackboard_view())
        await self.broadcast("agent_status", self.get_agents_info())
        return full

    async def group_chat(self, content: str) -> dict:
        """
        群聊：团队成员按岗位顺序依次响应。

        每个成员看到的黑板是共享的，前一成员的产出会写入黑板供后续成员参考。
        """
        if self.execution_engine is not None:
            return {
                "error": "unsupported_legacy_runtime：成员协作请通过黑板任务",
                "status_code": 410,
            }
        await self._record_user_msg(content, "group")
        if not self.agents:
            await self._emit_system_msg("⚠️ 本项目还没有团队成员，请先组队并启动项目。")
            return {"results": {}}

        await self._emit_system_msg("🚀 团队开始协作...")
        results = {}
        # 按岗位顺序（agents 插入顺序即启动时的岗位顺序）
        for agent in self.agents.values():
            agent.status = AgentStatus.WORKING
            await self.broadcast("agent_status", self.get_agents_info())
            try:
                result = await agent.execute(content)
                results[agent.id] = result
                await self._emit_agent_msg(agent, result, "group")
            except Exception as e:
                err = f"{agent.name} 执行出错：{str(e)}"
                results[agent.id] = err
                await self._emit_agent_msg(agent, err, "group")
            finally:
                agent.status = AgentStatus.IDLE
                await self.broadcast("blackboard_update", await self.get_blackboard_view())
                await self.broadcast("agent_status", self.get_agents_info())
            if self._budget_limit_reached:
                await self._handle_budget_exhausted("member_call")
                break

        await self._emit_system_msg("✅ 团队协作完成，请查看黑板各分区产出。")
        await self.broadcast("blackboard_update", await self.get_blackboard_view())
        return {"results": results}

    async def stop(self):
        """停止项目运行时（停沙箱容器与调度器，保留数据）"""
        # 先落停止标记：在途轮次在下一个断点就会结束，不再执行动作
        self.started = False
        if self._scheduler_task is not None:
            task, self._scheduler_task = self._scheduler_task, None
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.execution_engine is not None:
            await self.execution_engine.stop()
        if self._attempt_tasks:
            pending = list(self._attempt_tasks)
            self._attempt_tasks.clear()
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self.mode == "sandbox" and self.sandbox:
            try:
                await self.sandbox.stop()
            except Exception as e:
                print(f"[运行时] 停止沙箱失败: {e}")
        if self.product is not None:
            await self.product.shutdown()
        if self._host_bridge is not None:
            try:
                await self._host_bridge.aclose()
            except Exception:
                pass
        self.started = False

    # ─── 暂停 / 继续 / 停止 ─────────────────────────

    async def pause(self) -> dict:
        """暂停：不再开始新动作、不再触发心跳；在途请求可自然结束。"""
        row = await self.project_manager.get_project(self.project_id)
        if row and row.get("leader_status") == "paused":
            return {"success": True, "state": "paused"}
        await self.set_leader_status("paused")
        self._last_activity_at = datetime.now()
        await self.activity_log.append(
            self.project_id, "paused",
            action="暂停项目", result="success",
            agent_id=self.leader_id_card, detail={},
        )
        return {"success": True, "state": "paused"}

    async def resume(self) -> dict:
        """继续：状态置 working，排入一轮 trigger=resume 的推进。"""
        await self.set_leader_status("working")
        self._last_activity_at = datetime.now()
        await self.activity_log.append(
            self.project_id, "resumed",
            action="继续项目", result="success",
            agent_id=self.leader_id_card, detail={},
        )
        try:
            asyncio.create_task(self.request_round(
                "resume",
                "项目已从暂停恢复。请检查当前进展，继续推进，并向用户说明下一步计划。",
            ))
        except RuntimeError:
            await self.request_round(
                "resume",
                "项目已从暂停恢复。请检查当前进展，继续推进，并向用户说明下一步计划。",
            )
        return {"success": True, "state": "working"}

