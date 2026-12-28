"""Request-local snapshot reuse after one full authenticated catalog comparison."""
from collections import OrderedDict
import hashlib
import json
import re
from threading import Lock

from .mcp_boundary import MCPError
from .mcp_client import PROTOCOL_VERSION
from .mcp_review import _digest, review_tools

# Keys incorporate review-v1's profile, tenant, user, installation, credential
# version and all definition digests. Neither raw tools nor secrets are cached.
_PROOFS = OrderedDict()
_LOCK = Lock()
_LIMIT = 256
_EXTENSION = "everydayai/tools-sha256-v1"


def _content_digest(tools):
    raw = json.dumps(sorted(tools, key=lambda row: row["name"]), sort_keys=True,
                     separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


class CatalogProof:
    def __init__(self, scope, snapshot):
        self.scope = scope
        self.snapshot = snapshot
        self.key = _digest(PROTOCOL_VERSION, scope["profile"].profile_version, scope["org_id"],
                           scope["user_id"], scope["instance_id"], scope["credential_version"],
                           snapshot["snapshot_digest"]) if snapshot else None
        self.reusable = False
        self.advertised = None

    def confirmed(self, capabilities):
        extension = capabilities.get("experimental")
        claim = extension.get(_EXTENSION) if isinstance(extension, dict) else None
        value = claim.get("sha256") if isinstance(claim, dict) else None
        if self.key is None or not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
            return False
        self.advertised = value
        with _LOCK:
            if _PROOFS.get(self.key) != value:
                _PROOFS.pop(self.key, None)
                return False
            _PROOFS.move_to_end(self.key)
            self.reusable = True
            return True

    def review(self, tools):
        if tools is None:
            # Only _negotiate with a confirmed initialization can omit discovery.
            if not self.reusable:
                raise MCPError("MCP_SCHEMA_NOT_REVIEWED")
            return self.snapshot
        try:
            reviewed = review_tools(tools, **self.scope)
        except (TypeError, ValueError, KeyError):
            raise MCPError("MCP_SCHEMA_NOT_REVIEWED") from None
        if self.advertised:
            if _content_digest(tools) != self.advertised:
                raise MCPError("MCP_SCHEMA_NOT_REVIEWED")
            if reviewed == self.snapshot:
                with _LOCK:
                    _PROOFS[self.key] = self.advertised
                    if len(_PROOFS) > _LIMIT:
                        _PROOFS.popitem(last=False)
        return reviewed
