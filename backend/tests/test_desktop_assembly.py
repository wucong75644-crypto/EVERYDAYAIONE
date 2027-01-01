"""Check opt-in routing and contract without running the application lifespan."""
import json
import logging
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from api.routes.desktop import DesktopServices
from core.desktop_privacy import AccessFilter, filter_event
from main import create_app
from services.desktop_contract import export


def test_config_and_docs():
    doc = export()
    assert doc == json.loads((Path(__file__).parents[2]/'docs/document/xiaolan-openapi.json').read_text())
    assert len(doc['paths']) == 31
    upload = doc['paths']['/api/desktop/workspace/upload']['post']
    assert {p['name'] for p in upload['parameters']} >= {'X-Org-Id', 'Idempotency-Key'}
    assert upload['security'] == [{'DesktopSession': []}]
    edit = doc['paths']['/api/v1/images/edits']['post']['requestBody']['content']
    assert set(edit) == {'multipart/form-data', 'application/json'}
    assert 'image_asset_ids' in edit['application/json']['schema']['required']
    routes = {r.path for r in create_app().routes}
    assert not routes.intersection(doc['paths'])
    deps = DesktopServices(**{name: Mock() for name in DesktopServices.__annotations__})
    deps.sessions.access.return_value = 'employee'
    deps.ledger.status.return_value = dict(phase='confirmed', actual=1, usage={})
    deps.wecom.page.return_value = HTMLResponse('QR', headers={
        'content-security-policy': "frame-ancestors https://allowed.example; script-src 'nonce-test'",
        'referrer-policy': 'no-referrer',
    })
    app = create_app(desktop=deps)
    assert set(doc['paths']) <= {route.path for route in app.routes}
    client = TestClient(app)
    try:
        page = client.get('/api/desktop/auth/qr?ticket=example')
        assert 'x-frame-options' not in page.headers
        assert page.headers['referrer-policy'] == 'no-referrer'
        assert 'allowed.example' in page.headers['content-security-policy']
        response = client.get('/api/desktop/requests/'+str(uuid4()),
                              headers={'Authorization': 'Bearer demo', 'X-Org-Id': 'org'})
        assert response.status_code == 200, response.text
        assert response.headers['x-frame-options'] == 'SAMEORIGIN'
        assert deps.enforce_limit.call_args.args[1] == '/api/desktop/requests/{request_id}'
        assert response.json()['actual'] == 1
    finally:
        client.close()


def test_sensitive_events_are_not_forwarded():
    for path in ('/api/auth/wecom/callback', '/api/desktop/auth/qr', '/api/v1/chat/completions'):
        rec = logging.LogRecord('uvicorn.access', 20, '', 1, '%s %s %s %s %s',
                                ('client','GET',path+'?marker','1.1',200), None)
        assert AccessFilter().filter(rec) and 'marker' not in rec.getMessage()
        assert filter_event({'request': {'url': 'https://example.org'+path}}, {}) is None
    assert filter_event({'transaction': '/api/health'}, {}) is not None


def test_sensitive_provider_urls(caplog):
    from core.desktop_privacy import protect_http_logs
    protect_http_logs()
    with caplog.at_level(logging.DEBUG):
        for name in ('httpx', 'httpcore.http11', 'httpcore.http2'):
            log = logging.getLogger(name)
            for field in ('corpsecret', 'access_token', 'taskId', 'Signature'):
                log.info("HTTP Request: GET %s", 'https://example.org/?'+field+'=marker')
                log.debug("headers %r", ('/?'+field+'=marker').encode())
        logging.getLogger("httpx").info("normal request")
    assert "marker" not in caplog.text
    assert "normal request" in caplog.text


def test_chat_byte_limits_contract():
    paths = export()['paths']
    models = paths['/api/v1/models']['get']['responses']['200']['content']['application/json']
    caps = models['schema']['properties']['data']['items']['properties']['capabilities']['properties']
    chat = paths['/api/v1/chat/completions']['post']
    for key, size in [('max_chat_request_bytes', 8388608), ('max_inline_media_request_bytes', 4194304)]:
        assert caps[key]['type'] == 'integer' and caps[key]['example'] == size
        assert key in chat['description'] and str(size) in chat['description']
    assert 'invalid_request' in chat['responses']['400']['description']
    busy = chat['responses']['503']
    assert 'media_capacity' in busy['description']
    assert busy['headers']['Retry-After']['schema']['const'] == 3


def test_image_queue_contract():
    doc = export()
    paths = doc['paths']
    assert doc['info']['version'] == '1.10.0-rc.1'
    assert doc['x-desktop-websocket']['event'] == 'desktop.image.updated'
    bootstrap = paths['/api/desktop/bootstrap']['get']['responses']['200']['content']['application/json']
    flags = bootstrap['schema']['properties']['capabilities']['properties']
    for name in ('workspace', 'workspace_chat', 'workspace_edit', 'workspace_outputs'):
        assert flags[name]['type'] == 'boolean'
    models = paths['/api/v1/models']['get']['responses']['200']['content']['application/json']
    item = models['schema']['properties']['data']['items']
    assert item['properties']['capabilities']['properties']['async_queue']['type'] == 'boolean'
    for action in ('generations', 'edits'):
        post = paths['/api/v1/images/' + action]['post']
        prefer, = [p for p in post['parameters'] if p['name'] == 'Prefer']
        assert not prefer['required'] and prefer['schema']['enum'] == ['respond-async']
        assert '200' in post['responses']
        content = post['responses']['202']['content']['application/json']
        assert content['schema']['properties']['phase']['enum'] == ['queued', 'running']
        assert content['example']['actual'] is None
    cancel = paths['/api/desktop/requests/{request_id}/cancel']['post']
    assert 'requestBody' not in cancel
    assert '409' in cancel['responses']
    assert 'Idempotency-Key' not in {param['name'] for param in cancel['parameters']}


def test_kie_receipt_contract():
    paths = export()['paths']
    for endpoint in ('lookup', '{request_id}'):
        response = paths['/api/desktop/requests/' + endpoint]['get']['responses']['200']
        receipt = response['content']['application/json']['schema']
        assert receipt['properties']['actual']['type'] == ['integer', 'null']
        usage = receipt['properties']['usage']
        assert not usage.get('required')
        for key in ('kie_cost_micros', 'kie_carry_micros'):
            field = usage['properties'][key]
            assert field['type'] == 'integer' and field['minimum'] == 0
        assert usage['properties']['kie_carry_micros']['maximum'] == 999999
