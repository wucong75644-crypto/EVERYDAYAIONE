#!/bin/bash
# Supply a local wheelhouse containing pytest and dependencies. No network access.
set -euo pipefail
src=$(cd "$(dirname "$0")/../.." && pwd)
wheels=$(cd "${1:?offline pytest wheelhouse}" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/repo"
cd "$tmp/repo"
git init -q
git config user.name fixture
git config user.email fixture@example.invalid
for f in deploy/{release,deploy}.sh scripts/ci/{impact,documentation,run,check_scope,release_tests,release_environment}.py .github/workflows/pre-release-checks.yml frontend/scripts/list-related-tests.mjs; do
    mkdir -p "$(dirname "$f")"
    cp "$src/$f" "$f"
done
mkdir -p backend/{tests,services/sandbox,matplotlib} frontend
echo 'def build_sandbox_environment(): return {}' > backend/services/sandbox/functions.py
touch backend/matplotlib/{__init__,font_manager}.py
printf '%s\n' --no-index "--find-links $wheels" pytest > backend/requirements.txt
printf 'venv/\n__pycache__/\nnode_modules/\n' > .gitignore
printf 'import leaf\ndef test_x(): assert leaf.x > 0\n' > backend/tests/test_x.py
printf 'from leaf import x\ndef test_consumer(): assert x != 5\n' > backend/tests/test_consumer.py
echo 'x=1' > backend/leaf.py
echo '[leaf](backend/leaf.py)' > README.md
cp "$src"/frontend/package*.json frontend/
# Seed each isolated npm cache from the offline fixture's existing content store.
export FIXTURE_NPM=$(command -v npm)
export FIXTURE_CONTENT=$(npm config get cache)/_cacache
mkdir "$tmp/bin"
cat > "$tmp/bin/npm" <<'NPM'
#!/bin/bash
set -eu
if [[ "$1" == ci ]]; then
    cache=${!#}
    [[ "$cache" == */release-packages/frontend/*/npm ]]
    mkdir -p "$cache"
    [[ -e "$cache/_cacache" ]] || ln -s "$FIXTURE_CONTENT" "$cache/_cacache"
fi
exec "$(dirname "$0")/real-npm" "$@"
NPM
ln -s "$FIXTURE_NPM" "$tmp/bin/real-npm"
chmod +x "$tmp/bin/npm"
export PATH="$tmp/bin:$PATH" npm_config_ignore_scripts=true npm_config_offline=true npm_config_audit=false
mkdir -p docs/document
echo '# Architecture' > docs/document/TECH_平台架构与职责边界.md
echo '[read](docs/document/TECH_平台架构与职责边界.md)' > AGENTS.md
git add .
git commit -qm base
base=$(git rev-parse HEAD)
verify() { python3.12 scripts/ci/release_tests.py "$@"; }
develop() { verify backend develop --file tests/test_x.py; }
eval "$(sed -n '/^prepare_dependencies() {/,/^}/p' deploy/deploy.sh)"
eval "$(sed -n '/^run_release_tests() {/,/^}/p' deploy/deploy.sh)"
EVERYDAYAI_PYTHON_BIN=python3.12
EVERYDAYAI_RELEASE_MODE=preview EVERYDAYAI_TEST_BASE=$base
FRONTEND_ONLY=false BACKEND_ONLY=false SKIP_TEST=false
auto() { EVERYDAYAI_RELEASE_COMMIT=$(git rev-parse HEAD) run_release_tests; }
echo 'x=2' > backend/leaf.py
mkdir frontend/src
echo "import {test,expect} from 'vitest'; test('order',()=>expect(1).toBe(1))" > frontend/src/order.test.js
echo 'fixture only' > debug.pem
oid=$(git hash-object debug.pem)
if develop || git cat-file -e "$oid"; then exit 1; fi
rm debug.pem
develop > "$tmp/develop.log"
grep 'backend cold' "$tmp/develop.log"
grep 'docs=review.*README.md.*backend/leaf.py' "$tmp/develop.log"
git diff --cached --quiet
echo 'link removed' > AGENTS.md
develop > "$tmp/route.log"
grep 'docs=errors.*AGENTS.md.*missing-entry' "$tmp/route.log"
grep 'RELEASE_TESTS snapshot' "$tmp/route.log"
git show HEAD:AGENTS.md > AGENTS.md
develop | grep 'backend verified'
env -u npm_config_offline -u npm_config_audit npm_config_offline=true npm_config_audit=false \
    python3.12 scripts/ci/release_tests.py frontend develop --file src/order.test.js
git add frontend/src/order.test.js
git commit -qam candidate
for audit in false true; do
    git worktree add -q --detach "$tmp/$audit" HEAD
    (
        cd "$tmp/$audit"
        export npm_config_audit="$audit"
        prepare_dependencies
        auto > "$tmp/$audit.log"
        if [[ "$audit" == false ]]; then
            grep 'side=frontend required=1 reused=1 run=0' "$tmp/$audit.log"
            grep 'side=backend required=2 reused=1 run=1' "$tmp/$audit.log"
        else
            grep 'side=frontend required=1 reused=0 run=1' "$tmp/$audit.log"
        fi
    )
done
prepare_dependencies
auto | grep 'side=backend required=2 reused=2 run=0'
TZ=UTC auto | grep 'side=backend required=2 reused=0 run=2'
echo 'x=3' > backend/leaf.py
printf garbage > "$(find .git/release-packages/backend -name 'pytest-*.whl' | head -1)"
develop | grep 'backend cold'
echo 'x=4' > backend/leaf.py
git commit -qam drift
auto | grep 'side=backend required=2 reused=0 run=2'
echo 'x=5' > backend/leaf.py
develop
git commit -qam consumer
if auto > .git/consumer.log 2>&1; then exit 1; fi
grep 'FAILED tests/test_consumer.py' .git/consumer.log
echo 'x=-1' > backend/leaf.py
if develop; then exit 1; fi
git commit -qam broken
if auto; then exit 1; fi
echo 'development evidence passed'
