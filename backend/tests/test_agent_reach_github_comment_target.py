"""A repository README cannot stand in for issue comments."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.agent.agent_reach import service
from services.agent.agent_reach.contracts import ReachError, ReachRequest


@pytest.mark.asyncio
@pytest.mark.parametrize('action,path,code,count', [
    ('read_comments', '', 'UNSUPPORTED_OPERATION', 0),
    ('read_comments', '/issues/2', '', 1), ('read_comments', '/pull/3', '', 1),
    ('read', '/issues/2', '', 1), ('read', '/pull/3', '', 1),
    ('read', '', '', 2), ('auto', '', '', 2), ('search', '', '', 1),
    ('read_comments', '', 'INVALID_CURSOR', 0),
])
async def test_github_dispatch(monkeypatch, action, path, code, count):
    http = AsyncMock()
    monkeypatch.setattr(service, 'PublicHTTP', lambda **_: http)
    settings = SimpleNamespace(agent_reach_platforms='github', agent_reach_timeout_seconds=10,
                               agent_reach_bin_dir='')
    root = 'https://github.com/demo/repo'
    args = {'query': 'demo', 'platform': 'github'} if action == 'search' else {'url': root + path}
    request = ReachRequest(task='检索', action=action, cursor='bad' if code == 'INVALID_CURSOR' else '', **args)
    if action == 'search':
        http.get.return_value = b'{"items":[]}'
    elif action == 'read_comments' and path:
        http.get.return_value = b'[]'
    elif path:
        http.get.return_value = b'{"title":"issue","html_url":"https://github.com/demo/repo/issues/2"}'
    else:
        http.get.side_effect = [b'{"full_name":"demo/repo","html_url":"https://github.com/demo/repo"}',
                                b'{"content":"YWJj"}']
    if code:
        with pytest.raises(ReachError) as error:
            await service.execute(request, settings, timeout=5)
        assert error.value.code == code
    else:
        result = await service.execute(request, settings, timeout=5)
        assert result.status in {'empty', 'success'}
    assert http.get.await_count == count
