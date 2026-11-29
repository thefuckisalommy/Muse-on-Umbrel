#!/bin/bash
# Entrypoint for the Muse Gadget Umbrel app.
#
# Runs as root and supervises:
#   - the web UI (status.py) as the unprivileged 'museui' user (always)
#   - the musegadget daemon as the unprivileged 'gadget' user, once an SDK
#     token exists (entered in the web UI, or pre-seeded via token.env)
#   - `musegadget pair`, as 'gadget', when the web UI asks for a window
#
# The daemon runs every shell command Muse sends from chat, so 'gadget' must
# not be able to change its own permissions. The web UI therefore runs as a
# separate user and keeps its settings in /data/control, which gadget cannot
# write; this root loop only ever *reads* what the UI writes, through
# rootctl.py's no-symlink reader. See rootctl.py for the directory layout.
set -euo pipefail

STATE=/data/state
CONTROL=/data/control
UI="$CONTROL/ui"
SYS="$CONTROL/sys"
TOKEN_FILE="$UI/sdk_token"
DOCKER_ENABLED_FILE="$SYS/docker_enabled"
MUSEGADGET_BIN=/opt/musegadget/venv/bin/musegadget
RC=(python3 /opt/musegadget/rootctl.py)
PAIR_WINDOW_S=600
LOOP_S=3

# token.env (advanced pre-seed) sets MUSE_GADGET_TOKEN; accept the SDK's own
# variable name too. Only the daemon and pairing ever get it.
ENV_TOKEN="$(printf '%s' "${MUSEGADGET_SDK_TOKEN:-${MUSE_GADGET_TOKEN:-}}" | tr -d ' \t\r\n')"
unset MUSEGADGET_SDK_TOKEN MUSE_GADGET_TOKEN

# Run a command as gadget/museui. setpriv execs in place (no lingering su
# parent), so $! is the real process and signals reach it. --init-groups
# re-reads /etc/group, which is how the Docker toggle takes effect.
AS_GADGET=(env HOME=/home/gadget USER=gadget LOGNAME=gadget
           setpriv --reuid=gadget --regid=gadget --init-groups --no-new-privs --)
AS_MUSEUI=(env HOME=/nonexistent USER=museui LOGNAME=museui
           setpriv --reuid=museui --regid=museui --init-groups --no-new-privs --)

# -- Docker group ---------------------------------------------------------------
# The host's docker group GID varies between installs (997 is only the common
# default). Detect it from the socket itself.
DOCKER_GID="$(stat -c %g /var/run/docker.sock 2>/dev/null || echo "${DOCKER_GID:-997}")"
if [ "$DOCKER_GID" = "0" ] || [ "$DOCKER_GID" = "$(id -g museui)" ] \
        || [ "$DOCKER_GID" = "$(id -g gadget)" ]; then
    # Never grant Docker access by adding gadget to root's or museui's group.
    DOCKER_GROUP=""
    echo "Docker socket group is $DOCKER_GID; not granting Docker access through it." >&2
elif getent group "$DOCKER_GID" >/dev/null 2>&1; then
    DOCKER_GROUP="$(getent group "$DOCKER_GID" | cut -d: -f1)"
else
    groupadd -o -g "$DOCKER_GID" dockerhost
    DOCKER_GROUP="dockerhost"
fi

# User toggle for Docker access (root-owned flag in sys/, default on).
docker_enabled() { [ "$({ tr -d ' \t\r\n' < "$DOCKER_ENABLED_FILE"; } 2>/dev/null || echo 1)" != "0" ]; }

apply_docker_group() {
    [ -n "$DOCKER_GROUP" ] || return 0
    if docker_enabled; then
        usermod -aG "$DOCKER_GROUP" gadget || true
    else
        gpasswd -d gadget "$DOCKER_GROUP" >/dev/null 2>&1 || true
    fi
}

# Root-owned, museui-readable file in sys/. Nobody else can write to sys/,
# so plain redirection is safe here (and only here).
sys_write() {
    local tmp="$SYS/.$1.$$"
    printf '%s\n' "$2" > "$tmp"
    chgrp museui "$tmp"
    chmod 0640 "$tmp"
    mv -f "$tmp" "$SYS/$1"
}

# -- Layout + migration ---------------------------------------------------------
mkdir -p "$STATE"
chown gadget:gadget "$STATE"
chmod 700 "$STATE"
"${RC[@]}" setup
"${RC[@]}" migrate || echo "migration of old settings failed; continuing" >&2
apply_docker_group

# -- Process bookkeeping --------------------------------------------------------
ui_pid=""
daemon_pid=""
daemon_started_at=0
daemon_fails=0
next_daemon_start=0
pair_pid=""
token_used=""
token_sig="unset"
token_cached=""
warned_no_token=""
device_sig="unset"

start_ui() {
    # The UI never sees the SDK token; it only needs to know where it came from.
    MUSEGADGET_TOKEN_FROM_ENV="$([ -n "$ENV_TOKEN" ] && echo 1 || echo 0)" \
        "${AS_MUSEUI[@]}" python3 /opt/musegadget/status.py &
    ui_pid=$!
    echo "web UI on :8756 (pid $ui_pid)"
}

# Stop a process politely, then forcefully after $2 seconds.
stop_pid() {
    local pid="$1" grace="${2:-20}" i
    { [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; } || return 0
    kill -TERM "$pid" 2>/dev/null || true
    for ((i = 0; i < grace * 2; i++)); do
        kill -0 "$pid" 2>/dev/null || return 0
        sleep 0.5
    done
    kill -KILL "$pid" 2>/dev/null || true
}

stop_daemon() {
    # Wait for the old daemon to exit so two never run at once (they would
    # fight over the local socket and the Muse connection).
    stop_pid "$daemon_pid" 20
    daemon_pid=""
}

start_daemon() {
    MUSEGADGET_SDK_TOKEN="$1" "${AS_GADGET[@]}" "$MUSEGADGET_BIN" run &
    daemon_pid=$!
    daemon_started_at=$SECONDS
    echo "musegadget daemon started (pid $daemon_pid)"
}

pair_alive() { [ -n "$pair_pid" ] && kill -0 "$pair_pid" 2>/dev/null; }

start_pairing() {
    local token="$1" args=(pair --timeout "$PAIR_WINDOW_S")
    if pair_alive; then return 0; fi  # a window is already open
    if [ -e "$STATE/pairing.json" ]; then args+=(--force); fi
    : > "$SYS/pair.log"  # fresh log per window (it used to grow forever)
    chgrp museui "$SYS/pair.log"
    chmod 0640 "$SYS/pair.log"
    MUSEGADGET_SDK_TOKEN="$token" "${AS_GADGET[@]}" "$MUSEGADGET_BIN" "${args[@]}" \
        >>"$SYS/pair.log" 2>&1 &
    pair_pid=$!
    sys_write pair.pid "$pair_pid"
    sys_write pair_until "$(( $(date +%s) + PAIR_WINDOW_S ))"
    echo "pairing window opened (pid $pair_pid)"
}

shutdown() {
    stop_pid "$pair_pid" 5
    stop_daemon
    stop_pid "$ui_pid" 5
    exit 0
}
trap shutdown TERM INT

# Token precedence: environment (token.env pre-seed) beats the web UI.
# ui/ belongs to museui, so the file is read through rootctl (no symlinks),
# and only re-read when it changes.
get_token() {
    if [ -n "$ENV_TOKEN" ]; then
        printf '%s' "$ENV_TOKEN"
        return 0
    fi
    local sig
    sig="$(stat -c '%i %Y %s' "$TOKEN_FILE" 2>/dev/null || true)"
    if [ "$sig" != "$token_sig" ]; then
        token_sig="$sig"
        token_cached="$("${RC[@]}" read-token 2>/dev/null)" || token_cached=""
    fi
    [ -n "$token_cached" ] || return 1
    printf '%s' "$token_cached"
}

# Docker-access toggle requested from the web UI: update the flag, fix
# group membership and restart the daemon so the change applies at once.
handle_docker_request() {
    [ -e "$UI/docker_access.request" ] || return 0
    local want msg
    want="$("${RC[@]}" take-request docker_access)" || return 0
    case "$want" in 1|on|true|yes) want=1 ;; *) want=0 ;; esac
    sys_write docker_enabled "$want"
    apply_docker_group
    stop_daemon  # the main loop restarts it with the new groups
    next_daemon_start=0
    if [ "$want" = "1" ]; then
        msg="Docker access enabled — Muse can list, inspect and restart your other Umbrel apps."
    else
        msg="Docker access disabled — Muse can no longer reach the Docker socket."
    fi
    "${RC[@]}" result docker_access "$want" true "$msg"
}

handle_bt_requests() {
    if [ -e "$UI/bt_fix.request" ] || [ -e "$UI/bt_iphone.request" ]; then
        python3 /opt/musegadget/bt_fix.py || true
    fi
}

handle_pair_request() {
    [ -e "$UI/pair.request" ] || return 0
    "${RC[@]}" take-request pair >/dev/null || return 0
    local token
    if token="$(get_token)"; then
        start_pairing "$token"
    fi
}

# Publish identity/paired state for the UI when the SDK's files change.
sync_device_info() {
    local sig
    sig="$(stat -c '%i %Y %s' "$STATE/identity.json" "$STATE/pairing.json" 2>/dev/null || true)"
    if [ "$sig" != "$device_sig" ]; then
        device_sig="$sig"
        "${RC[@]}" sync-device || true
    fi
}

start_ui

while true; do
    handle_bt_requests
    handle_docker_request
    handle_pair_request
    sync_device_info

    if [ -z "$ui_pid" ] || ! kill -0 "$ui_pid" 2>/dev/null; then
        start_ui
    fi

    if token="$(get_token)"; then
        warned_no_token=""
        if [ "$token" != "$token_used" ]; then
            # Token is new or changed: (re)start the daemon with it.
            # (The token itself is never logged.)
            stop_daemon
            token_used="$token"
            daemon_fails=0
            next_daemon_start=0
        fi
        if [ -n "$daemon_pid" ] && ! kill -0 "$daemon_pid" 2>/dev/null; then
            # The daemon exited on its own. Back off if it keeps dying fast
            # (e.g. a rejected token) instead of restarting every few seconds.
            if (( SECONDS - daemon_started_at < 60 )); then
                daemon_fails=$((daemon_fails + 1))
            else
                daemon_fails=0
            fi
            delay=0
            if (( daemon_fails > 0 )); then
                delay=$(( 5 << (daemon_fails > 6 ? 6 : daemon_fails - 1) ))
                if (( delay > 300 )); then delay=300; fi
            fi
            next_daemon_start=$((SECONDS + delay))
            echo "musegadget daemon exited; restarting in ${delay}s" >&2
            daemon_pid=""
        fi
        if [ -z "$daemon_pid" ] && (( SECONDS >= next_daemon_start )); then
            start_daemon "$token"
        fi
    else
        # No token: stop any stale daemon; the web UI collects the token.
        stop_daemon
        token_used=""
        if [ -z "$warned_no_token" ]; then
            echo "No SDK token yet — open the app's web UI (port 8756) to enter it." >&2
            warned_no_token="1"
        fi
    fi
    # sleep in background so SIGTERM/SIGINT interrupts promptly via the trap
    sleep "$LOOP_S" &
    wait $! || true
done
