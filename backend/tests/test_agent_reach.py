"""Contract, routing and isolation regressions without live accounts."""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from services.agent.agent_reach.contracts import ReachError, ReachItem, ReachRequest, ReachResult, validate_url
from services.agent.agent_reach.service import resolve
from services.agent.agent_reach.social_adapters import query_social
from services.agent.agent_reach.runner import ToolRunner
from services.agent.agent_reach.network import public_address


@pytest.mark.parametrize('url', ['file:///tmp/x', 'https://user:secret@example.com', 'https://example.com:8080', 'https://example.com/\n'])
def test_unsafe_url(url):
    with pytest.raises(ReachError):
        validate_url(url)


@pytest.mark.parametrize('extra', [{'shell':'echo x'}, {'org_id':'forged'}, {'max_results':11}, {'action':'set_like','platform':'twitter'}])
def test_untrusted_input_rejected(extra):
    with pytest.raises((ValidationError, ReachError)):
        ReachRequest.model_validate({'task':'test', **extra})


def test_automatic_route_and_mismatch():
    request = resolve(ReachRequest(task='总结', url='https://www.youtube.com/watch?v=abcdefghijk'))
    assert (request.platform, request.action) == ('youtube', 'transcript')
    with pytest.raises(ReachError):
        resolve(ReachRequest(task='test', platform='github', url='https://x.com/i/status/123'))


def test_source_bounds_and_no_metadata_as_fulltext():
    result = ReachResult('github', 'test', [ReachItem('repo', 'https://github.com/a/b', 'a'*10000, 'metadata')]).to_agent_result()
    assert result.status == 'partial'
    assert result.metadata['sources'][0]['content_kind'] == 'metadata'
    assert result.metadata['sources'][0]['truncated']
    assert len(result.summary) < 6500
    assert 'https://github.com/a/b' in result.summary


@pytest.mark.asyncio
async def test_dns_mixed_public_private_rejected(monkeypatch):
    async def addresses(*args, **kwargs):
        return [(2,1,6,'',('8.8.8.8',443)), (2,1,6,'',('127.0.0.1',443))]
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', addresses)
    with pytest.raises(ReachError, match='内网'):
        await public_address('https://example.com')


class Runner:
    def __init__(self, payload):
        self.payload, self.args = payload, None
    async def run(self, name, args, **kwargs):
        self.args = args
        return self.payload


@pytest.mark.asyncio
async def test_bili_missing_subtitle_is_failure():
    runner = Runner({'ok':True,'data':{'subtitle':{'available':False,'text':'','items':[]}}})
    request = ReachRequest(task='总结', platform='bilibili', action='transcript', url='https://www.bilibili.com/video/BV1234567890')
    with pytest.raises(ReachError) as error:
        await query_social(request, runner, None)
    assert error.value.code == 'NO_TRANSCRIPT'
    assert '--subtitle' in runner.args


@pytest.mark.asyncio
async def test_reddit_structured_post_not_raw_listing():
    runner = Runner({'post':{'title':'title','selftext':'body','permalink':'/r/test/comments/abc/title/'}, 'comments':[]})
    request = ReachRequest(task='读取', platform='reddit', action='read', url='https://www.reddit.com/r/test/comments/abc/title/')
    result = await query_social(request, runner, {'secret':{'cookies':{'reddit_session':'dummy'}}})
    assert result.items[0].content == 'body'
    assert runner.args[-1] == 'abc'


@pytest.mark.asyncio
async def test_runner_isolates_home_environment_and_limits_output(tmp_path):
    executable = tmp_path / 'twitter'
    executable.write_text('#!/usr/bin/python3\nimport os,json\nprint(json.dumps({"home":os.environ["HOME"],"secret":os.environ.get("APP_SECRET")}))\n')
    executable.chmod(0o700)
    os.environ['APP_SECRET'] = 'must-not-leak'
    try:
        data = await ToolRunner(str(tmp_path)).run('twitter', [])
        assert data['secret'] is None
        assert not Path(data['home']).exists()
        executable.write_text('#!/usr/bin/python3\nprint("a"*2000001)\n')
        with pytest.raises(ReachError) as error:
            await ToolRunner(str(tmp_path)).run('twitter', [])
        assert error.value.code == 'OUTPUT_LIMIT'
    finally:
        os.environ.pop('APP_SECRET', None)


@pytest.mark.asyncio
async def test_runner_cancellation_cleans_home(tmp_path):
    marker = tmp_path / 'marker'
    executable = tmp_path / 'twitter'
    executable.write_text('#!' + sys.executable + '\nimport os,time\nfrom pathlib import Path\nPath(' + repr(str(marker)) + ').write_text(os.environ["HOME"])\ntime.sleep(60)\n')
    executable.chmod(0o700)
    task = asyncio.create_task(ToolRunner(str(tmp_path)).run('twitter', []))
    try:
        # Wait for actual child readiness, allowing loaded release hosts time to
        # start Python. Preserve the cleanup assertion rather than racing a 1s cap.
        async with asyncio.timeout(5):
            while not marker.exists():
                if task.done():
                    await task
                    pytest.fail('tool exited before writing its startup marker')
                await asyncio.sleep(.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not Path(marker.read_text()).exists()


@pytest.mark.parametrize('action,outcome', [('read','allow'), ('set_like','allow'), ('create_comment','require_confirmation'), ('create_post','require_confirmation')])
def test_new_tool_policy(action, outcome):
    from services.tools import ToolContext, ToolPolicy, build_legacy_catalog
    context = ToolContext(actor_user_id='actor', workspace_owner_id='actor', org_id='org',
        context_scope='user', personal_context_allowed=True, agent_domain='general',
        permission_mode='ask', execution_mode='interactive', conversation_id='conversation',
        call_id='call', confirmation_available=True, feature_flags={'agent_reach_enabled':True})
    args = {'task':'test', 'platform':'twitter','action':action,'url':'https://x.com/i/status/123',
            'content':'body', 'connection_id':'00000000-0000-0000-0000-000000000001'}
    if action=='set_like': args['liked']=False
    decision = ToolPolicy(build_legacy_catalog()).decide('agent_reach', context, args)
    assert decision.outcome == outcome


def test_new_tool_disabled_and_plan_denied():
    from dataclasses import replace
    from services.tools import ToolContext, ToolPolicy, build_legacy_catalog
    context = ToolContext(actor_user_id='actor', workspace_owner_id='actor', org_id='org',
        context_scope='user', personal_context_allowed=True, agent_domain='general',
        permission_mode='ask', execution_mode='interactive', feature_flags={})
    policy = ToolPolicy(build_legacy_catalog())
    assert policy.decide('agent_reach', context, {'task':'test'}).outcome == 'deny'
    assert policy.decide('agent_reach', replace(context, permission_mode='plan', feature_flags={'agent_reach_enabled':True}), {'task':'test'}).outcome == 'deny'


@pytest.mark.asyncio
async def test_xhs_identity_mismatch_prevents_write():
    from services.agent.agent_reach.xhs_adapter import XHSAdapter
    adapter = XHSAdapter('{"connection":"http://127.0.0.1:18060"}',
        {'id':'connection','account_id':'expected','secret':{'service_token':'dummy'}})
    calls = []
    async def call(method, path, body=None):
        calls.append(path)
        return {'is_logged_in':True,'user_id':'other'}
    adapter.call = call
    request = ReachRequest(task='like', platform='xiaohongshu', action='set_like', liked=True,
        connection_id='00000000-0000-0000-0000-000000000001',
        url='https://www.xiaohongshu.com/explore/abc?xsec_token=dummy')
    with pytest.raises(ReachError) as error:
        await adapter.write(request)
    assert error.value.code == 'ACCOUNT_MISMATCH'
    assert calls == ['login/status']


@pytest.mark.asyncio
async def test_youtube_comment_requires_matching_channel_and_returns_id():
    import json
    from services.agent.agent_reach.write_adapters import write
    class HTTP:
        async def get(self, url, **kwargs):
            return b'{"items":[{"id":"channel"}]}'
        async def request(self, method, url, **kwargs):
            assert kwargs['json']['snippet']['channelId'] == 'channel'
            assert kwargs['json']['snippet']['topLevelComment']['snippet']['textOriginal'] == 'comment'
            return b'{"id":"remote-comment"}'
    request = ReachRequest(task='comment', platform='youtube', action='create_comment',content='comment',
        connection_id='00000000-0000-0000-0000-000000000001',url='https://www.youtube.com/watch?v=abcdefghijk')
    result = await write(request, {'account_id':'channel','secret':{'access_token':'dummy'}},None,HTTP(),None)
    assert result.receipt['remote_id'] == 'remote-comment'


@pytest.mark.asyncio
async def test_cross_process_account_lock_is_released_on_cancel():
    import sys
    from uuid import uuid4
    from services.agent.agent_reach.locks import account_lock
    identity = 'test-' + str(uuid4())
    backend = str(Path(__file__).resolve().parents[1])
    code = ('import sys,asyncio;sys.path.insert(0,' + repr(backend) + ')\n'
        'from services.agent.agent_reach.locks import account_lock\n'
        'async def main():\n'
        ' async with account_lock(' + repr(identity) + '):\n'
        '  print("locked",flush=True)\n'
        '  await asyncio.to_thread(sys.stdin.readline)\n'
        'asyncio.run(main())\n')
    process = await asyncio.create_subprocess_exec(sys.executable, '-c', code,
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE)
    try:
        assert await asyncio.wait_for(process.stdout.readline(),3) == b'locked\n'
        async def acquire():
            async with account_lock(identity):
                return True
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(acquire(), .1)
        process.stdin.write(b'release\n')
        await process.stdin.drain()
        await asyncio.wait_for(process.wait(),3)
        assert await asyncio.wait_for(acquire(),1)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.asyncio
async def test_youtube_comments_key_never_in_url_and_empty_is_empty():
    from services.agent.agent_reach.public_adapters import youtube_comments
    class HTTP:
        async def get(self, url, **kwargs):
            assert 'private-key' not in url
            assert kwargs['headers']['X-Goog-Api-Key'] == 'private-key'
            return b'{"items":[]}'
    request = ReachRequest(task='comments', platform='youtube', action='read_comments', url='https://youtu.be/abcdefghijk')
    result = await youtube_comments(request, HTTP(), 'private-key')
    assert result.to_agent_result().status == 'empty'


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [[{'bvid':'BV1234567890','title':'<em>电商</em>运营','author':'作者'}], {'items':[{'bvid':'BV1234567890','title':'<em>电商</em>运营','author':'作者'}]}])
async def test_bili_search_list_contract(payload):
    result = await query_social(ReachRequest(task='search', platform='bilibili', action='search', query='电商运营'), Runner({'ok':True,'data':payload}), None)
    assert result.items[0].title == '电商运营'
    assert '作者' in result.items[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['xiaohongshu', 'bilibili'])
@pytest.mark.parametrize('count', [0, 1, 2])
@pytest.mark.parametrize('explicit', [False, True])
async def test_read_requires_explicit_account(monkeypatch,platform,count,explicit):
    from contextlib import nullcontext
    from unittest.mock import Mock
    expected = 'success' if explicit or platform == 'bilibili' else 'AUTH_REQUIRED'
    listed = Mock(return_value=[{}] * count)
    membership = Mock(return_value=nullcontext())
    from core import config
    from services.agent.agent_reach import handler
    from services.agent.agent_result import AgentResult
    selected=[]
    identity='00000000-0000-0000-0000-000000000021'
    monkeypatch.setattr(config,'get_settings',lambda: SimpleNamespace(agent_reach_enabled=True,agent_reach_timeout_seconds=10,agent_reach_platforms='bilibili,xiaohongshu'))
    class Store:
        def __init__(self,pool,scope): assert scope.org_id=='00000000-0000-0000-0000-000000000001'
        list = listed
        cursor = membership
        def load(self,connection_id,target,**kwargs):
            assert connection_id==identity and target==platform
            return {'id':identity,'account_id':'account','secret':{}}
    monkeypatch.setattr(handler,'Connections',Store)
    async def execute(request,settings,**kwargs):
        selected.append(kwargs['connection'])
        return AgentResult(summary='ok',status='success')
    monkeypatch.setattr(handler,'execute',execute)
    executor=SimpleNamespace(execution_budget=None,db=SimpleNamespace(pool=None),org_id='00000000-0000-0000-0000-000000000001',user_id='00000000-0000-0000-0000-000000000011')
    args={'task':'搜索','platform':platform,'action':'search','query':'电商运营'}
    if explicit: args['connection_id']=identity
    result=await handler.execute_reach(executor,args)
    assert (result.status if result.status=='success' else result.error_message)==expected
    listed.assert_not_called()
    assert membership.call_count == int(not explicit and platform == 'bilibili')
    if expected=='success': assert bool(selected[0]) == explicit
    else: assert not selected

@pytest.mark.asyncio
@pytest.mark.parametrize('action,exception,code', [
    ('search', asyncio.TimeoutError(), 'TOOL_TIMEOUT'),
    ('create_post', asyncio.TimeoutError(), 'TOOL_TIMEOUT'),
    ('search', OSError('offline'), 'NETWORK_ERROR'),
    ('create_post', OSError('offline'), 'NETWORK_ERROR'),
    ('search', ValueError('bad payload'), 'UPSTREAM_CHANGED'),
    ('create_post', ValueError('bad payload'), 'UPSTREAM_CHANGED'),
])
async def test_handler_failure_message_matches_read_or_write(monkeypatch, action, exception, code):
    from core import config
    from services.agent.agent_reach import handler
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(
        agent_reach_enabled=True, agent_reach_timeout_seconds=60))
    async def fail(operation, **kwargs):
        operation.close()
        raise exception
    monkeypatch.setattr(handler.asyncio, 'wait_for', fail)
    result = await handler.execute_reach(SimpleNamespace(execution_budget=None), {'action':action})
    assert result.error_message == code
    if action == 'search':
        assert '写入' not in result.summary and '发送' not in result.summary and '回执' not in result.summary
        assert '查询' in result.summary and '不能据此判断' in result.summary
    else:
        assert '写入' in result.summary and ('回执' in result.summary or '账号' in result.summary)


@pytest.mark.asyncio
@pytest.mark.parametrize('detail,expected', [
    ('XHS_SEARCH_TIMEOUT', 'SEARCH_TIMEOUT'),
    ('XHS_SEARCH_AUTH_REQUIRED', 'AUTH_EXPIRED'),
    ('XHS_SEARCH_CAPTCHA_REQUIRED', 'CAPTCHA_REQUIRED'),
    ('untrusted secret', 'PLATFORM_BLOCKED'),
    ({'unexpected':'shape'}, 'PLATFORM_BLOCKED'),
])
async def test_xhs_search_failure_preserves_safe_reason(monkeypatch, detail, expected):
    import httpx
    from services.agent.agent_reach.xhs_adapter import XHSAdapter
    original = httpx.AsyncClient
    def respond(request):
        return httpx.Response(500, json={'code':'SEARCH_FEEDS_FAILED','details':detail})
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(
        **kw, transport=httpx.MockTransport(respond)))
    adapter = XHSAdapter('{"id":"http://127.0.0.1:18060"}',
                         {'id':'id','account_id':'account','secret':{'service_token':'dummy'}})
    with pytest.raises(ReachError) as error:
        await adapter.call('POST', 'feeds/search', {'keyword':'文具'})
    assert error.value.code == expected
    assert 'untrusted secret' not in str(error.value)


@pytest.mark.parametrize('platform', ['web', 'rss', 'github', 'exa', 'bilibili', 'youtube', 'twitter', 'reddit', 'xiaohongshu'])
def test_read_budget_reserves_query_overhead(platform):
    from services.agent.agent_reach.handler import execution_timeout
    settings = SimpleNamespace(agent_reach_timeout_seconds=60)
    executor = SimpleNamespace(execution_budget=None)
    assert execution_timeout(settings, executor, {'platform': platform, 'action': 'read'}) == 75
    executor.execution_budget = SimpleNamespace(remaining=12)
    assert execution_timeout(settings, executor, {'platform': platform, 'action': 'read'}) == 12


@pytest.mark.asyncio
async def test_public_http_query_timeout(monkeypatch):
    import httpx
    from services.agent.agent_reach import network
    original = httpx.AsyncClient
    observed = []
    async def address(url):
        return '8.8.8.8'
    def respond(request):
        observed.append(request.extensions['timeout'])
        return httpx.Response(200, text='data')
    monkeypatch.setattr(network, 'public_address', address)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(respond)))
    assert await network.PublicHTTP(timeout=60).get('https://example.com') == b'data'
    assert observed[0]['read'] == 60
    assert await network.PublicHTTP(timeout=7).get('https://example.com') == b'data'
    assert observed[1]['read'] == 7
