"""模型可用性状态 API：页面顶部据此提示“额度用完 / 模型不可用 / 密钥无效”等。"""

from fastapi import APIRouter

from backend.core import model_health

router = APIRouter(prefix="/api/model-status", tags=["model-status"])


@router.get("")
async def get_model_status():
    """读取最近一次模型调用的结果；visible 为 true 时前端显示顶部提示。"""
    return model_health.snapshot()


@router.post("/check")
async def check_model_status():
    """向默认模型发一条最小请求并更新状态（页面上的「重新检测」）。"""
    return await model_health.probe()
