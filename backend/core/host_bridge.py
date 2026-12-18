"""容器项目访问宿主受控接口的客户端。

项目容器不直接读写全局人才库；候选人查询、档案读取与创造者请求都通过宿主
`/internal/host/*` 接口完成，使用项目宿主桥令牌鉴权（与模型网关令牌分开）。
连接地址与令牌来自项目目录下的运行时私有配置，不进入容器环境变量。
"""

import os
from typing import Optional

import httpx

from backend.core.runtime_config import RuntimeConfigError, load_runtime_config


def host_api_url(default: str = "http://host.docker.internal:8800") -> str:
    """宿主受控接口地址的唯一读取点；容器管理器写运行时配置时使用。"""
    return os.getenv("INFINICORP_HOST_API", default)


def _runtime_host_connection() -> tuple[str, str]:
    try:
        config = load_runtime_config()
    except RuntimeConfigError:
        return "", ""
    return (
        str(config.get("host_api_url") or "").rstrip("/"),
        str(config.get("host_bridge_token") or ""),
    )


class HostBridgeError(RuntimeError):
    """宿主受控接口不可用或返回错误。"""

    def __init__(self, message: str, status_code: int = 0):
        super().__init__(message)
        self.status_code = status_code


class HostBridgeClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ):
        runtime_url, runtime_token = ("", "")
        if base_url is None or token is None:
            runtime_url, runtime_token = _runtime_host_connection()
        if base_url is None:
            base_url = runtime_url or host_api_url(default="")
        self.base_url = base_url.rstrip("/")
        self.token = token if token is not None else runtime_token
        self._http = http_client

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def _require_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(base_url=self.base_url, timeout=30.0)
        return self._http

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        if not self.base_url:
            raise HostBridgeError("宿主接口地址未配置")
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = await self._require_http().request(
                method, path, headers=headers, **kwargs
            )
        except httpx.HTTPError as e:
            raise HostBridgeError(f"宿主接口不可用: {e}")
        if response.status_code >= 400:
            message = response.text[:500]
            try:
                body = response.json()
                message = body.get("detail") or body.get("error") or message
            except ValueError:
                pass
            raise HostBridgeError(str(message), response.status_code)
        try:
            return response.json()
        except ValueError:
            raise HostBridgeError("宿主接口返回了非 JSON 内容")

    async def list_talent(self, keyword: str = "") -> list[dict]:
        data = await self._request(
            "GET", "/internal/host/talent", params={"keyword": keyword}
        )
        return list(data.get("agents") or [])

    async def get_talent(self, id_card: str) -> Optional[dict]:
        try:
            data = await self._request(
                "GET", f"/internal/host/talent/{id_card}"
            )
        except HostBridgeError as e:
            if e.status_code == 404:
                return None
            raise
        return data.get("profile")

    async def creator_request(
        self,
        responsibility: str,
        capabilities: list[str],
        name: Optional[str] = None,
    ) -> dict:
        return await self._request(
            "POST",
            "/internal/host/creator-request",
            json={
                "responsibility": responsibility,
                "capabilities": capabilities,
                "name": name,
            },
        )

    async def aclose(self):
        if self._http is not None:
            await self._http.aclose()
            self._http = None
