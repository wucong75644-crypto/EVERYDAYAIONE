"""
有状态沙盒 Kernel Worker（长驻 REPL 进程）

通过 stdin/stdout JSON-Line 协议与 KernelManager 通信。
sandbox_globals 在进程生命周期内持续存在，变量跨调用保留。

通信协议：
  - 普通内核显式请求启动进度时，依次通知加载依赖、初始化环境，最终仍以 __ready__ 为准。
  - 输入（stdin）：{"id": "req_001", "code": "...", "timeout": 120}
  - 输出（stdout）：{"id": "req_001", "status": "ok|error|timeout", "result": "...", "elapsed_ms": 230}

安全措施（纵深防御）：
  - 外层：nsjail namespace + cgroups + chroot（由 KernelManager 负责）
  - 内层：复用 sandbox_worker.py 的 L1-L7 安全层
  - 有状态特有：每次执行前重置 __builtins__ / open / __import__（防跨调用篡改）
"""

import json
import math
import sys
import time as _time
import traceback
from typing import Dict, Any, Optional

# Only the managed CLI requests progress. The legacy CLI and the single-file
# worker importing kernel_main must receive exactly one mount-aware ready frame.
_report_startup = __name__ == "__main__" and sys.argv[6:] == ["--startup-progress"]
if _report_startup:
    print(json.dumps({"id": "__startup__", "phase": "imports"}), flush=True)

from services.sandbox.sandbox_worker import (
    _clean_env,
    _apply_resource_limits,
    _build_sandbox_globals,
    _exec_code,
    build_scoped_open,
)
from services.sandbox.sandbox_constants import (
    SAFE_BUILTINS,
)
from services.sandbox.validators import validate_code, truncate_result


def _setup_scoped_open(workspace_dir: str, staging_dir: str, output_dir: str, skills_dir: str = ""):
    """构建带路径安全检查的 open 函数。

    委托 build_scoped_open()（sandbox_worker.py 统一定义），
    每次执行前重置，避免路径泄漏到下一个 conversation。
    """
    import builtins

    _original_open = builtins.open.__wrapped__ if hasattr(builtins.open, "__wrapped__") else builtins.open
    if not hasattr(_setup_scoped_open, "_original_open"):
        _setup_scoped_open._original_open = _original_open
    else:
        _original_open = _setup_scoped_open._original_open

    _global_scoped_open = build_scoped_open(
        workspace_dir, staging_dir, output_dir,
        original_open=_original_open,
        skills_dir=skills_dir,
    )

    return _global_scoped_open


def _reset_security(
    sandbox_globals: Dict[str, Any],
    scoped_open,
    scoped_os=None,
    scoped_shutil=None,
    scoped_import=None,
) -> None:
    """每次执行前重置安全关键项（防跨调用篡改）

    有状态 Kernel 中用户代码可能覆盖 __builtins__、open、os、shutil，
    必须在每次执行前重置到安全状态。
    """
    import builtins

    # 重置 builtins 白名单（copy 后注入 scoped_import）
    safe = SAFE_BUILTINS.copy()
    if scoped_import is not None:
        safe["__import__"] = scoped_import
    sandbox_globals["__builtins__"] = safe

    # 重置 open
    builtins.open = scoped_open
    sandbox_globals["open"] = scoped_open

    # 重置 os / shutil（防用户 del os 或 os = None）
    if scoped_os is not None:
        sandbox_globals["os"] = scoped_os
    if scoped_shutil is not None:
        sandbox_globals["shutil"] = scoped_shutil


def _read_request() -> Optional[Dict[str, Any]]:
    """从 stdin 读取一行 JSON 请求，EOF 返回 None"""
    try:
        line = sys.stdin.readline()
        if not line:
            return None
        return json.loads(line.strip())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        # 协议错误：返回错误响应后继续
        sys.stderr.write(f"[kernel_worker] JSON 解析失败: {e}\n")
        return {"id": "__malformed__", "code": "", "timeout": 0, "_error": str(e)}


def _json_default(o: Any) -> Any:
    """JSON 序列化兜底:emit_payloads 可能含 numpy / datetime / Decimal 等非原生类型。

    plotly fig.to_dict() 出来的 spec 内含 numpy ndarray 与 numpy 标量,
    必须转 list / Python 标量,前端 PlotlyBlock 才能正确渲染。
    其他不可序列化对象兜底 str(),避免 kernel 崩溃。
    """
    # numpy ndarray / pandas Series → list
    if hasattr(o, "tolist"):
        try:
            return o.tolist()
        except Exception:
            pass
    # numpy 标量 (np.int64/np.float64) → Python 原生
    if hasattr(o, "item"):
        try:
            return o.item()
        except Exception:
            pass
    # datetime / Decimal / Path / 其他对象 → str
    return str(o)


def _json_safe(value: Any) -> Any:
    """在 IPC 出口统一将缺失/非有限数值表示为 null，不修改 kernel 原始数据。

    json.dumps 的 default 不处理 Python float（含 numpy.float64），
    因此必须遍历容器，并在 ndarray/标量转成原生类型后再次规范化。
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return _json_safe(_json_default(value))


def _write_response(response: Dict[str, Any]) -> None:
    """向 stdout 写入一行 JSON 响应。

    统一处理非原生类型及 NaN/Infinity，保证成功、错误和超时半成品
    都可被工具结果存储、PostgreSQL JSONB 与前端 JSON.parse 消费。
    """
    sys.stdout.write(
        json.dumps(_json_safe(response), ensure_ascii=False, allow_nan=False) + "\n"
    )
    sys.stdout.flush()


def kernel_main(workspace_dir: str, staging_dir: str, output_dir: str,
                max_result_chars: int = 8000, skills_dir: str = "", *, mount_proof=None) -> None:
    """Kernel Worker 主入口

    Args:
        workspace_dir: 工作区目录（jail 内路径，如 /workspace）
        staging_dir: staging 数据目录（jail 内路径，如 /staging）
        output_dir: 输出目录（jail 内路径，如 /output）
        max_result_chars: 结果最大字符数
        skills_dir: 文件处理技能目录（只读）
    """
    import os

    # 1. 安全初始化（进程生命周期内只做一次）
    _clean_env()
    if mount_proof is not None:
        _apply_resource_limits()

    # 2. 切换到 workspace
    if workspace_dir:
        os.makedirs(workspace_dir, exist_ok=True)
        os.chdir(workspace_dir)
    if staging_dir:
        os.makedirs(staging_dir, exist_ok=True)

    # 3. 构建 scoped open（进程生命周期内复用同一个闭包）
    scoped_open = (open if mount_proof is not None else
                   _setup_scoped_open(workspace_dir, staging_dir, output_dir, skills_dir=skills_dir))

    # 4. 替换 builtins.open + io.open
    import builtins
    import io as _io
    builtins.open = scoped_open
    _io.open = scoped_open  # 堵住 io.open 绕过沙盒的漏洞

    # 5. 构建沙盒 globals（变量跨调用保留）
    sandbox_globals = _build_sandbox_globals(
        workspace_dir, staging_dir, output_dir, skills_dir=skills_dir,
        **({"text_only": True} if mount_proof is not None else {}),
    )

    # DuckDB uses transient verifier threads while loading the signed extension.
    # Keep the outer jail limits throughout. No request is read before the cap.
    if mount_proof is None:
        _apply_resource_limits()

    # 取 scoped 引用（_reset_security 每次执行前重置用）
    _scoped_os = sandbox_globals.get("os")
    _scoped_shutil = sandbox_globals.get("shutil")
    _scoped_import = sandbox_globals["__builtins__"]["__import__"]

    # 6. 通知主进程 Kernel 就绪
    _write_response({"id": "__ready__", "status": "ok", "result": "kernel ready",
                     **({"mount": mount_proof} if mount_proof is not None else {})})

    # 7. REPL 主循环
    while not sys.stdin.closed:
        request = _read_request()
        if request is None:
            break  # stdin 关闭 = 主进程要求退出

        if mount_proof is not None:
            sys.stdin.close()
        req_id = request.get("id", "unknown")

        # 协议错误处理
        if "_error" in request:
            _write_response({
                "id": req_id,
                "status": "error",
                "stdout": f"❌ 协议错误: {request['_error']}",
                "emit_payloads": [],
                "elapsed_ms": 0,
            })
            continue

        code = request.get("code", "")
        timeout = request.get("timeout", 120.0)

        if not code or not code.strip():
            _write_response({
                "id": req_id,
                "status": "error",
                "stdout": "❌ 代码不能为空",
                "emit_payloads": [],
                "elapsed_ms": 0,
            })
            continue

        start = _time.monotonic()

        try:
            # AST 预检（每次执行都验证）
            error = validate_code(code)
            if error:
                elapsed = int((_time.monotonic() - start) * 1000)
                _write_response({
                    "id": req_id,
                    "status": "error",
                    "stdout": f"❌ 代码验证失败:\n{error}",
                    "emit_payloads": [],
                    "elapsed_ms": elapsed,
                })
                continue

            # 重置安全关键项（防跨调用篡改）
            _reset_security(
                sandbox_globals, scoped_open,
                _scoped_os, _scoped_shutil, _scoped_import,
            )

            # 执行代码（sandbox_globals 在进程内持续存在，变量保留）
            # 用户输出允许包含任意状态符号，执行状态由执行分支决定。
            status, stdout, emit_payloads = _exec_code(code, sandbox_globals, timeout)

            # 路径协议:cwd=/workspace,所有输出已是虚拟相对路径,不再隐藏

            # 截断只作用于 stdout(emit_payloads 完整传输,绝不截断)
            # 避免 plotly 等大型产物 spec 被拦腰截断导致前端无法渲染
            stdout = truncate_result(stdout, max_result_chars)

            elapsed = int((_time.monotonic() - start) * 1000)
            _write_response({
                "id": req_id,
                "status": status,
                "stdout": stdout,
                "emit_payloads": emit_payloads,
                "elapsed_ms": elapsed,
            })

        except KeyboardInterrupt:
            # SIGINT 中断：用户取消任务时由 KernelManager.interrupt 发送
            # 保持 kernel 存活，变量保留，下次 execute 立即可用
            # 已 emit 的产物仍传回(避免半成品丢失)
            elapsed = int((_time.monotonic() - start) * 1000)
            try:
                _emit_buf = sandbox_globals.get("_emit_buffer") or []
                _write_response({
                    "id": req_id,
                    "status": "interrupted",
                    "stdout": "⏹ 代码执行被用户中断",
                    "emit_payloads": list(_emit_buf),
                    "elapsed_ms": elapsed,
                })
            except (BrokenPipeError, OSError):
                break
        except Exception as e:
            if mount_proof is not None:
                if sandbox_globals.get("_emit_buffer"):
                    break  # 只读协议不接收产物，不能把异常载荷转为可纠正回执
                from services.sandbox.error_format import private_error
                _write_response({
                    "id": req_id, "status": "error", "stdout": "", "emit_payloads": [],
                    "elapsed_ms": int((_time.monotonic() - start) * 1000),
                    "private_error": private_error(e, code),
                })
                break
            from services.sandbox.error_format import format_sandbox_error
            elapsed = int((_time.monotonic() - start) * 1000)
            # 即使异常,已 emit 的产物也传回
            _emit_buf = sandbox_globals.get("_emit_buffer") or []
            _write_response({
                "id": req_id,
                "status": "error",
                "stdout": f"❌ 执行错误:\n{format_sandbox_error(e, code)}",
                "emit_payloads": list(_emit_buf),
                "elapsed_ms": elapsed,
            })


if __name__ == "__main__":
    # 命令行启动：python kernel_worker.py <workspace_dir> <staging_dir> <output_dir> [max_result_chars] [skills_dir]
    import sys as _sys
    if len(_sys.argv) < 4:
        print("Usage: kernel_worker.py <workspace_dir> <staging_dir> <output_dir> [max_result_chars] [skills_dir]",
              file=_sys.stderr)
        _sys.exit(1)

    _workspace = _sys.argv[1]
    _staging = _sys.argv[2]
    _output = _sys.argv[3]
    _max_chars = int(_sys.argv[4]) if len(_sys.argv) > 4 else 8000
    _skills = _sys.argv[5] if len(_sys.argv) > 5 else ""

    if _report_startup:
        _write_response({"id": "__startup__", "phase": "setup"})
    kernel_main(_workspace, _staging, _output, _max_chars, skills_dir=_skills)
