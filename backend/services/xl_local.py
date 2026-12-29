"""Single-request Unix transport. The API never opens the registry or signer files."""
import json
import socket
import struct
from contextlib import contextmanager

from fastapi import HTTPException

from services.xl_update_protocol import compact, require

SOCKET = "/run/xiaolan-store.sock"


def send(conn, data):
    packet = compact(data)
    conn.sendall(struct.pack("!I", len(packet)) + packet)


def read_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        part = conn.recv(min(65536, n - len(buf)))
        require(part, 503)
        buf.extend(part)
    return bytes(buf)


def receive(conn, maximum=131072):
    n, = struct.unpack("!I", read_exact(conn, 4))
    require(0 < n <= maximum, 503)
    return json.loads(read_exact(conn, n))


@contextmanager
def exchange(op, actor="", version="", action="", data=None, chunk=b""):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(230)
        try:
            conn.connect(SOCKET)
            nonce = receive(conn)
            send(conn, [nonce, op, actor, version, action])
            if op != "owner":
                send(conn, [data, len(chunk)])
                conn.sendall(chunk)
            code, result = receive(conn, 64 * 1024 * 1024)
            if code != 200:
                raise HTTPException(code, result)
            yield conn, result
        except (OSError, ValueError, TypeError):
            raise HTTPException(503, "release_unavailable") from None


def call(*args, **kwargs):
    with exchange(*args, **kwargs) as (_, result):
        return result


class RemoteStore:
    def history(self, actor):
        return call("history", actor)

    def create(self, actor, version, notes):
        return call("create", actor, version, data=notes)

    def change(self, actor, version, action, form):
        return call("change", actor, version, action, form.model_dump())

    def upload(self, actor, version, name, sha, offset, total, chunk):
        return call("upload", actor, version, data=[name, sha, offset, total], chunk=chunk)

    def manifest(self):
        return call("manifest").encode()

    def download(self, name):
        with exchange("download", data=name) as (conn, size):
            return conn.makefile("rb"), size
