"""Isolated XL-01 lab. Never import this test signer from the production app."""

import base64
import json
import logging
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from services.xl_update_protocol import (
    DAY,
    compact,
    require,
    verified_file,
    version_code,
)

ROLES = ("editor", "reviewer", "owner")


def private_file(path, data):
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
    ) as f:
        f.write(data)


class Lab:
    def __init__(self, root: Path, clock):
        self.root, self.clock = root, clock
        self.files = root / "files"
        self.db = root / "lab.sqlite"
        self.key = root / "test.key"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(
            not root.is_symlink()
            and root.stat().st_uid == os.getuid()
            and not root.stat().st_mode & 0o077,
            503,
        )
        self.files.mkdir(exist_ok=True, mode=0o700)
        require(not self.files.is_symlink(), 503)
        if not self.db.exists():
            key = Ed25519PrivateKey.generate()
            private_file(self.key, key.private_bytes_raw())
            private_file(
                root / "public.pem",
                key.public_key().public_bytes(
                    ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo
                ),
            )
            for role in ROLES:
                private_file(root / (role + ".token"), secrets.token_hex(32).encode())
        self.public = ser.load_pem_public_key((root / "public.pem").read_bytes())
        self.auth = {
            r: b"Bearer " + (root / (r + ".token")).read_bytes() for r in ROLES
        }
        require(
            len(set(self.auth.values())) == len(ROLES)
            and all(len(v) == 71 for v in self.auth.values()),
            503,
        )
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS versions(
                version TEXT PRIMARY KEY, notes TEXT, status TEXT, name TEXT, sha256 TEXT,
                bytes INTEGER, publishedAt INTEGER)""")
            db.execute(
                "CREATE TABLE IF NOT EXISTS audit(at INTEGER,actor TEXT,action TEXT,version TEXT,detail TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS stable(id INTEGER PRIMARY KEY,expires INTEGER,body BLOB)"
            )
            if not db.execute("SELECT 1 FROM stable").fetchone():
                self.sign(db, None)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.db, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def audit(self, db, actor, action, version, detail=""):
        db.execute(
            "INSERT INTO audit VALUES (?,?,?,?,?)",
            (self.clock(), actor, action, version, detail),
        )

    def sign(self, db, row):
        expires = self.clock() + 3 * DAY
        data = dict(
            product="EverydayAi",
            channel="stable",
            status="withdrawn",
            approved=False,
            expiresAt=expires,
        )
        if row:
            require(
                row["status"] == "published" and 0 < row["publishedAt"] <= self.clock()
            )
            verified_file(self.files / row["name"], row).close()
            data.update(
                status="published",
                approved=True,
                version=row["version"],
                publishedAt=row["publishedAt"],
                notes=row["notes"],
                artifacts=[{k: row[k] for k in ("name", "bytes", "sha256")}],
            )
        raw = compact(data)
        key = Ed25519PrivateKey.from_private_bytes(self.key.read_bytes())
        sig = key.sign(raw)
        self.public.verify(sig, raw)
        body = compact(
            dict(
                payload=base64.b64encode(raw).decode(),
                signature=base64.b64encode(sig).decode(),
            )
        )
        require(len(body) <= 65536, 413)
        db.execute("INSERT OR REPLACE INTO stable VALUES (1,?,?)", (expires, body))
        self.audit(db, "signer", data["status"], data.get("version"), str(expires))

    def current(self, db):
        row = db.execute("SELECT * FROM versions WHERE status='published'").fetchone()
        expires, body = db.execute("SELECT expires,body FROM stable").fetchone()
        now = self.clock()
        if expires - now <= 2 * DAY:
            try:
                self.sign(db, row)
                expires, body = db.execute("SELECT expires,body FROM stable").fetchone()
            except Exception:
                logging.error(
                    "XL lab renewal failed, urgent=%s", expires - now <= DAY // 2
                )
        require(0 < expires - now <= 7 * DAY and len(body) <= 65536, 503)
        obj = json.loads(body)
        raw = base64.b64decode(obj["payload"], validate=True)
        self.public.verify(base64.b64decode(obj["signature"], validate=True), raw)
        data = json.loads(raw)
        require(
            data["expiresAt"] == expires
            and data["approved"] is bool(row)
            and data.get("version") == (row["version"] if row else None),
            503,
        )
        if row:
            require(
                row["publishedAt"] <= now
                and data["artifacts"]
                == [{k: row[k] for k in ("name", "bytes", "sha256")}],
                503,
            )
        return body, row

    def change(self, version, action, actor, data):
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM versions WHERE version=?", (version,)
            ).fetchone()
            require(row, 404)
            detail = ""
            if action == "edit":
                require(row["status"] in ("draft", "uploaded"))
                db.execute(
                    "UPDATE versions SET notes=? WHERE version=?", (data.notes, version)
                )
                detail = data.notes
            elif action == "withdraw":
                require(row["status"] == "published" and data.reason.strip())
                db.execute(
                    "UPDATE versions SET status='withdrawn' WHERE version=?", (version,)
                )
                self.sign(db, None)
                detail = data.reason
            elif action == "publish":
                require(row["status"] == "approved")
                require(
                    all(
                        version_code(version) > version_code(r[0])
                        for r in db.execute(
                            "SELECT version FROM versions WHERE publishedAt IS NOT NULL"
                        )
                    )
                )
                db.execute(
                    "UPDATE versions SET status='superseded' WHERE status='published'"
                )
                db.execute(
                    "UPDATE versions SET status='published',publishedAt=? WHERE version=?",
                    (self.clock(), version),
                )
                self.sign(
                    db,
                    db.execute(
                        "SELECT * FROM versions WHERE version=?", (version,)
                    ).fetchone(),
                )
            else:
                before, after = {
                    "submit": ("uploaded", "pending"),
                    "approve": ("pending", "approved"),
                }[action]
                require(row["status"] == before)
                if action == "approve":
                    require(data.sha256 == row["sha256"])
                verified_file(self.files / row["name"], row).close()
                detail = row["sha256"]
                db.execute(
                    "UPDATE versions SET status=? WHERE version=?", (after, version)
                )
            self.audit(db, actor, action, version, detail)
