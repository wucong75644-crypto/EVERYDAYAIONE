"""Single-original operations. The host owns the grant, lease and disclosure checks."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from services.agent.agent_result import AgentResult
from services.file_executor import _BLOCKED_NAMES, _MAX_READ_SIZE
from services.file_resources import FileTargetError

ORIGINAL_MAX_BYTES = _MAX_READ_SIZE
ORIGINAL_SUFFIXES = frozenset({".csv", ".tsv"})


@contextmanager
def _open_original(path: Path):
    # Path.resolve followed by open would allow a directory swap in between.
    with ExitStack() as stack:
        directory = None
        for part in path.parts[:-1]:
            directory = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory,
            )
            stack.callback(os.close, directory)
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory,
        )
        stack.callback(os.close, fd)
        yield fd


def _identity(fd, version):
    """Use the signed file_version tuple, additionally pinning the opened device."""
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not 0 < info.st_size <= ORIGINAL_MAX_BYTES
            or (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != version):
        raise ValueError
    return info.st_dev


def read_original(
    workspace_root: str | Path, relative_path: str, version: tuple[int, ...],
    *, expected_digest: str | None = None,
) -> bytes:
    """Caller supplies an authorized workspace and a decoded, signed relative locator."""
    try:
        root = Path(workspace_root)
        relative = Path(relative_path)
        if (not root.is_absolute() or ".." in root.parts or relative.is_absolute()
                or relative.as_posix() != relative_path or "\\" in relative_path
                or relative.suffix.lower() not in ORIGINAL_SUFFIXES
                or any(part.startswith(".") or part.lower() in _BLOCKED_NAMES
                       or part.lower() in {"staging", "knowledge-private"}
                       for part in relative.parts)):
            raise ValueError
        path = root / relative
        with _open_original(path) as fd:
            device = _identity(fd, version)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(version[1] + 1)
            _identity(fd, version)
            # Check the current directory binding, never read bytes from the second fd.
            with _open_original(path) as current:
                if _identity(current, version) != device or len(data) != version[1]:
                    raise ValueError
        if b"\0" in data or (expected_digest is not None and hashlib.sha256(data).hexdigest() != expected_digest):
            raise ValueError
        return data
    except (OSError, TypeError, ValueError):
        raise FileTargetError("RESOURCE_CHANGED", "原件不可用或版本已变化。") from None


def _preview(data: bytes, suffix: str) -> dict:
    from services.agent.data_query_cache import _CSV_FALLBACK_ENCODINGS

    if suffix not in ORIGINAL_SUFFIXES or not 0 < len(data) <= ORIGINAL_MAX_BYTES or b"\0" in data:
        raise ValueError
    # Same CSV fallback ordering. Consume BOM and reject arbitrary binary (latin-1).
    for encoding in _CSV_FALLBACK_ENCODINGS:
        if encoding in {"utf-8", "latin-1"}:
            continue
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError
    # Count logical records, including quoted newlines. Never infer numeric IDs.
    with io.StringIO(text, newline="") as stream:
        reader = csv.reader(stream, delimiter="\t" if suffix == ".tsv" else ",", strict=True)
        records = (row for row in reader if row)
        header = next(records, None)
        if not header:
            raise ValueError
        samples = []
        truncated = False
        count = 0
        for count, row in enumerate(records, 1):
            if len(row) != len(header):
                raise ValueError
            if count <= 3:
                truncated |= any(len(value) > 80 for value in row[:16])
                samples.append([value[:80] for value in row[:16]])
        return {
            "first_record": [value[:80] for value in header[:16]],
            "column_count": len(header), "records_after_first": count,
            "first_samples_after_first": samples,
            "columns_truncated": len(header) > 16,
            "values_truncated": truncated or any(len(value) > 80 for value in header[:16]),
            "rows_truncated": count > len(samples),
        }


def analyze_original(data: bytes, suffix: str) -> AgentResult:
    """Return only bounded structure and samples. No staging, cache or model calls."""
    try:
        preview = _preview(data, suffix.lower())
    except (ValueError, csv.Error):
        return AgentResult(
            status="error", summary="无法解析该原件，请核对 CSV 或 TSV 格式和列数。",
            error_message="FILE_FORMAT_INVALID", metadata={"retryable": False},
        )
    return AgentResult(
        summary="按非空记录统计，首行未假定为表头。以下为原件数据。\n"
                + json.dumps(preview, ensure_ascii=False),
        metadata={"isolated_file_analysis": True},
    )
