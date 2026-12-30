"""Small, read-only status compensation for the desktop image subscription."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from services.desktop_inference import InferenceRoute, authorize


class DesktopImageIds(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_ids: list[UUID] = Field(min_length=1, max_length=50)


class RecoverDesktopImages(BaseModel):
    model_config = ConfigDict(extra='forbid')
    recover: Literal[True] = Field(description='返回最近 50 个进行中或已确认且未发送的订单')


class DesktopImageSnapshot(BaseModel):
    request_id: UUID
    phase: Literal['queued', 'running', 'confirmed', 'refunded']
    actual: int | None
    result_ready: bool
    sequence: int
    updated_at: datetime


class DesktopImageBatch(BaseModel):
    data: list[DesktopImageSnapshot]


def image_status_router(ledger):
    router = APIRouter(route_class=InferenceRoute)

    @router.post('/api/desktop/images/status', response_model=DesktopImageBatch)
    async def status(body: DesktopImageIds | RecoverDesktopImages, request: Request):
        """按原提交顺序返回本人的图片队列订单，去重并略过未知、跨员工或跨组织编号。"""
        actor = await authorize(request)
        if isinstance(body, RecoverDesktopImages):
            return {'data': await run_in_threadpool(ledger.recover_images, actor)}
        return {'data': await run_in_threadpool(ledger.image_statuses, actor, body.request_ids)}

    return router
