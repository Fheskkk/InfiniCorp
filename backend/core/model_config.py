"""用户级模型渠道配置：默认保存到 ~/.infinicorp/config.json。

配置只由宿主进程读写；项目容器仍然只拿到网关地址与项目令牌。
渠道名称允许中文，内部一律通过 ASCII 标识（id）引用，不按名称查找或生成路径。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

CONFIG_DIRNAME = ".infinicorp"
CONFIG_FILENAME = "config.json"
CONFIG_VERSION = 1
CONFIG_PATH_ENV = "INFINICORP_CONFIG_PATH"
DEFAULT_MODEL_ALIAS = "default"

_LOCK = threading.RLock()


class ModelConfigError(RuntimeError):
    """模型配置不可用：文件损坏、校验失败或尚未配置模型。"""


def config_path() -> Path:
    """用户模型配置路径；可用 INFINICORP_CONFIG_PATH 覆盖。"""
    override = os.getenv(CONFIG_PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / CONFIG_DIRNAME / CONFIG_FILENAME


def _required_text(value: str, label: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError(f"{label}不能为空")
    if len(text) > 200:
        raise ValueError(f"{label}不能超过 200 个字符")
    return text


class ModelEntry(BaseModel):
    """一个可选的模型：id 是内部标识，name 用于界面显示，model 是上游模型名。"""

    id: str = ""
    name: str
    model: str

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _required_text(value, "模型名称")

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str) -> str:
        return _required_text(value, "上游模型标识")


class ChannelEntry(BaseModel):
    """模型渠道：一个 OpenAI 兼容端点及其 API 密钥。"""

    id: str = ""
    name: str
    base_url: str
    api_key: str = ""
    models: list[ModelEntry] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _required_text(value, "渠道名称")

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        text = (value or "").strip().rstrip("/")
        parsed = urlparse(text)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("接口地址必须是 http:// 或 https:// 开头的完整 URL")
        return text

    @field_validator("api_key")
    @classmethod
    def _strip_api_key(cls, value: str) -> str:
        return (value or "").strip()


class ModelConfig(BaseModel):
    """模型配置根对象。初始为空，不预置任何渠道或默认模型。"""

    version: int = CONFIG_VERSION
    default_model: Optional[str] = None
    channels: list[ChannelEntry] = Field(default_factory=list)

    @field_validator("default_model", mode="before")
    @classmethod
    def _normalize_default_model(cls, value):
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @model_validator(mode="after")
    def _validate_shape(self) -> "ModelConfig":
        if self.version != CONFIG_VERSION:
            raise ValueError(f"不支持的配置版本：{self.version}")
        channel_ids = [channel.id for channel in self.channels]
        if any(not item for item in channel_ids) or len(set(channel_ids)) != len(channel_ids):
            raise ValueError("渠道标识缺失或重复")
        model_ids = [
            model.id
            for channel in self.channels
            for model in channel.models
        ]
        if any(not item for item in model_ids) or len(set(model_ids)) != len(model_ids):
            raise ValueError("模型标识缺失或重复")
        if self.default_model is not None and self.default_model not in model_ids:
            raise ValueError("默认模型不存在")
        return self


def empty_config() -> ModelConfig:
    """尚未配置任何渠道与模型时的初始配置。"""
    return ModelConfig(version=CONFIG_VERSION, default_model=None, channels=[])


def _format_validation_error(exc: ValidationError, path: Path) -> str:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        loc = ".".join(
            str(item) for item in error.get("loc", ()) if item != "__root__"
        )
        message = str(error.get("msg", "配置格式错误")).removeprefix("Value error, ")
        parts.append(f"{loc}: {message}" if loc else message)
    detail = "；".join(parts) or "配置格式错误"
    return f"模型配置文件格式不正确（{path}）：{detail}"


def load_config(path: Optional[Path] = None) -> ModelConfig:
    """读取配置；文件不存在或为空时返回默认空配置。"""
    target = Path(path) if path is not None else config_path()
    if not target.exists():
        return empty_config()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ModelConfigError(f"无法读取模型配置文件 {target}：{exc}") from exc
    if not raw.strip():
        return empty_config()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ModelConfigError(
            f"模型配置文件不是合法 JSON（{target}）：{exc.msg}"
        ) from exc
    try:
        return ModelConfig.model_validate(data)
    except ValidationError as exc:
        raise ModelConfigError(_format_validation_error(exc, target)) from exc


def save_config(config: ModelConfig, path: Optional[Path] = None) -> None:
    """原子写入配置文件；目录 0700、文件 0600，UTF-8 保留中文可读。"""
    target = Path(path) if path is not None else config_path()
    try:
        validated = ModelConfig.model_validate(config.model_dump())
    except ValidationError as exc:
        raise ModelConfigError(_format_validation_error(exc, target)) from exc
    payload = json.dumps(validated.model_dump(), ensure_ascii=False, indent=2) + "\n"
    parent = target.parent
    try:
        created = not parent.exists()
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if created:
            os.chmod(parent, 0o700)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".config-", suffix=".tmp", dir=str(parent)
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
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
        raise ModelConfigError(f"无法保存模型配置文件 {target}：{exc}") from exc


def update_config(
    mutator: Callable[[ModelConfig], None], path: Optional[Path] = None
) -> ModelConfig:
    """加锁读取 → 修改 → 保存；mutator 抛错时不写文件。"""
    target = Path(path) if path is not None else config_path()
    with _LOCK:
        config = load_config(target)
        mutator(config)
        save_config(config, target)
        return config


def new_channel_id(taken: set[str]) -> str:
    while True:
        candidate = f"ch_{uuid.uuid4().hex[:10]}"
        if candidate not in taken:
            return candidate


def new_model_id(taken: set[str]) -> str:
    while True:
        candidate = f"mdl_{uuid.uuid4().hex[:10]}"
        if candidate not in taken:
            return candidate


def safe_config_dict(config: ModelConfig) -> dict:
    """交给前端的配置视图：不包含任何 API 密钥明文。"""
    return {
        "version": config.version,
        "default_model": config.default_model,
        "channels": [
            {
                "id": channel.id,
                "name": channel.name,
                "base_url": channel.base_url,
                "has_api_key": bool(channel.api_key),
                "models": [
                    {"id": model.id, "name": model.name, "model": model.model}
                    for model in channel.models
                ],
            }
            for channel in config.channels
        ],
    }


@dataclass(frozen=True)
class ResolvedModel:
    channel: ChannelEntry
    model: ModelEntry


def resolve_model(config: ModelConfig, model_ref: Optional[str]) -> ResolvedModel:
    """把请求中的模型引用（模型 id 或 default 占位）解析为渠道与上游模型。"""
    if not any(model for channel in config.channels for model in channel.models):
        raise ModelConfigError(
            "尚未配置模型：请先在「智能体模型」中添加渠道，并至少添加一个模型"
        )
    if model_ref is not None and not isinstance(model_ref, str):
        raise ModelConfigError("模型标识必须是字符串")
    ref = (model_ref or "").strip()
    if not ref or ref == DEFAULT_MODEL_ALIAS:
        ref = (config.default_model or "").strip()
        if not ref:
            raise ModelConfigError(
                "尚未设置默认模型：请在「智能体模型」中选择默认模型"
            )
    matches = [
        ResolvedModel(channel, model)
        for channel in config.channels
        for model in channel.models
        if model.id == ref
    ]
    if matches:
        return matches[0]
    raise ModelConfigError(f"模型未配置：{ref}，请先在「智能体模型」中添加或选择模型")


@dataclass(frozen=True)
class HostModelTarget:
    api_key: str
    base_url: str
    model: str


def resolve_host_model(
    model_ref: Optional[str], path: Optional[Path] = None
) -> HostModelTarget:
    """宿主进程直接调用上游时（本地模式）使用的渠道、密钥与上游模型名。"""
    resolved = resolve_model(load_config(path), model_ref)
    return HostModelTarget(
        api_key=resolved.channel.api_key,
        base_url=resolved.channel.base_url,
        model=resolved.model.model,
    )
