"""Single-host Windows release registry. Only public verification material lives here."""

import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException

from services.xl_approval import read_packet
from services.xl_update_protocol import (
    DAY,
    LIMIT,
    compact,
    require,
    verified_file,
    version_code,
)

CHUNK = 8 * 1024 * 1024
PREFIX = dict(product="EverydayAi", channel="stable")


def distinct(pairs):
    require(len(dict(pairs)) == len(pairs), 400)
    return dict(pairs)


def decode(public_key, envelope, now):
    require(public_key is not None, 503)
    require(
        isinstance(envelope, dict)
        and set(envelope) == {"payload", "signature"}
        and all(isinstance(x, str) for x in envelope.values())
        and len(compact(envelope)) <= 65536,
        400,
    )
    try:
        raw, signature = (
            base64.b64decode(envelope[k], validate=True)
            for k in ("payload", "signature")
        )
        public_key.verify(signature, raw)
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=distinct)
    except (ValueError, InvalidSignature, RecursionError):
        raise HTTPException(400, "invalid_signature") from None
    require(
        isinstance(data, dict)
        and type(data.get("expiresAt")) is int
        and now < data["expiresAt"] <= now + 7 * DAY,
        400,
    )
    return data


def matches(data, row):
    expected = dict(
        PREFIX, status="withdrawn", approved=False, expiresAt=data["expiresAt"]
    )
    if row:
        expected.update(
            status="published",
            approved=True,
            version=row["version"],
            notes=row["notes"],
            publishedAt=row["publishedAt"],
            artifacts=[{k: row[k] for k in ("name", "sha256", "bytes")}],
        )
    require(type(data.get("approved")) is bool and data == expected)
    if row:
        require(
            type(data["publishedAt"]) is int
            and type(data["artifacts"][0]["bytes"]) is int
        )


class ReleaseStore:
    def __init__(
        self,
        root: Path,
        public_key,
        clock=lambda: time.time_ns() // 1000000,
        *,
        outbox=None,
    ):
        self.signing = None
        self.last_warning = 0
        self.outbox = outbox or Path(root) / "outbox"
        self.root, self.key, self.clock = Path(root), public_key, clock
        self.files = self.root / "files"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.files.mkdir(exist_ok=True, mode=0o700)
        require(not self.root.is_symlink() and not self.files.is_symlink(), 503)
        with closing(sqlite3.connect(self.root / "registry.sqlite")) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS approvals(
                generation INTEGER PRIMARY KEY, action TEXT,version TEXT,sha TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS releases(
                version TEXT PRIMARY KEY, notes TEXT NOT NULL, status TEXT NOT NULL,
                name TEXT UNIQUE, sha256 TEXT, bytes INTEGER, uploadedBytes INTEGER DEFAULT 0,
                createdBy TEXT NOT NULL, submittedBy TEXT, approvedBy TEXT, publishedAt INTEGER)""")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS current_release ON releases(status) WHERE status='published'"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS channel(id INTEGER PRIMARY KEY CHECK(id=1),body BLOB,expires INTEGER)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS audit(at INTEGER,actor TEXT,action TEXT,version TEXT,detail TEXT)"
            )

    @contextmanager
    def transaction(self, write=True):
        with (
            closing(sqlite3.connect(self.root / "registry.sqlite", timeout=20)) as db,
            db,
        ):
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def audit(self, db, actor, action, version, detail=""):
        db.execute(
            "INSERT INTO audit VALUES(?,?,?,?,?)",
            (self.clock(), actor, action, version, detail),
        )

    def download(self, name):
        with self.transaction(False) as db:
            _, _, row = self.current(db)
            require(row and name == row["name"], 404)
        stream = verified_file(self.files / name, row)
        try:
            with self.transaction(False) as db:
                _, _, active = self.current(db)
                require(active and active["name"] == name, 404)
            return stream, row["bytes"]
        except BaseException:
            stream.close()
            raise

    def current(self, db):
        active = db.execute(
            "SELECT * FROM releases WHERE status='published'"
        ).fetchone()
        record = db.execute("SELECT body,expires FROM channel").fetchone()
        require(record, 503)
        try:
            data = decode(self.key, json.loads(record["body"]), self.clock())
            matches(data, active)
            require(
                data["expiresAt"] == record["expires"]
                and data.get("publishedAt", 0) <= self.clock()
            )
        except (ValueError, HTTPException):
            raise HTTPException(503, "release_unavailable") from None
        return record["body"], data, active

    @staticmethod
    def generation(db):
        return db.execute(
            "SELECT COALESCE(MAX(generation),-1) FROM approvals"
        ).fetchone()[0]

    def approved(self, generation, action, version, sha):
        return read_packet(
            self.key,
            self.outbox / f"{generation}.json",
            generation,
            action,
            version,
            sha,
        )

    def ready(self, row, generation):
        if row["status"] not in ("approved", "published"):
            return False
        if self.signing:
            return self.key is not None and generation > 0
        action = "publish" if row["status"] == "approved" else "withdraw"
        try:
            env = self.approved(generation, action, row["version"], row["sha256"])
            data = decode(self.key, env, self.clock())
            if action == "publish":
                ts = data.get("publishedAt")
                require(type(ts) is int and 0 < ts <= self.clock())
                matches(data, dict(row, publishedAt=ts))
            else:
                matches(data, None)
            return True
        except HTTPException:
            return False

    def refresh(self):
        # Never accept a web-supplied envelope. A timer can extend the exact
        # active generation, never advance it. Recheck under the write lock.
        with self.transaction(False) as db:
            generation = self.generation(db)
            ref = db.execute(
                "SELECT * FROM approvals WHERE generation=?", (generation,)
            ).fetchone()
            proof = tuple(ref) if ref else (0, "initialize", "", "")
            env = self.approved(*proof)
            data = decode(self.key, env, self.clock())
            old = db.execute("SELECT expires FROM channel").fetchone()
            if old and data["expiresAt"] <= old[0]:
                require(old[0] - self.clock() > DAY // 2, 503)
                return False
        with self.transaction() as db:
            require(generation == self.generation(db))
            row = db.execute(
                "SELECT * FROM releases WHERE status='published'"
            ).fetchone()
            if not ref:
                require(not row and generation == -1)
                db.execute("INSERT INTO approvals VALUES(?,?,?,?)", proof)
            self.switch(db, env, row, True)
            self.audit(
                db, "independent-signer", "renew", proof[2], str(data["expiresAt"])
            )
        return True

    def sync(self):
        try:
            if self.signing and self.signing.pending.exists():
                with self.signing.locked(wait=False) as acquired:
                    if acquired:
                        self.signing.recover(self)
            self.refresh()
        except HTTPException:
            # Retain a still-valid directory. Never log signatures, credentials or payloads.
            now = self.clock()
            if now >= self.last_warning + 3600000:
                with self.transaction(False) as db:
                    row = db.execute("SELECT expires FROM channel").fetchone()
                self.last_warning = now
                if not row or row[0] <= now + DAY // 2:
                    logging.error(
                        "XL-01 directory unavailable or less than 12 hours remain"
                    )
                else:
                    logging.warning(
                        "XL-01 active renewal unavailable; retaining valid directory"
                    )

    def history(self):
        with self.transaction(False) as db:
            try:
                _, data, _ = self.current(db)
            except HTTPException:
                data = {"status": "unavailable", "expiresAt": None}
            generation = self.generation(db) + 1
            return dict(
                signerReady=self.key is not None and generation > 0,
                nextGeneration=generation,
                channel=data["status"],
                expiresAt=data["expiresAt"],
                versions=[
                    dict(r, signable=self.ready(r, generation))
                    for r in db.execute("SELECT * FROM releases ORDER BY rowid DESC")
                ],
                audit=[
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM audit ORDER BY rowid DESC LIMIT 100"
                    )
                ],
            )

    def create(self, actor, version, notes):
        version_code(version)
        require(notes.strip(), 400)
        with self.transaction() as db:
            require(
                db.execute(
                    """INSERT OR IGNORE INTO releases(version,notes,status,createdBy)
                       VALUES(?,?,'draft',?)""",
                    (version, notes, actor),
                ).rowcount
            )
            self.audit(db, actor, "create", version, notes)

    def upload(self, actor, version, name, sha, offset, total, chunk):
        version_code(version)
        require(
            name == f"EverydayAi-{version}-win32-x64.exe"
            and re.fullmatch("[0-9a-f]{64}", sha)
            and 0 <= offset < total <= LIMIT
            and 0 < len(chunk) <= CHUNK
            and offset + len(chunk) <= total,
            400,
        )
        with self.transaction() as db:
            row = self.find(db, version)
            require(row["createdBy"] == actor, 403)
            require(
                row["status"] in ("draft", "uploading")
                and offset == row["uploadedBytes"]
            )
            if offset:
                require((row["sha256"], row["bytes"]) == (sha, total))
            path = self.files / name
            require(not path.is_symlink(), 503)
            done = offset + len(chunk)
            with path.open("r+b" if offset else "wb") as f:
                require(os.fstat(f.fileno()).st_size >= offset)
                f.seek(offset)
                f.write(chunk)
                f.truncate()
                f.flush()
                os.fsync(f.fileno())
            complete = done == total
            if complete:
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != sha:
                        db.execute(
                            """UPDATE releases SET status='draft',uploadedBytes=0,sha256=NULL,
                                      bytes=NULL,name=NULL WHERE version=?""",
                            (version,),
                        )
                        path.unlink()
                        self.audit(db, actor, "digest_failed", version)
                        db.commit()
                        raise HTTPException(400, "digest_failed")
                self.audit(db, actor, "upload", version, sha)
            db.execute(
                """UPDATE releases SET status=?,name=?,sha256=?,bytes=?,uploadedBytes=?
                       WHERE version=?""",
                (
                    "uploaded" if complete else "uploading",
                    name,
                    sha,
                    total,
                    done,
                    version,
                ),
            )
        return {"uploadedBytes": done}

    @staticmethod
    def find(db, version):
        row = db.execute(
            "SELECT * FROM releases WHERE version=?", (version,)
        ).fetchone()
        require(row, 404)
        return row

    def switch(self, db, envelope, row, renew=False):
        data = decode(self.key, envelope, self.clock())
        matches(data, row)
        old = db.execute("SELECT expires FROM channel").fetchone()
        if renew:
            require((old and data["expiresAt"] > old[0]) or (not old and row is None))
        if row:
            verified_file(self.files / row["name"], row).close()
        db.execute(
            "INSERT OR REPLACE INTO channel VALUES(1,?,?)",
            (compact(envelope), data["expiresAt"]),
        )
        self.current(db)
        return data

    def change(self, actor, version, action, form):
        if self.signing and action in ("publish", "withdraw"):
            return self.signing.change(self, actor, version, action, form)
        return self.transition(actor, version, action, form)

    def transition(self, actor, version, action, form):
        with self.transaction() as db:
            row = self.find(db, version)
            status = row["status"]
            detail = row["sha256"] or ""
            if action in ("publish", "withdraw"):
                generation = self.generation(db) + 1
                require(generation > 0)
                proof = (generation, action, version, row["sha256"])
                if self.signing:
                    plan = dict(
                        generation=generation,
                        action=action,
                        version=version,
                        sha256=row["sha256"],
                    )
                    if action == "publish":
                        require(status == "approved" and row["approvedBy"] == actor)
                        require(
                            all(
                                version_code(version) > version_code(v[0])
                                for v in db.execute(
                                    "SELECT version FROM releases WHERE publishedAt IS NOT NULL"
                                )
                            )
                        )
                        verified_file(self.files / row["name"], row).close()
                        plan.update(
                            notes=row["notes"],
                            bytes=row["bytes"],
                            publishedAt=self.clock(),
                        )
                    else:
                        require(status == "published" and form.reason.strip())
                    self.signing.stage(plan)
                envelope = self.approved(*proof)
                db.execute("INSERT INTO approvals VALUES(?,?,?,?)", proof)
            if action == "edit":
                require(status in ("draft", "uploaded") and form.notes.strip())
                require(row["createdBy"] == actor, 403)
                db.execute(
                    "UPDATE releases SET notes=? WHERE version=?", (form.notes, version)
                )
                detail = form.notes
            elif action == "submit":
                require(status == "uploaded")
                require(row["createdBy"] == actor, 403)
                db.execute(
                    "UPDATE releases SET status='pending',submittedBy=? WHERE version=?",
                    (actor, version),
                )
            elif action == "approve":
                require(status == "pending" and form.sha256 == row["sha256"])
                require(row["submittedBy"] == actor, 403)
                verified_file(self.files / row["name"], row).close()
                db.execute(
                    "UPDATE releases SET status='approved',approvedBy=? WHERE version=?",
                    (actor, version),
                )
            elif action == "publish":
                require(status == "approved")
                require(
                    all(
                        version_code(version) > version_code(v[0])
                        for v in db.execute(
                            "SELECT version FROM releases WHERE publishedAt IS NOT NULL"
                        )
                    )
                )
                ts = decode(self.key, envelope, self.clock()).get("publishedAt")
                require(type(ts) is int and 0 < ts <= self.clock())
                db.execute(
                    "UPDATE releases SET status='superseded' WHERE status='published'"
                )
                db.execute(
                    "UPDATE releases SET status='published',publishedAt=? WHERE version=?",
                    (ts, version),
                )
                self.switch(db, envelope, self.find(db, version))
            elif action == "withdraw":
                require(status == "published" and form.reason.strip())
                db.execute(
                    "UPDATE releases SET status='withdrawn' WHERE version=?", (version,)
                )
                self.switch(db, envelope, None)
                detail = form.reason
            else:
                raise HTTPException(404)
            self.audit(db, actor, action, version, detail)
