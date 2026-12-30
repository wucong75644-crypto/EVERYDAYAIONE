"""Exercise the platform Skill stages without a server, credentials or a real deployment."""
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / 'deploy/release.sh'
TARGET = 'ecommerce-image-prompts/v4'
DIGEST = 'a' * 64
OPTION = ['--publish-platform-skill', TARGET, DIGEST]
SECOND = [OPTION[0], 'reference-image-prompts/v8', 'b' * 64]
INHERIT = ['--inherit-platform-skill-scope', 'ecommerce-main-images']


@pytest.mark.parametrize('args', [
    ['--frontend-only'], ['--backend-only'], ['--skip-test'], ['--accept-and-close'],
    ['--deploy-main', '0' * 40], ['--rollback', '0' * 40], ['--recover-lock', 'unknown'],
    ['--publish-reference-prompts-skill'], ['--chat-image-skill-target', str(ENTRY)], OPTION,
    [OPTION[0], TARGET.replace('/v4', '/v5'), DIGEST], SECOND + ['--skip-test'],
])
def test_rejects_non_task_partial_or_ambiguous_release(args):
    result = subprocess.run(['bash', str(ENTRY), *OPTION, *args], cwd=ROOT,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert '只用于完整任务发布' in result.stderr or '仅接受一个平台 Skill' in result.stderr


@pytest.mark.parametrize('args', [[], ['../other', DIGEST], [TARGET, 'short'],
                                  ['name/v1/path', DIGEST], ['name/v1', DIGEST + ';']])
def test_invalid_target_rejected_before_any_remote_access(args):
    result = subprocess.run(['bash', str(ENTRY), OPTION[0], *args], cwd=ROOT,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and '仅接受一个平台 Skill' in result.stderr


@pytest.mark.parametrize('args', [
    INHERIT, OPTION + SECOND + INHERIT, OPTION + INHERIT + INHERIT, OPTION + [INHERIT[0], 'ecommerce-image-prompts'],
    OPTION + [INHERIT[0]], OPTION + [INHERIT[0], '../other'], OPTION + [INHERIT[0], 'foo;bar'],
])
def test_scope_inheritance_requires_one_distinct_source_and_explicit_target(args):
    result = subprocess.run(['bash', str(ENTRY), *args], cwd=ROOT,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and '原平台 Skill' in result.stderr


@pytest.mark.parametrize('source', ['', 'ecommerce-main-images', 'batch'])
@pytest.mark.parametrize('failure, expected', [
    ('', ['preflight', 'executor', 'apply', 'record']),
    ('preflight', ['preflight']),
    ('apply', ['preflight', 'executor', 'apply', 'unconfirmed']),
])
def test_preflight_before_executor_publication_before_record(tmp_path, failure, expected, source):
    entry = ENTRY.read_text()
    start = entry.index('platform_skill_stage() {')
    end = entry.index('if ! grep -q', start)
    apply_start = entry.rindex('if [[ -n "$platform_skill_target" ]]; then')
    complete = entry.index('release_executor_state=completed')
    assert entry.index('< "$database_guard"') < start < end < entry.index('release_executor_state=in_flight')
    assert entry.index('"${deploy_command[@]}" 3>&1') < apply_start < complete < entry.index('release_remote_state record')
    # Run the actual stage logic. SSH is replaced by a local shell that
    # reproduces the single command string parsed by the remote login shell.
    helper = tmp_path / 'deploy/publish-platform-skill.py'
    helper.parent.mkdir()
    helper.write_text("""
from pathlib import Path
import sys
stage = sys.argv[1]
source = Path('source').read_text()
extra = ['--sha256', 'b' * 64] if source == 'batch' else []
assert sys.argv[4:6] == ['--sha256', 'a' * 64]
if stage == 'pack':
    assert sys.argv[6:] == (['--source', 'examples/skills/catalog/platform/reference-image-prompts/v8',
                              *extra] if extra else [])
    assert sys.argv[2:4] == ['--source', 'examples/skills/catalog/platform/ecommerce-image-prompts/v4']
    print("payload with 'quotes' and $shell characters")
else:
    assert sys.argv[6:] == (extra or ['--inherit-from', source] if source else [])
    assert sys.argv[2:4] == ['--lock-token', 'local-token']
    assert sys.stdin.read().strip() == "payload with 'quotes' and $shell characters"
    with Path('trace').open('a') as log:
        print(stage, file=log)
    sys.exit(1 if stage == Path('failure').read_text() else 0)
""")
    (tmp_path / 'failure').write_text(failure)
    (tmp_path / 'source').write_text(source)
    harness = r"""
set -euo pipefail
release_lock_token=local-token
release_executor_state=not_started
release_log=release.log
commit_sha=local
SERVER_PORT=22 SERVER_USER=test SERVER_HOST=invalid
fail() { exit 1; }
ssh() {
    [[ $7 == test@invalid && $8 == /var/www/everydayai/backend/venv/bin/python ]] || return 2
    shift 8
    local cmd="$*"
    bash -c "python3 ${cmd/\/var\/www\/everydayai\//}"
}
trap 'if [[ $release_executor_state == unconfirmed ]]; then echo unconfirmed >> trace; fi' EXIT
"""
    harness += entry[entry.index('before_attempt_docs=false'):entry.index('if [[ "$publish_reference_prompts_skill" == true ]]; then')]
    harness += 'printf "%s" "$platform_skill_manifest" > manifest\n'
    harness += entry[start:end] + 'echo executor >> trace\n' + entry[apply_start:complete] + 'echo record >> trace\n'
    options = OPTION + (SECOND if source == 'batch' else INHERIT if source else [])
    result = subprocess.run(['bash', '-c', harness, 'test', *options], cwd=tmp_path,
                            text=True, capture_output=True, timeout=10)
    assert (result.returncode == 0) == (not failure), (result.stderr, (tmp_path / 'release.log').read_text())
    assert (tmp_path / 'manifest').read_text() == f'{TARGET} {DIGEST}' + (
        '\n' + ' '.join(SECOND[1:]) if source == 'batch' else '')
    assert (tmp_path / 'trace').read_text().splitlines() == expected


@pytest.mark.parametrize('protocol, options, expected', [
    (True, OPTION, 'automatic'),
    (True, OPTION + SECOND, 'automatic'),
    (True, OPTION + INHERIT, 'full'),
    (True, OPTION + SECOND + ['--full-test'], 'full'),
    (True, OPTION + SECOND + ['--enable-knowledge'], 'full'),
    (True, OPTION + ['--migration-file', 'backend/migrations/123_example.sql'], 'full'),
    (False, OPTION, 'full'),
    (False, OPTION + SECOND, 'reject'),
])
def test_package_release_test_selection(tmp_path, protocol, options, expected):
    entry = ENTRY.read_text()
    (tmp_path / 'deploy').mkdir()
    (tmp_path / 'deploy/deploy.sh').write_text('# PLATFORM_SKILL_TEST_PROTOCOL=1\n' if protocol else '')
    script = 'set -eo pipefail\nfail() { exit 20; }\ninfo() { :; }\n'
    script += entry[entry.index('before_attempt_docs=false'):entry.index('if [[ "$publish_reference_prompts_skill" == true ]]; then')]
    script += 'release_test_base=initial\n'
    script += entry[entry.index('deploy_args=()'):entry.index('# Older executors')]
    script += 'if [[ "$release_test_base" == initial ]]; then echo automatic; else echo full; fi\n'
    proc = subprocess.run(['bash', '-c', script, 'test', *options], cwd=tmp_path,
                          text=True, capture_output=True, timeout=5)
    assert proc.returncode == (20 if expected == 'reject' else 0), proc.stderr
    if expected != 'reject':
        assert proc.stdout.strip() == expected
