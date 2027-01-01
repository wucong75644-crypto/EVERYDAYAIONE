"""Real, isolated template copy and read boundary checks, without model requests."""
from unittest.mock import MagicMock

import pytest

from core.config import get_settings
from services.agent.scheduled_task_agent import ScheduledTaskAgent
from services.file_executor import FileExecutor
from services.tools.resource_access import ResourceAccessBoundary, ResourceRule


@pytest.fixture(params=['scheduled', 'preflight'])
def template(tmp_path, monkeypatch, request):
    monkeypatch.setattr(get_settings(), 'file_workspace_root', str(tmp_path))
    agent = ScheduledTaskAgent(MagicMock(), {
        'id': 'task', 'user_id': 'user', 'org_id': 'org',
        'template_file': {'name': 'approved.csv', 'path': 'templates/original.csv'},
    }, execution_mode=request.param)
    files = FileExecutor(str(tmp_path), 'user', 'org')
    source = files.resolve_safe_path('templates/original.csv')
    source.parent.mkdir()
    source.write_text('date,total\n2026,2\n')
    return agent, source


@pytest.mark.parametrize('change', ['original', 'copy', 'permission'])
async def test_template_bound_to_both_versions(template, change):
    agent, source = template
    binding = await agent._prepare_template()
    boundary = agent._file_boundary()
    binding.verify(boundary)
    assert binding.staged.read_bytes() == source.read_bytes()
    assert binding.relative == 'templates/original.csv'
    assert binding.staged.name == 'approved.csv'
    assert boundary.permits('read', '下载/任务历史/task/prev.csv')
    assert not boundary.permits('read', '下载/任务历史/other/prev.csv')
    if change == 'permission':
        boundary = ResourceAccessBoundary((ResourceRule(('list',), paths=(binding.relative,)),), 'test', True)
    else:
        path = source if change == 'original' else binding.staged
        path.write_text('date,total\n2026,3\n')
    with pytest.raises(PermissionError):
        binding.verify(boundary)


async def test_missing_template_cannot_use_stale_copy(template):
    agent, source = template
    binding = await agent._prepare_template()
    source.unlink()
    with pytest.raises(PermissionError, match="SCHEDULED_TEMPLATE_UNAVAILABLE"):
        await agent._prepare_template()
    with pytest.raises(FileNotFoundError):
        binding.verify(agent._file_boundary())


async def test_template_alias_cannot_change_destination(template):
    agent, source = template
    agent.task['template_file']['name'] = '../bad.csv'
    with pytest.raises((ValueError, PermissionError)):
        await agent._prepare_template()
    assert not (source.parents[1] / 'staging/bad.csv').exists()


async def test_run_staging_exact_owner_and_child_expiry(tmp_path):
    import asyncio
    from contextvars import copy_context
    from core.workspace import resolve_staging_dir, scheduled_staging

    args = (tmp_path, "user", "org", "conversation")
    private = tmp_path / "isolated"
    with scheduled_staging(*args, private):
        captured = copy_context()
        assert await asyncio.to_thread(resolve_staging_dir, *args) == str(private)
        for index in (1, 2, 3):
            other = list(args)
            other[index] = "different"
            assert resolve_staging_dir(*other) != str(private)
        with scheduled_staging(*args, tmp_path / "next"):
            assert resolve_staging_dir(*args) == str(tmp_path / "next")
        assert resolve_staging_dir(*args) == str(private)
    with pytest.raises(PermissionError):
        captured.run(resolve_staging_dir, *args)
    assert resolve_staging_dir(*args) != str(private)
