"""Chat 工具轮次结构编排测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from schemas.multimodal import FileReadResult
from services.handlers.chat.stream_session import StreamDelivery
from services.handlers.chat.tool_loop import (
    append_tool_images,
    apply_tool_results,
    begin_tool_calls,
    compact_tool_context,
    prepare_tool_turn,
    push_emit_payloads,
    push_form_block,
)


def _delivery() -> StreamDelivery:
    return StreamDelivery(
        task_id="task-1",
        conversation_id="conv-1",
        message_id="message-1",
        user_id="user-1",
        org_id="org-1",
    )


def test_prepare_tool_turn_only_appends_permission_prompts() -> None:
    messages: list[dict] = []
    context = SimpleNamespace(
        discovered_tools=set(),
        build_context_prompt=lambda: "动态上下文",
    )
    permission = MagicMock()
    permission.mode.value = "auto"
    permission.need_exit_attachment = True
    permission.consume_exit_attachment.return_value = "退出附件"
    permission.get_reminder.return_value = "权限提醒"
    from services.tools import build_legacy_catalog
    tools = [build_legacy_catalog().require("web_search").to_schema()]

    result = prepare_tool_turn(
        core_tools=tools,
        discovered_names=set(),
        org_id="org-1",
        turn=1,
        messages=messages,
        tool_context=context,
        permission=permission,
    )

    assert result == tools
    assert [message["content"] for message in messages] == [
        "退出附件",
        "权限提醒",
    ]


@pytest.mark.asyncio
async def test_begin_and_apply_tool_results_preserve_protocol() -> None:
    calls = [
        {
            "id": "call-1",
            "name": "code_execute",
            "arguments": '{"code":"print(1)"}',
        }
    ]
    messages: list[dict] = []
    blocks: list[dict] = []
    websocket = MagicMock()
    websocket.send_to_task_or_user = AsyncMock()
    save_blocks = AsyncMock()

    start_times = await begin_tool_calls(
        completed_calls=calls,
        turn_text="处理中",
        turn=0,
        messages=messages,
        content_blocks=blocks,
        delivery=_delivery(),
        websocket=websocket,
        save_blocks=save_blocks,
    )
    image_urls = apply_tool_results(
        tool_results=[
            (
                calls[0],
                FileReadResult(
                    type="image",
                    text="图片",
                    image_url="https://cdn.test/image.png",
                ),
                False,
                "完成",
            )
        ],
        messages=messages,
        content_blocks=blocks,
        start_times=start_times,
        tool_context=MagicMock(build_context_prompt=lambda: None),
    )
    await asyncio.sleep(0)

    assert messages[0]["role"] == "assistant"
    assert messages[1] == {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": "图片",
    }
    assert blocks[0]["code"] == "print(1)"
    assert blocks[0]["status"] == "completed"
    assert blocks[0]["output"] == "完成"
    assert image_urls == ["https://cdn.test/image.png"]
    save_blocks.assert_awaited_once()


def test_append_tool_images_adds_multimodal_user_message() -> None:
    messages: list[dict] = []

    append_tool_images(messages, ["https://cdn.test/image.png"])

    assert messages[0]["role"] == "user"
    assert messages[0]["content"][1]["image_url"]["url"].endswith("image.png")


@pytest.mark.asyncio
async def test_push_emit_payloads_and_form_keep_delivery_order() -> None:
    blocks: list[dict] = []
    websocket = MagicMock()
    websocket.send_to_task_or_user = AsyncMock()
    save_blocks = AsyncMock()

    await push_emit_payloads(
        payloads=[
            {
                "kind": "image",
                "url": "https://cdn.test/image.png",
                "name": "image.png",
            }
        ],
        content_blocks=blocks,
        delivery=_delivery(),
        websocket=websocket,
        save_blocks=save_blocks,
    )
    hint = await push_form_block(
        form={
            "type": "form",
            "form_id": "form-1",
            "form_type": "confirmation",
            "title": "确认",
            "fields": [],
        },
        content_blocks=blocks,
        delivery=_delivery(),
        websocket=websocket,
        save_blocks=save_blocks,
    )
    await asyncio.sleep(0)

    assert [block["type"] for block in blocks] == ["image", "form"]
    assert hint == "请在上方表单中确认信息后点击提交。"
    assert save_blocks.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["wecom", "web"])
async def test_compact_tool_context_uses_source_budget(source: str) -> None:
    settings = SimpleNamespace(
        context_tool_keep_turns=2,
        context_tool_token_budget=100,
        context_history_token_budget=200,
        context_max_tokens=300,
        context_loop_summary_trigger=250,
        context_web_keep_user_turns=3,
        context_web_compact_trigger=400,
        context_web_max_tokens=500,
        context_web_tool_token_budget=150,
        context_web_history_token_budget=350,
    )
    with (
        patch("core.config.get_settings", return_value=settings),
        patch(
            "services.handlers.context_compressor.compact_stale_tool_results"
        ) as compact_wecom,
        patch(
            "services.handlers.context_compressor.compact_stale_by_user_turns"
        ) as compact_web,
        patch(
            "services.handlers.context_compressor.enforce_tool_budget"
        ),
        patch(
            "services.handlers.context_compressor.enforce_history_budget_sync"
        ),
        patch(
            "services.handlers.context_compressor.compact_loop_with_summary",
            new_callable=AsyncMock,
        ),
    ):
        await compact_tool_context(
            messages=[],
            conversation_source=source,
            turn=3,
        )

    if source == "wecom":
        compact_wecom.assert_called_once()
        compact_web.assert_not_called()
    else:
        compact_web.assert_called_once()
        compact_wecom.assert_not_called()


@pytest.mark.parametrize(('outcome', 'expected'), [
    ('accepted', '本轮首次提交并获得新受理回执'),
    ('replay', '本轮返回已有任务的受理回执，没有新建视频任务'),
])
def test_video_receipt_origin_is_visible_to_the_model(outcome, expected):
    from services.agent.agent_result import AgentResult
    from services.handlers.tool_loop_context import ToolLoopContext

    result = AgentResult('视频任务已受理', metadata={
        'accepted': True, 'outcome': outcome, 'task_id': 'video-1',
    })
    messages = []
    apply_tool_results(
        tool_results=[({'id': 'call-1', 'name': 'generate_video'}, result, False, result.summary)],
        messages=messages, content_blocks=[], start_times={}, tool_context=ToolLoopContext(),
    )
    assert len(messages) == 1
    assert messages[0]['tool_call_id'] == 'call-1'
    assert expected in str(messages[0]['content'])


@pytest.mark.parametrize('mode', ['all', 'subset', 'expired', 'changed', 'removed'])
async def test_workspace_results_project_per_item_without_touching_upload(monkeypatch, tmp_path, mode):
    from copy import deepcopy
    from pathlib import Path
    from core.config import get_settings
    from services.agent.file_tool_mixin import FileToolMixin
    from services.file_executor import FileExecutor
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule, project_workspace_receipts

    monkeypatch.setattr(get_settings(), 'file_workspace_root', str(tmp_path))
    files = FileExecutor(str(tmp_path), 'u', None)
    root = Path(files.workspace_root)
    (root / 'hit-dir').mkdir()
    (root / 'hit-private').mkdir()
    for name in ('hit-public.csv', 'hit-private.csv', 'photo.png'):
        (root / name).write_bytes(b'data')
    owner = FileToolMixin()
    owner.conversation_id = "fixture-session"
    owner.user_id = owner.workspace_user_id = 'u'
    owner.org_id = None
    owner.conversation_id = 'local'
    url = 'https://invalid.example/photo.png'
    monkeypatch.setattr(files, 'get_cdn_url', lambda _: url)
    photo = await owner._describe_single_file(files, str(root / 'photo.png'))
    listing = await owner._search_files(files, {'keyword': 'hit'})
    assert 'hit-private.csv' in listing.summary and 'hit-private' in listing.summary
    upload = {'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': url}}]}
    messages = [deepcopy(upload)]
    calls = [dict(id=k, name='file_search') for k in ('one', 'two')]
    blocks = [dict(type='tool_step', tool_name=c['name'], tool_call_id=c['id']) for c in calls]
    images = {}
    urls = apply_tool_results(
        tool_results=[(calls[0], photo, False, photo.text), (calls[1], listing, False, listing.summary)],
        messages=messages, content_blocks=blocks, start_times={}, image_sources=images,
        tool_context=MagicMock(build_context_prompt=lambda: None))
    append_tool_images(messages, urls, image_sources=images)
    assert urls == [url]
    if mode == 'changed':
        (root / 'photo.png').write_bytes(b'changed')
        (root / 'hit-private' / 'new.txt').write_text('changed')
    if mode == 'removed':
        (root / 'hit-private').rmdir()
    rule = ResourceRule(('list',), paths=('hit-public.csv', 'hit-dir/child')) if mode == 'subset' else ResourceRule(
        ('list',), directories=('.',))
    context = SimpleNamespace(org_id=None, workspace_owner_id='u', context_scope='user',
        resource_access=ResourceAccessBoundary((rule,), 'test', True, expires_at=1 if mode == 'expired' else None).as_dict())
    for wire in (False, True):
        projected, steps = deepcopy(messages), deepcopy(blocks)
        projected, steps = project_workspace_receipts(context, projected, steps, wire=wire)
        assert projected[0] == upload
        assert (url in str(projected[1:])) == (mode in ('all', 'removed'))
        for value in (projected, steps):
            assert ('hit-public.csv' in str(value)) == (mode != 'expired')
            assert ('hit-dir' in str(value)) == (mode != 'expired')
            assert ('hit-private.csv' in str(value)) == (mode in ('all', 'changed', 'removed'))
            assert ('[目录] hit-private' in str(value)) == (mode == 'all')
        if wire:
            assert '_workspace_' not in str(projected)
        else:
            context2 = SimpleNamespace(**vars(context))
            context2.resource_access = ResourceAccessBoundary().as_dict()
            _, steps = project_workspace_receipts(context2, [], steps)
            assert 'hit-' not in str(steps) and 'photo.png' not in str(steps)
    assert url in str(messages[1:]) and 'hit-private.csv' in str(blocks)


@pytest.mark.parametrize("granted", [True, False])
@pytest.mark.parametrize("action,isolated", [("browse", False), ("read", True), ("read", False), ("kernel", False)])
async def test_workspace_receipt_progress_after_persistent_replay(tmp_path, monkeypatch, granted, action, isolated):
    from pathlib import Path
    from core.config import get_settings
    from services.agent.agent_result import AgentResult
    from services.file_executor import FileExecutor
    from services.file_resources import FileReferenceCodec, file_version
    from services.handlers.chat_tool_result_mixin import ChatToolResultMixin, ToolResultContext
    from services.tools import ToolCall, ToolResult
    from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
    from services.file_resources import directory_version
    from services.tools.result_payload import encode_result, restore_result
    from tests.tool_runtime_support import MockHandlerExecutor

    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    executor = MockHandlerExecutor(agent_domain="general", task_id="task")
    runtime = executor.tool_runtime
    context = runtime.context("call")
    root = Path(FileExecutor(str(tmp_path), context.workspace_owner_id, context.org_id).workspace_root)
    path = root / "restricted"
    if action == "browse":
        path.mkdir()
        version = directory_version(path)
        call = ToolCall("call", "file_search", {"keyword": "res"})
    else:
        path.write_text("private")
        version = file_version(path)
        if action == "kernel":
            call = ToolCall("call", "code_execute", {"code": "print(42)", "description": "核对"})
            action = "read"
        else:
            # A saved result from the retired tool must still respect its original scope.
            call = ToolCall("call", "file_analyze", {"path": path.name})
    codec = FileReferenceCodec(org_id=context.org_id, owner_id=context.workspace_owner_id, scope=context.context_scope)
    ref = codec.issue(path.name, version)
    raw = AgentResult(summary="restricted", status="success", metadata={"workspace_sources": {action: [ref]}})
    if isolated:
        raw.metadata['isolated_file_analysis'] = True
    decision = runtime.policy.decide(call.name, context, call.arguments)
    binding = dict(call=call, context=context, decision=decision)
    stored = encode_result(ToolResult.wrap(raw, **binding))
    envelope = restore_result(stored, **binding)
    rule = ResourceRule(("read", "list"), paths=(path.name if granted else "other",))
    scope = SimpleNamespace(org_id=context.org_id, workspace_owner_id=context.workspace_owner_id,
                            context_scope=context.context_scope,
                            resource_access=ResourceAccessBoundary((rule,), "test", True).as_dict())
    sink = SimpleNamespace(on_tool_result=AsyncMock())
    handler = SimpleNamespace(_execution_sink=sink, _push_tool_step_update=AsyncMock(), _emit_tool_audit=MagicMock())
    ctx = ToolResultContext("task", "conv", "msg", context.actor_user_id, call.name, "call", 0, {}, 1, scope)
    await ChatToolResultMixin._process_tool_result(handler, {"id": "call", "name": call.name}, envelope, ctx)
    visible = granted and (action == 'browse' or isolated)
    assert ("restricted" in sink.on_tool_result.await_args.kwargs["summary"]) == visible
    assert ("restricted" in handler._push_tool_step_update.await_args.kwargs["output"]) == visible
    assert restore_result(stored, **binding).display["text"] == "restricted"


def test_handoff_without_a_result_keeps_the_control_receipt():
    from services.tools.resource_access import project_workspace_receipts

    messages = [
        {"role": "assistant", "tool_calls": [{"id": "lookup", "function": {"name": "file_search"}}]},
        {"role": "tool", "tool_call_id": "lookup", "content": '{"ok":false,"status":"pending_handoff"}'},
    ]
    pending, _ = project_workspace_receipts(None, messages, [])
    assert pending == messages
    completed = dict(type="tool_step", tool_name="file_search", tool_call_id="lookup",
                     output="未核实内容", status="completed")
    _, public = project_workspace_receipts(None, [], [completed], wire=True)
    assert "未核实内容" not in public[0]["output"]


async def workspace_search_fixture(prepared, tmp_path, monkeypatch, keyword):
    """Use the same signed file and workspace identity at search and delivery."""
    from dataclasses import replace
    from pathlib import Path
    from core.config import get_settings
    from services.agent.file_tool_mixin import FileToolMixin
    from services.file_executor import FileExecutor
    from services.tools.resource_access import resource_boundary

    monkeypatch.setattr(get_settings(), "file_workspace_root", str(tmp_path))
    ctx = prepared.execution_context
    owner = FileToolMixin()
    owner.conversation_id = "fixture-session"
    owner.user_id, owner.workspace_user_id = ctx.actor_user_id, ctx.workspace_owner_id
    owner.org_id, owner.context_scope = ctx.org_id, ctx.context_scope
    files = FileExecutor(str(tmp_path), owner.workspace_user_id, owner.org_id)
    (Path(files.workspace_root) / f"{keyword}.txt").write_text("fixture")
    prepared.execution_context = replace(ctx, resource_access=resource_boundary(owner).as_dict())
    result = await owner._search_files(files, {"keyword": keyword})
    assert result.status == "success" and result.metadata["workspace_sources"]["list"]
    return result
