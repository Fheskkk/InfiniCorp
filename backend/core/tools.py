"""工具系统 - 定义智能体可调用的工具，支持 OpenAI function calling

支持两种模式：
1. 本地模式：直接操作宿主机文件系统（用于开发测试）
2. 沙箱模式：通过 SandboxRuntime 操作 Docker 容器内文件系统（用于生产）
"""

import re
import json
import asyncio
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Optional
from dataclasses import dataclass, field
from datetime import datetime

from backend.core.runtime_config import safe_child_env


_active_resource_env: ContextVar[dict] = ContextVar(
    "infinicorp_active_resource_env", default={}
)


def _is_within(target: Path, root: Path) -> bool:
    """路径是否落在 root 之内（不靠字符串前缀，避免 /a/b 命中 /a/bc）。"""
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


_ABS_PATH_RE = re.compile(r"(?<![\w.-])(/[^\s\"'`;|&<>]*)")
# `..` 只有作为独立路径段才判越界；连续点（如 sed 正则里的 `....`）不算
_SHELL_ESCAPE_RE = re.compile(r"(?<![.\w])\.\.(?![.\w])")
_SHELL_ESCAPE_HINTS = ("~", "$HOME", "${HOME}", "$PWD", "${PWD}")
# 容器内的标准设备与临时目录是安全的（容器隔离）；本地模式也没有强隔离，
# 放行这些路径是为了避免 `2>/dev/null`、`cd /tmp` 这类正常开发命令被误判。
_SAFE_ABS_FILES = (
    "/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr",
    "/dev/zero", "/dev/random", "/dev/urandom",
)
_SAFE_ABS_DIRS = ("/dev/fd", "/tmp", "/var/tmp")
# 含 shell / 正则元字符的 token 不是文件路径（如 sed 的 `s/=.*/=***/`）
_PATH_META_CHARS = set("*?[]{}()=\\")


def _local_shell_violation(command: str, sandbox_path: Path) -> Optional[str]:
    """检查命令是否越出项目沙箱。

 挡住最直接的越界写法：`..`、家目录、以及对沙箱外绝对路径的读写；
 标准设备与临时目录放行；URL 里的斜杠不算文件路径（联网仍然允许）。
 真正的隔离仍然依赖 Docker 沙箱。
 """
    if _SHELL_ESCAPE_RE.search(command):
        return "命令包含越界路径"
    if any(hint in command for hint in _SHELL_ESCAPE_HINTS):
        return "命令包含越界路径"
    # 先摘掉 URL（http://… / https://…），否则会把域名后的斜杠当成本地绝对路径
    scanned = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "", command)
    root = sandbox_path.resolve()
    for token in _ABS_PATH_RE.findall(scanned):
        if _PATH_META_CHARS & set(token):
            continue
        if token in _SAFE_ABS_FILES:
            continue
        if any(token == d or token.startswith(d + "/") for d in _SAFE_ABS_DIRS):
            continue
        candidate = Path(token).resolve()
        if not _is_within(candidate, root):
            return f"命令访问了沙箱外的路径: {token}"
    return None


# ─── 成长工具（技能/记忆自记录）────────────────────────────
# 智能体在项目工作中可调用这两个工具，把新技能/新记忆写入 (project_id, 身份证号)
# 作用域——不污染人才库基线（原版冻结）。复制出沙箱时这些成长会被固化到新智能体。

_GROWTH_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "learn_skill",
            "description": "记录你在本项目中习得的一项新技能/最佳实践，供以后复用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "技能名称"},
                    "description": {"type": "string", "description": "技能简介"},
                    "content": {"type": "string", "description": "技能的具体内容/步骤/要点"},
                    "category": {
                        "type": "string",
                        "description": "分类：coding/testing/design/architecture/documentation/other",
                    },
                },
                "required": ["name", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": "记录一条值得长期记住的项目经验/教训/事实。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "记忆内容"},
                    "category": {
                        "type": "string",
                        "description": "分类：lesson/pattern/fact/user_preference/other",
                    },
                    "importance": {"type": "number", "description": "重要性 0~1，默认 0.5"},
                },
                "required": ["content"],
            },
        },
    },
]

GROWTH_TOOL_NAMES = {"learn_skill", "remember"}

_PRODUCT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "product_service",
        "description": (
            "管理本项目的浏览器产品：configure 配置工作区启动命令与健康检查路径，"
            "start 启动，restart 部署新版本，stop 停止，status 查询。"
            "只有健康检查返回 200 才算 running。产品上线后由平台在项目工作区展示访问入口；"
            "给用户的回复不要输出容器端口、内部服务地址或内部排查细节。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["configure", "start", "restart", "stop", "status"],
                },
                "start_command": {
                    "type": "string",
                    "description": "configure 时使用的工作区启动命令；服务会监听环境变量 PORT。",
                },
                "health_path": {
                    "type": "string",
                    "description": "健康检查路径，默认 /。",
                },
            },
            "required": ["action"],
        },
    },
}
PRODUCT_TOOL_NAMES = {"product_service"}

_TASK_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "task_publish",
        "description": "为当前项目的一个岗位发布任务；任务归属岗位，由系统安排该岗位当前任职者执行。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "description": {"type": "string"},
                "position_id": {"type": "string", "description": "负责岗位的项目内 ID"},
                "task_type": {"type": "string", "description": "任务类型，默认 general"},
            },
            "required": ["title", "position_id"],
        },
    },
}
TASK_TOOL_NAMES = {"task_publish"}

_PROMPT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "prompt_update",
        "description": "保存自己的个人提示词新版本，下一次执行生效；必须说明修改原因。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "reason": {"type": "string"},
                "base_version": {"type": "integer", "description": "基于哪个版本修改；默认当前版本"},
            },
            "required": ["content", "reason"],
        },
    },
}
PROMPT_TOOL_NAMES = {"prompt_update"}


# ─── 黑板工具（bb_write / bb_read）─────────────────────────
# 黑板是团队协作的通信地基：append-only 条目流，六个 block 分工明确。
# 铁律：黑板只放"索引/摘要/结论"，绝不放文件正文——文件本体写进沙箱，黑板 artifacts
# 分区只登记路径。更新旧结论时用 supersedes 指向旧条目 id（旧条目会被标记为历史版本）。

_BB_BLOCK_DESC = (
    "写入哪个分区，六选一："
    "tasks(任务：待办/分工/计划)、"
    "facts(结论：已确定的事实/方案/决策)、"
    "artifacts(产物：仅登记沙箱文件路径索引与一句话说明，切勿粘贴代码或文件正文)、"
    "failures(失败：踩过的坑/失败尝试/不可行方案)、"
    "claims(认领：谁正在做什么，避免撞车)、"
    "delivery(交付：最终可交付成果的登记)。"
)

_BB_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "bb_write",
            "description": (
                "向团队黑板写入一条新条目（只进不出，历史永不删除）。"
                "黑板用于沉淀任务、结论、产物索引、失败教训、认领与交付，供全体成员共享。"
                "注意：artifacts 分区只写文件路径索引（如 'src/app.py：登录接口实现'），"
                "不要把代码或文件正文写进黑板——正文请用文件工具写进沙箱。"
                "更新某条旧结论时，用 supersedes 传入旧条目的 id，旧条目会被标记为历史版本。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "block": {
                        "type": "string",
                        "enum": ["tasks", "facts", "artifacts", "failures", "claims", "delivery"],
                        "description": _BB_BLOCK_DESC,
                    },
                    "key": {"type": "string", "description": "条目主题键，如 'HEALTH-方案'，便于检索与更新"},
                    "summary": {"type": "string", "description": "一句话摘要（组装团队上下文时只会带这句，务必精炼达意）"},
                    "detail": {"type": "string", "description": "全文细节（可选，按需由他人展开阅读）"},
                    "supersedes": {"type": "integer", "description": "可选。若本条是对某旧条目的更新，填旧条目 id"},
                    "visibility": {
                        "type": "string", "enum": ["project", "delivery", "agent_private"],
                        "description": "可选可见范围，默认 project；platform 仅系统内部可写",
                    },
                },
                "required": ["block", "key", "summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bb_read",
            "description": (
                "读取团队黑板。默认只返回条目的摘要列表（不含全文）；"
                "传入 entry_id 时返回该条目的全文 detail。"
                "可用 block / key 过滤。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "block": {
                        "type": "string",
                        "enum": ["tasks", "facts", "artifacts", "failures", "claims", "delivery"],
                        "description": "可选。只读某个分区的条目。",
                    },
                    "key": {"type": "string", "description": "可选。按主题键过滤。"},
                    "entry_id": {"type": "integer", "description": "可选。给定则返回该条目的全文 detail。"},
                },
                "required": [],
            },
        },
    },
]

BB_TOOL_NAMES = {"bb_write", "bb_read"}


async def run_bb_tool(blackboard, agent_id: str, tool_name: str, arguments: dict) -> str:
    """执行黑板工具：写入/读取黑板条目（source 记为调用者身份证号）"""
    if blackboard is None:
        return json.dumps({"error": "黑板未就绪"}, ensure_ascii=False)

    try:
        if tool_name == "bb_write":
            block = arguments.get("block", "")
            key = arguments.get("key", "")
            summary = arguments.get("summary", "")
            if not block or not key or not summary:
                return json.dumps({"error": "bb_write 需要 block/key/summary"}, ensure_ascii=False)
            supersedes = arguments.get("supersedes")
            if supersedes is not None:
                try:
                    supersedes = int(supersedes)
                except (ValueError, TypeError):
                    supersedes = None
            try:
                result = await blackboard.write(
                    block=block,
                    key=key,
                    summary=summary,
                    detail=arguments.get("detail", "") or "",
                    source=agent_id or "",
                    supersedes=supersedes,
                    visibility=arguments.get("visibility", "project"),
                    owner_agent_id=(
                        agent_id if arguments.get("visibility") == "agent_private" else None
                    ),
                )
            except ValueError as e:
                return json.dumps({"error": str(e)}, ensure_ascii=False)
            return json.dumps({"success": True, "entry_id": result["entry_id"]}, ensure_ascii=False)

        elif tool_name == "bb_read":
            entry_id = arguments.get("entry_id")
            if entry_id is not None:
                try:
                    entry_id = int(entry_id)
                except (ValueError, TypeError):
                    return json.dumps({"error": "entry_id 必须是整数"}, ensure_ascii=False)
                detail = await blackboard.read_detail(
                    entry_id, viewer_role="agent", viewer_agent_id=agent_id,
                )
                if not detail:
                    return json.dumps({"error": f"条目不存在: {entry_id}"}, ensure_ascii=False)
                return json.dumps(detail, ensure_ascii=False)
            entries = await blackboard.read(
                block=arguments.get("block"),
                key=arguments.get("key"),
                viewer_role="agent", viewer_agent_id=agent_id,
            )
            return json.dumps({"entries": entries}, ensure_ascii=False)

        return json.dumps({"error": f"未知黑板工具: {tool_name}"}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"黑板操作失败: {str(e)}"}, ensure_ascii=False)


async def record_growth(
    knowledge_store, project_id: str, agent_id: str, tool_name: str, arguments: dict,
    skill_store=None,
) -> str:
    """执行成长工具：把技能/记忆写入项目作用域（agent_id=身份证号）"""
    from backend.models.knowledge import Skill, Memory, SkillCategory, MemoryCategory

    if not knowledge_store or not project_id or not agent_id:
        return json.dumps({"error": "成长记录未就绪（缺少知识库/项目/身份）"}, ensure_ascii=False)

    try:
        if tool_name == "learn_skill":
            if skill_store is not None:
                result = await skill_store.update(
                    agent_id=agent_id,
                    name=arguments.get("name", "未命名技能"),
                    description=arguments.get("description", ""),
                    content=arguments.get("content", ""),
                    category=arguments.get("category", "other"),
                    source_execution_id=arguments.get("_execution_id", "unknown"),
                    base_version=arguments.get("base_version"),
                )
                return json.dumps(result, ensure_ascii=False)
            try:
                category = SkillCategory(arguments.get("category", "other"))
            except ValueError:
                category = SkillCategory.OTHER
            skill = Skill(
                id=str(uuid.uuid4()),
                agent_id=agent_id,
                name=arguments.get("name", "未命名技能"),
                description=arguments.get("description", ""),
                content=arguments.get("content", ""),
                category=category,
                confidence=0.5,
                source_projects=[project_id],
            )
            await knowledge_store.save_skill(skill, project_id=project_id)
            return json.dumps({"success": True, "learned": skill.name}, ensure_ascii=False)

        elif tool_name == "remember":
            try:
                category = MemoryCategory(arguments.get("category", "other"))
            except ValueError:
                category = MemoryCategory.OTHER
            memory = Memory(
                id=str(uuid.uuid4()),
                agent_id=agent_id,
                category=category,
                content=arguments.get("content", ""),
                importance=float(arguments.get("importance", 0.5)),
                source=project_id,
            )
            await knowledge_store.save_memory(memory, project_id=project_id)
            return json.dumps({"success": True, "remembered": True}, ensure_ascii=False)

        return json.dumps({"error": f"未知成长工具: {tool_name}"}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"成长记录失败: {str(e)}"}, ensure_ascii=False)


@dataclass
class Tool:
    """工具定义"""
    name: str
    description: str
    parameters: dict  # JSON Schema
    handler: Callable  # async (sandbox_path: Path, **kwargs) -> str
    allowed_agents: list[str] = field(default_factory=list)  # 空列表表示所有智能体可用

    def to_openai_schema(self) -> dict:
        """转换为 OpenAI function calling 格式"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            }
        }


class ToolRegistry:
    """工具注册表"""

    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self.knowledge_store = None      # 由 ProjectRuntime 注入，用于成长工具
        self.blackboard = None           # 由 ProjectRuntime 注入，用于黑板工具
        self.project_id = None
        self.project_manager = None
        self.product_service = None
        self.blackboard_tasks = None
        self.prompt_store = None
        self.skill_store = None
        self.resource_env_provider = None  # async () -> dict，项目资源环境变量
        self.agent_id = "system"
        self._ws_broadcast = None

    def register(self, tool: Tool):
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def get_schemas_for_agent(self, agent_id: str) -> list[dict]:
        """获取指定智能体可用的工具 schema 列表（含成长工具）"""
        schemas = []
        for tool in self._tools.values():
            if not tool.allowed_agents or agent_id in tool.allowed_agents:
                schemas.append(tool.to_openai_schema())
        if self.blackboard is not None:
            schemas.extend(_BB_TOOL_SCHEMAS)
        if self.knowledge_store is not None:
            schemas.extend(_GROWTH_TOOL_SCHEMAS + _KNOWLEDGE_TOOL_SCHEMAS)
        if self.product_service is not None:
            schemas.append(_PRODUCT_TOOL_SCHEMA)
        if self.blackboard_tasks is not None:
            schemas.append(_TASK_TOOL_SCHEMA)
        if self.prompt_store is not None:
            schemas.append(_PROMPT_TOOL_SCHEMA)
        return schemas

    def get_tool_names_for_agent(self, agent_id: str) -> list[str]:
        """获取指定智能体可用的工具名列表"""
        names = []
        for tool in self._tools.values():
            if not tool.allowed_agents or agent_id in tool.allowed_agents:
                names.append(tool.name)
        return names

    def set_ws_broadcast(self, callback):
        """设置项目内工具事件发布器；未设置时不产生 WebSocket 帧。"""
        self._ws_broadcast = callback

    async def execute(self, tool_name: str, arguments: dict, sandbox_path: Path, agent_id: str = None) -> str:
        """执行工具调用"""
        # 黑板工具特殊处理（写黑板条目，不走文件系统）
        if tool_name in BB_TOOL_NAMES:
            return await run_bb_tool(
                self.blackboard, agent_id or self.agent_id, tool_name, arguments,
            )
        # 成长 / 知识工具特殊处理（读写知识库，不走文件系统）
        if tool_name in GROWTH_TOOL_NAMES | KNOWLEDGE_TOOL_NAMES:
            return await run_knowledge_store_tool(
                self.knowledge_store, self.project_id,
                agent_id or self.agent_id, tool_name, arguments,
                skill_store=self.skill_store,
            )
        if tool_name in PRODUCT_TOOL_NAMES:
            if self.product_service is None:
                return json.dumps({"error": "产品服务未就绪"}, ensure_ascii=False)
            result = await self.product_service.action(
                arguments.get("action", ""), arguments,
            )
            return json.dumps(result, ensure_ascii=False)
        if tool_name in TASK_TOOL_NAMES:
            if self.blackboard_tasks is None:
                return json.dumps({"error": "黑板任务服务未就绪"}, ensure_ascii=False)
            result = await self.blackboard_tasks.publish(
                title=arguments.get("title", ""),
                description=arguments.get("description", "") or "",
                position_id=arguments.get("position_id") or "",
                task_type=arguments.get("task_type", "general"),
                source=agent_id or self.agent_id,
            )
            return json.dumps(result, ensure_ascii=False)
        if tool_name in PROMPT_TOOL_NAMES:
            if self.prompt_store is None:
                return json.dumps({"error": "提示词版本服务未就绪"}, ensure_ascii=False)
            result = await self.prompt_store.update(
                agent_id=agent_id or self.agent_id,
                content=arguments.get("content", ""),
                reason=arguments.get("reason", ""),
                source_execution_id=arguments.get("_execution_id", "unknown"),
                base_version=arguments.get("base_version"),
            )
            return json.dumps(result, ensure_ascii=False)

        tool = self._tools.get(tool_name)
        if not tool:
            return json.dumps({"error": f"未知工具: {tool_name}"}, ensure_ascii=False)

        started_at = datetime.now()
        if self._ws_broadcast:
            await self._ws_broadcast({
                "type": "tool_call_start",
                "data": {
                    "tool": tool_name,
                    "arguments": arguments,
                    "agent_id": agent_id or self.agent_id,
                },
            })
        success = True
        env_token = None
        try:
            if tool_name == "shell_exec" and self.resource_env_provider is not None:
                try:
                    resource_env = await self.resource_env_provider()
                except Exception as exc:
                    print(f"[工具] 读取项目资源失败: {exc}")
                    resource_env = {}
                env_token = _active_resource_env.set(dict(resource_env or {}))
            result = await tool.handler(sandbox_path, **arguments)
            return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        except Exception as e:
            success = False
            result = json.dumps({"error": f"工具执行失败: {str(e)}"}, ensure_ascii=False)
            return result
        finally:
            if env_token is not None:
                _active_resource_env.reset(env_token)
            duration_ms = int((datetime.now() - started_at).total_seconds() * 1000)
            if self._ws_broadcast:
                await self._ws_broadcast({
                    "type": "tool_call_done",
                    "data": {
                        "tool": tool_name,
                        "success": success,
                        "duration_ms": duration_ms,
                        "agent_id": agent_id or self.agent_id,
                    },
                })
            if self.project_manager is not None and self.project_id:
                output = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                await self.project_manager.save_tool_call(
                    project_id=self.project_id,
                    agent_id=agent_id or self.agent_id,
                    tool_name=tool_name,
                    input_data=arguments,
                    output=output,
                    success=success,
                    duration_ms=duration_ms,
                )


class SandboxToolRegistry:
    """沙箱工具注册表 - 通过 SandboxRuntime 执行工具调用"""

    def __init__(self, sandbox, project_manager=None, project_id: str = None, agent_id: str = "system", open_access: bool = True):
        """
        初始化沙箱工具注册表

        Args:
            sandbox: SandboxRuntime 实例
            project_manager: ProjectManager 实例（用于记录工具调用）
            project_id: 项目 ID
            agent_id: 当前智能体 ID
            open_access: True 时项目内所有智能体都可用全部工具（团队由用户精选，
                隔离边界是项目本身，agent_id 为身份证号）
        """
        self.sandbox = sandbox
        self.project_manager = project_manager
        self.product_service = None
        self.blackboard_tasks = None
        self.prompt_store = None
        self.skill_store = None
        self.project_id = project_id
        self.agent_id = agent_id
        self.knowledge_store = None      # 由 ProjectRuntime 注入，用于成长工具
        self.blackboard = None           # 由 ProjectRuntime 注入，用于黑板工具
        self.resource_env_provider = None  # async () -> dict，项目资源环境变量
        self._tools: dict[str, Tool] = {}
        self._ws_broadcast = None
        self._register_default_tools()
        if open_access:
            # 放开所有工具的 agent 白名单
            for tool in self._tools.values():
                tool.allowed_agents = []

    def set_ws_broadcast(self, callback):
        """设置 WebSocket 广播回调"""
        self._ws_broadcast = callback

    def _register_default_tools(self):
        """注册默认工具"""
        self.register(Tool(
            name="file_read",
            description="读取沙箱内的文件内容。返回文件的完整文本内容。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径（相对于 /workspace）"
                    }
                },
                "required": ["path"]
            },
            handler=self._file_read,
            allowed_agents=["developer", "tester", "reviewer", "architect", "designer"],
        ))

        self.register(Tool(
            name="file_write",
            description="将内容写入沙箱内的文件。如果文件不存在会自动创建，包括父目录。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径（相对于 /workspace）"
                    },
                    "content": {
                        "type": "string",
                        "description": "要写入的文件内容"
                    }
                },
                "required": ["path", "content"]
            },
            handler=self._file_write,
            allowed_agents=["developer", "designer"],
        ))

        self.register(Tool(
            name="file_list",
            description="列出沙箱内指定目录下的所有文件和子目录。默认列出根目录。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "目录路径（相对于 /workspace），默认为 '.'"
                    }
                },
                "required": ["path"]
            },
            handler=self._file_list,
            allowed_agents=[],
        ))

        self.register(Tool(
            name="file_delete",
            description="删除沙箱内的文件或目录。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "要删除的文件或目录路径（相对于 /workspace）"
                    }
                },
                "required": ["path"]
            },
            handler=self._file_delete,
            allowed_agents=["developer"],
        ))

        self.register(Tool(
            name="shell_exec",
            description="在沙箱内执行 shell 命令。有超时限制（默认30秒，最大120秒）。返回 exit_code、stdout、stderr。",
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "要执行的 shell 命令"
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "超时秒数（默认30，最大120）"
                    }
                },
                "required": ["command"]
            },
            handler=self._shell_exec,
            allowed_agents=["developer", "tester"],
        ))

    def register(self, tool: Tool):
        """注册工具"""
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        """获取工具"""
        return self._tools.get(name)

    def get_schemas_for_agent(self, agent_id: str) -> list[dict]:
        """获取指定智能体可用的工具 schema 列表（含黑板工具与成长工具）"""
        schemas = []
        for tool in self._tools.values():
            if not tool.allowed_agents or agent_id in tool.allowed_agents:
                schemas.append(tool.to_openai_schema())
        # 有黑板时附带黑板工具
        if self.blackboard is not None:
            schemas.extend(_BB_TOOL_SCHEMAS)
        # 有知识库时附带成长 + 知识工具
        if self.knowledge_store is not None:
            schemas.extend(_GROWTH_TOOL_SCHEMAS + _KNOWLEDGE_TOOL_SCHEMAS)
        if self.product_service is not None:
            schemas.append(_PRODUCT_TOOL_SCHEMA)
        if self.blackboard_tasks is not None:
            schemas.append(_TASK_TOOL_SCHEMA)
        if self.prompt_store is not None:
            schemas.append(_PROMPT_TOOL_SCHEMA)
        return schemas

    async def execute(self, tool_name: str, arguments: dict, agent_id: str = None) -> str:
        """执行工具调用并记录"""
        # 黑板工具特殊处理（写黑板条目，不走沙箱）
        if tool_name in BB_TOOL_NAMES:
            return await run_bb_tool(
                self.blackboard, agent_id or self.agent_id, tool_name, arguments,
            )
        # 成长 / 知识工具特殊处理（读写知识库，不走沙箱）
        if tool_name in GROWTH_TOOL_NAMES | KNOWLEDGE_TOOL_NAMES:
            return await run_knowledge_store_tool(
                self.knowledge_store, self.project_id,
                agent_id or self.agent_id, tool_name, arguments,
                skill_store=self.skill_store,
            )
        if tool_name in PRODUCT_TOOL_NAMES:
            if self.product_service is None:
                return json.dumps({"error": "产品服务未就绪"}, ensure_ascii=False)
            result = await self.product_service.action(
                arguments.get("action", ""), arguments,
            )
            return json.dumps(result, ensure_ascii=False)
        if tool_name in TASK_TOOL_NAMES:
            if self.blackboard_tasks is None:
                return json.dumps({"error": "黑板任务服务未就绪"}, ensure_ascii=False)
            result = await self.blackboard_tasks.publish(
                title=arguments.get("title", ""),
                description=arguments.get("description", "") or "",
                position_id=arguments.get("position_id") or "",
                task_type=arguments.get("task_type", "general"),
                source=agent_id or self.agent_id,
            )
            return json.dumps(result, ensure_ascii=False)
        if tool_name in PROMPT_TOOL_NAMES:
            if self.prompt_store is None:
                return json.dumps({"error": "提示词版本服务未就绪"}, ensure_ascii=False)
            result = await self.prompt_store.update(
                agent_id=agent_id or self.agent_id,
                content=arguments.get("content", ""),
                reason=arguments.get("reason", ""),
                source_execution_id=arguments.get("_execution_id", "unknown"),
                base_version=arguments.get("base_version"),
            )
            return json.dumps(result, ensure_ascii=False)

        tool = self._tools.get(tool_name)
        if not tool:
            return json.dumps({"error": f"未知工具: {tool_name}"}, ensure_ascii=False)

        # 广播工具调用开始
        if self._ws_broadcast:
            try:
                await self._ws_broadcast({
                    "type": "tool_call_start",
                    "data": {
                        "tool": tool_name,
                        "arguments": arguments,
                        "agent_id": agent_id or self.agent_id,
                    }
                })
            except Exception:
                pass

        start_time = datetime.now()
        env_token = None
        try:
            if tool_name == "shell_exec" and self.resource_env_provider is not None:
                try:
                    resource_env = await self.resource_env_provider()
                except Exception as exc:
                    print(f"[工具] 读取项目资源失败: {exc}")
                    resource_env = {}
                env_token = _active_resource_env.set(dict(resource_env or {}))
            result = await tool.handler(self.sandbox.sandbox_dir, **arguments)
            success = True
        except Exception as e:
            result = json.dumps({"error": f"工具执行失败: {str(e)}"}, ensure_ascii=False)
            success = False
        finally:
            if env_token is not None:
                _active_resource_env.reset(env_token)

        # 计算耗时
        duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

        # 广播工具调用完成
        if self._ws_broadcast:
            try:
                await self._ws_broadcast({
                    "type": "tool_call_done",
                    "data": {
                        "tool": tool_name,
                        "success": success,
                        "duration_ms": duration_ms,
                        "agent_id": agent_id or self.agent_id,
                    }
                })
            except Exception:
                pass

        # 记录工具调用
        if self.project_manager and self.project_id:
            try:
                await self.project_manager.save_tool_call(
                    project_id=self.project_id,
                    agent_id=agent_id or self.agent_id,
                    tool_name=tool_name,
                    input_data=arguments,
                    output=result if isinstance(result, str) else json.dumps(result),
                    success=success,
                    duration_ms=duration_ms,
                )
            except Exception as e:
                print(f"[工具] 记录工具调用失败: {e}")

        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)

    # ─── 沙箱工具处理器 ─────────────────────────────────

    async def _file_read(self, sandbox_path: Path, path: str = ".", **kwargs) -> str:
        """读取沙箱内文件"""
        if not path:
            path = "."
        result = await self.sandbox.read_file(path)
        if result["success"]:
            return result["content"]
        return json.dumps({"error": result["error"]}, ensure_ascii=False)

    async def _file_write(self, sandbox_path: Path, path: str = "", content: str = "", **kwargs) -> str:
        """写入沙箱内文件"""
        if not path:
            return json.dumps({"error": "缺少 path 参数"}, ensure_ascii=False)
        if not content:
            content = ""
        result = await self.sandbox.write_file(path, content)
        if result["success"]:
            return json.dumps({"success": True, "path": path, "size": len(content)}, ensure_ascii=False)
        return json.dumps({"error": result["error"]}, ensure_ascii=False)

    async def _file_list(self, sandbox_path: Path, path: str = ".", **kwargs) -> str:
        """列出沙箱内目录"""
        if not path:
            path = "."
        result = await self.sandbox.list_directory(path)
        if result["success"]:
            return json.dumps(result["entries"], ensure_ascii=False)
        return json.dumps({"error": result["error"]}, ensure_ascii=False)

    async def _file_delete(self, sandbox_path: Path, path: str = "", **kwargs) -> str:
        """删除沙箱内文件"""
        if not path:
            return json.dumps({"error": "缺少 path 参数"}, ensure_ascii=False)
        result = await self.sandbox.exec_command(f"rm -rf {path}")
        if result["success"]:
            return json.dumps({"success": True, "deleted": path}, ensure_ascii=False)
        return json.dumps({"error": result["stderr"]}, ensure_ascii=False)

    async def _shell_exec(self, sandbox_path: Path, command: str = "", timeout: int = 30, **kwargs) -> str:
        """在沙箱内执行 shell 命令"""
        if not command:
            return json.dumps({"error": "缺少 command 参数"}, ensure_ascii=False)
        if not timeout:
            timeout = 30
        extra_env = _active_resource_env.get()
        if extra_env:
            result = await self.sandbox.exec_command(command, timeout, env=extra_env)
        else:
            result = await self.sandbox.exec_command(command, timeout)
        return json.dumps(result, ensure_ascii=False)


# ─── 内置工具处理器 ─────────────────────────────────────

async def _file_read(sandbox_path: Path, path: str, **kwargs) -> str:
    """读取沙箱内文件"""
    target = (sandbox_path / path).resolve()
    sandbox_resolved = sandbox_path.resolve()
    if not _is_within(target, sandbox_resolved):
        return json.dumps({"error": "安全限制：无法读取沙箱外的文件"}, ensure_ascii=False)
    if not target.exists():
        return json.dumps({"error": f"文件不存在: {path}"}, ensure_ascii=False)
    if not target.is_file():
        return json.dumps({"error": f"不是文件: {path}"}, ensure_ascii=False)

    # 限制读取大小（最大 1MB）
    if target.stat().st_size > 1024 * 1024:
        return json.dumps({"error": "文件过大（>1MB），请指定读取范围"}, ensure_ascii=False)

    try:
        content = target.read_text(encoding="utf-8")
        return content
    except UnicodeDecodeError:
        return json.dumps({"error": "文件不是文本格式（UTF-8 解码失败）"}, ensure_ascii=False)


async def _file_write(sandbox_path: Path, path: str, content: str, **kwargs) -> str:
    """写入沙箱内文件"""
    target = (sandbox_path / path).resolve()
    sandbox_resolved = sandbox_path.resolve()
    if not _is_within(target, sandbox_resolved):
        return json.dumps({"error": "安全限制：无法写入沙箱外的文件"}, ensure_ascii=False)

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return json.dumps({"success": True, "path": path, "size": len(content)}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"写入失败: {str(e)}"}, ensure_ascii=False)


async def _file_list(sandbox_path: Path, path: str = ".", **kwargs) -> str:
    """列出沙箱内文件"""
    target = (sandbox_path / path).resolve()
    sandbox_resolved = sandbox_path.resolve()
    if not _is_within(target, sandbox_resolved):
        return json.dumps({"error": "安全限制：无法访问沙箱外的目录"}, ensure_ascii=False)
    if not target.exists():
        return json.dumps({"error": f"目录不存在: {path}"}, ensure_ascii=False)
    if not target.is_dir():
        return json.dumps({"error": f"不是目录: {path}"}, ensure_ascii=False)

    entries = []
    for item in sorted(target.iterdir()):
        rel = item.relative_to(sandbox_path)
        entry = {
            "name": item.name,
            "type": "dir" if item.is_dir() else "file",
            "path": str(rel),
        }
        if item.is_file():
            entry["size"] = item.stat().st_size
        entries.append(entry)
    return json.dumps(entries, ensure_ascii=False)


async def _file_delete(sandbox_path: Path, path: str, **kwargs) -> str:
    """删除沙箱内文件"""
    target = (sandbox_path / path).resolve()
    sandbox_resolved = sandbox_path.resolve()
    if not _is_within(target, sandbox_resolved):
        return json.dumps({"error": "安全限制：无法删除沙箱外的文件"}, ensure_ascii=False)
    if not target.exists():
        return json.dumps({"error": f"文件不存在: {path}"}, ensure_ascii=False)

    try:
        if target.is_dir():
            import shutil
            shutil.rmtree(target)
        else:
            target.unlink()
        return json.dumps({"success": True, "deleted": path}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"删除失败: {str(e)}"}, ensure_ascii=False)


# 危险命令黑名单
_DANGEROUS_PATTERNS = [
    "rm -rf /", "rm -rf /*", "mkfs", "dd if=", "> /dev/",
    "chmod -R 777 /", "shutdown", "reboot", "halt",
    ":(){ :|:& };:",  # fork bomb
]

async def _shell_exec(sandbox_path: Path, command: str, timeout: int = 30, **kwargs) -> str:
    """在沙箱内执行 shell 命令"""
    # 安全检查：先命中危险命令黑名单（保持既有错误文案）
    cmd_lower = command.lower().strip()
    for pattern in _DANGEROUS_PATTERNS:
        if pattern in cmd_lower:
            return json.dumps({"error": "安全限制：禁止执行危险命令", "command": command}, ensure_ascii=False)

    # 本地模式：再挡越出项目沙箱的路径
    violation = _local_shell_violation(command, sandbox_path)
    if violation:
        return json.dumps(
            {"error": f"安全限制：{violation}", "command": command},
            ensure_ascii=False,
        )

    # 限制超时范围
    timeout = min(max(timeout, 1), 120)  # 1秒到120秒

    try:
        env = safe_child_env(_active_resource_env.get())
        env["SANDBOX_PATH"] = str(sandbox_path)
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(sandbox_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)

        result = {
            "exit_code": proc.returncode,
            "stdout": stdout.decode("utf-8", errors="replace")[:50000],  # 限制输出大小
            "stderr": stderr.decode("utf-8", errors="replace")[:10000],
        }
        return json.dumps(result, ensure_ascii=False)
    except asyncio.TimeoutError:
        return json.dumps({"error": f"命令超时（{timeout}秒）", "command": command}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"执行失败: {str(e)}", "command": command}, ensure_ascii=False)


# ─── 全局工具注册表 ─────────────────────────────────────

def create_default_registry(open_access: bool = False) -> ToolRegistry:
    """
    创建默认工具注册表（本地模式）

    Args:
        open_access: True 时放开所有工具的 agent 白名单（项目运行时本地模式用）
    """
    registry = ToolRegistry()

    registry.register(Tool(
        name="file_read",
        description="读取沙箱内的文件内容。返回文件的完整文本内容。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径（相对于沙箱根目录）"
                }
            },
            "required": ["path"]
        },
        handler=_file_read,
        allowed_agents=["developer", "tester", "reviewer", "architect", "designer"],
    ))

    registry.register(Tool(
        name="file_write",
        description="将内容写入沙箱内的文件。如果文件不存在会自动创建，包括父目录。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径（相对于沙箱根目录）"
                },
                "content": {
                    "type": "string",
                    "description": "要写入的文件内容"
                }
            },
            "required": ["path", "content"]
        },
        handler=_file_write,
        allowed_agents=["developer", "designer"],
    ))

    registry.register(Tool(
        name="file_list",
        description="列出沙箱内指定目录下的所有文件和子目录。默认列出根目录。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "目录路径（相对于沙箱根目录），默认为 '.'"
                }
            },
            "required": ["path"]
        },
        handler=_file_list,
        allowed_agents=[],  # 所有智能体可用
    ))

    registry.register(Tool(
        name="file_delete",
        description="删除沙箱内的文件或目录。",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "要删除的文件或目录路径（相对于沙箱根目录）"
                }
            },
            "required": ["path"]
        },
        handler=_file_delete,
        allowed_agents=["developer"],
    ))

    registry.register(Tool(
        name="shell_exec",
        description="在沙箱目录内执行 shell 命令。有超时限制（默认30秒，最大120秒）。返回 exit_code、stdout、stderr。",
        parameters={
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "要执行的 shell 命令"
                },
                "timeout": {
                    "type": "integer",
                    "description": "超时秒数（默认30，最大120）"
                }
            },
            "required": ["command"]
        },
        handler=_shell_exec,
        allowed_agents=["developer", "tester"],
    ))

    if open_access:
        # 放开所有工具的 agent 白名单
        for tool in registry._tools.values():
            tool.allowed_agents = []

    return registry


# ─── 知识读取类工具 ─────────────────────────────────────

_KNOWLEDGE_CONTENT_LIMIT = 2000   # 命中技能正文的返回上限

_KNOWLEDGE_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "knowledge_search",
            "description": (
                "检索我自己的技能与记忆。【知识菜单】只列出名称序前 30 条技能，"
                "这里能查到菜单之外的技能、以及全部记忆。按词面匹配（空格分词、子串命中），"
                "不是语义检索：查不到就说明没有命中的条目，不会退回'最常用的前几条'。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索词。技能匹配 名称/简介/正文，记忆只匹配 内容。留空则返回最常用的前 top_k 条。"
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["skills", "memories", "both"],
                        "description": "查哪一类：skills / memories / both（默认 both）。"
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "每一类返回的条数，默认 5，最大 10。"
                    },
                },
                "required": [],
            },
        },
    },
]

KNOWLEDGE_TOOL_NAMES = {"knowledge_search"}


async def run_knowledge_tool(
    knowledge_store, project_id: str, agent_id: str, tool_name: str, arguments: dict
) -> str:
    """执行知识读取工具：按词面检索技能/记忆（作用域 = 基线 + 本项目成长）"""
    if knowledge_store is None:
        return json.dumps({"error": "知识库未就绪"}, ensure_ascii=False)
    if tool_name not in KNOWLEDGE_TOOL_NAMES:
        return json.dumps({"error": f"未知知识工具: {tool_name}"}, ensure_ascii=False)

    query = arguments.get("query", "")
    if not isinstance(query, str):
        return json.dumps({"error": "query 必须是字符串"}, ensure_ascii=False)
    kind = arguments.get("kind") or "both"
    if kind not in ("skills", "memories", "both"):
        return json.dumps(
            {"error": f"kind 只能是 skills/memories/both: {kind}"}, ensure_ascii=False
        )
    raw_top_k = arguments.get("top_k", 5)
    if raw_top_k is None:
        raw_top_k = 5
    try:
        top_k = max(1, min(int(raw_top_k), 10))
    except (TypeError, ValueError):
        return json.dumps({"error": f"top_k 必须是整数: {raw_top_k!r}"}, ensure_ascii=False)

    payload: dict = {"query": query, "kind": kind, "top_k": top_k}
    try:
        if kind in ("skills", "both"):
            skills = await knowledge_store.get_relevant_skills(
                agent_id, query, top_k=top_k, project_id=project_id
            )
            payload["skills"] = [
                {
                    "name": s.name,
                    "description": s.description,
                    "content": s.content[:_KNOWLEDGE_CONTENT_LIMIT],
                    "confidence": s.confidence,
                    "usage_count": s.usage_count,
                }
                for s in skills
            ]
        if kind in ("memories", "both"):
            memories = await knowledge_store.get_relevant_memories(
                agent_id, query, top_k=top_k, project_id=project_id
            )
            payload["memories"] = [
                {
                    "content": m.content,
                    "importance": m.importance,
                    "category": m.category.value,
                }
                for m in memories
            ]
        return json.dumps(payload, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"知识检索失败: {str(e)}"}, ensure_ascii=False)


async def run_knowledge_store_tool(
    knowledge_store, project_id: str, agent_id: str, tool_name: str, arguments: dict,
    skill_store=None,
) -> str:
    """知识库两族的唯一入口：读族走 run_knowledge_tool，成长族走版本化记录。"""
    if tool_name in KNOWLEDGE_TOOL_NAMES:
        return await run_knowledge_tool(
            knowledge_store, project_id, agent_id, tool_name, arguments
        )
    return await record_growth(
        knowledge_store, project_id, agent_id, tool_name, arguments,
        skill_store=skill_store,
    )
