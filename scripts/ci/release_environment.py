"""Fresh installations, sharing only package artifacts across release checkouts."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import time

from check_scope import fingerprint


def parallel(items, action):
    # Context shutdown joins every worker even on exception or interruption.
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(action, item) for item in items]
        for task in tasks:
            task.result()


def tool_json(raw, root, *, package_list=False):
    """Hash JSON objects structurally. Only pip's inventory is an unordered list."""
    data = json.loads(raw.replace(str(root), '{root}'))
    if package_list:
        if not isinstance(data, list):
            raise ValueError('Expected pip package list')
        return sorted(data, key=lambda item: json.dumps(item, sort_keys=True))
    if not isinstance(data, dict):
        raise ValueError('Expected npm JSON object')
    return data


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def wheels(directory):
    result = {}
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix != '.whl':
            raise ValueError('Invalid wheel cache entry')
        result[path.name] = digest(path)
    if not result:
        raise ValueError('Empty wheel cache')
    return result


def install_python(directory, cache, python):
    pip = [python, '-m', 'pip', '--isolated', '--disable-pip-version-check']
    store = cache / 'wheels'
    manifest = cache / 'sha256.json'
    try:
        valid = (not store.is_symlink() and not manifest.is_symlink()
                 and json.loads(manifest.read_bytes()) == wheels(store))
    except (ValueError, OSError):
        valid = False
    if not valid:
        print('RELEASE_CACHE backend cold', flush=True)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            stage = Path(tmp) / 'wheels'
            subprocess.run([*pip, 'wheel', '--no-cache-dir', '-w', stage, '-r', 'requirements.txt'],
                           cwd=directory, check=True)
            hashes = wheels(stage)
            if store.is_symlink() or store.is_file():
                store.unlink()
            elif store.exists():
                shutil.rmtree(store)
            stage.rename(store)
            marker = Path(tmp) / 'manifest'
            marker.write_text(json.dumps(hashes, sort_keys=True))
            marker.replace(manifest)
    else:
        print('RELEASE_CACHE backend verified', flush=True)
    subprocess.run([*pip, 'install', '--no-index', '--find-links', store, '-q', '-r', 'requirements.txt'],
                   cwd=directory, check=True)


def prepare(root, common, side, interpreter):
    started = time.monotonic()
    directory = root / side
    backend = side == 'backend'
    target = directory / ('venv' if backend else 'node_modules')
    if target.exists() or target.is_symlink():
        raise RuntimeError(f'Expected a fresh installation directory for {side}')

    def output(*args):
        return subprocess.check_output(args, cwd=directory).decode().strip()

    if backend:
        subprocess.run([interpreter, '-m', 'venv', 'venv'], cwd=directory, check=True)
        python = str(target / 'bin/python')
        if output(python, '-VV') != output(interpreter, '-VV'):
            raise RuntimeError('Unexpected virtual environment interpreter')
        versions = [output(python, '-VV'), output(python, '-m', 'pip', '--version').replace(str(root), ''),
                    output(python, '-m', 'pip', '--isolated', 'config', 'list')]
        inputs = ['requirements.txt']
    else:
        versions = [output('node', '-v'), output('npm', '-v'),
                    tool_json(output('npm', 'config', 'list', '--json'), root)]
        inputs = ['package.json', 'package-lock.json']
        if (directory / '.npmrc').exists():
            inputs.append('.npmrc')
    prefixes = ('PIP_', 'CC', 'CFLAGS', 'LDFLAGS', 'ARCHFLAGS') if backend else ('NPM_CONFIG_', 'NODE_')
    key = fingerprint(dict(platform=platform.platform(), arch=platform.machine(), tools=versions,
                           config={k: v for k, v in os.environ.items() if k.upper().startswith(prefixes)},
                           inputs={name: digest(directory / name) for name in inputs},
                           policy=digest(Path(__file__))))
    cache = common / 'release-packages' / side / key
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (cache / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if backend:
            install_python(directory, cache, python)
            key = fingerprint(dict(key=key, wheels=digest(cache / 'sha256.json')))
        else:
            # npm ci reconstructs node_modules and verifies lockfile integrity.
            subprocess.run(['npm', 'ci', '--prefer-offline', '--no-audit', '--no-fund',
                            '--cache', cache / 'npm'], cwd=directory, check=True)
    target.mkdir(exist_ok=True)
    (target / '.release-input').write_text(key)
    print(f'RELEASE_PREPARE side={side} key={key} seconds={time.monotonic()-started:.2f}', flush=True)
