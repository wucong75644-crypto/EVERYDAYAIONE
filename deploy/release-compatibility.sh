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
    request=$(printf '%s' "$release_lock_token" | command python3 -I "$helper" request \
        "$phase" "$current" "$EVERYDAYAI_RELEASE_COMMIT" "$EVERYDAYAI_RELEASE_MODE" \
        "$EVERYDAYAI_RELEASE_SOURCE" "$SERVER_HOST:$SERVER_PORT" "$REMOTE_APP_DIR" "$@") || return 1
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
