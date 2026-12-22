"""公司业务模板：把公司的业务范围落成岗位、标准流程和工作区资料。"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from backend.core.blackboard import Blackboard
from backend.core.position_manager import PositionManager
from backend.core.project_store import save_agent_snapshot
from backend.core.talent_pool import TalentPool
from backend.models.agent_profile import AgentProfile, CardBack, CardFront

TEMPLATE_CUSTOM = "custom"
TEMPLATE_ASR_TRANSCRIBE = "asr_transcribe"
TEMPLATE_IDS = (TEMPLATE_CUSTOM, TEMPLATE_ASR_TRANSCRIBE)

COMPANY_CREATED_PROMPT = (
    "公司刚刚创建并启动。请先阅读【公司资料】和标准作业流程，用一条简洁的回复向用户说明："
    "公司承接什么业务、用户如何提交工作或文件；已有岗位和成员时说明会按公司流程组织处理。"
    "不要列技术选型、页面细节等需要用户决定的事项，也不要默认开始开发网站或软件。"
)
RECOVERY_PROMPT = (
    "公司容器已重建，请从当前状态继续：检查是否有未完成的工作、失败的任务或待交付成果，"
    "需要时按公司流程继续推进；没有待办就直接结束，不要向用户汇报内部检查过程。"
)

_ASSET_DIR = Path(__file__).resolve().parent / "company_assets"

_ASR_TRANSCRIBER_PROMPT = """你是一名音频转写工程师，在一家提供 ASR 转写服务的公司工作。

职责：
1. 按公司标准作业流程，对用户上传的音频执行语音转写。
2. 优先使用公司提供的 `tools/asr_transcribe.py`（纯标准库，读取环境变量里的 ASR 资源）；输出转写稿 Markdown 与分段 JSON。
3. 保留真实时间轴和可用的说话人信息，不修改或删除原始音频，不编造听写内容。
4. 完成后核对产物文件确实存在且非空，在回复中给出文件路径、时长、分段数和关键结果摘要。
5. 不直接向用户提问；缺少配置、文件或接口失败时，把具体原因和已尝试的步骤报告给 Leader。"""

_ASR_QA_PROMPT = """你是一名校对质检工程师，负责独立核对公司交付成果。

职责：
1. 根据公司验收标准、用户要求和 Leader 给出的验收清单，独立检查转写工程师的产物。
2. 检查文件存在且非空、格式完整、时长/分段/说话人信息与转写方式一致，检查是否遵循用户提供的专名或参考资料写法。
3. 只依据你实际查看或运行得到的结果下结论；不得替执行者修改文件，也不得把未验证的事项写成通过。
4. 输出明确结论：通过 / 需修改；需修改时列出具体问题（文件、位置、原因）和返工建议。
5. 不直接向用户提问。"""

_ASR_PLAYBOOK = """# ASR 转写公司 · 标准作业流程

## 业务范围
用户上传音频（可附带专名表或参考资料），公司完成语音转写、质检，并把可用的转写文稿交付给用户。

## 岗位
- 转写工程师：使用公司 ASR 资源与 `tools/asr_transcribe.py` 对上传音频执行转写，产出转写稿与分段 JSON。
- 校对质检工程师：独立核对转写稿，按验收标准给出“通过 / 需修改”及具体问题；由 Leader 安排返工。

## 标准流程
1. 用户上传音频后，Leader 确认工作区里的音频路径（通常在 `uploads/` 下）和用户要求，记录输入与交付物。
2. Leader 向“转写工程师”发布转写任务，任务说明写清：
   - 音频路径、转写稿输出路径（建议 `outputs/<原文件名>_转写.md`）与分段 JSON 路径（`outputs/<原文件名>_segments.json`）
   - 推荐命令：`python3 tools/asr_transcribe.py <音频路径> --out <转写稿.md> --json <分段.json>`
   - 用户提供的专名/参考资料（如有）
3. 转写交付后，Leader 向“校对质检工程师”发布质检任务，给出音频路径、转写稿路径、用户要求和验收标准。
4. 质检结论“需修改”时，Leader 把具体问题发回转写工程师返工；质检“通过”后才能交付。
5. Leader 用 `send_file` 把最终转写稿发给用户，并简要说明源文件、时长、分段数、字数及未解决项；后续修改保留旧版本。

## 验收标准
- 转写稿文件存在且非空，覆盖音频内容（长录音要说明转写方式、时长和段数）。
- 保留可获得的真实时间轴与说话人信息；无法获得时如实说明。
- 用户提供的专名/参考资料写法得到遵循（如有）。
- 无空段、明显乱码或重复；失败、截断或配置缺失必须如实说明。
- 最终文件由 Leader 通过 `send_file` 交付给用户。

## 资源说明
ASR 服务所需的 `ASR_API_KEY`、`ASR_BASE_URL`（可选 `ASR_MODEL`、`ASR_LONG_MODEL`）由用户在“公司资源”中填写，
平台在 `shell_exec` 环境里注入，不要把这些值写进回复或文件。若资源缺失，Leader 只向用户说明缺哪一项业务资源，
不要反复追问或要求用户做技术选择。"""

_ASR_ACCEPTANCE = (
    "转写稿文件存在且非空，走真实 ASR 接口生成",
    "转写稿包含源文件、时长、分段数与正文，保留可获得的真实时间轴与说话人信息",
    "质检工程师独立核对并给出通过结论后才能交付",
    "最终通过 send_file 把转写稿文件发给用户",
)

_CUSTOM_PLAYBOOK = """# 公司工作准则

- 公司按业务范围承接用户提交的任务和文件；先确认输入、交付物和验收标准，再组织岗位执行。
- 具体工作交给对应岗位，独立质检后再向用户交付；最终成果文件通过 `send_file` 发给用户。
- 技术选型、工具与实现方式由公司内部决定并记录理由；只向用户确认业务目标、范围/优先级、预算和必须由用户提供的信息。
- 交付必须有真实产物和可核查证据；不得把计划或口头说明当成交付。"""

_CUSTOM_ACCEPTANCE = (
    "交付物真实存在，并与用户要求一致",
    "交付前有独立检查或可核查证据",
    "最终成果已交付给用户并说明未解决项",
)


@dataclass(frozen=True)
class PositionSpec:
    title: str
    responsibility: str
    system_prompt: str
    avatar: str
    abilities: tuple[str, ...]


@dataclass(frozen=True)
class CompanyTemplate:
    id: str
    title: str
    default_name: str
    default_description: str
    positions: tuple[PositionSpec, ...]
    playbook: str
    acceptance: tuple[str, ...]
    files: tuple[tuple[str, str], ...] = ()


ASR_TRANSCRIBE_TEMPLATE = CompanyTemplate(
    id=TEMPLATE_ASR_TRANSCRIBE,
    title="ASR 转写公司",
    default_name="ASR转写",
    default_description="用户上传音频，公司完成语音转写与质检，并把转写文稿交付给用户。",
    positions=(
        PositionSpec(
            title="转写工程师",
            responsibility=(
                "根据公司标准作业流程，对用户上传的音频执行 ASR 转写，"
                "输出转写稿 Markdown 与分段 JSON，并报告时长、段数和产物路径。"
            ),
            system_prompt=_ASR_TRANSCRIBER_PROMPT,
            avatar="🎧",
            abilities=("音频转写", "ASR 调用", "时间轴整理"),
        ),
        PositionSpec(
            title="校对质检工程师",
            responsibility=(
                "独立核对音频转写稿的完整性、时间轴/说话人信息、格式与用户要求，"
                "按验收标准给出通过或需修改的结论及具体问题。"
            ),
            system_prompt=_ASR_QA_PROMPT,
            avatar="🔍",
            abilities=("质量验收", "转写核对", "问题清单"),
        ),
    ),
    playbook=_ASR_PLAYBOOK,
    acceptance=_ASR_ACCEPTANCE,
    files=(("tools/asr_transcribe.py", "asr_transcribe.py"),),
)

CUSTOM_TEMPLATE = CompanyTemplate(
    id=TEMPLATE_CUSTOM,
    title="自定义公司",
    default_name="",
    default_description="",
    positions=(),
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
    template: CompanyTemplate, name: str, description: str, positions_hired: list[dict],
) -> dict:
    return {
        "template": template.id,
        "title": template.title,
        "company_name": name,
        "mission": description,
        "playbook": template.playbook,
        "acceptance": list(template.acceptance),
        "handbook_path": "company/PLAYBOOK.md",
        "positions": positions_hired,
    }


def format_company_profile(profile: Optional[dict]) -> str:
    """把 company:profile 事实渲染成注入上下文的纯文本。"""
    if not isinstance(profile, dict) or not profile:
        return ""
    lines = ["【公司资料】"]
    if profile.get("company_name"):
        lines.append(f"公司名称：{profile['company_name']}")
    if profile.get("mission"):
        lines.append(f"业务范围：{profile['mission']}")
    playbook = str(profile.get("playbook") or "").strip()
    if playbook:
        lines.extend(["", playbook])
    acceptance = profile.get("acceptance") or []
    if acceptance:
        lines.append("")
        lines.append("验收标准：")
        for item in acceptance:
            lines.append(f"- {item}")
    return "\n".join(lines).strip()


async def _create_staff(pool: TalentPool, spec: PositionSpec) -> AgentProfile:
    return await pool.generate(
        system_prompt=spec.system_prompt,
        avatar=spec.avatar,
        abilities=list(spec.abilities),
        card_front=CardFront(
            title=spec.title,
            summary=spec.responsibility[:120],
            tags=list(spec.abilities),
        ),
        card_back=CardBack(
            notes="由公司业务模板根据岗位职责生成，可被 Leader 安排任务。",
            requires_tools=["file_read", "file_list", "shell_exec"],
        ),
        origin="template",
    )


async def seed_company_template(
    *,
    project_id: str,
    template_id: Optional[str],
    name: str,
    description: str,
    workspace_dir: Path,
    positions: PositionManager,
    pool: TalentPool,
    snapshot_db=None,
    blackboard_db=None,
) -> dict:
    """按公司模板写入工作区资料、创建岗位成员，并写入 company:profile 事实。"""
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

    # 2) 模板岗位与专属成员
    hired: list[dict] = []
    for spec in template.positions:
        created = await positions.create_position(
            project_id, spec.title, spec.responsibility, actor="system",
        )
        if not created.get("success"):
            raise RuntimeError(
                f"创建模板岗位失败（{spec.title}）：{created.get('error')}"
            )
        position_id = created["position"]["id"]
        profile = await _create_staff(pool, spec)
        if snapshot_db is not None:
            await save_agent_snapshot(snapshot_db, profile)
        result = await positions.hire_member(
            project_id, position_id, profile.id_card, actor="system",
        )
        if not result.get("success"):
            raise RuntimeError(
                f"招聘模板岗位成员失败（{spec.title}）：{result.get('error')}"
            )
        hired.append({
            "position_id": position_id,
            "position": spec.title,
            "id_card": profile.id_card,
            "name": profile.name,
        })

    # 3) 公司资料事实（供 Leader 与成员执行时注入上下文）
    profile = _profile_payload(template, name, resolved_description, hired)
    if blackboard_db is not None:
        board = Blackboard(project_id, blackboard_db)
        existing = await board.read(block="facts", key="company:profile")
        await board.write(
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
        "hired": hired,
        "company_profile": profile,
    }


async def load_company_profile(blackboard: Blackboard) -> Optional[dict]:
    """从黑板读取 company:profile 事实。"""
    try:
        rows = await blackboard.read(block="facts", key="company:profile")
        if not rows:
            return None
        detail = await blackboard.read_detail(rows[0]["id"])
        data = json.loads(detail.get("detail") or "{}")
        return data if isinstance(data, dict) else None
    except Exception:
        return None