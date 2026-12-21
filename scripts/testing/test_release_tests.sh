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
for f in deploy/{release,deploy}.sh scripts/ci/{impact,documentation,run,release_environment,check_scope,release_tests}.py .github/workflows/pre-release-checks.yml frontend/scripts/list-related-tests.mjs; do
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
mkdir -p docs/document
echo '# Architecture' > docs/document/TECH_平台架构与职责边界.md
echo '[read](docs/document/TECH_平台架构与职责边界.md)' > AGENTS.md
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

# Use the executor's actual dispatch without loading deployment config or remote IO.
eval "$(sed -n '/^run_release_tests() {/,/^}/p' deploy/deploy.sh)"
FRONTEND_ONLY=false BACKEND_ONLY=false SKIP_TEST=false EVERYDAYAI_RELEASE_MODE=preview
snapshot() {
    git add .
    git -c user.name=test -c user.email=test@example.invalid commit -qm fixture
    EVERYDAYAI_RELEASE_COMMIT=$(git rev-parse HEAD)
}
auto_check() {
    run_release_tests > "$tmp/out" 2>&1 || { tail -30 "$tmp/out"; return 1; }
    grep -F "side=backend $1" "$tmp/out"
    grep -F "side=frontend $2" "$tmp/out"
}
none='required=0 reused=0 run=0'
echo 'import leaf' > backend/tests/test_leaf.py
echo 'def test_leaf(): pass' >> backend/tests/test_leaf.py
echo 'def load(n): return __import__(n)' > backend/loader.py
echo 'from loader import load' > backend/bridge.py
printf 'import bridge\ndef test_bridge(): pass\n' > backend/tests/test_bridge.py
printf 'import importlib\ndef test_plugin(): importlib.import_module("os" if True else "sys")\n' > backend/tests/test_plugin.py
snapshot
EVERYDAYAI_TEST_BASE=$EVERYDAYAI_RELEASE_COMMIT
echo 'x=1' > backend/leaf.py
snapshot
check backend run --file tests/test_leaf.py
auto_check 'required=3 reused=1 run=2' "$none"
grep -F '"tests/test_bridge.py", "tests/test_plugin.py"]' ../repo/.git/release-tests/"$EVERYDAYAI_RELEASE_COMMIT"/targeted-backend-*.json >/dev/null
auto_check 'required=3 reused=3 run=0' "$none"
TZ=UTC auto_check 'required=3 reused=0 run=3' "$none"
EVERYDAYAI_TEST_BASE=$EVERYDAYAI_RELEASE_COMMIT
echo '[broken](missing.md)' > README.md
snapshot
if run_release_tests > "$tmp/out" 2>&1; then exit 1; fi
grep 'docs=errors.*README.md.*missing.md' "$tmp/out"
if grep -F 'RELEASE_PLAN side=' "$tmp/out"; then exit 1; fi
# Explicit preview options use prepare, with no automatic test selection.
if EVERYDAYAI_DOCUMENT_BASE="$EVERYDAYAI_TEST_BASE" EVERYDAYAI_RELEASE_COMMIT="$EVERYDAYAI_RELEASE_COMMIT" \
    python3 scripts/ci/release_tests.py full prepare > "$tmp/out" 2>&1; then exit 1; fi
grep 'docs=errors.*README.md.*missing.md' "$tmp/out"
if EVERYDAYAI_DOCUMENT_BASE="$EVERYDAYAI_TEST_BASE" EVERYDAYAI_RELEASE_COMMIT="$EVERYDAYAI_TEST_BASE" \
    python3 scripts/ci/release_tests.py frontend prepare > "$tmp/out" 2>&1; then exit 1; fi
grep 'Document check requires the locked candidate' "$tmp/out"
echo 'no direct link' > AGENTS.md
echo 'valid' > README.md
snapshot
if run_release_tests > "$tmp/out" 2>&1; then exit 1; fi
grep 'docs=errors.*AGENTS.md.*missing-entry' "$tmp/out"
if EVERYDAYAI_DOCUMENT_BASE="$EVERYDAYAI_TEST_BASE" EVERYDAYAI_RELEASE_COMMIT="$EVERYDAYAI_RELEASE_COMMIT" \
    python3 scripts/ci/release_tests.py full prepare > "$tmp/out" 2>&1; then exit 1; fi
grep 'docs=errors.*AGENTS.md.*missing-entry' "$tmp/out"
git show "$EVERYDAYAI_TEST_BASE:AGENTS.md" > AGENTS.md
echo '[leaf](backend/leaf.py)' > README.md
snapshot
auto_check "$none" "$none"
EVERYDAYAI_TEST_BASE=$EVERYDAYAI_RELEASE_COMMIT
mkdir -p frontend/src
cp frontend/a.test.js frontend/src/palette.test.js
echo 'x=2' > backend/leaf.py
snapshot
auto_check 'required=3 reused=0 run=3' 'required=1 reused=0 run=1'
check full run
auto_check 'required=3 reused=3 run=0' 'required=1 reused=1 run=0'
grep 'docs=review.*README.md.*backend/leaf.py.*"updated": false' "$tmp/out"
# Simulate a backend interpreter version change at the same path.
mv backend/venv/bin/python backend/venv/bin/original
cat > backend/venv/bin/python <<'PYTHON'
#!/bin/bash
if [[ "$1" == -VV ]]; then echo different; else exec venv/bin/original "$@"; fi
PYTHON
chmod +x backend/venv/bin/python
auto_check 'required=3 reused=0 run=3' 'required=1 reused=1 run=0'
mv -f backend/venv/bin/original backend/venv/bin/python
echo change > global.txt
snapshot
check backend run --file tests/test_leaf.py
auto_check 'required=full reused=0 run=full' 'required=full reused=0 run=full'
auto_check 'required=full reused=full run=0' 'required=full reused=full run=0'
printf 'import pytest\n@pytest.mark.skip\ndef test_skip(): pass\n' > backend/tests/test_skip.py
if check backend run --file tests/test_leaf.py --file tests/test_skip.py; then exit 1; fi
grep -F 'selected files entirely skipped' "$tmp/out"
EVERYDAYAI_TEST_BASE=$EVERYDAYAI_RELEASE_COMMIT
echo '# mixed' >> backend/tests/test_leaf.py
snapshot
auto_check 'required=4 reused=0 run=4' "$none"
grep -F 'run=full reasons=selected-files-skipped' "$tmp/out"
auto_check 'required=4 reused=3 run=0 reasons=whole-suite-skips=1' "$none"
! grep -F 'run=full' "$tmp/out"
# Historical skips only affect order. Retry the suspect file on the new tree.
echo '# still skipped' >> backend/tests/test_skip.py
snapshot
auto_check 'required=4 reused=0 run=4 reasons=probe-historical-skips=1' "$none"
grep -F 'run=full reasons=selected-files-skipped' "$tmp/out"
[[ $(grep -c 'RELEASE_TESTS start side=backend' "$tmp/out") == 2 ]]
echo 'def test_skip(): pass' > backend/tests/test_skip.py
snapshot
auto_check 'required=4 reused=0 run=4 reasons=probe-historical-skips=1' "$none"
! grep -F 'run=full' "$tmp/out"
printf 'import pytest\n@pytest.mark.skip\ndef test_skip(): pass\n' > backend/tests/test_skip.py
# Whole-suite evidence must not invent collection for an empty module.
echo '# no cases' > backend/tests/test_empty.py
snapshot
check backend run
if run_release_tests > "$tmp/out" 2>&1; then exit 1; fi
! grep -F 'run=full' "$tmp/out"
grep -E 'not collected|tests failed or no tests collected' "$tmp/out"
if check backend run --file tests/test_leaf.py --file tests/test_empty.py; then exit 1; fi
grep -F 'selected files not collected' "$tmp/out"
rm backend/tests/test_empty.py
echo '# skip-only' >> backend/tests/test_skip.py
snapshot
EVERYDAYAI_TEST_BASE=$EVERYDAYAI_RELEASE_COMMIT
echo '# only' >> backend/tests/test_skip.py
snapshot
check backend run --file tests/test_bridge.py --file tests/test_plugin.py
auto_check 'required=3 reused=2 run=1' "$none"
grep -F 'run=full reasons=selected-files-skipped' "$tmp/out"
auto_check 'required=3 reused=2 run=0 reasons=whole-suite-skips=1' "$none"
rm backend/tests/test_skip.py
touch backend/tests/__init__.py
printf 'def get(): return 1\ndef test_get(): assert get() > 0\n' > backend/tests/test_base.py
cat > backend/tests/test_consumer.py <<'PY'
import importlib
def test_consumer():
    path = "tests.test_base"
    assert importlib.import_module(path).get() == 1
PY
snapshot
EVERYDAYAI_TEST_BASE=$EVERYDAYAI_RELEASE_COMMIT
printf 'def get(): return 2\ndef test_get(): assert get() > 0\n' > backend/tests/test_base.py
snapshot
check backend run --file tests/test_base.py
if run_release_tests > "$tmp/out" 2>&1; then exit 1; fi
grep -F 'side=backend required=4 reused=1 run=3' "$tmp/out"
if grep -F 'run=full' "$tmp/out"; then exit 1; fi
grep -F 'FAILED tests/test_consumer.py' "$tmp/out"
# Keep a passing static consumer: zero hits would otherwise hide a missed loader.
cat > frontend/src/ab.test.ts <<'TS'
import {test, expect} from 'vitest'
import {amount} from './calc.ts'
test('static', () => expect(amount()).toBeGreaterThan(0))
TS
for loader in actual computed; do
    echo 'export function amount(){return 1}' > frontend/src/calc.ts
    if [[ "$loader" == actual ]]; then
        call='const {amount} = await vi.importActual("./calc")'
        expected='required=2 reused=0 run=2'
    else
        call='const name="calc"; const {amount}=require("./"+name+".ts")'
        expected='required=full reused=0 run=full reasons=uncertain-frontend'
    fi
    cat > frontend/src/dynamic.test.ts <<TS
import {test, expect, vi} from 'vitest'
test('consumer', async () => { $call; expect(amount()).toBe(1) })
TS
    snapshot
    EVERYDAYAI_TEST_BASE=$EVERYDAYAI_RELEASE_COMMIT
    check frontend run
    echo 'export function amount(){return 2}' > frontend/src/calc.ts
    snapshot
    if run_release_tests > "$tmp/out" 2>&1; then exit 1; fi
    grep -F "side=frontend $expected" "$tmp/out"
    grep -F 'FAIL  src/dynamic.test.ts' "$tmp/out"
done
echo 'automatic release tests passed'
