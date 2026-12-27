"""Offline real Git fixtures for the two read-only supervisor commands."""

import csv
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name).resolve() / "work"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", ".")
        (self.root / "scripts").mkdir()
        for name in ("task-worktree.sh", "supervisor.py"):
            shutil.copy(Path(__file__).resolve().parents[1] / name, self.root / "scripts")
        for name in (
            "AGENTS.md",
            "docs/development/COLLABORATION.md",
            "docs/development/SUPERVISOR.md",
            "docs/development/ROLE_DIRECTORY.md",
            "docs/development/PROJECT_REGISTRY.md",
            "docs/document/TECH_平台架构与职责边界.md",
        ):
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("## 架构总纲\n原件 " + name + "\n")
        self.git("add", ".")
        self.commit()
        self.base = self.git("rev-parse", "HEAD")
        self.csv = self.root.parent / "fixture.csv"
        self.pointer = self.root / ".git/supervisor-tracker.path"
        self.pointer.write_text(str(self.csv) + "\n")
        self.rows = [
            [
                "29",
                "2",
                "A13.2d",
                "本地核签通过，待阶段集成",
                "",
                str(self.root),
                "main",
                self.base,
                "",
                "",
                "private\ntext",
            ],
            ["30a", "2", "A13.2f", "待启动", "A13.2d", "", "", "", "", "", ""],
        ]
        self.save()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def commit(self):
        self.git(
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "user.name=fixture",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "fixture",
        )

    def save(self):
        with self.csv.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                "顺序 阶段 任务编号 当前状态 直接前置 实际工作树 任务分支 开发基线 发布结果 最终候选SHA 说明".split()
            )
            writer.writerows(self.rows)

    def run_command(self, *args, code=0):
        before = self.git("status", "--porcelain"), self.git("show-ref"), self.csv.read_bytes()
        result = subprocess.run(
            ["./scripts/task-worktree.sh", *args],
            cwd=self.root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.assertEqual(result.returncode, code, result.stdout)
        self.assertEqual(
            before, (self.git("status", "--porcelain"), self.git("show-ref"), self.csv.read_bytes())
        )
        self.assertNotIn("private\ntext", result.stdout)
        self.assertNotIn(str(self.root), result.stdout)
        return result.stdout

    def test_empty_overview_cannot_borrow_next_section(self):
        target = self.root / "docs/document/TECH_平台架构与职责边界.md"
        target.write_text("## 架构总纲\n  \t\n## 详细机制\n不能充作总纲\n")
        self.commit()
        for mode in ("rules", "supervisor", "supervisor-check"):
            with self.subTest(mode=mode):
                self.run_command(mode, code=1)

    def test_duplicate_overview_at_eof(self):
        target = self.root / "docs/document/TECH_平台架构与职责边界.md"
        target.write_text("## 架构总纲\n原总纲\n## 架构总纲")
        self.commit()
        for mode in ("rules", "supervisor", "supervisor-check"):
            with self.subTest(mode=mode):
                self.run_command(mode, code=1)

    def test_snapshot(self):
        self.assertNotIn("SUPERVISOR", self.run_command("rules"))
        self.assertIn("原件 docs/development/SUPERVISOR.md", self.run_command("supervisor"))
        target = self.root / "docs/development/SUPERVISOR.md"
        target.write_text("local-only")
        check = self.run_command("supervisor-check", "--task", "30a")
        self.assertIn("有差异", check)
        self.assertNotIn("local-only", check)
        self.assertIn("直接前置 29 A13.2d", check)
        self.assertIn("人工待核", check)
        target.unlink()
        self.commit()
        self.assertIn("主线缺失", self.run_command("supervisor-check", code=1))

    def test_missing_and_unsafe_tracker(self):
        self.run_command("supervisor-check", "--task", "29", "--task", "30a", code=2)
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root.parent, target_is_directory=True)
        self.pointer.write_text(str(alias / self.csv.name))
        self.run_command("supervisor-check", code=1)
        self.pointer.unlink()
        self.run_command("supervisor", code=1)
        link = self.root.parent / "link.csv"
        link.symlink_to(self.csv)
        self.pointer.write_text(str(link))
        self.run_command("supervisor-check", code=1)
        self.pointer.write_text(str(self.csv))
        self.rows.append(self.rows[1])
        self.save()
        self.run_command("supervisor-check", code=1)

    def test_untrusted_and_stale_worktree(self):
        self.rows[0][5] = str(self.root.parent)
        self.save()
        self.run_command("supervisor-check", "--task", "A13.2f", code=1)
        self.rows[0][5] = str(self.root)
        self.rows[0][8] = "未提交"
        self.save()
        (self.root / "AGENTS.md").write_text("新版本")
        self.commit()
        self.assertIn("待复核本卡归属", self.run_command("supervisor-check", "--task", "A13.2f", code=1))


if __name__ == "__main__":
    unittest.main()
