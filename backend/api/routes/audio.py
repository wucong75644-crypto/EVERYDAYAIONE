"""Private recording upload, replay and removal within the current identity."""
import asyncio

from fastapi import APIRouter, File, Query, Request, Response, UploadFile

from api.deps import OrgCtx
from core.exceptions import ValidationError
from core.limiter import RATE_LIMITS, limiter
from schemas.audio import AudioUploadResponse, AudioInfoResponse, AudioDeleteRequest
from services.audio_service import MAX_BYTES, PREFIX, read_recording, save_recording

router = APIRouter(prefix="/audio", tags=["音频"])


@router.post("/upload", response_model=AudioUploadResponse, summary="上传聊天录音")
@limiter.limit(RATE_LIMITS["message_stream"])
async def upload_audio(request: Request, ctx: OrgCtx, file: UploadFile = File(...)):
    if file.content_type != "audio/wav":
        raise ValidationError("请使用 WAV 格式录音")
    data = await file.read(MAX_BYTES + 1)
    return await asyncio.to_thread(save_recording, ctx.user_id, ctx.org_id, data)


@router.get("/recordings/{token}", summary="播放本人录音")
async def recording(token: str, ctx: OrgCtx):
    data, _ = await asyncio.to_thread(read_recording, ctx.user_id, ctx.org_id, PREFIX + token)
    return Response(data, media_type="audio/wav", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/info", response_model=AudioInfoResponse, summary="获取录音信息")
async def get_audio_info(ctx: OrgCtx, url: str = Query(...)):
    data, duration = await asyncio.to_thread(read_recording, ctx.user_id, ctx.org_id, url)
    return AudioInfoResponse(duration=duration, size=len(data))


@router.delete("/delete", summary="删除本人录音")
async def delete_audio(request: AudioDeleteRequest, ctx: OrgCtx):
    await asyncio.to_thread(read_recording, ctx.user_id, ctx.org_id, request.audio_url, remove=True)
    return {"message": "删除成功"}
