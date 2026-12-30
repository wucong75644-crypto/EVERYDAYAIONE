"""Receipts for this invocation's sandbox output, under the workspace lock."""
from __future__ import annotations

import hashlib
from pathlib import Path

from services.file_resources import content_digest, file_version


def _key(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _target(files, payload, directory=None):
    if (not isinstance(payload, dict) or payload.get("kind") != "file"
            or payload.get("failed") or not isinstance(payload.get("workspace_path"), str)):
        return None
    relative = payload["workspace_path"]
    path = files.resolve_safe_path(relative)
    root = Path(files.workspace_root)
    if ((directory is not None and path.parent != directory)
            or path.relative_to(root).as_posix() != relative
            or path.name != payload.get("name") or path.stat().st_nlink != 1
            or type(payload.get("size")) is not int
            or path.stat().st_size != payload["size"] or not payload["size"]):
        return None
    return path


def _stamp(path):
    return _key(str((str(path), file_version(path))))


def output_versions(workspace, directory, before, approved):
    """Only read bytes of specifically approved outputs. Never scan other file contents."""
    from services.file_executor import FileExecutor
    files = FileExecutor(workspace, create_root=False)
    prior = {}
    for name in before:
        prior[name] = None
        try:
            path = Path(directory) / name
            if path.is_symlink() or path.stat().st_nlink != 1:
                continue
            version = file_version(path)
            relative = path.relative_to(workspace).as_posix()
            checksum = None
            if relative in approved and files.resolve_safe_path(relative) == path:
                checksum = content_digest(path)
            prior[name] = version, checksum
        except (ValueError, OSError, TypeError):
            continue
    return prior


def generated_outputs(workspace, directory, before, payloads):
    """Only host-observed changes since the locked pre-kernel snapshot qualify."""
    from services.file_executor import FileExecutor
    files = FileExecutor(workspace, create_root=False)
    stamps = {}
    for payload in payloads:
        try:
            path = _target(files, payload, Path(directory))
            if path is None:
                continue
            previous = None
            if path.name in before:
                if before[path.name] is None:
                    continue
                version, previous = before[path.name]
                # Only a new inode or changed length proves replacement if
                # this path was not approved for a pre-run content digest.
                if previous is None and version[:2] == file_version(path)[:2]:
                    continue
            checksum = content_digest(path)
            if checksum != previous:
                stamps[_stamp(path)] = checksum
        except (ValueError, OSError, TypeError):
            continue
    return stamps


def validate_output(files, payload, stamps):
    """Reopen the same version before completion. A filename alone proves no format."""
    try:
        path = _target(files, payload)
        if path is None:
            return None
        stamp = _stamp(path)
        checksum = stamps.get(stamp)
        if not checksum or content_digest(path) != checksum:
            return None
        extension = path.suffix[1:].lower()
        if extension == "xlsx":
            from services.agent.data_query_cache import validate_xlsx_safety, _MAX_EXCEL_FILE_SIZE_MB
            from openpyxl import load_workbook
            if path.stat().st_size > _MAX_EXCEL_FILE_SIZE_MB * 1024 * 1024:
                return None
            validate_xlsx_safety(str(path))
            book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
            try:
                if not book.worksheets:
                    return None
            finally:
                book.close()
        if stamp != _stamp(path):
            return None
        return dict(kind="file", source="sha256:" + _key(payload["workspace_path"]),
                    identity=checksum, revision=checksum, fresh=True, format=extension)
    except Exception:
        # Workbook parsers may raise format-specific errors. None authorize delivery.
        return None
