"""Prepare file operations once, before confirmation and invocation registration."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from services.file_resources import FileTarget, FileTargetError, FileTargetResolver, content_digest
from services.workspace_coordination import finish_file_io
from .spec import thaw

_active = ContextVar("prepared_file_operation", default=None)
FILE_TOOLS = frozenset({"file_search", "file_analyze", "file_delete", "restore_file"})


def active_file_call(name):
    value = _active.get()
    return value if value is not None and value.name == name else None


@dataclass
class PreparedFileCall:
    name: str
    resolver: FileTargetResolver
    arguments: dict
    targets: tuple[FileTarget, ...] = ()
    labels: tuple[str, ...] = ()
    record: dict | None = None
    versions: tuple = ()
    backup_etag: str | None = None
    browse_directory: str | None = None
    check: object = field(default=lambda: None, repr=False)

    @property
    def write(self):
        return self.name in {"file_delete", "restore_file"}

    @property
    def binding(self):
        return {"files": self.versions, "restore": self.record, "backup_etag": self.backup_etag}

    async def _backup_version(self):
        from services.oss_service import get_oss_service
        metadata = await finish_file_io(get_oss_service().bucket.get_object_meta, self.record["oss_object_key"])
        etag = metadata.etag
        if not isinstance(etag, str) or not etag:
            raise FileTargetError("RESOURCE_VERSION_UNAVAILABLE", "无法核验备份版本，工具未执行")
        return etag.strip('"')

    def _inventory(self):
        from services.file_resources import workspace_entries
        resolver = self.resolver
        if resolver.manifest is not None and resolver.scope != "workspace":
            paths = [resolver.guarded(asset.workspace_path) for asset in resolver.manifest.assets
                     if resolver.access.permits("list", asset.workspace_path)]
        else:
            search_root = resolver.files.resolve_safe_path(self.arguments.get("path") or ".")
            if not search_root.exists() and Path(self.arguments.get("path") or ".").parent == Path("."):
                search_root = resolver.root  # basename is still a discovery query
            resolver.access.require("list", str(search_root.relative_to(resolver.root)), browse=True)
            entries = workspace_entries(resolver.files, str(search_root), check=self.check) if search_root.is_dir() else ()
            paths = [p for p in [search_root, *entries]
                     if resolver.access.permits("list", str(p.relative_to(resolver.root)), browse=True)]
        values = []
        for path in sorted(set(paths)):
            self.check()
            try:
                st = path.stat()
                values.append((str(path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
            except FileNotFoundError:
                values.append((str(path), None))
        return tuple(values)

    def recheck_access(self, *, force=False):
        """Re-resolve fixed targets under current grants. Never widen a prepared inventory."""
        from .resource_access import resource_boundary, ResourceAccessError
        access = resource_boundary(self.resolver.owner)
        manifest = getattr(self.resolver.owner, "resource_manifest", None)
        if (self.name in {"file_search", "file_analyze"} and self.resolver.scope == "current"
                and manifest != self.resolver.manifest):
            raise ResourceAccessError("RESOURCE_ACTION_DENIED", "本轮附件清单已变化，请重新选择文件。")
        changed = access != self.resolver.access or manifest != self.resolver.manifest
        if not (force or changed or access.unavailable_reason):
            return
        if not self.targets:
            if changed:
                raise ResourceAccessError("RESOURCE_ACTION_DENIED", "文件范围已变化，请重新核对授权。")
            resolve_file_call(self.resolver.owner, self.name, self.arguments)
            return
        self.resolver.access = access
        self.resolver.manifest = manifest
        for target in self.targets:
            self.resolver.guarded(str(target.path))

    def target_identity(self, target):
        return (self.resolver.action, self.resolver.scope, str(target.path.relative_to(self.resolver.root)))

    @contextmanager
    def _validated_target(self, target):
        version = None
        try:
            version = target.validate()
            yield version
        except FileTargetError as error:
            # Only guarded targets, never unverified selectors or sibling files.
            error.target = self.target_identity(target)
            error.scope = self.resolver.scope
            error.observed_version = error.observed_version or version
            raise

    async def prepare(self):
        if self.name == "restore_file":
            if self.record is None:
                raise FileTargetError("RESOURCE_NOT_FOUND", "未找到可恢复的删除记录")
            if self.targets[0].path.exists():
                raise FileTargetError("RESOURCE_DESTINATION_EXISTS", "恢复位置已有文件，未覆盖；请先处理目的地冲突")
            self.backup_etag = await self._backup_version()
            return
        if self.name == "file_search":
            # Search results are cacheable only for the same current inventory.
            self.versions = self._inventory()
            return
        values = []
        for target in self.targets:
            self.check()
            with self._validated_target(target) as version:
                if self.name == "file_analyze" and target.path.suffix.lower() not in {".xls", ".xlsx", ".csv", ".tsv"}:
                    raise FileTargetError("RESOURCE_TYPE_UNSUPPORTED", "file_analyze 仅支持 Excel/CSV/TSV")
                digest = await finish_file_io(content_digest, target.path, self.check)
            values.append((str(target.path), version, digest))
        self.versions = tuple(values)

    async def verify(self):
        self.check()
        if self.name == "restore_file":
            current = await self.resolver.owner._find_deleted_record("", record_id=self.record["id"])
            if current != self.record:
                raise FileTargetError("RESOURCE_CHANGED", "删除记录已变化，工具未执行")
            if self.targets[0].path.exists():
                raise FileTargetError("RESOURCE_DESTINATION_EXISTS", "恢复位置已有文件，未覆盖")
            if await self._backup_version() != self.backup_etag:
                raise FileTargetError("RESOURCE_CHANGED", "备份版本已变化，工具未执行")
        elif self.name == "file_search":
            if self._inventory() != self.versions:
                raise FileTargetError("RESOURCE_CHANGED", "搜索范围内文件已变化，请重新搜索")
        else:
            for path, version, digest in self.versions:
                target = FileTarget(self.resolver.guarded(path), tuple(version))
                with self._validated_target(target):
                    if await finish_file_io(content_digest, target.path, self.check) != digest:
                        raise FileTargetError("RESOURCE_CHANGED", "文件内容已变化，请重新确认")
        self.check()

    @contextmanager
    def activate(self):
        token = _active.set(self)
        try:
            yield self
        finally:
            _active.reset(token)


def _values(value):
    return [value] if isinstance(value, str) else list(value or [])


def validate_selectors(arguments):
    from services.agent.file_id import is_valid_fid
    from services.file_resources import FileReferenceCodec
    for value in _values(arguments.get("file_ids")) + _values(arguments.get("file_id")):
        if not isinstance(value, str) or not is_valid_fid(value):
            raise FileTargetError("RESOURCE_REFERENCE_INVALID", "file_id 格式错误，请从搜索结果复制")
    for value in _values(arguments.get("resource_refs")) + _values(arguments.get("resource_ref")):
        if not isinstance(value, str) or not value.startswith(FileReferenceCodec.prefix):
            raise FileTargetError("RESOURCE_REFERENCE_INVALID", "resource_ref 格式无效，请从搜索结果复制")


def resolve_file_call(owner, name, arguments, *, files=None, check=lambda: None, selections=None):
    if name not in FILE_TOOLS:
        return None
    args = thaw(arguments)
    validate_selectors(args)
    from .resource_access import FILE_ACTIONS, ResourceSelections, resource_boundary
    access = resource_boundary(owner)
    access.require(FILE_ACTIONS[name])
    files = files or FileTargetResolver(owner).files
    selections = selections or getattr(getattr(owner, "_tool_runtime", None), "resource_selections", None) or ResourceSelections()
    # A model-selected short ID in a search receipt has a signed version.
    # Pass it through normal scope, path and version checks, never a fuzzy lookup.
    if name == "file_analyze" and isinstance(args.get("file_id"), str) and not args.get("resource_ref"):
        refs = selections.image_references.get(args["file_id"], ())
        if len(refs) > 1:
            raise FileTargetError("RESOURCE_SELECTOR_CONFLICT", "文件编号对应多个来源或版本，请核实后使用完整资源引用")
        if refs:
            args["resource_ref"] = next(iter(refs))
            del args["file_id"]
    scope = selections.scope(owner, name, args, files)
    resolver = FileTargetResolver(owner, files, scope=scope, check=check, action=FILE_ACTIONS[name])
    if name in {"file_search", "file_analyze"}:
        args["scope"] = scope
    operation = PreparedFileCall(name, resolver, args, check=check)
    if name == "file_delete":
        references = _values(args.pop("resource_refs", None))
        legacy = _values(args.get("files")) + _values(args.pop("file_ids", None))
        targets = [resolver.resolve(value, allow_missing=True) for value in references or legacy]
        if references and legacy:
            old = {resolver.resolve(value, allow_missing=True).path for value in legacy}
            if old != {target.path for target in targets}:
                raise FileTargetError("RESOURCE_SELECTOR_CONFLICT", "资源引用和旧参数指向不同文件")
        if not targets:
            raise FileTargetError("RESOURCE_TARGET_REQUIRED", "file_ids、files 或 resource_refs 至少传一个")
        by_path = {}
        labels = {}
        for value, target in zip(references or legacy, targets):
            previous = by_path.get(target.path)
            if previous and previous.expected_version != target.expected_version:
                raise FileTargetError("RESOURCE_SELECTOR_CONFLICT", "同一文件的引用版本不一致")
            by_path[target.path] = target
            labels.setdefault(target.path, str(target.path) if value.startswith(("fid_", "fref1_")) else value)
        operation.targets = tuple(by_path.values())
        operation.labels = tuple(labels[path] for path in by_path)
        args["files"] = [str(target.path) for target in operation.targets]
    elif name == "file_analyze":
        values = [args.pop("resource_ref", None), args.pop("file_id", None), args.get("path")]
        targets = [resolver.resolve(value, allow_missing=True) for value in values if value]
        if not targets:
            raise FileTargetError("RESOURCE_TARGET_REQUIRED", "请提供 resource_ref、file_id 或 path")
        if len({target.path for target in targets}) != 1:
            raise FileTargetError("RESOURCE_SELECTOR_CONFLICT", "文件参数指向不同目标")
        operation.targets = (targets[0],)
        args["path"] = str(targets[0].path)
    elif name == "file_search":
        if args.get("search_content"):
            access.require("read")
        if args.get("path") and not args.get("keyword") and not args.get("file_pattern"):
            target = resolver.files.resolve_safe_path(args["path"])
            if not target.is_dir():
                # Use the same scoped identity resolver for current attachments
                # and workspace names. Ambiguity/incomplete discovery must not
                # turn into a keyword miss or select a partial candidate set.
                target = resolver.resolve_search(args["path"]).path
            if target.is_file():
                resolver.guarded(str(target))
                args["path"] = str(target.relative_to(resolver.root))
                if target.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}:
                    access.require("read", args["path"])
        browse_path = resolver.files.resolve_safe_path(args.get("path") or ".")
        if browse_path.is_dir():
            operation.browse_directory = str(browse_path.relative_to(resolver.root))
        # Validate containment, but a name remains a search condition in Handler.
        if args.get("path") and Path(args["path"]).parent != Path("."):
            resolver.files.resolve_safe_path(args["path"])
        if resolver.manifest is not None and scope != "workspace":
            for asset in resolver.manifest.assets:
                if resolver.access.permits("list", asset.workspace_path):
                    resolver.guarded(asset.workspace_path)
    elif args.get("filename") and Path(args["filename"]).parent != Path("."):
        resolver.files.resolve_safe_path(args["filename"])
    return operation


async def resolve_restore_record(operation):
    if operation is None or operation.name != "restore_file":
        return
    args = operation.arguments
    if "record_id" in args and (type(args["record_id"]) is not int or args["record_id"] <= 0):
        raise FileTargetError("RESOURCE_REFERENCE_INVALID", "record_id 必须是删除记录的正整数 ID")
    record = await operation.resolver.owner._find_deleted_record(
        str(args.get("filename") or "").strip(), **({"record_id": args["record_id"]} if args.get("record_id") else {}))
    if record:
        filename = str(args.get("filename") or "").strip()
        if args.get("record_id") and filename and not (record["relative_path"] == filename or record["relative_path"].endswith("/" + filename)):
            raise FileTargetError("RESOURCE_SELECTOR_CONFLICT", "record_id 和 filename 指向不同删除记录")
        path = operation.resolver.guarded(str(Path(operation.resolver.files._workspace_base) / record["relative_path"]))
        operation.record = dict(record)
        operation.targets = (FileTarget(path),)
