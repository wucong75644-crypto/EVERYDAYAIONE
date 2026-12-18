#!/bin/bash
# Offline fixture. Run with pytest available in python and Vitest in npm cache.
set -euo pipefail
src=$(cd "$(dirname "$0")/../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
mkdir repo
cd repo
git init -q
for f in deploy/deploy.sh scripts/ci/{run,check_scope,release_tests}.py .github/workflows/pre-release-checks.yml frontend/scripts/list-related-tests.mjs; do
    mkdir -p "$(dirname "$f")"
    cp "$src/$f" "$f"
done
mkdir -p backend/services/sandbox backend/tests
echo 'def build_sandbox_environment(): return {}' > backend/services/sandbox/functions.py
mkdir backend/matplotlib
touch backend/matplotlib/{__init__,font_manager}.py
cat > backend/tests/test_sample.py <<'PY'
from pathlib import Path
import pytest

def test_first():
    assert not Path('../.fail').exists()

@pytest.mark.skip
def test_second(): pass
PY
cp "$src"/frontend/package*.json frontend/
echo "import {test, expect} from 'vitest'; test('ok',()=>expect(1).toBe(1))" > frontend/a.test.js
printf 'node_modules/\nvenv\n__pycache__/\n.fail\n' > .gitignore
(cd frontend && npm ci --offline --no-audit --no-fund)
git add .
git -c user.name=test -c user.email=test@example.invalid commit -qm fixture
git worktree add -q --detach ../second
setup() {
    python -m venv --without-pip backend/venv
    python -c 'import sysconfig; print(sysconfig.get_path("purelib"))' > "$(echo backend/venv/lib/python*/site-packages)/fixture.pth"
}
setup
export PYTEST_ADDOPTS='-k nonexistent'
check() {
    python3 scripts/ci/release_tests.py "$@" > "$tmp/out" 2>&1 || { tail -60 "$tmp/out"; return 1; }
}
hit() { check full reuse; grep 'RELEASE_TESTS reused' "$tmp/out"; }
miss() { check "$@"; grep 'passed' "$tmp/out"; }
miss full run
cd ../second
setup
(cd frontend && npm ci --offline --no-audit --no-fund)
hit
miss frontend run --file a.test.js
check frontend reuse --file a.test.js
grep 'RELEASE_TESTS reused' "$tmp/out"
hit
touch .fail
if check full run; then exit 1; fi
if check full reuse; then exit 1; fi
rm .fail
miss full reuse
miss backend run
hit
miss backend reuse --file tests/test_sample.py
check backend reuse --file tests/test_sample.py
grep 'RELEASE_TESTS reused' "$tmp/out"
hit
touch dirty
miss backend reuse --file tests/test_sample.py
rm dirty
hit
state="../repo/.git/release-tests/$(git rev-parse HEAD)"
touch "$state/incomplete"
miss full reuse
echo '{' > "$state/full.json"
miss full reuse
touch dirty
if check full reuse; then exit 1; fi
rm dirty
miss full reuse
git -c user.name=test -c user.email=test@example.invalid commit --allow-empty -qm changed
miss full reuse
touch .fail
if check backend run --file tests/test_sample.py; then exit 1; fi
rm .fail
(cd ../repo && hit)
TZ=UTC miss full reuse
echo "import pytest; pytestmark=pytest.mark.skip" > backend/tests/test_empty.py
echo "def test_empty(): pass" >> backend/tests/test_empty.py
if check backend run --file tests/test_empty.py; then exit 1; fi
rm backend/tests/test_empty.py
python3 scripts/ci/release_tests.py backend reuse > "$tmp/a" &
first=$!
python3 scripts/ci/release_tests.py backend reuse > "$tmp/b" &
second=$!
wait "$first"
wait "$second"
[[ $(cat "$tmp/a" "$tmp/b" | grep -c 'RELEASE_TESTS reused') == 1 ]]
echo 'release tests passed'
