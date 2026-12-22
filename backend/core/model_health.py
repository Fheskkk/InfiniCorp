"""模型可用性状态：记录最近一次模型调用是否成功，供页面顶部提示使用。

写入方是模型网关（项目容器的所有模型请求都经过它）和「重新检测」接口；读取方是
用户 REST 接口。两者在不同进程里，所以状态放在数据目录下的一个小 JSON 文件里，
原子替换写入。它只是提示信息：文件丢失或损坏时按“未知”处理，写入失败只打印告警，
都不会影响模型请求本身。

上游返回的任何非 2xx 响应都算失败，并归入下面某一类。需要用户处理的类别（额度用完、
模型不可用、密钥无效、模型不接受平台的调用参数）出现一次就提示；其余类别（限流、上游故障、
请求被拒）要持续一段时间没有成功才提示，避免单次抖动或某一条超长请求就报警。任意一次成功
即恢复。
"""

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

import httpx

from backend.core.model_config import ModelConfigError, load_config, resolve_model
from backend.db.database import DATA_ROOT
from backend.llm import param_compat

HEALTH_FILENAME = "model_health.json"

# 需要用户处理的失败：出现一次就提示，也不会自己恢复，所以不值得重试。
# 其余（限流、上游故障）是暂时的：失败持续一段时间才提示。
CATEGORIES: dict[str, dict[str, Any]] = {
    "quota_exhausted": {
        "title": "模型额度已用完",
        "advice": "请到模型服务商处充值或调高限额，也可以在「智能体模型」里换一个可用的渠道或密钥。",
        "action_required": True,
    },
    "model_unavailable": {
        "title": "当前模型不可用",
        "advice": (
            "模型可能已下架、模型名或接口地址有误，或这个密钥无权使用它。"
            "请在「智能体模型」里检查渠道和模型。"
        ),
        "action_required": True,
    },
    "auth_failed": {
        "title": "API 密钥无效或没有权限",
        "advice": "请在「智能体模型」里检查并更新这个渠道的密钥。",
        "action_required": True,
    },
    "request_unsupported": {
        "title": "模型不接受当前的调用参数",
        "advice": (
            "这个模型和平台的调用方式不兼容（上游的说明见下）。"
            "请在「智能体模型」里换一个模型，或联系开发者适配。"
        ),
        "action_required": True,
    },
    "request_rejected": {
        "title": "模型拒绝了请求",
        "advice": "上游连续拒绝了请求（上游的说明见下）。请检查「智能体模型」里的渠道和模型是否填对。",
        "action_required": False,
    },
    "rate_limited": {
        "title": "模型服务正在限流",
        "advice": "请求太频繁，稍后会再次尝试；持续出现时请换渠道或降低使用频率。",
        "action_required": False,
    },
    "upstream_unavailable": {
        "title": "模型服务暂时无法访问",
        "advice": "上游服务报错或网络不通，稍后会再次尝试；持续出现时请检查渠道的接口地址和网络。",
        "action_required": False,
    },
}

# 暂时性失败从第一次到最近一次至少持续这么久才提示，避免一次抖动就报警。
TRANSIENT_VISIBLE_SECONDS = 120
DETAIL_LIMIT = 400
PROBE_TIMEOUT_SECONDS = 20.0

KEY_PROBLEM_DETAIL = "API 密钥里含有无法发送的字符（例如中文标点或换行），请在「智能体模型」里重新填写密钥"

# 「重新检测」调用上游用的传输层；测试注入假上游，生产保持 None。
PROBE_TRANSPORT: Optional[httpx.AsyncBaseTransport] = None

_QUOTA_CODES = (
    "insufficient_quota", "quota_exhausted", "insufficient_balance",
    "balance_insufficient", "insufficient_funds", "billing", "payment_required",
    "arrearage",
)
_QUOTA_TEXTS = (
    "insufficient quota", "insufficient balance", "insufficient credit",
    "insufficient funds", "out of credits", "credit balance is too low",
    "used all available credits", "monthly spending limit",
    "余额不足", "余额已用尽", "额度已用完", "额度用完", "额度不足", "额度已耗尽", "欠费",
)
_MODEL_CODES = (
    "model_not_found", "model_not_exist", "model_not_supported",
    "model_not_available", "invalid_model", "unsupported_model",
)
_MODEL_TEXTS = (
    "not found", "does not exist", "doesn't exist", "not exist", "not supported",
    "unsupported", "not available", "no available", "no access", "not allowed",
    "decommissioned", "deprecated", "offline", "invalid model", "not a valid model",
    "不存在", "不支持", "已下架", "未找到", "无权", "无可用",
)
_AUTH_CODES = ("invalid_api_key", "invalid_api_token", "authentication_error", "api_key_invalid")
_AUTH_TEXTS = (
    "api key not valid", "invalid api key", "incorrect api key", "invalid_api_key",
    "invalid token", "无效的令牌", "密钥无效", "密钥错误",
)
_PARAM_WORDS = (
    "temperature", "top_p", "max_tokens", "parameter", "argument", "tools",
    "tool_choice", "response_format", "参数",
)
_UNSUPPORTED_TEXTS = (
    "unsupported", "not support", "does not support", "doesn't support", "deprecated",
    "cannot be specified", "unknown parameter", "unrecognized request argument", "不支持",
)
_BEARER_PATTERN = re.compile(r"(?i)bearer\s+\S+")
_KEY_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_\-*]{6,}")
# 连续 32 位以上、不含连字符/下划线/点的字母数字串，常见于密钥；带连字符的多半是模型名或请求号，保留。
_LONG_TOKEN_PATTERN = re.compile(r"(?<![A-Za-z0-9_\-.])[A-Za-z0-9]{32,}(?![A-Za-z0-9_\-.])")


def health_path(data_root: Optional[Path] = None) -> Path:
    root = Path(data_root) if data_root is not None else DATA_ROOT
    return root / HEALTH_FILENAME


def is_permanent(category: Optional[str]) -> bool:
    """需要用户处理、重试也不会好的失败；网关据此告诉调用方不要重试。"""
    return bool(category and CATEGORIES.get(category, {}).get("action_required"))


def scrub(text: str, secrets: Iterable[str] = ()) -> str:
    """去掉文本里可能出现的密钥，再截断；状态接口没有鉴权，不能带出密钥。"""
    # 上游偶尔会返回被截断的表情符号（孤立代理字符），写文件时会报错，先替换掉。
    result = (text or "").encode("utf-8", "replace").decode("utf-8")
    for secret in secrets:
        if secret and len(secret) >= 6:
            result = result.replace(secret, "***")
    result = _BEARER_PATTERN.sub("Bearer ***", result)
    result = _KEY_PATTERN.sub("sk-***", result)
    result = _LONG_TOKEN_PATTERN.sub(
        lambda m: "***" if (
            any(c.isdigit() for c in m.group(0)) and any(c.isalpha() for c in m.group(0))
        ) else m.group(0),
        result,
    )
    result = result.strip()
    return result if len(result) <= DETAIL_LIMIT else result[:DETAIL_LIMIT] + "…"


def _first_text(value: Any) -> str:
    """取一个字段里的说明文字：字符串直接用，pydantic 风格的列表取每项的 msg。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(
            str(item.get("msg") or item.get("message") or "")
            for item in value if isinstance(item, dict)
        ).strip()
    return ""


def _error_fields(body: str) -> tuple[str, str, str]:
    """返回 (错误码与类型，小写)、(说明全文，小写，用于判断)、(用于展示的说明，原文)。

    说明文字跳过响应里回显的请求内容（如 pydantic 的 input），避免把用户的对话
    写进状态文件、带到没有鉴权的接口和页面横幅里。
    """
    strings = param_compat.error_strings(body)
    full_text = " ".join(strings)
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]  # Gemini 兼容接口把错误包在数组里
    codes: list[Any] = []
    display = ""
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            codes += [error.get("code"), error.get("type")]
            display = _first_text(error.get("message"))
        elif isinstance(error, str):
            display = error
        codes += [data.get("code"), data.get("type")]
        display = display or _first_text(data.get("message")) or _first_text(data.get("detail"))
    code_text = " ".join(str(item).lower() for item in codes if item)
    return code_text, full_text.lower(), display or full_text


def classify(status_code: int, body: str) -> tuple[Optional[str], str]:
    """把上游失败响应归类，返回 (类别, 上游消息原文)；2xx 不是失败，返回 None。"""
    if 200 <= status_code < 300:
        return None, ""
    code, message, original = _error_fields(body)
    if (
        status_code == 402
        or any(item in code for item in _QUOTA_CODES)
        or any(item in message for item in _QUOTA_TEXTS)
    ):
        return "quota_exhausted", original
    if (
        status_code == 404
        or 300 <= status_code < 400
        or any(item in code for item in _MODEL_CODES)
    ):
        return "model_unavailable", original
    if status_code in (400, 422) and (
        any(word in message for word in _PARAM_WORDS)
        and any(text in message for text in _UNSUPPORTED_TEXTS)
    ):
        return "request_unsupported", original
    if status_code in (400, 403, 503) and (
        ("model" in message or "模型" in message)
        and any(item in message for item in _MODEL_TEXTS)
    ):
        return "model_unavailable", original
    if status_code in (400, 401, 403) and (
        any(item in code for item in _AUTH_CODES)
        or any(item in message for item in _AUTH_TEXTS)
    ):
        return "auth_failed", original
    if status_code in (401, 403):
        return "auth_failed", original
    if status_code == 429:
        return "rate_limited", original
    if status_code == 408 or status_code >= 500:
        return "upstream_unavailable", original
    if 400 <= status_code < 500:
        return "request_rejected", original
    return None, original


def _now() -> datetime:
    # 带时区偏移：网关、主服务和浏览器可能不在同一个时区设置下。
    return datetime.now().astimezone()


def _read(data_root: Optional[Path]) -> dict:
    try:
        data = json.loads(health_path(data_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data_root: Optional[Path], state: dict) -> None:
    path = health_path(data_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".model-health-", suffix=".tmp", dir=str(path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except (OSError, ValueError, TypeError) as exc:
        print(f"[模型状态] 写入失败（不影响模型请求）: {exc}")


def reset(data_root: Optional[Path] = None) -> None:
    """清除已记录的状态；例如渠道已被删光时，旧的失败记录不再有意义。"""
    try:
        health_path(data_root).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"[模型状态] 清除失败（不影响模型请求）: {exc}")


def record_success(data_root: Optional[Path] = None) -> None:
    """一次模型请求成功：状态回到正常。已经是正常时不重复写文件。"""
    if _read(data_root).get("status") == "ok":
        return
    _write(data_root, {"status": "ok", "last_ok_at": _now().isoformat(timespec="seconds")})


def record_failure(
    category: str,
    detail: str,
    *,
    status_code: Optional[int] = None,
    model: str = "",
    channel: str = "",
    project_id: str = "",
    data_root: Optional[Path] = None,
    confirmed: bool = False,
) -> None:
    """记录一次与模型可用性有关的失败；连续失败时保留第一次失败的时间。

    confirmed 表示这次失败来自用户主动点击的「重新检测」：用户正在看结果，
    不需要再等持续两分钟才提示，并且在恢复前一直保持提示。
    """
    previous = _read(data_root)
    failing = previous.get("status") == "failing"
    stamp = _now().isoformat(timespec="seconds")
    _write(data_root, {
        "status": "failing",
        "category": category,
        "detail": detail,
        "status_code": status_code,
        "model": model,
        "channel": channel,
        "project_id": project_id,
        "since": previous.get("since") if failing else stamp,
        "last_error_at": stamp,
        "confirmed": confirmed or (failing and bool(previous.get("confirmed"))),
    })


def observe(
    status_code: int,
    body: str,
    *,
    secrets: Iterable[str] = (),
    model: str = "",
    channel: str = "",
    project_id: str = "",
    data_root: Optional[Path] = None,
    confirmed: bool = False,
) -> Optional[str]:
    """根据上游响应更新状态；返回本次失败的类别，成功时返回 None。记录状态出任何错都不影响请求。"""
    category, original = classify(status_code, body)
    try:
        if category is None:
            record_success(data_root)
        else:
            record_failure(
                category, scrub(original, secrets), status_code=status_code,
                model=model, channel=channel, project_id=project_id, data_root=data_root,
                confirmed=confirmed,
            )
    except Exception as exc:  # 状态只是提示信息，不能让它拖垮模型请求
        print(f"[模型状态] 记录失败（不影响模型请求）: {exc}")
    return category


def observe_transport_error(
    exc: Exception,
    *,
    secrets: Iterable[str] = (),
    model: str = "",
    channel: str = "",
    project_id: str = "",
    data_root: Optional[Path] = None,
    confirmed: bool = False,
) -> str:
    """连不上上游（超时、DNS、连接被拒等）：记为上游不可用。"""
    reason = type(exc).__name__ + (f"：{exc}" if str(exc) else "")
    try:
        record_failure(
            "upstream_unavailable", scrub(f"无法连接模型服务（{reason}）", secrets),
            model=model, channel=channel, project_id=project_id, data_root=data_root,
            confirmed=confirmed,
        )
    except Exception as err:
        print(f"[模型状态] 记录失败（不影响模型请求）: {err}")
    return "upstream_unavailable"


def _span_seconds(state: dict) -> float:
    try:
        start = datetime.fromisoformat(state["since"])
        end = datetime.fromisoformat(state["last_error_at"])
    except (KeyError, TypeError, ValueError):
        return 0.0
    if start.tzinfo is None or end.tzinfo is None:
        return 0.0
    return max(0.0, (end - start).total_seconds())


def snapshot(data_root: Optional[Path] = None) -> dict:
    """给页面用的当前状态；visible 为 True 时前端显示顶部提示。"""
    state = _read(data_root)
    status = state.get("status") if state.get("status") in ("ok", "failing") else "unknown"
    result: dict[str, Any] = {
        "status": status, "visible": False, "severity": None, "category": None,
        "title": "", "advice": "", "detail": "", "status_code": None,
        "model": "", "channel": "", "since": None, "last_error_at": None,
    }
    if status != "failing":
        return result
    category = state.get("category")
    meta = CATEGORIES.get(category) or CATEGORIES["upstream_unavailable"]
    action_required = bool(meta["action_required"])
    result.update({
        "visible": (
            action_required
            or bool(state.get("confirmed"))
            or _span_seconds(state) >= TRANSIENT_VISIBLE_SECONDS
        ),
        "severity": "error" if action_required else "warning",
        "category": category if category in CATEGORIES else "upstream_unavailable",
        "title": meta["title"],
        "advice": meta["advice"],
        "detail": str(state.get("detail") or ""),
        "status_code": state.get("status_code"),
        "model": str(state.get("model") or ""),
        "channel": str(state.get("channel") or ""),
        "since": state.get("since"),
        "last_error_at": state.get("last_error_at"),
    })
    return result


async def probe(
    config_path: Optional[Path] = None, data_root: Optional[Path] = None,
) -> dict:
    """向当前默认模型发一条最小请求并更新状态，供页面上的「重新检测」使用。"""
    try:
        resolved = resolve_model(load_config(config_path), None)
    except ModelConfigError as exc:
        # 没有可检测的模型：旧的失败记录对应的渠道已经不在了，清掉；
        # “尚未配置智能体模型”由页面上另一条提示负责。
        reset(data_root)
        return {**snapshot(data_root), "checked": False, "error": str(exc)}
    api_key = resolved.channel.api_key
    context = {
        "secrets": [api_key], "model": resolved.model.model,
        "channel": resolved.channel.name, "project_id": "", "data_root": data_root,
        "confirmed": True,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = f"{resolved.channel.base_url.rstrip('/')}/chat/completions"
    # 请求形状与 LLMClient.chat_with_tools 保持一致（带工具定义和 temperature），
    # 这样“模型不接受平台的调用方式”也能被检测出来，而不是一条简单对话就显示正常。
    payload = {
        "model": resolved.model.model,
        "messages": [{"role": "user", "content": "ping"}],
        "tools": [{
            "type": "function",
            "function": {
                "name": "ping", "description": "连通性检测",
                "parameters": {"type": "object", "properties": {}},
            },
        }],
        "temperature": 0.7,
        "max_tokens": 16,
    }
    key = param_compat.model_key(resolved.channel.base_url, resolved.model.model)
    try:
        async with httpx.AsyncClient(
            transport=PROBE_TRANSPORT, timeout=PROBE_TIMEOUT_SECONDS,
        ) as client:
            async def send(current: dict) -> httpx.Response:
                return await client.post(url, json=current, headers=headers)

            # 与网关一致：因 temperature 等可选参数被拒时自动调整，检测结果才和真实调用一致。
            response = await param_compat.send_with_adjustments(send, key, payload)
    except (UnicodeError, httpx.LocalProtocolError):
        # 密钥里混入了中文标点、换行等，请求头生成不了：和网关一样直接指出
        record_failure(
            "auth_failed", KEY_PROBLEM_DETAIL, model=context["model"],
            channel=context["channel"], data_root=data_root, confirmed=True,
        )
    except Exception as exc:
        observe_transport_error(exc, **context)
    else:
        observe(response.status_code, response.text, **context)
    return {**snapshot(data_root), "checked": True}
