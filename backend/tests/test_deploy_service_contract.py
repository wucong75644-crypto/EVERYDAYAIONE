"""生产部署脚本的服务生命周期契约。"""

import runpy
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest


SCRIPT = (
    Path(__file__).resolve().parents[2] / "deploy/deploy.sh"
).read_text()


def test_backend_deploy_restarts_all_required_services() -> None:
    for service in (
        "everydayai-backend",
        "everydayai-sync",
        "everydayai-wecom",
        "everydayai-conversation-actor",
    ):
        assert service in SCRIPT
    assert 'sudo systemctl restart "$service"' in SCRIPT
    assert 'sudo systemctl is-active --quiet "$service"' in SCRIPT


def test_backend_deploy_has_bounded_readiness_check() -> None:
    assert "seq 1 20" in SCRIPT
    assert "http://127.0.0.1:8000/api/health" in SCRIPT
    assert "后端 readiness 超时" in SCRIPT


def test_skill_catalog_release_prepares_the_personal_submount_on_existing_nas() -> None:
    setup_script = (
        Path(__file__).resolve().parents[2] / "deploy/ensure-skill-personal-storage.sh"
    ).read_text()
    assert "prepare_skill_personal_mount()" in SCRIPT
    assert 'prepare_skill_personal_mount' in SCRIPT
    assert 'remote_exec sudo bash -s < deploy/ensure-skill-personal-storage.sh' in SCRIPT
    assert 'personal_alias="$workspace_root/.platform-skills/personal"' in setup_script
    assert 'expected_personal_source="${platform_source%/}/personal"' in setup_script
    assert 'cp -a "$fstab" "$backup"' in setup_script
    assert 'mount "$personal_mount"' in setup_script
    assert 'stat -c \'%u:%g:%a\' "$personal_mount"' in setup_script
    assert 'if [[ -L "$personal_alias" ]]' in setup_script
    assert 'stat -c \'%i\' "$personal_alias"' in setup_script
    assert 'install -D -m 0644 "$dropin_source" "$dropin_target"' in SCRIPT
    assert 'effective_read_only_paths=$(sudo systemctl show everydayai-backend -p ReadOnlyPaths --value)' in SCRIPT
    assert '未保留 Skill 存储根目录只读保护' in SCRIPT
    assert 'systemctl daemon-reload' in SCRIPT
    main_body = SCRIPT[SCRIPT.rindex('main() {'):SCRIPT.rindex('# 执行主函数')]
    assert main_body.index('remote_exec /var/www/everydayai/backend/venv/bin/python -') < main_body.index('prepare_skill_personal_mount')
    assert main_body.index('build_backend\n') < main_body.index('deploy_phase=remote_mutation')
    assert main_body.index('deploy_phase=remote_mutation') < main_body.index('prepare_scheduled_task_cutover\n')
    assert main_body.index('prepare_scheduled_task_cutover\n') < main_body.index('prepare_skill_personal_mount\n') < main_body.index('sync_backend\n')


def test_rsync_preserves_runtime_and_sensitive_files() -> None:
    for excluded in (
        ".env*",
        "*.db",
        "*.sqlite",
        "*.sqlite3",
        "tmp/",
        "outputs/",
        "external/mediacrawler",
    ):
        assert f"--exclude '{excluded}'" in SCRIPT


def test_missing_required_service_fails_deployment() -> None:
    assert "缺少必需服务" in SCRIPT
    assert 'systemctl list-unit-files "${service}.service"' in SCRIPT


def test_backend_deploy_does_not_install_chart_runtime() -> None:
    assert "setup-chart-runtime" not in SCRIPT
    assert "playwright" not in SCRIPT


def test_deploy_pins_local_python_312_and_remote_python_311(monkeypatch, tmp_path) -> None:
    assert 'EVERYDAYAI_PYTHON_BIN="${EVERYDAYAI_PYTHON_BIN:-python3.12}"' in SCRIPT
    assert 'EVERYDAYAI_REQUIRED_PYTHON="${EVERYDAYAI_REQUIRED_PYTHON:-3.12}"' in SCRIPT
    assert 'if [ "$actual_version" != "$EVERYDAYAI_REQUIRED_PYTHON" ]; then' in SCRIPT
    assert SCRIPT.index('\n        validate_release_python\n') < SCRIPT.index('\n    prepare_dependencies\n')
    assert '"$EVERYDAYAI_PYTHON_BIN" scripts/ci/release_tests.py "$scope" prepare' in SCRIPT
    ci = Path(__file__).resolve().parents[2] / "scripts/ci"
    monkeypatch.syspath_prepend(str(ci))
    assert 'prepare(ROOT, common, side, sys.executable)' in (ci / "release_tests.py").read_text()
    prepare = runpy.run_path(str(ci / "release_environment.py"))["prepare"]
    interpreter = "/fixture/python3.12"
    backend = tmp_path / "backend"
    backend.mkdir()
    with patch.object(subprocess, "run") as create, patch.object(
        subprocess, "check_output"
    ) as version:
        version.side_effect = lambda args, **kw: b"Python 3.12" if args[0] == interpreter else b"Python 3.11"
        with pytest.raises(RuntimeError, match="Unexpected virtual environment interpreter"):
            prepare(tmp_path, tmp_path, "backend", interpreter)
        create.assert_called_once_with([interpreter, "-m", "venv", "venv"], cwd=backend, check=True)
        version.assert_any_call((str(backend / "venv/bin/python"), "-VV"), cwd=backend)
        version.assert_any_call((interpreter, "-VV"), cwd=backend)

    assert 'venv/bin/python -m pip install -q --retries 1 --timeout 15 -r requirements.txt' in SCRIPT
    assert 'venv/bin/python -m pip install -q --index-url https://pypi.org/simple --retries 2 --timeout 30 -r requirements.txt' in SCRIPT
    assert 'python3.11 -m venv venv' in SCRIPT
    assert 'python3 -m venv venv' not in SCRIPT
    assert '\n    pip install -q -r requirements.txt' not in SCRIPT
    assert '\n        pip install -q -r requirements.txt' not in SCRIPT


def test_local_backend_tests_use_safe_configuration_without_real_database(monkeypatch) -> None:
    assert 'runner="${EVERYDAYAI_PYTHON_BIN:-python3}"' in SCRIPT
    assert '"$runner" scripts/ci/release_tests.py "$scope" "$mode"' in SCRIPT
    assert '"$runner" scripts/ci/release_tests.py full auto' in SCRIPT
    ci = Path(__file__).resolve().parents[2] / "scripts/ci"
    monkeypatch.syspath_prepend(str(ci))
    for key in ("DATABASE_URL", "JWT_SECRET_KEY", "DASHSCOPE_API_KEY", "REDIS_URL",
                "PYTEST_ADDOPTS", "FILE_WORKSPACE_ROOT"):
        monkeypatch.setenv(key, "untrusted")
    runner = runpy.run_path(str(ci / "release_tests.py"))
    command = runner["selection"]("full", [])["backend"]
    assert command[:3] == ["venv/bin/python", "-m", "pytest"]
    assert "--ignore=tests/test_wecom_concurrent_safety.py" in command
    workspaces = []

    def check_env(env):
        assert env["DATABASE_URL"] == "postgresql://test"
        assert env["JWT_SECRET_KEY"] == env["DASHSCOPE_API_KEY"] == "test"
        assert env["APP_ENV"] == "testing"
        assert "REDIS_URL" not in env and "PYTEST_ADDOPTS" not in env
        workspace = Path(env["FILE_WORKSPACE_ROOT"])
        assert workspace.is_absolute() and workspace.is_dir()
        assert workspace.name == "everydayai-test-workspace"
        assert Path(env["MPLCONFIGDIR"]) == workspace.parent / "everydayai-mpl-cache"
        return workspace

    def warm(args, *, cwd, env, check):
        assert args[:2] == ["venv/bin/python", "-c"] and check
        workspaces.append(check_env(env))

    def run_tests(args, *, cwd, env):
        assert args[:3] == command[:3]
        workspace = check_env(env)
        assert workspace == workspaces[-1]
        report = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")))
        assert report.parent == workspace.parent
        report.write_text('<testsuite><testcase name="ok" file="tests/test_fixture.py"/></testsuite>')
        return 0

    with patch.object(subprocess, "run", warm), patch.object(subprocess, "call", run_tests):
        for _ in range(2):
            phase = {}
            runner["execute"]("backend", command, phase)
            assert phase["status"] == "passed"
            assert not workspaces[-1].parent.exists()
    assert len(set(workspaces)) == 2
