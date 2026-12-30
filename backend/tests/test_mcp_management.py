"""Managed installations use scope-bound RPCs without publishing runtime tools."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.deps import get_current_user_id, get_scoped_db
from api.routes.org import router
from services.tools import mcp_management as management, mcp_profiles as profiles

ORG, USER, INSTANCE, REQUEST = [str(uuid4()) for _ in range(4)]
BASE = f"/org/{ORG}/mcp-connectors"
PROFILE = profiles.ManagedProfile("alpha", "甲", "https://alpha.invalid/mcp", "v1")
TOKEN = "synthetic-private"


@pytest.fixture
def api(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user_id] = lambda: USER
    db = SimpleNamespace(org_id=ORG)
    app.dependency_overrides[get_scoped_db] = lambda: db
    row = dict(instance_id=INSTANCE, profile_id="alpha", profile_version=PROFILE.profile_version,
               revision=3, credential_version=1, credential_configured=True, credential_mine=True,
               enabled=False, health="untested", removed=False, snapshot_digest=None, tools=[],
               approved=[], envelope=TOKEN)
    result = dict(instance_id=INSTANCE, revision=4, replayed=False, pending=False, action="rotate")
    responses = dict(api_mcp_installations={"instances": [row]}, api_mcp_change=result, api_mcp_receipt={})
    calls = []

    def scoped(client, *, org_id, actor_user_id):
        if not (client.org_id == org_id == ORG and actor_user_id == USER):
            raise ValueError

        def rpc(name, params):
            calls.append((name, params))
            assert params["p_org_id"] == ORG
            value = responses[name]
            if isinstance(value, Exception):
                raise value
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=value))

        return SimpleNamespace(rpc=rpc)

    monkeypatch.setattr(management, "scoped_mcp_database", scoped)
    monkeypatch.setattr(profiles, "managed_profiles", lambda: {"alpha": PROFILE})
    seal = Mock(return_value={"wrapped_dek": "private-envelope"})
    monkeypatch.setattr(profiles, "seal_credential", seal)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, row=row, responses=responses, calls=calls, seal=seal)


def command(action="rotate", **extra):
    return dict(action=action, request_id=REQUEST, instance_id=INSTANCE, expected_revision=3, **extra)


def test_management_projection_and_scope(api):
    res = api.client.get(BASE + "/installations")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    assert TOKEN not in res.text and PROFILE.endpoint not in res.text
    assert res.json()["data"]["profiles"] == [PROFILE.public()]
    assert api.client.get(BASE.replace(ORG, str(uuid4())) + "/installations").status_code == 403
    assert len(api.calls) == 1


def test_rotate_encrypted_and_retry_before_randomized_seal(api):
    data = command(credential=TOKEN)
    res = api.client.post(BASE + "/changes", json=data)
    assert res.status_code == 200
    params = api.calls[-1][1]
    assert api.seal.call_args.kwargs == dict(instance_id=INSTANCE, credential_version=2, profile=PROFILE,
                                            user_id=USER, org_id=ORG)
    assert params["p_data"]["envelope"] == api.seal.return_value
    assert TOKEN not in repr(api.calls) and "private-envelope" not in res.text
    fingerprint = params["p_data"]["fingerprint"]
    api.responses["api_mcp_receipt"] = dict(api.responses["api_mcp_change"], replayed=True,
                                           fingerprint=fingerprint, expected_revision=3)
    api.row["revision"] = 4
    replay = api.client.post(BASE + "/changes", json=data)
    assert replay.json()["data"]["replayed"]
    assert fingerprint not in replay.text + api.client.get(BASE + "/receipts/" + REQUEST).text
    assert api.client.post(BASE + "/changes", json=command(credential="changed")).status_code == 409
    api.seal.assert_called_once()
    assert sum(name == "api_mcp_change" for name, _ in api.calls) == 1


@pytest.mark.parametrize("body", [
    command(credential=TOKEN, endpoint="https://untrusted.invalid"),
    command(credential=TOKEN, actor=USER), command(credential=TOKEN + " "),
    dict(command(credential=TOKEN), expected_revision=True), command("disable", credential=TOKEN),
])
def test_invalid_input_hidden(api, body):
    res = api.client.post(BASE + "/changes", json=body)
    assert res.status_code == 422 and TOKEN not in res.text and not api.calls


def test_malformed_or_duplicate_json_not_logged_or_echoed(api):
    for body in ('{"credential":"synthetic-private",', '{"credential":"synthetic-private","credential":"x"}'):
        res = api.client.post(BASE + "/changes", content=body, headers={"content-type": "application/json"})
        assert res.status_code == 422 and TOKEN not in res.text and not api.calls


@pytest.mark.parametrize(("sqlstate", "status"), [("42501", 403), ("40001", 409), ("XX000", 503)])
def test_recheck_authority_before_seal_and_safe_errors(api, sqlstate, status):
    error = RuntimeError(TOKEN)
    error.sqlstate = sqlstate
    api.responses["api_mcp_installations"] = error
    res = api.client.post(BASE + "/changes", json=command(credential=TOKEN))
    assert res.status_code == status and TOKEN not in res.text
    api.seal.assert_not_called()


def test_install_and_version_drift_preserve_revocation(api):
    data = dict(action="install", profile_id="alpha", request_id=REQUEST,
                expected_revision=0, profile_version=PROFILE.profile_version)
    api.responses["api_mcp_change"]["action"] = "install"
    assert api.client.post(BASE + "/changes", json=data).status_code == 200
    assert api.calls[-1][1]["p_instance_id"] is None
    api.row["profile_version"] = "0" * 64
    assert api.client.post(BASE + "/changes", json=command("enable")).status_code == 409
    assert api.client.post(BASE + "/changes", json=command(credential=TOKEN)).status_code == 409
    api.seal.assert_not_called()
    for action in ("disable", "revoke", "uninstall"):
        api.responses["api_mcp_change"]["action"] = action
        assert api.client.post(BASE + "/changes", json=command(action)).status_code == 200
        assert api.calls[-1][1]["p_data"] == {}


@pytest.fixture
def inspecting(api, monkeypatch):
    begin = dict(api.responses["api_mcp_change"], pending=True, action="probe")
    api.responses.update(api_mcp_change=begin, api_mcp_probe_material={
        "credential_version": 1, "envelope": {"synthetic": True},
    }, api_mcp_finish=dict(begin, pending=False, revision=5))
    monkeypatch.setattr(profiles, "open_credential", lambda *a, **kw: TOKEN)
    return api


@pytest.mark.parametrize(("failure", "expected"), [
    (None, None), (management.MCPError("MCP_INCOMPATIBLE"), "incompatible"),
    (management.MCPError("MCP_REMOTE_ERROR"), "failed"), (TimeoutError(), "timeout"),
])
def test_probe_is_reserved_scoped_and_never_repeated(monkeypatch, inspecting, failure, expected):
    api = inspecting
    seen = []

    async def remote(**kwargs):
        assert kwargs["token"] == TOKEN and kwargs["profile"] == PROFILE and not kwargs["discover"]
        await kwargs["authorize"]()
        seen.append("request")
        if failure:
            raise failure
        return []

    monkeypatch.setattr("services.tools.mcp_remote.inspect_remote", remote)
    result = api.client.post(BASE + "/changes", json=command("probe"))
    assert result.status_code == 200 and result.json()["data"].get("error") == expected
    assert api.calls[-1][1]["p_data"] == {"health": "error" if expected else "connected"}
    assert [name for name, _ in api.calls][:3] == [
        "api_mcp_installations", "api_mcp_change", "api_mcp_probe_material",
    ]
    assert api.calls[2][1]["p_revision"] == 4
    api.responses["api_mcp_change"]["replayed"] = True
    assert api.client.post(BASE + "/changes", json=command("probe")).json()["data"]["replayed"]
    assert seen == ["request"] and api.calls[-1][0] == "api_mcp_change"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["disconnect", "timeout", "revoked"])
async def test_cancel_while_waiting_for_remote(monkeypatch, inspecting, reason):
    api = inspecting
    disconnected = asyncio.Event()
    cancelled = asyncio.Event()

    async def remote(**kwargs):
        await kwargs["authorize"]()
        if reason == "disconnect":
            disconnected.set()
        elif reason == "revoked":
            api.responses["api_mcp_probe_material"] = RuntimeError("revoked")
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    monkeypatch.setattr("services.tools.mcp_remote.inspect_remote", remote)
    if reason == "timeout":
        monkeypatch.setattr(management, "_INSPECTION_SECONDS", 0.1)
    manager = management.Management(SimpleNamespace(org_id=ORG), ORG, USER)
    res = await asyncio.wait_for(manager.inspect(
        management.validate_change(command("probe")), disconnected.wait,
    ), timeout=2)
    assert cancelled.is_set() and res["error"] == ("timeout" if reason == "timeout" else "failed")
    assert api.calls[-1][1]["p_data"] == {"health": "error"}


def test_approve_rejects_duplicate_and_requires_original_manifest(api):
    digest = "a" * 64
    approve = command("approve", snapshot_digest="b" * 64, digests=[digest])
    api.responses["api_mcp_change"]["action"] = "approve"
    assert api.client.post(BASE + "/changes", json=approve).status_code == 200
    assert api.calls[-1][1]["p_data"] == dict(snapshot_digest="b" * 64, digests=[digest],
                                            profile_version=PROFILE.profile_version)
    assert api.client.post(BASE + "/changes", json=dict(approve, digests=[digest, digest])).status_code == 422


@pytest.mark.parametrize("echo", [True, False])
def test_discovery_only_stores_reviewed_nonsecret_results(monkeypatch, inspecting, echo):
    api = inspecting
    for name in ("api_mcp_change", "api_mcp_finish"):
        api.responses[name]["action"] = "discover"

    async def remote(**kwargs):
        assert kwargs["discover"]
        await kwargs["authorize"]()
        return [dict(name="lookup", description=TOKEN if echo else "sample",
                     inputSchema=dict(type="object", properties={}, additionalProperties=False))]

    monkeypatch.setattr("services.tools.mcp_remote.inspect_remote", remote)
    result = api.client.post(BASE + "/changes", json=command("discover"))
    assert result.status_code == 200 and TOKEN not in result.text
    data = api.calls[-1][1]["p_data"]
    if echo:
        assert result.json()["data"]["error"] == "review_failed"
        assert data == {"health": "error"}
        return
    assert data["health"] == "connected" and data["tools"][0]["remote_name"] == "lookup"
    api.row.update(data, approved=[data["tools"][0]["digest"]])
    assert api.client.get(BASE + "/installations").json()["data"]["instances"][0]["tools"] == data["tools"]
    api.row["credential_mine"] = False
    other = api.client.get(BASE + "/installations").json()["data"]["instances"][0]
    assert other["tools"] == other["approved"] == [] and other["snapshot_digest"] is None


@pytest.mark.asyncio
async def test_http_disconnect_cancels_inspection_before_response(monkeypatch, inspecting):
    import json
    from fastapi import Request, Response
    from api.routes.org_mcp import change

    api = inspecting
    wire = asyncio.Queue()
    wire.put_nowait({"type": "http.request", "body": json.dumps(command("probe")).encode()})
    request = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, wire.get)
    cancelled = asyncio.Event()

    async def remote(**kwargs):
        await kwargs["authorize"]()
        wire.put_nowait({"type": "http.disconnect"})
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    monkeypatch.setattr("services.tools.mcp_remote.inspect_remote", remote)
    await asyncio.wait_for(change(ORG, USER, SimpleNamespace(org_id=ORG), request, Response()), 2)
    assert cancelled.is_set() and api.calls[-1][1]["p_data"] == {"health": "error"}
