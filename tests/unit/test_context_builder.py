"""上下文组装（ContextBuilder）—— 离线单元测试。

不连 DB、不起服务、不打 LLM：全部数据源用替身；隐私边界用真 `RuntimeAgent`
做端到端探针。
"""
import json
import re
from pathlib import Path

import backend.core.context_builder as cb_mod
from backend.core.context_builder import ContextBuilder
from backend.core.runtime_agent import RuntimeAgent
from backend.models.agent_profile import (
    AgentProfile,
    CardBack,
    CardFront,
    ProjectExperience,
    Resume,
)

REPO = Path(__file__).resolve().parents[2]
SOURCE = (REPO / "backend/core/context_builder.py").read_text(encoding="utf-8")

# ─── 测试替身 ──────────────────────────────────────────────────────────

class FakeSkill:
    """最小技能对象，只暴露 Context Builder 用到的三个字段。"""

    def __init__(self, name, description="", confidence=0.5):
        self.name = name
        self.description = description
        self.confidence = confidence

class FakeKnowledgeStore:
    """记录调用次数与入参；返回顺序即传入顺序（用于验证 builder 自己排序）。"""

    def __init__(self, skills):
        self._skills = skills
        self.calls = []

    async def list_skills(self, agent_id, project_id=None, limit=200):
        self.calls.append({"agent_id": agent_id, "project_id": project_id, "limit": limit})
        return list(self._skills)

class FakeBlackboard:
    def __init__(self, summary=""):
        self._summary = summary
        self.reads = 0

    async def summary_for_context(self, *args, **kwargs):
        self.reads += 1
        return self._summary

class FakeMemory:
    def __init__(self, context="", notes=None):
        self.context = context
        self.notes = notes or []

class FakeProjectMemoryManager:
    def __init__(self, memory):
        self._memory = memory
        self.calls = []

    async def load_memory(self, agent_id):
        self.calls.append(agent_id)
        return self._memory

class _BoomStore:
    def __init__(self, msg):
        self.msg = msg

    async def list_skills(self, agent_id, project_id=None, limit=200):
        raise RuntimeError(self.msg)

class _BoomBoard:
    def __init__(self, msg):
        self.msg = msg

    async def summary_for_context(self, *args, **kwargs):
        raise ValueError(self.msg)

class _BoomMemory:
    def __init__(self, msg):
        self.msg = msg

    async def load_memory(self, agent_id):
        raise KeyError(self.msg)

class _NeverStore:
    async def list_skills(self, agent_id, project_id=None, limit=200):  # pragma: no cover
        raise AssertionError("没有 agent_id 时不该读技能库")

def make_builder(
    system_prompt="我是测试智能体。",
    skills=None,
    summary="",
    memory=None,
    agent_id="agent-001",
    project_id="proj-001",
    store=None,
    blackboard=None,
    pmm=None,
):
    """构造 builder；显式传入 store/blackboard/pmm 时优先用它们（便于塞替身与抛异常对象）。"""
    return ContextBuilder(
        system_prompt=system_prompt,
        knowledge_store=store if store is not None
        else (FakeKnowledgeStore(skills) if skills is not None else None),
        blackboard=blackboard if blackboard is not None
        else (FakeBlackboard(summary) if summary else None),
        project_memory_manager=pmm if pmm is not None
        else (FakeProjectMemoryManager(memory) if memory is not None else None),
        agent_id=agent_id,
        project_id=project_id,
    )

def menu_of(prefix: str) -> list[str]:
    """从稳定前缀里切出【知识菜单】段的行（无该段则空列表）"""
    if cb_mod._H_KNOWLEDGE not in prefix:
        return []
    tail = prefix.split(cb_mod._H_KNOWLEDGE + "\n", 1)[1]
    return [ln for ln in tail.splitlines() if ln.startswith("- ")]

# ─── 模块形状 ──────────────────────────────────────────────────

# ─── 构造签名 ──────────────────────────────────────────────────

# ─── 常量 ──────────────────────────────────────────────────────

# ─── 宪法段 ────────────────────────────────────────────────────

# ─── 段序与跳过 ────────────────────────────────────────────────

# ─── 逐字节稳定 ────────────────────────────────────────────────

async def test_two_calls_are_byte_identical():
    """同一 builder 连调两次逐字节一致（含乱序技能）"""
    builder = make_builder(skills=[FakeSkill("b", "二"), FakeSkill("a", "一")])
    assert await builder.build_stable_prefix() == await builder.build_stable_prefix()

# ─── 前缀免疫 ──────────────────────────────────────────────────

async def test_prefix_ignores_task_and_blackboard_changes():
    """换任务、换黑板 ⇒ messages[0] 不变，动态只进 messages[1]"""
    skills = [FakeSkill("技能A", "描述A")]
    b1 = make_builder(skills=skills, summary="旧黑板")
    b2 = make_builder(skills=skills, summary="全新的黑板内容，完全不同")
    m1 = await b1.build("任务一", conversation_history=[])
    m2 = await b2.build("另一个完全不同的任务", conversation_history=[])
    assert m1[0]["content"] == m2[0]["content"]
    assert m1[1]["content"] != m2[1]["content"]

# ─── 时间模式归因 ──────────────────────────────────────────────

async def test_clean_sources_produce_no_date_or_time_pattern():
    """①：干净数据源 ⇒ 前缀里 `20xx-` 与 `HH:MM` 都搜不到（builder 自己无时钟）"""
    builder = make_builder(
        skills=[FakeSkill("技能X", "描述X"), FakeSkill("技能Y", "提到过一次评审")],
        memory=FakeMemory(context="做过很多次评审", notes=["n1"]),
    )
    prefix = await builder.build_stable_prefix()
    assert re.search(r"20\d\d-", prefix) is None
    assert re.search(r"\d{2}:\d{2}", prefix) is None

# ─── 知识菜单 ──────────────────────────────────────────────────

async def test_menu_sorts_by_name_not_confidence():
    """乱序 + 反序置信度 ⇒ 菜单恒为名称序"""
    skills = [
        FakeSkill("zebra", "z", confidence=0.9),
        FakeSkill("apple", "a", confidence=0.1),
        FakeSkill("mango", "m", confidence=0.5),
    ]
    lines = menu_of(await make_builder(skills=skills).build_stable_prefix())
    assert lines == ["- apple: a", "- mango: m", "- zebra: z"]

async def test_menu_truncates_at_thirty_after_sorting():
    """40 条按名称排序后只留前 30 条（零填充名保证字典序 == 数值序）"""
    skills = [FakeSkill(f"s{i:03d}", f"d{i}") for i in range(40)]
    lines = menu_of(await make_builder(skills=skills).build_stable_prefix())
    assert len(lines) == 30
    assert lines[0].startswith("- s000") and lines[-1].startswith("- s029")

# ─── 黑板摘要 ─────────────────────────────────────────────────

# ─── 项目记忆 ─────────────────────────────────────────────────

async def test_notes_window_is_the_last_five_but_short_lists_are_kept():
    """负索引 ⇒ 多于 5 条取最后 5 条，少于 5 条原样全带"""
    many = FakeMemory(context="", notes=[f"n{i}" for i in range(8)])
    dynamic = (await make_builder(memory=many).build("干活", []))[1]["content"]
    assert [ln for ln in dynamic.splitlines() if ln.startswith("- ")] == \
        [f"- n{i}" for i in range(3, 8)]

    few = FakeMemory(context="", notes=["only"])
    dynamic = (await make_builder(memory=few).build("干活", []))[1]["content"]
    assert dynamic.endswith("- only")

# ─── 读失败被吞 ───────────────────────────────────────────────

async def test_each_failure_prints_its_own_line_and_only_drops_its_segment(capsys):
    """三处 except 各打一行固定文案，异常不外泄，其余段照常"""
    builder = ContextBuilder(
        system_prompt="身份在",
        knowledge_store=_BoomStore("技能库炸了"),
        blackboard=_BoomBoard("黑板炸了"),
        project_memory_manager=_BoomMemory("记忆炸了"),
        agent_id="a1", project_id="p1",
    )
    messages = await builder.build("干活", [])
    out = capsys.readouterr().out
    assert "[ContextBuilder] 加载技能菜单失败: 技能库炸了" in out
    assert "[ContextBuilder] 加载黑板摘要失败: 黑板炸了" in out
    assert "[ContextBuilder] 加载项目记忆失败: '记忆炸了'" in out
    assert [m["role"] for m in messages] == ["system", "user"]      # 动态块全空 ⇒ 只剩前缀
    assert cb_mod._H_IDENTITY in messages[0]["content"]

async def test_failure_in_one_source_does_not_take_the_other_down(capsys):
    """一处读失败只影响自己那一段"""
    builder = ContextBuilder(
        system_prompt="身份在",
        knowledge_store=_BoomStore("炸"),
        blackboard=FakeBlackboard("[facts/f1] 还在"),
        agent_id="a1",
    )
    messages = await builder.build("干活", [])
    assert "[ContextBuilder] 加载技能菜单失败: 炸" in capsys.readouterr().out
    assert messages[1]["content"] == f"{cb_mod._H_BLACKBOARD}\n[facts/f1] 还在"

# ─── 出口形状 ─────────────────────────────────────────────────

async def test_message_layout_with_history_window_of_ten():
    """[system, (system), 最近 10 条, user]；15 条历史 ⇒ 总长 13"""
    history = [{"role": "user", "content": f"m{i}"} for i in range(15)]
    messages = await make_builder(summary="有动态").build("现在", conversation_history=history)
    assert [m["role"] for m in messages] == \
        ["system", "system"] + ["user"] * 10 + ["user"]
    assert messages[2]["content"] == "m5"
    assert len(messages) == 13

async def test_falsy_history_adds_nothing_and_prompt_is_verbatim():
    """`None` / `[]` 都不追加；`user_input` 原样进（不 trim）"""
    for history in (None, []):
        messages = await make_builder().build("  原样  ", conversation_history=history)
        assert messages[-1] == {"role": "user", "content": "  原样  "}
        assert len(messages) == 2

# ─── 端到端：只有 system_prompt 进上下文 ──────────────────────

def make_sentinel_profile(**over):
    """把档案每个字段都填成可识别哨兵串（隐私边界用）"""
    defaults = dict(
        id_card="IDCARDSENT", name="NAMESENT", name_lang="zh", avatar="AVATARENT",
        system_prompt="你是一名后端工程师。",
        recommended_model="MODELSENT",
        card_front=CardFront(title="CFRONTTITLE", summary="CSUMMARY", tags=["TAGSENT"]),
        card_back=CardBack(notes="CBACKNOTE", recommended_model="MODELSENT",
                           requires_vision=True, requires_tools=["shell_exec"]),
        resume=Resume(created_at="2020-01-01T10:30:00", abilities=["ABILSENT"],
                      experiences=[ProjectExperience(project_id="p1", project_name="PJNAME",
                                                     role="ROLESENT", summary="EXPSUM",
                                                     skills_gained=["SKILLGOT"])]),
    )
    defaults.update(over)
    return AgentProfile(**defaults)

def messages_blob(messages) -> str:
    return json.dumps(messages, ensure_ascii=False)

async def test_only_the_prompt_reaches_the_model_not_the_profile():
    """档案的身份、名片正/背面、简历、身份证号、项目 id 一条都不进消息"""
    agent = RuntimeAgent(profile=make_sentinel_profile(), position_title="后端开发",
                         blackboard=None, llm=object(), project_id="PROJSENT")
    messages = await agent.context_builder.build("干活吧", conversation_history=None)
    blob = messages_blob(messages)
    for sentinel in ("NAMESENT", "AVATARENT", "CFRONTTITLE", "CSUMMARY", "TAGSENT",
                     "CBACKNOTE", "MODELSENT", "ABILSENT", "PJNAME", "ROLESENT",
                     "EXPSUM", "SKILLGOT", "IDCARDSENT", "PROJSENT", "2020-01-01"):
        assert sentinel not in blob, sentinel
    assert "你是一名后端工程师。" in blob
    assert "在本项目中，你担任「后端开发」岗位，请围绕该岗位职责开展工作。" not in blob
    assert "后端开发" not in agent.system_prompt

# ─── 无状态 ───────────────────────────────────────────────────

