"""A platform method must survive the normal reviewed update and scoped readback."""
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from services.skills.authoring import SkillAuthoring
from services.skills.authoring_contracts import CreateSkill, SaveDraft, TransitionDraft
from services.skills.catalog import SkillCatalog
from services.skills.contracts import PackageCreate, revision_path
from services.skills.storage import SkillStorage
from tests.test_skill_personal_postgres import environment, postgres_socket  # noqa: F401
from tests.test_skill_platform_assignments import reader, resolve

CATALOG = Path(__file__).parents[2] / 'examples/skills/catalog'
PACKAGE = PackageCreate(skill_key='ecommerce-image-prompts', source='platform', scope_kind='platform')


def content(author, revision):
    # The checked-in package stays read-only. Import its resources exactly as for a saved revision.
    path = revision_path(PACKAGE, revision)
    raw = (CATALOG / path).read_bytes()
    saved = SimpleNamespace(revision=revision, nas_path=path, content_sha256=sha256(raw).hexdigest(),
                            body_sha256=sha256(raw.split(b'---\n', 2)[2]).hexdigest())
    source = SkillAuthoring(author.repository, author.settings.model_copy(
        update={'skill_storage_root': str(CATALOG)}))
    return source._revision_content_for_edit(PACKAGE, saved)


def test_reviewed_inline_method_updates_existing_assignment_and_restores_prior_version(environment):
    env = environment
    author = env.service(user=env.super_admin, owner_scope='platform')
    assignments = SkillCatalog(reader(env, org=env.org, actor=env.other, admin=True), env.config)
    actor = reader(env, org=env.org)
    catalog = SkillCatalog(actor, env.config)
    old, new = content(author, 'v3'), content(author, 'v4')
    detail = author.create(CreateSkill(skill_key=PACKAGE.skill_key, content=old))
    pid = detail['package_id']

    def transition(row, action):
        return author.transition(pid, TransitionDraft(expected_version=row['draft']['version'], action=action))

    def publish(row):
        for action in ('submit', 'approve', 'publish'):
            row = transition(row, action)
        assert row['draft']['status'] == 'published'
        assert row['draft']['approved_by'] == env.super_admin
        version = row['draft']['revision']
        with env.pool.connection(privileged=True) as conn:
            revision_id, approved = conn.execute(
                """SELECT r.id, r.content_sha256 = d.approved_sha256 FROM skill_revisions r
                   JOIN skill_drafts d USING(package_id, revision)
                   WHERE package_id=%s AND revision=%s""", (pid, version)).fetchone()
        assert approved
        return row, revision_id

    detail, prior = publish(author.detail(pid))
    prior_version = detail['draft']['revision']
    assert not resolve(env, actor)
    assignments.set_assignment(pid, prior, enabled=True, priority=9)
    assert catalog.read_assigned_skill(pid).body == old.body
    detail = transition(detail, 'start_draft')
    detail = author.save(pid, SaveDraft(content=new, expected_version=detail['draft']['version']))
    detail, current = publish(detail)
    assert catalog.read_assigned_skill(pid).body == old.body
    assignments.set_assignment(pid, current, enabled=True, priority=9)
    candidate, = resolve(env, actor)
    assert candidate.revision == detail['draft']['revision'] and candidate.catalog_metadata.model_selectable
    assert candidate.catalog_metadata == new.catalog_metadata
    assert not candidate.global_assignment and candidate.assignment_org_id == env.org
    assert not resolve(env, reader(env))
    active = catalog.read_assigned_skill(pid)
    assert active.body == new.body
    storage = SkillStorage(env.config.skill_storage_root, workspace_root=env.config.file_workspace_root)
    assets = {a.id: a.content for a in new.assets}
    assert assets and storage.read_assets(active, list(assets)) == assets
    assert actor.assigned_revision(pid, prior_version, restoring=True).id == prior
    assignments.set_assignment(pid, prior, enabled=True, priority=9)
    assert catalog.read_assigned_skill(pid).body == old.body
