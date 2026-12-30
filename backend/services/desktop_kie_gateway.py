"""Opt-in desktop adapter binding, outside the website's model registry."""
from time import monotonic

from core.db_scope import DatabaseAccessKind, DatabaseScope, _scoped_cursor
from services.adapters.types import ModelProvider, ProviderUnavailableError
from services.desktop_kie_models import KIE_CHATS
from services.model_gateway import ModelGatewaySession


def carry_ready(pool):
    # Cache only the schema probe. Membership is checked afresh on each request,
    # and reserve must actually lock this employee's carry row before dispatch.
    if monotonic() < getattr(pool, '_kie_ready_until', 0):
        return True
    try:
        with _scoped_cursor(pool, DatabaseScope(None, None, DatabaseAccessKind.WORKER)) as cur:
            cur.execute("""SELECT relrowsecurity AND relforcerowsecurity
                    AND has_table_privilege(oid, 'SELECT')
                    AND has_table_privilege(oid, 'INSERT')
                    AND has_column_privilege(oid, 'carry_micros', 'UPDATE')
                    AS ready FROM pg_class WHERE oid=to_regclass('public.desktop_kie_carry')""")
            row = cur.fetchone()
            ready = bool(row and row['ready'] is True)
        if ready:
            pool._kie_ready_until = monotonic() + 30
        return ready
    except Exception:
        return False


class _Adapter:
    def __init__(self, model, key):
        self.model, self._key = model, key

    def stream_chat(self, **args):
        from services.desktop_kie_provider import stream_kie
        return stream_kie(self.model, self._key, args)

    async def close(self):
        self._key = None


class KieSession(ModelGatewaySession):
    """Desktop aliases do not belong to the website registry or its default circuit."""

    def _check_provider_available(self):
        from services.circuit_breaker import is_provider_available
        if not is_provider_available(ModelProvider.KIE):
            raise ProviderUnavailableError('Provider circuit is open', provider=ModelProvider.KIE)

    def _record_breaker(self, *, success, error=None):
        from services.circuit_breaker import get_breaker
        breaker = get_breaker(ModelProvider.KIE)
        if success:
            breaker.record_success()
        else:
            breaker.record_failure()


class DesktopGateway:
    def __init__(self, gateway, api_key):
        self._gateway, self._key = gateway, api_key

    def open_chat(self, request):
        if request.model_id not in KIE_CHATS:
            return self._gateway.open_chat(request)
        # Use the canonical session and its shared concurrency gate. Never ask
        # the website factory to resolve an unregistered alias to its default.
        return KieSession(_Adapter(request.model_id, self._key), request, provider='kie')
