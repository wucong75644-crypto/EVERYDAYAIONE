"""Bridge preserves MCP messages and never logs or retries credentials."""
import base64
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

spec = importlib.util.spec_from_file_location('kie_mcp_bridge', Path(__file__).resolve().parents[2] / 'scripts/kie-mcp-bridge.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


@pytest.fixture
def token_file(tmp_path):
    token = tmp_path / 'token'
    token.write_text('test-private-token-' + 'x' * 40)
    token.chmod(0o600)
    return token


def setup_io(monkeypatch, token_file, messages):
    output = io.StringIO()
    monkeypatch.setattr(bridge.sys, 'argv', ['bridge', 'https://example.com/api/kie-mcp/', str(token_file)])
    monkeypatch.setattr(bridge.sys, 'stdin', io.StringIO(''.join(json.dumps(m) + '\n' for m in messages)))
    monkeypatch.setattr(bridge.sys, 'stdout', output)
    return output


def test_bridge_preserves_protocol_and_explicit_audio(monkeypatch, token_file):
    messages = [{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'},
                {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'create_video', 'arguments': {'sound': True}}}]
    output = setup_io(monkeypatch, token_file, messages)
    sent = []

    def open_request(request, timeout):
        sent.append(request)
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=None)
        if len(sent) == 1:
            result = {'jsonrpc': '2.0', 'id': 1, 'result': {'protocolVersion': '2025-03-26'}}
        elif len(sent) == 2:
            result = None
        else:
            result = {'jsonrpc': '2.0', 'id': 2, 'result': {'isError': True, 'content': []}}
        response.read.return_value = json.dumps(result).encode() if result else b''
        return response

    opener = Mock()
    opener.open.side_effect = open_request
    monkeypatch.setattr(bridge.urllib.request, 'build_opener', Mock(return_value=opener))
    bridge.main()
    assert len(sent) == 3
    assert sent[-1].get_header('Mcp-protocol-version') == '2025-03-26'
    assert json.loads(sent[-1].data)['params']['arguments']['sound'] is True
    results = [json.loads(line) for line in output.getvalue().splitlines()]
    assert len(results) == 2
    assert results[-1]['result']['isError'] is True
    assert token_file.read_text() not in output.getvalue()
    assert bridge.NoRedirect().redirect_request(None, None, None, None, None, 'https://other.example') is None


def test_bridge_never_retries_uncertain_creation(monkeypatch, token_file):
    output = setup_io(monkeypatch, token_file, [{'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call'}])
    opener = Mock()
    opener.open.side_effect = OSError(token_file.read_text())
    monkeypatch.setattr(bridge.urllib.request, 'build_opener', Mock(return_value=opener))
    bridge.main()
    opener.open.assert_called_once()
    assert json.loads(output.getvalue())['error']['code'] == -32000
    assert token_file.read_text() not in output.getvalue()


def test_bridge_rejects_public_credential_file(monkeypatch, token_file):
    token_file.chmod(0o644)
    setup_io(monkeypatch, token_file, [])
    with pytest.raises(SystemExit, match='0600'):
        bridge.main()


def local_request(path):
    return {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call',
            'params': {'name': 'upload_local_image', 'arguments': {'local_path': str(path)}}}


def test_local_upload_reads_unicode_filename_and_keeps_bytes_out_of_result(tmp_path):
    path = tmp_path / '商品 图片.PNG'
    content = b'\x89PNG\r\n\x1a\n' + b'example'
    path.write_bytes(content)
    message = local_request(path)
    outgoing = bridge.prepare_local_upload(message)
    assert message['params']['name'] == 'upload_local_image'
    assert outgoing['id'] == 7
    assert outgoing['params']['name'] == 'upload_image'
    assert base64.b64decode(outgoing['params']['arguments']['image_data']) == content
    assert str(path) not in json.dumps(outgoing)


@pytest.mark.parametrize('kind', ['missing', 'directory', 'relative', 'symlink', 'empty', 'oversize', 'nonimage', 'wrongextension'])
def test_invalid_local_image_never_reaches_server(monkeypatch, token_file, tmp_path, kind):
    path = tmp_path / 'image.png'
    if kind == 'directory':
        path.mkdir()
    elif kind == 'relative':
        path = Path('relative.png')
    elif kind == 'symlink':
        target = tmp_path / 'target.png'
        target.write_bytes(b'\x89PNG\r\n\x1a\n')
        path.symlink_to(target)
    elif kind == 'oversize':
        with path.open('wb') as file:
            file.truncate(bridge.MAX_IMAGE_SIZE + 1)
    elif kind in ('empty', 'nonimage', 'wrongextension'):
        if kind == 'wrongextension':
            path = path.with_suffix('.txt')
        path.write_bytes(b'' if kind == 'empty' else b'sensitive text, not an image')
    output = setup_io(monkeypatch, token_file, [local_request(path)])
    opener = Mock()
    monkeypatch.setattr(bridge.urllib.request, 'build_opener', Mock(return_value=opener))
    bridge.main()
    opener.open.assert_not_called()
    result = json.loads(output.getvalue())
    assert result['id'] == 7
    assert result['result']['isError'] is True
    assert str(path) not in output.getvalue()


def test_local_tool_discovery_requires_server_support():
    message = {'method': 'tools/list'}
    old = {'result': {'tools': [{'name': 'create_video'}]}}
    assert bridge.adapt_tools(message, old) == old
    updated = {'result': {'tools': [{'name': 'upload_image'}, {'name': 'show_video', '_meta': {'ui': {'resourceUri': 'ui://player'}}}]}}
    tools = bridge.adapt_tools(message, updated)['result']['tools']
    assert tools[0]['name'] == 'upload_local_image'
    assert tools[0]['inputSchema']['required'] == ['local_path']
    assert 'image_data' not in tools[0]['inputSchema']['properties']
    assert tools[1]['_meta']['ui']['resourceUri'] == 'ui://player'


def test_wait_does_not_block_status_and_each_request_is_sent_once(monkeypatch, token_file):
    import threading
    released = threading.Event()
    messages = [{'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'wait_video_task'}},
                {'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'get_video_task'}}]
    output = setup_io(monkeypatch, token_file, messages)
    sent = []
    def open_request(request, timeout):
        message = json.loads(request.data)
        sent.append(message['id'])
        if message['id'] == 1:
            assert released.wait(2), 'Status was blocked behind wait_video_task'
        else:
            released.set()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=None)
        response.read.return_value = json.dumps({'jsonrpc':'2.0','id':message['id'],'result':{}}).encode()
        return response
    opener = Mock();opener.open.side_effect = open_request
    monkeypatch.setattr(bridge.urllib.request,'build_opener',Mock(return_value=opener))
    bridge.main()
    assert sorted(sent)==[1,2]
    assert {r['id'] for r in map(json.loads, output.getvalue().splitlines())}=={1,2}


def test_lost_create_response_returns_original_resume_key(monkeypatch, token_file):
    output = setup_io(monkeypatch, token_file, [{'jsonrpc':'2.0', 'id':9, 'method':'tools/call',
        'params':{'name':'create_video','arguments':{'request_key':'original-request-key'}}}])
    opener = Mock()
    opener.open.side_effect = OSError('connection lost')
    monkeypatch.setattr(bridge.urllib.request, 'build_opener', Mock(return_value=opener))
    bridge.main()
    opener.open.assert_called_once()
    data = json.loads(output.getvalue())['error']['data']
    assert data['state']=='unknown'
    assert data['resume_call']=={'tool':'recover_video_task','arguments':{'request_key':'original-request-key'}}
