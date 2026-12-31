"""Public source links for search and crawler output, never for executing requests."""

from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import unquote_plus, urlsplit


class SourceLink(NamedTuple):
    url: str = ""
    withheld: bool = False


_CREDENTIAL_KEYS = {
    "auth", "authorization", "bearer", "cookie", "session", "sessionid", "sid",
    "password", "passwd", "pwd", "secret", "clientsecret", "apikey", "accesskey",
    "accesskeyid", "awsaccesskeyid", "ossaccesskeyid", "credential", "xamzcredential",
    "xgoogcredential", "xosscredential", "sig", "authkey", "keypairid",
    "sessionkey", "secretkey", "jwt",
}


def _has_credentials(component: str) -> bool:
    # Inspect names only. Re-encoding or dropping a field may change the target.
    for field in re.split(r"[&;?]", component):
        name, sep, _ = field.partition("=")
        if sep:
            key = re.sub(r"[-_.\s]", "", unquote_plus(name)).casefold()
            if key in _CREDENTIAL_KEYS or key.endswith(("token", "signature", "apikey", "accesskeysecret", "secretaccesskey")):
                return True
    return False


def source_link(value: object, *, max_chars: int | None = None) -> SourceLink:
    """Keep ordinary HTTP(S) links intact. Never fabricate an unsigned URL."""
    if not isinstance(value, str) or not value:
        return SourceLink()
    if max_chars is not None and len(value) > max_chars:
        return SourceLink(withheld=True)
    url = value.strip(" ")
    if any(not char.isprintable() for char in url) or "\\" in url:
        return SourceLink(withheld=True)
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"}:
            return SourceLink()
        if not parsed.hostname or " " in parsed.netloc or parsed.username is not None:
            return SourceLink(withheld=True)
        if parsed.port == 0 or _has_credentials(parsed.query) or _has_credentials(parsed.fragment):
            return SourceLink(withheld=True)
    except ValueError:
        return SourceLink(withheld=True)
    return SourceLink(url)
