"""Offline replies for fake SSH. Never imported by a release process."""
import json
import sys
import time


def record(challenge):
    phase = challenge['phase']
    scope = challenge['request']['scope']
    checks = ['owner', 'same-environment', 'bound-build', 'durable-session']
    if scope == 'frontend':
        checks += ['frontend-only', 'backend-untouched']
    else:
        checks += ['old-reconnect-denied', 'callbacks-recoverable', 'ledger-matched']
    if phase != 'resume':
        checks += ['maintenance-closed']
    if phase == 'drain' and scope != 'frontend':
        checks += ['all-four-stopped', 'children-empty', 'sessions-empty', 'scheduler-drained']
        checks += ['halt-' + r for r in ('api','actor','sync','wecom','scheduler','callback','retry')]
    if phase == 'start':
        checks += ['only-target-admitted', 'migrations-verified', 'consumption-paused']
    if phase in ('verify', 'resume'):
        checks += ['same-version-healthy', 'skills-matched', 'no-duplicate-effects']
    if phase == 'resume':
        checks += ['candidate-matched' if scope == 'full' else 'partial-no-candidate',
                   'admission-restored']
    now = int(time.time())
    return dict(schema=1, challenge=challenge, issued=now, expires=now+30, checks=checks)


if __name__ == '__main__':
    print(json.dumps(record(json.load(sys.stdin))))
