"""公司业务模板：把公司业务范围落成黑板提示词片段与工作区资料。

模板不再创建岗位或成员：公司流程、验收标准与任务规则都是黑板 ``prompts``
分区的提示词片段；协调步骤发布任务时用 prompt_key 引用这些片段。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from backend.core.blackboard import Blackboard
from backend.core.prompt_fragments import ensure_base_prompts, write_prompt

TEMPLATE_CUSTOM = "custom"
TEMPLATE_ASR_TRANSCRIBE = "asr_transcribe"
TEMPLATE_IDS = (TEMPLATE_CUSTOM, TEMPLATE_ASR_TRANSCRIBE)

PLAYBOOK_KEY = "prompt:company:playbook"
ACCEPTANCE_KEY = "prompt:company:acceptance"

_ASSET_DIR = Path(__file__).resolve().parent / "company_assets"

_ASR_TRANSCRIBER_PROMPT = """本步骤执行音频转写。按公司标准作业流程，对用户上传的音频执行语音转写：
1. 优先使用公司提供的 tools/asr_transcribe.py（纯标准库，读取环境变量里的 ASR 资源）；输出转写稿 Markdown 与分段 JSON。
2. 保留真实时间轴和可用的说话人信息，不修改或删除原始音频，不编造听写内容。
3. 完成后核对产物文件确实存在且非空，在回复中给出文件路径、时长、分段数和关键结果摘要。
4. 不直接向用户提问；缺少配置、文件或接口失败时，把具体原因和已尝试的步骤报告到结果里。"""

_ASR_QA_PROMPT = """本步骤执行独立校对质检。根据公司验收标准、用户要求和任务说明中的验收清单，独立检查转写产物：
1. 检查文件存在且非空、格式完整、时长/分段/说话人信息与转写方式一致，检查是否遵循用户提供的专名或参考资料写法。
2. 只依据实际查看或运行得到的结果下结论；不得替执行者修改文件，也不得把未验证的事项写成通过。
3. 输出明确结论：通过 / 需修改；需修改时列出具体问题（文件、位置、原因）和返工建议。
4. 不直接向用户提问。"""

_ASR_PLAYBOOK = """# ASR 转写公司 · 标准作业流程

## 业务范围
用户上传音频（可附带专名表或参考资料），公司完成语音转写、质检，并把可用的转写文稿交付给用户。

## 提示词片段
- prompt:role:transcribe：转写任务规则，发布转写任务时使用。
- prompt:role:qa：校对质检任务规则，发布质检任务时使用。

## 标准流程
1. 用户上传音频后，确认工作区里的音频路径（通常在 uploads/ 下）和用户要求，记录输入与交付物。
2. 用 task_publish 发布转写任务，prompt_key 指定 prompt:role:transcribe。任务说明写清：
   - 音频路径、转写稿输出路径（建议 outputs/<原文件名>_转写.md）与分段 JSON 路径（outputs/<原文件名>_segments.json）
   - 推荐命令：python3 tools/asr_transcribe.py <音频路径> --out <转写稿.md> --json <分段.json>
   - 用户提供的专名/参考资料（如有）
3. 转写交付后，用 task_publish 发布质检任务，prompt_key 指定 prompt:role:qa，给出音频路径、转写稿路径、用户要求和验收标准。
4. 质检结论“需修改”时，把具体问题发布为新的转写任务并指定 prompt:role:transcribe 返工；质检“通过”后才能交付。
5. 用 send_file 把最终转写稿发给用户，并简要说明源文件、时长、分段数、字数及未解决项；后续修改保留旧版本。

## 验收标准
- 转写稿文件存在且非空，覆盖音频内容（长录音要说明转写方式、时长和段数）。
- 保留可获得的真实时间轴与说话人信息；无法获得时如实说明。
- 用户提供的专名/参考资料写法得到遵循（如有）。
- 无空段、明显乱码或重复；失败、截断或配置缺失必须如实说明。
- 最终文件由协调步骤通过 send_file 交付给用户。

## 资源说明
ASR 服务所需的 ASR_API_KEY、ASR_BASE_URL（可选 ASR_MODEL、ASR_LONG_MODEL）由用户在“公司资源”中填写，
平台在 shell_exec 环境里注入，不要把这些值写进回复或文件。若资源缺失，只向用户说明缺哪一项业务资源，
不要反复追问或要求用户做技术选择。"""

_ASR_ACCEPTANCE = (
    "转写稿文件存在且非空，走真实 ASR 接口生成",
    "转写稿包含源文件、时长、分段数与正文，保留可获得的真实时间轴与说话人信息",
    "独立质检步骤核对并给出通过结论后才能交付",
    "最终通过 send_file 把转写稿文件发给用户",
)

_CUSTOM_PLAYBOOK = """# 公司工作准则

- 公司按业务范围承接用户提交的任务和文件；先确认输入、交付物和验收标准，再发布任务执行。
- 具体工作通过 task_publish 发布任务完成，独立质检后再向用户交付；最终成果文件通过 send_file 发给用户。
- 技术选型、工具与实现方式由公司内部决定并记录理由；只向用户确认业务目标、范围/优先级、预算和必须由用户提供的信息。
- 交付必须有真实产物和可核查证据；不得把计划或口头说明当成交付。"""

_CUSTOM_ACCEPTANCE = (
    "交付物真实存在，并与用户要求一致",
    "交付前有独立检查或可核查证据",
    "最终成果已交付给用户并说明未解决项",
)


@dataclass(frozen=True)
class PromptSpec:
    key: str
    title: str
    content: str
    slot: str = "role"
    order: int = 100
    tools: tuple[str, ...] = ()
    applies_to: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompanyTemplate:
    id: str
    title: str
    default_name: str
    default_description: str
    playbook: str
    acceptance: tuple[str, ...]
    prompts: tuple[PromptSpec, ...] = ()
    files: tuple[tuple[str, str], ...] = ()


ASR_TRANSCRIBE_TEMPLATE = CompanyTemplate(
    id=TEMPLATE_ASR_TRANSCRIBE,
    title="ASR 转写公司",
    default_name="ASR转写",
    default_description="用户上传音频，公司完成语音转写与质检，并把转写文稿交付给用户。",
    playbook=_ASR_PLAYBOOK,
    acceptance=_ASR_ACCEPTANCE,
    prompts=(
        PromptSpec(
            key="prompt:role:transcribe",
            title="转写任务规则",
            content=_ASR_TRANSCRIBER_PROMPT,
            slot="role",
            order=100,
            tools=("file_read", "file_list", "file_write", "shell_exec"),
        ),
        PromptSpec(
            key="prompt:role:qa",
            title="校对质检任务规则",
            content=_ASR_QA_PROMPT,
            slot="role",
            order=110,
            tools=("file_read", "file_list", "shell_exec"),
        ),
    ),
    files=(("tools/asr_transcribe.py", "asr_transcribe.py"),),
)

CUSTOM_TEMPLATE = CompanyTemplate(
    id=TEMPLATE_CUSTOM,
    title="自定义公司",
    default_name="",
    default_description="",
    playbook=_CUSTOM_PLAYBOOK,
    acceptance=_CUSTOM_ACCEPTANCE,
)

COMPANY_TEMPLATES: dict[str, CompanyTemplate] = {
    TEMPLATE_CUSTOM: CUSTOM_TEMPLATE,
    TEMPLATE_ASR_TRANSCRIBE: ASR_TRANSCRIBE_TEMPLATE,
}


def normalize_template_id(value: Optional[str]) -> str:
    """把空值归到自定义模板；未知模板直接报错，避免静默创建错的公司。"""
    text = (value or "").strip()
    if not text:
        return TEMPLATE_CUSTOM
    if text not in COMPANY_TEMPLATES:
        raise ValueError(f"未知的公司模板：{text}")
    return text


def get_company_template(value: Optional[str]) -> CompanyTemplate:
    return COMPANY_TEMPLATES[normalize_template_id(value)]


def resolve_company_description(template: CompanyTemplate, description: str) -> str:
    text = (description or "").strip()
    return text or template.default_description


def _profile_payload(
    template: CompanyTemplate, name: str, description: str,
) -> dict:
    prompt_keys = [
        PLAYBOOK_KEY, ACCEPTANCE_KEY,
        *(spec.key for spec in template.prompts),
    ]
    return {
        "template": template.id,
        "title": template.title,
        "company_name": name,
        "mission": description,
        "playbook_key": PLAYBOOK_KEY,
        "acceptance_key": ACCEPTANCE_KEY,
        "prompt_keys": prompt_keys,
        "handbook_path": "company/PLAYBOOK.md",
    }


def format_company_profile(profile: Optional[dict]) -> str:
    """把 company:profile 事实渲染成简洁的公司资料文本。"""
    if not isinstance(profile, dict) or not profile:
        return ""
    lines = ["【公司资料】"]
    if profile.get("company_name"):
        lines.append(f"公司名称：{profile['company_name']}")
    if profile.get("mission"):
        lines.append(f"业务范围：{profile['mission']}")
    prompt_keys = profile.get("prompt_keys") or []
    if prompt_keys:
        lines.append("提示词片段：" + "、".join(str(key) for key in prompt_keys))
    return "\n".join(lines).strip()


async def seed_company_template(
    *,
    project_id: str,
    template_id: Optional[str],
    name: str,
    description: str,
    workspace_dir: Path,
    blackboard: Blackboard,
) -> dict:
    """按公司模板写入工作区资料、提示词片段与 company:profile 事实。"""
    template = get_company_template(template_id)
    resolved_description = resolve_company_description(template, description)
    workspace = Path(workspace_dir)
    workspace.mkdir(parents=True, exist_ok=True)

    # 1) 工作区资料文件
    handbook = workspace / "company" / "PLAYBOOK.md"
    handbook.parent.mkdir(parents=True, exist_ok=True)
    handbook.write_text(template.playbook.rstrip() + "\n", encoding="utf-8")
    for relative, asset_name in template.files:
        source = _ASSET_DIR / asset_name
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o644)

    # 2) 基础提示词与公司专属提示词片段
    await ensure_base_prompts(blackboard)
    await write_prompt(
        blackboard, PLAYBOOK_KEY,
        title="公司标准流程", content=template.playbook,
        slot="company", order=20, source="system",
    )
    await write_prompt(
        blackboard, ACCEPTANCE_KEY,
        title="验收标准", content="\n".join(f"- {item}" for item in template.acceptance),
        slot="company", order=30, source="system",
    )
    for spec in template.prompts:
        await write_prompt(
            blackboard, spec.key,
            title=spec.title, content=spec.content, slot=spec.slot,
            order=spec.order, tools=list(spec.tools),
            applies_to=list(spec.applies_to), source="system",
        )

    # 3) 公司资料事实
    profile = _profile_payload(template, name, resolved_description)
    existing = await blackboard.read(block="facts", key="company:profile")
    await blackboard.write(
        "facts",
        "company:profile",
        f"公司业务：{resolved_description or template.title}",
        detail=json.dumps(profile, ensure_ascii=False),
        source="system",
        supersedes=existing[0]["id"] if existing else None,
    )

    return {
        "template": template.id,
        "description": resolved_description,
        "company_profile": profile,
    }


async def load_company_profile(blackboard: Blackboard) -> Optional[dict]:
    """从黑板读取 company:profile 事实。"""
    try:
        rows = await blackboard.read(block="facts", key="company:profile")
        if not rows:
            return None
        detail = await blackboard.read_detail(rows[0]["id"])
        data = json.loads((detail or {}).get("detail") or "{}")
        return data if isinstance(data, dict) else None
    except Exception:
        return None


async def update_company_profile(
    blackboard: Blackboard,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
) -> Optional[dict]:
    """把公司改名或业务范围变更写回黑板 company:profile 事实。"""
    profile = await load_company_profile(blackboard)
    if not isinstance(profile, dict) or not profile:
        return None
    changed = False
    if name is not None and profile.get("company_name") != name:
        profile["company_name"] = name
        changed = True
    if description is not None and profile.get("mission") != description:
        profile["mission"] = description
        changed = True
    if not changed:
        return profile
    existing = await blackboard.read(block="facts", key="company:profile")
    summary = f"公司业务：{profile.get('mission') or profile.get('title') or ''}"
    await blackboard.write(
        "facts",
        "company:profile",
        summary,
        detail=json.dumps(profile, ensure_ascii=False),
        source="system",
        supersedes=existing[0]["id"] if existing else None,
    )
    return profile