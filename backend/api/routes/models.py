"""
模型列表路由

提供模型基础信息的公开查询接口（无需登录）。
"""

from fastapi import APIRouter

from schemas.subscription import ModelListResponse
from services.subscription_service import SubscriptionService

router = APIRouter(prefix="/models", tags=["模型"])


@router.get(
    "",
    response_model=ModelListResponse,
    response_model_exclude_none=True,
    summary="获取所有模型列表",
)
async def get_models(include_audio_input: bool = False) -> dict:
    """
    获取所有模型的基础信息（id、status）

    公开接口，无需登录。
    """
    models = SubscriptionService.get_all_models()
    if include_audio_input:
        from services.chat_audio import supports_audio_input
        models = [{**m, "audio_input": supports_audio_input(m["id"])} for m in models]
    return {"models": models}
