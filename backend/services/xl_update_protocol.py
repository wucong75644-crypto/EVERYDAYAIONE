"""Shared client V1 constants, version ordering and integrity checks."""

import hashlib
import json
import os
import re

from fastapi import HTTPException

DAY = 86400000
LIMIT = 2**31


def require(ok, status=409):
    if not ok:
        raise HTTPException(status, "release_rejected")


def version_code(value):
    parts = value.split(".")
    require(
        len(parts) == 3
        and all(
            re.fullmatch(r"0|[1-9][0-9]{0,4}", p) and int(p) <= 65535 for p in parts
        ),
        400,
    )
    return tuple(map(int, parts))


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def verified_file(path, row):
    require(path.is_file() and not path.is_symlink(), 503)
    stream = path.open("rb")
    try:
        require(
            os.fstat(stream.fileno()).st_size == row["bytes"]
            and hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"],
            503,
        )
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise
