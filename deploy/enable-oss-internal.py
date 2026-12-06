#!/usr/bin/env python3
"""Approved OSS networking change; activation requires the production release lock.

Refresh permits only established TCP replies from resolved bucket endpoint IPs.
Old resolved addresses remain permitted for in-flight transfers and DNS rotation.
"""
import argparse
import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

ROOT = Path('/var/www/everydayai')
HOST = 'everydayai-images.oss-cn-hangzhou-internal.aliyuncs.com'
ENDPOINT = 'https://oss-cn-hangzhou-internal.aliyuncs.com'
COMMENT = 'everydayai-oss-internal-replies'
RUNTIME = Path('/usr/local/libexec/everydayai-oss-internal.py')


def addresses():
    ips = sorted({x[4][0] for x in socket.getaddrinfo(HOST, 443, socket.AF_INET)})
    if not ips or any(ipaddress.ip_address(ip) not in ipaddress.ip_network('100.64.0.0/10') for ip in ips):
        raise RuntimeError('unexpected OSS internal DNS addresses')
    return ips


def rule(ip):
    return ['INPUT', '-i', 'eth0', '-s', ip + '/32', '-p', 'tcp', '-m', 'multiport',
            '--sports', '80,443', '-m', 'conntrack', '--ctstate', 'ESTABLISHED',
            '-m', 'comment', '--comment', COMMENT, '-j', 'ACCEPT']


def refresh():
    ips = addresses()
    for ip in ips:
        args = rule(ip)
        if subprocess.run(['iptables', '-w', '10', '-C', *args], capture_output=True).returncode:
            subprocess.run(['iptables', '-w', '10', '-I', args[0], '1', *args[1:]], check=True)
    print('OSS_INTERNAL_FIREWALL resolved_addresses=' + str(len(ips)))


def configuration_patch(values, environ):
    if values.get('no_proxy') or environ.get('no_proxy'):
        raise RuntimeError('lowercase proxy override requires explicit reconciliation')
    patch = {'OSS_INTERNAL_ENDPOINT': ENDPOINT}
    for name in ('NO_PROXY',):
        entries = [x.strip() for x in (values.get(name) or environ.get(name) or '').split(',') if x.strip()]
        for item in ('127.0.0.1', 'localhost', '::1', HOST, 'oss-cn-hangzhou-internal.aliyuncs.com'):
            if item not in entries:
                entries.append(item)
        patch[name] = ','.join(entries)
    return patch


def activate(token):
    from dotenv import dotenv_values
    if not token or (Path(str(ROOT) + '.release-lock') / 'owner').read_text().strip() != token:
        raise RuntimeError('production release lock required')
    env = ROOT / 'backend/.env'
    values = dotenv_values(env)
    if values.get('OSS_BUCKET_NAME') != 'everydayai-images' or values.get('OSS_ENDPOINT', '').removeprefix('https://').removeprefix('http://').rstrip('/') != 'oss-cn-hangzhou.aliyuncs.com':
        raise RuntimeError('unexpected OSS bucket or region')
    configuration_patch(values, os.environ)
    refresh()
    # Read-only authenticated check, without inheriting the process proxy.
    import requests
    import oss2
    session = requests.Session()
    session.trust_env = False
    oss_session = oss2.Session()
    oss_session.session = session
    bucket = oss2.Bucket(oss2.Auth(values['OSS_ACCESS_KEY_ID'], values['OSS_ACCESS_KEY_SECRET']),
                         ENDPOINT, values['OSS_BUCKET_NAME'], session=oss_session, connect_timeout=5)
    bucket.get_bucket_info()
    RUNTIME.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(__file__, RUNTIME)
    RUNTIME.chmod(0o700)
    command = f'/var/www/everydayai/backend/venv/bin/python {RUNTIME} --refresh'
    units = Path('/etc/systemd/system')
    (units / 'everydayai-oss-internal.service').write_text(
        '[Unit]\nDescription=Refresh precise OSS internal response rules\nAfter=network-online.target\n'
        '[Service]\nType=oneshot\nExecStart=' + command + '\n')
    (units / 'everydayai-oss-internal.timer').write_text(
        '[Unit]\nDescription=Refresh OSS DNS response rules\n[Timer]\nOnBootSec=15s\nOnUnitActiveSec=60s\n'
        '[Install]\nWantedBy=timers.target\n')
    dropin = units / 'tailscaled.service.d/60-everydayai-oss-internal.conf'
    dropin.parent.mkdir(parents=True, exist_ok=True)
    dropin.write_text('[Service]\nExecStartPost=' + command + '\n')
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', '--now', 'everydayai-oss-internal.timer'], check=True)
    spec = importlib.util.spec_from_file_location('env_patch', Path(__file__).with_name('env-patch.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    patch = configuration_patch(values, os.environ)
    module.apply_patch_file(env, patch)
    print('OSS_INTERNAL_CONFIG enabled authenticated_read=passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--refresh', action='store_true')
    parser.add_argument('--lock-token')
    args = parser.parse_args()
    if args.refresh:
        refresh()
    else:
        activate(args.lock_token)
