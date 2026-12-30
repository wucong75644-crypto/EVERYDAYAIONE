"""Managed MCP profile and material boundaries. No network or persistent keys."""
import base64
from dataclasses import replace
import json
import os
from uuid import uuid4

from pydantic import SecretStr
import pytest

from core.config import Settings
from services.tools import mcp_profiles as profiles


ENTRY = dict(profile_id="alpha", endpoint="https://alpha.example.org/v1/mcp", label="服务甲", version="1")
TOKEN = "test-synthetic-credential"


@pytest.fixture
def settings(monkeypatch):
    config = Settings(_env_file=None)
    monkeypatch.setattr(profiles, "get_settings", lambda: config)
    return config


def test_profiles_independent_default_off_and_no_endpoint_in_public_settings(settings):
    beta = dict(ENTRY, profile_id="beta", endpoint="https://beta.example.org:8443/mcp", label="服务乙")
    settings.mcp_management_profiles_json = SecretStr(json.dumps([ENTRY, beta]))
    assert not settings.mcp_management_enabled and profiles.managed_profiles() == {}
    settings.mcp_management_enabled = True
    entries = profiles.managed_profiles()
    assert set(entries) == {"alpha", "beta"} and not settings.mcp_connectors_enabled
    for entry in entries.values():
        assert set(entry.public()) == {"profile_id", "profile_version", "label"}
        assert len(entry.profile_version) == 64
        assert entry.endpoint not in repr(entry) + repr(settings) + settings.model_dump_json() + repr(entry.public())


@pytest.mark.parametrize("url", [
    "http://localhost:8000/mcp", "https://127.0.0.1/mcp", "https://[::1]/mcp", "https://10.0.0.3/",
    "https://user:password@example.org", "https://internal.local/mcp", "https://host.internal",
    "https://alpha.example.org\\@localhost", "https://alpha.example.org:99999", "https://example.org/x/../admin",
    "https://example.org/a?access_token=secret", "https://example.org/#token", "https://a.example.org/\r\n",
])
def test_reject_private_or_ambiguous_destination_without_echo(settings, url):
    settings.mcp_management_enabled = True
    settings.mcp_management_profiles_json = SecretStr(json.dumps([dict(ENTRY, endpoint=url)]))
    with pytest.raises(ValueError, match="^MCP_PROFILE_INVALID$"):
        profiles.managed_profiles()


@pytest.mark.parametrize("entry", [ENTRY, dict(ENTRY, profile_id="test-readonly"),
                                  dict(ENTRY, profile_id="third", token="secret"),
                                  dict(ENTRY, profile_id="third", label="https://private.example")])
def test_reject_shadow_or_unknown_fields(settings, entry):
    settings.mcp_management_enabled = True
    settings.mcp_management_profiles_json = SecretStr(json.dumps([ENTRY, entry]))
    with pytest.raises(ValueError, match="^MCP_PROFILE_INVALID$"):
        profiles.managed_profiles()


def test_connection_address_filter():
    assert profiles.public_address("1.1.1.1")
    for address in ("localhost", "127.0.0.1", "169.254.169.254", "100.64.0.1", "192.168.0.1",
                    "::", "::1", "fc00::1", "fe80::1%en0", "::ffff:127.0.0.1", "224.0.0.1", "2002:abcd::1"):
        assert not profiles.public_address(address)


@pytest.fixture
def scope(monkeypatch):
    monkeypatch.setenv("CONFIG_KEK_CURRENT_VERSION", "ephemeral")
    monkeypatch.setenv("CONFIG_KEK_KEYRING_JSON", json.dumps({"ephemeral": base64.b64encode(os.urandom(32)).decode()}))
    return dict(org_id=str(uuid4()), user_id=str(uuid4()), instance_id=str(uuid4()),
                profile=profiles.ManagedProfile(**ENTRY), credential_version=1)


def test_instance_scope_and_version_bound_to_aad(scope):
    envelope = profiles.seal_credential(TOKEN, **scope)
    assert profiles.open_credential(envelope, **scope) == TOKEN
    assert TOKEN not in repr(envelope) and ENTRY["endpoint"] not in repr(envelope)
    assert profiles.seal_credential(TOKEN, **scope) != envelope
    for changed in [dict(org_id=str(uuid4())), dict(instance_id=str(uuid4())), dict(user_id=str(uuid4())),
                    dict(profile=replace(scope["profile"], endpoint="https://beta.example.org/mcp")),
                    dict(profile=replace(scope["profile"], version="2")),
                    dict(profile=replace(scope["profile"], profile_id="beta")),
                    dict(credential_version=2)]:
        with pytest.raises(ValueError, match="^MCP_CREDENTIAL_UNAVAILABLE$"):
            profiles.open_credential(envelope, **{**scope, **changed})
    for invalid in [dict(payload_version=True), dict(payload_version=2), dict(payload_ciphertext="broken")]:
        with pytest.raises(ValueError, match="^MCP_CREDENTIAL_UNAVAILABLE$"):
            profiles.open_credential({**envelope, **invalid}, **scope)


def test_open_checks_payload_even_after_successful_decryption(scope, monkeypatch):
    envelope = profiles.seal_credential(TOKEN, **scope)
    original = profiles.SecretMaterialService.decrypt_payload

    def mismatched(*args, **kwargs):
        payload = original(*args, **kwargs)
        payload["binding"]["user_id"] = str(uuid4())
        return payload

    monkeypatch.setattr(profiles.SecretMaterialService, "decrypt_payload", mismatched)
    with pytest.raises(ValueError, match="^MCP_CREDENTIAL_UNAVAILABLE$"):
        profiles.open_credential(envelope, **scope)


def test_rotation_replay_fingerprint_unique_to_request_and_actor(scope):
    binding = {key: scope[key] for key in ("org_id", "user_id", "instance_id")}
    binding["request_id"] = str(uuid4())
    fingerprint = profiles.credential_fingerprint(TOKEN, **binding)
    assert fingerprint == profiles.credential_fingerprint(TOKEN, **binding)
    assert fingerprint != profiles.credential_fingerprint("different", **binding)
    for key in binding:
        assert fingerprint != profiles.credential_fingerprint(TOKEN, **{**binding, key: str(uuid4())})
    with pytest.raises(ValueError, match="^MCP_CREDENTIAL_INVALID$"):
        profiles.credential_fingerprint(TOKEN + "\r\n", **binding)
