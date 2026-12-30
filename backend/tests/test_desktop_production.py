"""Run the production composition root using only disposable PG/Redis sockets."""
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient

from api.routes.desktop import DesktopServices
from core.config import get_settings
from main import server_app
from services.desktop_contract import export
from tests import test_desktop_full_flow as flow

cluster = flow.cluster
database = flow.database
isolated_redis = flow.isolated_redis
ORIGIN = 'https://everydayai.com.cn'
COMPANY = 'eadc4c11-7e83-4279-a849-cfe0cbf6982b'


def test_company_production_routes_and_tenant_boundary(monkeypatch, cluster, database, isolated_redis):
    settings = get_settings().model_copy(update=dict(
        app_env='production', frontend_url=ORIGIN, wecom_oauth_redirect_uri=ORIGIN+flow.CALLBACK,
        kie_api_key='test-only', dashscope_api_key='test-only', oss_bucket_name='test-bucket',
        oss_access_key_id='test-only', oss_access_key_secret='test-only',
        oss_endpoint='https://oss-cn-hangzhou.aliyuncs.com', oss_region='cn-hangzhou',
    ))
    monkeypatch.setattr('core.database.get_db', lambda: database)
    monkeypatch.setattr('core.database.get_redis_client', lambda: isolated_redis)
    monkeypatch.setattr('services.wecom_oauth_service.get_settings', lambda: settings)
    monkeypatch.setattr('services.desktop_wecom.OrgConfigResolver.get', lambda _, o, k: 'fake-' + k)
    from services.desktop_production import build_production

    from unittest.mock import Mock
    workspace = Mock()
    workspace.available.return_value = True
    monkeypatch.setattr('services.desktop_production.build_workspace', lambda storage, settings, db: workspace)
    other = str(uuid4())
    with psycopg.connect(**cluster) as conn:
        for org in (COMPANY, other):
            conn.execute("""INSERT INTO organizations(id,wecom_corp_id,status,max_members)
                            VALUES(%s,%s,'active',5)""", (org, str(uuid4())))
    deps = build_production(settings)
    assert isinstance(deps, DesktopServices)
    assert deps.sessions.enabled_orgs == {COMPANY}
    assert deps.workspace is workspace and deps.image_queue.workspace is workspace
    assert deps.image_queue.ledger is deps.ledger and deps.ledger.archive_outputs
    caps = deps.catalog(COMPANY, 'employee')['capabilities']
    assert caps['workspace'] and caps['workspace_edit']
    image, = [m for m in deps.catalog.models(COMPANY, 'employee')['data']
              if m['id'] == 'everydayai-image-sunburst']
    assert all(image['capabilities'][flag] for flag in ('async_queue', 'batch_status', 'realtime_notification'))
    monkeypatch.setattr('services.desktop_catalog.video_available', lambda: True)
    assert deps.catalog.models(other, 'employee')['data'] == []
    for concrete in ('wan/3-0-video', 'kling-4.0/reference-to-video', 'kling-4.0/keyframe-to-video'):
        assert deps.catalog.permits(COMPANY, 'employee', concrete)
        assert not deps.catalog.permits(other, 'employee', concrete)
    assert not deps.catalog.permits(COMPANY, 'employee', 'wan/3-0-video-prime')
    assert not deps.catalog.permits(COMPANY, 'employee', 'everydayai-kling-4')
    for missing in ('kie_api_key', 'oss_bucket_name'):
        limited = build_production(settings.model_copy(update={missing: ''}))
        assert limited.videos is None
        assert 'video_generation' not in limited.catalog(COMPANY, 'employee')['capabilities']
        assert not limited.catalog.permits(COMPANY, 'employee', 'wan/3-0-video')
    monkeypatch.setattr('services.desktop_catalog.video_available', lambda: False)
    assert not deps.catalog.permits(COMPANY, 'employee', 'wan/3-0-video')
    for mode in ('text-to-image', 'image-to-image'):
        assert deps.catalog.permits(COMPANY, 'employee', 'gpt-image-2-5-sunburst-' + mode)
        assert not deps.catalog.permits(COMPANY, 'employee', 'gpt-image-2-5-flare-' + mode)
    unavailable = build_production(settings.model_copy(update={'oss_bucket_name': ''}))
    assert unavailable.workspace is None
    assert unavailable.catalog(COMPANY, 'employee')['capabilities']['workspace'] is False
    app = server_app(settings)
    assert set(export()['paths']) <= {r.path for r in app.routes}
    assert app.state.desktop_image_queue.workspace is app.state.desktop_workspace
    assert app.state.desktop_recovery.archive.ledger is app.state.desktop_image_queue.ledger
    # Never start the real site lifespan or load the external WeCom JavaScript.
    client = TestClient(app, follow_redirects=False)
    try:
        denied = client.post(flow.PREFIX+'start', json=dict(flow.START, org_id=other))
        assert denied.status_code == 403
        assert denied.json()['error']['code'] == 'org_forbidden'
        response = client.post(flow.PREFIX+'start', json=dict(flow.START, org_id=COMPANY),
                               headers={'X-Forwarded-Host': 'untrusted.invalid'})
        assert response.status_code == 200
        url = response.json()['qr_page_url']
        assert url.startswith(ORIGIN+flow.PREFIX+'qr?ticket=')
        page = client.get(url)
        assert page.status_code == 200
        policies = page.headers.get_list('content-security-policy')
        assert len(policies) == 1
        assert [x.strip() for x in policies[0].split(';') if 'frame-ancestors' in x] == [
            'frame-ancestors https://everydayai.com.cn http://127.0.0.1:18797'
        ]
        assert 'x-frame-options' not in page.headers
        assert 'untrusted.invalid' not in page.text
        replay = client.get(url)
        assert replay.status_code == 400 and replay.headers['x-frame-options'] == 'SAMEORIGIN'
        assert '18797' not in replay.headers['content-security-policy']
    finally:
        client.close()


def test_non_production_excludes_all_desktop_routes():
    app = server_app(get_settings().model_copy(update={'app_env': 'development'}))
    assert not set(export()['paths']).intersection(r.path for r in app.routes)
    assert not hasattr(app.state, 'desktop_image_client')
