"""Host admission, bounded pagination and cancellation without network IO."""
import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from services import background_admission as admission
from services.background_jobs import FairBackgroundJobs
from services.background_task_worker import BackgroundTaskWorker


def test_process_death_releases_slot(tmp_path):
    pool = admission.HostAdmission('synthetic', 1)
    pool.directory = tmp_path
    script = """
from pathlib import Path
from services.background_admission import HostAdmission
import sys
pool = HostAdmission('synthetic', 1)
pool.directory = Path(sys.argv[1])
slot = pool.acquire()
assert slot is not None
print('locked', flush=True)
sys.stdin.read()
"""
    with subprocess.Popen([sys.executable, '-c', script, str(tmp_path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as worker:
        try:
            assert worker.stdout.readline() == b'locked\n'
            assert pool.acquire() is None
        finally:
            worker.kill()
    fd = pool.acquire()
    assert fd is not None
    os.close(fd)


async def test_pressure_pauses_new_admissions_only_and_recovers(monkeypatch, tmp_path):
    pool = FairBackgroundJobs('test', 4, admission='governance')
    pool.admission.directory = tmp_path
    pressure = Mock(return_value=.31)
    monkeypatch.setattr(admission, 'available_fraction', pressure)
    monkeypatch.setattr(admission, 'sys', SimpleNamespace(platform='linux'))
    finish = asyncio.Event()
    pending = [(i, 'owner', 'project', finish.wait) for i in range(6)]
    pool.dispatch(pending[:1])
    pressure.return_value = .12
    pool.dispatch(pending)
    assert len(pool.jobs) == 1 and not pool.jobs[0].cancelled()
    pressure.return_value = .24
    pool.dispatch(pending)
    assert len(pool.jobs) == 1
    pool.admission.recover_after = 0
    pool.dispatch(pending)
    assert len(pool.jobs) == 2
    await pool.close()
    fd = pool.admission.acquire()
    assert fd is not None
    os.close(fd)


@pytest.mark.parametrize('media', [True, False])
def test_keyset_does_not_skip_after_settlement(media):
    worker = object.__new__(BackgroundTaskWorker)
    records = sorted(str(uuid4()) for _ in range(301))
    expected = records.copy()
    query = Mock()
    for method in ('in_', 'select', 'gt', 'order', 'limit'):
        getattr(query, method).return_value = query
    worker.db = Mock()
    worker.db.table.return_value = query
    def execute():
        after = query.gt.call_args.args[1] if query.gt.called else ''
        assert query.limit.call_args.args[0] == 128
        assert '*' not in query.select.call_args.args[0]
        return SimpleNamespace(data=[{'id': k} for k in records if k > after][:128], count=len(records))
    query.execute.side_effect = execute
    seen = []
    for rows, _ in worker._pending_pages(media_only=media):
        seen.extend(row['id'] for row in rows)
        records.remove(rows[0]['id'])
    assert seen == expected
