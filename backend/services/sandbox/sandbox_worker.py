"""
沙盒子进程 Worker

独立进程中执行用户代码，实现 cwd 隔离。
由 SandboxExecutor 通过 multiprocessing.Process(spawn) 启动。

通信协议：
  - 输入：函数参数 (code, workspace_dir, staging_dir, output_dir, timeout)
  - 输出：multiprocessing.Queue → (status, result_text)

安全措施：
  - os.chdir(workspace_dir)：进程级 cwd 隔离
  - resource.setrlimit：内存 2GB / CPU 时间限制
  - 精确清理敏感环境变量（黑名单前缀匹配）
  - AST 黑名单 + 运行时白名单（共享 sandbox_constants）
"""

import ast
import io
import math
import json
import signal
import sys
import time as _time
import traceback
from collections import Counter, defaultdict, OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, date, time as dt_time, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path, PurePath
from typing import Any, Dict, Literal


# 预导入数据分析库
try:
    import pandas as pd
    _PANDAS_AVAILABLE = True
except ImportError:
    pd = None
    _PANDAS_AVAILABLE = False

try:
    import matplotlib as _mpl
    _mpl.use("Agg")
    _mpl.rcParams["font.sans-serif"] = [
        "WenQuanYi Micro Hei", "SimHei", "Noto Sans SC",
        "PingFang SC", "Microsoft YaHei", "DejaVu Sans",
    ]
    _mpl.rcParams["axes.unicode_minus"] = False
    import matplotlib.pyplot as _plt
    # 预热字体缓存（避免多进程并发写字体缓存文件）
    _mpl.font_manager.fontManager
    _MATPLOTLIB_AVAILABLE = True
except ImportError:
    _mpl = None
    _plt = None
    _MATPLOTLIB_AVAILABLE = False

# 安全常量 — 唯一定义在 sandbox_constants.py，此处 import
from services.sandbox.sandbox_constants import (
    SAFE_BUILTINS,
    SENSITIVE_ENV_PREFIXES,
    TIMEOUT_MESSAGE,
)
from services.sandbox.validators import truncate_result


# ============================================================
# 文件名纠错（模块级，供 builtins.open 和 sandbox globals 共用）
# ============================================================

def _find_similar_file_global(target_path: str, workspace_dir: str) -> str:
    """文件找不到时，搜索同目录下相似文件名，返回绝对路径

    策略1：去掉空格/连字符/下划线后完全匹配（利润表 - xxx vs 利润表-xxx）
    策略2：同扩展名 + 文件名前缀包含关系（至少前 6 字符匹配）

    返回：匹配文件的绝对路径，或空字符串
    """
    import os as _os
    target_name = _os.path.basename(target_path)
    target_dir = _os.path.dirname(target_path)
    if not target_dir or not _os.path.isdir(target_dir):
        target_dir = _os.path.realpath(workspace_dir)
    if not _os.path.isdir(target_dir):
        return ""
    try:
        entries = _os.listdir(target_dir)
    except OSError:
        return ""
    # 策略1：归一化后完全匹配
    normalized = target_name.replace(" ", "").replace("-", "").replace("_", "").lower()
    for entry in entries:
        entry_normalized = entry.replace(" ", "").replace("-", "").replace("_", "").lower()
        if entry_normalized == normalized and entry != target_name:
            return _os.path.join(target_dir, entry)
    # 策略2：同扩展名 + 文件名前缀包含关系
    target_stem = _os.path.splitext(target_name)[0].replace(" ", "").lower()
    target_ext = _os.path.splitext(target_name)[1].lower()
    for entry in entries:
        entry_ext = _os.path.splitext(entry)[1].lower()
        entry_stem = _os.path.splitext(entry)[0].replace(" ", "").lower()
        if entry_ext == target_ext and (target_stem[:6] in entry_stem or entry_stem[:6] in target_stem):
            return _os.path.join(target_dir, entry)
    return ""


def build_scoped_open(
    workspace_dir: str, staging_dir: str, output_dir: str,
    original_open=None,
    skills_dir: str = "",
):
    """构建带路径解析 + 文件名纠错的 open 函数。

    sandbox_worker 和 kernel_worker 共用此逻辑,避免两处维护。
    返回 scoped_open 函数,调用方赋值给 builtins.open。

    安全边界 = nsjail (生产) / 信任 (本地开发)。
    Python 层只做两件 UX 业务:
      1. 相对路径解析到 workspace cwd (沙盒 cwd 在 worker 进程,LLM 写相对路径)
      2. 文件不存在时自动纠正(workspace → output → staging,带空格/连字符模糊匹配)
    详见 docs/document/TECH_沙盒安全架构.md
    """
    import os

    if original_open is None:
        import builtins
        original_open = builtins.open

    _ws_dir = workspace_dir

    def _scoped_open(path, mode="r", *args, **kwargs):
        path_str = str(path)
        # 相对路径解析到 workspace
        if not os.path.isabs(path_str):
            path_str = os.path.join(_ws_dir, path_str)
        resolved = os.path.realpath(path_str)
        # 文件不存在时自动纠错：workspace → output_dir → staging_dir
        if "r" in mode and not os.path.exists(resolved):
            _basename = os.path.basename(resolved)
            suggestion = _find_similar_file_global(resolved, _ws_dir)
            if not suggestion:
                for _fallback_dir in (output_dir, staging_dir):
                    if not _fallback_dir:
                        continue
                    _alt = os.path.join(_fallback_dir, _basename)
                    if os.path.exists(_alt):
                        suggestion = _alt
                        break
                    _alt_suggestion = _find_similar_file_global(
                        _alt, _fallback_dir,
                    )
                    if _alt_suggestion:
                        suggestion = _alt_suggestion
                        break
            if suggestion and os.path.exists(suggestion):
                import sys as _sys
                print(
                    f"[sandbox] 文件名自动纠正: {path} → "
                    f"{os.path.basename(suggestion)}",
                    file=_sys.stderr,
                )
                return original_open(suggestion, mode, *args, **kwargs)
            msg = f"文件不存在: {path}"
            if suggestion:
                msg += f"。你是否要找: {os.path.basename(suggestion)}？"
            raise FileNotFoundError(msg)
        return original_open(resolved, mode, *args, **kwargs)

    return _scoped_open


# ============================================================
# 子进程环境准备
# ============================================================

def _clean_env():
    """清理敏感环境变量（精确前缀匹配，不误删无关变量）"""
    import os
    for key in list(os.environ.keys()):
        if any(key.startswith(prefix) for prefix in SENSITIVE_ENV_PREFIXES):
            del os.environ[key]


def _apply_resource_limits():
    """限制子进程资源（Linux only，macOS 部分限制不生效）"""
    try:
        import resource
        # 进程/线程数量限制(防 fork bomb,允许库创建工作线程)
        # 生产环境内存/CPU 由 nsjail cgroup 控制 (sandbox.cfg cgroup_mem_max),
        # 此处 setrlimit 仅作为本地 macOS 开发的轻量兜底,不再设 RLIMIT_AS
        # (macOS 不支持 + Python 内部分配易触发 false positive,生产由 cgroup 替代)
        try:
            limits = resource.getrlimit(resource.RLIMIT_NPROC)
            cap = min([32] + [n for n in limits if n != resource.RLIM_INFINITY])
            resource.setrlimit(resource.RLIMIT_NPROC, (cap, cap))
            if sys.platform.startswith("linux") and resource.getrlimit(resource.RLIMIT_NPROC) != (cap, cap):
                raise RuntimeError("sandbox process limit not applied")
        except (ValueError, OSError, AttributeError):
            if sys.platform.startswith("linux"):
                raise
    except ImportError:
        pass  # Windows 无 resource 模块


@dataclass
class _ReadWarnings:
    large: bool = False
    limited: bool = False
    closed: bool = False
    ambiguous_encoding: bool = False
    pending: set = field(default_factory=set)


_read_warnings: ContextVar[_ReadWarnings | None] = ContextVar("_read_warnings", default=None)


_CSV_WINDOW = 8192
_CSV_CONFLICT = "CSV 分列依据冲突，请明确指定 sep 或 delimiter。"


def _csv_sample_sep(sample, *, check, full):
    """只核对本次嗅探窗口，不推断字段语义。"""
    import csv

    try:
        sep = csv.Sniffer().sniff(sample).delimiter
    except csv.Error:
        sep = ","  # 未嗅出时，实际读取仍按逗号解析
    if not check:
        return sep

    def records(text, delimiter):
        stream = io.StringIO(text, newline="")
        rows, spans = [], []
        start = 0
        try:
            for row in csv.reader(stream, delimiter=delimiter, strict=True):
                end = stream.tell()
                if full and end == len(text) and not text.endswith(("\n", "\r")):
                    break  # 窗口可能在逻辑记录中间结束
                if row:
                    rows.append(row)
                    spans.append((start, end))
                start = end
        except csv.Error:
            pass  # 不把未闭合的记录计入证据
        return rows, spans

    rows, spans = records(sample, sep)
    if sep == '"':
        commas, _ = records(sample, ",")
        if commas and all(len(row) == 1 for row in commas):
            return None
    if len(rows) < 2:
        if full and not rows and not any(c in sample for c in '\r\n"'):
            fields = sample.split(sep)
            values = [field for field in fields if field]
            if not values:
                raise ValueError(_CSV_CONFLICT)
            if len(values) == 1:
                before, _, after = sample.partition(values[0])
                if max(len(before), len(after)) - 1 > len(values[0]):
                    raise ValueError(_CSV_CONFLICT)
        return sep

    header, *data = rows
    if len(data[0]) > len(header):
        if sep != "," and len(header) == 1 and all(not any(row) for row in data):
            commas, boundaries = records(sample, ",")
            if boundaries == spans and all(len(row) == 1 and row[0] for row in commas):
                return None  # 仅数据中的重复值被当成分隔符，拆后全空
        raise ValueError(_CSV_CONFLICT)
    if len(data) >= 2 and len(header) > 1 and all(len(row) == len(header) for row in data):
        # 根据严格解析出的字段长度还原原文切分位置，双写引号占两个字符。
        def positions(parsed):
            for row, (pos, _) in zip(parsed, spans):
                for index, field in enumerate(row):
                    quoted = sample.startswith('"', pos)
                    end = pos + len(field) + (field.count('"') + 2 if quoted else 0)
                    yield pos, end, quoted, index < len(row) - 1
                    pos = end + 1

        protected = set()
        for start, end, quoted, _ in positions(rows):
            if quoted:
                protected.update(range(start, end))
        empty_column = any(header) and any(not any(column) for column in zip(*data))
        for other in ",;|\t":
            data_only = other not in sample[slice(*spans[0])]
            if other == sep or (data_only and (not empty_column or other not in sample)):
                continue
            alternate, boundaries = records(sample, other)
            if boundaries != spans:
                continue
            width = len(alternate[1])
            # 另一个分隔符只在数据中出现时，仅在主解析有整列空值时核对。
            if (width < 2 or len(alternate[0]) != (1 if data_only else width)
                    or any(len(row) != width for row in alternate[1:])):
                continue
            if all(end not in protected for _, end, _, cut in positions(alternate) if cut):
                raise ValueError(_CSV_CONFLICT)
    return sep


def _build_sandbox_globals(workspace_dir: str, staging_dir: str, output_dir: str, skills_dir: str = "", *, text_only=False) -> Dict[str, Any]:
    """构建受限执行环境（在子进程中调用）"""
    import builtins as _builtins
    from services.sandbox.scoped_os import (
        build_scoped_os, build_scoped_shutil, build_scoped_pathlib,
    )
    from services.sandbox.sandbox_constants import make_restricted_import

    # 构建 scoped os/shutil/pathlib(路径解析 + 删除拦截引导用 file_delete)
    scoped_os, check_path = build_scoped_os(workspace_dir, staging_dir, output_dir)
    scoped_shutil = build_scoped_shutil(check_path)
    scoped_pathlib = build_scoped_pathlib(scoped_os)
    scoped_import = make_restricted_import({
        "os": scoped_os, "shutil": scoped_shutil, "pathlib": scoped_pathlib,
    })

    # builtins 必须 copy 后替换 __import__（不污染全局 SAFE_BUILTINS）
    safe = SAFE_BUILTINS.copy()
    safe["__import__"] = scoped_import
    g: Dict[str, Any] = {"__builtins__": safe}

    # 注入 scoped os/shutil
    g["os"] = scoped_os
    g["shutil"] = scoped_shutil

    # 标准库
    g["math"] = math
    g["json"] = json
    g["datetime"] = datetime
    g["timedelta"] = timedelta
    g["date"] = date
    g["time"] = dt_time
    g["timezone"] = timezone
    g["Decimal"] = Decimal
    g["ROUND_HALF_UP"] = ROUND_HALF_UP
    g["Counter"] = Counter
    g["defaultdict"] = defaultdict
    g["OrderedDict"] = OrderedDict

    # pandas 读取增强管道
    # 对标行业标准：底层自动处理数据格式，提示词只描述环境能力
    if _PANDAS_AVAILABLE:
        _DEFAULT_NROWS = 2000
        _SIZE_WARN_BYTES = 500 * 1024 * 1024  # 500MB

        def _check_file_size(file_arg):
            """PRE-READ 文件大小预检"""
            import os as _os
            try:
                path = str(file_arg)
                if _os.path.isfile(path):
                    size = _os.path.getsize(path)
                    if size > _SIZE_WARN_BYTES:
                        warnings = _read_warnings.get()
                        if warnings is not None and not warnings.closed:
                            warnings.large = True
            except Exception:
                pass

        def _nrows_read(original_fn, args, kwargs):
            default_limit = "nrows" not in kwargs
            if default_limit:
                kwargs["nrows"] = _DEFAULT_NROWS
            elif kwargs["nrows"] is None:
                del kwargs["nrows"]
            result = original_fn(*args, **kwargs)
            if default_limit:
                frames = result.values() if isinstance(result, dict) else (result,)
                if any(len(frame) >= _DEFAULT_NROWS for frame in frames):
                    warnings = _read_warnings.get()
                    if warnings is not None and not warnings.closed:
                        warnings.limited = True
            return result

        def _wrap_pd_read_excel(original_fn):
            """read_excel 管道：预检 → 引擎 → 读取 → 限行提示"""
            import functools

            @functools.wraps(original_fn)
            def wrapper(*args, **kwargs):
                file_arg = args[0] if args else kwargs.get("io") or kwargs.get("filepath_or_buffer")
                # ① 文件大小预检
                if file_arg is not None:
                    _check_file_size(file_arg)
                if isinstance(file_arg, (str, PurePath)):
                    from services.sandbox.input_checks import _MAX_EXCEL_FILE_SIZE_MB, validate_xlsx_safety
                    with open(file_arg, "rb") as source:
                        actual = Path(source.name)
                        zipped = source.read(2) == b"PK"
                    if actual.stat().st_size > _MAX_EXCEL_FILE_SIZE_MB * 1024**2:
                        raise ValueError(f"Excel 超过 {_MAX_EXCEL_FILE_SIZE_MB} MiB 上限，请拆分后读取")
                    if zipped or actual.suffix.lower() in {".xlsx", ".xlsm", ".xlsb"}:
                        validate_xlsx_safety(str(actual))
                kwargs.setdefault("engine", "calamine")
                return _nrows_read(original_fn, args, kwargs)
            return wrapper

        def _wrap_pd_read_csv(original_fn):
            """read_csv 管道：预检 → 编码检测 → 分隔符检测 → 读取 → 限行提示"""
            import functools

            @functools.wraps(original_fn)
            def wrapper(*args, **kwargs):
                file_arg = args[0] if args else kwargs.get("filepath_or_buffer")
                chunk = kwargs.get("chunksize")
                if chunk is not None or kwargs.get("iterator"):
                    if (type(chunk) is not int or chunk <= 0 or not isinstance(file_arg, (str, PurePath))
                            or len(args) > 1 or (args and "filepath_or_buffer" in kwargs)):
                        raise ValueError("请使用文件路径和正整数 chunksize，iterator=True 也需要指定块大小")
                    if "sep" in kwargs and "delimiter" in kwargs:
                        raise ValueError("sep 与 delimiter 只能指定一个")
                if kwargs.get("nrows", _DEFAULT_NROWS) is None and (
                    len(args) > 1 or (args and "filepath_or_buffer" in kwargs)
                    or ("sep" in kwargs and "delimiter" in kwargs)
                ):
                    raise ValueError("全量读取请只指定一个文件和一种分隔符")
                # ① 文件大小预检
                if file_arg is not None:
                    _check_file_size(file_arg)
                # ② 编码检测：未指定 → chardet 自动检测
                if "encoding" not in kwargs and file_arg is not None:
                    from services.sandbox.input_checks import detect_encoding
                    enc = detect_encoding(str(file_arg))
                    if enc is None:
                        warnings = _read_warnings.get()
                        if warnings is not None and not warnings.closed:
                            warnings.ambiguous_encoding = True
                        else:
                            import warnings as _warnings
                            _warnings.warn("CSV 编码不确定，请核对原文并指定 encoding", UserWarning)
                    elif enc.lower() not in ("utf-8", "ascii"):
                        kwargs["encoding"] = enc
                # ③ 分隔符检测：未指定 → csv.Sniffer
                retry_sample = None
                if "sep" not in kwargs and "delimiter" not in kwargs and file_arg is not None:
                    custom = {"quotechar", "quoting", "escapechar", "doublequote", "dialect",
                              "skiprows", "skipfooter", "comment", "names", "lineterminator",
                              "skipinitialspace", "skip_blank_lines", "index_col", "encoding_errors"}
                    check = kwargs.get("header", "infer") in ("infer", 0) and custom.isdisjoint(kwargs)
                    try:
                        enc = kwargs.get("encoding", "utf-8")
                        with open(str(file_arg), encoding=enc, errors="surrogateescape" if check else "ignore") as _f:
                            sample = _f.read(_CSV_WINDOW)
                    except Exception:
                        pass
                    else:
                        full = len(sample) == _CSV_WINDOW
                        if check and any(0xDC80 <= ord(c) <= 0xDCFF for c in sample):
                            # 不以丢字样本判冲突。先让原读取尝试解码。
                            if "encoding" not in kwargs:
                                retry_sample = sample.encode("utf-8", "surrogateescape")
                        else:
                            sep = _csv_sample_sep(sample, check=check, full=full)
                            if sep and sep != ",":
                                kwargs["sep"] = sep
                # ④⑤⑥ 读取 + 限行提示（含 UnicodeDecodeError 降级 GBK）
                def read(options):
                    if chunk is not None:
                        from services.sandbox.csv_chunks import CsvChunks
                        return CsvChunks(original_fn, file_arg, options, _read_warnings.get())
                    if (options.get("nrows", _DEFAULT_NROWS) is None
                            and isinstance(file_arg, (str, PurePath))):
                        from services.sandbox.csv_chunks import read_complete
                        return read_complete(original_fn, file_arg, options)
                    return _nrows_read(original_fn, args, options)

                try:
                    return read(kwargs.copy())
                except UnicodeDecodeError:
                    if "encoding" in kwargs:
                        raise
                retry = {**kwargs, "encoding": "gbk"}
                if retry_sample is not None:
                    import codecs
                    try:
                        sample = codecs.getincrementaldecoder("gbk")().decode(retry_sample, final=not full)
                    except UnicodeDecodeError:
                        pass  # 交给原读取报告解码失败
                    else:
                        sep = _csv_sample_sep(sample, check=True, full=full)
                        if sep and sep != ",":
                            retry["sep"] = sep
                return read(retry)
            return wrapper

        class _PandasProxy:
            """pd 代理：Excel 引擎、CSV 编码与分隔符、默认限行"""
            def __init__(self, real_pd):
                self._pd = real_pd
                self.read_excel = _wrap_pd_read_excel(real_pd.read_excel)
                self.read_csv = _wrap_pd_read_csv(real_pd.read_csv)

            def __getattr__(self, name):
                return getattr(self._pd, name)

        g["pd"] = _PandasProxy(pd)
        g["DataFrame"] = pd.DataFrame
        g["Series"] = pd.Series

    # matplotlib
    if _MATPLOTLIB_AVAILABLE:
        g["plt"] = _plt
        g["matplotlib"] = _mpl

    g["Path"] = Path

    # 路径协议:cwd=workspace,AI 用相对路径"上传/x" "下载/x" "staging/x"
    # 目录存在性由主进程 core/workspace.resolve_* 契约保证,子进程不再 mkdir

    # DuckDB 磁盘模式预注入：数据全程在磁盘，内存只做缓存
    # 关键：DuckDB 在容器内无法正确读 cgroup（issue #15080），
    # 必须显式 SET memory_limit，否则 DuckDB 会默认按宿主机 80% 内存自适应。
    # 沙盒 cgroup 上限 4GB（deploy/sandbox.cfg），DuckDB 给 3GB，留 1GB 给 Python + pandas。
    if staging_dir and not text_only:
        g["duckdb_excel_available"] = False
        try:
            import duckdb as _duckdb
            _db_path = str(Path(staging_dir) / ".duckdb.db")
            _temp_dir = str(Path(staging_dir) / ".duckdb_temp")
            Path(_temp_dir).mkdir(parents=True, exist_ok=True)
            _con = _duckdb.connect(_db_path)
            _con.execute("SET memory_limit = '3GB'")
            _con.execute(f"SET temp_directory = '{_temp_dir}'")
            # 通过 duckdb.default_connection.execute 显式使用受限连接。
            _duckdb.default_connection = _con
            g["duckdb"] = _duckdb
            from services.sandbox.duckdb_excel import enable_excel
            g["duckdb_excel_available"] = enable_excel(_con)
        except Exception:
            pass  # duckdb 不可用时降级，不影响其他功能

    # sandbox globals 的 open 直接用 builtins.open
    # builtins.open 已在 sandbox_worker_entry 中被替换为 _global_scoped_open
    # 统一处理：路径解析 + 安全检查 + 文件名纠错
    # pandas/docx/pptx/pdfplumber 等库内部调用的 open() 也自动受益
    g["open"] = _builtins.open

    # 路径协议:AI 用相对路径 + attachments XML 给完整字符串,无需 get_file 兜底
    # 长对话上下文丢失时,AI 主动调 file_search 工具(Agent 层)探索

    # emit 协议:沙盒主动声明产物 → buffer 收集 → _exec_code 返回 (stdout, payloads)
    # → kernel_worker JSON-Line IPC 独立字段(stdout vs emit_payloads)
    # 见 services/sandbox/emit_protocol.py(流派 2 多字段协议)
    if text_only:
        g["_emit_buffer"] = []
        return g
    from services.sandbox.emit_protocol import install_emit_in_globals
    g["_emit_buffer"] = []  # _exec_code 每次执行前 clear,收尾时读
    install_emit_in_globals(g, g["_emit_buffer"])

    # 自动 hook(行业范本):plt.show() / plotly fig.show() / altair Chart 无感 emit
    # 让 LLM 不显式调 emit 也能自动渲染(对标 matplotlib_inline post_execute)
    try:
        from services.sandbox.emit_auto_hooks import (
            install_ipython_display_shim,
            install_matplotlib_hook,
        )
        install_ipython_display_shim(g, g["_emit_buffer"], output_dir=output_dir)  # plotly/altair/img/html
        if output_dir:
            install_matplotlib_hook(g, output_dir, g["_emit_buffer"])  # matplotlib
    except Exception as e:
        # hook 失败不阻断沙盒运行
        import sys as _sys
        _sys.stderr.write(f"[sandbox] emit auto hook 失败: {e}\n")

    return g


# ============================================================
# 代码执行（同步，在子进程中运行）
# ============================================================

def _exec_code(
    code: str, sandbox_globals: Dict[str, Any], timeout: float,
) -> tuple[Literal["ok", "error", "timeout"], str, list[Dict[str, Any]]]:
    """将代理读取提示绑定到本次调用，不能写入进程的协议输出流。"""
    warnings = _ReadWarnings()
    token = _read_warnings.set(warnings)
    try:
        status, stdout, payloads = _execute_cell(code, sandbox_globals, timeout)
    finally:
        # 复制过的上下文仍可能持有本次对象，先关闭再恢复上层绑定。
        warnings.closed = True
        _read_warnings.reset(token)
        for reader in warnings.pending:
            reader.close()

    if status == "ok":
        hints = []
        if warnings.large:
            hints.append("本次至少一个输入大于 500 MiB。")
        if warnings.limited:
            hints.append("本次至少一次读取达到 2,000 行限制，是否还有后续行未知。")
        if warnings.ambiguous_encoding:
            hints.append("CSV 编码不确定，已按 UTF-8 或 GBK 严格解码，请核对中文并按原件指定 encoding。")
        if warnings.pending:
            hints.append("本次至少一次 CSV 分块读取未确认到达文件末尾，不可据此认定已读全。")
        if hints:
            stdout = "\n".join([*hints, stdout])
    return status, stdout, payloads


def _execute_cell(
    code: str, sandbox_globals: Dict[str, Any], timeout: float,
) -> tuple[Literal["ok", "error", "timeout"], str, list[Dict[str, Any]]]:
    """执行代码，返回 (status, stdout, emit_payloads)。运行时异常由外层处理。

    流派 2 多字段协议(对齐 OpenAI/Anthropic Code Execution):
      - stdout: print 输出 + 错误信息 + 超时消息,受截断管控(进 LLM 上下文)
      - emit_payloads: 结构化产物(chart/file/image/table),独立通道,完整传输
        (不进 LLM 上下文,直接走前端 ChartBlock/TableBlock 等渲染)

    错误/超时时 emit_payloads 仍返回已收集的部分(避免半成品丢失)。
    """
    tree = ast.parse(code, mode="exec")

    # 不支持 await（子进程无 event loop）
    has_await = any(
        isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith))
        for node in ast.walk(tree)
    )
    if has_await:
        return "error", "❌ 子进程沙盒不支持 async/await 语法", []

    # stdout 重定向
    stdout_buffer = io.StringIO()
    sandbox_globals["print"] = lambda *args, **kwargs: print(
        *args, **kwargs, file=stdout_buffer,
    )

    # emit 协议:执行前 clear buffer(避免上轮残留)
    _emit_buf = sandbox_globals.get("_emit_buffer")
    if _emit_buf is not None:
        _emit_buf.clear()

    # 超时 trace。它能中断大多数 Python 字节码循环，但在部分 CPython
    # 版本/优化路径下不能可靠地产生 line event，因此再加 Unix 实时定时器
    # 作为硬截止时间。两层都在这里收口，kernel worker 和直接调用保持一致。
    deadline = _time.monotonic() + timeout

    def _timeout_trace(frame, event, arg):
        if _time.monotonic() > deadline:
            raise TimeoutError("sandbox execution timeout")
        return _timeout_trace

    old_trace = sys.gettrace()
    alarm_installed = False
    old_alarm_handler = None
    old_alarm_timer = (0.0, 0.0)

    def _signal_timeout(_signum, _frame):
        raise TimeoutError("sandbox execution timeout")

    try:
        old_alarm_handler = signal.getsignal(signal.SIGALRM)
        old_alarm_timer = signal.getitimer(signal.ITIMER_REAL)
        signal.signal(signal.SIGALRM, _signal_timeout)
        signal.setitimer(signal.ITIMER_REAL, max(float(timeout), 0.001))
        alarm_installed = True
    except (AttributeError, OSError, ValueError):
        # Windows or a non-main thread cannot use SIGALRM; retain the trace
        # fallback there. The surrounding process-level sandbox remains the
        # final resource boundary.
        alarm_installed = False

    sys.settrace(_timeout_trace)
    try:
        last_expr_value = None
        last_expr_displayed = False  # 是否触发了富表示(走 emit_buffer)
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last_node = tree.body.pop()
            if tree.body:
                exec(compile(tree, "<sandbox>", "exec"), sandbox_globals)
            expr_code = compile(
                ast.Expression(body=last_node.value), "<sandbox>", "eval",
            )
            last_expr_value = eval(expr_code, sandbox_globals)

            # Engine A 扩展(对齐 Jupyter InteractiveShell):
            # cell 最后一行是表达式且值非 None → 尝试自动 display
            # 触发对象的 _repr_mimebundle_/_repr_html_/_repr_png_/... 富表示,
            # 让 df.head() / fig / im.show() 等无需显式 emit/print 也能渲染。
            if last_expr_value is not None and _emit_buf is not None:
                _buf_size_before = len(_emit_buf)
                try:
                    import IPython.display as _ip_display
                    _ip_display.display(last_expr_value)
                    # 富表示触发(buffer 长度增加) → 不再 str() 重复输出
                    if len(_emit_buf) > _buf_size_before:
                        last_expr_displayed = True
                except Exception:
                    pass  # display 失败 fallback 到 str(value)
        else:
            exec(compile(tree, "<sandbox>", "exec"), sandbox_globals)
    except TimeoutError:
        # 超时:返回已收集的 emit 部分(避免半成品丢失)
        emit_snapshot = list(_emit_buf) if _emit_buf else []
        return "timeout", TIMEOUT_MESSAGE.format(timeout=timeout), emit_snapshot
    finally:
        sys.settrace(old_trace)
        if alarm_installed:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, old_alarm_handler)
            if old_alarm_timer != (0.0, 0.0):
                signal.setitimer(signal.ITIMER_REAL, *old_alarm_timer)
        if _MATPLOTLIB_AVAILABLE:
            _plt.close("all")

    # 组合 stdout (不再拼 [EMIT] marker —— 产物走独立 emit_payloads 通道)
    stdout_text = stdout_buffer.getvalue()

    parts = []
    if stdout_text.strip():
        parts.append(stdout_text.rstrip())
    # 如果最后表达式已通过 display() 触发富表示走 emit_buffer,
    # 不再重复 str() 输出到 stdout(避免文字 + 图同时出现)
    if last_expr_value is not None and not last_expr_displayed:
        parts.append(str(last_expr_value))

    stdout_result = "\n".join(parts) if parts else "代码执行成功（无输出）"
    emit_payloads = list(_emit_buf) if _emit_buf else []
    return "ok", stdout_result, emit_payloads
