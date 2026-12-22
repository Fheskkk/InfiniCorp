"""项目运行时 - 公司（项目）的运行上下文。

一个已启动的公司拥有：黑板、共享 LLM 资源、黑板程序（统一模型循环与任务调度）、
工作区与工具注册表、产品服务、对话历史。所有提示词片段、任务与模型输出都在黑板上，
不再有 Leader、成员、岗位或智能体档案。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Callable

from backend.core.activity_log import ActivityLog
from backend.core.blackboard import Blackboard
from backend.core.blackboard_program import BlackboardProgram
from backend.core.company_templates import load_company_profile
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
from backend.core.llm_resource import LLMResource
from backend.core.model_budget import ModelBudget
from backend.core.product_service import ProductService
from backend.core.prompt_fragments import PromptStore, ensure_base_prompts
from backend.core.tools import SandboxToolRegistry, create_default_registry
from backend.db.database import get_project_sandbox_dir
from backend.models.schemas import ChatMessage


class ProjectRuntime:
    """单个公司的运行时上下文。"""

    def __init__(
        self,
        project_id: str,
        project_manager,
        broadcast: Optional[Callable] = None,
        execution_mode: str = "auto",
        workspace_path: Optional[Path] = None,
    ):
        self.project_id = project_id
        if execution_mode not in ("auto", "container"):
            raise ValueError(f"不支持的项目执行模式: {execution_mode}")
        self._execution_mode = execution_mode
        self._workspace_path = Path(workspace_path) if workspace_path is not None else None
        self.project_manager = project_manager
        self._broadcast_fn = broadcast
        self.activity_log = ActivityLog(
            project_manager.db if project_manager is not None else None
        )
        self.budget = ModelBudget(project_manager.db, project_id)
        self.heartbeat_seconds = self._read_heartbeat_seconds()
        self._last_activity_at = datetime.now()
        self._budget_limit_reached = False
        self._scheduler_task: Optional[asyncio.Task] = None
        self.blackboard = Blackboard(project_id, project_manager.db)
        self.blackboard.subscribe(self._on_bb_entry)
        self.program: Optional[BlackboardProgram] = None
        self.chat_history: list[ChatMessage] = []
        self.sandbox = None
        self.tool_registry = None
        self.mode = "none"
        self._local_sandbox_path = None
        self.product: Optional[ProductService] = None
        self.prompt_store: Optional[PromptStore] = None
        self.llm_resource: Optional[LLMResource] = None
        self.started = False

    # ─── 广播 ─────────────────────────────────────────────

    async def broadcast(self, msg_type: str, data):
        if self._broadcast_fn:
            await self._broadcast_fn(self.project_id, {"type": msg_type, "data": data})

    async def _ws_tool_broadcast(self, message: dict):
        if self._broadcast_fn:
            await self._broadcast_fn(self.project_id, message)

    async def set_run_state(self, state: str) -> None:
        """更新公司运行状态，并实时广播给前端。"""
        if self.project_manager is not None:
            await self.project_manager.update_run_state(self.project_id, state)
        try:
            await self.broadcast("run_status", {"state": state})
        except Exception:
            pass

    def note_activity(self) -> None:
        """记录最近一次真实活动时间；空闲心跳据此判断是否真正空闲。"""
        self._last_activity_at = datetime.now()

    async def get_company_profile(self) -> Optional[dict]:
        return await load_company_profile(self.blackboard)

    async def company_profile_text(self) -> str:
        from backend.core.company_templates import format_company_profile

        try:
            profile = await self.get_company_profile()
        except Exception:
            return ""
        return format_company_profile(profile)

    async def _has_active_execution(self) -> bool:
        if self.program is not None:
            if self.program.running_count() > 0:
                return True
        row = await self.project_manager.db.fetch_one(
            "SELECT COUNT(*) AS n FROM work_executions "
            "WHERE project_id = ? AND status IN ('queued', 'running')",
            (self.project_id,),
        )
        return bool(row and int(row["n"]) > 0)

    # ─── 启动 ─────────────────────────────────────────────

    async def start(self, service_resume: bool = False) -> dict:
        """启动公司运行时；容器与宿主模式共用同一套黑板程序。"""
        from backend.core.sandbox_runtime import SandboxRuntime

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
            self.tool_registry = create_default_registry()
            self.tool_registry.blackboard = self.blackboard
            self.tool_registry.project_id = self.project_id
            self.tool_registry.project_manager = self.project_manager
            self.tool_registry.set_ws_broadcast(self._ws_tool_broadcast)
            self._local_sandbox_path = sandbox_dir
            self.mode = "container"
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
                )
                self.tool_registry.set_ws_broadcast(self._ws_tool_broadcast)
                self.tool_registry.blackboard = self.blackboard
                self.mode = "sandbox"
                print(f"[运行时] 项目 {self.project_id} 使用 Docker 沙箱")
            else:
                self.tool_registry = create_default_registry()
                self.tool_registry.blackboard = self.blackboard
                self.tool_registry.project_id = self.project_id
                self.tool_registry.project_manager = self.project_manager
                self.tool_registry.set_ws_broadcast(self._ws_tool_broadcast)
                self._local_sandbox_path = sandbox_dir
                self.mode = "local"
                print(f"[运行时] 项目 {self.project_id} 使用本地文件模式: {sandbox_dir}")

        self.tool_registry.resource_env_provider = self.load_resource_env
        self.tool_registry.product_service = self.product
        self.prompt_store = PromptStore(self)
        self.tool_registry.prompt_store = self.prompt_store
        await ensure_base_prompts(self.blackboard)
        self.llm_resource = LLMResource(self)
        self.program = BlackboardProgram(self)
        self.tool_registry.blackboard_tasks = self.program.tasks

        self.started = True
        await self._load_chat_history()
        await self._restore_run_state(service_resume)
        if self.product is not None:
            await self.product.recover()
        await self.program.start()
        self._start_scheduler()
        return {"mode": self.mode}

    async def _load_chat_history(self, limit: int = 1000):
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
                meta=meta,
                attachments=attachments,
                timestamp=timestamp,
            ))
        self.chat_history = history

    # ─── 调度与预算 ─────────────────────────────────────────

    @staticmethod
    def _read_heartbeat_seconds() -> float:
        return 600.0

    async def load_resource_env(self) -> dict[str, str]:
        db = getattr(self.project_manager, "db", None)
        if db is None:
            return {}
        from backend.core.project_resources import resource_env

        try:
            return await resource_env(db, self.project_id)
        except Exception as exc:
            print(f"[运行时] 读取项目资源失败: {exc}")
            return {}

    async def _mark_budget_limit(self):
        self._budget_limit_reached = True

    async def _restore_run_state(self, service_resume: bool):
        db = getattr(self.project_manager, "db", None)
        if db is None:
            return
        row = await db.fetch_one(
            "SELECT status, run_state FROM projects WHERE id = ?",
            (self.project_id,),
        )
        if not row:
            return
        status = row.get("status")
        run_state = row.get("run_state") or "working"
        if status == "completed":
            desired = "completed"
        elif status == "archived":
            desired = "stopped"
        elif status == "active" and run_state in (
            "working", "waiting_user", "paused", "budget_exhausted",
        ):
            desired = run_state
        else:
            desired = "working"
        if desired != run_state:
            await self.set_run_state(desired)
        if service_resume:
            await self.activity_log.append(
                self.project_id, "service_resumed",
                action="服务重启恢复", result="success", actor="system",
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
        """调度器一次心跳检查：先处理跨日预算，再看是否该触发内部巡检。"""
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
            and row.get("run_state") == "working"
            and self._heartbeat_due(now)
        ):
            if await self._has_active_execution():
                self.note_activity()
                return {"heartbeat": False}
            await self.activity_log.append(
                self.project_id, "heartbeat",
                action="空闲心跳", result="success", actor="program",
                detail={"interval_seconds": self.heartbeat_seconds},
            )
            self._last_activity_at = now
            await self.request_trigger("heartbeat", "")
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
            and row.get("run_state") == "budget_exhausted"
        ):
            await self.set_run_state("working")
            self._last_activity_at = now or datetime.now()
        await self.activity_log.append(
            self.project_id, "budget_event",
            action="跨日预算重置", result="info", actor="system",
            detail={
                "event": "reset",
                "previous_date": rolled["previous"]["date"],
                "date": rolled["budget"]["date"],
                "used": rolled["budget"]["used"],
                "limit": rolled["budget"]["limit"],
            },
        )
        return True

    # ─── 黑板与产品 ─────────────────────────────────────────

    async def get_blackboard_view(self) -> dict:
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
                source="system",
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
        entry = event.get("entry")
        if entry is None:
            await self.broadcast("bb_entry", None)
            return
        if entry.get("visibility", "project") not in ("project", "delivery"):
            return
        await self.broadcast("bb_entry", entry)

    # ─── 会话消息 ───────────────────────────────────────────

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
                "SELECT e.execution_id, re.payload FROM work_executions e "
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
            "chat_type": msg.chat_type,
            "meta": msg.meta,
            "attachments": msg.attachments or [],
            "timestamp": msg.timestamp.isoformat(),
        }

    async def _update_conversation_state(
        self, content: str, attachments: Optional[list] = None,
        message_id: Optional[str] = None,
    ) -> None:
        rows = await self.blackboard.read(block="facts", key="project:conversation")
        previous = {}
        if rows:
            detail = await self.blackboard.read_detail(rows[0]["id"])
            try:
                previous = json.loads((detail or {}).get("detail") or "{}")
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
            self.project_id, "user_message", action="用户消息",
            result="info", actor="user",
            detail={
                "content": content,
                "chat_type": chat_type,
                "attachments": list(attachments or []),
            },
        )
        return msg

    async def emit_company_message(
        self, content: str, meta: Optional[dict] = None,
        attachments: Optional[list] = None,
    ) -> ChatMessage:
        """记录、广播并持久化公司面向用户的回复。"""
        msg = ChatMessage(
            id=uuid.uuid4().hex, role="assistant", content=content,
            chat_type="group", meta=meta, attachments=attachments or None,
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
                    content=content, metadata=metadata,
                    conversation_id=msg.id,
                )
            except Exception as e:
                print(f"[运行时] 保存公司回复失败: {e}")
        return msg

    async def emit_system_message(
        self, content: str, meta: Optional[dict] = None,
        chat_type: str = "group",
    ):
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

    # ─── 项目文件上传、下载与文件交付 ──────────────────────

    def _workspace_root(self) -> Optional[Path]:
        if self._local_sandbox_path:
            return Path(self._local_sandbox_path)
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

    async def save_upload(self, filename: str, chunks) -> dict:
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
        import mimetypes

        path = self.resolve_download(rel)
        return (
            iter_file(path),
            path.name,
            mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        )

    async def send_file_to_user(self, rel_path: str, note: str = "") -> dict:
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
        msg = await self.emit_company_message(note, attachments=[meta])
        return {"success": True, "message_id": msg.id, "file": meta}

    # ─── 用户消息与触发 ─────────────────────────────────────

    async def handle_user_message(
        self, content: str, chat_type: str = "group",
        attachments: Optional[list] = None,
        client_message_id: Optional[str] = None,
    ) -> dict:
        """用户消息进入公司：记录消息与工作请求，再交给黑板程序协调处理。"""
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
        if self.program is None:
            await self.emit_system_message("项目运行时尚未启动，无法处理消息。")
            return {"content": ""}
        prompt = self._prompt_with_attachments(content, normalized)
        metadata = {"message_id": msg.id, "chat_type": chat_type}
        if client_message_id:
            metadata["client_message_id"] = client_message_id
        row = await self.project_manager.get_project(self.project_id)
        state = (row or {}).get("run_state")
        if state == "paused":
            # 暂停期间消息持久化为排队执行，继续项目后由程序自动处理
            await self.program.invoke(
                "user_message", prompt, metadata=metadata, wait=False,
            )
            await self.emit_system_message("项目已暂停，消息已保存；继续项目后会处理。")
            return {"content": ""}
        if state == "budget_exhausted":
            budget = await self.budget.get()
            await self.emit_system_message(
                f"今日模型调用次数已到顶：已用 {budget['used']} 次，"
                f"上限 {budget['limit']} 次。提高当日上限后可继续。"
            )
            return {"content": ""}
        result = await self.program.invoke(
            "user_message", prompt, metadata=metadata, wait=True,
        )
        return {"content": result.get("content") or ""}

    async def trigger_program(
        self, trigger: str, prompt: str = "", metadata: Optional[dict] = None,
    ) -> dict:
        """由创建 / 重新开启 / 恢复等事件触发一次协调步骤。"""
        return await self.request_trigger(trigger, prompt, metadata=metadata)

    async def request_trigger(
        self, trigger: str, prompt: str = "", metadata: Optional[dict] = None,
    ) -> dict:
        self.note_activity()
        if self.program is None:
            return {"queued": False, "content": "", "error": "项目运行时未启动"}
        return await self.program.invoke(
            trigger, prompt, metadata=metadata, wait=True,
        )

    async def active_execution_snapshots(self) -> list[dict]:
        if self.program is None:
            return []
        return await self.program.active_snapshots()

    async def retry_execution(self, execution_id: str) -> dict:
        if self.program is None:
            return {"error": "当前项目不支持重试", "status_code": 400}
        return await self.program.retry(execution_id)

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

    async def _handle_budget_exhausted(self, round_id: str):
        self._budget_limit_reached = False
        if not self.started:
            return
        budget = await self.budget.get()
        row = await self.project_manager.get_project(self.project_id)
        if row and row.get("run_state") == "budget_exhausted":
            return
        await self.set_run_state("budget_exhausted")
        await self.activity_log.append(
            self.project_id, "budget_event",
            action="预算到顶", result="info", actor="program",
            detail={
                "event": "exhausted",
                "round_id": round_id,
                "date": budget["date"],
                "used": budget["used"],
                "limit": budget["limit"],
            },
        )
        await self.emit_system_message(
            f"今日模型调用次数已到顶：已用 {budget['used']} 次，上限 {budget['limit']} 次。"
            "请提高当日上限后再继续。"
        )

    # ─── 停止 / 暂停 / 继续 ─────────────────────────────────

    async def stop(self):
        self.started = False
        if self._scheduler_task is not None:
            task, self._scheduler_task = self._scheduler_task, None
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.program is not None:
            await self.program.stop()
        if self.mode == "sandbox" and self.sandbox:
            try:
                await self.sandbox.stop()
            except Exception as e:
                print(f"[运行时] 停止沙箱失败: {e}")
        if self.product is not None:
            await self.product.shutdown()
        self.started = False

    async def pause(self) -> dict:
        row = await self.project_manager.get_project(self.project_id)
        if row and row.get("run_state") == "paused":
            return {"success": True, "state": "paused"}
        await self.set_run_state("paused")
        self._last_activity_at = datetime.now()
        await self.activity_log.append(
            self.project_id, "paused", action="暂停项目",
            result="success", actor="program", detail={},
        )
        return {"success": True, "state": "paused"}

    async def resume(self) -> dict:
        await self.set_run_state("working")
        self._last_activity_at = datetime.now()
        await self.activity_log.append(
            self.project_id, "resumed", action="继续项目",
            result="success", actor="program", detail={},
        )
        pending = await self.project_manager.db.fetch_one(
            "SELECT COUNT(*) AS n FROM work_executions "
            "WHERE project_id = ? AND status = 'queued' AND trigger_type = 'user_message'",
            (self.project_id,),
        )
        if pending and int(pending["n"]) > 0 and self.program is not None:
            await self.program._pump()
            return {"success": True, "state": "working"}
        try:
            asyncio.create_task(self.request_trigger("resume", ""))
        except RuntimeError:
            await self.request_trigger("resume", "")
        return {"success": True, "state": "working"}