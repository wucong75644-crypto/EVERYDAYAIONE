"""Review repository documentation against two immutable Git trees, without checkout."""
from collections import Counter, defaultdict
import json
from pathlib import PurePosixPath
import posixpath
import re
import subprocess
from typing import NamedTuple
from urllib.parse import quote, unquote

import check_scope as policy


ARCHITECTURE = 'docs/document/TECH_平台架构与职责边界.md'
INDEX = 'docs/README.md'
COLLABORATION = 'docs/development/COLLABORATION.md'
# These are the required direct routes. All other guide membership comes from the index.
ENTRY_LINKS = {
    'AGENTS.md': {COLLABORATION, ARCHITECTURE},
    COLLABORATION: {ARCHITECTURE, INDEX},
    INDEX: {ARCHITECTURE, COLLABORATION},
    'docs/document/TECH_ARCHITECTURE.md': {ARCHITECTURE},
    **{f'.agents/skills/{name}/SKILL.md': {COLLABORATION}
       for name in ('implementation', 'testing-bugfix', 'review')},
}
ENTRIES = set(ENTRY_LINKS).union(*ENTRY_LINKS.values())
# Scope of possible prose, separate from the CI light tier and from live guide membership.
PROSE = ('AGENTS.md', '.cursorrules', '使用指南.md', 'README.md', 'backend/README.md')
DIRECTORIES = ('docs/', '.agents/skills/', 'deploy/', 'frontend/', 'scripts/')
CODE = re.compile(r'(`+)(.+?)\1')
DESTINATION = r'(<[^>]+>|(?:[^\s()]|\([^()\s]*\))+)'
DEFINITION = re.compile(r'^\s{0,3}\[(?!\^)([^]]+)\]:\s*' + DESTINATION)
LINK = re.compile(r'(!?)\[([^]]*)\](?:\(\s*' + DESTINATION +
                  r'''(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)|\[([^]]*)\])?''')
ROOT_PATH = re.compile(r'(?:backend|frontend|scripts|deploy|docs|\.agents)/')
LITERAL = re.compile(r'[\w./@-]+\.(?:py|sh|tsx?|jsx?|mjs|md|sql|json|yml|yaml|txt|example)')


class Reference(NamedTuple):
    line: int
    target: str
    anchor: str | None
    historical: bool
    fragment_only: bool = False
    navigable: bool = False


def document(path):
    # Frontend and scripts may also contain Markdown fixtures. Limit prose to guides.
    if path.startswith(('frontend/', 'scripts/')):
        return path.endswith('/README.md') or (path.count('/') == 1 and path.endswith('.md'))
    return path in PROSE or (path.endswith('.md') and path.startswith(DIRECTORIES))


def read(root, tree, names):
    """Read explicit document blobs in one process. Git never follows working tree symlinks."""
    paths = sorted(p for p in names if document(p) and policy.safe_path(p) and not policy.sensitive(p))
    if not paths:
        return {}
    raw = subprocess.check_output(['git', 'cat-file', '--batch'], cwd=root,
                                  input=''.join(f'{tree}:{p}\n' for p in paths).encode())
    result, offset = {}, 0
    for path in paths:
        end = raw.index(b'\n', offset)
        header = raw[offset:end]
        offset = end + 1
        if header.endswith(b' missing'):
            continue
        _, kind, size = header.split()
        if kind == b'blob':
            result[path] = raw[offset:offset + int(size)].decode('utf8', 'replace')
        offset += int(size) + 1
    return result


def referrers(root, tree, targets):
    """Only a removal or a changed heading needs a reverse lookup beyond the guides."""
    if not targets:
        return set()
    words = {posixpath.basename(p) for p in targets}
    words.update(quote(name) for name in tuple(words))
    globs = [folder + '*.md' for folder in DIRECTORIES]
    result = subprocess.run(['git', 'grep', '-ilzF', '-f', '-', tree, '--', *globs, *PROSE],
                            input='\n'.join(sorted(words)).encode(), cwd=root, capture_output=True)
    if result.returncode not in (0, 1):
        raise RuntimeError('Document reverse lookup failed')
    return {entry.partition(':')[2] for entry in result.stdout.decode().split('\0') if entry}


def lines(text):
    """Track explicit section boundaries outside Markdown examples and HTML comments."""
    fence = ''
    comment = historical = False
    for n, line in enumerate(text.splitlines(), 1):
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ''
            continue
        if not comment:
            if match := re.match(r'\s*(`{3,}|~{3,})', line):
                fence = match[1]
                continue
            if line.startswith(('    ', '\t')):
                continue
            if line.strip() in ('<!-- docs:history -->', '<!-- docs:current -->'):
                historical = 'history' in line
                continue
        if comment or '<!--' in line:
            visible = []
            while line:
                if comment:
                    _, end, line = line.partition('-->')
                    comment = not end
                else:
                    # A comment delimiter in a code span is literal.
                    start = CODE.sub(lambda m: ' ' * len(m[0]), line).find('<!--')
                    if start < 0:
                        visible.append(line)
                        break
                    visible.append(line[:start])
                    line, comment = line[start + 4:], True
            line = ''.join(visible)
        yield n, line, historical


def headings(text):
    anchors = set()
    previous = ''
    for _, line, _ in lines(text):
        anchors.update(re.findall(r'<(?:a|h[1-6])\s+(?:id|name)=["\']([^"\']+)', line))
        if match := re.match(r'^\s*#{1,6}\s+(.+)', line):
            name = re.sub(r'\s+#+\s*$', '', match[1].strip())
        elif previous and re.fullmatch(r'(?:=+|-+)\s*', line):
            name = previous
        else:
            previous = line.strip()
            continue
        previous = ''
        name = re.sub(r'\[([^]]+)\]\([^)]+\)', r'\1', name)
        slug = re.sub(r'[^\w -]', '', name.lower()).replace(' ', '-')
        value, count = slug, 0
        while value in anchors:
            count += 1
            value = f'{slug}-{count}'
        anchors.add(value)
    return anchors


def destination(path, n, url, historical, navigable):
    url = url.removeprefix('<').removesuffix('>')
    if re.match(r'^(?:[a-zA-Z][\w+.-]*:|/)', url) or any(c in url for c in '$<>{}*'):
        return None
    name, _, anchor = url.partition('#')
    name = unquote(name.partition('?')[0])
    target = posixpath.join(posixpath.dirname(path), name) if name else path
    return Reference(n, posixpath.normpath(target), unquote(anchor), historical, not name, navigable)


def label(value):
    return ' '.join(value.split()).casefold()


def references(path, text):
    directory = posixpath.dirname(path)
    definitions, uses, refs = {}, {}, []
    for n, line, historical in lines(text):
        if '[' not in line and '`' not in line:
            continue
        # Mask code before parsing links. Text inside a label is never a second target.
        spans = list(CODE.finditer(line))
        masked = CODE.sub(lambda m: ' ' * len(m[0]), line) if spans else line
        if definition := DEFINITION.match(masked):
            name = label(definition[1])
            definitions.setdefault(name, len(refs))
            refs.append(destination(path, n, definition[2], historical, False))
            continue
        links = list(LINK.finditer(masked))
        for span in spans:
            item = span[2]
            if any(link.start() <= span.start() < link.end() for link in links):
                continue
            if not LITERAL.fullmatch(item):
                continue
            if ROOT_PATH.match(item.removeprefix('./')):
                target = item
            elif item.startswith(('./', '../')):
                target = posixpath.join(directory, item)
            else:
                continue
            refs.append(Reference(n, posixpath.normpath(target), None, historical))
        for link in links:
            prefix = masked[:link.start()]
            if (len(prefix) - len(prefix.rstrip('\\'))) % 2:
                continue
            image, title, url, tag = link.groups()
            if url:
                refs.append(destination(path, n, url, historical, not image))
            elif not image:
                name = label(tag or title)
                uses[name] = uses.get(name, True) and historical
    # A definition is a path to validate, but only an actual text link makes it
    # navigable. Its reader may be in a different section or precede the definition.
    for name in definitions.keys() & uses.keys():
        i = definitions[name]
        if refs[i]:
            refs[i] = refs[i]._replace(navigable=True, historical=uses[name])
    return [ref for ref in refs if ref]


def catalog(index):
    """Explicit current pages take precedence over an enclosing archive directory."""
    guides = ENTRIES | {'README.md'}
    archives = set()
    for ref in index:
        if not ref.navigable:
            continue
        if ref.historical:
            archives.add(ref.target)
        elif document(ref.target):
            guides.add(ref.target)
    return guides, archives


def archived(path, guides, archives):
    return path not in guides and any(path == a or path.startswith(a + '/') for a in archives)


def missing_routes(refs):
    missing = set()
    for page, destinations in ENTRY_LINKS.items():
        direct = {ref.target for ref in refs.get(page, ()) if ref.navigable and not ref.historical}
        missing.update((page, dest) for dest in destinations if dest not in direct or dest not in refs)
    return missing


def route_errors(refs, prior, touched):
    if not touched & ENTRIES:
        return []
    baseline = {p: refs[p] for p in (ENTRIES & refs.keys()) - touched}
    baseline.update({p: prior[p] for p in ENTRIES & prior.keys()})
    existing = missing_routes(baseline)
    errors = []
    for page, dest in sorted(missing_routes(refs)):
        endpoints = {page, dest}
        introduced = endpoints <= refs.keys() and not endpoints <= baseline.keys()
        if (page, dest) in existing and not introduced:
            continue
        if dest not in refs and any(r.target == dest and r.navigable and not r.historical
                                    for r in refs.get(page, ())):
            continue  # The normal missing-path check points to the dangling link.
        line = next((r.line for r in baseline.get(page, ()) if r.target == dest and r.navigable), 1)
        errors.append(dict(document=page, line=line, version='base' if page in baseline else 'candidate',
                           target=dest, reason='missing-entry'))
    return errors


def review_locations(current, old, changed, edited):
    """Keep the original evidence if a change also drops the mapping itself."""
    affected = defaultdict(set)
    for path in changed:
        if not document(path) and not policy.sensitive(path):
            source = PurePosixPath(path)
            for parent in (source, *source.parents):
                affected[str(parent)].add(path)
    candidates = {}
    for version, guides in [('candidate', current), ('base', old)]:
        for path, refs in guides.items():
            for ref in refs:
                if ref.historical or ref.target in {'.', 'backend/services'}:
                    continue
                for source in affected.get(ref.target, ()):
                    key = path, source
                    if key in candidates:
                        previous = candidates[key]
                        if version != previous['version'] or len(ref.target) <= len(previous['reference']):
                            continue
                    candidates[key] = dict(document=path, line=ref.line, source=source, version=version,
                                           reference=ref.target, updated=path in edited)
    return [candidates[k] for k in sorted(candidates)]


def analyze(root, base, sha, changes, tracked):
    """Only new breakage is an error. A changed document still needs semantic review."""
    if not changes:
        return {'errors': [], 'review': []}
    updated = {c['paths'][-1] for c in changes if c['status'][0] != 'D'}
    removed = {c['paths'][0] for c in changes if c['status'][0] in 'DR'}
    renamed = {c['paths'][0]: c['paths'][1] for c in changes if c['status'][0] == 'R'}
    original = {new: old for old, new in renamed.items()}
    edited = {p for p in updated if document(p)}
    touched = edited | removed

    old = read(root, base, {original.get(p, p) for p in edited} | (removed & ENTRIES))
    current = read(root, sha, edited | (ENTRIES & tracked))
    index = references(INDEX, current.get(INDEX, ''))
    guides, archives = catalog(index)
    prior_guides, old_archives = guides, archives
    if INDEX in old:
        prior_guides, old_archives = catalog(references(INDEX, old[INDEX]))
        # Removing an index entry alone does not turn its evidence into guidance.
        archives.update(old_archives)
    # The index alone can promote an untouched archive into the current reading path.
    promoted = (guides - prior_guides) & tracked
    promoted.update(new for new, old_path in original.items() if new in edited
                    and archived(old_path, prior_guides, old_archives)
                    and not archived(new, guides, archives))
    inspected = edited | promoted
    code_changed = any(not document(p) for p in updated | removed)
    needed = guides & tracked if code_changed else promoted
    current.update(read(root, sha, needed - current.keys()))
    if code_changed:
        dropped = (prior_guides - guides) | (removed & prior_guides)
        old.update(read(root, base, dropped - old.keys()))
    refs = {p: references(p, text) if p != INDEX else index for p, text in current.items()}
    prior = {p: references(p, text) for p, text in old.items()}
    review = review_locations({p: refs[p] for p in guides & refs.keys()},
                              {p: prior[p] for p in prior_guides & prior.keys()}, updated | removed, edited)
    if not touched:
        return {'errors': [], 'review': review}

    errors = route_errors(refs, prior, touched)
    directories = {'.'}
    for path in tracked:
        parent = posixpath.dirname(path)
        while parent and parent not in directories:
            directories.add(parent)
            parent = posixpath.dirname(parent)
    missing = removed | {str(parent) for p in removed for parent in PurePosixPath(p).parents
                         if str(parent) not in directories}
    before = {p: headings(old[original.get(p, p)]) for p in edited if original.get(p, p) in old}
    anchors = {p: headings(current[p]) for p in edited & current.keys()}
    lost = {p for p in before if before[p] - anchors.get(p, set())}
    if missing or lost:
        other = referrers(root, sha, missing | lost) - refs.keys()
        refs.update({p: references(p, s) for p, s in read(root, sha, other).items()})
    anchored = {ref.target for path in inspected for ref in refs.get(path, ())
                if ref.anchor and ref.target in tracked}
    anchors.update({p: headings(s) for p, s in read(root, sha, anchored - anchors.keys()).items()})

    for path, links in sorted(refs.items()):
        if path not in inspected and not missing and not lost:
            continue
        # Resolve relative links in each version's directory. Only #fragment follows
        # the page implicitly. An explicit link to its former name can still break.
        previous = prior.get(original.get(path, path), ())
        all_keys = Counter()
        live_keys = Counter()
        for ref in previous:
            key = path if ref.fragment_only else ref.target, ref.anchor
            all_keys[key] += 1
            if not ref.historical or path == INDEX:
                live_keys[key] += 1
        archive = archived(path, guides, archives)
        for ref in links:
            target, anchor = ref.target, ref.anchor
            key = target, anchor
            # Index links remain maintained navigation even when their destinations
            # are archives. Prior historical mentions cannot vouch for live guidance.
            historical = archive or (ref.historical and path != INDEX)
            counts = all_keys if historical else live_keys
            new = (path in edited and not counts[key]) or (path in promoted and not historical)
            if all_keys[key]:
                all_keys[key] -= 1
            if not historical and live_keys[key]:
                live_keys[key] -= 1
            if not new and target not in missing and target not in lost:
                continue
            if target not in tracked and target not in directories:
                reason = 'missing-path'
            elif anchor and target in anchors and anchor not in anchors[target] and (
                    new or anchor in before.get(target, ())):
                reason = 'missing-anchor'
            else:
                continue
            issue = dict(document=path, line=ref.line, target=target, anchor=anchor or '', reason=reason)
            if target in renamed:
                issue['moved_to'] = renamed[target]
            if historical and not new:
                review.append(dict(issue, historical=True))
            elif historical and anchor is None and target not in removed:
                review.append(dict(issue, reason='unverified-path'))
            else:
                errors.append(issue)
    return {'errors': errors, 'review': review}


def show(report, *, enforce=True, emit=print):
    for group in ('review', 'errors'):
        for finding in report[group]:
            emit(f'RELEASE_PLAN docs={group} ' + json.dumps(finding, ensure_ascii=False))
    if enforce and report['errors']:
        raise RuntimeError('Broken local documentation references in candidate')
