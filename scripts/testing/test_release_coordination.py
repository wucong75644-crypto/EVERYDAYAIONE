#!/usr/bin/env python3
"""Production coordination tests using only local Git remotes and a fake SSH."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


SOURCE = Path(__file__).resolve().parents[2]


class ReleaseCoordinationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="release-coordination-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repository = self.root / "repository"
        self.remote = self.root / "remote.git"
        # Exercise remote argument quoting, including shell metacharacters.
        self.production = self.root / "production ' quoted ; literal"
        self.production.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.ssh_log = self.root / "ssh-actions.log"
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "FAKE_SSH_LOG": str(self.ssh_log),
            "FAKE_PRODUCTION": str(self.production),
        }
        ssh = self.bin / "ssh"
        ssh.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, shlex, subprocess, sys, time\n"
            "arguments = sys.argv[1:]\n"
            "host_index = arguments.index('test@example.invalid')\n"
            "remote_arguments = arguments[host_index + 1:]\n"
            "if remote_arguments and remote_arguments[0].endswith('/python') and remote_arguments[-1] == '-':\n"
            "    script = sys.stdin.read()\n"
            "    assert 'verify_identity' in script, script\n"
            "    sys.exit(0)\n"
            "if remote_arguments == ['/usr/local/libexec/everydayai-release-maintenance-v1']:\n"
            f"    sys.exit(subprocess.run([sys.executable,{str(SOURCE / 'scripts/testing/release_maintenance_fixture.py')!r}]).returncode)\n"
            "if remote_arguments == ['/usr/local/libexec/everydayai-release-compatibility-v1']:\n"
            f"    sys.exit(subprocess.run([sys.executable,{str(SOURCE / 'scripts/testing/release_compatibility_fixture.py')!r}]).returncode)\n"
            "if remote_arguments == ['/usr/local/libexec/everydayai-release-compatibility-v1', '--current']:\n"
            "    print(os.environ['TEST_C1_RECOVERED']);sys.exit(0)\n"
            "args = shlex.split(remote_arguments[-1])\n"
            "assert args[:3] == ['bash', '-s', '--'], args\n"
            "assert args[3] == os.environ['FAKE_PRODUCTION'], args\n"
            "action = args[4]\n"
            "with open(os.environ['FAKE_SSH_LOG'], 'a') as log: log.write(action + '\\n')\n"
            "if os.environ.get('FAKE_SSH_FAIL_BEFORE') == action: sys.exit(90)\n"
            "gate = os.environ.get('FAKE_READ_GATE')\n"
            "if action == 'read' and gate:\n"
            "    pathlib.Path(gate + '.entered').touch()\n"
            "    deadline = time.monotonic() + 15\n"
            "    while not pathlib.Path(gate + '.release').exists():\n"
            "        if time.monotonic() > deadline: sys.exit(92)\n"
            "        time.sleep(0.02)\n"
            "result = subprocess.run(args).returncode\n"
            "if os.environ.get('FAKE_SSH_FAIL_AFTER') == action: sys.exit(91)\n"
            "sys.exit(result)\n"
        )
        ssh.chmod(0o755)
        self.git("init", "--bare", str(self.remote), cwd=self.root)
        self.git("init", "-b", "main", str(self.repository), cwd=self.root)
        self.git("config", "user.name", "coordination-test")
        self.git("config", "user.email", "coordination@example.invalid")
        (self.repository / "deploy").mkdir()
        (self.repository / "scripts").mkdir()
        for name in (
            "deploy/release_compatibility.py", "deploy/release-compatibility.sh",
            "deploy/release.sh", "deploy/release-coordination.sh",
            "deploy/verify-production-database.py", "deploy/verify_migration_executor.py",
            "scripts/task-worktree.sh",
        ):
            target = self.repository / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE / name, target)
        executor = self.repository / "deploy/deploy.sh"
        executor.write_text(
            "#!/usr/bin/env bash\n# TASK_DEPLOY_RESULT_PROTOCOL=1\n# TASK_DEPLOY_INVALIDATION_PROTOCOL=1\nset -euo pipefail\n"
            "# TASK_RELEASE_COMPATIBILITY=1\n# TASK_RELEASE_MAINTENANCE=1\n"
            "source deploy/config.env\n"
            'if [[ "${FAIL_PREFLIGHT:-}" == true ]]; then\n'
            '  printf "preflight_failed\\n" > "$EVERYDAYAI_DEPLOY_STATUS_FILE"\n'
            '  exit 42\n'
            'fi\n'
            'source deploy/release-coordination.sh\n'
            'load_release_coordination_config deploy/config.env\n'
            'release_lock_token=$EVERYDAYAI_RELEASE_LOCK_TOKEN\n'
            'mkdir -p frontend/dist backend\n'
            'echo fixture > frontend/dist/index.html\n'
            'echo fixture > backend/fixture.txt\n'
            'source "$EVERYDAYAI_RELEASE_CALLER/deploy/release-compatibility.sh"\n'
            'release_compatibility_final "$@"\n'
            'release_remote_state begin "$EVERYDAYAI_RELEASE_COMMIT" "$EVERYDAYAI_RELEASE_SOURCE"\n'
            'release_remote_state invalidate\n'
            'release_maintenance drain\n'
            'if [[ " $* " != *" --frontend-only "* ]]; then release_maintenance start; fi\n'
            '[[ ! -e "$REMOTE_APP_DIR/.release-provenance" ]] || exit 93\n'
            'if [[ -n "${FAKE_REMOTE_WRITER_LAUNCHER:-}" ]]; then\n'
            '  "$FAKE_PYTHON" "$FAKE_REMOTE_WRITER_LAUNCHER"\n'
            '  exit 94\n'
            'fi\n'
            'printf "%s\\n" "$EVERYDAYAI_RELEASE_COMMIT" > "$REMOTE_APP_DIR/written"\n'
            'printf "%s\\n" "$EVERYDAYAI_RELEASE_CONTEXT" > "$REMOTE_APP_DIR/executor-context"\n'
            'printf "%s\\n" "$@" > "$REMOTE_APP_DIR/executor-args"\n'
            '# Simulate a legacy executor that records too early and then fails.\n'
            'if [[ "${FAIL_AFTER_WRITE:-}" == true ]]; then\n'
            '  printf "commit=%s\\n" "$EVERYDAYAI_RELEASE_COMMIT" > "$REMOTE_APP_DIR/.release-provenance"\n'
            '  exit 94\n'
            'fi\n'
            'echo "DEPLOY_RESULT status=success"\n'
        )
        executor.chmod(0o755)
        (self.repository / ".gitignore").write_text("deploy/config.env\n")
        (self.repository / "product.txt").write_text("base\n")
        self.git("add", ".")
        self.git("commit", "-m", "base")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-u", "origin", "main")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.marker.write_text(f"commit={self.base}\nsource=origin/main\n")
        # Config is shell syntax, independently quoted from the SSH command.
        import shlex

        (self.repository / "deploy/config.env").write_text(
            "SERVER_HOST=example.invalid\nSERVER_USER=test\nSERVER_PORT=22\n"
            f"REMOTE_APP_DIR={shlex.quote(str(self.production))}\n"
        )

    def run_command(self, command: list[str], *, cwd: Path | None = None,
                    extra_env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(command, cwd=cwd or self.repository,
                                env={**self.env, **(extra_env or {})}, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        if check and result.returncode:
            self.fail(f"{command!r} exited {result.returncode}:\n{result.stdout}")
        return result

    def git(self, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return self.run_command(["git", *arguments], cwd=cwd)

    def task(self, name: str) -> Path:
        path = self.root / name
        self.run_command(["bash", "scripts/task-worktree.sh", "start", name, "--path", str(path)])
        return path

    def deploy(self, task: Path, name: str, *options: str,
               extra_env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        (task / f"{name}.txt").write_text(f"{name}\n")
        return self.run_command(["bash", "deploy/release.sh", "--message", f"test: {name}",
                                 "--file", f"{name}.txt", *options], cwd=task,
                                extra_env=extra_env, check=check)

    @property
    def marker(self) -> Path:
        return self.production / ".release-provenance"

    @property
    def lock(self) -> Path:
        return Path(f"{self.production}.release-lock")

    def test_explicit_agent_task_activation_is_forwarded_under_release_lock(self):
        task = self.task("activation")
        result = self.deploy(task, "enable", "--enable-agent-task-execution")
        self.assertIn("status=success", result.stdout)
        self.assertIn("--enable-agent-task-execution", (self.production / "executor-args").read_text().splitlines())
        self.assertFalse(self.lock.exists())

    def test_partial_publish_invalidates_previous_candidate_and_blocks_acceptance(self) -> None:
        a, b = self.task("a"), self.task("b")
        self.deploy(a, "a")
        candidate = self.git("rev-parse", "HEAD", cwd=a).stdout.strip()
        self.assertIn(f"commit={candidate}", self.marker.read_text())
        self.assertEqual((self.production / "executor-context").read_text().strip(), "release.sh-legacy-executor")
        blocked = self.deploy(b, "b", "--frontend-only", check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn(f"commit={candidate}", self.marker.read_text())
        result = self.deploy(a, "partial", "--frontend-only")
        self.assertIn("acceptance_candidate=false", result.stdout)
        self.assertIn("status_after=DEPLOYED_PARTIAL", result.stdout)
        self.assertFalse(self.marker.exists())
        result = self.run_command(["bash", "deploy/release.sh", "--accept-and-close"], cwd=a, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(a.exists())
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), self.base)
        self.assertFalse(self.lock.exists())

    def test_failure_after_production_write_removes_even_legacy_candidate(self) -> None:
        a = self.task("a")
        self.marker.write_text(f"commit={self.base}\n")
        result = self.deploy(a, "failed", extra_env={"FAIL_AFTER_WRITE": "true"}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.production / "written").exists())
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.lock.exists())
        self.assertIn("reason=executor_unconfirmed", result.stdout)
        self.assertTrue(a.exists())

    def test_async_remote_writer_keeps_failed_release_locked(self) -> None:
        a, b = self.task("a"), self.task("b")
        launcher = self.root / "launch-late-writer.py"
        worker = (
            "import os, pathlib, time\n"
            "root = pathlib.Path(os.environ['FAKE_PRODUCTION'])\n"
            "(root / 'late-writer-started').touch()\n"
            "deadline = time.monotonic() + 10\n"
            "while not (root / 'allow-late-write').exists():\n"
            "    if time.monotonic() > deadline: raise SystemExit(95)\n"
            "    time.sleep(0.02)\n"
            "(root / 'written').write_text(os.environ['EVERYDAYAI_RELEASE_COMMIT'] + '\\n')\n"
            "(root / 'late-writer-finished').touch()\n"
        )
        launcher.write_text(
            "import os, subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-c', {worker!r}], "
            "cwd=os.environ['FAKE_PRODUCTION'], start_new_session=True, "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        )
        try:
            result = self.deploy(a, "pending", extra_env={"FAKE_REMOTE_WRITER_LAUNCHER": str(launcher),
                                                         "FAKE_PYTHON": sys.executable}, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("executor_state=unconfirmed", result.stdout)
            self.assertTrue(self.lock.exists())
            result = self.deploy(b, "next", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("生产发布/验收锁", result.stdout)
            self.assertFalse((self.production / "written").exists())
            self.assertFalse(self.marker.exists())
        finally:
            (self.production / "allow-late-write").touch()
            deadline = time.monotonic() + 5
            while not (self.production / "late-writer-finished").exists():
                if time.monotonic() > deadline:
                    self.fail("the isolated delayed writer did not finish")
                time.sleep(0.02)
        self.assertEqual((self.production / "written").read_text().strip(),
                         self.git("rev-parse", "HEAD", cwd=a).stdout.strip())
        self.assertTrue(self.lock.exists())
        self.assertFalse(self.marker.exists())

    def test_acceptance_holds_same_lock_until_main_is_stable(self) -> None:
        a, b = self.task("a"), self.task("b")
        self.deploy(a, "a")
        candidate = self.git("rev-parse", "HEAD", cwd=a).stdout.strip()
        gate = self.root / "read-gate"
        output = self.root / "accept-output.log"
        with output.open("w") as stream:
            process = subprocess.Popen(["bash", "deploy/release.sh", "--accept-and-close"], cwd=a,
                                       env={**self.env, "FAKE_READ_GATE": str(gate)}, stdout=stream,
                                       stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 10
                while not Path(f"{gate}.entered").exists():
                    self.assertIsNone(process.poll(), output.read_text())
                    if time.monotonic() > deadline:
                        self.fail("acceptance did not reach the locked candidate read")
                    time.sleep(0.02)
                self.assertTrue(self.lock.exists())
                result = self.deploy(b, "b", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("生产发布/验收锁", result.stdout)
                self.assertEqual((self.production / "written").read_text().strip(), candidate)
                Path(f"{gate}.release").touch()
                self.assertEqual(process.wait(timeout=15), 0, output.read_text())
            finally:
                Path(f"{gate}.release").touch()
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=15)
        self.assertFalse(a.exists())
        self.assertTrue(b.exists())
        self.assertFalse(self.lock.exists())
        final = self.git("rev-parse", "origin/main").stdout.strip()
        self.assertEqual(self.git("rev-parse", f"{final}^{{tree}}").stdout,
                         self.git("rev-parse", f"{candidate}^{{tree}}").stdout)
        self.assertEqual(self.git("config", "--worktree", "--get", "codex.taskStableBase", cwd=b).stdout.strip(), final)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), final)
        self.assertEqual((self.repository / "a.txt").read_text(), "a\n")

    def accept_with_local_conflict(self, task: Path) -> str:
        before = self.git("rev-parse", "HEAD").stdout
        branch = self.git("symbolic-ref", "HEAD").stdout
        index = self.git("write-tree").stdout
        changes = self.git("diff", "--binary").stdout
        result = self.run_command(["bash", "deploy/release.sh", "--accept-and-close"], cwd=task, check=False)
        self.assertNotEqual(result.returncode, 0)
        final = self.git("rev-parse", "origin/main").stdout.strip()
        self.assertNotEqual(final, self.base)
        self.assertIn(f"stable_main={final}", result.stdout)
        self.assertIn("local_main=unconfirmed", result.stdout)
        self.assertNotIn("TASK_ACCEPTANCE_RESULT status=success", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout, before)
        self.assertEqual(self.git("symbolic-ref", "HEAD").stdout, branch)
        self.assertEqual(self.git("write-tree").stdout, index)
        self.assertEqual(self.git("diff", "--binary").stdout, changes)
        self.assertTrue(task.exists())
        self.assertFalse(self.lock.exists())
        return final

    def test_dirty_primary_preserves_work_and_retry_reuses_confirmed_main(self):
        task = self.task("dirty")
        self.deploy(task, "accepted")
        self.git("config", "merge.autoStash", "true")
        file = self.repository / "product.txt"
        file.write_text("staged\n")
        self.git("add", "product.txt")
        file.write_text("unstaged\n")
        final = self.accept_with_local_conflict(task)
        self.assertFalse((self.repository / "accepted.txt").exists())
        self.assertEqual(self.git("stash", "list").stdout, "")
        # Resolve only the staged and unstaged changes made in this fixture.
        self.git("restore", "--staged", "--worktree", "product.txt")
        marker = self.marker.read_bytes()
        result = self.run_command(["bash", "deploy/release.sh", "--accept-and-close"], cwd=task)
        self.assertIn("local_main=synced", result.stdout)
        self.assertFalse(task.exists())
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), final)
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), final)
        self.assertEqual(self.marker.read_bytes(), marker)

    def test_primary_on_another_branch_is_never_switched_or_merged(self):
        task = self.task("another")
        self.deploy(task, "accepted")
        self.git("switch", "-c", "personal")
        self.accept_with_local_conflict(task)

    def test_divergent_main_keeps_its_own_commits(self):
        task = self.task("diverged")
        self.deploy(task, "accepted")
        self.git("commit", "--allow-empty", "-m", "personal")
        self.accept_with_local_conflict(task)

    def test_untracked_primary_file_is_preserved(self):
        task = self.task("untracked")
        self.deploy(task, "accepted")
        file = self.repository / "personal.txt"
        file.write_text("untouched")
        self.accept_with_local_conflict(task)
        self.assertEqual(file.read_text(), "untouched")

    def test_clean_status_cannot_hide_skipped_changes(self):
        task = self.task("hidden")
        self.deploy(task, "accepted")
        self.git("update-index", "--assume-unchanged", "product.txt")
        file = self.repository / "product.txt"
        file.write_text("hidden")
        self.assertEqual(self.git("status", "--porcelain").stdout, "")
        self.accept_with_local_conflict(task)
        self.assertEqual(file.read_text(), "hidden")

    def test_changes_during_fast_forward_prevent_closure(self):
        task = self.task("hook")
        self.deploy(task, "accepted")
        hook = self.repository / ".git/hooks/post-merge"
        hook.write_text('#!/bin/sh\nif [ "$(git branch --show-current)" = main ]; then echo changed > product.txt; fi\n')
        hook.chmod(0o755)
        result = self.run_command(["bash", "deploy/release.sh", "--accept-and-close"], cwd=task, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("local_main=unconfirmed", result.stdout)
        self.assertNotIn("TASK_ACCEPTANCE_RESULT status=success", result.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout, self.git("rev-parse", "origin/main").stdout)
        self.assertEqual((self.repository / "product.txt").read_text(), "changed\n")
        self.assertTrue(task.exists())
        self.assertFalse(self.lock.exists())

    def test_ignored_local_output_cannot_be_overwritten_by_the_candidate(self):
        task = self.task("ignored")
        self.deploy(task, "accepted")
        (self.repository / ".git/info/exclude").write_text("/accepted.txt\n")
        file = self.repository / "accepted.txt"
        file.write_text("private")
        self.accept_with_local_conflict(task)
        self.assertEqual(file.read_text(), "private")

    def test_unknown_acquisition_and_release_failures_keep_lock(self) -> None:
        a = self.task("a")
        result = self.deploy(a, "uncertain", extra_env={"FAKE_SSH_FAIL_AFTER": "acquire"}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.lock / "owner").exists())
        self.assertFalse((self.production / "written").exists())
        # This fixture alone owns the fake lock and deliberately resets it.
        shutil.rmtree(self.lock)
        result = self.deploy(a, "release-failure", extra_env={"FAKE_SSH_FAIL_BEFORE": "release"}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RELEASE_RESULT status=success", result.stdout)
        self.assertIn("RELEASE_LOCK_RESULT status=retained operation_exit=0", result.stdout)
        self.assertTrue(self.marker.exists())
        self.assertTrue((self.lock / "owner").exists())

    def test_unknown_owner_is_never_released_and_invalidation_failure_never_deploys(self) -> None:
        a = self.task("a")
        self.lock.mkdir()
        (self.lock / "owner").write_text("another-operation\n")
        result = self.deploy(a, "busy", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.lock / "owner").read_text(), "another-operation\n")
        self.assertFalse((self.production / "written").exists())
        shutil.rmtree(self.lock)
        self.marker.write_text(f"commit={self.base}\n")
        result = self.deploy(a, "invalidate-failed", extra_env={"FAKE_SSH_FAIL_BEFORE": "invalidate"}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.production / "written").exists())
        self.assertEqual(self.marker.read_text(), f"commit={self.base}\n")
        self.assertTrue(self.lock.exists())
        self.assertIn("reason=executor_unconfirmed", result.stdout)

    def test_candidate_record_failure_preserves_completed_deployment_and_lock(self) -> None:
        a = self.task("a")
        result = self.deploy(a, "record-failed", extra_env={"FAKE_SSH_FAIL_BEFORE": "record"}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("executor_state=unconfirmed", result.stdout)
        self.assertIn("reason=executor_unconfirmed", result.stdout)
        self.assertTrue((self.production / "written").exists())
        self.assertFalse(self.marker.exists())
        self.assertTrue(self.lock.exists())

    def test_main_push_uncertainty_keeps_acceptance_lock_and_task(self) -> None:
        a, b = self.task("a"), self.task("b")
        self.deploy(a, "a")
        real_git = shutil.which("git", path=os.environ["PATH"])
        self.assertIsNotNone(real_git)
        wrapper = self.bin / "git"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, subprocess, sys\n"
            f"result = subprocess.run([{real_git!r}, *sys.argv[1:]]).returncode\n"
            "if os.environ.get('FAKE_FAIL_MAIN_PUSH') == 'true' and 'HEAD:refs/heads/main' in sys.argv:\n"
            "    sys.exit(96)\n"
            "sys.exit(result)\n"
        )
        wrapper.chmod(0o755)
        result = self.run_command(["bash", "deploy/release.sh", "--accept-and-close"], cwd=a,
                                  extra_env={"FAKE_FAIL_MAIN_PUSH": "true"}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reason=stable_main_unconfirmed", result.stdout)
        self.assertIn("main_write_unconfirmed=true", result.stdout)
        self.assertTrue(a.exists())
        self.assertTrue(self.lock.exists())
        # The remote ref actually advanced, despite the unconfirmed push result.
        remote_main = self.git("ls-remote", "origin", "refs/heads/main").stdout.split()[0]
        self.assertNotEqual(remote_main, self.base)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout.strip(), self.base)
        result = self.deploy(b, "blocked", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("生产发布/验收锁", result.stdout)
        self.assertEqual((self.production / "written").read_text().strip(),
                         self.git("rev-parse", "HEAD", cwd=a).stdout.strip())

    def test_synced_plan_is_public_before_mutation_without_leaking_executor_output(self):
        # Exercise the real lock, sync, dispatch, analysis and diagnostics. Stand in only
        # for installation and application tests (covered by the offline runner fixture).
        for name in ('check_scope', 'documentation', 'impact', 'release_tests', 'run', 'release_environment'):
            target = self.repository / f'scripts/ci/{name}.py'
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE / target.relative_to(self.repository), target)
        for path in ('.github/workflows/pre-release-checks.yml', 'frontend/scripts/list-related-tests.mjs'):
            target = self.repository / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE / path, target)
        source = 'backend/services/tools/policy.py'
        architecture = 'docs/document/TECH_平台架构与职责边界.md'
        for path, content in [(source, 'def decide(): return 1\n'), (architecture, '# 范围\n'),
                              ('AGENTS.md', f'[开发必读]({architecture})\n')]:
            target = self.repository / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        (self.repository / 'scripts/ci/fixture.py').write_text(
            'import release_tests as runner\n'
            'runner.prepare = lambda *a: None\n'
            'runner.identity = lambda *a: dict(tree=runner.git("rev-parse", "HEAD^{tree}").decode().strip())\n'
            'runner.run_record = lambda *a: None\n'
            'runner.main()\n')
        dispatch = (SOURCE / 'deploy/deploy.sh').read_text()
        executor = self.repository / 'deploy/deploy.sh'
        preflight = ''.join(dispatch[dispatch.index(name + '() {'):].split('\n}', 1)[0] + '\n}\n'
                            for name in ('prepare_dependencies', 'run_release_tests'))
        preflight += """
fixture_runner() { shift; "$FAKE_PYTHON" scripts/ci/fixture.py "$@"; }
EVERYDAYAI_PYTHON_BIN=fixture_runner
FRONTEND_ONLY=false BACKEND_ONLY=false SKIP_TEST=false
echo 'RELEASE_PLAN docs=review private-test-noise' >&2
if ! prepare_dependencies || ! run_release_tests; then
    echo preflight_failed > "$EVERYDAYAI_DEPLOY_STATUS_FILE"
    exit 42
fi
cp "$PUBLIC" "$FAKE_PRODUCTION/before-mutation"
"""
        executor.write_text(executor.read_text().replace('source deploy/config.env\n',
                                                         'source deploy/config.env\n' + preflight))
        self.git('add', '.')
        self.git('commit', '-m', 'release fixture')
        self.git('push', 'origin', 'main')
        task = self.task('plan')
        (task / source).write_text('def decide(): return 2\n')
        collab = self.repository / 'docs/development/COLLABORATION.md'
        collab.parent.mkdir(parents=True)
        collab.write_text(f'[新引用](../../{source})\n')
        self.git('add', '.')
        self.git('commit', '-m', 'new guide on main')
        self.git('push', 'origin', 'main')
        public = self.root / 'transcript'
        before = self.production / 'before-mutation'

        def release(*args, failure=False):
            before.unlink(missing_ok=True)
            with public.open('w') as output:
                proc = subprocess.run(['bash', 'deploy/release.sh', *args], cwd=task, stdout=output,
                                      stderr=subprocess.STDOUT, timeout=35,
                                      env=dict(self.env, PUBLIC=str(public), FAKE_PYTHON=sys.executable,
                                               PYTHONDONTWRITEBYTECODE='1'))
            text = public.read_text()
            self.assertEqual(proc.returncode, int(failure), text)
            self.assertNotIn('private-test-noise', text)
            self.assertEqual(text.count('RELEASE_PLAN docs=review '), 1, text)
            self.assertIn('docs/development/COLLABORATION.md', text)
            self.assertFalse(self.lock.exists())
            if failure:
                self.assertIn('executor_state=failed_safe', text)
                self.assertIn('missing-entry', text)
                self.assertFalse(before.exists())
            else:
                self.assertIn('RELEASE_RESULT status=success', text)
                self.assertIn('RELEASE_PLAN docs=review ', before.read_text())
                self.assertIn(source, before.read_text())
            return self.git('rev-parse', 'HEAD', cwd=task).stdout.strip()

        good = release('--message', 'task', '--file', source)
        release('--deploy-task', good, '--full-test')
        (task / 'AGENTS.md').write_text('no direct link\n')
        bad = release('--message', 'broken', '--file', 'AGENTS.md', failure=True)
        release('--deploy-task', bad, '--full-test', failure=True)
        self.assertEqual((self.production / 'written').read_text().strip(), good)
        self.assertIn(f'commit={good}', self.marker.read_text())
        logs = list((self.repository / '.git/release-logs').glob('*.log'))
        self.assertEqual(len(logs), 4)
        for log in logs:
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            self.assertIn('private-test-noise', log.read_text())
            self.assertIn('docs/development/COLLABORATION.md', log.read_text())

    def test_confirmed_preflight_failure_releases_lock_without_production_write(self) -> None:
        a = self.task("preflight")
        result = self.deploy(a, "failed", extra_env={"FAIL_PREFLIGHT": "true"}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("executor_state=failed_safe", result.stdout)
        self.assertFalse(self.lock.exists())
        self.assertFalse((self.production / "written").exists())
        self.assertTrue(self.marker.exists())
        self.deploy(a, "retry")
        self.assertTrue(self.marker.exists())

    def test_recovered_candidate_only_allows_original_task_and_consumes_receipt(self):
        import json
        a, b = self.task("recover-a"), self.task("recover-b")
        self.marker.unlink()
        self.env["TEST_C1_RECOVERED"] = self.base
        receipt = self.production / '.release-recovery'
        receipt.write_text(json.dumps({'failed_commit': self.base,
            'source': self.git('branch','--show-current',cwd=a).stdout.strip(),
            'status':'recovered_not_deployed'}))
        blocked = self.deploy(b, 'blocked', check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertTrue(receipt.exists())
        self.assertFalse((self.production/'written').exists())
        self.deploy(a, 'resume')
        self.assertTrue(self.marker.exists())
        self.assertFalse(receipt.exists())
        self.assertFalse(self.lock.exists())

    def test_accepted_marker_does_not_hide_pending_recovery(self):
        import json
        a, b = self.task("early-a"), self.task("early-b")
        receipt = self.production / '.release-recovery'
        receipt.write_text(json.dumps({'failed_commit': self.base,
            'source': self.git('branch','--show-current',cwd=a).stdout.strip(),
            'status':'recovered_not_deployed'}))
        initial = self.marker.read_bytes()
        blocked = self.deploy(b, 'blocked', check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertEqual(self.marker.read_bytes(), initial)
        self.assertTrue(receipt.exists())
        self.assertFalse((self.production/'written').exists())
        self.deploy(a, 'resume')
        self.assertFalse(receipt.exists())
        self.assertFalse(self.lock.exists())

    def test_current_executor_rejects_uncontrolled_execution(self) -> None:
        result = self.run_command(["bash", str(SOURCE / "deploy/deploy.sh"), "--frontend-only"], check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("必须通过具备生产协调保护", result.stdout)
        self.assertFalse(self.ssh_log.exists())
        self.assertFalse((self.production / "written").exists())

    def test_current_executor_rejects_wrong_lock_owner(self) -> None:
        self.lock.mkdir()
        (self.lock / "owner").write_text("actual-owner\n")
        result = self.run_command(
            ["bash", str(SOURCE / "deploy/deploy.sh"), "--frontend-only"],
            extra_env={"EVERYDAYAI_RELEASE_CONTEXT": "release.sh",
                       "EVERYDAYAI_RELEASE_PROTOCOL": "2",
                       "EVERYDAYAI_RELEASE_LOCK_TOKEN": "wrong-owner"}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("发布锁所有权无法确认", result.stdout)
        self.assertEqual(self.ssh_log.read_text().strip(), "assert")
        self.assertEqual((self.lock / "owner").read_text(), "actual-owner\n")
        self.assertFalse((self.production / "written").exists())


if __name__ == "__main__":
    unittest.main()
