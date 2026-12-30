"""Desktop images: one Kie submission per reserved request, no website side effects."""

import asyncio
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from uuid import UUID

import httpx
from loguru import logger
from PIL import Image

from services.adapters.kie.client import KieAPIError
from services.adapters.kie.image_adapter import KieImageAdapter
from services.adapters.kie.models import CreateTaskRequest, TaskState
from services.desktop_inference import InferenceError
from services.desktop_sessions import Denied
from services.handlers.image_request_settings import (
    build_image_generate_kwargs,
    resolve_image_generation_settings,
)
from services.workspace_coordination import finish_file_io

MAX_REFERENCE = 30_000_000
MAX_BODY = 32_000_000
MAX_OUTPUT = 12_000_000
MAX_FILES = 16
MAX_PIXELS = 16_000_000
MAX_EDGE = 8192


@dataclass(frozen=True, repr=False)
class Reference:
    content: bytes
    mime: str


def low_memory():
    # Allow headroom for two workers decoding 16 MP images, upload buffers and JSON.
    try:
        with Path('/proc/meminfo').open() as stats:
            for line in stats:
                if line.startswith('MemAvailable:'):
                    return int(line.split()[1]) < 384 * 1024
    except (OSError, ValueError, IndexError):
        pass  # Systems without Linux memory stats still have the worker limit.
    return False


def checked_image(data: bytes, mime: str, maximum: int, *,
                  formats=('JPEG', 'PNG'), max_pixels=MAX_PIXELS) -> Reference:
    """Validate the actual image, including compressed pixels, before any reservation."""
    if not data or len(data) > maximum:
        raise ValueError('Invalid image length')
    actual = inspect_image_source(BytesIO(data), mime, formats=formats, max_pixels=max_pixels)
    return Reference(data, actual)


def inspect_image_source(source, mime, *, formats, max_pixels, dimensions=None):
    """Check inline buffers and locked workspace paths using identical decoder rules."""
    with Image.open(source, formats=formats) as image:
        if (max(image.size) > MAX_EDGE or image.width * image.height > max_pixels
                or getattr(image, 'n_frames', 1) != 1):
            raise ValueError('Invalid image dimensions')
        actual = Image.MIME[image.format]
        if mime not in (actual, 'application/octet-stream'):
            raise ValueError('Invalid image type')
        if dimensions is not None:
            dimensions.append(image.size)
        image.verify()
    with Image.open(source, formats=formats) as image:
        image.load()
    return actual


def _trusted(url, hosts):
    # Require the exact authority, no embedded credentials, redirect or alternate port.
    if not isinstance(url, str) or len(url) > 8192 or re.search(r'[\x00-\x20\\#]', url):
        raise ValueError('Invalid media location')
    parsed = httpx.URL(url)
    if (not parsed.is_absolute_url or parsed.scheme != 'https'
            or parsed.host not in hosts or not url.startswith(f'https://{parsed.host}/')):
        raise ValueError('Untrusted media location')
    return parsed


class PrivateReferences:
    """A dedicated private OSS bucket must expire desktop-input/ via lifecycle policy.

    The read grant is shorter than object lifetime. A crash or unknown supplier
    result leaves only expiring private objects, never a workspace/CDN copy.
    """

    def __init__(self, bucket, *, host: str, ttl_seconds: int):
        if not 0 < ttl_seconds <= 3600 or not host:
            raise ValueError('Invalid reference storage settings')
        self.bucket = bucket
        self.host = host
        self.ttl = ttl_seconds

    async def put(self, key, ref):
        await finish_file_io(self.bucket.put_object, key, ref.content, headers={
            'Content-Type': ref.mime,
            'x-oss-object-acl': 'private',
            'Cache-Control': 'private, no-store',
        })
        return await finish_file_io(self.sign, key)

    def sign(self, key):
        # Never persist read grants. Sign again only when a queued job starts.
        url = self.bucket.sign_url('GET', key, self.ttl)
        parsed = _trusted(url, {self.host})
        if not parsed.query or parsed.path != '/' + key:
            raise ValueError('Invalid signed read URL')
        return url

    async def cleanup_recovered(self, request_id):
        # All possible keys are confined to one original UUID. Do not list the bucket.
        prefix = f'desktop-input/{UUID(str(request_id)).hex}/'
        try:
            await finish_file_io(self.bucket.batch_delete_objects,
                                 [prefix + str(i) for i in range(MAX_FILES)])
        except Exception:
            logger.warning('Recovered image cleanup deferred to lifecycle')

    async def cleanup(self, keys):
        for key in keys:
            try:
                await finish_file_io(self.bucket.delete_object, key)
            except Exception:
                # Deletion must not change an already committed charge or prompt a retry.
                logger.warning('Desktop temporary image deletion deferred to lifecycle')


def quote_image(model, size, edit):
    settings = resolve_image_generation_settings({
        'model': model, 'resolution': '1K',
        'aspect_ratio': 'auto' if size == 'auto' else '1:1',
    }, edit)
    if (settings['model_id'] != model or settings['resolution'] != '1K'
            or settings['num_images'] != 1 or type(settings['total_credits']) is not int
            or settings['total_credits'] <= 0):
        raise InferenceError(503, 'service_unavailable', '图片定价暂不可用')
    return settings


def _validate(client, settings, prompt, references):
    adapter = KieImageAdapter(client, settings['model_id'])
    params = build_image_generate_kwargs(prompt, references, settings, 'png', '', True)
    adapter.validate_prompt(prompt)
    adapter.validate_size(params['size'])
    adapter.validate_resolution(params['resolution'])
    adapter.validate_format(params['output_format'])
    # The adapter checks only input count at this boundary. Never construct
    # the upstream request from asset IDs.
    adapter.validate_image_urls(references)
    if bool(references) != adapter.requires_image_input:
        raise ValueError('Invalid reference count')
    return adapter, params


def _prepare(client, settings, prompt, urls):
    adapter, params = _validate(client, settings, prompt, urls)
    payload = adapter._build_input_params(
        prompt, params['image_urls'], params['size'], params['output_format'], params['resolution'],
    )
    return CreateTaskRequest(model=adapter.model_id, input=payload)


class DesktopImages:
    def __init__(self, *, client, storage, result_hosts, wait_seconds=120, poll_seconds=2,
                 callback_url=None):
        if not result_hosts or not 0 < poll_seconds <= wait_seconds <= 600:
            raise ValueError('Missing media hosts or invalid timeout')
        self.client = client
        self.storage = storage
        self.result_hosts = frozenset(result_hosts)
        self.wait = wait_seconds
        self.interval = poll_seconds
        self.callback_url = callback_url

    async def _download(self, url):
        # Transport only. No ambient proxy, redirects, cookies, request or signed URL logs.
        target = _trusted(url, self.result_hosts)
        request = httpx.Request('GET', target, headers={'Accept-Encoding': 'identity'})
        async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
            response = await transport.handle_async_request(request)
            try:
                if response.status_code != 200 or response.headers.get('content-encoding', 'identity') != 'identity':
                    raise ValueError('Invalid result response')
                if int(response.headers.get('content-length', 0)) > MAX_OUTPUT:
                    raise ValueError('Result too large')
                data = BytesIO()
                async for chunk in response.aiter_raw():
                    if data.tell() + len(chunk) > MAX_OUTPUT:
                        raise ValueError('Result too large')
                    data.write(chunk)
                mime = response.headers.get('content-type', '').partition(';')[0].lower()
                return await asyncio.to_thread(checked_image, data.getvalue(), mime, MAX_OUTPUT)
            finally:
                await response.aclose()

    async def _receipt(self, provider_id, model_id):
        # An authenticated query, not an untrusted callback body, is the receipt.
        receipt = await self.client.query_task(provider_id)
        if (not receipt.is_success or receipt.task_id != provider_id
                or receipt.model not in (None, model_id)):
            raise ValueError('Invalid task receipt')
        return receipt

    async def _result(self, receipt):
        results = receipt.result_urls
        if not isinstance(results, list) or len(results) != 1:
            raise ValueError('Expected one result')
        return await self._download(results[0])

    async def retrieve(self, provider_id, model_id):
        # Read-only after original settlement. No Operation or task creation here.
        try:
            async with asyncio.timeout(self.wait):
                receipt = await self._receipt(provider_id, model_id)
                if receipt.state != TaskState.SUCCESS:
                    raise ValueError('Result no longer available')
                return await self._result(receipt)
        except (TimeoutError, httpx.TimeoutException):
            raise InferenceError(504, 'upstream_timeout', '原图取回超时，请稍后查原单') from None
        except Exception:
            raise InferenceError(502, 'image_result_unavailable', '原图暂不可取或已过期，请核对原单') from None

    async def _check(self, op, provider_id, model_id, maximum):
        receipt = await self._receipt(provider_id, model_id)
        if receipt.state == TaskState.FAIL:
            await op.failed()
        elif receipt.state == TaskState.SUCCESS:
            # Charge for confirmed generation only once, separate from result delivery.
            await op.finish(maximum, {'images': 1})
        return receipt

    async def reconcile(self, op, provider_id, model_id, maximum):
        """Only the trusted recovery worker supplies the original task and frozen price."""
        async with asyncio.timeout(self.wait):
            receipt = await self._check(op, provider_id, model_id, maximum)
        terminal = receipt.state in (TaskState.SUCCESS, TaskState.FAIL)
        if terminal and self.storage and model_id.endswith('-image-to-image'):
            await self.storage.cleanup_recovered(op.request_id)
        return terminal

    def validate_edit(self, settings, prompt, asset_ids):
        try:
            _validate(self.client, settings, prompt, asset_ids)
        except ValueError:
            raise InferenceError(400, 'invalid_request', '请检查模型参数和参考图') from None

    async def stage(self, request_id, settings, prompt, refs):
        # The only persisted reference identifiers are the original UUID and index.
        keys, urls = [], []
        try:
            async with asyncio.timeout(self.wait):
                for index, ref in enumerate(refs):
                    key = f'desktop-input/{UUID(str(request_id)).hex}/{index}'
                    keys.append(key)
                    urls.append(await self.storage.put(key, ref))
                _prepare(self.client, settings, prompt, urls)
            return keys
        except (Exception, asyncio.CancelledError) as exc:
            if keys:
                await self.storage.cleanup(keys)
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, ValueError):
                raise InferenceError(400, 'invalid_request', '请检查模型参数和参考图') from None
            raise InferenceError(503, 'service_unavailable', '暂时无法保存图片请求') from None

    async def _create(self, op, prepared):
        accepted = await self.client.create_task_once(prepared)
        if not accepted.is_success or not accepted.task_id:
            raise ValueError('Missing task receipt')
        await op.accepted(accepted.task_id)
        return accepted.task_id

    async def submit_queued(self, op, model_id, payload, maximum, *, workspace_urls=()):
        # Never wait for the generated media or download it in the queue worker.
        try:
            count = len(payload['references'])
            if count and workspace_urls or len(workspace_urls) != len(payload.get('image_asset_ids', [])):
                raise ValueError('Queued image reference mismatch')
            settings = quote_image(model_id, payload['size'], bool(count or workspace_urls))
            if settings['total_credits'] != maximum or max(count, len(workspace_urls)) > MAX_FILES:
                raise ValueError('Queued image policy changed')
            urls = list(workspace_urls)
            for index in range(count):
                key = f'desktop-input/{UUID(str(op.request_id)).hex}/{index}'
                urls.append(await finish_file_io(self.storage.sign, key))
            prepared = _prepare(self.client, settings, payload['prompt'], urls)
            if self.callback_url:
                prepared = prepared.model_copy(update={'callBackUrl': self.callback_url})
        except Exception:
            await op.failed()
            raise InferenceError(503, 'service_unavailable', '无法准备队列图片任务') from None
        await op.dispatch()
        try:
            async with asyncio.timeout(self.wait):
                return await self._create(op, prepared)
        except (Exception, asyncio.CancelledError) as exc:
            if isinstance(exc, KieAPIError) and exc.status_code in (400, 401, 402, 403, 422, 429):
                await op.failed()
            else:
                await op.uncertain()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise InferenceError(502, 'upstream_error', '请查询图片原单') from None

    async def generate(self, op, settings, prompt, refs, reauthorize, *, workspace_urls=()):
        keys = []
        submitting = False
        submitted = False
        terminal = False
        try:
            async with asyncio.timeout(self.wait):
                urls = list(workspace_urls)
                for index, ref in enumerate(refs):
                    key = f'desktop-input/{UUID(str(op.request_id)).hex}/{index}'
                    keys.append(key)
                    urls.append(await self.storage.put(key, ref))
                    del ref
                prepared = _prepare(self.client, settings, prompt, urls)
                await reauthorize(before_submit=True)
                submitting = True
                await op.dispatch()
                submitted = True
                try:
                    provider_id = await self._create(op, prepared)
                except KieAPIError as exc:
                    if exc.status_code in (400, 401, 402, 403, 422, 429):
                        await op.failed()
                        terminal = True
                    raise
                while True:
                    receipt = await self._check(
                        op, provider_id, settings['model_id'], settings['total_credits'],
                    )
                    if receipt.state == TaskState.FAIL:
                        terminal = True
                        raise InferenceError(502, 'upstream_error', '图片生成失败')
                    if receipt.state == TaskState.SUCCESS:
                        terminal = True
                        break
                    await asyncio.sleep(self.interval)
                image = await self._result(receipt)
                await reauthorize()
                await op.check()
                return image
        except (Exception, asyncio.CancelledError) as exc:
            if not submitting:
                await op.failed()
            elif submitted and not terminal:
                await op.uncertain()
            if isinstance(exc, (InferenceError, Denied, asyncio.CancelledError)):
                raise
            if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                raise InferenceError(504, 'upstream_timeout', '图片请求超时，请按原请求号核对') from None
            raise InferenceError(502, 'upstream_error', '图片服务暂不可用') from None
        finally:
            if keys and (not submitted or terminal):
                await self.storage.cleanup(keys)
