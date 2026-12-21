"""Maintain the audit write window outside the tool execution path."""

import asyncio

from loguru import logger

_CHECK_SECONDS = 24 * 60 * 60
_RETRY_SECONDS = 15 * 60


async def tool_audit_partition_loop(db) -> None:
    """Check at worker startup, then daily. Never replay a business operation."""
    while True:
        try:
            await db.rpc("ensure_tool_audit_partitions", {}).execute()
        except Exception as error:
            # Report through the existing sync error sink, without row data.
            logger.error(
                "Tool audit partition maintenance failed | error={} sqlstate={} retry_seconds={}",
                type(error).__name__, getattr(error, "sqlstate", None), _RETRY_SECONDS,
            )
            await asyncio.sleep(_RETRY_SECONDS)
        else:
            logger.info("Tool audit partition coverage verified")
            await asyncio.sleep(_CHECK_SECONDS)
