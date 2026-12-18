"""智能体基类"""

import json
from abc import ABC, abstractmethod
from backend.models.schemas import AgentInfo, AgentStatus
from backend.core.blackboard import Blackboard, BLOCK_IDS
from backend.core.context_builder import ContextBuilder
from backend.llm.client import LLMClient


class BaseAgent(ABC):
    """
    智能体基类。

    每个智能体拥有：
    - 身份信息（id, name, role, description, avatar）
    - 系统提示词（定义其专业领域和行为方式）
    - 黑板读写能力（受权限控制）
    - LLM 调用能力
    - 知识系统（技能和记忆）
    """

    def __init__(
        self,
        agent_id: str,
        name: str,
        role: str,
        description: str,
        system_prompt: str,
        avatar: str,
        blackboard: Blackboard,
        llm: LLMClient,
        knowledge_store=None,
        project_memory_manager=None,
        project_manager=None,
        project_id: str = None,
        tool_registry=None,
    ):
        self.id = agent_id
        self.name = name
        self.role = role
        self.description = description
        self.system_prompt = system_prompt
        self.avatar = avatar
        self.blackboard = blackboard
        self.llm = llm
        self.tool_registry = tool_registry
        self._local_sandbox_path = None  # 本地模式下的沙箱路径
        self.status = AgentStatus.IDLE
        self._conversation_history: list[dict] = []
        self.knowledge_store = knowledge_store
        self.project_memory_manager = project_memory_manager
        self.project_manager = project_manager
        self.project_id = project_id
        # 上下文组装的唯一地点（六段式，稳定前缀在前、动态部分在后，利于 prompt cache）
        self.context_builder = ContextBuilder(
            system_prompt=system_prompt,
            knowledge_store=knowledge_store,
            blackboard=blackboard,
            project_memory_manager=project_memory_manager,
            agent_id=agent_id,
            project_id=project_id,
        )

    def get_info(self) -> AgentInfo:
        """获取智能体信息。新架构下项目内全员对所有 block 拥有全部读写权限。"""
        all_blocks = list(BLOCK_IDS)
        return AgentInfo(
            id=self.id,
            name=self.name,
            role=self.role,
            description=self.description,
            avatar=self.avatar,
            status=self.status,
            can_read=all_blocks,
            can_write=all_blocks,
        )

    def _set_status(self, status: AgentStatus):
        """更新状态"""
        self.status = status

    @abstractmethod
    async def execute(self, task: str) -> str:
        """执行任务，子类必须实现"""
        pass

    async def think_and_respond(self, prompt: str) -> str:
        """调用 LLM 思考并回复（对话持久化由 ProjectRuntime 统一负责）"""
        self._set_status(AgentStatus.THINKING)
        try:
            messages = await self.context_builder.build(prompt, self._conversation_history)
            response = await self.llm.chat(messages)
            self._conversation_history.append({"role": "user", "content": prompt})
            self._conversation_history.append({"role": "assistant", "content": response})
            return response
        finally:
            self._set_status(AgentStatus.IDLE)

    async def think_and_respond_stream(self, prompt: str):
        """流式调用 LLM 思考并回复（对话持久化由 ProjectRuntime 统一负责）"""
        self._set_status(AgentStatus.THINKING)
        try:
            messages = await self.context_builder.build(prompt, self._conversation_history)
            full_response = ""
            async for chunk in self.llm.chat_stream(messages):
                full_response += chunk
                yield chunk
            self._conversation_history.append({"role": "user", "content": prompt})
            self._conversation_history.append({"role": "assistant", "content": full_response})
        finally:
            self._set_status(AgentStatus.IDLE)

    async def _save_conversation(self, role: str, content: str):
        """保存对话到数据库"""
        if self.project_manager and self.project_id:
            try:
                await self.project_manager.save_conversation(
                    project_id=self.project_id,
                    role=role,
                    content=content,
                    agent_id=self.id,
                )
            except Exception as e:
                print(f"[智能体] 保存对话失败: {e}")

    # ─── 知识系统方法 ─────────────────────────────────────

    async def save_discovery(self, discovery_type: str, content: str, **kwargs):
        """保存新发现（候选技能或记忆）"""
        if not self.project_memory_manager:
            return

        try:
            if discovery_type == "skill":
                await self.project_memory_manager.add_candidate_skill(
                    agent_id=self.id,
                    name=kwargs.get("name", "未命名技能"),
                    description=kwargs.get("description", ""),
                    content=content,
                    category=kwargs.get("category", "other"),
                    evidence=kwargs.get("evidence", ""),
                )
            elif discovery_type == "note":
                await self.project_memory_manager.add_note(self.id, content)
            elif discovery_type == "decision":
                await self.project_memory_manager.add_decision(
                    self.id,
                    description=kwargs.get("description", ""),
                    rationale=content,
                )
        except Exception as e:
            print(f"[智能体] 保存发现失败: {e}")

    async def think_and_respond_with_tools(self, prompt: str, tools=None, max_iterations: int = 6) -> str:
        """调用 LLM 思考并回复（支持多轮工具调用）"""
        self._set_status(AgentStatus.WORKING)
        try:
            # 使用统一的 Context Builder 构建消息（六段式，含知识菜单）
            messages = await self.context_builder.build(prompt, self._conversation_history)

            # 获取工具 schema
            tool_schemas = []
            if tools:
                tool_schemas = tools.get_schemas_for_agent(self.id)
            elif self.tool_registry:
                tool_schemas = self.tool_registry.get_schemas_for_agent(self.id)

            # 如果没有工具，直接调用普通对话
            if not tool_schemas:
                self._set_status(AgentStatus.THINKING)
                response = await self.llm.chat(messages)
                self._conversation_history.append({"role": "user", "content": prompt})
                self._conversation_history.append({"role": "assistant", "content": response})
                return response

            # 多轮工具调用循环
            tool_registry = tools or self.tool_registry
            for iteration in range(max_iterations):
                response = await self.llm.chat_with_tools(messages, tool_schemas)

                # 检查是否有工具调用
                if not isinstance(response, dict) or not response.get("tool_calls"):
                    # 没有工具调用，返回最终回复
                    final_content = response.get("content", "") if isinstance(response, dict) else str(response)
                    self._conversation_history.append({"role": "user", "content": prompt})
                    self._conversation_history.append({"role": "assistant", "content": final_content})
                    return final_content

                # 执行所有工具调用
                # 构造消息历史时，arguments 使用原始字符串格式（MiMo API 要求）
                history_tool_calls = []
                for tc in response["tool_calls"]:
                    raw_args = tc["function"].get("_raw_arguments", json.dumps(tc["function"]["arguments"], ensure_ascii=False))
                    history_tool_calls.append({
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": raw_args,
                        },
                    })
                messages.append({"role": "assistant", "tool_calls": history_tool_calls})

                for tool_call in response["tool_calls"]:
                    function_name = tool_call["function"]["name"]
                    arguments = tool_call["function"]["arguments"]

                    # 确保 arguments 是 dict 格式
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except (json.JSONDecodeError, TypeError):
                            from backend.llm.client import LLMClient
                            arguments = LLMClient._parse_tool_arguments(arguments)

                    # 广播工具调用状态
                    await self._broadcast_tool_call(function_name, arguments)

                    # 执行工具 - 根据注册表类型调用不同方法
                    try:
                        if isinstance(arguments, dict) and "_parse_error" in arguments:
                            result = json.dumps({"error": "工具参数解析失败，未执行工具", "raw_arguments": arguments["_parse_error"]}, ensure_ascii=False)
                        elif hasattr(tool_registry, 'sandbox'):
                            result = await tool_registry.execute(function_name, arguments, agent_id=self.id)
                        else:
                            from backend.core.tools import ToolRegistry as _TR
                            if isinstance(tool_registry, _TR):
                                sandbox_path = getattr(self, '_local_sandbox_path', None)
                                if sandbox_path:
                                    result = await tool_registry.execute(function_name, arguments, sandbox_path, agent_id=self.id)
                                else:
                                    result = json.dumps({"error": "本地沙箱路径未设置"}, ensure_ascii=False)
                            else:
                                result = await tool_registry.execute(function_name, arguments)
                    except Exception as e:
                        result = json.dumps({"error": f"工具执行失败: {str(e)}"}, ensure_ascii=False)

                    # 将工具结果加入消息
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "content": result,
                    })

            # 超过最大迭代次数
            final_msg = "工具调用次数超限，任务可能未完成。请检查已完成的工作并继续。"
            self._conversation_history.append({"role": "user", "content": prompt})
            self._conversation_history.append({"role": "assistant", "content": final_msg})
            return final_msg

        except Exception as e:
            error_msg = f"工具调用执行出错: {str(e)}"
            self._conversation_history.append({"role": "user", "content": prompt})
            self._conversation_history.append({"role": "assistant", "content": error_msg})
            return error_msg
        finally:
            self._set_status(AgentStatus.IDLE)

    async def _broadcast_tool_call(self, tool_name: str, arguments: dict):
        """广播工具调用状态到前端"""
        # 这个方法会在 Controller 层被覆盖
        pass
