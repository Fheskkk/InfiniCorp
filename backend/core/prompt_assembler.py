"""从黑板按规则组装结构化提示词。

规则：
- 稳定前缀：系统规则、公司资料与流程、协调规则 / 任务规则，来自黑板 prompts 分区；
  按 order、key、条目 id 固定排序，便于命中模型服务的前缀缓存。
- 动态上下文：项目环境、资源键与备注、目标与用户请求、最近任务/交付；
  任务步骤只带任务详情、此前尝试和相关资料，不带会话历史。
- 本轮循环历史：从 outputs 分区按 execution_id 读回，重建 assistant / tool /
  program(user) 消息，确保每次调用模型前提示词都来自黑板而不是进程内历史。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

from backend.core.company_templates import load_company_profile
from backend.core.prompt_fragments import TRIGGER_PROMPTS, active_prompts, get_prompt


@dataclass
class AssembledPrompt:
    kind: str
    trigger: str
    messages: list[dict]
    tool_schemas: list[dict] = field(default_factory=list)
    prompt_entry_ids: list[int] = field(default_factory=list)
    prompt_keys: list[str] = field(default_factory=list)


def _preview(text: str, limit: int = 120) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _loads(raw: Optional[str]) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class PromptAssembler:
    """按规则把黑板上的提示词片段与上下文拼成一次模型调用的消息列表。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self.blackboard = runtime.blackboard
        self.db = runtime.project_manager.db
        self.project_id = runtime.project_id

    # ─── 提示词片段选择规则 ──────────────────────────────────

    @staticmethod
    def _select_fragments(
        fragments: list[dict], kind: str, task: Optional[dict],
    ) -> list[dict]:
        selected: list[dict] = []
        for fragment in fragments:
            slot = fragment["slot"]
            key = fragment["key"]
            applies_to = set(fragment.get("applies_to") or [])
            if slot in ("system", "company"):
                selected.append(fragment)
            elif kind == "coordinator":
                if slot == "coordinator" or "coordinator" in applies_to or "all" in applies_to:
                    selected.append(fragment)
            else:
                task_keys = set((task or {}).get("prompt_keys") or [])
                if slot == "task" or key in task_keys:
                    selected.append(fragment)
                elif "task" in applies_to or "all" in applies_to or applies_to & task_keys:
                    selected.append(fragment)
        # 按 order / key / id 固定排序并去重
        seen: set[int] = set()
        ordered: list[dict] = []
        for fragment in sorted(selected, key=lambda f: (f["order"], f["key"], f["id"])):
            if fragment["id"] in seen:
                continue
            seen.add(fragment["id"])
            ordered.append(fragment)
        return ordered

    async def fragment_tools(self, kind: str, task: Optional[dict] = None) -> list[str]:
        """按片段选择规则收集本步骤声明的工具名（由工具代理在权限内预装）。"""
        fragments = await active_prompts(self.blackboard)
        names: list[str] = []
        for fragment in self._select_fragments(fragments, kind, task):
            for name in fragment.get("tools") or []:
                if name and name not in names:
                    names.append(name)
        return names

    async def _company_section(self) -> str:
        profile = await load_company_profile(self.blackboard)
        if not isinstance(profile, dict):
            return ""
        lines = ["【公司资料】"]
        if profile.get("company_name"):
            lines.append(f"公司名称：{profile['company_name']}")
        if profile.get("mission"):
            lines.append(f"业务范围：{profile['mission']}")
        if len(lines) == 1:
            return ""
        return "\n".join(lines)

    # ─── 动态上下文 ──────────────────────────────────────────

    async def _project_environment(self) -> str:
        product_info = self.runtime.product.info() if self.runtime.product else None
        public_product = None
        if product_info is not None:
            public_product = {
                key: product_info.get(key)
                for key in ("url", "status", "version", "health_path", "error")
            }
        return json.dumps({
            "项目工作区": "当前公司的工作区根目录（文件工具使用相对路径）",
            "产品运行环境": public_product,
            "交付方式": (
                "用户提交工作任务或文件后，公司组织完成并交付成果。"
                "成果是文件时用 send_file 发给用户；只有公司业务本身需要网站或服务时，"
                "才使用产品服务部署，产品入口由平台在项目工作区顶部展示。"
                "不要在回复中写容器、端口、控制面、内部服务地址或排查过程。"
            ),
            "可用范围": "仅限当前项目提供的文件、运行时、资源与产品服务",
        }, ensure_ascii=False)

    async def _project_resource_context(self) -> str:
        from backend.core.project_resources import readonly_summary

        rows = await readonly_summary(self.db, self.project_id)
        if not rows:
            return ""
        lines = [
            "【项目资源】",
            "以下资源由用户配置，值已注入工作区命令环境变量，可在命令中使用 $KEY "
            "或在代码中读取 os.environ[\"KEY\"]；你只能只读查看，不能修改：",
        ]
        for row in rows:
            note = row.get("note") or "（无备注）"
            lines.append(f"- {row['key']}：{note}")
        return "\n".join(lines)

    async def _conversation_state(self) -> dict:
        rows = await self.blackboard.read(block="facts", key="project:conversation")
        if rows:
            detail = await self.blackboard.read_detail(rows[0]["id"])
            state = _loads((detail or {}).get("detail"))
            if state:
                return state
        project = await self.runtime.project_manager.get_project(self.project_id)
        description = (project or {}).get("description", "")
        return {
            "original_goal": description,
            "current_need": description,
            "unresolved_feedback": "",
            "work_orders": [],
        }

    @staticmethod
    def _work_orders_text(state: dict) -> str:
        orders = state.get("work_orders") or []
        if not isinstance(orders, list) or not orders:
            return "无"
        lines: list[str] = []
        for item in orders[-5:]:
            if not isinstance(item, dict):
                continue
            text = (item.get("content") or item.get("summary") or "").strip()
            attachments = item.get("attachments") or []
            paths = "、".join(
                str(att.get("path") or att.get("name") or "")
                for att in attachments if isinstance(att, dict)
            )
            line = f"- {item.get('created_at', '')}：{text or '（无文字）'}"
            if paths:
                line += f"（附件：{paths}）"
            lines.append(line)
        return "\n".join(lines) if lines else "无"

    async def _task_summary_context(self) -> str:
        try:
            tasks = await self.runtime.program.tasks.list()
        except Exception:
            return ""
        if not tasks:
            return "【最近任务】\n暂无任务"
        counts: dict[str, int] = {}
        for task in tasks:
            status = str(task.get("status") or "unknown")
            counts[status] = counts.get(status, 0) + 1
        count_text = "；".join(f"{key}={value}" for key, value in sorted(counts.items()))
        lines = ["【最近任务】", f"状态统计：{count_text}"]
        for task in tasks[-6:]:
            prompt_keys = "、".join(task.get("prompt_keys") or [])
            suffix = f"，提示词：{prompt_keys}" if prompt_keys else ""
            lines.append(
                f"- [{task.get('status')}] {task.get('title', '')}（{task.get('id', '')}{suffix}）"
            )
        return "\n".join(lines)

    async def _available_prompts_text(self, fragments: list[dict]) -> str:
        items = [f for f in fragments if f["slot"] != "trigger"]
        if not items:
            return ""
        lines = ["【可用提示词】", "发布任务时可在 prompt_key / prompt_keys 中引用以下键："]
        for fragment in items:
            lines.append(f"- {fragment['key']}（{fragment['title']}）")
        return "\n".join(lines)

    async def _latest_delivery_text(self) -> str:
        rows = await self.blackboard.read(block="delivery", limit=1, viewer_role="user")
        return rows[0]["summary"] if rows else "无"

    async def _task_context_text(self, task: dict) -> str:
        task_id = task.get("id", "")
        lines = [
            "【当前任务】",
            f"任务标识：{task_id}",
            f"任务标题：{task.get('title', '')}",
            f"任务说明：{task.get('description') or '（无补充说明）'}",
            f"任务类型：{task.get('task_type') or 'general'}",
        ]
        prompt_keys = task.get("prompt_keys") or []
        lines.append(
            "指定提示词：" + ("、".join(prompt_keys) if prompt_keys else "未指定（使用通用任务规则）")
        )
        return "\n".join(lines)

    async def _task_prior_attempts_text(self, task: dict, execution_id: str) -> str:
        rows = await self.db.fetch_all(
            "SELECT * FROM work_executions WHERE project_id = ? AND task_id = ? "
            "AND execution_id != ? AND status IN ('succeeded', 'failed', 'cancelled') "
            "ORDER BY created_at ASC, execution_id ASC LIMIT 20",
            (self.project_id, task.get("id", ""), execution_id),
        )
        if not rows:
            return ""
        lines = ["【此前尝试】"]
        for index, row in enumerate(rows, start=1):
            text = (row.get("output_text") or row.get("error") or "").strip()
            if len(text) > 500:
                text = text[:500] + "…"
            lines.append(f"- 第 {index} 次（{row['status']}）：{text or '无产出'}")
        return "\n".join(lines)

    async def _task_related_text(self, task: dict) -> str:
        task_id = task.get("id", "")
        related: list[str] = []
        for block in ("artifacts", "facts", "failures"):
            rows = await self.blackboard.read(
                block=block, limit=100, viewer_role="model",
            )
            for row in rows:
                if row["key"].startswith(f"task:{task_id}"):
                    related.append(f"- [{block}] {row['summary']}")
        if not related:
            return ""
        return "【相关资料】\n" + "\n".join(related[-12:])

    # ─── 本轮循环历史（从黑板 outputs 重建）──────────────────

    async def _loop_messages(self, execution_id: str) -> list[dict]:
        rows = await self.blackboard.read_details(
            block="outputs", key_prefix=f"output:{execution_id}:", viewer_role="platform",
        )
        messages: list[dict] = []
        for row in rows:
            detail = _loads(row.get("detail"))
            entry_kind = detail.get("kind")
            if entry_kind == "llm":
                message: dict = {
                    "role": "assistant",
                    "content": detail.get("content") or "",
                }
                tool_calls = detail.get("tool_calls") or []
                if not message["content"].strip() and not tool_calls:
                    continue
                if tool_calls:
                    message["tool_calls"] = [
                        {
                            "id": call.get("id") or "",
                            "type": "function",
                            "function": {
                                "name": call.get("name") or "",
                                "arguments": call.get("raw_arguments")
                                or json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                            },
                        }
                        for call in tool_calls
                        if isinstance(call, dict)
                    ]
                messages.append(message)
            elif entry_kind == "tool":
                messages.append({
                    "role": "tool",
                    "tool_call_id": detail.get("tool_call_id") or "",
                    "content": str(detail.get("result") or ""),
                })
            elif entry_kind == "program":
                messages.append({
                    "role": "user",
                    "content": str(detail.get("content") or ""),
                })
        return messages

    # ─── 会话历史 ────────────────────────────────────────────

    @staticmethod
    def _history_content(message) -> str:
        content = message.content or ""
        attachments = getattr(message, "attachments", None) or []
        if attachments:
            lines = ["附件："]
            for item in attachments:
                lines.append(
                    f"- {item.get('name', '')}，{item.get('size', 0)} 字节，"
                    f"项目相对路径：{item.get('path', '')}"
                )
            return content + "\n" + "\n".join(lines)
        return content

    def _recent_history(self, prompt: str, exclude_id: Optional[str] = None) -> list[dict]:
        source = [
            message for message in self.runtime.chat_history
            if message.role in ("user", "assistant")
            and (not exclude_id or message.id != exclude_id)
        ]
        recent = source[-10:]
        recent_ids = {message.id for message in recent}
        prompt_terms = [term for term in (prompt or "").split() if len(term) >= 2]
        related = [
            message for message in source[:-10]
            if message.id not in recent_ids and any(
                term in (message.content or "") for term in prompt_terms
            )
        ][-5:]
        return [
            {"role": message.role, "content": self._history_content(message)}
            for message in related + recent
        ]

    # ─── 入口 ────────────────────────────────────────────────

    async def assemble(
        self,
        *,
        execution_id: str,
        kind: str,
        trigger: str,
        input_text: str,
        metadata: Optional[dict] = None,
        task: Optional[dict] = None,
        tool_schemas: Optional[list[dict]] = None,
    ) -> AssembledPrompt:
        metadata = metadata or {}
        fragments = await active_prompts(self.blackboard)
        selected = self._select_fragments(fragments, kind, task)

        stable_parts: list[str] = []
        company_section = await self._company_section()
        # 公司名称/使命插在系统规则之后、公司流程提示词之前
        inserted_company = False
        for fragment in selected:
            if (
                company_section
                and not inserted_company
                and fragment["slot"] != "system"
                and fragment["key"] != "prompt:system"
            ):
                stable_parts.append(company_section)
                inserted_company = True
            stable_parts.append(f"## 【{fragment['title']}】\n{fragment['content']}")
        if company_section and not inserted_company:
            stable_parts.append(company_section)
        stable = "\n\n".join(stable_parts)

        dynamic: list[str] = []
        environment = await self._project_environment()
        dynamic.append(f"【项目环境】\n{environment}")
        resources = await self._project_resource_context()
        if resources:
            dynamic.append(resources)
        if kind == "coordinator":
            available = await self._available_prompts_text(fragments)
            if available:
                dynamic.append(available)
            state = await self._conversation_state()
            dynamic.append(
                "【项目目标与当前用户需求】\n"
                f"原始目标：{state.get('original_goal') or '未设置'}\n"
                f"当前需求：{state.get('current_need') or '未设置'}\n"
                f"未解决用户反馈：{state.get('unresolved_feedback') or '无'}\n"
                f"最近用户工作请求：\n{self._work_orders_text(state)}"
            )
            task_summary = await self._task_summary_context()
            if task_summary:
                dynamic.append(task_summary)
            dynamic.append("【最近交付】\n" + await self._latest_delivery_text())
            user_text = await self._coordinator_user_text(trigger, input_text)
        else:
            if task is None:
                raise RuntimeError("context_unavailable: 任务步骤缺少当前任务")
            task_context = await self._task_context_text(task)
            prior = await self._task_prior_attempts_text(task, execution_id)
            related = await self._task_related_text(task)
            user_text = "\n\n".join(
                part for part in (
                    task_context, prior, related,
                    "请完成这个任务，返回结果摘要、产物位置与验收证据；"
                    "任务是否通过由后续独立质检/验收决定。不要只给计划或未验证的结论。",
                ) if part
            )

        messages: list[dict] = [{"role": "system", "content": stable}]
        if dynamic:
            messages.append({"role": "system", "content": "\n\n".join(dynamic)})
        if kind == "coordinator":
            messages.extend(
                self._recent_history(input_text, exclude_id=metadata.get("message_id"))
            )
            messages.append({"role": "user", "content": user_text})
            messages.extend(await self._loop_messages(execution_id))
        else:
            messages.append({"role": "user", "content": user_text})
            messages.extend(await self._loop_messages(execution_id))

        return AssembledPrompt(
            kind=kind,
            trigger=trigger,
            messages=messages,
            tool_schemas=list(tool_schemas or []),
            prompt_entry_ids=[fragment["id"] for fragment in selected],
            prompt_keys=[fragment["key"] for fragment in selected],
        )

    async def _coordinator_user_text(self, trigger: str, input_text: str) -> str:
        if trigger == "user_message":
            return input_text
        fragment = await get_prompt(self.blackboard, f"prompt:trigger:{trigger}")
        trigger_text = (
            fragment["content"] if fragment else TRIGGER_PROMPTS.get(trigger, "")
        )
        event_text = (input_text or "").strip()
        if event_text:
            return f"{trigger_text}\n\n【事件详情】\n{event_text}".strip()
        return trigger_text or TRIGGER_PROMPTS.get(trigger, "") or "请处理本轮事件。"
