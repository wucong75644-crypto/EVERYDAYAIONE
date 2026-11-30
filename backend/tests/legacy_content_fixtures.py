"""Durable pre-upgrade journal fixtures; never a current authoring shortcut."""
from services.handlers.chat.execution_engine import _build_replay_context
from services.task_execution.content_delivery import KEY, stage_response


async def stage_legacy_response(runtime, prepared, request, text='', calls=(), *, source='visible_text', blocks=None):
    await stage_response(runtime, request, prepared, blocks or [], 0, 0, text, list(calls),
                         'tool_calls' if calls else 'stop', _build_replay_context, source=source)
    runtime.checkpoint_base[KEY]['version'] = 1
