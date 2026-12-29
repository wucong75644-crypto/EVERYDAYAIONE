"""Website SMS password recovery with private Redis and PostgreSQL, mocked carrier."""
import secrets

from fastapi.testclient import TestClient

from api.routes.auth import get_auth_service
from core.security import verify_password
from main import create_app
from services.auth_service import AuthService
from tests import test_desktop_full_flow, test_sms_delivery

cluster = test_desktop_full_flow.cluster
database = test_desktop_full_flow.database
isolated_redis = test_sms_delivery.isolated_redis
service = test_sms_delivery.service
store = test_sms_delivery.store


def test_reset_password_exactly_once(database, store, service, monkeypatch):
    phone, code = test_sms_delivery.PHONE, test_sms_delivery.CODE
    with database.pool.connection() as c:
        c.execute('ALTER TABLE users ADD COLUMN phone text, ADD COLUMN password_hash text')
        c.execute("INSERT INTO users(phone, status) VALUES (%s, 'active')", (phone,))
    monkeypatch.setattr('services.auth_service.get_sms_service', lambda: service)
    app = create_app()
    app.dependency_overrides[get_auth_service] = lambda: AuthService(database)
    client = TestClient(app)
    password = 'a2'+secrets.token_hex(7)
    try:
        send = client.post('/api/auth/send-code', json=dict(phone=phone, purpose='reset_password'))
        assert send.status_code == 200
        key = service._get_redis_key(phone, 'reset_password')
        assert store.exists(key)
        endpoint = '/api/auth/reset-password'
        payload = dict(phone=phone, code=code, new_password=password)
        assert client.post(endpoint, json=dict(payload, code='111111')).status_code == 400
        assert store.exists(key)
        assert client.post(endpoint, json=payload).status_code == 200
        assert not store.exists(key)
        assert client.post(endpoint, json=dict(payload, new_password=password+'x')).status_code == 400
        with database.pool.connection() as c:
            row = c.execute('SELECT password_hash FROM users WHERE phone=%s', (phone,)).fetchone()
            assert verify_password(password, row['password_hash'])
        service._client.send_sms_with_options.assert_called_once()
    finally:
        client.close()
