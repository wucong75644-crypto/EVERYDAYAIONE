"""Offline contract tests. End-to-end tests use only disposable Git remotes."""
from copy import deepcopy
from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))
sys.path.insert(0, str(ROOT / "scripts/testing"))
import release_compatibility as policy
from release_maintenance_fixture import record


class Maintenance(unittest.TestCase):
    def setUp(self):
        self.req = dict(current="a"*40, target="b"*40, build="1"*64, environment="2"*64,
                        lock="3"*64, scope="full", options=[], migrations=[])
        self.challenge = policy.challenge("drain", self.req, "4"*64)
        self.proof = record(self.challenge)

    def verify(self, sample):
        policy.verify_maintenance(self.challenge, sample, self.proof["issued"])

    def test_all_receipts_and_scopes(self):
        for scope in ("frontend", "backend", "full"):
            for phase in ("drain", "start", "verify", "resume"):
                with self.subTest(scope=scope, phase=phase):
                    req = dict(self.req, scope=scope)
                    if scope == "frontend" and phase == "start":
                        with self.assertRaises(ValueError):
                            policy.challenge(phase, req, "4"*64)
                        continue
                    challenge = policy.challenge(phase, req, "4"*64)
                    proof = record(challenge)
                    policy.verify_maintenance(challenge, proof, int(time.time()))
                    for index in range(len(proof["checks"])):
                        bad = deepcopy(proof)
                        bad["checks"].pop(index)
                        with self.assertRaises(ValueError):
                            policy.verify_maintenance(challenge, bad, int(time.time()))

    def test_no_replay(self):
        fresh = policy.challenge("drain", self.req, "4"*64)
        self.assertNotEqual(fresh["nonce"], self.challenge["nonce"])
        for field, value in [("phase", "start"), ("decision", "7"*64),
                             ("nonce", fresh["nonce"])]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.verify(dict(self.proof, challenge=dict(self.challenge, **{field:value})))

    def test_no_stale_or_malformed_receipt(self):
        now = self.proof["issued"]
        for updates in [dict(issued=now+1), dict(expires=now), dict(expires=now+61),
                        dict(schema=True), dict(issued=False), dict(unexpected=False)]:
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                self.verify(dict(self.proof, **updates))

    def test_must_match_every_bound_field(self):
        for field in self.req:
            bad = deepcopy(self.proof)
            bad["challenge"]["request"][field] = None
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.verify(bad)

    def test_missing_actual_build(self):
        with self.assertRaises(ValueError):
            policy.challenge("drain", dict(self.req, build=None), "4"*64)


if __name__ == "__main__":
    unittest.main()
