"""Local image → real MCP protocol → existing storage → video input contract."""
import base64
from contextlib import asynccontextmanager
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import NAMESPACE_URL, uuid5

from PIL import Image
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from services import kie_mcp_upload as upload
from services import kie_video_mcp as service
from services import storage_service
from services.oss_service import OSSService
from tests.test_kie_video_mcp import FakeRedis, FakeStore

spec = importlib.util.spec_from_file_location('upload_bridge', Path(__file__).resolve().parents[2] / 'scripts/kie-mcp-bridge.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def image_bytes(format='PNG'):
    buffer = io.BytesIO()
    Image.new('RGB', (8, 8), 'green').save(buffer, format=format)
    return buffer.getvalue()


@pytest.fixture
def oss(monkeypatch):
    # Exercise the real upload_bytes/get_url implementation, mocking only network storage.
    instance = OSSService.__new__(OSSService)
    instance.cdn_domain = 'cdn.everydayai.com.cn'
    instance.bucket = Mock()
    instance.bucket.put_object.return_value = SimpleNamespace(etag='test-etag')
    monkeypatch.setattr(storage_service, 'get_oss_service', lambda: instance)
    return instance


@pytest.mark.parametrize('format,mime', [('PNG', 'image/png'), ('JPEG', 'image/jpeg'), ('GIF', 'image/gif'), ('WEBP', 'image/webp')])
async def test_upload_reuses_storage_without_reencoding_image(oss, format, mime):
    content = image_bytes(format)
    result = await upload.upload_image_data(f'data:{mime};base64,' + base64.b64encode(content).decode())
    key, stored = oss.bucket.put_object.call_args.args
    owner = str(uuid5(NAMESPACE_URL, 'everydayai:personal-kie-mcp'))
    import hashlib
    assert key.startswith('personal/' + hashlib.md5(owner.encode()).hexdigest()[:8] + '/images/uploaded/')
    assert stored == content
    assert result == {'url': oss.get_url(key), 'content_type': mime, 'size': len(content)}
    assert oss.bucket.put_object.call_args.kwargs['headers']['Content-Type'] == mime


@pytest.mark.parametrize('data', ['', '!!!', 'data:image/png,abc', 'data:text/plain;base64,eA==',
                                  base64.b64encode(b'not an image').decode(),
                                  'data:image/jpeg;base64,' + base64.b64encode(image_bytes()).decode()])
async def test_invalid_images_do_not_upload_or_generate(oss, monkeypatch, data):
    provider = AsyncMock()
    monkeypatch.setattr(service, 'kie_request', provider)
    with pytest.raises(ValueError):
        await service.upload_image(data)
    oss.bucket.put_object.assert_not_called()
    provider.assert_not_awaited()


async def test_size_limit_checked_before_decoding(monkeypatch, oss):
    monkeypatch.setattr(upload.StorageService, 'MAX_FILE_SIZE', 5)
    with pytest.raises(ValueError, match='10MB'):
        await upload.upload_image_data(base64.b64encode(image_bytes()).decode())
    oss.bucket.put_object.assert_not_called()


async def test_storage_failure_never_returns_guessed_url(oss, monkeypatch):
    from core.exceptions import ExternalServiceError
    oss.bucket.put_object.side_effect = RuntimeError('storage unavailable')
    provider = AsyncMock()
    monkeypatch.setattr(service, 'kie_request', provider)
    with pytest.raises(ExternalServiceError):
        await service.upload_image(base64.b64encode(image_bytes()).decode())
    provider.assert_not_awaited()


@pytest.mark.parametrize('model,mode', [
    ('kling-3.0/video', 'frames'),
    ('wan/3-0-video-prime', 'frames'),
    ('wan/3-0-video', 'frames'),
    ('wan/3-0-video-prime', 'references'),
    ('wan/3-0-video', 'references'),
    ('kling-4.0/keyframe-to-video', 'frames'),
    ('kling-4.0/reference-to-video', 'references'),
    ('happywan/video', 'frames'),
    ('happywan/video-prime', 'frames'),
    ('happywan/video-prime', 'references'),
])
async def test_uploaded_first_last_and_reference_order_keep_request_deduplication(oss, monkeypatch, model, mode):
    urls = [(await service.upload_image(base64.b64encode(image_bytes()).decode()))['url'] for _ in range(2)]
    monkeypatch.setattr(service, 'store', FakeStore())
    monkeypatch.setattr(service.RedisClient, 'get_client', AsyncMock(return_value=FakeRedis()))
    monkeypatch.setattr(service, 'get_settings', lambda: SimpleNamespace(kie_mcp_callback_base_url='https://example.com'))
    provider = AsyncMock(return_value={'taskId': 'ordered-reference-task'})
    monkeypatch.setattr(service, 'kie_request', provider)
    args = {'image_url': urls[0], 'end_image_url': urls[1]} if mode == 'frames' else {'reference_image_urls': urls}
    if model.startswith('kling-4.0/'):
        args['sound'] = True
    result = await service.create_video('uploaded-images-order', 'A product rotates slowly', model=model, **args)
    params = provider.call_args.kwargs['json']['input']
    if mode == 'references':
        assert params['image_urls' if model == 'kling-4.0/reference-to-video' else 'reference_image_urls'] == urls
    elif model == 'kling-3.0/video':
        assert params['image_urls'] == urls
    else:
        assert [params['first_frame_url'], params['last_frame_url']] == urls
    assert result['task_id'] == 'ordered-reference-task'
    assert (await service.create_video('uploaded-images-order', 'A product rotates slowly', model=model, **args))['reused']
    assert provider.await_count == 1


def test_bridge_protocol_upload_and_image_to_video(monkeypatch, tmp_path, oss):
    settings = SimpleNamespace(kie_mcp_token='x' * 40, kie_api_key='not-used', kie_mcp_callback_base_url='https://example.com')
    monkeypatch.setattr(service, 'get_settings', lambda: settings)
    store = FakeStore()
    monkeypatch.setattr(service, 'store', store)
    monkeypatch.setattr(service.RedisClient, 'get_client', AsyncMock(return_value=FakeRedis()))
    provider = AsyncMock(return_value={'taskId': 'uploaded-image-task'})
    monkeypatch.setattr(service, 'kie_request', provider)
    path = tmp_path / '测试 商品.png'
    path.write_bytes(image_bytes())
    token = tmp_path / 'token'
    token.write_text(settings.kie_mcp_token)
    token.chmod(0o600)
    test_mcp = service.PlayerMCP('KIE upload integration', stateless_http=True,
                                 json_response=True, streamable_http_path='/')
    for function in (service.upload_image, service.create_video, service.wait_video_task, service.show_video):
        test_mcp.tool()(function)

    @asynccontextmanager
    async def lifespan(app):
        async with test_mcp.session_manager.run():
            yield

    app = Starlette(routes=[Mount('/api/kie-mcp', service.BearerAuth(test_mcp.streamable_http_app()))], lifespan=lifespan)
    # A real stdio client waits for the matching JSON-RPC ID, not for a synchronous
    # main-loop iteration or the most recently printed response.
    from queue import Queue
    replies = Queue()
    class ProtocolOutput(io.StringIO):
        pending = ''
        def write(self, text):
            written = super().write(text)
            self.pending += text
            while '\n' in self.pending:
                line, self.pending = self.pending.split('\n', 1)
                if line:
                    replies.put(json.loads(line))
            return written
    output = ProtocolOutput()
    received = {}
    def response_for(request_id):
        while request_id not in received:
            reply = replies.get(timeout=10)
            received[reply['id']] = reply
        return received[request_id]['result']
    uploaded_url = None

    def messages():
        nonlocal uploaded_url
        yield json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}}})
        yield json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        listed = response_for(2)['tools']
        assert 'upload_local_image' in {tool['name'] for tool in listed}
        yield json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
            'name': 'upload_local_image', 'arguments': {'local_path': str(path)}}})
        result = response_for(3)
        assert not result.get('isError')
        uploaded_url = json.loads(result['content'][0]['text'])['url']
        yield json.dumps({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {
            'name': 'create_video', 'arguments': {'request_key': 'local-image-protocol',
                'prompt': 'A green product slowly rotates', 'model': 'kling-2.6/image-to-video', 'image_url': uploaded_url}}})
        created = response_for(4)
        assert not created.get('isError')
        assert json.loads(created['content'][0]['text'])['task_id'] == 'uploaded-image-task'
        # Simulate the existing background worker's completion, not a real paid job.
        row = store.rows['local-image-protocol']
        row.update(state='success', storage_state='stored', archived_urls=['https://cdn.everydayai.com.cn/personal/test/video.mp4'])
        for index, name in enumerate(('wait_video_task', 'show_video'), 5):
            yield json.dumps({'jsonrpc': '2.0', 'id': index, 'method': 'tools/call', 'params': {
                'name': name, 'arguments': {'task_id': 'uploaded-image-task'}}})

    with TestClient(app) as client:
        def open_request(request, timeout):
            response = client.post('/api/kie-mcp/', content=request.data, headers=dict(request.header_items()))
            assert response.status_code == 200
            wrapper = Mock()
            wrapper.__enter__ = Mock(return_value=wrapper)
            wrapper.__exit__ = Mock(return_value=None)
            wrapper.read.return_value = response.content
            return wrapper

        opener = Mock()
        opener.open.side_effect = open_request
        monkeypatch.setattr(bridge.urllib.request, 'build_opener', Mock(return_value=opener))
        monkeypatch.setattr(bridge.sys, 'argv', ['bridge', 'https://example.com/api/kie-mcp/', str(token)])
        monkeypatch.setattr(bridge.sys, 'stdin', messages())
        monkeypatch.setattr(bridge.sys, 'stdout', output)
        bridge.main()
    assert provider.await_count == 1
    params = provider.call_args.kwargs['json']['input']
    assert params['image_urls'] == [uploaded_url]
    assert params['sound'] is False
    final = response_for(6)
    assert json.loads(final['content'][0]['text'])['video_urls'] == ['https://cdn.everydayai.com.cn/personal/test/video.mp4']
    assert str(path) not in output.getvalue()
