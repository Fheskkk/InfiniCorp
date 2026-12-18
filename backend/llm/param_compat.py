"""上游模型不接受的可选请求参数：报错后去掉或改名重试，并记住这个模型的做法。

新一批模型（OpenAI 推理模型、部分 Claude 等）会拒绝平台默认带上的 temperature、
max_tokens 等可选参数并返回 400。做法与 LiteLLM 的 drop_params 一致：上游返回 400（或 422）
且错误说明里点名了我们发出的某个可选参数、并明确说“不支持/已弃用/只能设为某值”时，去掉它
（max_tokens 改名为 max_completion_tokens）后重试；重试成功才记住，同一个模型之后直接按这个
做法发请求，不再试错。

只处理“参数本身不被接受”：上下文超长、取值超出范围（如 top_p 必须在 (0, 1]）、笼统的
“参数有误”都不处理，因为去掉参数并不能解决，还会悄悄换成服务商默认值。

模型网关（容器内所有项目的请求都经过它）、宿主直连的 LLMClient 和「重新检测」共用这里的判断。
记忆只在当前进程内，保存 24 小时；网关重启或记忆过期后，第一次请求会多试 1 到 2 次。
网关内部为兼容而多发的请求不占用每日调用次数。
"""

import json
import re
import time
from typing import Any, Awaitable, Callable, Optional

# 我们可能发出、且去掉后上游会采用自己默认值的采样参数。
DROPPABLE = ("temperature", "top_p", "presence_penalty", "frequency_penalty")
# 一次请求最多调整几个参数；上游一次只点名一个参数，推理模型常常要连续调整两三个。
MAX_ADJUSTMENTS = 4
# 上游把参数校验错误报成 400，少数服务（FastAPI 系）报成 422。
ADJUSTABLE_STATUSES = (400, 422)
# 学到的做法保存多久；之后重新学习一次，避免服务商升级后一直沿用过时的限制。
REMEMBER_SECONDS = 24 * 3600

# 错误说明里表示“这个参数不被接受”的措辞（小写）。必须和参数名同时出现才处理。
_SUPPORT_PHRASES = (
    "unsupported", "not supported", "does not support", "doesn't support", "not support",
    "deprecated", "cannot both be specified", "may only be set", "only the default",
    "is allowed for this model", "or unset", "must be unset", "unrecognized request argument",
    "extra_forbidden", "extra inputs are not permitted", "不支持", "已弃用",
)
# 响应里回显用户请求的字段：不是错误说明，不能拿来判断是哪个参数被拒。
_ECHO_KEYS = frozenset({"input", "ctx", "url", "request", "body"})
_TEXT_LIMIT = 4000

# 调整方式：(参数名, 新参数名)；新参数名为 None 表示去掉该参数。
Adjustment = tuple[str, Optional[str]]

# (上游地址, 上游模型名) -> {参数名: (新参数名或 None, 学到的时间)}
_remembered: dict[tuple[str, str], dict[str, tuple[Optional[str], float]]] = {}
_clock: Callable[[], float] = time.monotonic


def _mentions(text: str, name: str) -> bool:
    """文字里是否出现完整的参数名；get_temperature、temperature_unit 不算。"""
    return re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", text) is not None


def model_key(base_url: str, model: str) -> tuple[str, str]:
    """记忆的键：同一个上游地址上的同一个模型。"""
    return (base_url.rstrip("/"), model)


def error_strings(body: str) -> list[str]:
    """取出错误响应里的说明文字片段（保留大小写）；跳过回显的请求内容，纯文本响应按原文处理。"""
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        text = (body or "").strip()
        return [text[:_TEXT_LIMIT]] if text else []
    parts: list[str] = []

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(node, str):
            parts.append(node)
        elif isinstance(node, dict):
            for key, value in node.items():
                if key not in _ECHO_KEYS:
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(data)
    return parts


def error_text(body: str) -> str:
    """错误说明的小写全文，用于判断；跳过回显的请求内容。"""
    return " ".join(error_strings(body))[:_TEXT_LIMIT].lower()


def apply_known(key: tuple[str, str], payload: dict) -> dict:
    """按已经记住的做法调整请求；只动请求里确实带着的参数，不修改传入的字典。"""
    rules = _remembered.get(key)
    if not rules:
        return payload
    now = _clock()
    for param in [p for p, (_, learned_at) in rules.items() if now - learned_at > REMEMBER_SECONDS]:
        del rules[param]
    if not rules:
        del _remembered[key]
        return payload
    adjusted = dict(payload)
    for param, (replacement, _) in rules.items():
        if param in adjusted:
            value = adjusted.pop(param)
            if replacement is not None:
                adjusted.setdefault(replacement, value)
    return adjusted


def next_adjustment(payload: dict, body: str) -> Optional[Adjustment]:
    """上游返回 400/422 时判断该怎么改请求；不是“参数不被接受”的错误返回 None。"""
    text = error_text(body)
    if not any(phrase in text for phrase in _SUPPORT_PHRASES):
        return None
    if (
        "max_tokens" in payload
        and "max_completion_tokens" not in payload
        and _mentions(text, "max_tokens")
        and _mentions(text, "max_completion_tokens")
    ):
        return ("max_tokens", "max_completion_tokens")
    for param in DROPPABLE:
        if param in payload and _mentions(text, param):
            return (param, None)
    return None


def adjust(payload: dict, adjustment: Adjustment) -> dict:
    """返回按 adjustment 改过的请求副本。"""
    param, replacement = adjustment
    adjusted = dict(payload)
    value = adjusted.pop(param, None)
    if replacement is not None and value is not None:
        adjusted[replacement] = value
    return adjusted


def remember(key: tuple[str, str], applied: list[Adjustment]) -> None:
    """记住已经验证过有效的调整，并打印一行说明便于排查。"""
    rules = _remembered.setdefault(key, {})
    now = _clock()
    for param, replacement in applied:
        known = rules.get(param)
        if known is None or known[0] != replacement:
            action = f"改用 {replacement}" if replacement else "去掉该参数"
            print(f"[模型参数兼容] {key[1]} 不接受 {param}，已{action}，之后的请求直接这样发送")
        rules[param] = (replacement, now)


def _forget_rejected_replacements(key: tuple[str, str], body: str) -> None:
    """已记住的改名被上游拒绝了（例如中转站换了后端）：忘掉它，下次重新学。"""
    rules = _remembered.get(key)
    if not rules:
        return
    text = error_text(body)
    for param, (replacement, _) in list(rules.items()):
        if replacement is not None and _mentions(text, replacement):
            del rules[param]
    if not rules:
        del _remembered[key]


def forget_all() -> None:
    """清空记忆（测试用）。"""
    _remembered.clear()


async def send_with_adjustments(
    send: Callable[[dict], Awaitable[Any]],
    key: tuple[str, str],
    payload: dict,
) -> Any:
    """发送请求；上游因某个可选参数返回 400/422 时去掉或改名重试，成功后记住；返回最终响应。

    send 接收请求体，返回 httpx 响应（流式请求的响应可以还没读取）。
    """
    current = apply_known(key, payload)
    from_memory = current is not payload
    applied: list[Adjustment] = []
    response = await send(current)
    while response.status_code in ADJUSTABLE_STATUSES and len(applied) < MAX_ADJUSTMENTS:
        body = (await response.aread()).decode("utf-8", errors="replace")
        adjustment = next_adjustment(current, body)
        if adjustment is None:
            if from_memory and not applied:
                _forget_rejected_replacements(key, body)
            break
        await response.aclose()
        current = adjust(current, adjustment)
        applied.append(adjustment)
        response = await send(current)
    if applied and 200 <= response.status_code < 300:
        remember(key, applied)
    return response
