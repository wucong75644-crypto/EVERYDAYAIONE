"""Bind a scheduled template copy to its authorized original, without claiming a read."""
from dataclasses import dataclass
from pathlib import Path

from services.file_resources import file_version, source_snapshot
from services.tools.resource_access import relative_path
from services.workspace_coordination import workspace_lock


def _version(path):
    if path.resolve() != path or path.stat().st_nlink != 1:
        raise PermissionError("SCHEDULED_TEMPLATE_PATH_CHANGED")
    return file_version(path)


@dataclass(frozen=True)
class ScheduledTemplate:
    root: Path
    relative: str
    staged: Path
    original_version: tuple[int, ...]
    staged_version: tuple[int, ...]

    def verify(self, boundary):
        boundary.require("read", self.relative)
        if (_version(self.root / self.relative) != self.original_version
                or _version(self.staged) != self.staged_version):
            raise PermissionError("SCHEDULED_TEMPLATE_CHANGED")


async def stage_template(files, boundary, conversation_id, asset, *, staging=None):
    relative = relative_path(asset.workspace_path)
    boundary.require("read", relative)
    name = asset.name
    if (relative_path(name) != name or name == "." or "/" in name or name.startswith(".")
            or relative_path(conversation_id) != conversation_id or "/" in conversation_id or conversation_id == "."):
        raise PermissionError("SCHEDULED_TEMPLATE_PATH_INVALID")
    root = Path(files.workspace_root).resolve()
    staging = staging or root / "staging" / conversation_id
    async with workspace_lock(root):
        source = files.resolve_safe_path(relative)
        if source != root / relative or staging.resolve() != staging:
            raise PermissionError("SCHEDULED_TEMPLATE_PATH_INVALID")
        original_version = _version(source)
        target = staging / name
        async with source_snapshot(str(source), str(staging)) as snapshot:
            copy = Path(snapshot)
            if staging.resolve() != staging or target.is_symlink():
                raise PermissionError("SCHEDULED_TEMPLATE_PATH_INVALID")
            copy.replace(target)
            binding = ScheduledTemplate(root, relative, target, original_version, _version(target))
        binding.verify(boundary)
        return binding
