"""Prepare a per-release OpenSSH transport. No Git or deployment operations."""
import base64
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading

# Public fingerprints verified independently of the VPN and the checked-out host.
HOST_FP = "SHA256:R02at/23j70ohvrAJ7f3J3WNCSof50iIBYBrqFfa7n0"
CLIENT_FP = "SHA256:9RjfhoztwNVIxElN6Q9P7SOn9xv/drdkYKBREmhYgPU"
ALIAS = "everydayai-production"


def fingerprint(blob):
    digest = hashlib.sha256(base64.b64decode(blob, validate=True)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def prepare(directory, host_line, private_key):
    host, kind, blob = host_line.split()
    address = ipaddress.IPv4Address(host)
    if address not in ipaddress.ip_network("100.64.0.0/10"):
        raise ValueError("Expected a Tailscale address")
    if kind != "ssh-ed25519" or fingerprint(blob) != HOST_FP:
        raise ValueError("Wrong server identity")
    match = re.fullmatch(
        r"\s*-----BEGIN OPENSSH PRIVATE KEY-----(.*?)-----END OPENSSH PRIVATE KEY-----\s*",
        private_key, re.S,
    )
    if not match:
        raise ValueError("Invalid identity")
    payload = "".join(match[1].split())
    lines = [payload[i:i+64] for i in range(0, len(payload), 64)]
    key = directory / "identity"
    key.write_text("\n".join(["-----BEGIN OPENSSH PRIVATE KEY-----", *lines,
                              "-----END OPENSSH PRIVATE KEY-----", ""]))
    key.chmod(0o600)
    pub = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)],
                         capture_output=True, check=True).stdout.split()
    if pub[0] != b"ssh-ed25519" or fingerprint(pub[1]) != CLIENT_FP:
        raise ValueError("Wrong client identity")

    # The task worktree can disappear before the final lock release.
    shutil.copyfile(__file__, directory / "relay.py")
    (directory / "hosts").write_text(f"{ALIAS} {kind} {blob}\n")
    (directory / "ssh_config").write_text(f"""Host {ALIAS}
    HostName {address}
    HostKeyAlias {ALIAS}
    User root
    Port 22
    IdentityFile {directory}/identity
    IdentitiesOnly yes
    IdentityAgent none
    PreferredAuthentications publickey
    BatchMode yes
    StrictHostKeyChecking yes
    UserKnownHostsFile {directory}/hosts
    GlobalKnownHostsFile /dev/null
    UpdateHostKeys no
    ProxyCommand python3 -I {directory}/relay.py relay {address}
""")
    # rsync -e ssh may pass '-l root HOST' instead of 'root@HOST'.
    # Other SSH destinations (notably Git) retain the caller's own SSH setup.
    binary = directory / "bin"
    binary.mkdir()
    ssh = shlex.quote(shutil.which("ssh") or sys.exit("缺少 ssh"))
    wrapper = binary / "ssh"
    wrapper.write_text(f"""#!/bin/sh
for arg do
    case "$arg" in
        {ALIAS}|root@{ALIAS}) exec {ssh} -F {directory}/ssh_config -o ConnectTimeout=60 "$@" ;;
    esac
done
exec {ssh} "$@"
""")
    wrapper.chmod(0o700)
    (directory / "config.env").write_text(f"""SERVER_HOST={ALIAS}
SERVER_USER=root
SERVER_PORT=22
REMOTE_APP_DIR=/var/www/everydayai
REMOTE_FRONTEND_DIR=/var/www/everydayai/frontend
REMOTE_BACKEND_DIR=/var/www/everydayai/backend
RUN_MIGRATIONS=true
BACKEND_PORT=8000
FRONTEND_PORT=3000
""")


def tunnel(sock, address):
    target = f"{address}:22"
    sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"))
    # Never consume the SSH banner beyond the header terminator.
    headers = bytearray()
    while not headers.endswith(b"\r\n\r\n"):
        part = sock.recv(1)
        if not part or len(headers) >= 65536:
            raise ConnectionError("Invalid CONNECT response")
        headers.extend(part)
    if not re.match(rb"HTTP/1\.[01] 200(?: |\r\n)", headers):
        raise ConnectionError("CONNECT failed")
    sock.settimeout(None)


def relay(address):
    with socket.create_connection(("proxy", 8088), timeout=60) as sock:
        tunnel(sock, address)

        def send():
            try:
                while chunk := os.read(0, 65536):
                    sock.sendall(chunk)
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                sock.close()

        threading.Thread(target=send, daemon=True).start()
        while chunk := sock.recv(65536):
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    if sys.argv[1] == "relay":
        relay(ipaddress.IPv4Address(sys.argv[2]))
    else:
        os.umask(0o077)
        try:
            prepare(Path(sys.argv[1]), os.environ.get("EVERYDAYAI_PROD_KNOWN_HOST", ""),
                    sys.stdin.read())
        except (ValueError, OSError, subprocess.CalledProcessError):
            sys.exit("云端 SSH 配置无效，请核对主机记录、密钥格式、指纹及 OpenSSH 工具")
