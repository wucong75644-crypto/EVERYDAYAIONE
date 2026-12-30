from openpyxl import Workbook, load_workbook
from services.handlers.emit_payloads import build_block_from_payload
from services.sandbox.executor import SandboxExecutor, _append_emit_hints
from services.file_executor import FileExecutor


def test_file_without_delivery_address():
    record = dict(kind='file', name='汇总.xlsx', path='下载/汇总.xlsx', size=0)
    hint = _append_emit_hints('', [record])
    assert '尚未确认可下载' in hint and '请勿重复执行' in hint and '将自动展示' not in hint
    remote = _append_emit_hints('', [dict(record, url='https://example.invalid/file')])
    assert '已返回下载地址' in remote and '未验证下载' in remote
    assert '将自动展示' not in remote and '已验证下载' not in remote


def test_managed_xlsx_local_handoff_without_cdn(tmp_path):
    output = tmp_path / '下载'
    output.mkdir()
    path = output / '汇总.xlsx'
    workbook = Workbook()
    for row in [('仓库','数量'), ('南仓', 18), ('北仓', 34)]:
        workbook.active.append(row)
    workbook.save(path)
    payload = dict(kind='file', name=path.name, path='下载/汇总.xlsx', size=path.stat().st_size)
    executor = SandboxExecutor(output_dir=str(output), workspace_dir=str(tmp_path), managed_task=True)
    executor._fingerprint_managed_outputs([payload])
    local = _append_emit_hints('', [payload])
    assert '已提供工作区路径' in local and '未验证下载' in local
    assert '将自动展示' not in local and '已验证下载' not in local
    block = build_block_from_payload(payload)
    assert block['workspace_path'] == '下载/汇总.xlsx' and not block['url']
    actual = FileExecutor(str(tmp_path), create_root=False).resolve_safe_path(block['workspace_path'])
    assert list(load_workbook(actual).active.values)[1:] == [('南仓', 18), ('北仓', 34)]
