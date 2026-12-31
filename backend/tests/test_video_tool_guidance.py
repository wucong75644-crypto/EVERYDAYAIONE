"""Video instructions must match the input contract and the actual model receipts."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.handlers.chat.content_tools import model_tools
from services.media_tool_executor import MediaToolMixin
from services.task_execution.contracts import TaskState
from services.tools.catalog import build_capability_catalog
from services.tools.model_contracts import offered_argument_error, project_model_tool


def test_video_guidance_matches_each_offered_input():
    tool = build_capability_catalog().require("generate_video").to_schema()
    direct = project_model_tool(tool)["function"]
    text = direct["description"]
    assert "10 秒" in text and "不支持" in text and "指定素材" in text and "修改已有片段" in text
    assert "受理" in text and "重复提交" in text
    assert all(word not in text for word in ("task_id", "预计等待", "分钟", "自动展示"))
    assert set(direct["parameters"]["properties"]) == {"prompt"}
    assert not offered_argument_error("generate_video", {"prompt": "树影移动"}, direct["parameters"])
    for invalid in ({"prompt": " "}, {"prompt": "树影移动", "references": ["source"]}):
        assert offered_argument_error("generate_video", invalid, direct["parameters"])

    saved = model_tools([tool])[0]["function"]
    assert set(saved["parameters"]["properties"]) == {"content_source"}
    assert "仅接受文字脚本" in saved["description"]
    assert "content_source" in saved["description"]


@pytest.mark.asyncio
async def test_video_acceptance_and_completed_url_are_distinct(monkeypatch):
    owner = MediaToolMixin()
    owner._task_execution_state = Mock(spec=TaskState, image_binding_version=3)
    accept = AsyncMock(return_value={"task_id": "private-job", "submission_state": "accepted"})
    monkeypatch.setattr("services.task_execution.video_operations.accept", accept)
    args = {"prompt": "树影移动"}
    accepted = await owner._generate_video(args)
    accept.assert_awaited_once_with(owner, args)
    assert accepted.metadata["accepted"] and not accepted.metadata["completed"]
    assert accepted.metadata["task_id"] == "private-job"
    for text in (accepted.to_message_content()[0]["text"], accepted.to_tool_content()):
        assert "已受理" in text and "private-job" not in text and "分钟" not in text

    owner._task_execution_state = None
    owner.user_id, owner.org_id = "test", None
    owner._lock_credits = Mock(return_value="test-tx")
    owner._confirm_deduct = Mock()
    adapter = AsyncMock()
    url = "https://example.invalid/clip.mp4"
    adapter.generate.return_value = SimpleNamespace(video_url=url)
    monkeypatch.setattr("services.adapters.factory.create_video_adapter", lambda _: adapter)
    completed = await owner._generate_video(args)
    assert adapter.generate.await_args.kwargs["duration_seconds"] == 10
    for text in (completed.to_message_content()[0]["text"], completed.to_tool_content()):
        assert url in text and "已生成" in text


def test_video_discovery_preserves_supported_queries_without_matching_limitations():
    from services.tools.catalog import build_tool_catalog
    from tests.test_discovery_rank_21 import names

    registry = build_tool_catalog()
    for query in ("生成短视频", "生成视频", "短片"):
        assert "generate_video" in names(registry, query), query
    for query in ("视频剪辑", "剪辑视频", "参考视频", "编辑已有视频", "视频编辑",
                  "视频剪辑工具", "视频剪辑生成", "参考视频生成", "生成参考视频"):
        assert "generate_video" not in names(registry, query), query
    assert names(registry, "参考图片") == ["generate_image"]


def test_direct_video_guidance_describes_native_workspace_and_configured_limit():
    from config.kie_models import get_model_config
    from services.task_execution.video_operations import CHAT_VIDEO_MODEL_ID

    tool = build_capability_catalog().require("generate_video").to_schema()
    direct = project_model_tool(tool)["function"]
    limit = get_model_config(CHAT_VIDEO_MODEL_ID)["max_prompt_length"]
    assert "本人工作区" in direct["description"]
    assert f"{limit} 个字符" in direct["parameters"]["properties"]["prompt"]["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, hint", [
    ("VIDEO_PROMPT_REQUIRED", "非空"),
    ("VIDEO_PROMPT_TOO_LONG", "2500 个字符"),
    ("VIDEO_CONTEXT_NOT_ADAPTED", "本人工作区"),
    ("VIDEO_DEFAULT_MODEL_UNAVAILABLE", "暂不可用"),
    ("internal-sentinel", "未受理"),
])
async def test_video_rejection_preserves_only_public_reasons(monkeypatch, reason, hint):
    from services.task_execution import video_operations
    from services.tools.business_facts import agent_facts

    owner = MediaToolMixin()
    owner._task_execution_state = Mock(spec=TaskState, image_binding_version=3)
    accept = AsyncMock(side_effect=video_operations.VideoNotAccepted(reason))
    monkeypatch.setattr(video_operations, "accept", accept)
    args = {"prompt": "原文" * 1300}
    result = await owner._generate_video(args)
    accept.assert_awaited_once_with(owner, args)
    assert args["prompt"] == "原文" * 1300
    assert not result.metadata["accepted"] and not result.metadata["completed"]
    assert agent_facts(result)["submission_state"] == "not_accepted"
    assert agent_facts(result)["business_status"] == "error"
    assert result.error_message == (reason if reason.startswith("VIDEO_") else "VIDEO_NOT_ACCEPTED")
    for text in (result.to_message_content()[0]["text"], result.to_tool_content()):
        assert "未受理" in text and hint in text
        assert "internal-sentinel" not in text and "原文原文" not in text


@pytest.mark.asyncio
async def test_video_unconfirmed_is_not_a_rejection(monkeypatch):
    from services.task_execution.contracts import TaskError

    owner = MediaToolMixin()
    owner._task_execution_state = Mock(spec=TaskState, image_binding_version=3)
    accept = AsyncMock(side_effect=TaskError("VIDEO_ACCEPTANCE_UNCONFIRMED"))
    monkeypatch.setattr("services.task_execution.video_operations.accept", accept)
    with pytest.raises(TaskError, match="VIDEO_ACCEPTANCE_UNCONFIRMED"):
        await owner._generate_video({"prompt": "云朵移动"})
    accept.assert_awaited_once()
