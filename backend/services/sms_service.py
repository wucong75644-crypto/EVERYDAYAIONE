"""
短信服务

集成阿里云短信 SDK，提供验证码发送和验证功能。
"""

import asyncio
import json
import secrets
from typing import Optional

from alibabacloud_dysmsapi20170525 import models as sms_models
from alibabacloud_dysmsapi20170525.client import Client as SmsClient
from alibabacloud_tea_openapi import models as open_api_models
from alibabacloud_tea_util.models import RuntimeOptions
from loguru import logger
from tenacity import retry, stop_after_attempt, wait_exponential

from core.config import Settings, get_settings
from core.database import get_redis_client
from core.exceptions import AppException, SMSServiceError
from core.security import generate_verification_code


# 同一手机号和用途只保留最新尝试。晚到的供应商响应不可覆盖或删除后发版本。
_FINISH_SEND = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[2] == '' then return redis.call('DEL', KEYS[1]) end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""

# 网站可核销切换前的纯数字旧码。桌面只消费已受理的真实登录码。
_CONSUME_CODE = """
local value = redis.call('GET', KEYS[1])
if not value then return 0 end
local source, version, code = string.match(value, '^([a-z]+):(%x+):(%d+)$')
if source == 'web' or source == 'desktop' then
    if #version ~= 32 then return -1 end
elseif source == 'debug' and ARGV[2] == 'debug' then
    if #version ~= 32 then return -1 end
elseif ARGV[2] ~= 'desktop' and string.match(value, '^%d+$') then
    code = value
else
    return -1
end
if code ~= ARGV[1] then return -2 end
return redis.call('DEL', KEYS[1])
"""


class SmsService:
    """短信服务类"""

    # 验证码过期时间（秒）
    CODE_EXPIRE_SECONDS = 300  # 5分钟

    # Redis key 前缀
    REDIS_KEY_PREFIX = "sms_code"

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._client: Optional[SmsClient] = None

    @property
    def client(self) -> Optional[SmsClient]:
        """获取阿里云短信客户端（懒加载）"""
        if self._client is None:
            if not self._is_configured():
                logger.warning("SMS service not configured, skipping client init")
                return None
            self._client = self._create_client()
        return self._client

    def _is_configured(self) -> bool:
        """检查短信服务是否已配置"""
        return bool(
            self.settings.aliyun_sms_access_key_id
            and self.settings.aliyun_sms_access_key_secret
            and self.settings.aliyun_sms_sign_name
        )

    def _create_client(self) -> SmsClient:
        """创建阿里云短信客户端"""
        config = open_api_models.Config(
            access_key_id=self.settings.aliyun_sms_access_key_id,
            access_key_secret=self.settings.aliyun_sms_access_key_secret,
        )
        config.endpoint = "dysmsapi.aliyuncs.com"
        return SmsClient(config)

    def _get_template_code(self, purpose: str) -> Optional[str]:
        """根据用途获取模板代码"""
        template_map = {
            "register": self.settings.aliyun_sms_template_register,
            "login": self.settings.aliyun_sms_template_register,  # 登录和注册使用同一模板
            "reset_password": self.settings.aliyun_sms_template_reset_pwd,
            "bind_phone": self.settings.aliyun_sms_template_bind_phone,
        }
        return template_map.get(purpose)

    def _get_redis_key(self, phone: str, purpose: str) -> str:
        """生成 Redis key"""
        return f"{self.REDIS_KEY_PREFIX}:{phone}:{purpose}"

    def _send_sms_request(
        self, phone: str, template_code: str, template_param: dict,
    ) -> bool:
        """一次供应商调用，桌面发送结果不明时不自动重发。"""
        client = self.client
        if client is None:
            return False
        request = sms_models.SendSmsRequest(
            phone_numbers=phone,
            sign_name=self.settings.aliyun_sms_sign_name,
            template_code=template_code,
            template_param=json.dumps(template_param),
        )
        response = client.send_sms_with_options(
            request, RuntimeOptions(autoretry=False, max_attempts=1),
        )
        return response.body.code == "OK"

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        reraise=True,
    )
    def _send_web_sms(self, phone: str, template_code: str, template_param: dict) -> bool:
        """保留网站原有异常重试策略。"""
        return self._send_sms_request(phone, template_code, template_param)

    def _desktop_available(self, purpose: str) -> bool:
        return bool(
            purpose == "login" and not self.settings.app_debug
            and self._is_configured() and self._get_template_code(purpose)
        )

    async def send_verification_code(
        self, phone: str, purpose: str, *, desktop: bool = False,
    ) -> bool:
        """仅供应商受理后激活当次验证码。模拟发送仅供显式调试的网站。"""
        return await asyncio.to_thread(
            self._send_verification_code_sync, phone, purpose, desktop=desktop,
        )

    def _send_verification_code_sync(
        self, phone: str, purpose: str, *, desktop: bool,
    ) -> bool:
        if desktop and not self._desktop_available(purpose):
            raise SMSServiceError("当前无法发送登录验证码")
        try:
            debug = self.settings.app_debug
            if not debug:
                if not self._is_configured():
                    return False
                template = self._get_template_code(purpose)
                if not template:
                    return False

            redis_client = get_redis_client()
            key = self._get_redis_key(phone, purpose)
            version = secrets.token_hex(16)
            if debug:
                # 沿用网站本地调试约定，来源标记禁止桌面使用。
                redis_client.setex(key, self.CODE_EXPIRE_SECONDS, f"debug:{version}:123456")
                return True

            code = generate_verification_code()
            pending = f"pending:{version}"
            redis_client.setex(key, self.CODE_EXPIRE_SECONDS, pending)
            send = self._send_sms_request if desktop else self._send_web_sms
            try:
                accepted = send(phone, template, {"code": code})
            except Exception:
                redis_client.eval(_FINISH_SEND, 1, key, pending, "", self.CODE_EXPIRE_SECONDS)
                raise

            source = "desktop" if desktop else "web"
            active = f"{source}:{version}:{code}" if accepted else ""
            applied = redis_client.eval(
                _FINISH_SEND, 1, key, pending, active, self.CODE_EXPIRE_SECONDS,
            )
            return bool(accepted and applied)
        except Exception:
            logger.error("SMS delivery or activation failed")
            raise SMSServiceError("发送验证码失败，请稍后重试") from None

    async def verify_code(
        self, phone: str, code: str, purpose: str, *, desktop: bool = False,
        request_id: str | None = None,
    ) -> bool:
        """原子匹配并核销。错误输入、未受理状态和不允许的来源均不删除。"""
        result = await asyncio.to_thread(
            self._consume_code_sync, phone, code, purpose, desktop=desktop,
        )
        # Only DEL=1 signifies success. Never coerce a negative Lua reason to True.
        if result != 1 and desktop and request_id:
            reason = {0: "missing_or_expired", -1: "inactive", -2: "mismatch",
                      -3: "unavailable"}.get(result, "unknown")
            logger.warning("Desktop SMS | request_id={} reason={}", request_id, reason)
        return result == 1

    def _consume_code_sync(
        self, phone: str, code: str, purpose: str, *, desktop: bool,
    ) -> int:
        if desktop and not self._desktop_available(purpose):
            return -3
        consumer = "desktop" if desktop else ("debug" if self.settings.app_debug else "web")
        try:
            return get_redis_client().eval(
                _CONSUME_CODE, 1, self._get_redis_key(phone, purpose), code, consumer,
            )
        except Exception:
            logger.error("SMS verification unavailable")
            raise AppException(
                code="VERIFY_CODE_ERROR",
                message="验证码验证失败，请稍后重试",
                status_code=500,
            ) from None


# 单例实例
_sms_service: Optional[SmsService] = None


def get_sms_service() -> SmsService:
    """获取短信服务实例（单例模式）"""
    global _sms_service
    if _sms_service is None:
        _sms_service = SmsService()
    return _sms_service
