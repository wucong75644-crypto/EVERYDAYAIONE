"""文件删除 + 恢复工具 Mixin。

依赖宿主类提供：
- self.user_id, self.org_id, self.conversation_id
- self._record_deleted_files(...)（来自 SandboxToolMixin）
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

from loguru import logger


class FileDeleteMixin:
    """文件删除 + 恢复工具 Mixin"""

    # ================================================================
    # file_delete：消费已准备的目标 + 物理删除 + 记录 deleted_files
    # ================================================================

    async def _file_delete(
        self, executor: Any, args: Dict[str, Any], settings: Any,
    ) -> Any:
        """file_delete：消费统一解析/确认后的目标，保留原 deleted_files 记录。

        tool_confirm 弹窗确认在 chat_tool_mixin 的 DANGEROUS 级别自动处理，
        执行到这里时用户已经点了确认。
        """
        from services.agent.agent_result import AgentResult
        from services.conversation_state import ConversationPauseRequested
        from services.tools.feedback import BudgetExhausted, LeaseExpired
        from services.tools.file_calls import check_delete
        from services.file_resources import deletion_label, FileTarget
        from services.tools.file_calls import active_file_call, resolve_file_call
        operation = active_file_call("file_delete")
        is_prepared = operation is not None
        try:
            if operation is None:
                operation = resolve_file_call(self, "file_delete", args, files=executor)
                await operation.prepare()
            targets = [(str(target.path) if is_prepared else operation.labels[index], str(target.path))
                       for index, target in enumerate(operation.targets)]
        except (BudgetExhausted, LeaseExpired):
            raise
        except (ValueError, OSError) as error:
            return AgentResult(summary=str(error), status="error", error_message=str(error),
                               metadata={"retryable": False})

        resume=getattr(operation,'_native_delete_resume',None)
        try:
            if resume is not None:
                from services.task_execution.file_delete_resume import execute_remaining
                return await execute_remaining(executor,operation,resume)
            from services.task_execution.file_deletions import prepare,delete
            session=await prepare(self,args,operation)
            if session is not None:
                return await delete(executor,operation,session)
        except (ConversationPauseRequested, BudgetExhausted, LeaseExpired):
            raise
        except Exception:
            if resume is None and not getattr(operation, "_delete_dispatch_started", False):
                raise
            message = "删除结果未明，请核对原单和回收记录，不要重复删除。"
            return AgentResult(summary=message, status="error", error_message=message,
                               metadata={"retryable": False, "submission_state": "uncertain", "completed": False})

        # 整批校验结束后才执行。保留 OSS 副本和原恢复记录，不能改用
        # FileExecutor.file_delete（它会立即删除 OSS，破坏 30 天恢复）。
        labels = [deletion_label(target.path, executor.workspace_root) for target in operation.targets]
        deleted = []
        try:
            for index, (name, abs_path) in enumerate(targets):
                try:
                    path, version, _ = operation.versions[index]
                    if path != abs_path:
                        raise ValueError()
                    FileTarget(Path(path), tuple(version)).validate()
                    check_delete(operation, Path(path))
                except (BudgetExhausted, LeaseExpired):
                    raise
                except (ValueError, OSError):
                    message = f"已删除 {len(deleted)} 个文件，其余未执行。目标或授权已变化，请核对原操作。"
                    return AgentResult(summary=message, status="error", error_message=message,
                                       metadata={"retryable": False})
                try:
                    os.remove(abs_path)
                except OSError:
                    # A failed call cannot prove that the target is still present.
                    break
                deleted.append((name, abs_path))
                logger.info(f"file_delete | path={name} | resolved={abs_path}")
        finally:
            # 中途发生文件系统错误时，已成功的删除仍须进入原恢复流程。
            if deleted:
                self._record_deleted_files([
                    {"raw": name, "resolved": ap} for name, ap in deleted
                ])

        count = len(deleted)
        lines = [f"已删除 {count} 个文件："] if count else []
        lines.extend(f"  ✓ {label}" for label in labels[:count])
        if count < len(labels):
            lines.append(f"删除结果未明：{labels[count]}。请先核对文件和回收记录，不要重复删除。")
            lines.extend(f"未执行：{label}" for label in labels[count + 1:])
            message = "\n".join(lines)
            return AgentResult(summary=message, status="error", error_message=message,
                               metadata={"retryable": False, "submission_state": "uncertain"})
        return AgentResult(summary="\n".join(lines), status="success")

    # ================================================================
    # restore_file：精确匹配备份文件名（不依赖 registry）
    # ================================================================

    async def _restore_file(
        self, executor: Any, args: Dict[str, Any], settings: Any,
    ) -> Any:
        """从 OSS/CDN 恢复已删除的文件到 workspace。

        查 deleted_files 表找到 oss_object_key → 从 OSS 下载回原位置。
        删除后 30 天内可恢复（purge_after 之前）。
        """
        from services.agent.agent_result import AgentResult

        from services.tools.file_calls import active_file_call
        prepared = active_file_call("restore_file")
        from services.task_execution.file_restores import prepare,restore
        if prepared is not None:
            prepared.check_restore()
        session=await prepare(self,args,prepared)
        if session is not None:return await restore(self,executor,prepared,session)
        filename = args.get("filename", "").strip()
        if not filename and not args.get("record_id"):
            return AgentResult(
                summary="请指定要恢复的文件名",
                status="error",
                error_message="Validation: filename is required",
                metadata={"retryable": True},
            )

        # 查 deleted_files 表
        record = prepared.record if prepared is not None else await self._find_deleted_record(
            filename, **({"record_id": args["record_id"]} if args.get("record_id") else {}))
        if not record:
            return AgentResult(
                summary="未找到可恢复的删除记录。文件可能未被删除，或已超过 30 天恢复期。",
                status="empty",
            )

        oss_key = record["oss_object_key"]
        rel_path = record["relative_path"]

        # 从 OSS 下载回 workspace
        # rel_path 已含 org 前缀（如 org/xxx/yyy/下载/file.xlsx），
        # 需用 _workspace_base（/mnt/nas-workspace）拼接为绝对路径，
        # 再走 resolve_safe_path 安全校验（确认在当前用户 _root 内）
        abs_path = str((Path(executor._workspace_base) / rel_path).resolve())
        target_path = executor.resolve_safe_path(abs_path)
        if target_path.exists():
            return AgentResult(summary="恢复位置已有文件，未覆盖", status="error",
                               error_message="RESOURCE_DESTINATION_EXISTS", metadata={"retryable": False})
        workspace_path = target_path.relative_to(executor.workspace_root).as_posix()
        if prepared is not None:
            prepared.check_restore(target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)

        from services.conversation_state import ConversationPauseRequested
        from services.tools.feedback import BudgetExhausted
        from services.tools.resource_access import ResourceAccessError
        import tempfile
        temporary = None
        try:
            from services.oss_service import get_oss_service
            oss = get_oss_service()
            from services.workspace_coordination import finish_file_io
            fd, temporary = tempfile.mkstemp(prefix=".restore-", dir=target_path.parent)
            os.close(fd)
            options = {"headers": {"If-Match": f'"{prepared.backup_etag}"'}} if prepared is not None else {}
            await finish_file_io(oss.bucket.get_object_to_file, oss_key, temporary, **options)
            if prepared is not None:
                prepared.check_restore(target_path)
            # link is an atomic no-clobber publication on the same filesystem.
            os.link(temporary, target_path)
        except (ResourceAccessError, ConversationPauseRequested, BudgetExhausted):
            raise
        except Exception as e:
            if prepared is not None:
                prepared.check_restore(target_path)
            logger.error(f"restore_file OSS download failed | key={oss_key} | error={e}")
            message = f"恢复 {workspace_path!r} 失败，请核对备份和目标位置。"
            return AgentResult(summary=message, status="error", error_message=message)

        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

        # 标记 deleted_files 记录为已恢复
        await self._mark_restored(record["id"])

        logger.info(f"restore_file | file={filename} | oss_key={oss_key} | target={target_path}")

        return AgentResult(
            summary=f"已恢复到 {workspace_path!r}",
            status="success",
        )

    async def _find_deleted_record(self, filename: str, *, record_id=None) -> dict | None:
        """从 deleted_files 表查找匹配的删除记录（未过期、未清理）"""
        from uuid import uuid4
        from services.file_resources import FileTargetError
        from services.tools.file_calls import active_file_call, guarded_restore_path
        from services.conversation_state import ConversationPauseRequested
        from services.tools.feedback import BudgetExhausted
        from services.tools.resource_access import ResourceAccessError
        from services.knowledge_config import get_pg_connection, is_kb_available

        operation = active_file_call("restore_file")
        if operation is not None and operation.resolver.owner is not self:
            raise ResourceAccessError("RESOURCE_ACTION_DENIED", "恢复操作身份不一致。")
        org_id, user_id = self.org_id, self.user_id
        matches = []
        candidates = []
        try:
            conn_ctx = await get_pg_connection() if is_kb_available() else None
            if conn_ctx is None:
                if operation is None:
                    return None
                raise FileTargetError("RESOURCE_LOOKUP_FAILED", "暂时无法核验删除记录。")
            async with conn_ctx as conn:
                async with conn.cursor(name="restore_" + uuid4().hex) as cur:
                    if operation:
                        operation.check_restore()
                    await cur.execute(
                        """
                        SELECT id, relative_path, oss_object_key
                        FROM deleted_files
                        WHERE org_id IS NOT DISTINCT FROM %(org_id)s
                          AND user_id = %(user_id)s
                          AND NOT purged
                          AND COALESCE(to_jsonb(deleted_files)->>'native_status','completed')='completed'
                          AND purge_after > now()
                          AND ((%(record_id)s::bigint IS NOT NULL AND id = %(record_id)s::bigint)
                            OR (%(record_id)s::bigint IS NULL AND (relative_path = %(name)s
                              OR right(relative_path, length(%(name)s) + 1) = '/' || %(name)s)))
                        ORDER BY id DESC
                        """,
                        {"org_id": org_id, "user_id": user_id, "name": filename, "record_id": record_id},
                    )
                    while len(matches) < 31:
                        if operation:
                            operation.check_restore()
                        batch = await cur.fetchmany(64)
                        for row in batch:
                            if operation:
                                operation.check_restore()
                                resolver = operation.resolver
                                try:
                                    path = guarded_restore_path(resolver, row[1])
                                except ResourceAccessError:
                                    continue
                                label = path.relative_to(resolver.root).as_posix()
                                candidates.append(f"{label!r} (record_id={row[0]})")
                            matches.append(row)
                            if len(matches) == 31:
                                break
                        if len(batch) < 64:
                            break
        except (FileTargetError, ResourceAccessError, ConversationPauseRequested, BudgetExhausted):
            raise
        except Exception:
            if operation:
                operation.check_restore()
            raise FileTargetError("RESOURCE_LOOKUP_FAILED", "暂时无法核验删除记录。") from None

        if operation:
            operation.check_restore()
        if len(matches) > 1:
            if not operation:
                return None
            hint = "请指定 record_id"
            if len(matches) > 30:
                hint += "，仅列出前 30 条，还有更多候选，请用具体路径缩小范围"
            raise FileTargetError("RESOURCE_AMBIGUOUS", hint, candidates[:30])
        if matches:
            row = matches[0]
            return {"id": row[0], "relative_path": row[1], "oss_object_key": row[2]}
        return None

    async def _mark_restored(self, record_id: int) -> None:
        """标记 deleted_files 记录为已恢复（purged=TRUE，不再被清理任务处理）"""
        try:
            from services.knowledge_config import get_pg_connection, is_kb_available
            if not is_kb_available():
                return
            conn_ctx = await get_pg_connection()
            if conn_ctx is None:
                return
            async with conn_ctx as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE deleted_files SET purged = TRUE WHERE id = %s",
                        (record_id,),
                    )
        except Exception as e:
            logger.warning(f"restore_file mark restored failed | error={e}")
