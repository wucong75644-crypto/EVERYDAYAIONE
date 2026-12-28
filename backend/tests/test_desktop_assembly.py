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
    assert len(doc['paths']) == 21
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
