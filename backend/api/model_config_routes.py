"""模型渠道与模型配置 API：读写用户级配置文件，API 密钥不回传前端。"""

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ValidationError

from backend.core.model_config import (
    ChannelEntry,
    ModelConfig,
    ModelConfigError,
    ModelEntry,
    load_config,
    new_channel_id,
    new_model_id,
    safe_config_dict,
    update_config,
)

router = APIRouter(prefix="/api/model-config", tags=["model-config"])


class ModelPayload(BaseModel):
    id: Optional[str] = None
    name: str = Field(min_length=1)
    model: str = Field(min_length=1)


class ChannelPayload(BaseModel):
    name: str = Field(min_length=1)
    base_url: str = Field(min_length=1)
    api_key: Optional[str] = None
    models: list[ModelPayload] = Field(default_factory=list)


class DefaultModelPayload(BaseModel):
    model_id: str


def _validation_detail(exc: ValidationError) -> str:
    for error in exc.errors(include_url=False, include_input=False):
        message = str(error.get("msg", "输入不合法")).removeprefix("Value error, ")
        return message
    return "输入不合法"


def _ensure_default_model(config: ModelConfig) -> None:
    model_ids = [
        model.id
        for channel in config.channels
        for model in channel.models
    ]
    if config.default_model not in model_ids:
        config.default_model = model_ids[0] if model_ids else None


def _build_models(
    payload_models: list[ModelPayload],
    existing_models: list[ModelEntry],
    other_model_ids: set[str],
) -> list[ModelEntry]:
    existing_ids = {model.id for model in existing_models}
    used_existing: set[str] = set()
    allocated: set[str] = set()
    result: list[ModelEntry] = []
    for item in payload_models:
        try:
            validated = ModelEntry(id="pending", name=item.name, model=item.model)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=_validation_detail(exc)) from exc
        requested = (item.id or "").strip()
        if requested in existing_ids:
            if requested in used_existing:
                raise HTTPException(status_code=400, detail="模型标识重复")
            used_existing.add(requested)
            model_id = requested
        elif requested and requested in other_model_ids:
            raise HTTPException(status_code=400, detail="模型标识已被其他渠道使用")
        else:
            taken = other_model_ids | existing_ids | allocated
            model_id = new_model_id(taken)
            allocated.add(model_id)
        result.append(
            ModelEntry(id=model_id, name=validated.name, model=validated.model)
        )
    return result


def _build_channel(
    channel_id: str,
    payload: ChannelPayload,
    api_key: str,
    models: list[ModelEntry],
) -> ChannelEntry:
    try:
        return ChannelEntry(
            id=channel_id,
            name=payload.name,
            base_url=payload.base_url,
            api_key=api_key,
            models=models,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=_validation_detail(exc)) from exc


@router.get("")
async def get_model_config():
    """返回当前模型渠道配置；API 密钥只返回是否已配置。"""
    try:
        config = load_config()
    except ModelConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return safe_config_dict(config)


@router.post("/channels")
async def create_channel(payload: ChannelPayload):
    """新增一个渠道及其模型，渠道名支持任意 Unicode（包括中文）。"""
    try:
        def mutate(config: ModelConfig) -> None:
            channel_ids = {channel.id for channel in config.channels}
            all_model_ids = {
                model.id
                for channel in config.channels
                for model in channel.models
            }
            channel_id = new_channel_id(channel_ids)
            models = _build_models(payload.models, [], all_model_ids)
            channel = _build_channel(
                channel_id,
                payload,
                (payload.api_key or "").strip(),
                models,
            )
            config.channels.append(channel)
            _ensure_default_model(config)

        config = update_config(mutate)
    except ModelConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return safe_config_dict(config)


@router.put("/channels/{channel_id}")
async def update_channel(channel_id: str, payload: ChannelPayload):
    """修改渠道；api_key 留空表示保持原密钥不变。"""
    try:
        def mutate(config: ModelConfig) -> None:
            index = next(
                (
                    idx
                    for idx, channel in enumerate(config.channels)
                    if channel.id == channel_id
                ),
                None,
            )
            if index is None:
                raise HTTPException(status_code=404, detail="渠道不存在")
            existing = config.channels[index]
            other_model_ids = {
                model.id
                for channel in config.channels
                if channel.id != channel_id
                for model in channel.models
            }
            models = _build_models(payload.models, existing.models, other_model_ids)
            incoming_key = (payload.api_key or "").strip()
            api_key = incoming_key or existing.api_key
            updated = _build_channel(channel_id, payload, api_key, models)
            config.channels[index] = updated
            _ensure_default_model(config)

        config = update_config(mutate)
    except ModelConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return safe_config_dict(config)


@router.delete("/channels/{channel_id}")
async def delete_channel(channel_id: str):
    """删除渠道及其模型；如果删掉的是默认模型，自动改选剩余模型。"""
    try:
        def mutate(config: ModelConfig) -> None:
            index = next(
                (
                    idx
                    for idx, channel in enumerate(config.channels)
                    if channel.id == channel_id
                ),
                None,
            )
            if index is None:
                raise HTTPException(status_code=404, detail="渠道不存在")
            config.channels.pop(index)
            _ensure_default_model(config)

        config = update_config(mutate)
    except ModelConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return safe_config_dict(config)


@router.put("/default-model")
async def set_default_model(payload: DefaultModelPayload):
    """选择默认模型（必须引用当前配置里已有的模型）。"""
    try:
        def mutate(config: ModelConfig) -> None:
            model_ids = {
                model.id
                for channel in config.channels
                for model in channel.models
            }
            if payload.model_id not in model_ids:
                raise HTTPException(status_code=404, detail="模型不存在")
            config.default_model = payload.model_id

        config = update_config(mutate)
    except ModelConfigError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return safe_config_dict(config)
