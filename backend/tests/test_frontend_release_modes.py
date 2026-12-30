"""Run the static build preflight and rsync in isolated directories only."""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

PREPARE = Path(__file__).resolve().parents[2] / 'deploy' / 'frontend-static.py'
ENTRY = 'assets/index-D4hS_3A.js'
INDEX = f"""<!doctype html><html><head>
<script type="module" crossorigin src="/{ENTRY}"></script>
<link rel="stylesheet" crossorigin href="/assets/index-42.css">
</head><body><div id="root"></div></body></html>"""
FILES = {
    'index.html': INDEX,
    ENTRY: 'console.log("entry")',
    'assets/index-42.css': '#root { display: flex }',
    'data/nested/fixture.json': '{}',
}


def build(tmp_path, mask=0o077):
    # Apply the caller's mask in a child only, to avoid modifying pytest's mask.
    script = """
import json, sys
from pathlib import Path
for name, content in json.load(sys.stdin).items():
    path = Path("frontend/dist") / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
"""
    subprocess.run([sys.executable, '-c', script], input=json.dumps(FILES), text=True,
                   cwd=tmp_path, umask=mask, check=True)
    return tmp_path / 'frontend' / 'dist'


def prepare(tmp_path, mask=0o077):
    return subprocess.run(
        [sys.executable, str(PREPARE), 'prepare', 'frontend/dist'],
        cwd=tmp_path, umask=mask, capture_output=True, text=True, timeout=10,
    )


def assert_public(root):
    for folder in (root, root / 'assets', root / 'data', root / 'data/nested'):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    for name, text in FILES.items():
        item = root / name
        assert stat.S_IMODE(item.stat().st_mode) == 0o644
        assert item.read_text() == text


@pytest.mark.parametrize('mask', [0o077, 0o022], ids=['umask077', 'umask022'])
def test_static_tree_has_predictable_public_modes_only(tmp_path, mask):
    dist = build(tmp_path, mask)
    (dist / 'data').chmod(0o777)
    (dist / 'data/nested/fixture.json').chmod(0o755)
    secret = dist.parent / '.env'
    secret.write_text('synthetic')
    secret.chmod(0o600)
    for _ in range(2):
        result = prepare(tmp_path, mask)
        assert result.returncode == 0, result.stderr
        assert_public(dist)
        assert stat.S_IMODE(secret.stat().st_mode) == 0o600
        assert stat.S_IMODE(dist.parent.stat().st_mode) == (0o777 & ~mask)


def test_rsync_repairs_restricted_site_without_changed_content(tmp_path):
    rsync = shutil.which('rsync')
    if not rsync:
        pytest.skip('requires rsync for local transfer')
    build(tmp_path)
    target = tmp_path / 'site'
    args = [rsync, '-rlptDvz', '--delete', 'frontend/dist/', 'site/']
    subprocess.run(args, cwd=tmp_path, umask=0o077, capture_output=True, check=True)
    for name in ('.', 'assets'):
        assert stat.S_IMODE((target / name).stat().st_mode) == 0o700
    for name in FILES:
        assert stat.S_IMODE((target / name).stat().st_mode) == 0o600
    previous = {name: (target / name).stat().st_mtime_ns for name in FILES}
    result = prepare(tmp_path)
    assert result.returncode == 0, result.stderr
    subprocess.run(args, cwd=tmp_path, umask=0o077, capture_output=True, check=True)
    assert_public(target)
    assert previous == {name: (target / name).stat().st_mtime_ns for name in FILES}


@pytest.mark.parametrize('kind', ['root_link', 'dir_link', 'file_link', 'hardlink', 'fifo',
                                  '.env', '.env.local', 'missing_js', 'missing_index'])
def test_invalid_dist_stops_before_transfer(tmp_path, kind):
    dist = build(tmp_path)
    private = tmp_path / 'private'
    private.mkdir(mode=0o700)
    outside = private / 'secret'
    outside.write_text('synthetic')
    outside.chmod(0o600)
    asset = dist / ENTRY
    if kind == 'root_link':
        moved = dist.rename(private / 'build')
        dist.symlink_to(moved, target_is_directory=True)
    elif kind == 'dir_link':
        (dist / 'other').symlink_to(private, target_is_directory=True)
    elif kind == 'file_link':
        asset.unlink()
        asset.symlink_to(outside)
    elif kind == 'hardlink':
        os.link(outside, dist / 'asset.txt')
    elif kind == 'fifo':
        os.mkfifo(dist / 'pipe')
    elif kind.startswith('.env'):
        (dist / 'data' / kind).write_text('synthetic')
        (dist / 'data' / kind).chmod(0o600)
    elif kind == 'missing_js':
        asset.unlink()
    else:
        (dist / 'index.html').unlink()
    assert prepare(tmp_path).returncode != 0
    if kind.startswith('.env'):
        assert stat.S_IMODE((dist / 'data' / kind).stat().st_mode) == 0o600
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    assert outside.read_text() == 'synthetic'


@pytest.mark.parametrize('failure', ['none', 'home403', 'login403', 'js403', 'spa200',
                                     'stale_css', 'timeout'])
def test_origin_readiness_requires_current_content_and_http_200(tmp_path, failure):
    build(tmp_path)
    manifest = prepare(tmp_path)
    assert manifest.returncode == 0, manifest.stderr
    probes = manifest.stdout.split()
    paths = {probe.split(':', 1)[1] for probe in probes}
    assert paths == {'/', '/login', f'/{ENTRY}', '/assets/index-42.css'}
    # No external network: only the stub exists as curl in the child PATH.
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    for name in ('mktemp', 'rm', 'sha256sum'):
        (binaries / name).symlink_to(shutil.which(name))
    curl = binaries / 'curl'
    curl.write_text("""#!/bin/bash
set -eu
while [[ "$#" -gt 0 ]]; do
    case "$1" in
        --resolve) [[ "$2" == 'site.invalid:443:127.0.0.1' ]]; resolved=yes; shift ;;
        --output) dest=$2; shift ;;
        --noproxy) [[ "$2" == '*' ]]; shift ;;
        https://site.invalid/*) path=${1#https://site.invalid} ;;
        --insecure|-k) exit 2 ;;
    esac
    shift
done
[[ "$resolved" == yes ]]
echo "$path" >> requests
case "$path" in
    /|/login) source=frontend/dist/index.html ;;
    *) source=frontend/dist$path ;;
esac
status=200
case "$FAILURE:$path" in
    home403:/|login403:/login|js403:*.js) status=403 ;;
    spa200:*.js) source=frontend/dist/index.html ;;
    stale_css:*.css) echo 'outdated' > "$dest"; echo 200; exit 0 ;;
    timeout:/) exit 28 ;;
esac
printf '%s' "$(<"$source")" > "$dest"
echo "$status"
""")
    curl.chmod(0o700)
    script = PREPARE.with_name('verify-frontend.sh')
    result = subprocess.run(
        ['/bin/bash', '-s', '--', 'site.invalid', *probes],
        input=script.read_text(), text=True, timeout=10, capture_output=True, cwd=tmp_path,
        env={'PATH': str(binaries), 'FAILURE': failure, 'TMPDIR': str(tmp_path)},
    )
    requests = (tmp_path / 'requests').read_text().splitlines()
    if failure == 'none':
        assert result.returncode == 0, result.stderr
        assert set(requests) == paths
    else:
        assert result.returncode != 0


def test_release_checks_static_output_before_mutation_and_after_sync():
    deploy = PREPARE.with_name('deploy.sh').read_text()
    build_step = deploy.split('build_frontend() {', 1)[1].split('\n}', 1)[0]
    assert build_step.index('npm run build') < build_step.index('frontend-static.py prepare')
    main = deploy.split('main() {', 1)[1]
    steps = ['build_frontend\n', 'deploy_phase=remote_mutation',
             'sync_frontend\n', 'deploy_frontend\n', 'deploy_phase=completed']
    assert [main.index(step) for step in steps] == sorted(main.index(step) for step in steps)
    sync = deploy.split('sync_frontend() {', 1)[1].split('\n}', 1)[0]
    assert 'rsync -rlptDvz' in sync
    readiness = deploy.split('deploy_frontend() {', 1)[1].split('\n}', 1)[0]
    assert readiness.index('reload nginx') < readiness.index('verify-frontend.sh')
    assert 'frontend_probes[@]' in readiness


@pytest.mark.parametrize('domain', ['', 'site.example'])
def test_cloud_and_local_build_pick_public_host(tmp_path, domain):
    build(tmp_path)
    (tmp_path / 'deploy').mkdir()
    shutil.copyfile(PREPARE, tmp_path / 'deploy' / PREPARE.name)
    script = PREPARE.with_name('deploy.sh').read_text()
    build_fn = script.split('build_frontend() {', 1)[1].split('\n}', 1)[0]
    result = subprocess.run(
        ['bash', '-eu', '-c', 'npm(){ :; }; log_info(){ :; }; log_success(){ :; }; '
         'build_frontend(){' + build_fn + '\n}\nbuild_frontend\n'
         'echo "$frontend_host ${#frontend_probes[@]}"'],
        cwd=tmp_path, capture_output=True, text=True, check=True,
        env={'PATH': os.environ['PATH'], 'EVERYDAYAI_PYTHON_BIN': sys.executable,
             **({'DOMAIN': domain} if domain else {})},
    )
    assert result.stdout.strip() == (domain or 'everydayai.com.cn') + ' 4'
