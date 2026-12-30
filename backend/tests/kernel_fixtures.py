"""Prepare worker imports once per pytest session that needs a real kernel."""
from pathlib import Path
import subprocess
import sys

import pytest


# Explicit imports register a separate FixtureDef per consumer module.
# All those definitions share the same pytest Session, including failed setup.
_preparation = pytest.StashKey[Exception | None]()


@pytest.fixture(scope="session")
def kernel_dependencies(request):
    stash = request.session.stash
    if _preparation not in stash:
        try:
            _prepare_worker()
        except Exception as error:
            stash[_preparation] = error
            raise
        stash[_preparation] = None
    error = stash[_preparation]
    if error is not None:
        raise error


def _prepare_worker():
    from services.sandbox.functions import build_sandbox_environment

    # Use the worker's import path without starting its IPC loop. The worker
    # tolerates missing libraries in production, but these tests require both.
    subprocess.run(
        [sys.executable, "-c", (
            "from services.sandbox import sandbox_worker as worker\n"
            "if not (worker._PANDAS_AVAILABLE and worker._MATPLOTLIB_AVAILABLE):\n"
            "    raise ImportError('Sandbox analysis libraries unavailable')"
        )],
        cwd=Path(__file__).resolve().parents[1],
        env=build_sandbox_environment(),
        check=True,
    )


@pytest.fixture
async def empty_kernel_manager():
    """A running manager with no workers, also used for missing-ID checks."""
    from services.sandbox.kernel_manager import KernelManager

    manager = KernelManager()
    await manager.start()
    try:
        yield manager
    finally:
        await manager.shutdown()


@pytest.fixture
def km(kernel_dependencies, empty_kernel_manager):
    """Manager for tests that launch workers."""
    # Cold pandas/matplotlib imports compete with the parallel frontend build.
    # Only bound test startup separately. Execution and cancellation stay unchanged.
    empty_kernel_manager.READY_TIMEOUT = 45.0
    return empty_kernel_manager
