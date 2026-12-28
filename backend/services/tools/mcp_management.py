"""Organization management of isolated installations, independent from the runtime catalog."""

import asyncio
from hmac import compare_digest
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter

from . import mcp_profiles
from .mcp_boundary import MCPError
from .mcp_org import scoped_mcp_database

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID


class _Install(_Request):
    action: Literal["install"]
    expected_revision: int = Field(strict=True, ge=0, le=0)
    profile_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")
    profile_version: Digest


class _Existing(_Request):
    instance_id: UUID
    expected_revision: int = Field(strict=True, ge=1, le=2147483646)


class _Rotate(_Existing):
    action: Literal["rotate"]
    credential: SecretStr


class _Control(_Existing):
    action: Literal["revoke", "disable", "uninstall", "enable"]


class Inspection(_Existing):
    action: Literal["probe", "discover"]


class _Approval(_Existing):
    action: Literal["approve"]
    snapshot_digest: Digest
    digests: list[Digest] = Field(max_length=64)


_commands = TypeAdapter(Annotated[
    _Install | _Rotate | _Control | Inspection | _Approval, Field(discriminator="action"),
])
_INSPECTION_SECONDS = 6
_TOOL_FIELDS = ("name", "remote_name", "digest", "description", "input_schema",
                "output_schema", "annotations", "examples")


def validate_change(data):
    command = _commands.validate_python(data)
    if isinstance(command, _Approval) and len(set(command.digests)) != len(command.digests):
        raise ValueError
    if isinstance(command, _Rotate):
        token = command.credential.get_secret_value()
        if not (1 <= len(token) <= 4096 and token.isascii() and token.isprintable() and " " not in token):
            raise ValueError
    return command


class ManagementError(Exception):
    def __init__(self, status):
        self.status = status
        self.message = {
            403: "无权管理此连接器", 409: "配置已变化，请刷新后核对",
            422: "连接器请求参数无效", 503: "连接器管理暂不可用",
        }[status]
        super().__init__(self.message)


def _profiles():
    try:
        return mcp_profiles.managed_profiles()
    except ValueError:
        # Bad configuration must not prevent revocation.
        return {}


def _public_receipt(request_id, row):
    if not row:
        return {}
    return {"request_id": request_id, **{
        key: row[key] for key in ("action", "instance_id", "revision", "replayed", "pending")
    }}


class Management:
    def __init__(self, db, org_id, user_id):
        self.org_id, self.user_id = org_id, user_id
        try:
            self.db = scoped_mcp_database(db, org_id=org_id, actor_user_id=user_id)
        except ValueError:
            raise ManagementError(403) from None

    def _rpc(self, name, **params):
        try:
            result = self.db.rpc(name, {"p_org_id": self.org_id, **params}).execute().data
            if not isinstance(result, dict):
                raise ManagementError(503)
            return result
        except Exception as error:
            status = {"42501": 403, "40001": 409, "23505": 409, "22023": 422}.get(
                getattr(error, "sqlstate", None), 503,
            )
            raise ManagementError(status) from None

    def _rows(self):
        return self._rpc("api_mcp_installations")["instances"]

    def installations(self):
        rows = self._rows()
        profiles = _profiles()
        instances = []
        for row in rows:
            profile = profiles.get(row["profile_id"])
            current = profile is not None and row["profile_version"] == profile.profile_version
            public = {key: row[key] for key in (
                "instance_id", "profile_id", "profile_version", "revision", "credential_version",
                "credential_configured", "credential_mine", "enabled", "health", "removed",
            )}
            public.update(profile_current=current, tools=[], snapshot_digest=None, approved=[])
            if current and row["credential_mine"] and not row["removed"]:
                public.update(snapshot_digest=row["snapshot_digest"], approved=row["approved"],
                              tools=[{k: t[k] for k in _TOOL_FIELDS} for t in row["tools"]])
            instances.append(public)
        return dict(available=bool(profiles), profiles=[p.public() for p in profiles.values()],
                    instances=instances)

    def receipt(self, request_id):
        row = self._rpc("api_mcp_receipt", p_request_id=request_id)
        return _public_receipt(request_id, row)

    def _rotation(self, command, row, profile):
        request_id, instance_id = str(command.request_id), str(command.instance_id)
        prior = self._rpc("api_mcp_receipt", p_request_id=request_id)
        scope = dict(org_id=self.org_id, user_id=self.user_id, instance_id=instance_id)
        token = command.credential.get_secret_value()
        fingerprint = mcp_profiles.credential_fingerprint(token, request_id=request_id, **scope)
        if prior:
            if (prior["action"] != "rotate" or prior["instance_id"] != instance_id
                    or prior["expected_revision"] != command.expected_revision
                    or not compare_digest(prior["fingerprint"], fingerprint)):
                raise ManagementError(409)
            return prior, None
        if command.expected_revision != row["revision"]:
            raise ManagementError(409)
        envelope = mcp_profiles.seal_credential(
            token, profile=profile, credential_version=row["credential_version"] + 1, **scope,
        )
        return None, dict(profile_version=profile.profile_version, envelope=envelope, fingerprint=fingerprint)

    def change(self, command):
        if isinstance(command, Inspection):
            raise ManagementError(422)
        return self._begin(command)[0]

    def _begin(self, command):
        profile = None
        request_id = str(command.request_id)
        instance_id = None
        data = {}
        if isinstance(command, _Install):
            self._rows()  # Check active admin scope before consulting managed configuration.
            profile = _profiles().get(command.profile_id)
            if not profile or profile.profile_version != command.profile_version:
                raise ManagementError(409)
            data = dict(profile_id=command.profile_id, profile_version=command.profile_version)
        else:
            instance_id = str(command.instance_id)
            if command.action not in ("disable", "revoke", "uninstall"):
                row = next((r for r in self._rows() if r["instance_id"] == instance_id), None)
                profile = _profiles().get(row["profile_id"]) if row else None
                if not profile or profile.profile_version != row["profile_version"]:
                    raise ManagementError(409)
                data = dict(profile_version=profile.profile_version)
                if isinstance(command, _Approval):
                    data.update(snapshot_digest=command.snapshot_digest, digests=command.digests)
                if isinstance(command, _Rotate):
                    prior, data = self._rotation(command, row, profile)
                    if prior:
                        return _public_receipt(request_id, prior), profile
        result = self._rpc(
            "api_mcp_change", p_request_id=request_id, p_instance_id=instance_id,
            p_expected_revision=command.expected_revision, p_action=command.action, p_data=data,
        )
        return _public_receipt(request_id, result), profile

    async def inspect(self, command, disconnected):
        receipt, profile = await asyncio.to_thread(self._begin, command)
        if receipt["replayed"]:
            return receipt
        if (not receipt["pending"] or receipt["action"] != command.action
                or receipt["instance_id"] != str(command.instance_id)
                or receipt["revision"] != command.expected_revision + 1):
            raise ManagementError(409)

        reservation = dict(p_instance_id=receipt["instance_id"], p_revision=receipt["revision"])

        async def material():
            current = _profiles().get(profile.profile_id)
            if current is None or current.profile_version != profile.profile_version:
                raise ManagementError(409)
            return await asyncio.to_thread(
                self._rpc, "api_mcp_probe_material", **reservation, p_profile_version=profile.profile_version,
            )

        payload = {"health": "error"}
        error = None
        try:
            async with asyncio.timeout(_INSPECTION_SECONDS):
                snapshot = await _guarded_inspection(
                    self, command, profile, material, disconnected,
                )
                await material()
                payload = {"health": "connected", **snapshot}
        except TimeoutError:
            error = "timeout"
        except MCPError as exc:
            error = {"MCP_INCOMPATIBLE": "incompatible", "MCP_REVIEW_FAILED": "review_failed"}.get(
                exc.code, "failed",
            )
        except Exception:
            error = "failed"
        result = await asyncio.to_thread(
            self._rpc, "api_mcp_finish", **reservation, p_request_id=receipt["request_id"], p_data=payload,
        )
        public = _public_receipt(receipt["request_id"], result)
        if error:
            public["error"] = error
        return public


async def _guarded_inspection(manager, command, profile, material, disconnected):
    async def monitor():
        while True:
            await asyncio.sleep(0.25)
            await material()

    async def perform():
        from .mcp_remote import inspect_remote

        record = await material()
        binding = dict(profile=profile, user_id=manager.user_id, org_id=manager.org_id,
                       instance_id=str(command.instance_id), credential_version=record["credential_version"])
        token = await asyncio.to_thread(mcp_profiles.open_credential, record["envelope"], **binding)

        async def authorize():
            if await material() != record:
                raise ManagementError(409)

        discover = command.action == "discover"
        tools = await inspect_remote(profile=profile, token=token, discover=discover, authorize=authorize)
        if not discover:
            return {}
        from .mcp_review import review_tools

        try:
            _reject_reflections(tools, token, profile.endpoint)
            result = await asyncio.to_thread(review_tools, tools, **binding)
            _reject_reflections(result, token, profile.endpoint)
            return {"snapshot_digest": result["snapshot_digest"], "tools": result["tools"]}
        except Exception:
            raise MCPError("MCP_REVIEW_FAILED") from None

    watch = asyncio.create_task(disconnected())
    guard = asyncio.create_task(monitor())
    operation = asyncio.create_task(perform())
    tasks = (watch, guard, operation)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if watch in done:
            raise MCPError("MCP_DISCONNECTED")
        if guard in done:
            await guard
        return await operation
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _reject_reflections(value, *secrets):
    if isinstance(value, str):
        if any(secret in value for secret in secrets):
            raise ValueError
    elif isinstance(value, dict):
        for key, item in value.items():
            _reject_reflections(key, *secrets)
            _reject_reflections(item, *secrets)
    elif isinstance(value, list):
        for item in value:
            _reject_reflections(item, *secrets)
