"""
KernelManager 进程池管理器测试

验证：
  - Kernel 创建/复用/销毁
  - 变量跨调用保留（通过 KernelManager 接口）
  - 最大 Kernel 数限制及忙时拒绝
  - 空闲超时回收
  - 超龄强制回收
  - 崩溃检测 + 自动重建
  - 并发请求串行化
  - 优雅关闭
"""

import asyncio
import os
import shutil
import tempfile

import pytest

from tests.kernel_fixtures import empty_kernel_manager, kernel_dependencies, km  # noqa: F401

from services.sandbox.kernel_manager import KernelManager


@pytest.fixture
def temp_dirs():
    """创建临时目录，测试后清理"""
    dirs = []

    def _make():
        ws = tempfile.mkdtemp(prefix="km_test_ws_")
        st = tempfile.mkdtemp(prefix="km_test_st_")
        out = tempfile.mkdtemp(prefix="km_test_out_")
        dirs.append((ws, st, out))
        return ws, st, out

    yield _make

    for ws, st, out in dirs:
        shutil.rmtree(ws, ignore_errors=True)
        shutil.rmtree(st, ignore_errors=True)
        shutil.rmtree(out, ignore_errors=True)


# ============================================================
# 基础功能
# ============================================================


async def test_cancel_waits_for_kernel_ack_and_preserves_state(km, temp_dirs):
    """Cancellation consumes the interrupted response before releasing execution."""
    ws, st, out = temp_dirs()
    assert await km.get_or_create("cancel-safe", ws, st, out)
    await km.execute("cancel-safe", "kept = 42", 10)
    from pathlib import Path
    marker = Path(ws) / "started.txt"
    code = f"import time\nopen({str(marker)!r}, 'w').close()\ntime.sleep(60)"
    task = asyncio.create_task(km.execute("cancel-safe", code, 70))
    async def started():
        while not marker.exists():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(started(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 7)
    status, stdout, _ = await km.execute("cancel-safe", "print(kept)", 10)
    assert status == "ok" and "42" in stdout

class TestBasic:

    async def test_create_and_execute(self, km, temp_dirs):
        ws, st, out = temp_dirs()
        ok = await km.get_or_create("conv1", ws, st, out)
        assert ok is True
        assert km.active_count() == 1

        status, stdout, payloads = await km.execute("conv1", "print('hello')", 10)
        assert status == "ok"
        assert "hello" in stdout

    async def test_output_prefix_does_not_set_execution_status(self, km, temp_dirs):
        ws, st, out = temp_dirs()
        assert await km.get_or_create("prefix", ws, st, out)
        for text in ("❌ 2 条不合格", "⏱ 用时 3 秒"):
            code = f"emit_chart({{'series': [{{'type': 'bar', 'data': [1]}}]}}, '统计')\nprint({text!r})"
            status, stdout, payloads = await km.execute("prefix", code, 10)
            assert (status, stdout) == ("ok", text)
            assert [item["title"] for item in payloads] == ["统计"]

    async def test_variable_persistence(self, km, temp_dirs):
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)

        await km.execute("conv1", "x = 42", 10)
        status, stdout, payloads = await km.execute("conv1", "print(x * 2)", 10)
        assert status == "ok"
        assert "84" in stdout

    async def test_reuse_existing_kernel(self, km, temp_dirs):
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)
        # 再次调用应复用（不创建新的）
        ok = await km.get_or_create("conv1", ws, st, out)
        assert ok is True
        assert km.active_count() == 1

    async def test_destroy(self, km, temp_dirs):
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)
        assert km.active_count() == 1
        await km.destroy("conv1")
        assert km.active_count() == 0

    async def test_destroy_nonexistent(self, empty_kernel_manager):
        """销毁不存在的 Kernel 不报错"""
        await empty_kernel_manager.destroy("nonexistent")

    async def test_execute_nonexistent_raises(self, empty_kernel_manager):
        with pytest.raises(KeyError):
            await empty_kernel_manager.execute("nonexistent", "print(1)", 10)


# ============================================================
# SIGINT interrupt（用户取消时中断当前执行的代码，保留 kernel）
# 详见 docs/document/TECH_用户中断与恢复机制.md §M3
# ============================================================


class TestInterrupt:
    """kernel SIGINT 中断机制"""

    async def test_interrupt_nonexistent_returns_false(self, empty_kernel_manager):
        """不存在的 kernel → 返回 False，不报错"""
        assert empty_kernel_manager.interrupt("nonexistent") is False

    async def test_interrupt_alive_kernel_returns_true(self, km, temp_dirs):
        """活的 kernel → 成功发送 SIGINT 返回 True"""
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)
        assert km.interrupt("conv1") is True

    async def test_interrupt_dead_kernel_returns_false(self, km, temp_dirs):
        """已死的 kernel → 返回 False"""
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)
        km._kernels["conv1"].process.kill()
        await km._kernels["conv1"].process.wait()
        assert km.interrupt("conv1") is False

    async def test_interrupt_preserves_variables(self, km, temp_dirs):
        """SIGINT 中断长任务后，kernel 存活，变量保留，下次 execute 可用"""
        import asyncio as _asyncio
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)

        # 先设变量
        status, _, _ = await km.execute("conv1", "x = 42", 10)
        assert status == "ok"

        # 启动一个长任务（time.sleep）+ 中断它
        async def run_long():
            return await km.execute("conv1", "import time; time.sleep(60)", 70)

        task = _asyncio.create_task(run_long())
        await _asyncio.sleep(0.5)  # 让 kernel 开始执行
        assert km.interrupt("conv1") is True

        # 等待 execute 返回（应该是 interrupted 状态）
        try:
            status, stdout, payloads = await _asyncio.wait_for(task, timeout=5)
            assert status == "interrupted"
        except _asyncio.TimeoutError:
            task.cancel()
            raise AssertionError("interrupt 未在 5s 内生效")

        # 验证变量保留 + kernel 可继续用
        status2, stdout2, payloads2 = await km.execute("conv1", "print(x)", 10)
        assert status2 == "ok"
        assert "42" in stdout2


# ============================================================
# 多 Kernel
# ============================================================

class TestMultiKernel:

    async def test_multiple_conversations(self, km, temp_dirs):
        for i in range(3):
            ws, st, out = temp_dirs()
            ok = await km.get_or_create(f"conv{i}", ws, st, out)
            assert ok is True
        assert km.active_count() == 3

    async def test_isolation_between_kernels(self, km, temp_dirs):
        """不同对话的变量互相隔离"""
        ws1, st1, out1 = temp_dirs()
        ws2, st2, out2 = temp_dirs()
        await km.get_or_create("conv_a", ws1, st1, out1)
        await km.get_or_create("conv_b", ws2, st2, out2)

        await km.execute("conv_a", "secret = 'alpha'", 10)
        await km.execute("conv_b", "secret = 'beta'", 10)

        _, stdout_a, _ = await km.execute("conv_a", "print(secret)", 10)
        _, stdout_b, _ = await km.execute("conv_b", "print(secret)", 10)
        assert "alpha" in stdout_a
        assert "beta" in stdout_b


# ============================================================
# 满池驱逐和启动占位
# ============================================================

class TestDegradation:

    async def test_cancel_cold_start_releases_process_and_slot(self, km, temp_dirs, monkeypatch):
        """启动期间保留会话和名额；取消后须确认旧进程退出。"""
        km.MAX_KERNELS = 1
        dirs = temp_dirs()
        created = asyncio.Event()
        spawn = asyncio.create_subprocess_exec
        processes = []

        async def pause_ready(*args, **kwargs):
            process = await spawn(*args, **kwargs)
            processes.append(process)
            patch.setattr(process.stdout, "readline", asyncio.Event().wait)
            created.set()
            return process

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_subprocess_exec", pause_ready)
            task = asyncio.create_task(km.get_or_create("first", *dirs))
            try:
                await asyncio.wait_for(created.wait(), 5)
                assert not await km.get_or_create("second", *temp_dirs())
                km.MAX_KERNELS = 2
                assert not await km.get_or_create("first", *dirs)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert len(processes) == 1 and processes[0].returncode is not None
        km.MAX_KERNELS = 1
        assert await km.get_or_create("first", *dirs)

    async def test_eviction_reserves_replacement_until_exit(self, km, temp_dirs, monkeypatch):
        km.MAX_KERNELS = 1
        assert await km.get_or_create("old", *temp_dirs())
        process = km._kernels["old"].process
        closing, release = asyncio.Event(), asyncio.Event()
        wait = process.wait

        async def pause_exit():
            closing.set()
            await release.wait()
            return await wait()

        monkeypatch.setattr(process, "wait", pause_exit)
        task = asyncio.create_task(km.get_or_create("new", *temp_dirs()))
        try:
            await asyncio.wait_for(closing.wait(), 5)
            for cid in ("new", "old", "other"):
                assert not await km.get_or_create(cid, *temp_dirs())
        finally:
            release.set()
            assert await task
        assert set(km._kernels) == {"new"}

    async def test_max_kernels_eviction(self, km, temp_dirs):
        """超过 MAX_KERNELS 时驱逐最久空闲的"""
        km.MAX_KERNELS = 2

        ws1, st1, out1 = temp_dirs()
        ws2, st2, out2 = temp_dirs()
        ws3, st3, out3 = temp_dirs()

        await km.get_or_create("conv1", ws1, st1, out1)
        await asyncio.sleep(0.1)  # 确保 last_active 不同
        await km.get_or_create("conv2", ws2, st2, out2)

        # 第 3 个应该驱逐 conv1（最久空闲）
        ok = await km.get_or_create("conv3", ws3, st3, out3)
        assert ok is True
        assert km.active_count() == 2
        assert "conv1" not in km._kernels

    async def test_max_kernels_fallback(self, km, temp_dirs):
        """唯一内核已取得执行锁，其他会话不得驱逐或复用它。"""
        km.MAX_KERNELS = 1
        assert await km.get_or_create("conv1", *temp_dirs())
        started = asyncio.Event()
        release = asyncio.Event()

        async def before_dispatch():
            started.set()
            await release.wait()

        task = asyncio.create_task(
            km.execute("conv1", "kept = 42", 10, before_dispatch=before_dispatch)
        )
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert not await km.get_or_create("conv2", *temp_dirs())
        finally:
            release.set()
            result = await task
        assert result[0] == "ok"
        status, output, _ = await km.execute("conv1", "print(kept)", 10)
        assert status == "ok" and output == "42"


# ============================================================
# 崩溃恢复
# ============================================================

class TestCrashRecovery:

    async def test_dead_kernel_detected(self, km, temp_dirs):
        """Kernel 进程死亡后自动检测"""
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)

        # 强制杀死进程
        km._kernels["conv1"].process.kill()
        await km._kernels["conv1"].process.wait()

        # 下次 execute 应报错
        with pytest.raises(KeyError):
            await km.execute("conv1", "print(1)", 10)

    async def test_dead_kernel_recreated(self, km, temp_dirs):
        """死亡的 Kernel 在下次 get_or_create 时自动重建"""
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)

        # 杀死
        km._kernels["conv1"].process.kill()
        await km._kernels["conv1"].process.wait()

        # 重建
        ok = await km.get_or_create("conv1", ws, st, out)
        assert ok is True

        status, stdout, payloads = await km.execute("conv1", "print('reborn')", 10)
        assert status == "ok"
        assert "reborn" in stdout


# ============================================================
# 超时回收
# ============================================================

class TestCleanup:

    async def test_queued_dispatch_checks_lifetime_after_lock(self, km, temp_dirs):
        assert await km.get_or_create("queue", *temp_dirs())
        kernel = km._kernels["queue"]
        sent = asyncio.Event()

        async def before_dispatch():
            sent.set()

        async with kernel.lock:
            task = asyncio.create_task(
                km.execute("queue", "print(1)", 10, before_dispatch=before_dispatch)
            )
            await asyncio.sleep(0)
            kernel.created_at -= km.MAX_LIFETIME + 1
        with pytest.raises(KeyError):
            await task
        assert not sent.is_set() and km.active_count() == 0

    @pytest.mark.parametrize("cancel", [False, True])
    async def test_expired_execution_drains_before_rebuild(self, km, temp_dirs, cancel):
        """超龄后不再接受新工作，当前真实执行或中断回执仍归原内核。"""
        from pathlib import Path
        dirs = temp_dirs()
        assert await km.get_or_create("busy", *dirs)
        kernel = km._kernels["busy"]
        marker = Path(dirs[0]) / "started"
        release = Path(dirs[0]) / "finish"
        code = (
            f"import time, os\nopen({str(marker)!r}, 'w').close()\n"
            f"while not os.path.exists({str(release)!r}):\n    time.sleep(0.01)\n"
            "print(42)"
        )
        replies = []
        task = asyncio.create_task(km.execute("busy", code, 10, response_observer=replies.append))
        tasks = [task]
        try:
            async with asyncio.timeout(5):
                while not marker.exists():
                    await asyncio.sleep(0.01)
            queued = asyncio.create_task(km.execute("busy", "print(99)", 10))
            tasks.append(queued)
            await asyncio.sleep(0)
            kernel.created_at -= km.MAX_LIFETIME + 1
            await km._cleanup_idle()
            assert km._kernels["busy"] is kernel
            assert not await km.get_or_create("busy", *dirs)
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                release.touch()
                assert (await task)[:2] == ("ok", "42")
            with pytest.raises(KeyError):
                await queued
        finally:
            release.touch()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert [reply["status"] for reply in replies] == ["interrupted" if cancel else "ok"]
        assert kernel.process.returncode is not None and km.active_count() == 0
        assert await km.get_or_create("busy", *dirs)
        await km.execute("busy", "print(1)", 10, response_observer=replies.append)
        assert replies[-1]["kernel_session"] == "rebuilt"

    async def test_idle_cleanup(self, km, temp_dirs):
        """空闲超时的 Kernel 被清理"""
        km.IDLE_TIMEOUT = 0.5  # 缩短为 0.5 秒测试

        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)
        assert km.active_count() == 1

        await asyncio.sleep(0.8)
        await km._cleanup_idle()
        assert km.active_count() == 0

    async def test_expired_cleanup(self, km, temp_dirs):
        """超龄的 Kernel 被强制清理"""
        km.MAX_LIFETIME = 0.5

        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)

        await asyncio.sleep(0.8)
        await km._cleanup_idle()
        assert km.active_count() == 0

    async def test_active_kernel_not_cleaned(self, km, temp_dirs):
        """活跃的 Kernel 不被清理"""
        km.IDLE_TIMEOUT = 1.0

        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)

        await asyncio.sleep(0.3)
        await km.execute("conv1", "print(1)", 10)  # 刷新 last_active
        await asyncio.sleep(0.3)
        await km._cleanup_idle()
        assert km.active_count() == 1  # 没被清理


# ============================================================
# 并发
# ============================================================

class TestConcurrency:

    async def test_concurrent_execute_serialized(self, km, temp_dirs):
        """同一 Kernel 的并发请求被串行化"""
        ws, st, out = temp_dirs()
        await km.get_or_create("conv1", ws, st, out)

        # 初始化计数器
        await km.execute("conv1", "counter = 0", 10)

        # 并发递增
        async def increment(i):
            return await km.execute("conv1", "counter += 1\nprint(counter)", 10)

        results = await asyncio.gather(*(increment(i) for i in range(5)))

        # 最终值应该是 5（如果串行化正确）
        status, stdout, payloads = await km.execute("conv1", "print(counter)", 10)
        assert status == "ok"
        assert "5" in stdout


# ============================================================
# 优雅关闭
# ============================================================

class TestShutdown:

    async def test_shutdown_destroys_all(self, temp_dirs, kernel_dependencies):
        km = KernelManager()
        await km.start()

        for i in range(3):
            ws, st, out = temp_dirs()
            await km.get_or_create(f"conv{i}", ws, st, out)
        assert km.active_count() == 3

        await km.shutdown()
        assert km.active_count() == 0


_IMPORTS = b'{"id":"__startup__","phase":"imports"}'
_SETUP = b'{"id":"__startup__","phase":"setup"}'
_READY = b'{"id":"__ready__","status":"ok"}'


@pytest.mark.parametrize("frames,stage", [
    ([_READY], None),
    ([_IMPORTS, _SETUP, _READY], None),
    ([], "bootstrap"),
    ([_SETUP], "bootstrap"),
    ([b'{"id":"private-content","status":"ok"}'], "bootstrap"),
    ([_IMPORTS, _IMPORTS], "imports"),
    ([_IMPORTS, _READY], "imports"),
    ([_IMPORTS, _SETUP], "setup"),
    ([_IMPORTS, _SETUP, b"private-content"], "setup"),
])
async def test_startup_handshake(empty_kernel_manager, temp_dirs, monkeypatch, caplog, frames, stage):
    """Only progress can extend the deadline, once. No code is sent while starting."""
    from unittest.mock import AsyncMock, Mock

    manager = empty_kernel_manager
    manager.READY_TIMEOUT = 0.1
    manager.COLD_START_GRACE = 0.1
    process = Mock(returncode=None, wait=AsyncMock())
    pending = iter(frames)
    deadlines = []

    async def read():
        frame = next(pending, None)
        if frame is None:
            await asyncio.Event().wait()
        return frame

    def observe_timeout(when):
        deadlines.append(when)
        timer = asyncio.Timeout(when)
        timer.reschedule = Mock(wraps=timer.reschedule)
        deadlines.append(timer)
        return timer

    process.stdout.readline = read
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(asyncio, "timeout_at", observe_timeout)
    assert bool(await manager.get_or_create("test", *temp_dirs())) == (stage is None)
    spawn.assert_awaited_once()
    process.stdin.write.assert_not_called()
    assert not manager._reserved
    initial, timer = deadlines
    assert [call.args[0] for call in timer.reschedule.call_args_list] == (
        [initial, initial + manager.COLD_START_GRACE] if frames[:1] == [_IMPORTS] else [initial]
    )
    if stage:
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()
        assert f"stage={stage}" in caplog.text
        assert "private-content" not in caplog.text
    else:
        process.returncode = 0
