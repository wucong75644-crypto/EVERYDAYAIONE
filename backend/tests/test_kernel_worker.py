"""
有状态 Kernel Worker 测试

通过 subprocess 启动 kernel_worker，验证：
  - stdin/stdout JSON-Line 协议
  - 变量跨调用保留
  - builtins/__import__/open 每次执行前重置
  - 安全拦截（import os、eval）
  - 超时处理 + 超时后变量保留
  - 空代码 / 协议错误处理
  - matplotlib / pandas 跨调用保留
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

import pytest

from tests.kernel_fixtures import kernel_dependencies  # noqa: F401


@pytest.fixture
def kernel_dirs():
    """创建临时目录，测试后清理"""
    workspace = tempfile.mkdtemp(prefix="kernel_test_ws_")
    staging = tempfile.mkdtemp(prefix="kernel_test_st_")
    output = tempfile.mkdtemp(prefix="kernel_test_out_")
    yield workspace, staging, output
    shutil.rmtree(workspace, ignore_errors=True)
    shutil.rmtree(staging, ignore_errors=True)
    shutil.rmtree(output, ignore_errors=True)


@pytest.fixture
def kernel_proc(kernel_dirs, kernel_dependencies):
    """启动 kernel_worker 子进程，测试后关闭"""
    workspace, staging, output = kernel_dirs
    proc = subprocess.Popen(
        [sys.executable, "-m", "services.sandbox.kernel_worker",
         workspace, staging, output],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=os.path.join(os.path.dirname(__file__), ".."),
    )
    # 等待 ready 信号
    ready_line = proc.stdout.readline()
    ready = json.loads(ready_line)
    assert ready["id"] == "__ready__"
    assert ready["status"] == "ok"
    yield proc
    # 清理
    if proc.poll() is None:
        proc.stdin.close()
        proc.wait(timeout=10)


def _send(proc, req: dict) -> dict:
    """向 kernel_worker 发送请求并等待响应"""
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "kernel_worker 未返回响应（进程可能已退出）"
    return json.loads(line)


# ============================================================
# 基础功能
# ============================================================

class TestBasicExecution:

    def test_simple_print(self, kernel_proc):
        r = _send(kernel_proc, {"id": "t1", "code": "print('hello')", "timeout": 10})
        assert r["status"] == "ok"
        assert r["stdout"] == "hello"
        assert r["id"] == "t1"
        assert "elapsed_ms" in r

    def test_expression_value(self, kernel_proc):
        r = _send(kernel_proc, {"id": "t2", "code": "1 + 2", "timeout": 10})
        assert r["status"] == "ok"
        assert "3" in r["stdout"]

    def test_empty_code(self, kernel_proc):
        r = _send(kernel_proc, {"id": "t3", "code": "", "timeout": 10})
        assert r["status"] == "error"

    def test_whitespace_code(self, kernel_proc):
        r = _send(kernel_proc, {"id": "t4", "code": "   \n  ", "timeout": 10})
        assert r["status"] == "error"


# ============================================================
# 有状态核心：变量跨调用保留
# ============================================================

class TestStatefulPersistence:

    def test_variable_persists(self, kernel_proc):
        _send(kernel_proc, {"id": "s1", "code": "x = 42", "timeout": 10})
        r = _send(kernel_proc, {"id": "s2", "code": "print(x)", "timeout": 10})
        assert r["status"] == "ok"
        assert "42" in r["stdout"]

    def test_function_persists(self, kernel_proc):
        _send(kernel_proc, {"id": "s3", "code": "def double(n): return n * 2", "timeout": 10})
        r = _send(kernel_proc, {"id": "s4", "code": "print(double(21))", "timeout": 10})
        assert r["status"] == "ok"
        assert "42" in r["stdout"]

    def test_pandas_dataframe_persists(self, kernel_proc):
        _send(kernel_proc, {
            "id": "s5",
            "code": "import pandas as pd\ndf = pd.DataFrame({'a': [1,2,3], 'b': [4,5,6]})",
            "timeout": 10,
        })
        r = _send(kernel_proc, {"id": "s6", "code": "print(df['a'].sum())", "timeout": 10})
        assert r["status"] == "ok"
        assert "6" in r["stdout"]

    def test_multiple_variables(self, kernel_proc):
        _send(kernel_proc, {"id": "s7", "code": "a = 10\nb = 20\nc = a + b", "timeout": 10})
        r = _send(kernel_proc, {"id": "s8", "code": "print(a, b, c)", "timeout": 10})
        assert r["status"] == "ok"
        assert "10" in r["stdout"]
        assert "20" in r["stdout"]
        assert "30" in r["stdout"]

    def test_variable_mutation(self, kernel_proc):
        _send(kernel_proc, {"id": "s9", "code": "items = [1, 2, 3]", "timeout": 10})
        _send(kernel_proc, {"id": "s10", "code": "items.append(4)", "timeout": 10})
        r = _send(kernel_proc, {"id": "s11", "code": "print(len(items))", "timeout": 10})
        assert r["status"] == "ok"
        assert "4" in r["stdout"]


# ============================================================
# 安全：每次执行前重置
# ============================================================

class TestSecurityReset:

    def test_import_os_returns_scoped(self, kernel_proc):
        """import os 返回 scoped 版本，无 system 属性"""
        r = _send(kernel_proc, {"id": "sec1", "code": "import os\nprint(hasattr(os, 'system'))", "timeout": 10})
        assert r["status"] == "ok"
        assert "False" in r["stdout"]

    def test_import_subprocess_blocked(self, kernel_proc):
        r = _send(kernel_proc, {"id": "sec2", "code": "import subprocess", "timeout": 10})
        assert r["status"] == "error"

    def test_eval_blocked(self, kernel_proc):
        r = _send(kernel_proc, {"id": "sec3", "code": "eval('1+1')", "timeout": 10})
        assert r["status"] == "error"

    def test_blocked_import_doesnt_kill_kernel(self, kernel_proc):
        """安全拦截后 Kernel 继续工作，变量保留"""
        _send(kernel_proc, {"id": "sec4a", "code": "x = 99", "timeout": 10})
        _send(kernel_proc, {"id": "sec4b", "code": "import os", "timeout": 10})
        r = _send(kernel_proc, {"id": "sec4c", "code": "print(x)", "timeout": 10})
        assert r["status"] == "ok"
        assert "99" in r["stdout"]

    def test_builtins_reset_after_tampering(self, kernel_proc):
        """用户尝试篡改 __builtins__ 后，下次执行应被重置"""
        # 尝试注入 eval 到 builtins（在沙盒内 __builtins__ 是 dict）
        _send(kernel_proc, {
            "id": "sec5a",
            "code": "__builtins__['eval'] = lambda x: x",
            "timeout": 10,
        })
        # 下次执行前 builtins 被重置，eval 应该不存在
        r = _send(kernel_proc, {
            "id": "sec5b",
            "code": "eval('1+1')",
            "timeout": 10,
        })
        assert r["status"] == "error"

    def test_safe_import_works(self, kernel_proc):
        """白名单模块可以正常导入"""
        r = _send(kernel_proc, {
            "id": "sec6",
            "code": "import math\nprint(math.pi)",
            "timeout": 10,
        })
        assert r["status"] == "ok"
        assert "3.14" in r["stdout"]


# ============================================================
# 超时处理
# ============================================================

class TestTimeout:

    def test_infinite_loop_timeout(self, kernel_proc):
        r = _send(kernel_proc, {"id": "to1", "code": "while True: pass", "timeout": 2})
        assert r["status"] == "timeout"

    def test_variable_survives_timeout(self, kernel_proc):
        """超时后变量仍然保留"""
        _send(kernel_proc, {"id": "to2a", "code": "y = 123", "timeout": 10})
        _send(kernel_proc, {"id": "to2b", "code": "while True: pass", "timeout": 2})
        r = _send(kernel_proc, {"id": "to2c", "code": "print(y)", "timeout": 10})
        assert r["status"] == "ok"
        assert "123" in r["stdout"]


# ============================================================
# 文件操作
# ============================================================

class TestFileOperations:

    def test_write_and_read_file(self, kernel_proc, kernel_dirs):
        workspace, _, _ = kernel_dirs
        _send(kernel_proc, {
            "id": "f1",
            "code": "with open('test.txt', 'w') as f:\n    f.write('hello kernel')",
            "timeout": 10,
        })
        r = _send(kernel_proc, {
            "id": "f2",
            "code": "with open('test.txt') as f:\n    print(f.read())",
            "timeout": 10,
        })
        assert r["status"] == "ok"
        assert "hello kernel" in r["stdout"]
        # 验证文件确实在 workspace
        assert os.path.exists(os.path.join(workspace, "test.txt"))

    def test_access_outside_workspace_no_longer_blocked_by_python(self, kernel_proc):
        """Phase 1 后 Python 层不再挡 workspace 外路径,生产由 nsjail bind mount 决定。

        本地无 nsjail → 能读 /etc/passwd (开发机被信任)。
        生产环境 nsjail 不 bind /etc → ENOENT/EACCES (OS 层拒)。
        Python 层不再 raise '访问被拒绝',避免拦库内部资源 (matplotlib 字体等)。
        """
        r = _send(kernel_proc, {
            "id": "f3",
            "code": "open('/etc/passwd').read()[:50]",
            "timeout": 10,
        })
        # 不应该是 Python 层"拒绝"或"不在允许的目录内"
        if r["status"] == "error":
            assert "不在允许的目录内" not in r["stdout"]
            assert "拒绝" not in r["stdout"]


# ============================================================
# 协议健壮性
# ============================================================

class TestProtocol:

    def test_missing_id(self, kernel_proc):
        r = _send(kernel_proc, {"code": "print(1)", "timeout": 10})
        assert r["status"] == "ok"
        assert r["id"] == "unknown"

    def test_missing_timeout_uses_default(self, kernel_proc):
        r = _send(kernel_proc, {"id": "p1", "code": "print('ok')"})
        assert r["status"] == "ok"

    def test_sequential_requests(self, kernel_proc):
        """连续发送多个请求，每个都能正确响应"""
        for i in range(10):
            r = _send(kernel_proc, {"id": f"seq_{i}", "code": f"print({i})", "timeout": 5})
            assert r["status"] == "ok"
            assert str(i) in r["stdout"]
            assert r["id"] == f"seq_{i}"

    def test_graceful_shutdown(self, kernel_proc):
        """关闭 stdin 后进程正常退出"""
        kernel_proc.stdin.close()
        exit_code = kernel_proc.wait(timeout=5)
        assert exit_code == 0


def test_table_presentation_survives_real_kernel_ipc(kernel_proc):
    code = (
        "emit_table([{'变化': 10}], title='样式契约', "
        "cell_styles=[{'变化': {'color': 'blue', 'bold': True}}])"
    )
    result = _send(kernel_proc, {"id": "presentation", "code": code, "timeout": 10})
    assert result["status"] == "ok"
    payload = result["emit_payloads"][0]
    assert payload["rows"] == [{"变化": 10}]
    assert payload["cell_styles"] == [{"变化": {"color": "blue", "bold": True}}]


class TestNonNativeJsonSerialization:
    """emit_payloads 含 numpy / datetime 等非原生类型时,_write_response 必须兜底。

    Bug: 之前 _write_response 调 json.dumps 不传 default,plotly fig.to_dict()
    含 ndarray → TypeError: Object of type ndarray is not JSON serializable
    → kernel 崩溃。
    """

    def test_numpy_ndarray_in_emit_payload(self, kernel_proc):
        """ndarray 必须自动转 list,kernel 不崩"""
        code = (
            "import numpy as np\n"
            "arr = np.array([1, 2, 3])\n"
            "emit_chart({'series': [{'type': 'bar', 'data': arr}]}, '测试')\n"
        )
        r = _send(kernel_proc, {"id": "np1", "code": code, "timeout": 10})
        assert r["status"] == "ok"
        assert len(r["emit_payloads"]) == 1
        # ndarray 已转成 list
        assert r["emit_payloads"][0]["option"]["series"][0]["data"] == [1, 2, 3]

    def test_zero_baseline_comparison_can_be_persisted(self, kernel_proc):
        """昨日为零的涨跌幅经 pandas 变成 NaN，交付时必须保持为空值。"""
        from services.tools.result_payload import validate_payload

        code = (
            "import pandas as pd\n"
            "df = pd.DataFrame({'yesterday': [10, 0], 'today': [12, 2]})\n"
            "df['change'] = df.apply(lambda r: (r['today'] / r['yesterday'] - 1) * 100 "
            "if r['yesterday'] > 0 else None, axis=1).round(1)\n"
            "emit_table(df, '同时段对比')\n"
            "emit_chart({'series': [{'data': df['change'].to_numpy()}]})\n"
        )
        r = _send(kernel_proc, {"id": "zero-baseline", "code": code, "timeout": 10})
        assert r["status"] == "ok"
        table, chart = r["emit_payloads"]
        assert table["rows"] == [
            {"yesterday": 10, "today": 12, "change": 20.0},
            {"yesterday": 0, "today": 2, "change": None},
        ]
        assert chart["option"]["series"][0]["data"] == [20.0, None]
        # 同时满足工具结果持久化和 PostgreSQL JSON 输入的标准 JSON 契约。
        assert validate_payload({"artifacts": r["emit_payloads"]})
        json.dumps(r, allow_nan=False)
        again = _send(kernel_proc, {"id": "still-alive", "code": "print(df.shape)", "timeout": 10})
        assert again["status"] == "ok"
        assert "(2, 3)" in again["stdout"]

    @pytest.mark.parametrize("status", ["ok", "error", "timeout"])
    def test_nonfinite_numbers_in_nested_response(self, capsys, status):
        import numpy as np
        from services.sandbox.kernel_worker import _write_response

        response = {"status": status, "emit_payloads": [{
            "kind": "chart", "option": {"series": [{"data": (
                np.array([1.5, np.nan, np.inf, -np.inf]),
                np.float32('nan'), float('inf'), "NaN", "Infinity",
            )}]},
        }]}
        _write_response(response)
        wire = capsys.readouterr().out
        def reject_constant(value):
            pytest.fail(f"非法 JSON 数值: {value}")
        result = json.loads(wire, parse_constant=reject_constant)
        assert result["status"] == status
        assert result["emit_payloads"][0]["option"]["series"][0]["data"] == [
            [1.5, None, None, None], None, None, "NaN", "Infinity",
        ]
        assert np.isnan(response["emit_payloads"][0]["option"]["series"][0]["data"][0][1])

    def test_numpy_scalar_in_emit_payload(self, kernel_proc):
        """numpy 标量 (np.int64) 必须自动转 Python int"""
        code = (
            "import numpy as np\n"
            "n = np.int64(42)\n"
            "emit_table([{'count': n}], '表格')\n"
        )
        r = _send(kernel_proc, {"id": "np2", "code": code, "timeout": 10})
        assert r["status"] == "ok"
        assert r["emit_payloads"][0]["rows"][0]["count"] == 42

    def test_unserializable_fallback_to_str(self, kernel_proc):
        """完全不可序列化的对象兜底 str(),kernel 不崩"""
        code = (
            "import datetime as _dt\n"
            "ts = _dt.datetime(2026, 6, 21, 12, 0, 0)\n"
            "emit_table([{'time': ts}], '日志')\n"
        )
        r = _send(kernel_proc, {"id": "dt1", "code": code, "timeout": 10})
        assert r["status"] == "ok"
        # datetime → str 兜底
        assert "2026-06-21" in str(r["emit_payloads"][0]["rows"][0]["time"])


class TestLargeResponseJsonLine:
    """JSON-Line 响应行长度边界:asyncio readline 默认 64KB 限制。

    Bug 预防:plotly fig 完整 spec(含 default template) + stdout 截断 50KB
    合并后单行轻松超 64KB → readline LimitOverrunError → IPC 协议崩。
    kernel_manager 必须显式设置 limit=10MB 才能容纳。
    """

    def test_large_emit_payload_100kb_not_crash(self, kernel_proc):
        """emit 100KB+ 产物时 kernel 必须能完整返回(不崩、不截断)"""
        code = (
            "# 构造一个 100KB+ 的 chart payload(模拟 plotly 大 fig spec)\n"
            "big_data = list(range(20000))  # ~120KB 序列化\n"
            "emit_chart({'series': [{'type': 'bar', 'data': big_data}]}, '大图')\n"
        )
        r = _send(kernel_proc, {"id": "big1", "code": code, "timeout": 15})
        assert r["status"] == "ok"
        assert len(r["emit_payloads"]) == 1
        # 验证 100KB+ 数据完整透传,没被截断
        assert len(r["emit_payloads"][0]["option"]["series"][0]["data"]) == 20000
        assert r["emit_payloads"][0]["option"]["series"][0]["data"][-1] == 19999
