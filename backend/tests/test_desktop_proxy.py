"""Exercise the repository proxy against loopback only. No website or real credentials."""
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time

import pytest


class Upstream(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("X-Test-Client", self.headers.get("X-Forwarded-For", ""))
        self.send_header("Content-Security-Policy", "frame-ancestors https://approved.invalid")
        self.end_headers()

    def log_message(self, *args):
        pass


def test_proxy_headers_and_failure_logs(tmp_path):
    nginx = shutil.which('nginx')
    if not nginx:
        pytest.skip("requires nginx with http_ssl_module")
    proxy = (Path(__file__).parents[2]/'deploy/nginx.conf').read_text()
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    server = HTTPServer(('127.0.0.1', 0), Upstream)
    proxy = re.sub(r'(?m)^    listen .*;$', '', proxy)
    proxy = proxy.replace('    # SSL证书', f'    listen 127.0.0.1:{port};\n    # SSL证书')
    # Omit the port-80 redirect server. Keep the actual SPA and API locations.
    proxy = proxy[:proxy.index('# HTTP重定向')] + proxy[proxy.index('# HTTPS服务器'):]
    proxy = proxy.replace('/var/log/nginx', str(tmp_path)).replace('/var/www/everydayai/frontend', str(tmp_path))
    proxy = proxy.replace('127.0.0.1:8000', '127.0.0.1:'+str(server.server_port))
    (tmp_path/'index.html').write_text('ok')
    paths = ' '.join(f'{x}_temp_path {tmp_path}/{x};' for x in ('client_body','proxy','fastcgi','scgi','uwsgi'))
    conf = tmp_path/'nginx.conf'
    conf.write_text(f'daemon off; master_process off; pid {tmp_path}/pid; events {{}} http {{ {paths}\n{proxy}\n}}')
    cmd = [nginx, '-e', str(tmp_path/'errors.log'), '-p', str(tmp_path), '-c', str(conf)]
    subprocess.run([*cmd, '-t'], check=True)
    proc = subprocess.Popen(cmd)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    marker = 'test-only-query-value'

    def get(path):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            conn.request('GET', path+'?code='+marker, headers={'X-Forwarded-For':'spoofed'})
            response = conn.getresponse()
            response.read()
            return response
        finally:
            conn.close()

    qr = '/api/desktop/auth/qr'
    callback = '/api/auth/wecom/callback'
    try:
        for _ in range(100):
            try:
                page = get(qr)
                break
            except ConnectionRefusedError:
                time.sleep(.02)
        else:
            pytest.fail('local proxy did not start')
        assert page.status == 200 and not page.getheader('X-Frame-Options')
        assert page.getheader('Content-Security-Policy') == 'frame-ancestors https://approved.invalid'
        assert page.getheader('X-Test-Client') == '127.0.0.1'
        assert page.getheader('Referrer-Policy') == 'no-referrer'
        for resource in ('stable.json','EverydayAi-0.1.1-win32-x64.exe'):
            release = get('/xiaolan/releases/'+resource)
            assert release.status == 200 and release.getheader('X-Test-Client') == '127.0.0.1'
            assert not release.getheader('Content-Encoding') and not release.getheader('Location')
        for path in (callback, '/auth/wecom/callback'):
            response = get(path)
            assert response.status == 200 and response.getheader('Referrer-Policy') == 'no-referrer'
            assert response.getheader('X-Frame-Options') == 'SAMEORIGIN'
        server.shutdown()
        server.server_close()
        for path in (qr, callback, '/api/webhook/kie'):
            assert get(path).status == 502
    finally:
        server.shutdown()
        server.server_close()
        proc.terminate()
        proc.wait(timeout=5)
    assert '502' in (tmp_path/'everydayai-access.log').read_text()
    assert all(marker not in p.read_text() for p in tmp_path.glob('*.log'))
