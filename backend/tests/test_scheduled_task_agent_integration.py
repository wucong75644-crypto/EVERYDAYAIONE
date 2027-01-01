"""ScheduledTaskAgent execute() 完整流程集成测试

mock LLM adapter / ToolExecutor / phase_tools，测试：
- 单轮直接回复（无工具调用）
- 多轮工具调用（erp_agent → code_execute → 最终结果）
- 循环检测（连续 3 次相同调用）
- Token 预算超限
- 时间预算超限
- 上下文超限恢复
- 异常路径（adapter 抛错）
- 文件提取（沙盒输出 [FILE] 标记）
"""
from __future__ import annotations
import sys
from pathlib import Path

backend_dir = Path(__file__).parent.parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from tests.tool_runtime_support import sampled_attempt
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from dataclasses import dataclass
from typing import List, Optional

from services.agent.scheduled_task_agent import (
    ScheduledTaskAgent,
    ScheduledTaskResult,
    MAX_SCHEDULED_TURNS,
)
from services.agent.agent_result import AgentResult
from tests.tool_runtime_support import MockHandlerExecutor
from services.agent.tool_output import ColumnMeta, OutputFormat


# ════════════════════════════════════════════════════════
# Fake LLM Chunk / Adapter
# ════════════════════════════════════════════════════════

@dataclass
class FakeToolCallDelta:
    index: int
    id: str = ""
    name: str = ""
    arguments_delta: str = ""


@dataclass
class FakeChunk:
    attempt_context: object = None
    content: Optional[str] = None
    tool_calls: Optional[List[FakeToolCallDelta]] = None
    prompt_tokens: int = 0
    completion_tokens: int = 0


class FakeAdapter:
    """模拟 LLM adapter

    用一个 turns 列表控制每轮返回什么：
    [
        {"text": "完成了销售日报", "tool_calls": []},  # 直接最终回复
        {"text": "我需要查数据", "tool_calls": [{"id": "c1", "name": "erp_agent", "args": '{"q":"销售"}'}]},
    ]
    """
    def __init__(self, turns: list):
        self.turns = turns
        self.call_count = 0
        self.closed = False

    async def close(self):
        self.closed = True

    async def stream_chat(self, messages=None, tools=None, temperature=None, **kwargs):
        attempt = sampled_attempt(tools)
        if self.call_count >= len(self.turns):
            # 默认直接结束
            yield FakeChunk(attempt_context=attempt, content="默认结束", prompt_tokens=10, completion_tokens=5)
            return

        turn = self.turns[self.call_count]
        self.call_count += 1

        if turn.get("text"):
            yield FakeChunk(attempt_context=attempt, content=turn["text"])

        for tc in turn.get("tool_calls", []):
            yield FakeChunk(attempt_context=attempt, tool_calls=[
                FakeToolCallDelta(
                    index=0,
                    id=tc["id"],
                    name=tc["name"],
                    arguments_delta=tc["args"],
                )
            ])

        yield FakeChunk(attempt_context=attempt,
            prompt_tokens=turn.get("prompt_tokens", 100),
            completion_tokens=turn.get("completion_tokens", 50),
        )


class FakeToolExecutor(MockHandlerExecutor):
    """模拟 ToolExecutor"""
    def __init__(self, results: dict | None = None):
        super().__init__(user_id="user_zhangsan", org_id="org_lanchuang",
                         conversation_id="scheduled_production_task_int_001", agent_domain="general",
                         task_id="task_int_001", execution_mode="scheduled",
                         allowed_tool_names={"erp_agent", "code_execute"},
                         tool_policy_snapshot={"version": 1, "allowed_tools": ["erp_agent", "code_execute"]})
        self.resource_access_boundary = ScheduledTaskAgent(self.db, make_task())._file_boundary()
        self.handler.side_effect = self._mock_handler
        self.results = results or {}
        self.calls: list = []

    async def _mock_handler(self, tool_name: str, args: dict) -> str:
        self.calls.append((tool_name, args))
        if tool_name in self.results:
            r = self.results[tool_name]
            if isinstance(r, Exception):
                raise r
            return r
        return f"[mock {tool_name} result]"


# ════════════════════════════════════════════════════════
# Helpers
# ════════════════════════════════════════════════════════

def make_task(**overrides) -> dict:
    base = {
        "id": "task_int_001",
        "user_id": "user_zhangsan",
        "org_id": "org_lanchuang",
        "name": "测试任务",
        "prompt": "查询昨日销售数据",
        "cron_expr": "0 9 * * *",
        "timezone": "Asia/Shanghai",
        "push_target": {"type": "wecom_group", "chatid": "x"},
        "template_file": None,
        "max_credits": 10,
        "retry_count": 1,
        "timeout_sec": 180,
        "last_summary": None,
        "run_count": 0,
        "consecutive_failures": 0,
        # 集成测试验证已通过预检的执行循环；无策略历史任务的拒绝行为由
        # test_scheduled_task_agent.py 单独覆盖。
        "execution_policy": {"version": 1, "allowed_tools": ["erp_agent", "code_execute"]},
    }
    base.update(overrides)
    return base


def patch_agent_dependencies(adapter: FakeAdapter, executor: FakeToolExecutor):
    """patch ScheduledTaskAgent.execute 依赖的 4 个 import"""
    return [
        patch(
            "config.phase_tools.build_domain_tools",
            return_value=[],
        ),
        patch(
            "services.adapters.factory.create_chat_adapter",
            return_value=adapter,
        ),
        patch(
            "services.agent.tool_executor.ToolExecutor",
            return_value=executor,
        ),
    ]


# ════════════════════════════════════════════════════════
# 测试
# ════════════════════════════════════════════════════════

class TestExecuteHappyPath:

    @pytest.mark.asyncio
    async def test_single_turn_direct_reply(self):
        """资料充分的解释任务仅需一轮"""
        adapter = FakeAdapter([
            {"text": "昨日销售总额 12.5 万元", "tool_calls": []},
        ])
        executor = FakeToolExecutor()

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task(prompt="用一句话复述昨日销售总额 12.5 万元"))
            result = await agent.execute()

        assert result.status == "success"
        assert adapter.call_count == 1
        executor.handler.assert_not_awaited()
        assert "12.5 万" in result.text
        assert result.tools_called == []
        assert result.tokens_used > 0
        assert adapter.closed is True

    @pytest.mark.asyncio
    async def test_multi_turn_tool_calling(self):
        """多轮工具调用：先调 erp_agent，再合成最终回复"""
        adapter = FakeAdapter([
            # 第 1 轮：调 erp_agent
            {
                "text": "",
                "tool_calls": [{"id": "c1", "name": "erp_agent", "args": '{"query":"销售"}'}],
            },
            # 第 2 轮：基于工具结果合成最终回复
            {"text": "昨日销售: A店 5万, B店 7万", "tool_calls": []},
        ])
        executor = FakeToolExecutor(results={
            "erp_agent": "A店 5万, B店 7万",
        })

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.status == "success"
        assert "A店" in result.text
        assert result.tools_called == ["erp_agent"]
        assert result.turns_used == 2
        assert executor.calls[0][0] == "erp_agent"

    @pytest.mark.asyncio
    async def test_text_marker_is_not_a_verified_file(self):
        """A model-visible marker cannot substitute for a host receipt."""
        sandbox_output = (
            "已生成文件\n"
            '[EMIT]{"kind":"file","path":"下载/销售日报.xlsx",'
            '"name":"销售日报.xlsx","label":"销售日报.xlsx","size":12345}[/EMIT]'
        )
        code_args = '{"code": "import pandas", "description": "生成日报"}'
        adapter = FakeAdapter([
            {
                "text": "",
                "tool_calls": [{"id": "c1", "name": "code_execute", "args": code_args}],
            },
            {"text": "已生成文件 📎 文件: 销售日报.xlsx", "tool_calls": []},
        ])
        executor = FakeToolExecutor(results={"code_execute": sandbox_output})

        with patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.status == "error"
        assert "loop_stopped:wrap_up_failure" in result.completion_gate["reasons"]
        assert not result.files and not result.content_blocks
        assert len(executor.calls) == 1
        assert "销售日报" in result.text

    @pytest.mark.asyncio
    async def test_agent_result_table_reaches_scheduled_content_blocks(self):
        """ToolLoopExecutor 的统一收集器应把 AgentResult(TABLE) 接入定时结果。"""
        adapter = FakeAdapter([
            {
                "text": "",
                "tool_calls": [{
                    "id": "c1", "name": "erp_agent", "args": '{"query":"订单"}',
                }],
            },
            {"text": "订单统计完成", "tool_calls": []},
        ])
        executor = FakeToolExecutor(results={
            "erp_agent": AgentResult(
                summary="订单统计",
                format=OutputFormat.TABLE,
                columns=[ColumnMeta("platform", "text", "平台")],
                data=[{"platform": "京东"}],
            ),
        })

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):
            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.status == "success"
        assert result.content_blocks == [{
            "type": "table",
            "title": "",
            "columns": ["平台"],
            "rows": [{"平台": "京东"}],
            "truncated": False,
        }]


class TestExecuteSafetyGuards:

    @pytest.mark.asyncio
    async def test_loop_detection_breaks_after_3_same_calls(self):
        """连续 3 次相同工具调用 → 中止循环"""
        adapter = FakeAdapter([
            {"text": "", "tool_calls": [{"id": f"c{i}", "name": "erp_agent", "args": args}]}
            for i, args in enumerate(['{"task":"销售"}', '{ "task": "销售" }',
                                      '{"task": "销售"}', '{"task":"销售"}'])
        ])
        executor = FakeToolExecutor(results={"erp_agent": "结果"})

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        # 循环检测：3 次后中止
        # adapter.call_count 应该 ≤ 4（3 轮工具 + 最多 1 次 wrap_up 合成）
        assert adapter.call_count <= 4
        # 没有形成最终结论时不能把原始工具结果伪装成成功，以免错误投递、计费。
        assert result.status == "error"
        assert result.error_message == "loop_detected"

    @pytest.mark.asyncio
    async def test_max_turns_breaks_loop(self):
        """预算预留轮次用于无工具最终合成，而不是丢弃已完成工具结果。"""
        # 构造一直调工具但每次都不同的场景，绕过循环检测
        turns = [
            {
                "text": "",
                "tool_calls": [{
                    "id": f"c{i}",
                    "name": "erp_agent",
                    "args": f'{{"task":"q{i}"}}',
                }],
            }
            for i in range(MAX_SCHEDULED_TURNS - 1)
        ]
        turns.append({"text": "预算收口后的最终报告", "tool_calls": []})
        adapter = FakeAdapter(turns)
        executor = FakeToolExecutor(results={"erp_agent": "结果"})

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.status == "success"
        assert result.completion_gate["passed"] is True
        assert result.is_truncated is False
        assert "预算收口后的最终报告" in result.text
        assert result.turns_used <= MAX_SCHEDULED_TURNS
        assert adapter.call_count == MAX_SCHEDULED_TURNS

    @pytest.mark.asyncio
    async def test_tool_exception_handled(self):
        """实际执行后结果未知，即使模型生成了说明也不能当作成功。"""
        adapter = FakeAdapter([
            {
                "text": "",
                "tool_calls": [{"id": "c1", "name": "erp_agent", "args": '{"task":"销售"}'}],
            },
            {"text": "已知 ERP 出错，无法生成报告", "tool_calls": []},
        ])
        executor = FakeToolExecutor(results={
            "erp_agent": RuntimeError("ERP 接口超时"),
        })

        with patch("services.agent.tool_audit.record_tool_audit", new_callable=AsyncMock) as audit, \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.status == "error"
        audit.assert_called_once()
        entry = audit.call_args.args[1]
        assert entry.tool_name == "erp_agent" and entry.execution["status"] == "uncertain"
        assert "loop_stopped:wrap_up_failure" in result.completion_gate["reasons"]
        assert result.error_message and "execution=" not in result.error_message
        assert len(executor.calls) == 1
        assert result.tools_called == ["erp_agent"]

    @pytest.mark.asyncio
    async def test_invalid_json_args_handled(self):
        """工具参数 JSON 错误 → 不崩溃"""
        adapter = FakeAdapter([
            {
                "text": "",
                "tool_calls": [{"id": "c1", "name": "erp_agent", "args": "not-json"}],
            },
            {"text": "参数错误已记录", "tool_calls": []},
        ])
        executor = FakeToolExecutor()

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        # JSON 错误不应该让 Agent 崩溃
        assert result.status == "success"
        # executor 不应该被调用（因为 JSON 解析失败）
        assert len(executor.calls) == 0
        assert result.tools_called == []
        assert result.text == "参数错误已记录"
        assert adapter.call_count == 2


class TestExecuteErrorPaths:

    @pytest.mark.asyncio
    async def test_adapter_creation_fails(self):
        """create_chat_adapter 抛异常 → status=error"""
        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch(
                 "services.adapters.factory.create_chat_adapter",
                 side_effect=RuntimeError("API key 失效"),
             ):
            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.status == "error"
        assert "API key" in result.error_message

    @pytest.mark.asyncio
    async def test_stream_chat_raises_propagates_to_error(self):
        """adapter.stream_chat 在循环中抛非上下文异常 → status=error"""
        class CrashAdapter:
            closed = False
            async def close(self): self.closed = True
            async def stream_chat(self, **kwargs):
                # 必须 yield 一次让它变成 async generator
                if False:
                    yield None
                raise RuntimeError("LLM 服务不可用")

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch(
                 "services.adapters.factory.create_chat_adapter",
                 return_value=CrashAdapter(),
             ), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=FakeToolExecutor()):
            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.status == "error"
        assert "LLM" in result.error_message or "服务" in result.error_message


class TestSummaryGeneration:

    @pytest.mark.asyncio
    async def test_short_text_uses_text_as_summary(self):
        """text 短于 500 字 → summary == text，不调 LLM 生成摘要"""
        adapter = FakeAdapter([
            {"text": "短文本结果", "tool_calls": []},
        ])
        executor = FakeToolExecutor()

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.summary == result.text

    @pytest.mark.asyncio
    async def test_long_text_triggers_summary_call(self):
        """text 超过 500 字 → 调用 LLM 生成摘要"""
        long_text = "数据" * 300  # 600 字
        adapter = FakeAdapter([
            {"text": long_text, "tool_calls": []},
            # 第2次调用是 _generate_summary
            {"text": "200 字摘要", "tool_calls": []},
        ])
        executor = FakeToolExecutor()

        with patch("config.phase_tools.build_domain_tools", return_value=[]), \
             patch("services.adapters.factory.create_chat_adapter", return_value=adapter), \
             patch("services.agent.tool_executor.ToolExecutor", return_value=executor):

            agent = ScheduledTaskAgent(MagicMock(), make_task())
            result = await agent.execute()

        assert result.summary == "200 字摘要"
        assert len(result.text) > 500


class TestTemplatePreparation:

    @pytest.mark.asyncio
    async def test_template_message_injected(self):
        """有 template_file 时，user message 包含模板提示"""
        task = make_task(template_file={
            "path": "uploads/tpl.xlsx",
            "name": "销售模板.xlsx",
            "url": "https://cdn.x.com/tpl.xlsx",
        })
        agent = ScheduledTaskAgent(MagicMock(), task)
        from pathlib import Path
        from types import SimpleNamespace
        assert "staging/" not in agent._build_light_context()[-1]["content"]
        messages = agent._build_light_context(template=SimpleNamespace(staged=Path("销售模板.xlsx")))

        user_msg = messages[-1]["content"]
        assert "模板文件" in user_msg
        assert "销售模板.xlsx" in user_msg
        assert "按模板格式" in user_msg and "下载/x.xlsx" not in user_msg


def test_context_overflow_recovery_preserves_user_turn_once():
    from services.agent.loop_types import LoopConfig, LoopStrategy
    from services.agent.tool_loop_executor import ToolLoopExecutor

    loop = ToolLoopExecutor(None, None, [], LoopConfig(4, 32000, 10), LoopStrategy())
    messages = [{"role": "user", "content": "仅查看原任务，不重新提交"}]
    error = RuntimeError("maximum context length")
    assert loop._try_recover_from_context_error(error, messages, False, 0)
    assert not loop._try_recover_from_context_error(error, messages, True, 1)
    assert [m["role"] for m in messages] == ["user", "system"]
    assert messages[0]["content"] == "仅查看原任务，不重新提交"


@pytest.mark.parametrize("count", [1, 10, 15])
async def test_recovery_compression(count):
    from types import SimpleNamespace
    from services.agent.loop_types import LoopConfig, LoopStrategy
    from services.agent.tool_loop_executor import ToolLoopExecutor
    from services.handlers.context_compressor import estimate_tokens

    agent = ScheduledTaskAgent(MagicMock(), make_task(prompt='原始限定Z9只检查原单，不重新提交'))
    messages = agent._build_light_context()
    loop = ToolLoopExecutor(None, None, [], LoopConfig(20, 50000, 10), LoopStrategy())
    for i in range(count):
        messages.extend([{'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': str(i), 'type': 'function', 'function': {'name': 'operation', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': str(i),
             'content': ('已受理 order-Z9，结果未知' if i == 0 else '查询') + '甲' * 7000}])
    original = estimate_tokens(messages)
    assert await loop._pre_turn_checks(0, 0, SimpleNamespace(messages=messages, budget=None))
    before = estimate_tokens(messages)
    assert before <= 35000 and (before == original) == (count < 15)
    error = RuntimeError('maximum context length')
    assert loop._try_recover_from_context_error(error, messages, False, 0)
    assert not loop._try_recover_from_context_error(error, messages, True, 1)
    assert estimate_tokens(messages) <= 25000
    assert [m['content'] for m in messages if m['role'] == 'user'] == [
        m['content'] for m in agent._build_light_context() if m['role'] == 'user']
    tools = [m for m in messages if m['role'] == 'tool']
    assert '已受理 order-Z9，结果未知' in tools[0]['content']
    assert [m['tool_call_id'] for m in tools] == [str(i) for i in range(count)]
    assert [m['tool_calls'][0]['id'] for m in messages if m['role'] == 'assistant'] == [str(i) for i in range(count)]


async def test_recovery_compression_never_archives_the_goal_to_fit():
    from types import SimpleNamespace
    from services.agent.loop_types import LoopConfig, LoopStrategy
    from services.agent.tool_loop_executor import ToolLoopExecutor

    loop = ToolLoopExecutor(None, None, [], LoopConfig(4, 1000, 10), LoopStrategy())
    messages = [{"role": "user", "content": "仅核对原单" * 1000}]
    with pytest.raises(RuntimeError, match="SCHEDULED_CONTEXT_BUDGET_EXCEEDED"):
        await loop._pre_turn_checks(0, 0, SimpleNamespace(messages=messages, budget=None))
    assert not loop._try_recover_from_context_error(RuntimeError("context length"), messages, False, 0)
    assert messages == [{"role": "user", "content": "仅核对原单" * 1000}]


@pytest.mark.parametrize("active", [True, False])
async def test_scheduled_compression_retains_file_receipt_and_goal(active):
    import json
    from copy import deepcopy
    from services.adapters.types import StreamChunk, ToolCallDelta
    from services.sandbox.executor import _append_emit_hints

    goal = "只核对原单，不重新提交"
    agent = ScheduledTaskAgent(MagicMock(), make_task(
        prompt=goal, execution_policy={"version": 1, "allowed_tools": ["code_execute"]}))
    executor = FakeToolExecutor()
    history = []

    async def produce(name, args):
        assert name == "code_execute"
        first = not executor.calls
        executor.calls.append((name, args))
        files = [{"kind": "file", "name": "销售.xlsx", "label": "销售.xlsx",
                  "size": 12345, "path": "下载/销售.xlsx"}] if first else []
        head = "共 318 条记录。" + "行1\n" * 90 + "order-Z9，结果未知。" if first else "查询"
        summary = _append_emit_hints(head + "甲" * (7850 if active else 6990), files)
        return AgentResult(summary=summary, status="success", emit_payloads=files)

    executor.handler.side_effect = produce

    class Adapter:
        async def close(self):
            pass

        async def stream_chat(self, messages, **kwargs):
            from services.model_tool_offer import sdk_offer
            sdk_offer(kwargs, 'fixture')
            i = len(history)
            history.append(deepcopy(messages))
            if i < 10:
                code = f"print({i})" + ("\n#" + "e" * 1030 if active else "")
                args = json.dumps({"code": code, "description": "读取"}, ensure_ascii=False)
                yield StreamChunk(tool_calls=[ToolCallDelta(0, f"id-{i}", "code_execute", args)],
                                  finish_reason="tool_calls")
            elif i == 10 and not active:
                raise RuntimeError("maximum context length")
            else:
                yield StreamChunk(content="结束", finish_reason="stop", prompt_tokens=100, completion_tokens=8)

    with (patch("services.adapters.factory.create_chat_adapter", return_value=Adapter()),
          patch("services.agent.tool_executor.ToolExecutor", return_value=executor),
          patch("services.agent.tool_audit.record_tool_audit", new=AsyncMock())):
        result = await agent.execute()
    assert len(executor.calls) == 10 and len(result.files) == 1 and len(history) == (11 if active else 12)
    assert all("_retain_receipt" not in m for messages in history for m in messages)
    assert any(goal in m["content"] for m in history[-1] if m["role"] == "user")
    receipts = [m for m in history[-1] if m["role"] == "tool"]
    assert len(receipts) == 10 and "销售.xlsx" in receipts[0]["content"] and "order-Z9" in receipts[0]["content"]
    assert any(len(m["content"]) < 1000 for m in receipts[1:])
