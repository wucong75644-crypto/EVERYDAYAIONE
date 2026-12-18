"""Offline advisory only. Never load a supplied plan or write release evidence."""
import argparse
import ast
from collections import defaultdict, deque
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile

import check_scope as policy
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
            yield from ((item.name, '*') for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split('.')[:len(package.split('.'))-node.level+1] if node.level else []
            base = '.'.join(filter(None, [*parts, node.module]))
            for item in node.names:
                yield base, item.name
                yield base + '.' + item.name, '*'
        elif isinstance(node, ast.Call):
            func = getattr(node.func, 'id', getattr(node.func, 'attr', ''))
            if func in loaders:
                func = 'import_module'
            if func in ('patch', 'setattr', 'delattr', 'mocker') and node.args:
                target = node.args[0]
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    yield target.value, '*'
            if func in ('import_module', '__import__', 'exec', 'eval', 'load_module'):
                if (func in ('import_module', '__import__') and node.args
                        and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
                        and not node.args[0].value.startswith('.')):
                    yield node.args[0].value, '*'
                else:
                    if func in ('import_module', '__import__'):
                        dynamic.add(node)
                    reasons.add('dynamic-python-reference' if func in ('import_module', '__import__')
                                else 'runtime-evaluation')
        elif isinstance(node, ast.Assign) and any(getattr(t, 'id', '') == 'pytest_plugins' for t in node.targets):
            reasons.add('pytest-plugins')
            for item in ast.walk(node.value):
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    yield item.value, '*'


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
            return symbols or {'*'}


def trace(seeds, edges, reasons, first=None):
    paths = {name: [name] for name in sorted(seeds)}
    queue = deque(paths)
    while queue:
        name = queue.popleft()
        if name.endswith('/__init__.py'):
            reasons.add('package-initialization:' + name)
        if PurePosixPath(name).name == 'conftest.py':
            # Scope fallback is not a static reference from every test.
            reasons.add('pytest-conftest-subtree:' + name)
        for caller in sorted(first if first is not None and name in seeds else edges[name]):
            if caller not in paths:
                paths[caller] = paths[name] + [caller]
                queue.append(caller)
    return paths


def backend(root, sha, inputs, reasons, precaution=None):
    dynamic_seeds = {}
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
        for ref, symbol in imports(tree, package, risks, calls):
            ref = ref.removeprefix('backend.')
            if ref:
                reverse[ref].add((name, symbol))
        if name in inputs:
            reasons.update(risks)
        # Tests can export helpers loaded dynamically by other tests too.
        elif 'dynamic-python-reference' in risks:
            dynamic_seeds[name] = dynamic_exports(tree, calls)
    regular = {p for group in modules.values() for p in group}
    edges = defaultdict(set)
    selectors = defaultdict(lambda: defaultdict(set))
    # Resolve the longest local module prefix of a dotted attribute.
    # Implicit parent package initialization is a fallback, not an
    # explicit import of every module beneath that package.
    for ref, callers in reverse.items():
        original = ref
        while ref and ref not in modules:
            ref = ref.rpartition('.')[0]
        for name in modules.get(ref, ()):
            for caller, symbol in callers:
                edges[name].add(caller)
                if name in dynamic_seeds:
                    selectors[name][caller].add(original[len(ref)+1:].split('.')[0] if original != ref else symbol)
    paths = trace(inputs, edges, reasons)
    for seed, symbols in dynamic_seeds.items():
        callers = {caller for caller, used in selectors[seed].items()
                   if '*' in symbols or '*' in used or symbols.intersection(used)}
        possible = trace({seed}, edges, reasons, callers)
        tests = {p: chain for p, chain in possible.items() if eligible('backend', p)}
        if not tests:
            reasons.add('uncovered-dynamic-caller:' + seed)
        if precaution is not None:
            precaution[seed] = tests
    hits = {p: chain for p, chain in paths.items() if eligible('backend', p)}
    # Mark every seed with a path to a test even when shortest evidence
    # chooses another seed. Avoid conflating unrelated covered changes.
    parents = defaultdict(set)
    for dep in paths:
        for caller in edges[dep]:
            parents[caller].add(dep)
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


def analyze(base, sha, root=policy.ROOT):
    ci, changes, tracked = policy.make_plan(sha, base, mode='shadow', root=root, include_diff=True)
    sides = ('frontend', 'backend')
    assets = set()
    inputs = {s: set() for s in sides}
    reasons = {s: set() for s in sides}
    for change in changes:
        for path in change['paths']:
            if policy.documentation(path):
                continue
            side, _, name = path.partition('/')
            if side not in sides or (not path.startswith('backend/tests/') and re.search(
                    r'auth|permission|identity|protocol|contract|schema|security|tenant|(?:^|/)(api|types|shared|models|migrations)/',
                    path, re.I)):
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
                  policy=policy.policy_digest(('scripts/ci/impact.py', 'scripts/ci/release_tests.py')),
                  changes=changes, advisory={})
    for side, discover in zip(sides, (frontend, backend)):
        precaution = {}
        options = {'precaution': precaution} if side == 'backend' else {'assets': assets}
        needed = inputs[side] or (side == 'frontend' and assets)
        hits = discover(root, sha, inputs[side], reasons[side], **options) if needed else {}
        extra = {p for tests in precaution.values() for p in tests} - hits.keys()
        if inputs[side] and not hits:
            reasons[side].add('no-associated-tests')
        scope = side if reasons[side] else 'targeted-' + side if hits else 'none'
        report['advisory'][side] = dict(scope=scope, files=sorted(hits), evidence=hits,
                                        precaution=precaution, additional_files=sorted(extra),
                                        suggested_files=sorted(hits.keys() | extra),
                                        direct=sorted(p for p, chain in hits.items() if len(chain) <= 2 or 'BACKEND_MAP' in chain),
                                        reasons=sorted(reasons[side]))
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
