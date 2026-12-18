"""项目容器运行时私有配置：模型网关与宿主受控接口的连接信息。

宿主把这份配置写在项目目录下（容器挂载点内、但不在工作区目录里），供项目服务
进程读取；它不进入容器环境变量，也不传给 shell_exec 和产品进程。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from backend.core.model_config import DEFAULT_MODEL_ALIAS

RUNTIME_CONFIG_FILENAME = ".infinicorp-runtime.json"
RUNTIME_CONFIG_ENV = "INFINICORP_RUNTIME_CONFIG"
CONTAINER_PROJECT_DIR = Path("/infinicorp")

# 平台模型和宿主内部接口的环境变量不向容器内命令/产品继承。
PLATFORM_ENV_KEYS = frozenset({
    "LLM_API_BASE",
    "LLM_API_KEY",
    "LLM_MODEL",
    "INFINICORP_HOST_API",
    "INFINICORP_RUNTIME_CONFIG",
    "INFINICORP_CONFIG_PATH",
})

_REQUIRED_FIELDS = (
    "project_id",
    "model_gateway_url",
    "model_gateway_token",
    "model_alias",
    "host_api_url",
    "host_bridge_token",
)


class RuntimeConfigError(RuntimeError):
    """项目容器运行时配置不可用。"""


def runtime_config_path() -> Path:
    """容器内运行时配置路径；测试可经 INFINICORP_RUNTIME_CONFIG 覆盖。"""
    override = os.getenv(RUNTIME_CONFIG_ENV, "").strip()
    if override:
        return Path(override)
    return CONTAINER_PROJECT_DIR / RUNTIME_CONFIG_FILENAME


def write_runtime_config(
    project_dir: Path,
    *,
    project_id: str,
    model_gateway_url: str,
    model_gateway_token: str,
    model_alias: str = DEFAULT_MODEL_ALIAS,
    host_api_url: str,
    host_bridge_token: str,
) -> Path:
    """原子写入项目运行时配置；文件权限 0600，目录保持 0700。"""
    directory = Path(project_dir)
    try:
        created = not directory.exists()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if created:
            os.chmod(directory, 0o700)
    except OSError as exc:
        raise RuntimeConfigError(f"无法创建项目目录 {directory}：{exc}") from exc

    payload = {
        "version": 1,
        "project_id": project_id,
        "model_gateway_url": model_gateway_url,
        "model_gateway_token": model_gateway_token,
        "model_alias": model_alias or DEFAULT_MODEL_ALIAS,
        "host_api_url": host_api_url,
        "host_bridge_token": host_bridge_token,
    }
    target = directory / RUNTIME_CONFIG_FILENAME
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=".runtime-", suffix=".tmp", dir=str(directory)
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
            os.chmod(target, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise RuntimeConfigError(f"无法写入运行时配置 {target}：{exc}") from exc
    return target


def load_runtime_config(path: Optional[Path] = None) -> dict:
    """读取并校验运行时配置；缺失或格式不对时给出明确错误。"""
    target = Path(path) if path is not None else runtime_config_path()
    if not target.is_file():
        raise RuntimeConfigError(f"项目运行时配置不存在：{target}")
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeConfigError(f"无法读取项目运行时配置 {target}：{exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeConfigError(
            f"项目运行时配置不是合法 JSON（{target}）：{exc.msg}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeConfigError(f"项目运行时配置格式不正确（{target}）")
    missing = [key for key in _REQUIRED_FIELDS if not str(data.get(key, "")).strip()]
    if missing:
        raise RuntimeConfigError(
            f"项目运行时配置缺少字段（{target}）：{', '.join(missing)}"
        )
    if data.get("version") != 1:
        raise RuntimeConfigError(f"不支持的项目运行时配置版本：{data.get('version')}")
    return data


def safe_child_env(extra: Optional[dict] = None) -> dict:
    """给容器内命令和产品进程使用的基础环境：去掉平台模型与内部接口变量。"""
    env = {
        key: value for key, value in os.environ.items()
        if key not in PLATFORM_ENV_KEYS
    }
    if extra:
        env.update({str(key): str(value) for key, value in extra.items()})
    return env
