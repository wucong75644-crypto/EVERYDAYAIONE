"""Internal proof binding a signed V1 envelope to a single release operation."""

import base64
import hashlib
import json

from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException

from services.xl_update_protocol import compact, require


def read_packet(public_key, path, generation, action, version, sha):
    require(public_key is not None, 503)
    try:
        with path.open("rb") as stream:
            packet = json.loads(stream.read(70001))
        envelope = packet["envelope"]
        raw = base64.b64decode(envelope["payload"], validate=True)
        proof = [
            "XL-01/approval/v1",
            generation,
            action,
            version,
            sha,
            hashlib.sha256(raw).hexdigest(),
        ]
        public_key.verify(
            base64.b64decode(packet["receipt"], validate=True), compact(proof)
        )
        return envelope
    except (OSError, KeyError, InvalidSignature, ValueError, TypeError, RecursionError):
        raise HTTPException(409, "independent_approval_required") from None
