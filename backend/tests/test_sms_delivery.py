"""A05 发码与核销。供应商永远使用替身，Redis 只连测试私有套接字。"""

import asyncio
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from core.exceptions import AppException, SMSServiceError
from services import sms_service as sms
from services.auth_service import AuthService

PHONE = "13800138000"
CODE = "002481"


@pytest.fixture(scope="module")
def isolated_redis():
    binary = shutil.which("redis-server")
    if not binary:
        pytest.skip("redis-server required for SMS integration")
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        sock = f"{directory}/redis.sock"
        process = subprocess.Popen(
            [binary, "--port", "0", "--unixsocket", sock, "--save", "", "--appendonly", "no"],
            cwd=directory, stdout=subprocess.DEVNULL,
        )
        client = Redis(unix_socket_path=sock, decode_responses=True)
        try:
            for _ in range(200):
                try:
                    client.ping()
                    break
                except RedisConnectionError:
                    time.sleep(0.01)
            else:
                pytest.fail("Redis failed to start")
            yield client
        finally:
            client.close()
            process.terminate()
            process.wait(timeout=5)


@pytest.fixture
def service(monkeypatch):
    config = Mock(app_debug=False)
    config.aliyun_sms_template_register = "fake-template"
    config.aliyun_sms_sign_name = "fake-sign"
    service = sms.SmsService(config)
    service._client = Mock()
    service._client.send_sms_with_options.return_value = SimpleNamespace(body=SimpleNamespace(code="OK"))
    monkeypatch.setattr(sms, "generate_verification_code", lambda: CODE)
    return service


@pytest.fixture
def store(monkeypatch, isolated_redis):
    isolated_redis.flushdb()
    monkeypatch.setattr(sms, "get_redis_client", lambda: isolated_redis)
    return isolated_redis


async def test_web_false_is_not_success(mock_db, mock_sms_service):
    mock_sms_service.send_verification_code.return_value = False
    with pytest.raises(AppException) as failure:
        await AuthService(mock_db).send_verification_code(PHONE, "login")
    assert failure.value.code == "SMS_SEND_ERROR"


@pytest.mark.parametrize("desktop", [True, False])
async def test_shared_login_single_consumption(service, store, desktop):
    assert await service.send_verification_code(PHONE, "login", desktop=desktop)
    key = service._get_redis_key(PHONE, "login")
    assert 0 < store.ttl(key) <= 300
    assert not await service.verify_code(PHONE, "111111", "login")
    assert await service.verify_code(PHONE, CODE, "login", desktop=not desktop)
    assert not await service.verify_code(PHONE, CODE, "login", desktop=desktop)


@pytest.mark.parametrize("outcome", [True, False, "timeout"])
async def test_late_receipt_preserves_newer_same_digits(service, store, outcome):
    key = service._get_redis_key(PHONE, "login")

    def late_receipt(*args):
        # 未受理时不可校验；模拟新请求在旧请求尚未返回时抢占并成功。
        with ThreadPoolExecutor(max_workers=1) as worker:
            verify = service.verify_code(PHONE, CODE, "login")
            assert not worker.submit(asyncio.run, verify).result()
            with patch.object(service, "_send_sms_request", return_value=True):
                resend = service.send_verification_code(PHONE, "login", desktop=True)
                assert worker.submit(asyncio.run, resend).result()
        if outcome == "timeout":
            raise TimeoutError("private upstream error")
        return outcome

    with patch.object(service, "_send_sms_request", side_effect=late_receipt):
        attempt = service.send_verification_code(PHONE, "login", desktop=True)
        if outcome == "timeout":
            with pytest.raises(SMSServiceError):
                await attempt
        else:
            assert not await attempt
    assert store.exists(key)
    assert await service.verify_code(PHONE, CODE, "login", desktop=True)


async def test_desktop_rejects_unknown_and_mock_records(service, store):
    key = service._get_redis_key(PHONE, "login")
    store.set(key, CODE)
    assert not await service.verify_code(PHONE, CODE, "login", desktop=True)
    assert await service.verify_code(PHONE, CODE, "login")
    service.settings.app_debug = True
    with pytest.raises(SMSServiceError):
        await service.send_verification_code(PHONE, "login", desktop=True)
    assert await service.send_verification_code(PHONE, "login")
    service.settings.app_debug = False
    assert not await service.verify_code(PHONE, "123456", "login", desktop=True)
    service.settings.app_debug = True
    assert await service.verify_code(PHONE, "123456", "login")
    service._client.send_sms_with_options.assert_not_called()


async def test_provider_exception_does_not_retry_or_leak(service, store):
    sdk = service._client.send_sms_with_options
    sdk.side_effect = TimeoutError(f"{PHONE} {CODE}")
    with patch.object(sms, "logger") as logger, pytest.raises(SMSServiceError) as error:
        await service.send_verification_code(PHONE, "login", desktop=True)
    sdk.assert_called_once()
    runtime = sdk.call_args.args[1]
    assert not runtime.autoretry and runtime.max_attempts == 1
    assert not store.exists(service._get_redis_key(PHONE, "login"))
    for private in (PHONE, CODE):
        assert private not in str(logger.mock_calls) + str(error.value.details)


def test_concurrent_cross_channel_login(service, store):
    assert asyncio.run(service.send_verification_code(PHONE, "login"))

    def verify(index):
        return asyncio.run(service.verify_code(PHONE, CODE, "login", desktop=bool(index % 2)))

    with ThreadPoolExecutor(max_workers=8) as workers:
        assert sum(workers.map(verify, range(16))) == 1


async def test_sms_redis_and_sdk_off_event_loop(service, store, monkeypatch):
    loop_thread = threading.get_ident()
    calls = []

    def redis_client():
        calls.append(("redis", threading.get_ident()))
        return store

    def provider(*args):
        calls.append(("sdk", threading.get_ident()))
        return True

    monkeypatch.setattr(sms, "get_redis_client", redis_client)
    monkeypatch.setattr(service, "_send_sms_request", provider)
    assert await service.send_verification_code(PHONE, "login", desktop=True)
    assert await service.verify_code(PHONE, CODE, "login", desktop=True)
    assert [name for name, _ in calls] == ["redis", "sdk", "redis"]
    assert all(thread != loop_thread for _, thread in calls)
