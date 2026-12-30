"""Offline advisory only. Never load a supplied plan or write release evidence."""
import argparse
import ast
from collections import defaultdict, deque
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile

import check_scope as policy
import documentation
from release_tests import validate_test_name


def eligible(side, name):
    try:
        validate_test_name(side, name)
        return True
    except ValueError:
        return False


def sources(root, sha, side, reasons):
    """Read regular Git blobs only, without checkout filters or symlink traversal."""
    prefix = 'frontend/src/' if side == 'frontend' else 'backend/'
    objects = []
    for row in policy.git('ls-tree', '-rz', sha, '--', prefix, root=root).split(b'\0'):
        if not row:
            continue
        meta, path = row.decode().split('\t', 1)
        mode, kind, oid = meta.split()
        if not mode.startswith('100') or not policy.safe_path(path) or policy.sensitive(path):
            reasons.add('unsupported-tree-entry')
            continue
        if path.endswith('.py' if side == 'backend' else ('.ts', '.tsx', '.js', '.jsx', '.mjs')):
            objects.append((oid, path.split('/', 1)[1]))
    data = subprocess.check_output(['git', 'cat-file', '--batch'], cwd=root,
                                   input=b''.join(oid.encode()+b'\n' for oid, _ in objects))
    offset = 0
    for oid, name in objects:
        end = data.index(b'\n', offset)
        size = int(data[offset:end].split()[-1])
        offset = end + 1 + size + 1
        yield name, data[end+1:offset-1]


def imports(tree, package, reasons, dynamic):
    loaders = {item.asname for stmt in ast.walk(tree)
               if isinstance(stmt, ast.ImportFrom) and stmt.module == 'importlib'
               for item in stmt.names if item.name == 'import_module' and item.asname}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from ((item.name, '*', node, item.asname or item.name.split('.')[0]) for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split('.')[:len(package.split('.'))-node.level+1] if node.level else []
            base = '.'.join(filter(None, [*parts, node.module]))
            for item in node.names:
                binding = item.asname or item.name
                yield base, item.name, node, binding
                yield base + '.' + item.name, '*', node, binding
        elif isinstance(node, ast.Call):
            func = getattr(node.func, 'id', getattr(node.func, 'attr', ''))
            if func in loaders:
                func = 'import_module'
            if func in ('patch', 'setattr', 'delattr', 'mocker') and node.args:
                target = node.args[0]
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    yield target.value, '*', node, '*'
            if func in ('import_module', '__import__', 'exec', 'eval', 'load_module'):
                if (func in ('import_module', '__import__') and node.args
                        and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                        and not node.args[0].value.startswith('.')):
                    yield node.args[0].value, '*', node, '*'
                else:
                    if func in ('import_module', '__import__'):
                        dynamic.add(node)
                    reasons.add('dynamic-python-reference' if func in ('import_module', '__import__')
                                else 'runtime-evaluation')
        elif isinstance(node, ast.Assign) and any(getattr(t, 'id', '') == 'pytest_plugins' for t in node.targets):
            reasons.add('pytest-plugins')
            for item in ast.walk(node.value):
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    yield item.value, '*', node, '*'


def open_exports(tree):
    # PEP 562 resolves arbitrary missing attributes. A decorator can register
    # its argument under a different name or in a container at import time.
    return {'__getattr__'} | {stmt.name for stmt in tree.body if getattr(stmt, 'decorator_list', ())}


def module_bindings(tree):
    """Names bound in the module itself, excluding function and class locals."""
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield stmt.name
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for item in stmt.names:
                yield item.asname or item.name.split('.')[0]
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            if isinstance(stmt, ast.AnnAssign) and stmt.value is None:
                continue
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for target in targets:
                for node in ast.walk(target):
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                        yield node.id


def dynamic_exports(tree, calls):
    # A deferred import inside a function cannot affect unrelated constants
    # merely imported from the same module. Follow aliases and derived exports.
    symbols = set()
    statements = [(stmt, set(ast.walk(stmt))) for stmt in tree.body]
    while True:
        before = len(symbols)
        for stmt, nodes in statements:
            if not (calls & nodes or any(isinstance(n, ast.Name) and n.id in symbols for n in nodes)):
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                symbols.add(stmt.name)
            elif calls & nodes:
                return {'*'}  # module-level execution
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for target in targets:
                    while isinstance(target, (ast.Subscript, ast.Attribute)):
                        target = target.value
                    if not isinstance(target, ast.Name):
                        return {'*'}
                    symbols.add(target.id)
            else:
                return {'*'}
        if len(symbols) == before:
            return {'*'} if not symbols or symbols & open_exports(tree) else symbols


def export_flow(tree, name):
    """Index module bindings once. A nested import affects its enclosing API."""
    owners, users = {}, defaultdict(set)
    for symbol in open_exports(tree):
        users[symbol].add('*')
    for stmt in tree.body:
        owner = getattr(stmt, 'name', '*')
        if name.endswith('/__init__.py') and isinstance(stmt, ast.ClassDef):
            users[owner].add('*')
        if (isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.decorator_list
                and (name.startswith('api/') or any(
                    isinstance(d, ast.Call) and any(k.arg == 'response_model' for k in d.keywords)
                    for d in stmt.decorator_list))):
            for expr in [*stmt.decorator_list, stmt.args, stmt.returns]:
                if expr:
                    for ref in ast.walk(expr):
                        if isinstance(ref, ast.Name):
                            users[ref.id].add('@api')
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name) and isinstance(stmt.value, ast.Name)):
            owner = stmt.targets[0].id
        for node in ast.walk(stmt):
            if isinstance(node, (ast.Import, ast.ImportFrom, ast.Call, ast.Assign)):
                owners[node] = stmt
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                users[node.id].add(owner)
            if isinstance(node, ast.Call):
                func = getattr(node.func, 'id', '')
                if func in ('globals', 'locals', 'exec', 'eval') or (func == 'vars' and not node.args):
                    users['*'].add(owner)

    def exports(node, binding):
        stmt = owners[node]
        if stmt is node and isinstance(stmt, (ast.Import, ast.ImportFrom)):
            return binding
        return getattr(stmt, 'name', '*')
    return exports, users


def propagate(seeds, links, uses, reasons, initial=None):
    paths = {name: [name] for name in sorted(seeds)}
    seen = defaultdict(set)
    queue = deque((name, initial or {'*'}) for name in paths)
    parents = defaultdict(set)
    while queue:
        name, incoming = queue.popleft()
        if '*' in seen[name]:
            continue
        symbols = set()
        todo = list(incoming)
        while todo:
            sym = todo.pop()
            if sym in symbols or sym in seen[name]:
                continue
            symbols.add(sym)
            # dynamic_exports already closed the initial set over mutations
            # and derived bindings, including dictionary entries.
            if initial is None or name not in seeds:
                todo.extend(uses[name].get(sym, ()))
                todo.extend(uses[name].get('*', ()))
        if not symbols:
            continue
        seen[name].update(symbols)
        if '@api' in symbols:
            reasons.add('api-signature:' + name)
        if '*' in symbols and name.endswith('/__init__.py'):
            reasons.add('package-initialization:' + name)
        if PurePosixPath(name).name == 'conftest.py':
            reasons.add('pytest-conftest-subtree:' + name)
        for caller, selector, export in sorted(links[name]):
            if '*' in symbols or selector == '*' or selector in symbols:
                parents[caller].add(name)
                paths.setdefault(caller, paths[name] + [caller])
                queue.append((caller, {export}))
    return paths, parents


def initialization(tree):
    """Compare import-time execution on both sides, including removed effects."""
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for expr in [*stmt.decorator_list, *stmt.args.defaults, *stmt.args.kw_defaults,
                         stmt.returns, *(arg.annotation for arg in
                         [*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs])]:
                if expr and any(isinstance(n, ast.Call) for n in ast.walk(expr)):
                    yield ast.dump(expr)
            if stmt.decorator_list:
                yield ast.dump(stmt)
        elif isinstance(stmt, ast.ClassDef):
            if stmt.decorator_list or stmt.keywords:
                yield ast.dump(stmt)
            else:
                yield tuple(map(ast.dump, stmt.bases))
                yield from initialization(stmt)
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        elif isinstance(stmt, ast.Assign) and all(isinstance(t, ast.Name) for t in stmt.targets):
            value = stmt.value
            if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                    and value.func.id == 'frozenset' and not value.keywords and len(value.args) == 1
                    and isinstance(value.args[0], ast.Set)
                    and all(isinstance(x, ast.Constant) for x in value.args[0].elts)):
                continue
            if not isinstance(value, ast.Constant):
                yield ast.dump(stmt)
        else:
            yield ast.dump(stmt)


def backend(root, sha, inputs, reasons, precaution=None, base=None):
    older = set(policy.git('ls-tree', '-r', '--name-only', base, '--', 'backend/',
                           root=root).decode().splitlines()) if base else set()
    dynamic_seeds = {}
    added_effects, removed = set(), {}
    uses = defaultdict(dict)
    modules, reverse = defaultdict(set), defaultdict(set)
    for name, data in sources(root, sha, 'backend', reasons):
        module = name[:-3].replace('/', '.').removesuffix('.__init__')
        modules[module].add(name)
        package = module if name.endswith('/__init__.py') else module.rpartition('.')[0]
        try:
            tree = ast.parse(data)
        except (SyntaxError, ValueError, RecursionError):
            reasons.add('unparsed-python:' + name)
            continue
        risks = set()
        calls = set()
        exports, uses[name] = export_flow(tree, name)
        for ref, symbol, node, binding in imports(tree, package, risks, calls):
            ref = ref.removeprefix('backend.')
            if ref:
                reverse[ref].add((name, symbol, exports(node, binding)))
        if name in inputs:
            reasons.update(risks)
            if base and not name.startswith('tests/') and 'backend/' + name not in older:
                if list(initialization(tree)):
                    added_effects.add(name)
            if not name.startswith('tests/') and 'backend/' + name in older:
                try:
                    old = ast.parse(policy.git('show', base + ':backend/' + name, root=root))
                    removed[name] = set(module_bindings(old)).difference(module_bindings(tree))
                    if list(initialization(old)) != list(initialization(tree)):
                        reasons.add('changed-module-initialization:' + name)
                except (SyntaxError, ValueError, RecursionError):
                    reasons.add('unparsed-base:' + name)
        # Tests can export helpers loaded dynamically by other tests too.
        elif 'dynamic-python-reference' in risks:
            dynamic_seeds[name] = dynamic_exports(tree, calls)
    regular = {p for group in modules.values() for p in group}
    edges = defaultdict(set)
    for ref, callers in reverse.items():
        original = ref
        while ref and ref not in modules:
            ref = ref.rpartition('.')[0]
        for name in modules.get(ref, ()):
            for caller, symbol, export in callers:
                selector = original[len(ref)+1:].split('.')[0] if original != ref else symbol
                # A missing import can prevent the caller itself loading, even
                # for users of a different export. Carry that through facades.
                if selector in removed.get(name, ()):
                    export = '*'
                if caller.endswith('/__init__.py') and name in added_effects:
                    reasons.add('package-initialization:' + caller)
                edges[name].add((caller, selector, export))
    paths, parents = propagate(inputs, edges, uses, reasons)
    for seed, symbols in dynamic_seeds.items():
        possible, _ = propagate({seed}, edges, uses, reasons, symbols)
        tests = {p: chain for p, chain in possible.items() if eligible('backend', p)}
        if not tests:
            reasons.add('uncovered-dynamic-caller:' + seed)
        if precaution is not None:
            precaution[seed] = tests
    hits = {p: chain for p, chain in paths.items() if eligible('backend', p)}
    # Mark every seed with a path to a test even when shortest evidence
    # chooses another seed. Avoid conflating unrelated covered changes.
    covered = set(hits)
    queue = deque(hits)
    while queue:
        for dep in parents[queue.popleft()] - covered:
            covered.add(dep)
            queue.append(dep)
    for name in inputs:
        for test in policy.BACKEND_MAP.get('backend/' + name, []):
            if eligible('backend', test) and test in regular:
                hits.setdefault(test, [name, 'BACKEND_MAP', test])
            else:
                reasons.add('backend-test-map-missing')
        if name not in covered and not policy.BACKEND_MAP.get('backend/' + name):
            reasons.add('uncovered-python:' + name)
        if name.startswith(('core/', 'config/', 'db/')) or name in ('main.py', 'config.py', '__init__.py'):
            reasons.add('backend-core:' + name)
    return hits


def frontend(root, sha, inputs, reasons, assets=()):
    hits = {p: [p] for p in inputs if eligible('frontend', p)}
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp).resolve()
        output = directory / 'result.json'
        blobs = {p: data.decode('utf8', 'replace') for p, data in sources(root, sha, 'frontend', reasons)}
        try:
            subprocess.run(['node', str(policy.ROOT / 'frontend/scripts/list-related-tests.mjs'),
                            str(output), '--snapshot', *sorted(inputs)], cwd=directory,
                           input=json.dumps(blobs).encode(), check=True, timeout=120,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            result = json.loads(output.read_text())
            reasons.update('shared-frontend-asset:' + p for p in assets if p in result['externalAssets'])
            reasons.update('uncovered-frontend:' + p for p in result['uncovered'] if p not in hits)
            reasons.update('uncertain-frontend:' + p for p in result['uncertain'])
            for path, related in result['byInput'].items():
                for test in related:
                    name = Path(test).relative_to(directory).as_posix()
                    if name in blobs and eligible('frontend', name):
                        if path in result['direct'].get(name, []) and name not in inputs:
                            hits[name] = [path, name]
                        else:
                            hits.setdefault(name, [path, 'vitest-related', name])
                    else:
                        reasons.add('unsupported-vitest-file')
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            reasons.add('vitest-discovery-unavailable')
    return hits


PLATFORM_TEST = 'tests/test_platform_skill_candidates.py'
PLATFORM_ROOT = 'examples/skills/catalog/platform/'
PLATFORM_TARGET = r'[a-z][a-z0-9_-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}'
PLATFORM_FILE = re.compile(PLATFORM_ROOT + '(' + PLATFORM_TARGET + r')/(?:SKILL\.md|assets/[a-z][a-z0-9_-]{0,63}\.(?:md|txt|json|csv))')


def platform_targets_from_env():
    """Bind explicitly requested packages to this checkout, even on an empty diff."""
    targets = []
    for line in os.environ.get('EVERYDAYAI_PLATFORM_SKILL_TARGETS', '').splitlines():
        match = re.fullmatch(rf'({PLATFORM_TARGET}) ([0-9a-f]{{64}})', line)
        if not match or match[1] in targets:
            raise ValueError('Invalid or duplicate platform Skill target')
        path = policy.ROOT / PLATFORM_ROOT / match[1] / 'SKILL.md'
        if (path.resolve(strict=True) != path or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != match[2]):
            raise ValueError('Platform Skill source mismatch')
        targets.append(match[1])
    return tuple(targets)


def _new_packages(base, sha, changes, root):
    # Only complete, newly added version directories can narrow the global fallback.
    # Git modes matter: text-looking links and submodules are not package data.
    groups = defaultdict(set)
    for change in changes:
        if change['status'] == 'A':
            path, = change['paths']
            match = PLATFORM_FILE.fullmatch(path)
            if match:
                groups[match[1]].add(path)
    result = {}
    for target, paths in groups.items():
        prefix = PLATFORM_ROOT + target
        if prefix + '/SKILL.md' not in paths or policy.git('ls-tree', base, '--', prefix, root=root):
            continue
        tree = policy.git('ls-tree', '-rz', sha, '--', prefix, root=root).decode().split('\0')[:-1]
        if (all(entry.startswith('100644 blob ') for entry in tree)
                and {entry.split('\t', 1)[1] for entry in tree} == paths):
            result.update(dict.fromkeys(paths, target))
    return result


def only_platform_packages(base, sha, root=policy.ROOT):
    changes, _ = policy.candidate_diff(sha, base, root=root)
    recognized = _new_packages(base, sha, changes, root)
    return bool(recognized) and all(p in recognized for c in changes for p in c['paths'])


def analyze(base, sha, root=policy.ROOT, platform_targets=()):
    ci, changes, tracked = policy.make_plan(sha, base, mode='shadow', root=root, include_diff=True)
    packages = (_new_packages(base, sha, changes, root)
                if 'backend/' + PLATFORM_TEST in tracked else {})
    # The requested revisions come first so a batch is tested together even
    # if the Git range also introduces older revisions of these same keys.
    targets = list(dict.fromkeys([*platform_targets, *sorted(set(packages.values()))]))
    for target in targets:
        if (not re.fullmatch(PLATFORM_TARGET, target)
                or PLATFORM_ROOT + target + '/SKILL.md' not in tracked):
            raise ValueError('Missing or invalid platform Skill target')
    if targets and 'backend/' + PLATFORM_TEST not in tracked:
        raise RuntimeError('Missing platform Skill candidate tests')
    sides = ('frontend', 'backend')
    assets = set()
    inputs = {s: set() for s in sides}
    reasons = {s: set() for s in sides}
    for change in changes:
        for path in change['paths']:
            if path in packages or policy.documentation(path):
                continue
            side, _, name = path.partition('/')
            internal = path.startswith('backend/services/') and name.endswith('.py')
            contract = 'contract' in path.lower() and (
                not internal or re.search(r'(?i)(?:^|/)contracts?(?:/|\.py)|api|wire|public|client|openapi|websocket|shared', path))
            if side not in sides or (not path.startswith('backend/tests/') and (contract or re.search(
                    r'auth|permission|identity|protocol|schema|security|tenant|(?:^|/)(api|types|shared|models|migrations)/',
                    path, re.I))):
                for values in reasons.values():
                    values.add('shared-security-or-global:' + path)
            if side not in sides:
                continue
            if change['status'][0] not in 'AM':
                reasons[side].add('delete-rename-or-type-change:' + path)
            if side == 'frontend':
                single = policy.classify([change], tracked, sha=sha, base=base)
                reasons[side].update(single['reasons'])
                if not path.startswith('frontend/src/') or not name.endswith(('.ts', '.tsx', '.js', '.jsx')):
                    reasons[side].add('frontend-config-or-asset')
                    continue
            elif not name.endswith('.py'):
                if name.endswith(('.json', '.css', '.svg', '.png')):
                    assets.add(path)
                reasons[side].add('backend-config-or-dependency')
                continue
            if path in tracked:
                inputs[side].add(name)
    report = dict(ci_shadow=ci, commit=sha, base=base,
                  tree=policy.git('rev-parse', sha+'^{tree}', root=root).decode().strip(),
                  policy=policy.policy_digest(('scripts/ci/impact.py', 'scripts/ci/release_tests.py',
                                               'scripts/ci/documentation.py')),
                  changes=changes, advisory={}, platform_targets=targets,
                  documentation=documentation.analyze(root, base, sha, changes, tracked))
    for side, discover in zip(sides, (frontend, backend)):
        precaution = {}
        options = {'precaution': precaution, 'base': base} if side == 'backend' else {'assets': assets}
        needed = inputs[side] or (side == 'frontend' and assets)
        hits = discover(root, sha, inputs[side], reasons[side], **options) if needed else {}
        extra = {p for tests in precaution.values() for p in tests} - hits.keys()
        if inputs[side] and not hits:
            reasons[side].add('no-associated-tests')
        if side == 'backend' and targets:
            hits[PLATFORM_TEST] = ['platform-skill-candidates', PLATFORM_TEST]
        scope = side if reasons[side] else 'targeted-' + side if hits else 'none'
        report['advisory'][side] = dict(scope=scope, files=sorted(hits), evidence=hits,
                                        precaution=precaution, additional_files=sorted(extra),
                                        suggested_files=sorted(hits.keys() | extra),
                                        direct=sorted(p for p, chain in hits.items() if len(chain) <= 2 or 'BACKEND_MAP' in chain),
                                        reasons=sorted(reasons[side]))
    shared = [r for r in reasons['backend'] if r.startswith('api-signature:')]
    if shared:
        front = report['advisory']['frontend']
        front.update(scope='frontend', reasons=sorted(reasons['frontend'].union(shared)))
    report['fingerprint'] = policy.fingerprint(report)
    return report


def compare(report, failures):
    missed = []
    direct_missed = []
    count = 0
    for line in failures:
        name = line.strip().split('::', 1)[0]
        if not name:
            continue
        side, _, path = name.partition('/')
        if side not in report['advisory'] or not eligible(side, path):
            raise ValueError('Expected repository-relative test names only')
        count += 1
        if path not in report['advisory'][side]['direct']:
            direct_missed.append(name)
        if path not in report['advisory'][side]['files']:
            missed.append(name)
    if not count:
        raise ValueError('Empty comparison')
    return dict(total=count, missed=missed, direct_missed=direct_missed)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base')
    parser.add_argument('sha')
    parser.add_argument('--failures', type=Path)
    args = parser.parse_args()
    plan = analyze(args.base, args.sha)
    result = {'plan': plan}
    if args.failures:
        result['comparison'] = compare(plan, args.failures.read_text().splitlines())
    print(json.dumps(result, sort_keys=True, indent=2))
