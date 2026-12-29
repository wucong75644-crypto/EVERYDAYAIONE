#!/usr/bin/env bash
# Called from the locked deployment after dependency installation. No release authorization.
set -euo pipefail
umask 077
cd /var/www/everydayai/deploy/xiaolan
py=/var/www/everydayai/backend/venv/bin/python
conf=/etc/xiaolan-update
private=/var/lib/xiaolan-signer
out=/var/lib/xiaolan-outbox
user=xiaolan-signer
group=xiaolan-delivery
[[ $EUID == 0 && ${1:-} =~ ^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$ ]]
first=false
if [[ ! -e $conf/owner ]]; then
    for path in "$conf" "$out" "$private" /opt/xiaolan-signer /var/lib/everydayai/xiaolan-updates; do
        [[ ! -e $path && ! -L $path ]] || { echo 'XL: incomplete prior setup, stop'; exit 1; }
    done
    if getent passwd "$user" >/dev/null || getent group "$group" >/dev/null; then exit 1; fi
    groupadd --system "$group"
    useradd --system --no-create-home --home-dir "$private" --shell /sbin/nologin --gid "$group" "$user"
    install -d -o root -g root -m 0755 "$conf" /opt/xiaolan-signer
    install -d -o "$user" -g "$group" -m 0700 "$private"
    install -d -o "$user" -g "$group" -m 0750 "$out"
    install -d -o root -g root -m 0700 /var/lib/everydayai/xiaolan-updates
    install -o root -g root -m 0644 authorization.withdrawn.json "$conf/authorization.json"
    "$py" -I -B - <<'PY'
import os, pwd
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
u = pwd.getpwnam('xiaolan-signer')
key = Ed25519PrivateKey.generate()
with open('/var/lib/xiaolan-signer/signing.raw','xb') as f:
    f.write(key.private_bytes_raw())
    f.flush()
    os.fsync(f.fileno())
    os.fchown(f.fileno(),u.pw_uid,u.pw_gid)
    os.fchmod(f.fileno(),0o600)
with open('/etc/xiaolan-update/public.pem','xb') as f:
    f.write(key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo))
    os.fchmod(f.fileno(),0o644)
PY
    first=true
else
    [[ $(cat "$conf/owner") == "$1" && -s $conf/public.pem && -s $private/signing.raw && -s $conf/authorization.json ]]
fi
[[ $(id -u "$user") != 0 && $(id -gn "$user") == "$group" ]]
install -o root -g root -m 0644 signer.py /opt/xiaolan-signer/signer.py
install -o root -g root -m 0644 xiaolan-signer.service xiaolan-signer.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start xiaolan-signer.service
systemctl enable --now xiaolan-signer.timer
systemctl is-active --quiet xiaolan-signer.timer
if $first; then
    test -s "$out/0.json"
    printf '%s\n' "$1" > "$conf/owner"
fi
echo 'XL: signing timer ready'
