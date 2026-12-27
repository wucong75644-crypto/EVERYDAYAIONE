"""Publish the approved reference-prompt revision to its existing organization grant.

Only release.sh invokes apply while owning the production release lock. Uses the
application role, existing authoring approval API, immutable storage and scoped assignment.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from uuid import UUID

APP = Path('/var/www/everydayai')
KEY = 'reference-image-prompts'
PACKAGE_ID = UUID('725d179e-a6fe-4282-9e8a-83876c336ff4')
ORG_ID = UUID('eadc4c11-7e83-4279-a849-cfe0cbf6982b')
REVISION = 'v5'
CONTENT_HASH = '2154af793bce45d8ed4aa7390a0f96a832ea0004d70493ee64d6839b15a4b7bf'
BASE_REVISION = 'v0116e431d2fa4f43aac1607d37daa9f5'
BASE_BODY_HASH = 'b08f3c55e18fbe411f2c2980556aacdcd68b17bef65faf19f7b7d40e423699de'


def verify_lock(app, token):
    if (not re.fullmatch(r'[a-zA-Z0-9-]+', token)
            or Path(str(app) + '.release-lock/owner').read_text().strip() != token
            or (app / '.release-provenance').exists()):
        raise ValueError('SKILL_RELEASE_LOCK_REQUIRED')


def install(raw, root, alias, relative):
    if not alias.is_dir() or alias.is_symlink():
        raise ValueError('SKILL_OPERATOR_ALIAS_INVALID')
    target = alias / relative
    for directory in (target.parent.parent.parent, target.parent.parent, target.parent):
        directory.mkdir(mode=0o750, exist_ok=True)
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise ValueError('SKILL_OPERATOR_ALIAS_INVALID')
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o440)
    except FileExistsError:
        if target.is_symlink() or target.read_bytes() != raw:
            raise ValueError('SKILL_IMMUTABLE_REVISION_CONFLICT') from None
    else:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    if (root / relative).read_bytes() != raw:
        raise ValueError('SKILL_CANONICAL_READBACK_FAILED')


def publish(connection, settings, raw, token, *, app=APP, backup_root=Path('/root'), alias=None):
    from core.db_scope import DatabaseAccessKind, DatabaseScope, SET_DATABASE_SCOPE_SQL
    from services.skills.authoring import SkillAuthoring
    from services.skills.authoring_contracts import DraftContent, SaveDraft, TransitionDraft
    from services.skills.catalog import SkillCatalog
    from services.skills.contracts import PackageCreate, PublishRevision
    from services.skills.repository import SkillRepository
    from services.skills.resolver import SkillResolutionContext, SkillResolver
    from services.skills.storage import SkillStorage
    from psycopg.rows import dict_row

    verify_lock(app, token)
    if hashlib.sha256(raw).hexdigest() != CONTENT_HASH:
        raise ValueError('SKILL_SOURCE_HASH_MISMATCH')
    if not all((settings.skill_catalog_enabled, settings.skill_runtime_enabled,
                settings.chat_image_async_enabled)):
        raise ValueError('SKILL_REQUIRED_FEATURE_DISABLED')
    publication = PublishRevision(revision=REVISION, content_sha256=CONTENT_HASH,
                                  body_sha256=hashlib.sha256(raw.split(b'---\n', 2)[2]).hexdigest())
    validated = SkillStorage.validate_bytes(
        PackageCreate(skill_key=KEY, source='platform', scope_kind='platform'), publication, raw)
    if (validated.catalog_metadata.model_selectable or validated.catalog_metadata.allowed_tool_names
            or validated.resources.assets or validated.resources.template_variables):
        raise ValueError('SKILL_RELEASE_SOURCE_INVALID')
    connection.row_factory = dict_row
    request_id = 'reference-prompts-release:' + token
    scope = DatabaseScope(None, None, DatabaseAccessKind.RUNTIME_ADMIN, request_id)
    connection.execute(SET_DATABASE_SCOPE_SQL, scope.settings)
    role = connection.execute('SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user').fetchone()
    if role['rolsuper'] or role['rolbypassrls']:
        raise ValueError('SKILL_APPLICATION_ROLE_REQUIRED')

    class PinnedPool:
        @contextmanager
        def connection(self):
            yield connection

    repository = SkillRepository(PinnedPool(), scope, owner_scope='platform')
    package = repository.get_owned_package(PACKAGE_ID)
    if package.skill_key != KEY:
        raise ValueError('SKILL_RELEASE_TARGET_MISMATCH')
    with repository._cursor() as cursor:
        repository.lock_package_write(cursor, PACKAGE_ID)
    org_scope = DatabaseScope(None, str(ORG_ID), DatabaseAccessKind.RUNTIME_ADMIN, request_id)
    connection.execute(SET_DATABASE_SCOPE_SQL, org_scope.settings)
    previous = connection.execute('''SELECT a.*,r.revision,r.body_sha256,r.status FROM skill_assignments a
        JOIN skill_revisions r ON r.id=a.revision_id WHERE a.package_id=%s AND a.org_id=%s FOR UPDATE OF a''',
        (PACKAGE_ID, ORG_ID)).fetchone()
    if previous is None or previous['status'] != 'published':
        raise ValueError('SKILL_EXISTING_ASSIGNMENT_REQUIRED')
    if previous['body_sha256'] not in (BASE_BODY_HASH, publication.body_sha256):
        raise ValueError('SKILL_RELEASE_BASE_CHANGED')
    members = connection.execute('''SELECT m.user_id FROM org_members m JOIN users u ON u.id=m.user_id
        JOIN organizations o ON o.id=m.org_id WHERE m.org_id=%s AND m.status='active'
        AND u.status='active' AND o.status='active' ORDER BY m.user_id''', (ORG_ID,)).fetchall()
    if not members:
        raise ValueError('SKILL_ACTIVE_CONTEXT_REQUIRED')
    backup = backup_root / ('everydayai-reference-prompts-' + token)
    backup.mkdir(mode=0o700, exist_ok=True)
    before = backup / 'before.json'
    if not before.exists():
        before.write_text(json.dumps(dict(previous), default=str) + '\n')
        before.chmod(0o600)
    storage = SkillStorage(settings.skill_storage_root, workspace_root=settings.file_workspace_root)
    operator_alias = alias or Path(settings.file_workspace_root) / '.platform-skills'

    class ManagementStorage:
        # Only filesystem placement differs; authoring still validates and approves
        # the exact immutable bytes through the normal service and database guards.
        def __getattr__(self, name):
            return getattr(storage, name)

        def publish(self, package, publication, content, *, approved_sha256, assets=None, sources=None):
            if approved_sha256 != publication.content_sha256:
                raise ValueError('SKILL_APPROVAL_REQUIRED')
            if assets or sources:
                raise ValueError('SKILL_RELEASE_SOURCE_INVALID')
            checked = storage.validate_bytes(package, publication, content)
            install(content, storage.root, operator_alias, checked.nas_path)
            return storage.validate(package, publication)

    class ReleaseAuthoring(SkillAuthoring):
        def _storage(self):
            return ManagementStorage()

    connection.execute(SET_DATABASE_SCOPE_SQL, scope.settings)
    operators = connection.execute("SELECT id FROM users WHERE status='active' AND role='super_admin' ORDER BY id").fetchall()
    if len(operators) != 1:
        raise ValueError('SKILL_RELEASE_OPERATOR_AMBIGUOUS')
    operator_scope = DatabaseScope(str(operators[0]['id']), None, DatabaseAccessKind.RUNTIME_ADMIN, request_id)
    authoring = ReleaseAuthoring(SkillRepository(PinnedPool(), operator_scope, owner_scope='platform'), settings)
    detail = authoring.detail(PACKAGE_ID)
    draft = detail['draft']
    metadata = validated.catalog_metadata.model_dump(mode='json')
    metadata.update(task_stage={'version': 1, 'output_profile': 'reference-prompts-v1', 'restriction_scope': 'phase'},
        coordination={'version': 1, 'kind': 'workflow', 'claims': [
            {'scope': 'image.prompting', 'method': 'image.prompt', 'actions': ['plan']}]})
    content = DraftContent(description=validated.summary, body=validated.body, catalog_metadata=metadata)
    if previous['body_sha256'] == publication.body_sha256:
        if (not draft or draft['status'] != 'published' or draft['revision'] != previous['revision']
                or DraftContent.model_validate(draft['content']) != content):
            raise ValueError('SKILL_RELEASE_BASE_CHANGED')
    else:
        if previous['revision'] != BASE_REVISION:
            raise ValueError('SKILL_RELEASE_BASE_CHANGED')
        if draft and (hashlib.sha256(draft['content']['body'].encode()).hexdigest() != BASE_BODY_HASH
                      or draft['status'] not in ('draft', 'published')):
            raise ValueError('SKILL_RELEASE_DRAFT_CHANGED')
        (backup / 'draft-before.json').write_text(json.dumps(draft, default=str) + '\n')
        (backup / 'draft-before.json').chmod(0o600)
        if not draft or draft['status'] == 'published':
            detail = authoring.transition(PACKAGE_ID, TransitionDraft(action='start_draft',
                expected_version=draft['version'] if draft else 0))
        detail = authoring.save(PACKAGE_ID, SaveDraft(expected_version=detail['draft']['version'], content=content))
        for action in ('submit', 'approve', 'publish'):
            detail = authoring.transition(PACKAGE_ID, TransitionDraft(action=action,
                expected_version=detail['draft']['version']))
    actual_revision = detail['draft']['revision']
    connection.execute(SET_DATABASE_SCOPE_SQL, operator_scope.settings)
    existing = connection.execute('SELECT * FROM skill_revisions WHERE package_id=%s AND revision=%s',
                                  (PACKAGE_ID, actual_revision)).fetchone()
    if (not existing or existing['status'] != 'published' or existing.get('reviewed') is not True
            or existing['body_sha256'] != publication.body_sha256):
        raise ValueError('SKILL_PRODUCTION_HASH_MISMATCH')
    revision_id = existing['id']
    publication = PublishRevision(revision=actual_revision, content_sha256=existing['content_sha256'],
                                  body_sha256=existing['body_sha256'])
    org_repository = SkillRepository(PinnedPool(), org_scope)
    SkillCatalog(org_repository, settings).set_assignment(
        PACKAGE_ID, revision_id, enabled=True, priority=previous['priority'])
    flags = frozenset(name for name in type(settings).model_fields if getattr(settings, name) is True)
    for member in members:
        actor = str(member['user_id'])
        reader = SkillRepository(PinnedPool(), DatabaseScope(actor, str(ORG_ID), DatabaseAccessKind.PROJECTION))
        context = SkillResolutionContext(actor_user_id=actor, org_id=ORG_ID, conversation_scope='user',
            agent_domain='general', execution_mode='interactive', enabled_feature_flags=flags)
        matches = [c for c in SkillResolver().select(context, reader.catalog_candidates()) if c.skill_key == KEY]
        if len(matches) != 1 or matches[0].package_id != PACKAGE_ID or matches[0].revision != actual_revision:
            raise ValueError('SKILL_PRODUCTION_DISCOVERY_FAILED')
        if reader.assigned_revision(PACKAGE_ID, actual_revision).body_sha256 != publication.body_sha256:
            raise ValueError('SKILL_PRODUCTION_HASH_MISMATCH')
        reader.assigned_revision(PACKAGE_ID, BASE_REVISION, restoring=True)
    storage.validate(package, publication)
    result = {'skill_key': KEY, 'source_revision': REVISION, 'revision': actual_revision, 'enabled': True,
              'scope': 'existing_organization_only', 'verified_contexts': len(members),
              'source_sha256': CONTENT_HASH, 'content_sha256': publication.content_sha256, 'body_sha256': publication.body_sha256,
              'old_revision_retained': True}
    (backup / 'result.json').write_text(json.dumps(result) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--lock-token', required=True)
    args = parser.parse_args()
    verify_lock(APP, args.lock_token)
    os.chdir(APP / 'backend')
    sys.path.insert(0, str(APP / 'backend'))
    from core.config import get_settings
    from core.database import get_db
    raw = sys.stdin.buffer.read(1024 * 1024 + 1)
    db = get_db()
    try:
        with db.pool.connection() as connection, connection.transaction():
            result = publish(connection, get_settings(), raw, args.lock_token)
        print('REFERENCE_PROMPTS_SKILL_RESULT ' + json.dumps(result))
    finally:
        db.close()


if __name__ == '__main__':
    main()
