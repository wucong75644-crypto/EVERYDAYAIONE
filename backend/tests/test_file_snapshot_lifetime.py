"""Workspace snapshot cleanup preserves primary errors and cancellation."""
import asyncio
import errno

import pytest

from services.file_resources import source_snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['failure', 'cancel', 'success'])
async def test_cleanup_failure_does_not_mask_primary_failure_or_cancel(tmp_path, monkeypatch, kind):
    import tempfile
    source = tmp_path / 'report.csv'
    source.write_text('data')
    primary = asyncio.CancelledError() if kind == 'cancel' else ValueError('original parse failure')
    def fail_cleanup(self):
        raise OSError(errno.ENOTEMPTY, 'NAS ghost')
    monkeypatch.setattr(tempfile.TemporaryDirectory, 'cleanup', fail_cleanup)
    with pytest.raises(BaseException) as seen:
        async with source_snapshot(str(source), str(tmp_path / 'staging')):
            if kind != 'success':
                raise primary
    if kind != 'success':
        assert seen.value is primary
    else:
        assert isinstance(seen.value, OSError) and seen.value.errno == errno.ENOTEMPTY
