"""Controlled, single-host XL provisioning. Never select a replacement owner or rotate a key."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import psycopg
from pathlib import Path

from cryptography.hazmat.primitives.serialization import load_pem_public_key
from dotenv import dotenv_values

ROOT = Path("/var/www/everydayai")
CONFIG = Path("/etc/xiaolan-update")
NGINX = Path("/etc/nginx/conf.d/everydayai.conf")
HERE = Path(__file__).resolve().parent


def check(ok):
    if not ok:
        raise RuntimeError("XL deployment precondition not met")


def owner(pin):
    path = CONFIG / "owner"
    if path.exists():
        uid = path.read_text().strip()
    else:
        check(re.fullmatch("[0-9a-f]{64}", pin))
        url = dotenv_values(ROOT / "backend/.env")["DATABASE_URL"]
        with psycopg.connect(url, connect_timeout=5) as conn:
            db = conn.execute("select current_database()").fetchone()[0]
        check(re.fullmatch("[a-zA-Z0-9_]+", db))
        uid = subprocess.check_output(
            [
                "sudo",
                "-n",
                "-u",
                "postgres",
                "psql",
                "-XAt",
                "-d",
                db,
                "-c",
                "SELECT id FROM public.users WHERE role='super_admin' AND status='active'",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    check(re.fullmatch("[0-9a-f-]{36}", uid))
    if pin != "existing":
        check(hashlib.sha256(uid.encode()).hexdigest() == pin)
    return uid


def nginx_candidate(original):
    route = (
        (HERE.parent / "nginx.conf")
        .read_text()
        .split("    location ^~ /xiaolan/releases/ {", 1)[1]
        .split("\n    }", 1)[0]
    )
    block = (
        "    location ^~ /xiaolan/releases/ {"
        + route.replace("http://backend;", "http://127.0.0.1:8000;")
        + "\n    }\n"
    )
    # Keep the host's existing limit zones; the template's named zone may not exist.
    block = "\n".join(x for x in block.split("\n") if "limit_req zone=" not in x)
    if block in original:
        return original
    marker = "    location /api {"
    check(
        original.count(marker) == 1
        and "/xiaolan/releases/" not in original
        and "proxy_pass http://127.0.0.1:8000;" in original
    )
    return original.replace(marker, block + "\n" + marker)


def nginx(first):
    check(NGINX.is_file() and not NGINX.is_symlink())
    old = NGINX.read_text()
    new = nginx_candidate(old)
    if old == new:
        return verify(first, True)

    def apply(text):
        with tempfile.NamedTemporaryFile("w", dir=NGINX.parent, delete=False) as f:
            f.write(text)
            os.fchmod(f.fileno(), NGINX.stat().st_mode & 0o777)
        os.replace(f.name, NGINX)
        subprocess.run(["nginx", "-t"], check=True)
        subprocess.run(["systemctl", "reload", "nginx"], check=True)

    subprocess.run(["nginx", "-t"], check=True)
    backup = CONFIG / "nginx.before"
    if not backup.exists():
        with backup.open("x") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(old)
    try:
        apply(new)
        verify(first, True)
    except Exception:
        apply(old)
        raise


def verify(first, tls=False):
    request = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = "http://127.0.0.1:8000/xiaolan/releases/stable.json"
    if tls:
        time.sleep(2)
        body = subprocess.check_output(
            [
                "curl",
                "--noproxy",
                "*",
                "--resolve",
                "everydayai.com.cn:443:127.0.0.1",
                "--fail",
                "--silent",
                "--max-time",
                "30",
                "--include",
                "--max-filesize",
                "65536",
                "https://everydayai.com.cn/xiaolan/releases/stable.json",
            ]
        )
        headers, body = body.split(b"\r\n\r\n", 1)
        lines = headers.lower().split(b"\r\n")
        check(
            lines[0].split()[1] == b"200"
            and b"cache-control: no-store" in lines
            and any(h.startswith(b"content-type: application/json") for h in lines)
        )
    else:
        body = fetch(request, url)
    validate(body, first)


def fetch(request, url):
    with request.open(url, timeout=30) as response:
        check(
            response.status == 200
            and response.geturl() == url
            and response.headers["Cache-Control"] == "no-store"
        )
        return response.read(65537)


def validate(body, first):
    check(len(body) <= 65536)
    obj = json.loads(body)
    raw = base64.b64decode(obj["payload"], validate=True)
    key = load_pem_public_key((CONFIG / "public.pem").read_bytes())
    key.verify(base64.b64decode(obj["signature"], validate=True), raw)
    data = json.loads(raw)
    check(
        data["product"] == "EverydayAi"
        and data["channel"] == "stable"
        and 0 < data["expiresAt"] - int(time.time() * 1000) <= 604800000
    )
    if first:
        check(
            data["status"] == "withdrawn"
            and data["approved"] is False
            and not data.get("artifacts")
        )


def main(token, pin):
    check(
        token and Path(str(ROOT) + ".release-lock/owner").read_text().strip() == token
    )
    if pin == "existing" and not (CONFIG / "owner").exists():
        check(not CONFIG.exists())
        return
    nginx_candidate(NGINX.read_text())
    subprocess.run(["bash", str(HERE / "install.sh"), owner(pin)], check=True)
    verify(pin != "existing")
    nginx(pin != "existing")
    print("XL signed channel ready")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except Exception as error:
        sys.exit("XL provisioning failed: " + type(error).__name__)
