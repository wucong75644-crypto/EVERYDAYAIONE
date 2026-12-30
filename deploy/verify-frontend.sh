#!/bin/bash
# Run on the origin using the production virtual host and normal TLS validation.
set -euo pipefail
[[ $# -ge 4 ]] || exit 1
host=$1
shift
[[ "$host" =~ ^[a-zA-Z0-9.-]+$ ]] || exit 1
body=$(mktemp)
trap 'rm -f -- "$body"' EXIT
for probe in "$@"; do
    expected=${probe%%:*}
    path=${probe#*:}
    [[ "$expected" =~ ^[a-f0-9]{64}$ && "$path" =~ ^/[a-zA-Z0-9_./-]*$ ]] || exit 1
    status=$(curl -q --silent --show-error --noproxy '*' --max-time 10 \
        --resolve "$host:443:127.0.0.1" --output "$body" --write-out '%{http_code}' \
        "https://$host$path")
    actual=$(sha256sum "$body")
    if [[ "$status" != 200 || "${actual%% *}" != "$expected" ]]; then
        echo "Frontend readiness failed: $path HTTP $status or content mismatch" >&2
        exit 1
    fi
done
echo "Frontend readiness passed: $# routes and assets"
