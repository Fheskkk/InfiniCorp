"""项目模型网关：令牌鉴权、项目预算计数与上游转发。

项目容器只持有自己的网关地址与项目令牌；宿主全局模型密钥只在宿主进程内使用。
网关是独立 FastAPI 应用，不挂载到用户 REST 路由表。
"""

import hashlib
import hmac
import os
import secrets
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from backend.core import model_health
from backend.core.leader_budget import BudgetExhaustedError, LeaderBudget
from backend.core.model_config import (
    ModelConfigError,
    load_config as load_model_config,
    resolve_model,
)
from backend.db.database import DATA_ROOT, get_db
from backend.llm import param_compat

GATEWAY_HOST = "0.0.0.0"
GATEWAY_PORT = 8890
GATEWAY_URL = f"http://host.docker.internal:{GATEWAY_PORT}/v1"
SECRET_NAME = "model_gateway_secret"


def load_token_secret(data_root: Optional[Path] = None) -> bytes:
    """读取或首次生成宿主令牌密钥；新文件权限 0600。"""
    root = Path(data_root) if data_root is not None else DATA_ROOT
    root.mkdir(parents=True, exist_ok=True)
    path = root / SECRET_NAME
    if path.is_file():
        return path.read_bytes()
    value = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(value)
    return value


def project_token(project_id: str, secret: bytes) -> str:
    """项目模型网关令牌；只用于项目运行时访问宿主模型网关。"""
    return hmac.new(secret, project_id.encode("utf-8"), hashlib.sha256).hexdigest()


def host_bridge_token(project_id: str, secret: bytes) -> str:
    """项目宿主桥令牌；与模型网关令牌分开，不能互相替代。"""
    return hmac.new(
        secret, f"host:{project_id}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _error(
    status: int, message: str, error_type: str, headers: Optional[dict] = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": error_type}},
        headers=headers,
    )


def _redact(content: bytes, secrets) -> bytes:
    """错误响应转给项目容器之前，去掉里面回显的宿主 API 密钥（容器内的智能体不该看到它）。"""
    for secret in secrets:
        if secret and len(secret) >= 6:
            content = content.replace(secret.encode("utf-8"), b"***")
    return content


def _upstream_response(
    status: int, content: bytes, media_type: Optional[str], context: dict,
) -> Response:
    """原样转回上游响应，同时更新模型可用性状态。

    额度用完、模型不可用、密钥无效这类不会自己恢复的失败，加上 x-should-retry: false，
    OpenAI SDK 看到后不再重试（否则同一次调用会多发 2 次请求，白白占用调用次数）。
    """
    category = model_health.observe(
        status, content.decode("utf-8", errors="replace"), **context
    )
    if status >= 400:
        content = _redact(content, context["secrets"])
    headers = {"x-should-retry": "false"} if model_health.is_permanent(category) else None
    return Response(
        content=content, status_code=status, media_type=media_type, headers=headers,
    )


def create_model_gateway_app(
    data_root: Optional[Path] = None,
    *,
    db=None,
    config_path: Optional[Path] = None,
    http_transport: Optional[httpx.AsyncBaseTransport] = None,
) -> FastAPI:
    target_config = Path(config_path) if config_path is not None else None
    secret = load_token_secret(data_root)
    health_root = Path(data_root) if data_root is not None else DATA_ROOT
    app = FastAPI(title="InfiniCorp Model Gateway", docs_url=None, redoc_url=None)

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        authorization = request.headers.get("authorization", "")
        token = (
            authorization[len("Bearer "):].strip()
            if authorization.startswith("Bearer ") else ""
        )
        database = db if db is not None else await get_db()
        rows = await database.fetch_all("SELECT id FROM projects")
        project_id = next(
            (
                row["id"] for row in rows
                if hmac.compare_digest(project_token(row["id"], secret), token)
            ),
            None,
        )
        if project_id is None:
            return _error(401, "项目令牌无效", "invalid_project_token")

        try:
            body = await request.json()
        except ValueError:
            return _error(400, "请求体必须是 JSON", "invalid_request")
        if not isinstance(body, dict):
            return _error(400, "请求体必须是 JSON 对象", "invalid_request")

        try:
            config = load_model_config(target_config)
        except ModelConfigError as e:
            return _error(500, str(e), "model_config_error")
        try:
            resolved = resolve_model(config, body.get("model"))
        except ModelConfigError as e:
            return _error(400, str(e), "model_not_configured")

        budget = LeaderBudget(database, project_id)
        try:
            await budget.try_consume()
        except BudgetExhaustedError as e:
            return _error(
                429,
                f"今日模型调用次数已达上限（{e.used}/{e.limit}）",
                "budget_exhausted",
                headers={"x-should-retry": "false"},
            )

        payload = dict(body)
        payload["model"] = resolved.model.model
        headers = {"Content-Type": "application/json"}
        if resolved.channel.api_key:
            headers["Authorization"] = f"Bearer {resolved.channel.api_key}"
        base = resolved.channel.base_url.rstrip("/")
        target = f"{base}/chat/completions"
        health_context = {
            "secrets": [resolved.channel.api_key],
            "model": resolved.model.model,
            "channel": resolved.channel.name,
            "project_id": project_id,
            "data_root": health_root,
        }
        compat_key = param_compat.model_key(resolved.channel.base_url, resolved.model.model)
        stream = bool(payload.get("stream"))
        client = httpx.AsyncClient(transport=http_transport, timeout=120.0)

        async def send(current: dict) -> httpx.Response:
            upstream_request = client.build_request(
                "POST", target, json=current, headers=headers
            )
            return await client.send(upstream_request, stream=stream)

        try:
            # 上游因 temperature 等可选参数返回 400 时，自动去掉该参数重试并记住。
            upstream = await param_compat.send_with_adjustments(send, compat_key, payload)
            if stream and 200 <= upstream.status_code < 300:
                model_health.record_success(health_root)

                async def relay():
                    try:
                        # 转回解压后的内容：上游若压缩了流，这里不转发 Content-Encoding。
                        async for chunk in upstream.aiter_bytes():
                            yield chunk
                    finally:
                        await upstream.aclose()
                        await client.aclose()

                return StreamingResponse(
                    relay(),
                    status_code=upstream.status_code,
                    media_type=upstream.headers.get("content-type"),
                )
            # 非流式响应，以及流式请求的错误响应：体积小，读完再转回，
            # 才能判断失败原因并更新状态。
            content = await upstream.aread()
            await upstream.aclose()
            await client.aclose()
            return _upstream_response(
                upstream.status_code, content,
                upstream.headers.get("content-type"), health_context,
            )
        except (httpx.LocalProtocolError, UnicodeError) as e:
            await client.aclose()
            if isinstance(e, UnicodeError) and getattr(e, "encoding", "") != "ascii":
                # 请求内容本身无法编码（例如被截断的表情符号），与密钥和模型都无关。
                return _error(
                    400, "请求内容里含有无法编码的字符", "invalid_request",
                    headers={"x-should-retry": "false"},
                )
            # 密钥里混入了中文标点、换行等，请求头生成不了；错误里不带出密钥本身。
            model_health.record_failure(
                "auth_failed", model_health.KEY_PROBLEM_DETAIL,
                model=resolved.model.model, channel=resolved.channel.name,
                project_id=project_id, data_root=health_root,
            )
            return _error(
                502, "API 密钥里含有无法发送的字符，请在「智能体模型」里重新填写",
                "invalid_api_key", headers={"x-should-retry": "false"},
            )
        except httpx.HTTPError as e:
            await client.aclose()
            model_health.observe_transport_error(e, **health_context)
            reason = model_health.scrub(str(e), health_context["secrets"])
            return _error(502, f"上游模型请求失败: {reason}", "upstream_error")
        except Exception as e:
            # 其余意外错误：也要关掉连接、留下状态，并告诉调用方不要重试。
            await client.aclose()
            model_health.observe_transport_error(e, **health_context)
            reason = model_health.scrub(str(e), health_context["secrets"])
            return _error(
                502, f"网关处理上游请求时出错: {reason}", "gateway_error",
                headers={"x-should-retry": "false"},
            )

    return app