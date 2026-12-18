"""每次执行的系统工具权限快照与按需 schema 装载。"""

from __future__ import annotations

import re
from typing import Optional

from backend.core.leader_runtime import LEADER_TOOL_SCHEMAS


CAPABILITY_REQUEST_SCHEMA = {
    "type": "function",
    "function": {
        "name": "capability_request",
        "description": (
            "申请当前步骤需要的项目能力。可传 capabilities 工具名列表，或传 query 描述需要做什么；"
            "只有已获授权的能力才会在下一步提供。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "capabilities": {
                    "type": "array", "items": {"type": "string"},
                    "description": "需要的能力名称列表",
                },
                "query": {"type": "string", "description": "需要完成什么操作"},
            },
            "required": [],
        },
    },
}

_LEGACY_COORDINATION_TOOLS = {
    "task_create", "task_update", "task_dispatch", "task_correct",
}
_PRODUCT_SLICE_TOOLS = {
    "file_read", "file_write", "file_list", "shell_exec", "product_service",
}

# 能力名称的中文与常见近义叫法；只用于把申请翻译成真实工具名，
# 最终仍以本次执行快照里的 allowed 集合为准。
_CAPABILITY_ALIASES: dict[str, tuple[str, ...]] = {
    "file_read": (
        "read_file", "读取文件", "文件读取", "读文件", "查看文件", "读取工作区文件",
        "工作区文件读取", "workspace_file_read", "读取工作区", "读取",
    ),
    "file_write": (
        "write_file", "写入文件", "文件写入", "写文件", "修改文件", "保存文件", "创建文件",
        "写入", "编写", "写代码", "生成文件", "新增文件",
    ),
    "file_list": (
        "list_files", "list_dir", "文件列表", "列出文件", "目录列表", "列出目录",
        "列目录", "目录清单", "查看目录", "工作区文件列表", "文件",
    ),
    "file_delete": ("delete_file", "删除文件", "删除目录"),
    "shell_exec": (
        "shell", "命令行", "命令", "执行命令", "运行命令", "执行脚本", "运行脚本",
        "脚本", "终端", "bash", "curl", "python", "unzip", "npm", "解压", "自测",
    ),
    "product_service": (
        "product_health", "product_health_check", "product_status", "health",
        "health_check", "产品健康检查", "产品健康状态", "产品健康", "健康检查",
        "健康状态", "健康", "产品状态", "产品服务", "产品运行状态", "产品运行环境",
        "产品访问", "查看产品", "产品", "启动产品", "重启产品", "部署产品",
    ),
    "task_list": (
        "task_list_read", "任务清单", "任务列表", "查看任务", "读取任务",
        "读取项目任务清单", "任务状态", "任务",
    ),
    "task_publish": ("发布任务", "创建任务", "派发任务", "新建任务"),
    "position_list": (
        "position_list_read", "position_status", "岗位列表", "岗位清单", "查看岗位",
        "岗位状态", "岗位与成员", "岗位绑定", "成员状态", "成员与岗位", "member_status",
        "member_status_read", "岗位", "成员",
    ),
    "position_create": ("创建岗位", "新增岗位", "新建岗位"),
    "position_delete": ("删除岗位",),
    "member_hire": ("hire", "招聘", "招募", "雇佣", "入职", "招人"),
    "member_fire": ("解雇", "辞退", "离职", "开除"),
    "member_replace": ("替换成员", "更换成员"),
    "talent_list": ("人才库", "候选人", "候选列表"),
    "creator_request": ("创造者", "创建请求", "新建智能体"),
    "complete_project": ("完成项目", "交付项目", "项目完成"),
    "set_leader_state": ("leader状态", "leader 状态", "设置状态", "等待用户"),
    "send_file": ("发送文件", "发文件"),
    "learn_skill": ("学习技能", "技能学习"),
    "remember": ("记住", "记忆", "记录记忆"),
    "knowledge_search": ("知识搜索", "搜索知识", "检索知识"),
    "prompt_update": ("提示词", "更新提示词"),
}


def _build_alias_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for tool_name, aliases in _CAPABILITY_ALIASES.items():
        for alias in aliases:
            index[alias.lower()] = tool_name
    return index


_ALIAS_TO_TOOL = _build_alias_index()

# 只靠一句话需求（而不是准确名称）就能加载的能力：都是查看类，或 Leader 日常必需的产品管理。
# 会改动项目的能力（写文件、执行命令、完成项目、招聘解雇、改提示词等）必须按准确名称或
# 准确别名申请，避免一句描述性的话顺带加载了没打算用的写操作。
_FUZZY_SAFE = frozenset({
    "file_read", "file_list", "task_list", "position_list", "talent_list",
    "knowledge_search", "product_service",
})


def _resolve_text(text: str, allowed: set[str]) -> set[str]:
    """把一句话需求翻译成 allowed 内的查看类工具名。

    不会返回未授权的工具；也不会因为文字里出现某个词或工具名（例如“不要使用 shell_exec”）
    就加载会改动项目的工具，那类能力必须在 capabilities 里写准确名称。
    """
    normalized = (text or "").strip().lower()
    if not normalized:
        return set()
    matched = {
        name for name in allowed
        if name in _FUZZY_SAFE and name.lower() in normalized
    }
    for canonical, aliases in _CAPABILITY_ALIASES.items():
        if (
            canonical in allowed
            and canonical in _FUZZY_SAFE
            and any(alias.lower() in normalized for alias in aliases)
        ):
            matched.add(canonical)
    return matched


def _resolve_requested(entries, allowed: set[str]) -> tuple[set[str], list[str], bool]:
    """逐项解析 capabilities，返回 (可加载的工具, 对不上的原文, 是否有项靠文字模糊匹配)。"""
    granted: set[str] = set()
    denied: list[str] = []
    fuzzy = False
    if isinstance(entries, str):
        # 模型有时把能力名直接写成一个字符串（可能用逗号分隔多个），而不是列表。
        entries = [part for part in re.split(r"[,，;；、\n]+", entries) if part.strip()]
    elif not isinstance(entries, (list, tuple, set)):
        entries = []
    for raw in entries:
        text = str(raw).strip()
        if not text:
            continue
        key = text.lower()
        if key in allowed:
            granted.add(key)
            continue
        canonical = _ALIAS_TO_TOOL.get(key)
        if canonical is not None:
            if canonical in allowed:
                granted.add(canonical)
            else:
                denied.append(text)
            continue
        matched = _resolve_text(text, allowed)
        if matched:
            granted |= matched
            fuzzy = True
        else:
            denied.append(text)
    return granted, denied, fuzzy


def _brief_description(description: str, limit: int = 32) -> str:
    text = (description or "").strip().splitlines()[0] if description else ""
    for separator in ("。", "；"):
        if separator in text:
            text = text.split(separator, 1)[0]
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _capability_schema(allowed: dict[str, dict]) -> dict:
    """在能力申请说明里列出当前可申请的能力名称，避免模型盲猜工具名。"""
    entries = []
    for name in sorted(allowed):
        function = allowed[name].get("function", {})
        brief = _brief_description(function.get("description", ""))
        entries.append(f"{name}（{brief}）" if brief else name)
    function = dict(CAPABILITY_REQUEST_SCHEMA["function"])
    function["description"] = (
        "申请当前步骤需要的项目能力。可传 capabilities（使用当前可申请能力名称），"
        "或传 query 描述需要做什么；已获授权的能力会在下一步提供。\n"
        "当前可申请能力：" + "；".join(entries)
    )
    return {"type": "function", "function": function}


class ExecutionToolBroker:
    """权限集合固定在执行开始，工具定义在该集合内按需加载。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self._allowed: dict[str, dict[str, dict]] = {}
        self._loaded: dict[str, set[str]] = {}

    async def start_execution(
        self, execution_id: str, agent_id: str, trigger_type: str, metadata: dict,
    ) -> None:
        registry = self.runtime.tool_registry
        schemas = registry.get_schemas_for_agent(agent_id) if registry else []
        allowed = {
            item["function"]["name"]: item
            for item in schemas
            if item["function"]["name"] not in {"bb_read", "bb_write"}
        }
        if agent_id == self.runtime.leader_id_card:
            for item in LEADER_TOOL_SCHEMAS:
                name = item["function"]["name"]
                if name not in _LEGACY_COORDINATION_TOOLS:
                    allowed[name] = item
        else:
            allowed.pop("task_publish", None)
            if metadata.get("task_type") != "product_slice":
                allowed.pop("product_service", None)
        loaded = set()
        if metadata.get("task_type") == "product_slice":
            loaded = _PRODUCT_SLICE_TOOLS & set(allowed)
        self._allowed[execution_id] = allowed
        self._loaded[execution_id] = loaded

    def schemas(self, execution_id: str) -> list[dict]:
        loaded = self._loaded.get(execution_id, set())
        allowed = self._allowed.get(execution_id, {})
        return [_capability_schema(allowed)] + [
            allowed[name] for name in sorted(loaded) if name in allowed
        ]

    def request(
        self, execution_id: str, agent_id: str, capabilities: list[str],
        query: str = "",
    ) -> dict:
        allowed = self._allowed.get(execution_id)
        if allowed is None:
            return {"success": False, "error": "capability_denied"}
        allowed_names = set(allowed)
        requested, denied, fuzzy = _resolve_requested(capabilities, allowed_names)
        if query and (not requested or denied):
            # 能力名都写准了就不看 query，避免一句描述把申请扩大；
            # 没写出有效能力名，或有的名字没认出来时，才用 query 补全查看类能力。
            from_query = _resolve_text(str(query), allowed_names)
            if from_query - requested:
                requested |= from_query
                fuzzy = True
        loaded = self._loaded[execution_id]
        if not requested:
            return {
                "success": False,
                "error": "capability_denied",
                "denied": sorted(set(denied)),
                "available": sorted(allowed_names - loaded),
                "message": (
                    "没有找到对应的能力。请在 capabilities 里使用 available 中的准确名称；"
                    "不在 available 里的能力，本次执行没有授权。"
                ),
            }
        added = sorted(requested - loaded)
        already = sorted(requested & loaded)
        loaded.update(requested)
        result = {"success": True, "loaded": added, "already_loaded": already}
        if denied:
            result["denied"] = sorted(set(denied))
        if fuzzy:
            result["note"] = (
                "其中按文字描述匹配到的只会是查看类能力；还需要其他能力时，"
                "请在 capabilities 里写 available 中的准确名称。"
            )
            result["available"] = sorted(allowed_names - loaded)
        return result

    def call_error(self, execution_id: str, name: str) -> Optional[str]:
        if name == "capability_request":
            return None if execution_id in self._allowed else "capability_denied"
        allowed = self._allowed.get(execution_id)
        if allowed is None or name not in allowed:
            return "capability_denied"
        if name not in self._loaded.get(execution_id, set()):
            return "capability_not_loaded"
        return None

    def finish_execution(self, execution_id: str) -> None:
        self._allowed.pop(execution_id, None)
        self._loaded.pop(execution_id, None)
