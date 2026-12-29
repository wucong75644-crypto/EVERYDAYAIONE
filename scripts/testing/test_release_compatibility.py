"""Isolated tests of the release caller's read-only compatibility contract."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))
sys.path.insert(0, str(ROOT / "scripts/testing"))
import release_compatibility as policy
from release_compatibility_fixture import record


class Handoff(unittest.TestCase):
    def setUp(self):
        self.req = dict(build=None, current="a"*40, target="b"*40, lock="c"*64, scope="full")
        self.evidence = record(self.req)
        self.now = int(time.time())
        self.facts = policy.verify(self.req, self.evidence, self.now)

    def test_two_checks_and_fresh_evidence(self):
        final = dict(self.req, build="d"*64)
        self.assertEqual(policy.verify(final, record(final), self.now+1), self.facts)
        for value in ("e"*64, None):
            with self.assertRaises(ValueError):
                policy.verify(final, dict(record(final), approved_build=value), self.now+1)

    def test_all_proofs_required(self):
        for key in self.evidence:
            data = deepcopy(self.evidence)
            del data[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                policy.verify(self.req, data, self.now)

    def test_no_silent_consumers(self):
        for role in policy.ROLES:
            data = deepcopy(self.evidence)
            data["consumers"].pop(role)
            with self.subTest(role=role), self.assertRaises(ValueError):
                policy.verify(self.req, data, self.now)
            data["consumers"][role] = [self.req["current"]]*2
            with self.subTest(role=role), self.assertRaises(ValueError):
                policy.verify(self.req, data, self.now)

    def test_drift_or_missing_coverage(self):
        for key in policy.DIGESTS:
            changed = dict(self.evidence, **{key:"f"*64})
            self.assertNotEqual(policy.verify(self.req, changed, self.now), self.facts)
        for check in policy.CHECKS:
            evidence = deepcopy(self.evidence)
            evidence["checks"].remove(check)
            with self.assertRaises(ValueError):
                policy.verify(self.req, evidence, self.now)

    def test_expiry_and_unbound_evidence(self):
        for extra in (dict(issued=self.now+1), dict(expires=self.now),
                      dict(expires=self.now+301), dict(request=dict(self.req, scope="frontend")),
                      dict(request=dict(self.req, lock="d"*64)), dict(inflight=""), dict(schema=True)):
            with self.assertRaises(ValueError):
                policy.verify(self.req, dict(self.evidence, **extra), self.now)

    def test_duplicates(self):
        with self.assertRaises(ValueError):
            json.loads('{"role":"api","role":"actor"}', object_pairs_hook=policy.unique)


class Artifacts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        for d in ("backend", "frontend/dist", "deploy"):
            Path(d).mkdir(parents=True)
            (Path(d)/"build").write_text("one")

    def test_ignored_files_and_scope(self):
        original = policy.artifact("full")
        for name in ("deploy/config.env", "backend/.env", "frontend/dist/.env", "backend/cache.pyc"):
            Path(name).write_text("not transmitted")
        self.assertEqual(original, policy.artifact("full"))
        front = policy.artifact("frontend")
        Path("backend/build").write_text("other")
        self.assertNotEqual(original, policy.artifact("full"))
        self.assertEqual(front, policy.artifact("frontend"))

    def test_missing_or_empty_release(self):
        Path("frontend/dist/build").unlink()
        with self.assertRaises(ValueError):
            policy.artifact("full")
        Path("frontend/dist").rmdir()
        with self.assertRaises(ValueError):
            policy.artifact("frontend")

    def test_supplemental_bytes_verified_before_output(self):
        env = dict(os.environ, EVERYDAYAI_RELEASE_C1_REFERENCE="true", EVERYDAYAI_RELEASE_C1_CHAT="target")
        Path("target").write_text('{"label": "a"}')
        for path in ("chat-image-orchestration/v3", "reference-image-prompts/v5"):
            d = Path("examples/skills/catalog/platform")/path
            d.mkdir(parents=True)
            (d/"SKILL.md").write_text("fixture")
        command = [sys.executable, "-I", policy.__file__]
        env["EVERYDAYAI_RELEASE_C1_SKILLS"] = subprocess.check_output(
            [*command, "skills"], env=env, text=True).strip()
        for kind, path in [("chat", "target"), ("reference", str(d/"SKILL.md"))]:
            before = subprocess.check_output([*command,"send",kind], env=env)
            self.assertIn(b"fixture", before)
            Path(path).write_text('{"label": "b"}')
            rejected = subprocess.run([*command,"send",kind], env=env, capture_output=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertFalse(rejected.stdout)


if __name__ == "__main__":
    unittest.main()
