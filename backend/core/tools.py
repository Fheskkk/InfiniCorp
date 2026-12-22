"""工具系统 - 项目内可调用的工具，支持 OpenAI function calling

工具不再绑定智能体身份：黑板程序按执行类型（协调 / 任务）决定授权集合，
再经受控能力申请按需加载 schema。支持两种文件执行环境：
1. 本地模式：直接操作项目工作区目录（宿主模式与容器内项目工作区）
2. 沙箱模式：通过 SandboxRuntime 操作 Docker 容器内文件系统
"""

import re
import json
import asyncio
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Optional
from dataclasses import dataclass
from datetime import datetime

from backend.core.blackboard import BLOCK_IDS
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
_SHELL_ESCAPE_RE = re.compile(r"(?<![.\w])\.\.(?![.\w])")
_SHELL_ESCAPE_HINTS = ("~", "$HOME", "${HOME}", "$PWD", "${PWD}")
_SAFE_ABS_FILES = (
    "/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr",
    "/dev/zero", "/dev/random", "/dev/urandom",
)
_SAFE_ABS_DIRS = ("/dev/fd", "/tmp", "/var/tmp")
_PATH_META_CHARS = set("*?[]{}()=\\")


def _local_shell_violation(command: str, sandbox_path: Path) -> Optional[str]:
    """检查命令是否越出项目工作区。"""
    if _SHELL_ESCAPE_RE.search(command):
        return "命令包含越界路径"
    if any(hint in command for hint in _SHELL_ESCAPE_HINTS):
        return "命令包含越界路径"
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

TASK_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "task_publish",
        "description": (
            "发布一项由黑板程序调度执行的任务。任务说明写清输入文件路径、交付物、"
            "验收要求和证据；prompt_key 可指定黑板上已有的提示词片段键（如 "
            "prompt:role:transcribe），不指定时使用通用任务规则。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "任务标题"},
                "description": {"type": "string", "description": "任务说明、输入输出路径与验收要求"},
                "prompt_key": {"type": "string", "description": "可选，指定一个提示词片段键"},
                "prompt_keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选，指定多个提示词片段键",
                },
                "task_type": {"type": "string", "description": "任务类型，默认 general"},
            },
            "required": ["title"],
        },
    },
}
TASK_TOOL_NAMES = {"task_publish"}

PROMPT_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "prompt_update",
        "description": (
            "更新黑板上一条提示词片段的内容，保存为新版本（旧版本保留为历史），"
            "下一次模型调用生效；必须说明修改原因。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "要更新的提示词片段键，必须是已有键"},
                "content": {"type": "string", "description": "新的提示词正文"},
                "reason": {"type": "string", "description": "修改原因"},
            },
            "required": ["key", "content", "reason"],
        },
    },
}
PROMPT_TOOL_NAMES = {"prompt_update"}


BB_WRITE_BLOCKS = ("tasks", "facts", "artifacts", "failures", "claims", "delivery")
_BB_BLOCK_DESC = (
    "写入哪个分区，可选："
    "tasks(任务：待办/计划)、"
    "facts(结论：已确定的事实/方案/决策)、"
    "artifacts(产物：仅登记工作区文件路径索引与一句话说明，切勿粘贴代码或文件正文)、"
    "failures(失败：踩过的坑/失败尝试/不可行方案)、"
    "claims(认领：任务占用记录，一般由程序写入)、"
    "delivery(交付：最终可交付成果的登记)。"
)

_BB_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "bb_write",
            "description": (
                "向公司黑板写入一条新条目（只进不出，历史永不删除）。"
                "黑板用于沉淀任务、结论、产物索引、失败教训、认领与交付，供后续模型步骤共享。"
                "注意：artifacts 分区只写文件路径索引（如 'src/app.py：登录接口实现'），"
                "不要把代码或文件正文写进黑板——正文请用文件工具写进工作区。"
                "更新某条旧结论时，用 supersedes 传入旧条目的 id，旧条目会被标记为历史版本。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "block": {
                        "type": "string",
                        "enum": list(BB_WRITE_BLOCKS),
                        "description": _BB_BLOCK_DESC,
                    },
                    "key": {"type": "string", "description": "条目主题键，如 'HEALTH-方案'，便于检索与更新"},
                    "summary": {"type": "string", "description": "一句话摘要（组装上下文时只带这句，务必精炼达意）"},
                    "detail": {"type": "string", "description": "全文细节（可选，按需展开阅读）"},
                    "supersedes": {"type": "integer", "description": "可选。若本条是对某旧条目的更新，填旧条目 id"},
                    "visibility": {
                        "type": "string", "enum": ["project", "delivery"],
                        "description": "可选可见范围，默认 project；platform 仅系统/程序可写",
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
                "读取公司黑板。默认只返回条目的摘要列表（不含全文）；"
                "传入 entry_id 时返回该条目的全文 detail。可用 block / key 过滤。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "block": {
                        "type": "string",
                        "enum": list(BLOCK_IDS),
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


async def run_bb_tool(blackboard, source: str, tool_name: str, arguments: dict) -> str:
    """执行黑板工具：写入/读取黑板条目。"""
    if blackboard is None:
        return json.dumps({"error": "黑板未就绪"}, ensure_ascii=False)

    try:
        if tool_name == "bb_write":
            block = arguments.get("block", "")
            key = arguments.get("key", "")
            summary = arguments.get("summary", "")
            if not block or not key or not summary:
                return json.dumps({"error": "bb_write 需要 block/key/summary"}, ensure_ascii=False)
            if block not in BB_WRITE_BLOCKS:
                return json.dumps(
                    {"error": f"bb_write 不支持分区：{block}；可选：{list(BB_WRITE_BLOCKS)}"},
                    ensure_ascii=False,
                )
            supersedes = arguments.get("supersedes")
            if supersedes is not None:
                try:
                    supersedes = int(supersedes)
                except (ValueError, TypeError):
                    supersedes = None
            visibility = arguments.get("visibility", "project")
            if visibility not in ("project", "delivery"):
                return json.dumps({"error": "bb_write 只能写 project 或 delivery 可见范围"}, ensure_ascii=False)
            try:
                result = await blackboard.write(
                    block=block,
                    key=key,
                    summary=summary,
                    detail=arguments.get("detail", "") or "",
                    source=source or "model",
                    supersedes=supersedes,
                    visibility=visibility,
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
                detail = await blackboard.read_detail(entry_id, viewer_role="model")
                if not detail:
                    return json.dumps({"error": f"条目不存在: {entry_id}"}, ensure_ascii=False)
                return json.dumps(detail, ensure_ascii=False)
            block = arguments.get("block")
            if block is not None and block not in BLOCK_IDS:
                return json.dumps({"error": f"未知分区：{block}"}, ensure_ascii=False)
            entries = await blackboard.read(
                block=block,
                key=arguments.get("key"),
                viewer_role="model",
            )
            return json.dumps({"entries": entries}, ensure_ascii=False)

        return json.dumps({"error": f"未知黑板工具: {tool_name}"}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"黑板操作失败: {str(e)}"}, ensure_ascii=False)


@dataclass
class Tool:
    """工具定义"""
    name: str
    description: str
    parameters: dict
    handler: Callable

    def to_openai_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """程序侧工具注册表（本地工作区 / 容器内项目工作区）。"""

    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self.blackboard = None
        self.project_id = None
        self.project_manager = None
        self.product_service = None
        self.blackboard_tasks = None
        self.prompt_store = None
        self.resource_env_provider = None
        self._ws_broadcast = None

    def register(self, tool: Tool):
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def get_schemas(self) -> list[dict]:
        """项目步骤可申请的全部工具 schema（具体授权由工具代理按步骤类型收窄）。"""
        schemas = [tool.to_openai_schema() for tool in self._tools.values()]
        if self.blackboard is not None:
            schemas.extend(_BB_TOOL_SCHEMAS)
        if self.product_service is not None:
            schemas.append(_PRODUCT_TOOL_SCHEMA)
        if self.blackboard_tasks is not None:
            schemas.append(TASK_TOOL_SCHEMA)
        if self.prompt_store is not None:
            schemas.append(PROMPT_TOOL_SCHEMA)
        return schemas

    def get_tool_names(self) -> list[str]:
        return [tool.name for tool in self._tools.values()]

    def set_ws_broadcast(self, callback):
        self._ws_broadcast = callback

    async def execute(
        self, tool_name: str, arguments: dict, sandbox_path: Optional[Path],
        *, source: str = "model", execution_id: Optional[str] = None,
    ) -> str:
        if tool_name in BB_TOOL_NAMES:
            return await run_bb_tool(self.blackboard, source, tool_name, arguments)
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
                prompt_key=arguments.get("prompt_key") or "",
                prompt_keys=arguments.get("prompt_keys") or [],
                task_type=arguments.get("task_type") or "general",
                source=source or "model",
            )
            return json.dumps(result, ensure_ascii=False)
        if tool_name in PROMPT_TOOL_NAMES:
            if self.prompt_store is None:
                return json.dumps({"error": "提示词服务未就绪"}, ensure_ascii=False)
            result = await self.prompt_store.update(
                key=arguments.get("key", ""),
                content=arguments.get("content", ""),
                reason=arguments.get("reason", ""),
                source_execution_id=execution_id or "",
                source=source or "model",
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
                    "execution_id": execution_id,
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
            if sandbox_path is None:
                result = json.dumps({"error": "沙箱路径未设置"}, ensure_ascii=False)
            else:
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
                        "execution_id": execution_id,
                    },
                })
            if self.project_manager is not None and self.project_id:
                output = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
                try:
                    await self.project_manager.save_tool_call(
                        project_id=self.project_id,
                        execution_id=execution_id or "program",
                        tool_name=tool_name,
                        input_data=arguments,
                        output=output,
                        success=success,
                        duration_ms=duration_ms,
                    )
                except Exception as exc:
                    print(f"[工具] 记录工具调用失败: {exc}")


class SandboxToolRegistry:
    """沙箱工具注册表 - 通过 SandboxRuntime 执行工具调用。"""

    def __init__(
        self, sandbox, project_manager=None, project_id: str = None,
        open_access: bool = True,
    ):
        self.sandbox = sandbox
        self.project_manager = project_manager
        self.product_service = None
        self.blackboard_tasks = None
        self.prompt_store = None
        self.project_id = project_id
        self.blackboard = None
        self.resource_env_provider = None
        self._tools: dict[str, Tool] = {}
        self._ws_broadcast = None
        self._register_default_tools()

    def set_ws_broadcast(self, callback):
        self._ws_broadcast = callback

    def _register_default_tools(self):
        self.register(Tool(
            name="file_read",
            description="读取沙箱内的文件内容。返回文件的完整文本内容。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径（相对于 /workspace）"},
                },
                "required": ["path"],
            },
            handler=self._file_read,
        ))
        self.register(Tool(
            name="file_write",
            description="将内容写入沙箱内的文件。如果文件不存在会自动创建，包括父目录。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径（相对于 /workspace）"},
                    "content": {"type": "string", "description": "要写入的文件内容"},
                },
                "required": ["path", "content"],
            },
            handler=self._file_write,
        ))
        self.register(Tool(
            name="file_list",
            description="列出沙箱内指定目录下的所有文件和子目录。默认列出根目录。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径（相对于 /workspace），默认为 '.'"},
                },
                "required": ["path"],
            },
            handler=self._file_list,
        ))
        self.register(Tool(
            name="file_delete",
            description="删除沙箱内的文件或目录。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "要删除的文件或目录路径（相对于 /workspace）"},
                },
                "required": ["path"],
            },
            handler=self._file_delete,
        ))
        self.register(Tool(
            name="shell_exec",
            description="在沙箱内执行 shell 命令。有超时限制（默认30秒，最大120秒）。返回 exit_code、stdout、stderr。",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 shell 命令"},
                    "timeout": {"type": "integer", "description": "超时秒数（默认30，最大120）"},
                },
                "required": ["command"],
            },
            handler=self._shell_exec,
        ))

    def register(self, tool: Tool):
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def get_schemas(self) -> list[dict]:
        schemas = [tool.to_openai_schema() for tool in self._tools.values()]
        if self.blackboard is not None:
            schemas.extend(_BB_TOOL_SCHEMAS)
        if self.product_service is not None:
            schemas.append(_PRODUCT_TOOL_SCHEMA)
        if self.blackboard_tasks is not None:
            schemas.append(TASK_TOOL_SCHEMA)
        if self.prompt_store is not None:
            schemas.append(PROMPT_TOOL_SCHEMA)
        return schemas

    def get_tool_names(self) -> list[str]:
        return [tool.name for tool in self._tools.values()]

    async def execute(
        self, tool_name: str, arguments: dict, *,
        source: str = "model", execution_id: Optional[str] = None,
    ) -> str:
        if tool_name in BB_TOOL_NAMES:
            return await run_bb_tool(self.blackboard, source, tool_name, arguments)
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
                prompt_key=arguments.get("prompt_key") or "",
                prompt_keys=arguments.get("prompt_keys") or [],
                task_type=arguments.get("task_type") or "general",
                source=source or "model",
            )
            return json.dumps(result, ensure_ascii=False)
        if tool_name in PROMPT_TOOL_NAMES:
            if self.prompt_store is None:
                return json.dumps({"error": "提示词服务未就绪"}, ensure_ascii=False)
            result = await self.prompt_store.update(
                key=arguments.get("key", ""),
                content=arguments.get("content", ""),
                reason=arguments.get("reason", ""),
                source_execution_id=execution_id or "",
                source=source or "model",
            )
            return json.dumps(result, ensure_ascii=False)

        tool = self._tools.get(tool_name)
        if not tool:
            return json.dumps({"error": f"未知工具: {tool_name}"}, ensure_ascii=False)

        if self._ws_broadcast:
            try:
                await self._ws_broadcast({
                    "type": "tool_call_start",
                    "data": {
                        "tool": tool_name,
                        "arguments": arguments,
                        "execution_id": execution_id,
                    },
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

        duration_ms = int((datetime.now() - start_time).total_seconds() * 1000)

        if self._ws_broadcast:
            try:
                await self._ws_broadcast({
                    "type": "tool_call_done",
                    "data": {
                        "tool": tool_name,
                        "success": success,
                        "duration_ms": duration_ms,
                        "execution_id": execution_id,
                    },
                })
            except Exception:
                pass

        if self.project_manager and self.project_id:
            try:
                await self.project_manager.save_tool_call(
                    project_id=self.project_id,
                    execution_id=execution_id or "program",
                    tool_name=tool_name,
                    input_data=arguments,
                    output=result if isinstance(result, str) else json.dumps(result),
                    success=success,
                    duration_ms=duration_ms,
                )
            except Exception as e:
                print(f"[工具] 记录工具调用失败: {e}")

        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)

    async def _file_read(self, sandbox_path: Path, path: str = ".", **kwargs) -> str:
        if not path:
            path = "."
        result = await self.sandbox.read_file(path)
        if result["success"]:
            return result["content"]
        return json.dumps({"error": result["error"]}, ensure_ascii=False)

    async def _file_write(self, sandbox_path: Path, path: str = "", content: str = "", **kwargs) -> str:
        if not path:
            return json.dumps({"error": "缺少 path 参数"}, ensure_ascii=False)
        if not content:
            content = ""
        result = await self.sandbox.write_file(path, content)
        if result["success"]:
            return json.dumps({"success": True, "path": path, "size": len(content)}, ensure_ascii=False)
        return json.dumps({"error": result["error"]}, ensure_ascii=False)

    async def _file_list(self, sandbox_path: Path, path: str = ".", **kwargs) -> str:
        if not path:
            path = "."
        result = await self.sandbox.list_directory(path)
        if result["success"]:
            return json.dumps(result["entries"], ensure_ascii=False)
        return json.dumps({"error": result["error"]}, ensure_ascii=False)

    async def _file_delete(self, sandbox_path: Path, path: str = "", **kwargs) -> str:
        if not path:
            return json.dumps({"error": "缺少 path 参数"}, ensure_ascii=False)
        result = await self.sandbox.exec_command(f"rm -rf {path}")
        if result["success"]:
            return json.dumps({"success": True, "deleted": path}, ensure_ascii=False)
        return json.dumps({"error": result["stderr"]}, ensure_ascii=False)

    async def _shell_exec(self, sandbox_path: Path, command: str = "", timeout: int = 30, **kwargs) -> str:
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


async def _file_read(sandbox_path: Path, path: str, **kwargs) -> str:
    target = (sandbox_path / path).resolve()
    sandbox_resolved = sandbox_path.resolve()
    if not _is_within(target, sandbox_resolved):
        return json.dumps({"error": "安全限制：无法读取沙箱外的文件"}, ensure_ascii=False)
    if not target.exists():
        return json.dumps({"error": f"文件不存在: {path}"}, ensure_ascii=False)
    if not target.is_file():
        return json.dumps({"error": f"不是文件: {path}"}, ensure_ascii=False)
    if target.stat().st_size > 1024 * 1024:
        return json.dumps({"error": "文件过大（>1MB），请指定读取范围"}, ensure_ascii=False)
    try:
        return target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return json.dumps({"error": "文件不是文本格式（UTF-8 解码失败）"}, ensure_ascii=False)


async def _file_write(sandbox_path: Path, path: str, content: str, **kwargs) -> str:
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


_DANGEROUS_PATTERNS = [
    "rm -rf /", "rm -rf /*", "mkfs", "dd if=", "> /dev/",
    "chmod -R 777 /", "shutdown", "reboot", "halt",
    ":(){ :|:& };:",
]


async def _shell_exec(sandbox_path: Path, command: str, timeout: int = 30, **kwargs) -> str:
    cmd_lower = command.lower().strip()
    for pattern in _DANGEROUS_PATTERNS:
        if pattern in cmd_lower:
            return json.dumps({"error": "安全限制：禁止执行危险命令", "command": command}, ensure_ascii=False)

    violation = _local_shell_violation(command, sandbox_path)
    if violation:
        return json.dumps(
            {"error": f"安全限制：{violation}", "command": command},
            ensure_ascii=False,
        )

    timeout = min(max(timeout, 1), 120)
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
            "stdout": stdout.decode("utf-8", errors="replace")[:50000],
            "stderr": stderr.decode("utf-8", errors="replace")[:10000],
        }
        return json.dumps(result, ensure_ascii=False)
    except asyncio.TimeoutError:
        return json.dumps({"error": f"命令超时（{timeout}秒）", "command": command}, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": f"执行失败: {str(e)}", "command": command}, ensure_ascii=False)


def create_default_registry(open_access: bool = True) -> ToolRegistry:
    """创建默认工具注册表（本地工作区模式）。"""
    registry = ToolRegistry()
    registry.register(Tool(
        name="file_read",
        description="读取工作区内的文件内容。返回文件的完整文本内容。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径（相对于工作区根目录）"},
            },
            "required": ["path"],
        },
        handler=_file_read,
    ))
    registry.register(Tool(
        name="file_write",
        description="将内容写入工作区内的文件。如果文件不存在会自动创建，包括父目录。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径（相对于工作区根目录）"},
                "content": {"type": "string", "description": "要写入的文件内容"},
            },
            "required": ["path", "content"],
        },
        handler=_file_write,
    ))
    registry.register(Tool(
        name="file_list",
        description="列出工作区内指定目录下的所有文件和子目录。默认列出根目录。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目录路径（相对于工作区根目录），默认为 '.'"},
            },
            "required": ["path"],
        },
        handler=_file_list,
    ))
    registry.register(Tool(
        name="file_delete",
        description="删除工作区内的文件或目录。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "要删除的文件或目录路径（相对于工作区根目录）"},
            },
            "required": ["path"],
        },
        handler=_file_delete,
    ))
    registry.register(Tool(
        name="shell_exec",
        description="在工作区目录内执行 shell 命令。有超时限制（默认30秒，最大120秒）。返回 exit_code、stdout、stderr。",
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的 shell 命令"},
                "timeout": {"type": "integer", "description": "超时秒数（默认30，最大120）"},
            },
            "required": ["command"],
        },
        handler=_shell_exec,
    ))
    return registry