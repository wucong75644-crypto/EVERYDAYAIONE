"""Operator-only destination registry and instance-bound MCP credential envelopes."""
from dataclasses import asdict, dataclass, field
import hashlib
import hmac
from ipaddress import ip_address, ip_network
import json
import re
from urllib.parse import urlsplit
from uuid import UUID

from core.config import get_settings
from services.configuration.envelope import LocalKEKProvider, SecretEnvelope
from services.configuration.material_service import SecretMaterialService
from services.tools.mcp_allowlist import CONNECTOR_ID


def _encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True, slots=True)
class ManagedProfile:
    profile_id: str
    label: str
    endpoint: str = field(repr=False)
    version: str

    @property
    def profile_version(self) -> str:
        return hashlib.sha256(_encode([self.profile_id, self.endpoint, self.version])).hexdigest()

    def public(self):
        return dict(profile_id=self.profile_id, label=self.label, profile_version=self.profile_version)


# Exclude translation/tunnelling ranges as well as non-global and multicast addresses.
_TRANSITION = tuple(map(ip_network, ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")))


def public_address(ip: str) -> bool:
    if not isinstance(ip, str) or "%" in ip:
        return False
    try:
        addr = ip_address(ip)
    except ValueError:
        return False
    return (addr.is_global and not addr.is_multicast and not addr.is_reserved
            and not getattr(addr, "ipv4_mapped", None) and not getattr(addr, "is_site_local", False)
            and not any(addr in network for network in _TRANSITION))


def _valid_endpoint(url: str) -> bool:
    # DNS names only. Actual DNS answers must also be checked at connect time.
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~/-]*)?", url):
        return False
    parsed = urlsplit(url)
    host = parsed.hostname
    if (not host or len(host) > 253 or parsed.port == 0 or len(url) > 2048
            or any(segment in (".", "..") for segment in parsed.path.split("/"))):
        return False
    labels = host.split(".")
    return (len(labels) >= 2 and re.fullmatch("[a-z]{2,63}", labels[-1]) is not None
            and not host.endswith((".local", ".localhost", ".internal", ".lan", ".home.arpa", ".onion"))
            and all(re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels))


def _fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def managed_profiles() -> dict[str, ManagedProfile]:
    settings = get_settings()
    if not settings.mcp_management_enabled:
        return {}
    try:
        entries = json.loads(settings.mcp_management_profiles_json.get_secret_value(), object_pairs_hook=_fields)
        if not isinstance(entries, list):
            raise ValueError
        result = {}
        for entry in entries:
            profile = ManagedProfile(**entry)
            key = profile.profile_id
            if (not re.fullmatch("[a-z][a-z0-9_-]{0,62}", key) or key == CONNECTOR_ID or key in result
                    or not re.fullmatch(r"[\w ()（）-]{1,80}", profile.label) or not profile.label.strip()
                    or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", profile.version)
                    or not _valid_endpoint(profile.endpoint)):
                raise ValueError
            result[key] = profile
        return result
    except (AttributeError, TypeError, ValueError, RecursionError):
        raise ValueError("MCP_PROFILE_INVALID") from None


def _token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,4096}", value):
        raise ValueError("MCP_CREDENTIAL_INVALID")
    return value


def _identifier(value):
    try:
        identity = UUID(str(value))
        if not identity.int:
            raise ValueError
        return str(identity)
    except ValueError:
        raise ValueError("MCP_SCOPE_INVALID") from None


def credential_fingerprint(token, *, org_id, user_id, instance_id, request_id):
    # Domain-separated, request-specific equality check before randomized encryption.
    key = hmac.digest(get_settings().jwt_secret_key.encode(), b"mcp-rotate:v1", "sha256")
    scope = [_identifier(v) for v in (org_id, user_id, instance_id, request_id)]
    return hmac.digest(key, _encode([scope, _token(token)]), "sha256").hex()


def _binding(org_id, user_id, instance_id, profile, credential_version):
    if type(credential_version) is not int or credential_version < 1:
        raise ValueError("MCP_CREDENTIAL_VERSION_INVALID")
    binding = dict(org_id=_identifier(org_id), user_id=_identifier(user_id), instance_id=_identifier(instance_id),
                   profile_id=profile.profile_id, endpoint=profile.endpoint, profile_version=profile.profile_version,
                   credential_version=credential_version)
    target = binding["org_id"] + binding["instance_id"] + binding["profile_version"]
    aad = dict(scope_kind="user", scope_id=binding["user_id"],
               secret_name="mcp." + hashlib.sha256(target.encode()).hexdigest())
    return binding, aad


def seal_credential(token, *, org_id, user_id, instance_id, profile, credential_version):
    try:
        binding, aad = _binding(org_id, user_id, instance_id, profile, credential_version)
        payload = dict(binding=binding, token=_token(token))
        service = SecretMaterialService(LocalKEKProvider.from_environment())
        return asdict(service.encrypt_payload(**aad, payload_version=credential_version, payload=payload))
    except Exception:
        raise ValueError("MCP_CREDENTIAL_UNAVAILABLE") from None


def open_credential(envelope, *, org_id, user_id, instance_id, profile, credential_version):
    try:
        binding, aad = _binding(org_id, user_id, instance_id, profile, credential_version)
        record = SecretEnvelope(**envelope)
        if type(record.payload_version) is not int or record.payload_version != credential_version:
            raise ValueError
        service = SecretMaterialService(LocalKEKProvider.from_environment())
        payload = service.decrypt_payload(record, **aad)
        if set(payload) != {"binding", "token"} or _encode(payload["binding"]) != _encode(binding):
            raise ValueError
        return _token(payload["token"])
    except Exception:
        raise ValueError("MCP_CREDENTIAL_UNAVAILABLE") from None
