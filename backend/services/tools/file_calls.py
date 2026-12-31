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
    search_name: str | None = None
    search_coverage: tuple | None = field(default=None, init=False)
    check: object = field(default=lambda: None, repr=False)

    restore_identity: tuple | None = field(default=None, repr=False)

    @property
    def write(self):
        return self.name in {"file_delete", "restore_file"}

    @property
    def binding(self):
        return {"files": self.versions, "restore": self.record, "backup_etag": self.backup_etag}

    async def _backup_version(self):
        from services.oss_service import get_oss_service
        self.check_restore()
        metadata = await finish_file_io(get_oss_service().bucket.get_object_meta, self.record["oss_object_key"])
        self.check_restore()
        etag = metadata.etag
        if not isinstance(etag, str) or not etag:
            raise FileTargetError("RESOURCE_VERSION_UNAVAILABLE", "无法核验备份版本，工具未执行")
        return etag.strip('"')

    def _search_inventory(self, root, entries):
        """Bind ordered hits across pages. Coverage changes invalidate only the cache."""
        import stat
        from services.file_query_extensions import search_name_match

        keyword = self.arguments.get("keyword", "")
        pattern = self.arguments.get("file_pattern")
        values, directories = [], []
        all_files_matched = True
        for path in entries:
            self.check()
            relative = str(path.relative_to(self.resolver.root))
            if path != root and not search_name_match(path, relative, keyword, pattern):
                if not path.is_dir():
                    all_files_matched = False
                continue
            try:
                st = path.stat()
            except FileNotFoundError:
                values.append((str(path), None))
                continue
            if stat.S_ISDIR(st.st_mode):
                # Directory timestamps change even when only unrelated children change.
                values.append((str(path), st.st_dev, st.st_ino))
                if path != root:
                    directories.append((st.st_mtime_ns, st.st_ctime_ns))
            else:
                values.append((str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        self.search_coverage = (all_files_matched, tuple(directories))
        return tuple(values)

    def _inventory(self):
        from services.file_resources import workspace_entries
        resolver = self.resolver
        if resolver.manifest is not None and resolver.scope != "workspace":
            paths = [resolver.guarded(asset.workspace_path) for asset in resolver.manifest.assets
                     if resolver.access.permits("list", asset.workspace_path)]
        else:
            search_root = resolver.files.resolve_safe_path(self.arguments.get("path") or ".")
            resolver.access.require("list", str(search_root.relative_to(resolver.root)), browse=True)
            entries = ()
            if search_root.is_dir():
                entries = workspace_entries(
                    resolver.files, str(search_root), check=self.check,
                    recursive=bool(self.arguments.get("keyword") or self.arguments.get("file_pattern")),
                    show_hidden=self.arguments.get("show_hidden", False),
                )
            paths = [p for p in [search_root, *entries]
                     if resolver.access.permits("list", str(p.relative_to(resolver.root)), browse=True)]
            if (self.arguments.get("keyword") or self.arguments.get("file_pattern")) and not self.arguments.get("search_content"):
                return self._search_inventory(search_root, paths)
        values = []
        for path in sorted(set(paths)):
            self.check()
            try:
                st = path.stat()
                values.append((str(path), st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
            except FileNotFoundError:
                values.append((str(path), None))
        return tuple(values)

    def check_restore(self, target=None):
        from .resource_access import ResourceAccessError, resource_boundary

        self.check()
        resolver = self.resolver
        owner = resolver.owner
        current = resource_boundary(owner)
        current.require("restore")
        # Before selection, a changed grant invalidates the candidate set.
        # After selection only the exact original object can be restored, and
        # both grants must still allow that path under the same authority.
        if ((current != resolver.access and (not self.targets or current.source != resolver.access.source))
                or self.restore_identity != _restore_identity(resolver)
                or (resolver.scope != "workspace" and (
                    resolver.manifest is None or resolver.manifest != getattr(owner, "resource_manifest", None)))):
            raise ResourceAccessError("RESOURCE_ACTION_DENIED", "恢复授权或身份已变化，请重新确认授权。")
        if self.targets:
            path = guarded_restore_path(resolver, self.record["relative_path"])
            current.require("restore", path.relative_to(resolver.root).as_posix())
            if path != self.targets[0].path or (target is not None and target != path):
                raise ResourceAccessError("RESOURCE_ACTION_DENIED", "恢复位置已变化。")

    def recheck_access(self, *, force=False):
        """Re-resolve fixed targets under current grants. Never widen a prepared inventory."""
        from .resource_access import resource_boundary, ResourceAccessError
        if self.name == "restore_file":
            return self.check_restore()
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
            self.check_restore()
            with self.activate():
                current = await self.resolver.owner._find_deleted_record("", record_id=self.record["id"])
            self.check_restore()
            if current != self.record:
                raise FileTargetError("RESOURCE_CHANGED", "删除记录已变化，工具未执行")
            if self.targets[0].path.exists():
                raise FileTargetError("RESOURCE_DESTINATION_EXISTS", "恢复位置已有文件，未覆盖")
            if await self._backup_version() != self.backup_etag:
                raise FileTargetError("RESOURCE_CHANGED", "备份版本已变化，工具未执行")
        elif self.name == "file_search":
            if self.search_name is not None:
                # Only the original spelling preserves exact-before-normalized matching.
                selected = self.resolver.resolve_search(self.search_name).path
                if selected != self.resolver.files.resolve_safe_path(self.arguments["path"]):
                    raise FileTargetError("RESOURCE_CHANGED", "文件名对应的目标已变化，请重新搜索")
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


def _delete_authority(resolver):
    from .resource_access import resource_boundary
    owner = resolver.owner
    return (owner.user_id, owner.org_id, getattr(owner, "workspace_user_id", owner.user_id),
            resolver.files.workspace_root, str(resolver.files._workspace_base),
            getattr(owner, "resource_access_boundary", None), resource_boundary(owner),
            getattr(owner, "resource_manifest", None) if resolver.scope != "workspace" else None)


def check_delete(prepared, source):
    """Recheck the original grant after waits, including removal of an explicit grant."""
    from .resource_access import ResourceAccessError, resource_boundary
    prepared.check()
    resolver = prepared.resolver
    if (_delete_authority(resolver) != prepared._delete_authority
            or (resolver.scope != "workspace" and resolver.manifest is None)):
        raise ResourceAccessError("RESOURCE_ACTION_DENIED", "删除授权或身份已变化，请核对原操作。")
    resource_boundary(resolver.owner).require("delete", str(source.relative_to(resolver.root)))
    if resolver.guarded(str(source)) != source:
        raise FileTargetError("RESOURCE_CHANGED", "删除目标已变化，请核对原操作。")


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
    if name == "restore_file":
        operation.restore_identity = _restore_identity(resolver)
        operation.check_restore()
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
        operation._delete_authority = _delete_authority(resolver)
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
                if resolver.name_query is not None:
                    operation.search_name = args["path"]
            if target.is_file():
                resolver.guarded(str(target))
                relative = target.relative_to(resolver.root)
                # Keep a root file explicit on recheck and in the handler.
                args["path"] = f"./{relative}" if relative.parent == Path(".") else str(relative)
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


def _restore_identity(resolver):
    owner = resolver.owner
    return (owner.org_id, owner.user_id, getattr(owner, "workspace_user_id", owner.user_id),
            resolver.files.workspace_root, str(resolver.files._workspace_base))


def guarded_restore_path(resolver, relative_path):
    """Resolve an internal deletion path without exposing rejected path details."""
    from .resource_access import ResourceAccessError

    try:
        return resolver.guarded(str(Path(resolver.files._workspace_base) / relative_path))
    except ResourceAccessError:
        raise
    except (ValueError, OSError, RuntimeError):
        raise ResourceAccessError("RESOURCE_ACTION_DENIED", "无法确认恢复目标在获准范围内。") from None


async def resolve_restore_record(operation):
    if operation is None or operation.name != "restore_file":
        return
    args = operation.arguments
    if "record_id" in args and (type(args["record_id"]) is not int or args["record_id"] <= 0):
        raise FileTargetError("RESOURCE_REFERENCE_INVALID", "record_id 必须是删除记录的正整数 ID")
    filename = str(args.get("filename") or "").strip()
    if not filename and "record_id" not in args:
        raise FileTargetError(
            "RESOURCE_TARGET_REQUIRED",
            '未执行恢复。请提供文件名 filename 或删除记录号 record_id，例如 {"filename":"销售报表.xlsx"}',
        )
    # Ambiguous results must use this call's authorization before returning candidates.
    with operation.activate():
        record = await operation.resolver.owner._find_deleted_record(
            filename, **({"record_id": args["record_id"]} if args.get("record_id") else {}))
    operation.check_restore()
    if record:
        from .resource_access import ResourceAccessError

        try:
            path = guarded_restore_path(operation.resolver, record["relative_path"])
        except ResourceAccessError:
            operation.check_restore()
            return
        operation.check_restore()
        resolver = operation.resolver
        if "record_id" not in args and not (
            resolver.scope == "workspace" and any("restore" in rule.actions and "." in rule.directories
                                                  for rule in resolver.access.rules)
        ):
            label = path.relative_to(resolver.root).as_posix()
            raise FileTargetError("RESOURCE_AMBIGUOUS", "请指定 record_id", [f"{label!r} (record_id={record['id']})"])
        if args.get("record_id") and filename and not (record["relative_path"] == filename or record["relative_path"].endswith("/" + filename)):
            raise FileTargetError("RESOURCE_SELECTOR_CONFLICT", "record_id 和 filename 指向不同删除记录")
        operation.record = dict(record)
        operation.targets = (FileTarget(path),)
