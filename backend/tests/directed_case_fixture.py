"""Scope the synthetic directed host to the test that actually constructs it."""
from functools import cache
import sys

import pytest


def prepare_directed_host():
    """Outside pytest the host retains its existing settings."""


@pytest.fixture(autouse=True)
def directed_host_scope(monkeypatch):
    @cache
    def initialize():
        from core.config import get_settings, settings
        # Only configure the default host. Respect injected settings and never
        # re-enable a revoked tool when a second Actor is built in this test.
        if get_settings() is settings:
            monkeypatch.setattr(settings, "chat_image_async_enabled", True)

    monkeypatch.setattr(sys.modules[__name__], 'prepare_directed_host', initialize)
