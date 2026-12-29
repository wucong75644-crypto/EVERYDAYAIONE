"""Offline checks for the SSH host pin and CONNECT handshake."""
import importlib.util
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "cloud_transport", Path(__file__).resolve().parents[2] / "deploy/cloud_transport.py"
)
transport = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transport)


class CloudTransportTests(unittest.TestCase):
    def test_wrong_host_or_address_rejected_before_key_write(self):
        for address in ("100.64.0.1", "192.0.2.1"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                transport.prepare(None, f"{address} ssh-ed25519 AQID", "")

    def test_wrong_client_rejected(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as directory, patch.object(
            transport, "HOST_FP", transport.fingerprint("AQID")
        ), patch.object(transport.subprocess, "run") as run:
            run.return_value.stdout = b"ssh-ed25519 AQID"
            with self.assertRaisesRegex(ValueError, "client identity"):
                transport.prepare(Path(directory), "100.64.0.1 ssh-ed25519 AQID",
                                  "-----BEGIN OPENSSH PRIVATE KEY----- AQID -----END OPENSSH PRIVATE KEY-----")
            self.assertEqual((Path(directory) / "identity").stat().st_mode & 0o777, 0o600)
            self.assertFalse((Path(directory) / "config.env").exists())

    def test_connect_preserves_banner(self):
        client, proxy = socket.socketpair()
        with client, proxy:
            proxy.sendall(b"HTTP/1.1 200 OK\r\n\r\nSSH-2.0-test\r\n")
            transport.tunnel(client, "100.64.0.1")
            self.assertTrue(proxy.recv(1024).startswith(b"CONNECT 100.64.0.1:22 HTTP/1.1"))
            self.assertEqual(client.recv(1024), b"SSH-2.0-test\r\n")

    def test_proxy_denial(self):
        client, proxy = socket.socketpair()
        with client, proxy:
            proxy.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            with self.assertRaises(ConnectionError):
                transport.tunnel(client, "100.64.0.1")
