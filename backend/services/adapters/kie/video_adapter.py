"""
KIE 视频模型适配器

适配 Sora 2 系列视频生成模型
"""

import json
from typing import List, Optional, Dict, Any
from decimal import Decimal

from loguru import logger

from config.kie_models import KLING_TEXT_VIDEO

from services.oss_service import normalize_external_oss_url

from ..base import (
    BaseVideoAdapter,
    ModelProvider,
    TaskStatus,
    VideoGenerateResult,
    CostEstimate,
)
from .client import KieClient, KieAPIError, KieTaskFailedError, KieTaskTimeoutError
from .models import (
    CreateTaskRequest,
    QueryTaskResponse,
    Sora2TextToVideoInput,
    Sora2ImageToVideoInput,
    Sora2ProStoryboardInput,
    AspectRatio,
    VideoFrames,
    UsageRecord,
    KieModelType,
    TaskState,
    extract_callback_data,
)
from .configs import VIDEO_MODEL_CONFIGS


class KieVideoSubmissionUncertainError(KieAPIError):
    """Provider acceptance cannot be disproved; never authorize a second create."""


class KieVideoAdapter(BaseVideoAdapter):
    """
    KIE 视频生成适配器

    支持模型:
    - sora-2-text-to-video: 文本生成视频
    - sora-2-image-to-video: 图片生成视频 (需要输入图片作为首帧)
    - sora-2-pro-storyboard: 故事板视频生成 (支持25秒)

    特性:
    - 异步任务模式
    - 支持 10/15/25 秒视频
    - 支持横屏/竖屏
    - 支持去水印
    """

    # 模型配置（从 configs.py 导入）
    MODEL_CONFIGS = VIDEO_MODEL_CONFIGS

    def __init__(self, client: KieClient, model: str):
        """
        初始化适配器

        Args:
            client: KIE HTTP 客户端
            model: 模型名称
        """
        if model not in self.MODEL_CONFIGS:
            raise ValueError(
                f"Unsupported model: {model}. "
                f"Supported: {list(self.MODEL_CONFIGS.keys())}"
            )

        super().__init__(model)
        self.client = client
        self.model = model
        self.config = self.MODEL_CONFIGS[model]

    @property
    def provider(self) -> ModelProvider:
        return ModelProvider.KIE

    @property
    def model_type(self) -> KieModelType:
        return KieModelType.VIDEO

    @property
    def requires_image_input(self) -> bool:
        return self.config["requires_image_input"]

    @property
    def requires_prompt(self) -> bool:
        return self.config["requires_prompt"]

    @property
    def supports_watermark_removal(self) -> bool:
        return self.config["supports_watermark_removal"]

    def validate_prompt(self, prompt: Optional[str]) -> None:
        """验证 prompt"""
        if self.requires_prompt:
            if not prompt:
                raise ValueError(f"Model {self.model} requires prompt")
            max_length = self.config["max_prompt_length"]
            if len(prompt) > max_length:
                raise ValueError(f"Prompt too long: {len(prompt)} > {max_length}")

    def validate_image_urls(self, image_urls: Optional[List[str]]) -> None:
        """验证图片 URL"""
        if self.requires_image_input and not image_urls:
            raise ValueError(f"Model {self.model} requires image_urls")

    def validate_frames(self, n_frames: str) -> None:
        """验证视频时长"""
        supported = self.config["supported_frames"]
        if n_frames not in supported:
            raise ValueError(
                f"Unsupported n_frames: {n_frames}. Supported: {supported}"
            )

    def validate_aspect_ratio(self, aspect_ratio: str) -> None:
        """验证宽高比"""
        if aspect_ratio not in ["portrait", "landscape"]:
            raise ValueError(
                f"Unsupported aspect_ratio: {aspect_ratio}. "
                f"Supported: portrait, landscape"
            )

    async def generate(
        self,
        prompt: Optional[str] = None,
        image_urls: Optional[List[str]] = None,
        duration_seconds: int = 10,
        aspect_ratio: str = "landscape",
        remove_watermark: bool = True,
        callback_url: Optional[str] = None,
        wait_for_result: bool = True,
        poll_interval: float = 5.0,  # 视频生成较慢，间隔长一些
        max_wait_time: float = 600.0,  # 最多等待10分钟
        **kwargs,
    ) -> VideoGenerateResult:
        """
        生成视频

        Args:
            prompt: 视频描述 (sora-2-pro-storyboard 不需要)
            image_urls: 输入图片 URL (sora-2-image-to-video 必填)
            duration_seconds: 视频时长 (10/15/25 秒)
            aspect_ratio: 宽高比 ("portrait"/"landscape")
            remove_watermark: 是否去水印
            callback_url: 回调 URL
            wait_for_result: 是否等待结果
            poll_interval: 轮询间隔
            max_wait_time: 最大等待时间

        Returns:
            VideoGenerateResult: 统一结果格式
        """
        legacy = kwargs.get("_legacy_single_submit", False)
        if type(legacy) is not bool or (legacy and wait_for_result):
            raise ValueError("Bound video submission requires asynchronous single-shot mode")
        managed=kwargs.get('_chat_video_single_submit',False)
        if type(managed) is not bool or (managed and wait_for_result):
            raise ValueError('Managed video submission requires asynchronous single-shot mode')
        observer=kwargs.get('_native_video_observer')
        if observer is not None and (not managed or not callable(observer)):
            raise ValueError('Native video observer requires managed submission')
        n_frames = str(duration_seconds)

        # 参数验证
        self.validate_prompt(prompt)
        self.validate_image_urls(image_urls)
        self.validate_frames(n_frames)
        self.validate_aspect_ratio(aspect_ratio)

        duration = duration_seconds

        try:
            # 构建输入参数
            input_params = self._build_input_params(
                prompt=prompt,
                image_urls=image_urls,
                n_frames=n_frames,
                aspect_ratio=aspect_ratio,
                remove_watermark=remove_watermark,
            )

            # 创建任务请求
            request = CreateTaskRequest(
                model=self.model_id,
                input=input_params,
                callBackUrl=callback_url,
            )

            logger.info(
                f"Creating video task: model={self.model}, duration={duration}s, "
                f"aspect_ratio={aspect_ratio}"
            )

            if wait_for_result:
                result = await self.client.create_and_wait(
                    request,
                    poll_interval=poll_interval,
                    max_wait_time=max_wait_time,
                )
                return self._format_result(result, duration)
            else:
                if managed:
                    return await self.submit_prepared_once(request,duration,observer=observer)
                if legacy:
                    create_response = await self.client.create_task_once(request, strict=True)
                    try:
                        self.client._schedule_shadow_upload(request, task_id=create_response.task_id)
                    except Exception:
                        logger.warning("Shadow upload unavailable after video acceptance")
                else:
                    create_response = await self.client.create_task(request)
                return VideoGenerateResult(
                    task_id=create_response.task_id,
                    status=TaskStatus.PENDING,
                    video_url=None,
                    duration_seconds=duration,
                    cost_usd=0,
                    credits_consumed=0,
                )
        except (KieAPIError, KieTaskFailedError, KieTaskTimeoutError, ValueError):
            raise
        except Exception as e:
            if managed:raise  # Preserve transport/ledger errors; never enter a retry/refund path.
            logger.error(
                f"Video generate failed: model={self.model}, "
                f"duration={duration}s, error={e}"
            )
            raise KieAPIError(f"Video generate failed: {e}") from e

    async def submit_prepared_once(self,request: CreateTaskRequest,duration: int,*,observer=None) -> VideoGenerateResult:
        """Native worker hook: validation, fenced dispatch, one POST, durable ACK.

        Callers own credit/task persistence and uncertainty reconciliation. The
        legacy generate/create-and-wait behavior is unchanged unless opted in.
        """
        if request.model!=self.model_id:raise ValueError('Video snapshot model mismatch')
        duration_field = 'duration' if self.model == KLING_TEXT_VIDEO else 'n_frames'
        if request.input.get(duration_field) != str(duration):
            raise ValueError('Video snapshot duration mismatch')
        self.validate_frames(str(duration))
        self.validate_prompt(request.input.get('prompt'))
        self.validate_image_urls(request.input.get('image_urls'))
        if self.model == KLING_TEXT_VIDEO:
            if request.input.get('sound') is not False or request.input.get('aspect_ratio') not in ('16:9', '9:16'):
                raise ValueError('Invalid Kling video submission options')
        else:
            self.validate_aspect_ratio(request.input.get('aspect_ratio'))
        payload=request.model_dump(mode='json',exclude_none=True)
        if observer is not None:await observer('dispatch',request=payload)
        try:
            response=await self.client.create_task_once(request)
        except KieAPIError as error:
            if error.status_code is None or str(error.status_code).startswith('5'):
                raise KieVideoSubmissionUncertainError('Video submission acknowledgement unavailable') from error
            raise
        except (ValueError,TypeError,AttributeError) as error:
            raise KieVideoSubmissionUncertainError('Malformed video submission acknowledgement') from error
        if not response.is_success or not isinstance(response.task_id,str) or not response.task_id.strip():
            raise KieVideoSubmissionUncertainError('Video submission has no accepted native task ID')
        if observer is not None:await observer('accepted',request=payload,external_task_id=response.task_id)
        return VideoGenerateResult(task_id=response.task_id,status=TaskStatus.PENDING,video_url=None,
            duration_seconds=duration,cost_usd=0,credits_consumed=0)

    def _build_input_params(
        self,
        prompt: Optional[str],
        image_urls: Optional[List[str]],
        n_frames: str,
        aspect_ratio: str,
        remove_watermark: bool,
    ) -> Dict[str, Any]:
        """构建输入参数"""
        image_urls = (
            [normalize_external_oss_url(url) for url in image_urls]
            if image_urls else image_urls
        )

        if self.model == KLING_TEXT_VIDEO:
            from services.kie_video_models import build_video_input

            if image_urls:
                raise ValueError("Kling text-to-video does not accept image inputs")
            return build_video_input(self.model, prompt or "", int(n_frames),
                "9:16" if aspect_ratio == "portrait" else "16:9",
                image_url=None, sound=False, resolution=None, end_image_url=None, reference_image_urls=None)

        # 转换宽高比枚举
        ar = AspectRatio.PORTRAIT if aspect_ratio == "portrait" else AspectRatio.LANDSCAPE
        frames = VideoFrames(n_frames)

        if self.model == "sora-2-text-to-video":
            return Sora2TextToVideoInput(
                prompt=prompt,
                aspect_ratio=ar,
                n_frames=frames,
                remove_watermark=remove_watermark,
            ).model_dump()

        elif self.model == "sora-2-image-to-video":
            return Sora2ImageToVideoInput(
                prompt=prompt,
                image_urls=image_urls,
                aspect_ratio=ar,
                n_frames=frames,
                remove_watermark=remove_watermark,
            ).model_dump()

        elif self.model == "sora-2-pro-storyboard":
            return Sora2ProStoryboardInput(
                n_frames=frames,
                image_urls=image_urls or [],
                aspect_ratio=ar,
            ).model_dump()

        else:
            raise ValueError(f"Unknown model: {self.model}")

    def _format_result(
        self,
        result: QueryTaskResponse,
        duration_seconds: int,
    ) -> VideoGenerateResult:
        """格式化结果（状态值已映射为前端格式）"""
        cost_estimate = self.estimate_cost(duration_seconds)

        # 获取视频 URL (通常只有一个)
        video_url = result.result_urls[0] if result.result_urls else None

        # 状态映射：KIE → TaskStatus
        status_map = {
            "success": TaskStatus.SUCCESS,
            "fail": TaskStatus.FAILED,
            "waiting": TaskStatus.PENDING,
        }
        raw_status = result.state.value if result.state else "unknown"
        status = status_map.get(raw_status, TaskStatus.PROCESSING)

        return VideoGenerateResult(
            task_id=result.task_id,
            status=status,
            video_url=video_url,
            duration_seconds=duration_seconds,
            cost_usd=float(cost_estimate.estimated_cost_usd),
            credits_consumed=cost_estimate.estimated_credits,
            cost_time_ms=result.cost_time,
        )

    async def query_task(self, task_id: str) -> VideoGenerateResult:
        """
        查询任务状态

        Args:
            task_id: 任务 ID

        Returns:
            VideoGenerateResult: 当前状态
        """
        try:
            result = await self.client.query_task(task_id)

            video_url = None
            if result.state == TaskState.SUCCESS and result.result_urls:
                video_url = result.result_urls[0]

            # 状态映射：KIE → TaskStatus
            status_map = {
                "success": TaskStatus.SUCCESS,
                "fail": TaskStatus.FAILED,
                "waiting": TaskStatus.PENDING,
            }
            raw_status = result.state.value if result.state else "unknown"
            status = status_map.get(raw_status, TaskStatus.PROCESSING)

            return VideoGenerateResult(
                task_id=result.task_id,
                status=status,
                video_url=video_url,
                fail_code=result.fail_code,
                fail_msg=result.fail_msg,
            )
        except KieAPIError:
            raise
        except Exception as e:
            logger.error(f"Query video task failed: task_id={task_id}, error={e}")
            raise KieAPIError(f"Query video task failed: {e}") from e

    def estimate_cost(self, duration_seconds: int) -> CostEstimate:
        """
        估算成本（支持阶梯定价）

        Args:
            duration_seconds: 视频时长 (秒)

        Returns:
            成本估算
        """
        cost_per_second = self.config["cost_per_second"]

        # 优先使用阶梯定价（如 sora-2-pro-storyboard）
        credits_by_duration = self.config.get("credits_by_duration")
        if credits_by_duration:
            total_credits = credits_by_duration.get(str(duration_seconds), 0)
            # 根据积分反算美元成本（1 credit ≈ $0.005）
            total_cost = Decimal(total_credits) * Decimal("0.005")
        else:
            credits_per_second = self.config.get("credits_per_second", 0)
            total_cost = cost_per_second * duration_seconds
            total_credits = credits_per_second * duration_seconds

        return CostEstimate(
            model=self.model,
            estimated_cost_usd=total_cost,
            estimated_credits=total_credits,
            breakdown={
                "duration_seconds": duration_seconds,
                "cost_per_second": float(cost_per_second),
                "total_credits": total_credits,
            },
        )

    def calculate_usage(self, duration_seconds: int) -> UsageRecord:
        """计算实际使用量"""
        estimate = self.estimate_cost(duration_seconds)

        return UsageRecord(
            model=self.model,
            model_type=KieModelType.VIDEO,
            video_seconds=duration_seconds,
            cost_usd=estimate.estimated_cost_usd,
            credits_consumed=estimate.estimated_credits,
        )

    async def close(self) -> None:
        """KieClient 由调用方管理。"""

    # ==================== 回调解析 ====================

    @classmethod
    def extract_task_id(cls, payload: Dict[str, Any]) -> str:
        """从 KIE 回调 payload 提取任务 ID"""
        task_id = extract_callback_data(payload).get("taskId")
        if not task_id:
            raise ValueError("Missing taskId in KIE callback payload")
        return task_id

    @classmethod
    def parse_callback(cls, payload: Dict[str, Any]) -> VideoGenerateResult:
        """
        解析 KIE 视频回调 payload

        KIE 回调格式同图片，resultUrls 包含视频 URL（通常只有一个）
        """
        callback_data = extract_callback_data(payload)
        task_id = callback_data.get("taskId")
        if not task_id:
            raise ValueError("Missing taskId in KIE callback payload")
        state = callback_data.get("state")
        cost_time = callback_data.get("costTime")

        if state == "success":
            result_json_raw = callback_data.get("resultJson", "{}")
            if isinstance(result_json_raw, str):
                try:
                    result_data = json.loads(result_json_raw)
                except json.JSONDecodeError as e:
                    logger.warning(f"Invalid resultJson | task_id={task_id} | error={e}")
                    return VideoGenerateResult(
                        task_id=task_id,
                        status=TaskStatus.FAILED,
                        fail_code="INVALID_RESULT_JSON",
                        fail_msg="回调数据解析失败",
                        cost_time_ms=cost_time,
                    )
            else:
                result_data = result_json_raw or {}

            result_urls = result_data.get("resultUrls", [])
            video_url = result_urls[0] if result_urls else None

            # 空结果视为失败
            if not video_url:
                logger.warning(f"Empty resultUrls in success callback | task_id={task_id}")
                return VideoGenerateResult(
                    task_id=task_id,
                    status=TaskStatus.FAILED,
                    fail_code="EMPTY_RESULT",
                    fail_msg="生成结果为空",
                    cost_time_ms=cost_time,
                )

            return VideoGenerateResult(
                task_id=task_id,
                status=TaskStatus.SUCCESS,
                video_url=video_url,
                cost_time_ms=cost_time,
            )
        else:
            return VideoGenerateResult(
                task_id=task_id,
                status=TaskStatus.FAILED,
                fail_code=callback_data.get("failCode", "UNKNOWN"),
                fail_msg=callback_data.get("failMsg", "任务失败"),
                cost_time_ms=cost_time,
            )
