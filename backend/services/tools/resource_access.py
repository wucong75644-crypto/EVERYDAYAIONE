"""Trusted file access bounds, independent of model-selected search scope.

Selection history is a locator hint, never a grant. No new persistence format:
Actor may rebuild hints from its own completed tool-step inputs.
"""
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath, Path
import math
import time


RESOURCE_ACTIONS = ("list", "read", "delete", "restore")
FILE_ACTIONS = {"file_search": "list",
                "file_delete": "delete", "restore_file": "restore"}


class ResourceAccessError(PermissionError):
    def __init__(self, code, message, *, recovery="stop", scope=None):
        self.code, self.recovery, self.scope = code, recovery, scope
        super().__init__(f"{code}: 工具未执行。{message}")


def relative_path(value):
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("Invalid resource boundary path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("Resource boundary must be workspace relative")
    return str(path)


@dataclass(frozen=True)
class ResourceRule:
    actions: tuple[str, ...]
    paths: tuple[str, ...] = ()
    directories: tuple[str, ...] = ()

    def __post_init__(self):
        if not self.actions or not set(self.actions) <= set(RESOURCE_ACTIONS):
            raise ValueError("Invalid file actions")
        object.__setattr__(self, "actions", tuple(self.actions))
        for key in ("paths", "directories"):
            object.__setattr__(self, key, tuple(relative_path(p) for p in getattr(self, key)))


@dataclass(frozen=True)
class ResourceAccessBoundary:
    rules: tuple[ResourceRule, ...] = ()
    source: str = "unavailable"
    known: bool = False
    expires_at: float | None = None

    def __post_init__(self):
        if type(self.known) is not bool or any(not isinstance(r, ResourceRule) for r in self.rules):
            raise ValueError("Invalid resource boundary")
        if self.expires_at is not None and (type(self.expires_at) not in {int, float} or not math.isfinite(self.expires_at)):
            raise ValueError("Invalid resource authorization expiry")
        object.__setattr__(self, "rules", tuple(self.rules))

    @property
    def unavailable_reason(self):
        if not self.known:
            return "RESOURCE_AUTHORIZATION_UNAVAILABLE"
        if self.expires_at is not None and time.time() >= self.expires_at:
            return "RESOURCE_AUTHORIZATION_EXPIRED"
        return None

    @property
    def can_read_workspace(self):
        return not self.unavailable_reason and any(
            "read" in rule.actions and "." in rule.directories for rule in self.rules
        )

    def permits(self, action, path=None, *, browse=False):
        if self.unavailable_reason:
            return False
        for rule in self.rules:
            if action not in rule.actions:
                continue
            if path is None:
                if rule.paths or rule.directories:
                    return True
                continue
            target = PurePosixPath(relative_path(path))
            if str(target) in rule.paths or any(target.is_relative_to(d) for d in rule.directories):
                return True
            if browse and action == "list" and any(
                PurePosixPath(p).is_relative_to(target) for p in (*rule.paths, *rule.directories)
            ):
                return True
        return False

    def require(self, action, path=None, *, browse=False):
        if self.unavailable_reason:
            raise ResourceAccessError(self.unavailable_reason,
                "当前任务没有可验证的文件授权范围。请先指定获准资源；不要改 scope 或换文件重试。")
        if not self.permits(action, path, browse=browse):
            raise ResourceAccessError("RESOURCE_ACTION_DENIED",
                f"当前资源授权不允许此文件的 {action} 操作。搜索命中不代表获得该动作权限；请停止并确认授权。")

    def as_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        return cls(tuple(ResourceRule(tuple(r["actions"]), tuple(r["paths"]), tuple(r["directories"]))
                         for r in value["rules"]), value["source"], value["known"], value.get("expires_at"))


def resource_boundary(owner):
    explicit = getattr(owner, "resource_access_boundary", None)
    # The chat executor may have waited for a workspace or kernel lock.
    # Rebinding belongs to the next trusted request, never the pending call.
    read = getattr(owner, "_current_workspace_boundary", None)
    if read is not None and read() != explicit:
        return ResourceAccessBoundary()
    if explicit is not None:
        if not isinstance(explicit, ResourceAccessBoundary):
            raise ValueError("Resource boundary must be supplied by a trusted adapter")
        return explicit
    if getattr(owner, "execution_mode", "interactive") == "interactive":
        # Preserve existing interactive workspace eligibility. Runtime identity,
        # mode, business policy and dangerous confirmation still limit it.
        return ResourceAccessBoundary((ResourceRule(RESOURCE_ACTIONS, directories=(".",)),),
                                      "interactive_workspace", True)
    manifest = getattr(owner, "resource_manifest", None)
    if manifest is None:
        return ResourceAccessBoundary()
    return ResourceAccessBoundary((ResourceRule(("list", "read"),
        paths=tuple(a.workspace_path for a in manifest.assets)),), "scheduled_resources", True)


class ResourceSelections:
    def __init__(self):
        self.browses = set()
        self.image_references = {}

    def snapshot(self):
        value = ResourceSelections()
        value.browses = set(self.browses)
        value.image_references = {key: set(refs) for key, refs in self.image_references.items()}
        return value

    def scope(self, owner, name, args, files):
        explicit = args.get("scope")
        if explicit is not None:
            if explicit not in {"current", "workspace"}:
                raise ResourceAccessError("RESOURCE_SCOPE_INVALID", "scope 只能是 current 或 workspace。",
                                          recovery="select_scope")
            if (explicit == "current" and name == "file_search"
                    and getattr(owner, "resource_manifest", None) is None):
                raise ResourceAccessError("RESOURCE_SCOPE_UNAVAILABLE",
                    "缺少本轮资源清单，请重新附加文件或明确选择 workspace。",
                    recovery="select_scope", scope="current")
            return explicit
        if name == "file_search" and getattr(owner, "execution_mode", "interactive") == "interactive":
            # Chat uploads (including earlier attachments) live in the same
            # owner workspace. Search that authorized inventory by default;
            # current is an explicit restriction, never an implicit empty scope.
            return "workspace"
        if name != "file_search":
            return "workspace"  # legacy write arguments/ledger hashes unchanged
        from services.file_resources import FileTargetResolver, FileReferenceCodec
        reference = args.get("resource_ref")
        if isinstance(reference, str) and reference.startswith(FileReferenceCodec.prefix):
            resolver = FileTargetResolver(owner, files)
            path, _ = resolver.codec.decode(reference)
            # A verified locator supplies identity only; current authorization
            # is always enforced later, including finite scheduled boundaries.
            relative = str(files.resolve_safe_path(path).relative_to(Path(files.workspace_root)))
            manifest = getattr(owner, "resource_manifest", None)
            return "current" if manifest is not None and relative in manifest.allowed_paths else "workspace"
        path = args.get("path")
        manifest = getattr(owner, "resource_manifest", None)
        if path and manifest is not None:
            relative = str(files.resolve_safe_path(path).relative_to(Path(files.workspace_root)))
            if relative in manifest.allowed_paths:
                return "current"
        if path:
            path = str(files.resolve_safe_path(path).relative_to(Path(files.workspace_root)))
        origins = set()
        for scope, directory in self.browses:
            if scope == "current" and manifest is not None:
                if not manifest.assets:
                    continue
                if path and not any(path == a.workspace_path or path == a.name
                                    or PurePosixPath(a.workspace_path).is_relative_to(path)
                                    for a in manifest.assets):
                    continue
            if not path or PurePosixPath(path).parent == PurePosixPath(".") or PurePosixPath(path).is_relative_to(directory):
                origins.add(scope)
        if len(origins) > 1:
            raise ResourceAccessError("RESOURCE_SCOPE_AMBIGUOUS",
                "本轮存在多个浏览范围，请明确选择 current（本轮附件）或 workspace（工作区）；没有扩大权限。",
                recovery="select_scope")
        if origins == {"current"} and manifest is None:
            raise ResourceAccessError("RESOURCE_SCOPE_UNAVAILABLE", "本轮附件清单已失效，请重新选择文件。",
                                      recovery="select_scope", scope="current")
        return next(iter(origins), "current")

    def record(self, operation):
        if operation.name != "file_search":
            return
        if operation.browse_directory is not None:
            self.browses.add((operation.resolver.scope, operation.browse_directory))

    def record_image_result(self, owner, text):
        if isinstance(text, str):
            self._record_references(owner, listing_references(text))

    def _record_references(self, owner, references):
        from services.file_resources import FileReferenceCodec
        from services.agent.file_id import compute_fid
        codec = FileReferenceCodec(org_id=owner.org_id, owner_id=owner.workspace_user_id, scope=owner.context_scope)
        for reference in references[:200]:
            if not isinstance(reference, str):
                continue
            try:
                path, _ = codec.decode(reference)
            except (ValueError, PermissionError):
                continue
            self.image_references.setdefault(compute_fid(owner.org_id, path), set()).add(reference)

    def restore(self, owner, records):
        """Only the authenticated caller's checkpoint blocks, never chat text."""
        import json
        from services.file_resources import FileTargetResolver
        files = FileTargetResolver(owner).files
        for block in records:
            if block.get("role") == "assistant":
                sources = block.get("_workspace_sources")
                if isinstance(sources, dict) and isinstance(sources.get("list"), list):
                    self._record_references(owner, sources["list"])
                continue
            if block.get("type") != "tool_step" or block.get("tool_name") != "file_search" or block.get("status") != "completed":
                continue
            self.record_image_result(owner, block.get("output") or "")
            try:
                args = json.loads(block["input"])
                # Only explicit original browsing scopes are recoverable from
                # old blocks; do not infer ordering among parallel completions.
                if not isinstance(args, dict) or args.get("scope") not in {"current", "workspace"}:
                    continue
                scope = self.scope(owner, "file_search", args, files)
                path = files.resolve_safe_path(args.get("path") or ".")
                # Restoring a locator hint performs no Handler or content IO.
                # Current permissions are rechecked before using the hint.
                relative = str(path.relative_to(Path(files.workspace_root)))
                if path.is_dir():
                    self.browses.add((scope, relative))
            except (KeyError, TypeError, ValueError, PermissionError):
                continue


def manifest_matches(manifest, args, access):
    """One selector implementation for preflight and the legacy search handler."""
    from fnmatch import fnmatch
    path = str(args.get("path") or "")
    keyword = str(args.get("keyword") or "").lower()
    pattern = str(args.get("file_pattern") or "")
    assets = [a for a in manifest.assets if access.permits("list", a.workspace_path)]
    if path and path != ".":
        prefix = str(PurePosixPath(path)).rstrip("/") + "/"
        matched = [a for a in assets if a.workspace_path.startswith(prefix)]
        if not matched and not path.endswith("/"):
            matched = [a for a in assets if path in {a.workspace_path, a.name}]
        if not matched and PurePosixPath(path).parent == PurePosixPath(".") and not path.endswith("/"):
            matched = [a for a in assets if path.lower() in a.name.lower()]
        assets = matched
    if keyword:
        assets = [a for a in assets if keyword in a.name.lower()]
    if pattern:
        assets = [a for a in assets if fnmatch(a.name, pattern) or fnmatch(a.workspace_path, pattern)]
    return assets


def listing_references(text):
    import re
    return re.findall(r"(?m)^\s*resource_ref:\s*(\S+)\s*$", text)


def workspace_result(name):
    return name in ('file_search', 'file_analyze')  # historical receipt visibility only


def computation_view(scope, sources, *, kernel, isolated=False, legacy=False):
    """Progress, commit and replay must agree about shared staging and kernel state."""
    from services.file_resources import WorkspaceView, workspace_view
    from services.sandbox.workspace_scope import full_workspace
    if kernel:
        allowed = full_workspace(scope)
    elif isolated:
        allowed = bool(sources)
    else:
        try:
            allowed = ResourceAccessBoundary.from_dict(scope.resource_access).can_read_workspace
        except (KeyError, AttributeError, ValueError, TypeError):
            allowed = False
    if not allowed:
        return WorkspaceView("当前权限无法核实原操作内容，保留原状态，请勿重发。", frozenset(), protected_output=True)
    if sources is None:
        return WorkspaceView(None, frozenset())
    view = workspace_view(scope, sources, legacy=legacy)
    if view.replacement is not None:
        return WorkspaceView(view.replacement, view.image_refs, protected_output=True)
    return view


def _undispatched_receipt(item):
    """Only structured host evidence, never an error string or model argument."""
    if item.get('role') == 'tool':
        facts = item.get('_business_facts')
    elif item.get('status') == 'error' and item.get('execution_status') == 'not_started':
        facts = item.get('business_facts')
    else:
        return False
    return (isinstance(facts, dict) and facts.get('dispatch') == 'not_started'
            and facts.get('business_status') == 'not_started'
            and facts.get('submission_state') == 'not_dispatched')


class WorkspaceReceipts:
    """Collect call evidence before rendering any of the delivery copies."""

    def __init__(self, messages, *copies):
        self._messages, self._copies = messages, copies
        self._sources = {}
        self._requires_boundary = set()
        self._kernels = set()
        self._analysis = set()
        names = {}
        completed = set()
        for message in messages:
            if message.get('role') == 'assistant':
                for call in message.get('tool_calls') or ():
                    if isinstance(call, dict) and isinstance(call.get('function'), dict):
                        names.setdefault(call.get('id'), set()).add(call['function'].get('name'))
        for batch in (messages, *copies):
            for item in batch or ():
                if not isinstance(item, dict):
                    continue
                key = item.get('tool_call_id')
                if item.get('type') == 'tool_step':
                    if item.get('tool_name'):
                        names.setdefault(key, set()).add(item['tool_name'])
                    if item.get('status') == 'completed':
                        completed.add(key)
                elif item.get('role') != 'tool':
                    continue
                self._sources.setdefault(key, []).append(item)
        for key, items in list(self._sources.items()):
            if any(m.get('_workspace_requires_boundary') for m in items):
                self._requires_boundary.add(key)
            typed = [m['_workspace_sources'] for m in items if '_workspace_sources' in m]
            tools = names.get(key, set())
            if 'code_execute' in tools or any(isinstance(t, dict) and t.get('kernel_workspace') is True for t in typed):
                self._kernels.add(key)
            if 'file_analyze' in tools or any(isinstance(t, dict) and 'isolated_file_analysis' in t for t in typed):
                self._analysis.add(key)
            if typed:
                self._sources[key] = (typed[0] if key and len(tools) <= 1 and all(
                    value == typed[0] for value in typed) else {}, False)
            elif (key and len(tools) == 1 and key not in completed
                  and (key in self._kernels or key in self._analysis)
                  and all(_undispatched_receipt(item) for item in items)):
                # No kernel/staging data was produced. Earlier protected results
                # can still withhold a dependent call in _protect_followups.
                del self._sources[key]
            elif key in self._kernels or (key in self._analysis and key not in completed):
                self._sources[key] = (None, True)
            elif any(workspace_result(n) for n in tools):
                # Old signed rows can locate individual files, never authorize a whole receipt.
                refs = dict.fromkeys(ref for m in items for text in (m.get('output'), m.get('content'))
                                     if isinstance(text, str) for ref in listing_references(text))
                if key in completed or refs:
                    self._sources[key] = ({'list': list(refs)} if tools == {'file_search'} else {}, True)
                else:
                    # A declaration and a handoff/denial receipt are not a tool result.
                    del self._sources[key]
            else:
                del self._sources[key]

    def __bool__(self):
        return bool(self._sources)

    def evaluate(self, context):
        from services.file_resources import workspace_view
        defaulted = (getattr(context, 'resource_access', None) or {}).get('source') == 'interactive_workspace'
        views = {}
        for key, (sources, legacy) in self._sources.items():
            scope = None if defaulted and key in self._requires_boundary else context
            if key in self._kernels or key in self._analysis:
                isolated = isinstance(sources, dict) and sources.get("isolated_file_analysis") is True
                if isinstance(sources, dict) and ("kernel_workspace" in sources or "isolated_file_analysis" in sources):
                    sources = sources.get("sources")
                views[key] = computation_view(scope, sources, kernel=key in self._kernels,
                                              isolated=isolated, legacy=legacy)
            else:
                views[key] = workspace_view(scope, sources, legacy=legacy)
        if any(view.protected_output for view in views.values()):
            self._protect_followups(views)
        return views

    def _protect_followups(self, views):
        """Resolve dependencies before projecting independent checkpoint copies."""
        from dataclasses import replace
        from services.file_resources import WorkspaceView
        withheld = WorkspaceView("当前权限无法核实关联操作内容，保留原状态，请勿重发。", frozenset(),
                                 protected_output=True)
        known = set()
        derived = False
        turn = None
        for message in self._messages:
            role = message.get('role')
            if _turn_boundary(message, turn):
                derived = False
                turn = message.get('turn_id')
            if role == 'assistant':
                # Parallel calls proposed before the first protected result
                # cannot have consumed it. Bind only subsequent proposals.
                for call in message.get('tool_calls') or ():
                    if isinstance(call, dict) and (key := call.get('id')):
                        known.add(key)
                        if derived:
                            views[key] = withheld
            elif role == 'tool':
                key = message.get('tool_call_id')
                if derived and key not in known:
                    views[key] = withheld
                known.add(key)
                if key in views and views[key].protected_output:
                    derived = True
                elif derived:
                    # This sibling was proposed before the result arrived.
                    # Its answer is independent, but the enclosing reply is not.
                    peer = views.get(key, WorkspaceView(None, frozenset()))
                    views[key] = replace(peer, protected_followup=True)

        # A compacted checkpoint may retain only ordered steps. Never let
        # card order override a known independent proposal in the transcript.
        for batch in self._copies:
            derived = False
            turn = None
            for item in batch or ():
                if not isinstance(item, dict):
                    continue
                if _turn_boundary(item, turn):
                    derived = False
                    turn = item.get('turn_id')
                if item.get('type') != 'tool_step':
                    continue
                key = item.get('tool_call_id')
                if derived and key not in known:
                    views[key] = withheld
                derived = key in views and (views[key].protected_output or views[key].protected_followup)


def _turn_boundary(item, turn):
    if item.get('turn_id') and item['turn_id'] != turn:
        return True
    # Tool image returns use the user role, but carry host provenance.
    if item.get('role') != 'user':
        return False
    from services.task_execution.image_visual_input import SOURCES, HOST_CONTEXT
    parts = item.get('content')
    return (SOURCES not in item and HOST_CONTEXT not in item
            and not (isinstance(parts, list) and any(
                isinstance(p, dict) and '_workspace_image' in p for p in parts)))


def public_receipt(item):
    return {k: v for k, v in item.items() if k not in ('_workspace_sources', '_workspace_requires_boundary', '_file_listing_archive', '_workspace_input_rejection')}


def receipt_copy(items, views, *, public=False):
    """Keep private provenance on internal copies only. Never mutate the evidence."""
    protected = {key: view for key, view in views.items() if view.protected_output}
    restricted = next(iter(protected.values()), None)
    derived = False
    # A detached final answer can lack all of the corresponding step blocks.
    hide_blocks = bool(restricted) and not any(isinstance(row, dict) and row.get('type') == 'tool_step'
                                              for row in items)
    turn = None
    output = []
    for item in items:
        if not isinstance(item, dict):
            output.append(item)
            continue
        if restricted:
            # Derived turn output and assistant arguments have no independent
            # source proof. Only project a copy, preserving protocol call IDs.
            if _turn_boundary(item, turn):
                derived = hide_blocks = False
                turn = item.get('turn_id')
            if item.get('type') == 'tool_step':
                step = views.get(item.get('tool_call_id'))
                hide_blocks = step and (step.protected_output or step.protected_followup)
            if item.get('role') == 'assistant':
                calls = item.get('tool_calls') or ()
                if derived or any(c.get('id') in protected for c in calls if isinstance(c, dict)):
                    item = dict(item, content=restricted.replacement)
                    if calls:
                        item['tool_calls'] = [
                            dict(c, function=dict(c['function'], arguments='{}'))
                            if isinstance(c, dict) and isinstance(c.get('function'), dict)
                            and (derived or c.get('id') in protected) else c for c in calls]
            elif item.get('role') == 'tool' and item.get('tool_call_id') in protected:
                derived = True
            elif hide_blocks and item.get('type') and item.get('type') != 'tool_step' and not item.get('role'):
                if not output or not isinstance(output[-1], dict) or output[-1].get('type') != 'text':
                    output.append({'type': 'text', 'text': restricted.replacement})
                continue
        view = views.get(item.get('tool_call_id'))
        rejection = item.get('_workspace_input_rejection')
        if public and rejection:
            item = public_receipt(item)
        if view is not None and (item.get('role') == 'tool' or item.get('type') == 'tool_step'):
            item = public_receipt(item) if public else dict(item)
            if view.replacement is not None:
                replacement = view.replacement
                if rejection and item.get('role') == 'tool':
                    import json
                    replacement = json.dumps(dict(ok=False, code=rejection, submission_state='not_dispatched'))
                item.pop("_file_listing_archive", None)
                if not view.verified_empty:
                    item.pop("_business_facts", None)
                    if item.get('type') == 'tool_step':
                        from .business_facts import restricted_facts
                        item['business_facts'] = restricted_facts()
                        for key in ('input', 'code', 'emitted_kinds', 'result_files'):
                            item.pop(key, None)
                item['content' if item.get('role') == 'tool' else 'output'] = replacement
        parts = item.get('content')
        if isinstance(parts, list) and any(isinstance(p, dict) and '_workspace_image' in p for p in parts):
            kept = []
            for part in parts:
                if not isinstance(part, dict) or '_workspace_image' not in part:
                    kept.append(part)
                    continue
                source = part['_workspace_image']
                if isinstance(source, list) and len(source) == 2 and all(isinstance(v, str) for v in source):
                    bound = views.get(source[0])
                    if bound and source[1] in bound.image_refs:
                        kept.append({k:v for k,v in part.items() if k != '_workspace_image'} if public else part)
            item = dict(item, content=kept)
        output.append(item)
    return output


def project_workspace_receipts(context, messages, blocks, *, wire=False):
    views = WorkspaceReceipts(messages, blocks).evaluate(context)
    if wire and any(m.get('role') == 'assistant' and '_workspace_sources' in m for m in messages):
        from services.agent.file_listing_archive import HISTORY_USAGE, project_listing
        # Retain older versions for execution checks but do not replay every
        # old listing on each sample. Never substitute another listing on denial.
        messages = list(messages)
        latest = True
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if message.get('role') == 'assistant' and '_workspace_sources' in message:
                display_calls = {}
                messages[index] = project_listing(message, context, display_calls) if latest else public_receipt(message)
                if latest and messages[index].get('content') != message.get('content'):
                    usage = HISTORY_USAGE
                    if display_calls:
                        import json
                        usage += ('\n上次清单可核验的展示序号 → 文件定位信息。按序号查键，按 file_id 从文件索引数据取 path，不能把整个对象当作工具参数。'
                                  '没有对应键时询问用户，不能改选其他编号。\n'
                                  + json.dumps(display_calls, separators=(',', ':')))
                    messages.insert(index + 1, {'role': 'system', 'content': usage})
                latest = False
    projected = receipt_copy(messages, views, public=wire), receipt_copy(blocks, views, public=wire)
    # Remember the need to refresh a non-default scope, never the grant itself.
    access = getattr(context, 'resource_access', None)
    if not wire and access and access.get('source') != 'interactive_workspace':
        for batch in projected:
            for item in batch:
                if '_workspace_sources' in item:
                    item['_workspace_requires_boundary'] = True
    return projected
