"""公司面向用户回复的格式解析与完成汇报校验。

模型输出先落到黑板；黑板程序在协调步骤结束时用这里的规则解析四段回复
（理解 / 下一步 / 已安排 / 需要你决定）与 ``company-meta`` JSON 块。
"""

from __future__ import annotations

import json
import re
from typing import Optional

META_MARKER = "company-meta"
META_BLOCK_RE = re.compile(r"```company-meta\s*(\{.*?\})\s*```", re.S)
_LABELS = ("理解", "下一步", "已安排", "需要你决定")
_LABEL_RE = re.compile(
    r"^[ \t]*(?:[*#]+)?[ \t]*(理解|下一步|已安排|需要你决定)[ \t]*(?:[*#]+)?[ \t]*"
    r"[：:][ \t]*(.*)$",
    re.M,
)
REQUIRED_COMPLETION_FIELDS = ("done", "outputs", "unfinished", "task_stats")


def strip_reply_meta(text: Optional[str]) -> str:
    """去掉 ``company-meta`` 代码块（含流式输出中未闭合的标记前缀）。"""
    raw = text or ""
    match = META_BLOCK_RE.search(raw)
    if match:
        raw = raw[: match.start()]
    search_from = 0
    while True:
        index = raw.find("```", search_from)
        if index < 0:
            break
        tail = raw[index + 3:].lstrip()
        if tail.startswith(META_MARKER) or META_MARKER.startswith(tail):
            raw = raw[:index]
            break
        search_from = index + 3
    return raw.rstrip()


def validate_completion_report(report) -> Optional[str]:
    """完成汇报缺字段时返回错误文案；合法时返回 None。"""
    if not isinstance(report, dict):
        return "完成汇报必须是一个对象"
    missing = [key for key in REQUIRED_COMPLETION_FIELDS if key not in report]
    if missing:
        return "完成汇报缺少字段: " + ", ".join(missing)
    return None


def render_completion_report(report: dict) -> str:
    """把关闭公司的完成汇报渲染成用户可读的消息。"""
    outputs = report.get("outputs") or []
    unfinished = report.get("unfinished") or []
    stats = report.get("task_stats") or {}

    def _items(value):
        if isinstance(value, (list, tuple)):
            return "；".join(str(x) for x in value) if value else "无"
        return str(value) if value else "无"

    if isinstance(stats, dict):
        stats_text = "；".join(f"{k}={v}" for k, v in stats.items()) or "无"
    else:
        stats_text = str(stats) if stats else "无"

    return (
        "完成汇报：\n"
        f"做了什么：{report.get('done') or '无'}\n"
        f"产出：{_items(outputs)}\n"
        f"未完成：{_items(unfinished)}\n"
        f"任务统计：{stats_text}"
    )


def _as_list(value) -> list:
    """把模型可能给出的字符串 / null / 列表统一成列表。"""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text or text == "无":
            return []
        return [text]
    return [value]


def render_meta(meta: dict) -> str:
    """把结构化信息渲染成用户可读的四段文本。"""
    next_steps = meta.get("next_steps") or []
    assignments = meta.get("assignments") or []
    decisions = meta.get("decisions_needed") or []

    parts = [f"理解：{meta.get('understanding') or '无'}"]
    if next_steps:
        parts.append("下一步：" + "；".join(str(x) for x in next_steps))
    else:
        parts.append("下一步：无")
    if assignments:
        rendered = []
        for item in assignments:
            if isinstance(item, dict):
                prompt_key = item.get("prompt_key") or item.get("prompt") or ""
                task = item.get("task") or ""
                rendered.append(f"{prompt_key}：{task}".strip("："))
            else:
                rendered.append(str(item))
        parts.append("已安排：" + "；".join(rendered))
    else:
        parts.append("已安排：无")
    if decisions:
        parts.append("需要你决定：" + "；".join(str(x) for x in decisions))
    else:
        parts.append("需要你决定：无")
    return "\n".join(parts)


def parse_company_reply(raw: str) -> tuple[str, dict]:
    """从公司协调步骤的模型原始回复中拆出可见文本与四键 meta。

    优先读取 ```company-meta JSON 代码块；缺失或非法时退回按四段标签解析。
    返回的 meta 一定包含 understanding / next_steps / assignments /
    decisions_needed 四个键，可见文本也一定读得出这四项。
    """
    text = raw or ""
    meta: dict = {}

    matches = list(META_BLOCK_RE.finditer(text))
    if matches:
        block = matches[-1]
        try:
            parsed = json.loads(block.group(1))
            if isinstance(parsed, dict):
                meta = parsed
        except json.JSONDecodeError:
            pass
        text = (text[: block.start()] + text[block.end():]).strip()

    labels: dict[str, str] = {}
    for match in _LABEL_RE.finditer(text):
        label, value = match.group(1), match.group(2).strip()
        if label not in labels:
            labels[label] = value

    understanding = meta.get("understanding")
    if not isinstance(understanding, str) or not understanding.strip():
        understanding = labels.get("理解", "").strip()
    next_steps = meta.get("next_steps")
    if next_steps is None:
        next_steps = labels.get("下一步", "")
    assignments = meta.get("assignments")
    if assignments is None:
        assignments = labels.get("已安排", "")
    decisions = meta.get("decisions_needed")
    if decisions is None:
        decisions = labels.get("需要你决定", "")

    normalized = {
        "understanding": (
            understanding.strip()
            if isinstance(understanding, str)
            else (str(understanding) if understanding else "无")
        ),
        "next_steps": [str(x) for x in _as_list(next_steps)],
        "assignments": _as_list(assignments),
        "decisions_needed": [str(x) for x in _as_list(decisions)],
    }
    normalized["understanding"] = normalized["understanding"] or "无"

    missing = [label for label in _LABELS if label not in labels]
    if missing or not text.strip():
        rendered = render_meta(normalized)
        text = f"{text}\n\n{rendered}".strip() if text.strip() else rendered

    return text, normalized
