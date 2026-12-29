"""Single-sampling dispatch evidence. Never a provider parameter or a delivery receipt."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar


class DispatchEvidence:
    """One event loop and one request. Both transitions are synchronous, with no yield."""

    def __init__(self):
        self._state = 'open'

    def mark_possible(self):
        # A late child cannot cross a sealed boundary, nor can a second request start.
        if self._state != 'open':
            raise asyncio.CancelledError
        self._state = 'possible'

    def seal_if_unsent(self) -> bool:
        if self._state != 'open':
            return False
        self._state = 'sealed'
        return True


_pending: ContextVar[DispatchEvidence | None] = ContextVar('pending_http_dispatch', default=None)


@contextmanager
def bind_dispatch(evidence):
    token = _pending.set(evidence)
    try:
        yield
    finally:
        _pending.reset(token)


def mark_http_possible():
    evidence = _pending.get()
    if evidence is not None:
        evidence.mark_possible()
