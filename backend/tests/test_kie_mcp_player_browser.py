"""Opt-in real Chrome/MCP Apps protocol check using existing user-authorized media."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request

import pytest
from tests.test_kie_mcp_task_flow import kie_pg_root
from tests.test_kie_mcp_playback import playback_redis_socket


@pytest.mark.skipif(not all(os.environ.get(k) for k in ('KIE_PLAYER_NODE_MODULES','KIE_PLAYER_PREVIEW_URL','KIE_PLAYER_SAVED_URL')),
                    reason='Requires explicit existing media and isolated browser test dependencies; never generates media')
def test_actual_chrome_mcp_app_preview_alert_and_automatic_saved_address(kie_pg_root,playback_redis_socket,tmp_path):
    import psycopg
    with psycopg.connect(f'host={kie_pg_root} dbname=postgres user=everydayai') as conn:
        conn.execute('TRUNCATE public.kie_mcp_video_tasks')
    repo=Path(__file__).parents[2]
    output=Path(os.environ.get('KIE_PLAYER_PROOF_OUTPUT') or tmp_path/'browser-proof')
    output.mkdir(parents=True,exist_ok=True)
    script=repo/'scripts/tests/kie-player-browser.mjs'
    subprocess.run(['node',str(script),'build',str(output)],check=True,timeout=30)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    env={**os.environ,'KIE_FLOW_TEST_PG_ROOT':kie_pg_root,'KIE_PLAYER_FIXTURE_DIR':str(output),
         'PYTHONPATH':str(repo/'backend'),'KIE_PLAYBACK_REDIS_SOCKET':playback_redis_socket}
    with (output/'server.log').open('w') as log:
        process=subprocess.Popen([sys.executable,str(repo/'backend/tests/kie_player_browser_server.py'),str(port)],env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            base=f'http://127.0.0.1:{port}'
            for _ in range(100):
                if process.poll() is not None:raise AssertionError((output/'server.log').read_text())
                try:
                    with urllib.request.urlopen(base+'/info',timeout=.3) as response:
                        if response.status==200:break
                except OSError:time.sleep(.1)
            else:raise AssertionError('Loopback browser proof server did not start')
            result=subprocess.run(['node',str(script),base,str(output)],capture_output=True,text=True,timeout=130)
            assert result.returncode==0,result.stderr+'\n'+result.stdout+'\n'+(output/'server.log').read_text()[-3000:]
            evidence=json.loads((output/'result.json').read_text())
            assert evidence['status']=='passed' and evidence['backend']['provider_posts']==1 and evidence['backend']['actual_kie_network_requests']==0
            if evidence.get('mode')!='layout_only':
                assert evidence['failureProof']['backend']['provider_posts']==1
            else:
                assert len(evidence['layouts'])==3
        finally:
            process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.kill();process.wait()


@pytest.mark.skipif(not os.environ.get('KIE_PLAYER_NODE_MODULES'),reason='Requires isolated Node browser dependencies and Chrome')
def test_player_push_query_fallback_and_same_url_media_recovery(tmp_path):
    repo=Path(__file__).parents[2]
    output=Path(os.environ.get('KIE_PUSH_PROOF_OUTPUT') or tmp_path/'push-proof')
    result=subprocess.run(['node',str(repo/'scripts/tests/kie-player-push.mjs'),str(output)],capture_output=True,text=True,timeout=90)
    assert result.returncode==0,result.stderr+'\n'+result.stdout
    proof=json.loads((output/'result.json').read_text())
    assert proof['status']=='passed' and proof['paid_calls']==0


@pytest.mark.skipif(not os.environ.get('KIE_PLAYER_NODE_MODULES'),reason='Requires isolated Node browser dependencies and Chrome')
def test_player_download_and_file_copy_protocol_without_opening_pages(tmp_path):
    repo=Path(__file__).parents[2]
    output=tmp_path/'file-action-proof'
    result=subprocess.run(['node',str(repo/'scripts/tests/kie-player-files.mjs'),str(output)],capture_output=True,text=True,timeout=90)
    assert result.returncode==0,result.stderr+'\n'+result.stdout
    proof=json.loads((output/'result.json').read_text())
    assert proof['status']=='passed' and proof['actual_generation_calls']==0
    assert {p['mode'] for p in proof['proofs']}=={'local','host','unsupported','error'}
    assert all(p['opened']==0 and not p['errors'] for p in proof['proofs'])
