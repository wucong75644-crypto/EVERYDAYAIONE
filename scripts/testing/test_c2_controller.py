"""C2 controller self-tests, isolated files and subprocesses only."""
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from c2_controller import Controller, c1, image_digest
from release_compatibility_fixture import record


class Rig:
    def __init__(self, directory, source_bytes):
        self.directory = directory
        self.source = source_bytes
        self.environment = c1.digest(b"isolated")
        self.req = dict(build=image_digest(source_bytes), environment=self.environment,
                        current="a"*40, target="b"*40, scope="full")
        self.refresh()
        self.ctl = self.controller()

    def controller(self):
        return Controller(self.directory, self.environment, lambda: self.live,
                          lambda version: self.source)

    def refresh(self):
        self.req["lock"] = c1.digest(uuid.uuid4().bytes)
        self.proof = record(self.req)
        self.live = {key: self.proof[key] for key in c1.DIGESTS}
        self.live.update(environment=self.environment, lock=self.req["lock"],
                         roles={role: self.req["target"] for role in c1.ROLES})


class TestController(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.r = Rig(self.path, b"import sys; print(sys.argv[1])")
        self.c = self.r.ctl
        self.addCleanup(self.c.close)
        self.c.switch(self.r.req, self.r.proof)

    def next_epoch(self):
        self.r.refresh()
        self.c.switch(self.r.req, self.r.proof)

    def start(self):
        return self.c.start("actor", self.r.req["target"])

    def test_launch(self):
        for role in c1.ROLES:
            for reason in ("manual", "automatic", "recovery"):
                with self.subTest(role=role, reason=reason):
                    with self.assertRaises(ValueError):
                        self.c.start(role, self.r.req["current"])
                    ticket = self.c.start(role, self.r.req["target"])
                    child = self.c.claim(ticket, reason)
                    self.assertEqual(child.communicate(timeout=5)[0].strip(), reason)
                    self.assertEqual(child.returncode, 0)
        with self.assertRaises(ValueError):
            self.c.start("unregistered", self.r.req["target"])

    def test_ticket_origin_and_single_use(self):
        from dataclasses import replace
        ticket = self.start()
        with self.assertRaises(ValueError):
            self.c.claim(replace(ticket), "not issued")
        child = self.c.claim(ticket, "once")
        self.assertEqual(child.communicate(timeout=5)[0], "once\n")
        with self.assertRaises(ValueError):
            self.c.claim(ticket, "replay")

    def test_live_drift(self):
        for key in self.r.live:
            with self.subTest(key=key):
                ticket = self.start()
                self.r.live[key] = "f"*64
                with self.assertRaises(ValueError):
                    self.c.claim(ticket, "must not run")
                with self.assertRaises(ValueError):
                    self.start()
                self.next_epoch()

    def test_image_drift(self):
        ticket = self.start()
        self.r.source += b"\n"
        with self.assertRaises(ValueError):
            self.c.claim(ticket, "must not run")

    def test_expired_after_start(self):
        from unittest.mock import patch
        ticket = self.start()
        with patch.object(time, "time", return_value=self.r.proof["expires"]):
            with self.assertRaises(ValueError):
                self.c.claim(ticket, "must not run")

    def test_controller_restart(self):
        ticket = self.start()
        with self.assertRaises(BlockingIOError):
            self.r.controller()
        self.c.close()
        new = self.r.controller()
        self.addCleanup(new.close)
        with self.assertRaises(ValueError):
            new.claim(ticket, "must not run")
        with self.assertRaises(ValueError):
            new.switch(self.r.req, self.r.proof)
        self.r.refresh()
        new.switch(self.r.req, self.r.proof)
        with self.assertRaises(ValueError):
            new.claim(ticket, "must not run")
        new.start("actor", self.r.req["target"])

    def pending(self):
        self.r.source = b"""import pathlib,time
pathlib.Path('ready').touch()
until=time.monotonic()+5
while not pathlib.Path('done').exists() and time.monotonic()<until:
    time.sleep(.01)
print('finished')
"""
        self.r.req["build"] = image_digest(self.r.source)
        self.next_epoch()
        ticket = self.start()
        child = self.c.claim(ticket, "pending")
        until = time.monotonic()+3
        while not (self.path / "ready").exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(.01)
        return ticket, child

    def test_handoff_timeout(self):
        ticket, child = self.pending()
        self.c.timeout = .03
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                self.next_epoch()
            with self.assertRaises(ValueError):
                self.c.claim(ticket, "must not run")
        finally:
            (self.path / "done").touch()
            self.assertEqual(child.communicate(timeout=5)[0], "finished\n")
        self.next_epoch()
        self.start()

    def test_orphan_fence(self):
        ticket, child = self.pending()
        self.c.journal.close()
        self.c.owner.close()  # Model losing all parent descriptors unexpectedly.
        try:
            with self.assertRaises(BlockingIOError):
                self.r.controller()
        finally:
            (self.path / "done").touch()
            child.communicate(timeout=5)
        new = self.r.controller()
        self.addCleanup(new.close)
        with self.assertRaises(ValueError):
            new.claim(ticket, "must not run")

    def test_concurrent_switch(self):
        ticket, child = self.pending()
        done = threading.Event()

        def handoff():
            self.r.req.update(current="b"*40, target="c"*40)
            self.next_epoch()
            done.set()

        switch = threading.Thread(target=handoff)
        switch.start()
        try:
            self.assertFalse(done.wait(.1))
        finally:
            (self.path / "done").touch()
            switch.join(timeout=6)
            child.communicate(timeout=5)
        self.assertTrue(done.is_set())
        self.assertEqual(child.returncode, 0)
        with self.assertRaises(ValueError):
            self.c.claim(ticket, "must not run")
        self.start()

    def test_invalid_final(self):
        for key, value in [("build", None), ("scope", "frontend"),
                           ("scope", "backend"), ("environment", "f"*64)]:
            self.r.refresh()
            self.r.req[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.c.switch(self.r.req, self.r.proof)
            with self.assertRaises(ValueError):
                self.start()
            self.r.req.update(build=image_digest(self.r.source), environment=self.r.environment,
                              scope="full")


if __name__ == "__main__":
    unittest.main()
