# Called from the controlling checkout, never sourced from an old release target.
release_current_identity() {
    local receipt
    if release_remote_state read; then
        return 0
    fi
    [[ "$EVERYDAYAI_RELEASE_MODE" == preview ]] || return 1
    receipt=$(release_remote_state read-recovery) || return 1
    [[ "${receipt#*$'\n'}" == "$EVERYDAYAI_RELEASE_SOURCE" ]] || return 1
    # The failed attempt SHA is not proof of the active version.
    remote_exec /usr/local/libexec/everydayai-release-compatibility-v1 --current
}

release_compatibility_check() (
    set -eo pipefail
    local helper="$EVERYDAYAI_RELEASE_CALLER/deploy/release_compatibility.py"
    local phase=$1 current request decision again
    shift
    release_remote_state assert || return 1
    current=$(release_current_identity) || return 1
    [[ "$current" == "${EVERYDAYAI_RELEASE_ORIGINAL:?}" ]] || return 1
    if [[ "${EVERYDAYAI_DELIVERY_PATH:-}" == prepare ]]; then
        [[ "$(release_first_config)" == "${EVERYDAYAI_FIRST_PIN:?}" ]] || return 1
    fi
    request=$(printf '%s' "$release_lock_token" | command python3 -I "$helper" request \
        "$phase" "$current" "$EVERYDAYAI_RELEASE_COMMIT" "$EVERYDAYAI_RELEASE_MODE" \
        "$EVERYDAYAI_RELEASE_SOURCE" "$SERVER_HOST:$SERVER_PORT" "$REMOTE_APP_DIR" "$@") || return 1
    if [[ "${EVERYDAYAI_DELIVERY_PATH:-}" == prepare ]]; then
        [[ "$(release_first_config)" == "${EVERYDAYAI_FIRST_PIN:?}" ]] || return 1
        if [[ "$phase" == before ]]; then
            [[ "$request" == "${EVERYDAYAI_FIRST_REQUEST:?}" ]] || return 1
        else
            [[ "$request" == "${first_final:?}" ]] || return 1
            release_first_io compare "$request" || return 1
        fi
    fi
    decision=$(printf '%s\n' "$request" | remote_exec /usr/local/libexec/everydayai-release-compatibility-v1 \
        | command python3 -I "$helper" verify "$request") || return 1
    [[ "$decision" =~ ^[a-f0-9]{64}$ ]] || return 1
    again=$(release_current_identity) || return 1
    [[ "$again" == "$current" ]] || return 1
    if [[ "$phase" == final ]]; then
        again=$(printf '%s' "$release_lock_token" | command python3 -I "$helper" request \
            "$phase" "$current" "$EVERYDAYAI_RELEASE_COMMIT" "$EVERYDAYAI_RELEASE_MODE" \
            "$EVERYDAYAI_RELEASE_SOURCE" "$SERVER_HOST:$SERVER_PORT" "$REMOTE_APP_DIR" "$@") || return 1
        [[ "$again" == "$request" ]] || return 1
        printf '%s\n' "$request"
    fi
    printf '%s\n' "$decision"
)

release_compatibility_final() {
    local response decision
    response=$(release_compatibility_check final "$@") || return 1
    decision=${response##*$'\n'}
    maintenance_request=${response%$'\n'*}
    [[ "$decision" == "${EVERYDAYAI_RELEASE_DECISION:?}" ]] || return 1
    if [[ "${EVERYDAYAI_DELIVERY_PATH:-}" == prepare ]]; then
        [[ "$(release_first_config)" == "${EVERYDAYAI_FIRST_PIN:?}" ]] && kill -0 "${EVERYDAYAI_FIRST_PARENT:?}" || return 1
    fi
    release_remote_state assert || return 1
}


# Reconstruct the final manifest from the locked checkout. The parent does not
# trust a receipt file written by its child. The manager must reject any change
# from its pinned drain request, even on a later SSH connection.
release_maintenance_manifest() {
    maintenance_request=$(printf '%s' "$release_lock_token" | command python3 -I \
        "$EVERYDAYAI_RELEASE_CALLER/deploy/release_compatibility.py" request final \
        "$EVERYDAYAI_RELEASE_ORIGINAL" "$EVERYDAYAI_RELEASE_COMMIT" "$EVERYDAYAI_RELEASE_MODE" \
        "$EVERYDAYAI_RELEASE_SOURCE" "$SERVER_HOST:$SERVER_PORT" "$REMOTE_APP_DIR" "$@") || return 1
}

release_maintenance() (
    set -eo pipefail
    local helper="$EVERYDAYAI_RELEASE_CALLER/deploy/release_compatibility.py"
    local phase=$1 challenge
    release_remote_state assert || return 1
    challenge=$(command python3 -I "$helper" challenge "$phase" "${maintenance_request:?}" \
        "${EVERYDAYAI_RELEASE_DECISION:?}") || return 1
    printf '%s\n' "$challenge" | remote_exec /usr/local/libexec/everydayai-release-maintenance-v1 \
        | command python3 -I "$helper" maintenance "$challenge" || return 1
    release_remote_state assert || return 1
    echo "MAINTENANCE phase=$phase status=confirmed"
)

release_online() (
    set -eo pipefail
    local action=$1 response
    release_remote_state assert || return 1
    response=$(printf '%s\n' "${maintenance_request:?}" |
        remote_exec /opt/everydayai-release/venv/bin/python3 -IB /usr/local/libexec/everydayai-release/handoff.py \
            "$action" "${release_lock_token:?}" "${EVERYDAYAI_RELEASE_DECISION:?}") || return 1
    [[ "$response" == "HANDOFF $action $EVERYDAYAI_RELEASE_DECISION" ]] || return 1
    release_remote_state assert || return 1
)

# First maintenance only. Reconstruct the request independently in each
# process. No host authorization is requested until the artifact is fixed.
release_first_request() {
    printf '%s' "${release_lock_token:?}" | command python3 -I \
        "$EVERYDAYAI_RELEASE_CALLER/deploy/release_compatibility.py" request "$1" \
        "$EVERYDAYAI_RELEASE_ORIGINAL" "$EVERYDAYAI_RELEASE_COMMIT" "$EVERYDAYAI_RELEASE_MODE" \
        "$EVERYDAYAI_RELEASE_SOURCE" "$SERVER_HOST:$SERVER_PORT" "$REMOTE_APP_DIR" "${@:2}"
}

release_first_config() {
    [[ "$(git -C "${EVERYDAYAI_RELEASE_CALLER:?}" rev-parse HEAD)" == "${EVERYDAYAI_RELEASE_COMMIT:?}" &&
       "$(git -C "$EVERYDAYAI_RELEASE_CALLER" symbolic-ref --quiet --short HEAD)" == "${EVERYDAYAI_RELEASE_SOURCE:?}" &&
       "$(git rev-parse --abbrev-ref HEAD)" == HEAD &&
       "$(git rev-parse HEAD)" == "$EVERYDAYAI_RELEASE_COMMIT" ]] || return 1
    command python3 -I - "${EVERYDAYAI_FIRST_CONFIG:?}" "${EVERYDAYAI_RELEASE_CALLER:?}" <<'PY'
import hashlib, pathlib, sys
def read(p):
    if not p.is_file() or p.is_symlink():
        raise ValueError("invalid pinned file")
    return p.read_bytes()
cfg=read(pathlib.Path(sys.argv[1]))
if cfg != read(pathlib.Path("deploy/config.env")):
    raise ValueError("configuration changed")
h=hashlib.sha256(cfg)
for name in ("release_compatibility.py","release-compatibility.sh","release.sh","deploy.sh","release-coordination.sh"):
    p=pathlib.Path("deploy")/name
    data=read(p)
    if data != read(pathlib.Path(sys.argv[2])/p):
        raise ValueError("controller helper changed")
    h.update(hashlib.sha256(data).digest())
print(h.hexdigest())
PY
}

# Both directories and files are per invocation. The ready digest is only an
# operator wake-up; neither a signature nor a decision comes from this signal.
release_first_io() {
    command python3 -I - "${EVERYDAYAI_FIRST_DIR:?}" "$@" <<'PY'
import hashlib, os, select, stat, sys, time
from pathlib import Path
root,op,*args=sys.argv[1:]
p=Path(root)
def require(ok):
    if not ok: raise SystemExit("invalid first-maintenance handoff")
def private(st,mode):
    require(st.st_uid==os.geteuid() and st.st_mode==mode)
require(p.is_absolute() and p.resolve()==p)
private(p.lstat(),stat.S_IFDIR|0o700)
def read(name):
    fd=os.open(p/name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as f:
        st=os.fstat(fd)
        private(st,stat.S_IFREG|0o600)
        require(st.st_nlink==1 and 0<st.st_size<131072)
        data=f.read(131072)
        require(len(data)==st.st_size)
        return data
def write(name,data):
    tmp=p/(name+".tmp")
    with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as f:
        f.write(data)
    require(not os.path.lexists(p/name))
    os.rename(tmp,p/name)
def wait(name,seconds):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        require(os.getppid()==executor and not select.select([9],[],[],0)[0])
        if os.path.lexists(p/name): return read(name)
        time.sleep(.25)
    raise SystemExit("first-maintenance timeout: "+name)
executor=os.getppid()
body=args[0].encode()
digest=hashlib.sha256(body).hexdigest()
signal=(digest+"\n").encode()
if op=="gate":
    require(not any(os.path.lexists(p/n) for n in ("ready","gated","decision")))
    write("final.json",body)
    print("FIRST_MAINTENANCE_WAIT sha256="+digest+" timeout=900 ready=<sha256>+LF mode=0600",flush=True)
    require(wait("ready",900)==signal and read("final.json")==body)
elif op=="gated":
    require(read("final.json")==body and read("ready")==signal)
    write("gated",signal)
else:
    require(op=="compare" and read("gated")==signal and read("ready")==signal and read("final.json")==body)
PY
}

release_first_recheck() {
    local pin current before final
    pin=$(release_first_config) || return 1
    [[ "$pin" == "${EVERYDAYAI_FIRST_PIN:?}" ]] || return 1
    release_remote_state assert || return 1
    current=$(release_current_identity) || return 1
    [[ "$current" == "$EVERYDAYAI_RELEASE_ORIGINAL" ]] || return 1
    before=$(release_first_request before "$@") || return 1
    [[ "$before" == "${EVERYDAYAI_FIRST_REQUEST:?}" ]] || return 1
    final=$(release_first_request final "$@") || return 1
    [[ "$final" == "${first_final:?}" ]] || return 1
}

release_first_gate() {
    [[ "$(release_first_config)" == "${EVERYDAYAI_FIRST_PIN:?}" ]] || return 1
    first_final=$(release_first_request final "$@") || return 1
    release_first_io gate "$first_final" || return 1
    release_first_recheck "$@" || return 1
    release_first_io gated "$first_final" || return 1
    IFS= read -r -t 120 EVERYDAYAI_RELEASE_DECISION <&9 || return 1
    exec 9<&-
    [[ "$EVERYDAYAI_RELEASE_DECISION" =~ ^[a-f0-9]{64}$ ]] || return 1
    [[ "$PPID" == "${EVERYDAYAI_FIRST_PARENT:?}" ]] && kill -0 "$PPID" || return 1
    export EVERYDAYAI_RELEASE_DECISION
}

release_first_before() {
    [[ "$(release_first_config)" == "${EVERYDAYAI_FIRST_PIN:?}" ]] || return 1
    first_final=$(release_first_request final "$@") || return 1
    release_first_io compare "$first_final" || return 1
    release_first_recheck "$@" || return 1
    EVERYDAYAI_RELEASE_DECISION=$(release_compatibility_check before "$@") || return 1
    export EVERYDAYAI_RELEASE_DECISION
    printf '%s\n' "$EVERYDAYAI_RELEASE_DECISION" >&8 || return 1
}
