"""
沙盒执行器工厂

构建纯计算沙盒（SandboxExecutor），仅注册计算和文件读取能力。
数据获取函数（ERP 翻页、搜索等）已迁移到 services/agent/tool_executor.py。
"""

import hashlib
import os
from typing import Any, Dict, Optional

from services.sandbox.executor import SandboxExecutor


def build_sandbox_environment() -> dict[str, str]:
    """构造不携带数据库、Provider 或 KEK 密钥的子进程环境。"""
    from services.sandbox.sandbox_constants import SENSITIVE_ENV_PREFIXES

    environment = {
        key: value for key, value in os.environ.items()
        if not any(key.startswith(prefix) for prefix in SENSITIVE_ENV_PREFIXES)
    }
    environment["MPLCONFIGDIR"] = "/tmp/everydayai-matplotlib"
    environment["XDG_CACHE_HOME"] = "/tmp/everydayai-cache"
    return environment


def build_sandbox_executor(
    timeout: float = 120.0,
    max_result_chars: int = 8000,
    user_id: str = "",
    org_id: Optional[str] = None,
    conversation_id: str = "",
    files_dict: Optional[Dict[str, str]] = None,  # 兼容保留,已不使用
    kernel_manager=None,
    managed_task: bool = False,
    scheduled_view=None,
) -> SandboxExecutor:
    """构建沙盒执行器(Kernel 模式)。

    产物协议:LLM 在沙盒里调 emit_chart/diagram/file/image/table 主动声明产物 →
    sandbox 收集到 emit_payloads → kernel JSON-Line IPC 独立字段透传 →
    AgentResult.emit_payloads(流派 2 多字段协议,对齐 OpenAI Code Interpreter)。
    """
    from core.config import get_settings as _get_settings
    from pathlib import Path

    _file_settings = _get_settings()
    _conv_id = conversation_id or "default"

    from core.workspace import (
        resolve_workspace_dir, resolve_output_dir, resolve_staging_dir,
    )
    if scheduled_view is not None:
        scheduled_view.check()
        if scheduled_view.identity[:3] != (user_id, org_id, conversation_id):
            raise PermissionError("SCHEDULED_SCOPE_CHANGED")
        _conv_id = scheduled_view.kernel_id
        root = scheduled_view.root if scheduled_view.preflight else scheduled_view.host
        _workspace_dir = str(root)
        _output_dir = str(root / "下载")
        _staging_dir = str(scheduled_view.staging)
    else:
        _workspace_dir = resolve_workspace_dir(
            _file_settings.file_workspace_root, user_id, org_id,
        )
        _output_dir = resolve_output_dir(
            _file_settings.file_workspace_root, user_id, org_id,
        )
        _staging_dir = resolve_staging_dir(
            _file_settings.file_workspace_root, user_id, org_id, _conv_id,
        )

    _skills_dir = str(Path(__file__).resolve().parent.parent.parent / "skills")

    executor = SandboxExecutor(
        timeout=timeout,
        max_result_chars=max_result_chars,
        output_dir=_output_dir,
        staging_dir=_staging_dir,
        workspace_dir=_workspace_dir,
        kernel_manager=kernel_manager,
        conversation_id=_conv_id if scheduled_view is not None else conversation_id,
        skills_dir=_skills_dir,
        user_id=user_id,
        org_id=org_id,
        managed_task=managed_task,
    )
    if scheduled_view is not None:
        executor._scheduled_view = scheduled_view
    return executor


def compute_code_hash(code: str) -> str:
    """计算代码 MD5 指纹（执行日志去重用）"""
    return hashlib.md5(code.strip().encode()).hexdigest()[:12]
