"""One scheduled execution's private kernel mount. No read receipts inferred from copies."""
from contextlib import ExitStack
from pathlib import Path
from shutil import copyfile
from tempfile import NamedTemporaryFile

from core.workspace import scheduled_staging
from services.file_executor import FileExecutor
from services.file_resources import file_version
from services.workspace_coordination import finish_file_io, workspace_lock
from .single_file_jail import private_run


def _regular(path):
    if path.resolve() != path or path.stat().st_nlink != 1:
        raise PermissionError("SCHEDULED_FILE_INVALID")
    return file_version(path)


def _files(folder):
    if folder.resolve() != folder:
        raise PermissionError("SCHEDULED_FILE_INVALID")
    for path in folder.rglob("*"):
        if path.is_symlink():
            raise PermissionError("SCHEDULED_FILE_INVALID")
        if not path.is_dir():
            yield path, _regular(path)


def _atomic_copy(source, target):
    if target.resolve() != target or target.is_symlink():
        raise PermissionError("SCHEDULED_FILE_INVALID")
    version = _regular(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        copyfile(source, temporary)
        if _regular(source) != version:
            raise PermissionError("SCHEDULED_FILE_CHANGED")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


class ScheduledWorkspace:
    def __init__(self, stack: ExitStack, owner, base, history):
        self.owner = owner
        self.manager = None
        self.identity = (owner.workspace_user_id, owner.org_id, owner.conversation_id, owner.execution_mode)
        self.template_version = None
        self.preflight = owner.execution_mode == "preflight"
        self.files = FileExecutor(base, owner.workspace_user_id, owner.org_id)
        self.host = Path(self.files.workspace_root).resolve()
        self.history = Path(history)
        self.boundary = owner.resource_access_boundary
        self.root = stack.enter_context(private_run()).resolve() / "workspace"
        self.staging = self.root / "staging"
        self.staging.mkdir(parents=True)
        (self.root / self.history).mkdir(parents=True)
        self.kernel_id = self.root.parent.name
        self.originals = {}
        self.published_versions = {}
        self.live = True
        stack.enter_context(scheduled_staging(base, owner.workspace_user_id, owner.org_id,
                                              owner.conversation_id, self.staging))
        stack.callback(setattr, self, "live", False)

    def check(self):
        current = (self.owner.workspace_user_id, self.owner.org_id, self.owner.conversation_id,
                   self.owner.execution_mode)
        if (not self.live or current != self.identity or self.owner.resource_access_boundary != self.boundary
                or self.root.resolve() != self.root or self.staging.resolve() != self.staging):
            raise PermissionError("SCHEDULED_SCOPE_CHANGED")
        self.boundary.require("read", self.history.as_posix())
        for relative, version in self.originals.items():
            if not (self.host / relative).exists() or _regular(self.host / relative) != version:
                raise PermissionError("SCHEDULED_FILE_CHANGED")
        template = getattr(self.owner, 'scheduled_template', None)
        if template is not None:
            template.verify(self.boundary)
            if self.template_version is not None and _regular(self.root / template.relative) != self.template_version:
                raise PermissionError("SCHEDULED_TEMPLATE_CHANGED")

    async def prepare(self):
        async with workspace_lock(self.host):
            self.check()
            await finish_file_io(self._inputs)
            self.check()

    def _inputs(self):
        directory = self.files.resolve_safe_path(self.history.as_posix())
        if directory != self.host / self.history:
            raise PermissionError("SCHEDULED_HISTORY_INVALID")
        for source, version in _files(directory):
            relative = source.relative_to(self.host)
            self.boundary.require("read", relative.as_posix())
            if self.files.resolve_safe_path(relative.as_posix()) != source:
                raise PermissionError("SCHEDULED_HISTORY_INVALID")
            _atomic_copy(source, self.root / relative)
            self.originals[relative] = version
        template = getattr(self.owner, 'scheduled_template', None)
        if template is not None:
            _atomic_copy(template.staged, self.root / template.relative)
            self.template_version = _regular(self.root / template.relative)

    def snapshot(self):
        self.check()
        return {p.relative_to(self.root): version for p, version in _files(self.root / "下载")}

    def publish(self, before, payloads):
        after = self.snapshot()
        changed = {p for p in after if after[p] != before.get(p)}
        for payload in payloads:
            if payload.get("kind") not in ("file", "image"):
                continue
            path = Path(payload.get("path") or "")
            if path not in after or path.name != payload.get("name"):
                raise PermissionError("SCHEDULED_OUTPUT_INVALID")
            if not self.preflight and path not in changed:
                target = self.files.resolve_safe_path(path.as_posix())
                if (self.published_versions.get(path) != after[path]
                        or target != self.host / path or self.originals.get(path) != _regular(target)):
                    raise PermissionError("SCHEDULED_OUTPUT_UNVERIFIED")
        targets = {}
        for relative in changed:
            if relative.is_relative_to("下载/任务历史") and not relative.is_relative_to(self.history):
                raise PermissionError("SCHEDULED_HISTORY_INVALID")
            if self.preflight:
                continue
            target = self.files.resolve_safe_path(relative.as_posix())
            if target != self.host / relative:
                raise PermissionError("SCHEDULED_OUTPUT_INVALID")
            if target.exists() and self.originals.get(relative) != _regular(target):
                if relative.is_relative_to(self.history) or relative.as_posix() not in self.owner.scheduled_file_sources:
                    raise PermissionError("SCHEDULED_OUTPUT_CONFLICT")
            targets[relative] = target
        for relative, target in targets.items():
            _atomic_copy(self.root / relative, target)
            self.originals[relative] = _regular(target)
        self.published_versions.update({path: after[path] for path in targets})
        return changed
