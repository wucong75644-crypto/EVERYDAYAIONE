"""Release-lock adapter for reviewed platform packages with text resources."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
import sys
from uuid import UUID

APP = Path('/var/www/everydayai')
LIMIT = 8 * 1024 * 1024


def require(condition, reason):
    if not condition:
        raise ValueError('SKILL_' + reason)


def pack(source, digest):
    root = Path(__file__).resolve().parents[1] / 'examples/skills/catalog/platform'
    expected = root / source.parent.name / source.name
    require(source.absolute() == expected and source.resolve(strict=True) == expected, 'INVALID_SOURCE')
    def read(path):
        require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1, 'INVALID_SOURCE')
        return path.read_bytes()
    raw = read(source / 'SKILL.md')
    require(sha256(raw).hexdigest() == digest, 'SOURCE_HASH_MISMATCH')
    assets = source / 'assets'
    require(not assets.is_symlink(), 'INVALID_SOURCE')
    header = raw.decode().split('---\n', 2)[1]
    for field, expected in (('skill_key', source.parent.name), ('revision', source.name)):
        require(re.findall(r'^' + field + r':[ \t]*([^\n]+)$', header, re.M) == [expected], 'SOURCE_IDENTITY')
    names = re.findall(r'^ +path: assets/([a-z0-9_.-]+)$', header, re.M)
    files = {p.name: read(p).decode() for p in assets.iterdir()} if assets.exists() else {}
    require(sorted(names) == sorted(files), 'RESOURCE_MISMATCH')
    return dict(key=source.parent.name, revision=source.name, document=raw.decode(), assets=files)


def unpack(data, digest):
    from services.skills.assets import AssetDraft, verify_asset
    from services.skills.authoring_contracts import DraftContent, reviewed_document
    from services.skills.contracts import PackageCreate, PublishRevision
    from services.skills.storage import SkillStorage
    raw = data['document'].encode()
    require(sha256(raw).hexdigest() == digest, 'SOURCE_HASH_MISMATCH')
    package = PackageCreate(skill_key=data['key'], source='platform', scope_kind='platform')
    revision = PublishRevision(revision=data['revision'], content_sha256=digest,
                               body_sha256=sha256(raw.split(b'---\n', 2)[2]).hexdigest())
    skill = SkillStorage.validate_bytes(package, revision, raw)
    skill.catalog_metadata.require_writable_scope()
    require(set(data['assets']) == {Path(a.path).name for a in skill.resources.assets}, 'RESOURCE_MISMATCH')
    assets = []
    for entry in skill.resources.assets:
        require(entry.source is None, 'BINARY_SOURCE_UNSUPPORTED')
        value = verify_asset(entry, data['assets'][Path(entry.path).name].encode())
        assets.append(AssetDraft(**entry.model_dump(exclude={'path', 'bytes', 'sha256', 'source'}), content=value))
    draft = DraftContent(description=skill.summary, body=skill.body, catalog_metadata=skill.catalog_metadata,
                         assets=tuple(assets), template_variables=skill.resources.template_variables)
    reviewed_document(package, revision.revision, draft)
    return draft


def release(conn, settings, data, digest, token, mode, *, app=APP, backups=Path('/root'), alias=None, inherit_from=None, batch=None):
    from psycopg.rows import dict_row
    from core.db_scope import DatabaseAccessKind, DatabaseScope, SET_DATABASE_SCOPE_SQL
    from services.skills.authoring import SkillAuthoring
    from services.skills.authoring_contracts import DraftContent, SaveDraft, TransitionDraft
    from services.skills.catalog import SkillCatalog
    from services.skills.contracts import SkillRevision
    from services.skills.repository import SkillRepository
    from services.skills.storage import SkillStorage
    from services.skills.resolver import SkillResolutionContext, SkillResolver

    def guard():
        require(re.fullmatch('[A-Za-z0-9-]+', token) and
                Path(str(app) + '.release-lock/owner').read_text().strip() == token, 'RELEASE_LOCK_REQUIRED')
        if mode == 'apply' or (batch and mode == 'verify'):
            require(not (app / '.release-provenance').exists(), 'PROVENANCE_PRESENT')

    guard()
    require(mode in ('preflight', 'apply', 'verify', 'restore') and not conn.autocommit, 'TRANSACTION_REQUIRED')
    require(settings.skill_catalog_enabled and settings.skill_runtime_enabled, 'REQUIRED_FEATURE_DISABLED')
    draft = unpack(data, digest)
    storage = SkillStorage(settings.skill_storage_root, workspace_root=settings.file_workspace_root)
    alias = alias or Path(settings.file_workspace_root) / '.platform-skills'
    require(alias.is_dir() and not alias.is_symlink() and not os.statvfs(alias).f_flag & os.ST_RDONLY, 'OPERATOR_ALIAS_INVALID')
    conn.row_factory = dict_row
    req = 'platform-release:' + token

    class Pool:
        @contextmanager
        def connection(self):
            yield conn

    def scope(actor=None, org=None):
        return DatabaseScope(str(actor) if actor else None, str(org) if org else None,
                             DatabaseAccessKind.RUNTIME_ADMIN, req)

    conn.execute(SET_DATABASE_SCOPE_SQL, scope().settings)
    require(conn.execute('SELECT 1 FROM pg_roles WHERE rolname=current_user AND NOT rolsuper AND NOT rolbypassrls'
                         ).fetchone(), 'APPLICATION_ROLE_REQUIRED')
    operators = conn.execute("SELECT id FROM users WHERE status='active' AND role='super_admin'").fetchall()
    require(len(operators) == 1, 'OPERATOR_AMBIGUOUS')
    operator = operators[0]['id']
    repo = SkillRepository(Pool(), scope(operator), owner_scope='platform')
    found = conn.execute("SELECT id FROM skill_packages WHERE skill_key=%s AND scope_kind='platform'",
                         (data['key'],)).fetchall()
    require(len(found) == 1, 'EXISTING_PACKAGE_REQUIRED')
    pid = found[0]['id']
    with repo._cursor() as cur:
        repo.lock_package_write(cur, pid)
    package = repo.get_owned_package(pid)

    class ManagementStorage:
        def __getattr__(self, name):
            return getattr(storage, name)

        def publish(self, package, publication, raw, *, approved_sha256, assets, sources):
            guard()
            require(approved_sha256 == publication.content_sha256 and not sources, 'APPROVAL_REQUIRED')
            checked = storage.validate_bytes(package, publication, raw)
            require(checked.body == draft.body and checked.catalog_metadata == draft.catalog_metadata and
                    checked.resources.assets == tuple(a.manifest() for a in draft.assets), 'APPROVAL_MISMATCH')
            install = runpy.run_path(str(app / 'deploy/publish-reference-prompts-skill.py'))['install']
            install(raw, storage.root, alias, checked.nas_path)
            for item in checked.resources.assets:
                install(assets[item.id], storage.root, alias, Path(checked.nas_path).parent / item.path)
            return storage.validate(package, publication)

    class Author(SkillAuthoring):
        def _storage(self):
            return ManagementStorage()

    author = Author(repo, settings)
    detail = author.detail(pid)
    original = detail['draft']
    require(original and original['status'] == 'published', 'PUBLISHED_DRAFT_REQUIRED')

    def revision(name):
        with repo._cursor() as cur:
            cur.execute("""SELECT * FROM skill_revisions WHERE package_id=%s AND revision=%s
                           AND status='published' AND reviewed""", (pid, name))
            row = cur.fetchone()
        require(row, 'REVIEWED_VERSION_REQUIRED')
        saved = SkillRevision.model_validate(row)
        content = author._revision_content_for_edit(package, saved)
        directory = alias / Path(saved.nas_path).parent
        require(directory.resolve(strict=True) == directory and os.access(directory.parent, os.W_OK),
                'OPERATOR_ALIAS_INVALID')
        require(content.catalog_metadata == saved.catalog_metadata and
                sha256((alias / saved.nas_path).read_bytes()).hexdigest() == saved.content_sha256,
                'OPERATOR_ALIAS_MISMATCH')
        return saved, content

    current, existing = revision(original['revision'])
    require(existing == DraftContent.model_validate(original['content']), 'DRAFT_MISMATCH')

    def assignments(package_id=pid, *, inspect_all=False):
        result = []
        conn.execute(SET_DATABASE_SCOPE_SQL, scope(operator).settings)
        orgs = [None] + [r['id'] for r in conn.execute('SELECT id FROM organizations ORDER BY id').fetchall()]
        for org in orgs:
            conn.execute(SET_DATABASE_SCOPE_SQL, scope(operator, org).settings)
            conn.execute("SELECT set_config('app.skill_action','platform_assign',true)")
            row = conn.execute("""SELECT revision_id,priority,enabled FROM skill_assignments WHERE package_id=%s
                AND org_id IS NOT DISTINCT FROM %s::uuid FOR UPDATE""", (package_id, org)).fetchone()
            if row and inspect_all:
                require(row['enabled'] and org is None, 'SCOPE_EXCEPTION')
            if row and row['enabled']:
                result.append(dict(org=str(org) if org else None, priority=row['priority'], id=str(row['revision_id'])))
        return result

    inherited = None
    if inherit_from:
        require(inherit_from != package.skill_key, 'INHERIT_SELF')
        with repo._cursor() as cur:
            cur.execute("SELECT id FROM skill_packages WHERE skill_key=%s AND scope_kind='platform'", (inherit_from,))
            source = cur.fetchone()
            require(source, 'SCOPE_SOURCE_MISSING')
            source_id = source['id']
            repo.lock_package_write(cur, source_id)
        source_package = repo.get_owned_package(source_id)
        source_rows = assignments(source_id, inspect_all=True)
        require(len(source_rows) == 1, 'SOURCE_GLOBAL_REQUIRED')
        with repo._cursor() as cur:
            cur.execute("SELECT * FROM skill_revisions WHERE id=%s AND package_id=%s AND reviewed "
                        "AND status='published' FOR SHARE", (source_rows[0]['id'], source_id))
            row = cur.fetchone()
        require(row, 'SOURCE_REVIEW_REQUIRED')
        saved_source = SkillRevision.model_validate(row)
        author._revision_content_for_edit(source_package, saved_source)
        inherited = dict(key=inherit_from, package=str(source_id), grant=source_rows[0],
                         digest=saved_source.content_sha256)
        grants = assignments(inspect_all=True)
        if mode in ('preflight', 'apply'):
            require(not grants, 'TARGET_ALREADY_ASSIGNED')
            grants = [dict(source_rows[0], id=str(current.id))]
        else:
            require(grants == [dict(source_rows[0], id=str(current.id))], 'RESTORE_TARGET_CHANGED')
    else:
        grants = assignments()
        require(grants, 'EXISTING_ASSIGNMENT_REQUIRED')
    require(all(g['id'] == str(current.id) for g in grants), 'MIXED_REVISION_ASSIGNMENTS')
    backup = backups / ('everydayai-platform-skill-' + token)
    before = backup / (f'{pid}.json' if batch else 'before.json')
    state = dict(inherited=inherited, package=str(pid), digest=digest, grants=grants, revision=current.revision,
                 hash=current.content_sha256, version=original['version'])
    if batch:
        state['batch'] = batch
    if mode == 'preflight':
        backup.mkdir(mode=0o700, exist_ok=True)
        if not before.exists():
            with before.open('x') as out:
                json.dump(state, out)
                out.flush()
                os.fsync(out.fileno())
        require(json.loads(before.read_text()) == state, 'BASE_CHANGED')
        guard()
        return dict(stage=mode, assignments=len(grants))

    previous = json.loads(before.read_text())
    require(previous.get('batch') == batch, 'BATCH_CHANGED')
    require(previous.get('inherited') == inherited and previous['package'] == str(pid) and previous['digest'] == digest, 'RELEASE_MISMATCH')
    old, _ = revision(previous['revision'])
    require(old.content_sha256 == previous['hash'] and
            previous['grants'] == [dict(g, id=str(old.id)) for g in grants], 'SCOPE_CHANGED')

    receipt = backup / 'inherited.json'

    def grant_receipt():
        conn.execute(SET_DATABASE_SCOPE_SQL, scope(operator).settings)
        row = conn.execute('''SELECT revision_id, priority, updated_at FROM skill_assignments
                              WHERE package_id=%s AND org_id IS NULL AND enabled''', (pid,)).fetchone()
        require(row, 'GRANT_RECEIPT_REQUIRED')
        return dict(package=str(pid), revision=str(row['revision_id']), priority=row['priority'],
                    changed=row['updated_at'].timestamp(), digest=digest)

    if mode == 'verify':
        require(existing == draft, 'VERIFY_TARGET_CHANGED')
        if inherited:
            require(json.loads(receipt.read_text()) == grant_receipt(), 'VERIFY_TARGET_CHANGED')
        target = current
    elif mode == 'restore':
        require(existing == draft, 'RESTORE_TARGET_CHANGED')
        if inherited:
            guard()
            require(json.loads(receipt.read_text()) == grant_receipt(), 'RESTORE_TARGET_CHANGED')
            SkillCatalog(repo, settings).set_platform_assignment(
                pid, current.id, enabled=False, priority=grants[0]['priority'])
            require(not assignments() and assignments(source_id, inspect_all=True) == source_rows,
                    'REVOCATION_READBACK_FAILED')
            guard()
            return dict(stage=mode, assignments=0, revoked=True)
        target = old
    else:
        if inherited:
            require(previous == state, 'BASE_CHANGED')
        if existing != draft:
            require(previous == state, 'BASE_CHANGED')
            for action in ('start_draft', 'save', 'submit', 'approve', 'publish'):
                guard()
                version = detail['draft']['version']
                if action == 'save':
                    detail = author.save(pid, SaveDraft(expected_version=version, content=draft))
                else:
                    detail = author.transition(pid, TransitionDraft(expected_version=version, action=action))
        target, installed = revision(detail['draft']['revision'])
        require(installed == draft, 'CANONICAL_READBACK_FAILED')

    flags = frozenset(n for n in type(settings).model_fields if getattr(settings, n) is True)
    for grant in grants:
        org = grant['org']
        guard()
        admin = SkillRepository(Pool(), scope(operator, org), owner_scope='platform' if not org else None)
        catalog = SkillCatalog(admin, settings)
        if mode != 'verify' and (inherited or target.id != current.id):
            setter = catalog.set_assignment if org else catalog.set_platform_assignment
            setter(pid, target.id, enabled=True, priority=grant['priority'])
        conn.execute(SET_DATABASE_SCOPE_SQL, scope(operator, org).settings)
        members = conn.execute("""SELECT m.user_id FROM org_members m JOIN users u ON u.id=m.user_id
            WHERE m.org_id=%s AND m.status='active' AND u.status='active'""", (org,)).fetchall() if org else [
                {'user_id': operator}]
        require(members, 'ACTIVE_CONTEXT_REQUIRED')
        for member in members:
            actor = str(member['user_id'])
            reader = SkillRepository(Pool(), DatabaseScope(actor, org, DatabaseAccessKind.PROJECTION))
            context = SkillResolutionContext(actor_user_id=actor, org_id=org, conversation_scope='user',
                agent_domain='general', execution_mode='interactive', enabled_feature_flags=flags)
            matches = [c for c in SkillResolver().select(context, reader.catalog_candidates())
                       if c.skill_key == package.skill_key]
            require(len(matches) == 1 and matches[0].package_id == pid and matches[0].revision == target.revision
                    and matches[0].assignment_org_id == (UUID(org) if org else None)
                    and matches[0].global_assignment == (org is None), 'PRODUCTION_DISCOVERY_FAILED')
            require(reader.assigned_revision(pid, old.revision, restoring=True).id == old.id, 'RESTORE_UNAVAILABLE')
    require(assignments() == [dict(g, id=str(target.id)) for g in grants], 'ASSIGNMENT_READBACK_FAILED')
    if inherited and mode == 'apply':
        require(assignments(source_id, inspect_all=True) == source_rows, 'SOURCE_CHANGED')
        with receipt.open('x') as out:
            json.dump(grant_receipt(), out)
            out.flush()
            os.fsync(out.fileno())
    guard()
    return dict(stage=mode, revision=target.revision, assignments=len(grants), hash=target.content_sha256)


def release_packages(conn, settings, data, digests, token, mode, *, inherit_from=None, **paths):
    # The caller owns one transaction across every package, including final catalog discovery.
    if not isinstance(data, list):
        require(len(digests) == 1, 'DIGEST_COUNT')
        return release(conn, settings, data, digests[0], token, mode, inherit_from=inherit_from, **paths)
    require(not inherit_from and len(data) == len(digests) > 1, 'INVALID_BATCH')
    require(len({item['key'] for item in data}) == len(data), 'DUPLICATE_KEY')
    pairs = sorted(zip(data, digests), key=lambda pair: pair[0]['key'])
    batch = [[item['key'], item['revision'], digest] for item, digest in pairs]

    def run(phase):
        return {item['key']: release(conn, settings, item, digest, token, phase, batch=batch, **paths)
                for item, digest in pairs}

    results = run(mode)
    if mode == 'apply':
        # A later assignment can change the visibility of an earlier package.
        verified = run('verify')
        require(all(verified[key] == dict(result, stage='verify') for key, result in results.items()),
                'BATCH_READBACK_FAILED')
    return dict(stage=mode, packages=results)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('pack', 'preflight', 'apply', 'restore'))
    parser.add_argument('--sha256', required=True, action='append')
    parser.add_argument('--source', type=Path, action='append')
    parser.add_argument('--lock-token')
    parser.add_argument('--inherit-from')
    args = parser.parse_args()
    if args.mode == 'pack':
        require(args.source and len(args.source) == len(args.sha256), 'DIGEST_COUNT')
        payloads = [pack(path, digest) for path, digest in zip(args.source, args.sha256)]
        output = json.dumps(payloads[0] if len(payloads) == 1 else payloads, ensure_ascii=False)
        require(len(output.encode()) + 1 <= LIMIT, 'PAYLOAD_TOO_LARGE')
        print(output)
        return
    payload = sys.stdin.buffer.read(LIMIT + 1)
    require(len(payload) <= LIMIT, 'PAYLOAD_TOO_LARGE')
    data = json.loads(payload)
    os.chdir(APP / 'backend')
    sys.path.insert(0, str(APP / 'backend'))
    from core.config import get_settings
    from core.database import get_db
    db = get_db()
    try:
        def execute(mode):
            with db.pool.connection() as conn, conn.transaction():
                return release_packages(conn, get_settings(), data, args.sha256, args.lock_token, mode,
                                        inherit_from=args.inherit_from)

        result = execute(args.mode)
        if args.mode == 'apply' and args.inherit_from:
            try:
                execute('verify')
            except ValueError as error:
                if str(error) not in ('SKILL_PRODUCTION_DISCOVERY_FAILED', 'SKILL_RESTORE_UNAVAILABLE'):
                    raise
                execute('restore')
                raise ValueError('SKILL_DISCOVERY_FAILED_GRANT_REVOKED') from None
        print('PLATFORM_SKILL_RESULT ' + json.dumps(result))
    finally:
        db.close()


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        code = str(exc) if re.fullmatch('SKILL_[A-Z_]+', str(exc)) else type(exc).__name__
        sys.exit('PLATFORM_SKILL_FAILED ' + code)
