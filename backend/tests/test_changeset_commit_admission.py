"""A state transition can produce an expired row without admitting a write."""
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from api.routes import change_sets as route
from services.changeset.repository import (
    ChangeSetConcurrencyError,
    ChangeSetRepository,
    ChangeSetRepositoryError,
)
from services.changeset.service import ChangeSetService
from services.skills.chat_creation import ChatSkillCandidate, content_digest
from tests.test_changeset_core import FakeAdapter, FakeRepository, _row


@pytest.mark.parametrize("outcome,status", [
    ("expired", "expired"), ("state_conflict", "expired"),
    ("transitioned", "expired"), ("unexpected", "committing"),
])
def test_both_database_contracts_reject_expired_or_invalid_transition(outcome, status):
    db = Mock()
    db.rpc.return_value.execute.return_value.data = dict(
        outcome=outcome, change_set=_row(status=status),
    )
    repo = ChangeSetRepository(db)
    with pytest.raises(ChangeSetRepositoryError):
        repo.transition(change_set_id="cs-1", org_id="org-1", actor_id="user-1",
                        actor_type="user", event_type="confirmed",
                        expected_status="awaiting_approval", next_status="committing")


@pytest.mark.parametrize("entry", ["confirm", "apply_requested"])
@pytest.mark.parametrize("replacement", [
    {"status": "expired"}, {"id": "other"}, {"org_id": "other"},
    {"resource_id": "different-task"}, {"proposed_snapshot": {"name": "改名"}},
    {"base_revision": "8"}, {"idempotency_key": "wrong-key"},
])
async def test_no_approval_or_business_write_for_changed_or_expired_row(entry, replacement):
    row = _row()
    if entry == "apply_requested":
        row.update(status="preflighting", policy_snapshot={
            "submission": {"version": "scheduled_task.submit.v1", "mode": "apply_if_allowed",
                           "actor_id": "user-1"},
            "requires_approval": False, "risk_level": "low",
        })
    repo = FakeRepository(row)
    repo.list_checks = Mock(return_value=[
        dict(check_type=stage, status="passed") for stage in ("authorization", "validation", "preflight")
    ])
    repo.transition = Mock(return_value={**row, "status": "committing", **replacement})
    adapter = FakeAdapter()
    service = ChangeSetService(repo)
    with pytest.raises(ChangeSetConcurrencyError):
        await getattr(service, entry)(change_set_id="cs-1", org_id="org-1",
                                      actor_id="user-1", adapter=adapter)
    repo.transition.assert_called_once()
    assert not repo.checks and adapter.calls == 0


@pytest.mark.parametrize("replacement", [
    {"status": "expired"}, {"id": "another"}, {"org_id": "another"}, {"revision": 8},
])
async def test_skill_candidate_transition_must_still_match_before_commit(monkeypatch, replacement):
    content = ChatSkillCandidate(
        name="方案", description="可复用的处理步骤。", body="按步骤执行。",
    ).draft_content()
    digest = content_digest(content)
    cs_id, org, actor = [str(uuid4()) for _ in range(3)]
    row = {
        "id": cs_id, "org_id": org, "resource_type": "skill_draft",
        "resource_id": str(uuid4()), "operation": "create", "base_revision": "0",
        "proposed_snapshot": {"content": content.model_dump(mode="json"), "content_sha256": digest},
        "status": "awaiting_approval", "revision": 5, "created_by": actor,
        "audit_subject": {"candidate_sha256": digest},
    }
    repo = Mock()
    repo.get.return_value = row
    repo.transition.return_value = {**row, "status": "committing", "revision": 6, **replacement}
    monkeypatch.setattr(route, "ChangeSetRepository", lambda _: repo)
    monkeypatch.setattr(route, "get_settings", lambda: SimpleNamespace(
        skill_catalog_enabled=True, skill_chat_creation_enabled=True,
    ))
    monkeypatch.setattr(route, "_org_admin", lambda *_: None)
    commit = Mock(side_effect=AssertionError("unexpected skill write"))
    monkeypatch.setattr(route, "commit_draft", commit)
    with pytest.raises(HTTPException) as error:
        await route.confirm_change_set(
            change_set_id=cs_id, user_id=actor,
            org_ctx=SimpleNamespace(org_id=org, org_role="admin"),
            scoped_db=object(), db=SimpleNamespace(pool=object()),
            confirmation=route.SkillDraftConfirmation(
                expected_change_set_revision=5, content_sha256=digest,
            ),
        )
    assert error.value.status_code == 409
    repo.transition.assert_called_once()
    repo.record_check.assert_not_called()
    commit.assert_not_called()


async def test_previously_admitted_write_can_finish_and_replay_after_deadline():
    repo = FakeRepository(_row(status="committing", expires_at="2023-01-01T00:00:00Z"))
    adapter = FakeAdapter()
    service = ChangeSetService(repo)
    for _ in range(2):
        result = await service.resume_committing(
            change_set_id="cs-1", org_id="org-1", actor_id="user-1", adapter=adapter,
        )
        assert result["status"] == "applied"
    assert adapter.calls == 1
