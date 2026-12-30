"""Real kernel continuity and managed export receipts, without external uploads."""
import re
from unittest.mock import AsyncMock

import pytest

from services.sandbox.executor import SandboxExecutor, _PRODUCT_EXTS, _append_emit_hints
from services.tools.definitions.code_schemas import _DESCRIPTION
from tests.kernel_fixtures import empty_kernel_manager, kernel_dependencies, km  # noqa: F401


@pytest.fixture
def sandbox(tmp_path, km):
    for subdir in ["下载", "下载/归档", "staging"]:
        (tmp_path / subdir).mkdir()
    return SandboxExecutor(
        workspace_dir=str(tmp_path), output_dir=str(tmp_path / "下载"),
        staging_dir=str(tmp_path / "staging"), conversation_id="rc21",
        kernel_manager=km, managed_task=True,
    )


async def test_session_receipts_and_no_replay(sandbox, km, tmp_path):
    first = await sandbox.execute("value = 17\nwith open('staging/marker', 'a') as f:\n    f.write('a')")
    assert first.metadata["kernel_session"] == "new" and "新建" in first.summary
    second = await sandbox.execute("print(value)")
    assert second.metadata["kernel_session"] == "reused" and "17" in second.summary
    await km.destroy("rc21")
    third = await sandbox.execute("print(value)")
    assert third.status == "error" and third.metadata["kernel_session"] == "rebuilt"
    assert "历史变量已失效" in third.summary and "未自动重放" in third.summary
    assert (tmp_path / "staging/marker").read_text() == "a"


async def test_export_matching_and_delivery(sandbox, monkeypatch):
    upload = AsyncMock(return_value=None)
    monkeypatch.setattr("services.file_upload.upload_to_payload", upload)
    result = await sandbox.execute("""
for path in ['下载/a.csv', '下载/归档/a.csv', '下载/b.csv', '下载/c.txt', '下载/d.txt']:
    with open(path, 'w') as f:
        f.write(path)
for path in ['下载/归档/a.csv', '下载/b.csv', '下载/c.txt']:
    emit_file(path)
""")
    assert result.status == "success", result.summary
    assert upload.await_count == 4
    assert {item["workspace_path"]: item.get("auto_detected", False)
            for item in result.emit_payloads} == {
        "下载/a.csv": True, "下载/归档/a.csv": False,
        "下载/b.csv": False, "下载/c.txt": False,
    }
    assert "未验证下载" in result.summary and "下载/归档/a.csv" in result.summary


async def test_workspace_permission_checked_before_upload(tmp_path, monkeypatch):
    upload = AsyncMock(return_value=None)
    monkeypatch.setattr("services.file_upload.upload_to_payload", upload)
    executor = SandboxExecutor(workspace_dir=str(tmp_path), managed_task=True)
    for path in ["../a.csv", "下载/b.csv"]:
        with pytest.raises(PermissionError):
            await executor._upload_payload_files([{"kind": "file", "name": "a.csv", "path": path}])
    upload.assert_not_awaited()



def test_declared_extensions_and_missing_delivery():
    declared = next(line for line in _DESCRIPTION.splitlines() if "仅自动检测" in line)
    assert set(re.findall(r"\.[a-z]+", declared)) == _PRODUCT_EXTS
    for kind in ("file", "image"):
        item = {"kind": kind, "name": "a.png"}
        assert "尚未确认可下载" in _append_emit_hints("", [item])
        assert "已返回下载地址" in _append_emit_hints("", [dict(item, url="https://example.invalid/a")])


async def test_auto_then_explicit_export_is_one_card_per_version(sandbox, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from services.handlers.chat.execution_engine import _consume_emit_payloads, _initial_replay_blocks
    from services.handlers.chat.execution_sink import CollectingExecutionSink

    monkeypatch.setattr("services.file_upload.upload_to_payload", AsyncMock(return_value=None))
    first = await sandbox.execute("""
for path, body in [('下载/明细.csv', '481'), ('下载/合计.txt', '1213')]:
    with open(path, 'w') as f:
        f.write(body)
""")
    second = await sandbox.execute("emit_file('下载/明细.csv')\nemit_file('下载/合计.txt')")
    assert first.status == second.status == "success"
    assert [len(result.emit_payloads) for result in (first, second)] == [1, 2]
    assert first.emit_payloads[0]["auto_detected"]
    blocks, sink = [], CollectingExecutionSink()

    async def deliver(payloads, target=blocks, output=sink):
        await _consume_emit_payloads(SimpleNamespace(_pending_emit_payloads=payloads), target, output)

    await deliver(first.emit_payloads)
    await deliver(second.emit_payloads)
    assert [b["name"] for b in blocks] == ["明细.csv", "合计.txt"]
    assert blocks == sink.blocks
    assert all("file_version" not in b and "content_sha256" not in b for b in blocks)
    assert "下载卡片将自动展示" not in second.summary and "未验证下载" in second.summary
    assert (tmp_path / "下载/明细.csv").read_text() == "481"
    assert (tmp_path / "下载/合计.txt").read_text() == "1213"
    resumed = _initial_replay_blocks({"content_blocks": blocks})
    await deliver(second.emit_payloads, resumed)
    assert resumed == blocks == sink.blocks
    next_message, next_sink = [], CollectingExecutionSink()
    await deliver(second.emit_payloads, next_message, next_sink)
    assert next_message == blocks == next_sink.blocks

    updated = await sandbox.execute("""
for path in ['下载/明细.csv', '下载/归档/明细.csv']:
    with open(path, 'w') as f:
        f.write('482')
    emit_file(path)
""")
    assert updated.status == "success"
    await deliver(updated.emit_payloads)
    assert [b["workspace_path"] for b in blocks[2:]] == ["下载/明细.csv", "下载/归档/明细.csv"]
    assert blocks == sink.blocks


async def test_unverified_file_cannot_suppress_confirmed_delivery(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from services.handlers.chat.execution_engine import _consume_emit_payloads
    from services.handlers.chat.execution_sink import CollectingExecutionSink

    (tmp_path / "a.csv").write_bytes(b"x")
    executor = SandboxExecutor(workspace_dir=str(tmp_path), managed_task=True)
    genuine = {"kind": "file", "path": "a.csv", "name": "a.csv", "size": 1}
    executor._fingerprint_managed_outputs([genuine])
    # Even if the kernel copied all fields, an error or unmanaged result proves no version.
    sink, blocks = CollectingExecutionSink(), []
    monkeypatch.setattr("services.file_upload.upload_to_payload", AsyncMock(return_value=None))
    for managed, status in [(True, "error"), (False, "ok")]:
        executor = SandboxExecutor(workspace_dir=str(tmp_path), managed_task=managed)
        monkeypatch.setattr(executor, "_execute_code", AsyncMock(return_value=(status, "", [genuine.copy()])))
        result = await executor.execute("print(1)")
        assert not {"delivery_version", "content_sha256", "file_version"} & result.emit_payloads[0].keys()
        await _consume_emit_payloads(SimpleNamespace(_pending_emit_payloads=result.emit_payloads), blocks, sink)
    linked = dict(genuine, url="https://example.invalid/a")
    await _consume_emit_payloads(SimpleNamespace(_pending_emit_payloads=[
        dict(genuine, failed=True), genuine, linked, linked,
    ]), blocks, sink)
    assert len(blocks) == 4
    assert not any("delivery_version" in b for b in blocks[:3])
    assert blocks[3]["workspace_path"] == "a.csv" and blocks[3]["delivery_version"]
    assert sink.blocks == blocks
