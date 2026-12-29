"""
异步任务智能重试服务

当 Webhook/轮询报告任务失败时，检查是否 smart_mode 并尝试用替代模型重新提交。
从 TaskCompletionService 分离，保持职责单一。
"""

import json
from typing import Any, Dict, Optional, Union

from loguru import logger


from schemas.message import GenerationType
from services.adapters.base import (
    ImageGenerateResult,
    VideoGenerateResult,
)

TaskResult = Union[ImageGenerateResult, VideoGenerateResult]


class AsyncRetryService:
    """异步任务 smart_mode 重试"""

    def __init__(self, db):
        self.db = db

    @staticmethod
    def _request_params(task: Dict[str, Any]) -> Dict[str, Any]:
        request_params = task.get("request_params") or {}
        if isinstance(request_params, str):
            return json.loads(request_params)
        return request_params

    async def attempt_retry(
        self,
        task: Dict[str, Any],
        result: TaskResult,
    ) -> bool:
        """
        尝试 smart_mode 异步重试

        Returns:
            True = 已重新提交或待核，禁止旧单结算；False = 继续原失败处理
        """
        request_params = self._request_params(task)

        if (request_params.get("_legacy_dispatch_v1") or {}).get("phase") == "retry_rejected":
            return False
        if not request_params.get("_is_smart_mode"):
            return False

        if (not task.get("external_task_id") or result.task_id != task["external_task_id"]
                or result.fail_code in ("TIMEOUT", "NO_RESULT", "EMPTY_RESULT", "INVALID_RESULT_JSON")):
            logger.warning("Smart retry needs original receipt | id={}", task["id"])
            return True

        retry_count = request_params.get("_retry_count", 0)
        if retry_count >= 2:
            return False

        task_type = task["type"]
        if task_type not in ("image", "video"):
            return False

        if task_type == "video":
            from services.handlers.media_dispatch import bound_video_duration

            # An older attempt may have billed 15 seconds but submitted 10.
            if bound_video_duration(request_params) is None:
                return False

        model_id = task.get("model_id", "")
        error_msg = result.fail_msg or "unknown error"

        # 调用千问重路由
        new_model = await self._get_retry_model(
            task, request_params, model_id, error_msg, task_type,
        )
        if not new_model:
            return False

        logger.info(
            f"Async smart retry | task_id={task['external_task_id']} | "
            f"type={task_type} | {model_id} → {new_model} | "
            f"retry_count={retry_count + 1}"
        )

        try:
            return await self._resubmit(task, new_model, request_params, retry_count)
        except Exception as error:
            logger.error("Async retry requires review | id={} error={}",
                         task["id"], type(error).__name__)
            return True

    async def _get_retry_model(
        self,
        task: Dict[str, Any],
        request_params: Dict[str, Any],
        model_id: str,
        error_msg: str,
        task_type: str,
    ) -> Optional[str]:
        """调用千问重路由获取替代模型"""
        from services.intent_router import IntentRouter, RetryContext

        gen_type = (
            GenerationType.IMAGE if task_type == "image"
            else GenerationType.VIDEO
        )
        prompt = request_params.get("prompt", "")

        # 构建已失败模型列表
        failed_models = [model_id]
        prev_failures = request_params.get("_failed_models", [])
        for prev_model in prev_failures:
            if prev_model not in failed_models:
                failed_models.append(prev_model)

        router = IntentRouter()
        try:
            decision = await router.route_retry(
                original_content=prompt,
                generation_type=gen_type,
                failed_models=failed_models,
                error_message=error_msg,
            )
        except Exception as e:
            logger.warning(
                f"Async retry routing failed | "
                f"task_id={task['external_task_id']} | error={e}"
            )
            return None
        finally:
            await router.close()

        if not decision or not decision.recommended_model:
            return None

        return decision.recommended_model

    async def _resubmit(
        self,
        task: Dict[str, Any],
        new_model: str,
        request_params: Dict[str, Any],
        retry_count: int,
    ) -> bool:
        """Only a same-cost replacement can use the existing credit reservation."""
        from config.kie_models import calculate_image_cost, calculate_video_cost
        from services.handlers.media_dispatch import close_adapter, retry_bound_order

        task_type = task["type"]
        user_id = task["user_id"]

        try:
            if task_type == "image":
                from services.adapters.factory import create_image_adapter, get_image_model_config
                if not get_image_model_config(new_model):
                    return False
                cost = calculate_image_cost(new_model, resolution=request_params.get("resolution"))
                factory = create_image_adapter
                options = {"shadow_user_id": user_id, "shadow_org_id": task["org_id"]}
            else:
                from services.adapters.factory import create_video_adapter
                from services.handlers.media_dispatch import bound_video_duration, supports_video_duration

                duration = bound_video_duration(request_params)
                if not supports_video_duration(new_model, duration):
                    return False
                cost = calculate_video_cost(new_model, duration_seconds=duration)
                factory = create_video_adapter
                options = {}
            if not task.get("credits_locked") or cost["user_credits"] != task["credits_locked"]:
                return False
            adapter = factory(new_model, **options)
        except Exception as error:
            logger.warning("Retry preparation refused | error={}", type(error).__name__)
            return False

        try:
            kwargs = self._generation_kwargs(task_type, request_params, adapter)
            if task_type == "video":
                kwargs["duration_seconds"] = duration
            return await retry_bound_order(
                self.db, task, new_model, request_params, retry_count, adapter, kwargs,
            )
        finally:
            await close_adapter(adapter)

    @staticmethod
    def _generation_kwargs(task_type, request_params, adapter):
        # 构建生成参数
        prompt = request_params.get("prompt", "")
        from services.handlers.base import BaseHandler
        callback_url = BaseHandler._build_callback_url(
            None, adapter.provider.value
        )

        generate_kwargs: Dict[str, Any] = {
            "prompt": prompt,
            "wait_for_result": False,
        }
        if callback_url:
            generate_kwargs["callback_url"] = callback_url

        if task_type == "image":
            generate_kwargs["size"] = request_params.get("aspect_ratio", "1:1")
            generate_kwargs["output_format"] = request_params.get(
                "output_format", "png"
            )
            resolution = request_params.get("resolution")
            if resolution:
                generate_kwargs["resolution"] = resolution
            image_urls = request_params.get("image_urls")
            if image_urls:
                generate_kwargs["image_urls"] = image_urls
        elif task_type == "video":
            generate_kwargs["aspect_ratio"] = request_params.get(
                "aspect_ratio", "landscape"
            )

        return generate_kwargs
