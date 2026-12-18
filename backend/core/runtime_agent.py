"""
运行时智能体 - 从 AgentProfile 构建的通用智能体

每个 RuntimeAgent 由人才库中的一个 AgentProfile
实例化而来，运行在某个项目的沙箱上下文中：
- agent_id = 智能体身份证号（全局唯一）
- role = 在本项目担任的岗位（如"开发工程师"）
- system_prompt = 档案里的系统提示词（可附加岗位说明）
- 接入 project_id / knowledge_store / project_memory_manager / project_manager / tool_registry，
  让对话持久化、知识加载、项目记忆生效。
"""

import json

from backend.core.agent_base import BaseAgent
from backend.core.blackboard import Blackboard
from backend.llm.client import LLMClient
from backend.models.agent_profile import AgentProfile

TASK_TOOL_ITERATIONS = 6
TASK_TOOL_LIMIT_MESSAGE = "工具调用次数超限，任务可能未完成。请检查已完成的工作并继续。"


class RuntimeAgent(BaseAgent):
    """项目运行时中的通用智能体（由 AgentProfile 驱动）"""

    def __init__(
        self,
        profile: AgentProfile,
        position_title: str,
        blackboard: Blackboard,
        llm: LLMClient,
        project_id: str,
        knowledge_store=None,
        project_memory_manager=None,
        project_manager=None,
        tool_registry=None,
    ):
        # 个人提示词只描述 Agent 自身；岗位职责由每次执行的上下文单独注入。
        system_prompt = profile.system_prompt

        super().__init__(
            agent_id=profile.id_card,          # 身份证号作为唯一 agent_id
            name=profile.name,
            role=position_title or profile.card_front.title,
            description=profile.card_front.summary,
            system_prompt=system_prompt,
            avatar=profile.avatar,
            blackboard=blackboard,
            llm=llm,
            knowledge_store=knowledge_store,
            project_memory_manager=project_memory_manager,
            project_manager=project_manager,
            project_id=project_id,
            tool_registry=tool_registry,
        )
        # 保留档案引用，便于展示名片、简历等
        self.profile = profile
        self.position_title = position_title

    async def execute(self, task: str) -> str:
        """
        执行任务。

        有工具时走带知识+工具的多轮调用（开发/测试类岗位可在沙箱建真实文件），
        无工具时走带知识的普通对话。
        """
        if self.tool_registry:
            return await self.think_and_respond_with_tools(task)
        return await self.think_and_respond(task)

    async def execute_task(self, instruction: str) -> tuple[str, bool]:
        """执行一次任务尝试，返回 (产出文本, 是否出现工具错误)。

 - 系统提示词只取稳定前缀（宪法 + 身份 + 知识菜单），不包含任务 id、任务指令、
 时间戳或随机量；同一智能体的并行尝试逐字节相同。
 - 消息里只有本任务的指令与它自己此前尝试的摘要（由调用方拼进 instruction），
 不读取 `_conversation_history`，因此不会混入其它并行任务的中间对话。
 """
        messages = [
            {"role": "system", "content": await self.context_builder.build_stable_prefix()},
            {"role": "user", "content": instruction},
        ]
        tool_schemas = []
        if self.tool_registry:
            try:
                tool_schemas = self.tool_registry.get_schemas_for_agent(self.id)
            except Exception as e:
                print(f"[智能体] 获取工具清单失败: {e}")
        if not tool_schemas:
            response = await self.llm.chat(messages)
            return (response if isinstance(response, str) else str(response or "")), False

        had_tool_error = False
        for _ in range(TASK_TOOL_ITERATIONS):
            response = await self.llm.chat_with_tools(messages, tool_schemas)
            if not isinstance(response, dict) or not response.get("tool_calls"):
                content = (
                    response.get("content", "")
                    if isinstance(response, dict) else str(response or "")
                )
                return content, had_tool_error

            history_calls = []
            for tc in response["tool_calls"]:
                raw_args = tc["function"].get(
                    "_raw_arguments",
                    json.dumps(tc["function"].get("arguments", {}), ensure_ascii=False),
                )
                history_calls.append({
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["function"]["name"],
                        "arguments": raw_args,
                    },
                })
            messages.append({"role": "assistant", "tool_calls": history_calls})

            for tc in response["tool_calls"]:
                name = tc["function"]["name"]
                arguments = tc["function"].get("arguments", {})
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except (json.JSONDecodeError, TypeError):
                        arguments = LLMClient._parse_tool_arguments(arguments)
                try:
                    if isinstance(arguments, dict) and "_parse_error" in arguments:
                        result = json.dumps(
                            {"error": "工具参数解析失败，未执行工具",
                             "raw_arguments": arguments["_parse_error"]},
                            ensure_ascii=False,
                        )
                    elif hasattr(self.tool_registry, "sandbox"):
                        result = await self.tool_registry.execute(
                            name, arguments, agent_id=self.id
                        )
                    else:
                        sandbox_path = getattr(self, "_local_sandbox_path", None)
                        if sandbox_path:
                            result = await self.tool_registry.execute(
                                name, arguments, sandbox_path, agent_id=self.id
                            )
                        else:
                            result = json.dumps(
                                {"error": "本地沙箱路径未设置"}, ensure_ascii=False
                            )
                except Exception as e:
                    result = json.dumps(
                        {"error": f"工具执行失败: {e}"}, ensure_ascii=False
                    )
                try:
                    parsed = json.loads(result)
                    if isinstance(parsed, dict) and parsed.get("error"):
                        had_tool_error = True
                except (TypeError, ValueError):
                    pass
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result,
                })
        return TASK_TOOL_LIMIT_MESSAGE, had_tool_error
