#!/bin/bash
# Root supervisor for the Muse Gadget Umbrel app. It runs:
#   - the web UI (status.py) as 'museui'
#   - the musegadget daemon as 'gadget', once an SDK token exists
#   - `musegadget pair` as 'gadget', when the UI asks
# and sets up the host's Bluetooth for pairing (bt_fix.py), like install.sh.
#
# Muse's commands run as 'gadget', so gadget must not control its own
# permissions. The UI writes requests to /data/control/ui; this loop reads
# them via rootctl.py (no symlinks) and writes only to root-owned paths.
set -euo pipefail

readonly STATE=/data/state
readonly UI=/data/control/ui
readonly SYS=/data/control/sys
readonly TOKEN_FILE="$UI/sdk_token"
readonly DOCKER_ENABLED_FILE="$SYS/docker_enabled"
readonly MUSEGADGET_BIN=/opt/musegadget/venv/bin/musegadget
readonly RC=(python3 /opt/musegadget/rootctl.py)
readonly PAIR_WINDOW_S=600
readonly LOOP_S=3

# setpriv execs in place, so $! is the real process. --init-groups re-reads
# /etc/group, which is how the Docker toggle takes effect.
readonly AS_GADGET=(env HOME=/home/gadget USER=gadget LOGNAME=gadget
    setpriv --reuid=gadget --regid=gadget --init-groups --no-new-privs --)
readonly AS_MUSEUI=(env HOME=/nonexistent USER=museui LOGNAME=museui
    setpriv --reuid=museui --regid=museui --init-groups --no-new-privs --)

log() { echo "$*" >&2; }

# token.env sets MUSE_GADGET_TOKEN; the SDK's own name works too.
# Only the daemon and pairing ever receive it.
ENV_TOKEN="$(printf '%s' "${MUSEGADGET_SDK_TOKEN:-${MUSE_GADGET_TOKEN:-}}" | tr -d ' \t\r\n')"
readonly ENV_TOKEN
unset MUSEGADGET_SDK_TOKEN MUSE_GADGET_TOKEN

# -- Docker access --------------------------------------------------------------

# The host's docker GID varies; read it from the socket.
DOCKER_GID="$(stat -c %g /var/run/docker.sock 2>/dev/null || echo "${DOCKER_GID:-997}")"
if [[ "$DOCKER_GID" == 0 || "$DOCKER_GID" == "$(id -g museui)" || "$DOCKER_GID" == "$(id -g gadget)" ]]; then
    DOCKER_GROUP=""  # never grant access via root's or our own groups
    log "Docker socket group is $DOCKER_GID; not granting Docker access through it."
elif getent group "$DOCKER_GID" >/dev/null; then
    DOCKER_GROUP="$(getent group "$DOCKER_GID" | cut -d: -f1)"
else
    groupadd -o -g "$DOCKER_GID" dockerhost
    DOCKER_GROUP=dockerhost
fi
readonly DOCKER_GROUP

docker_enabled() {
    [[ "$({ tr -d ' \t\r\n' <"$DOCKER_ENABLED_FILE"; } 2>/dev/null || echo 1)" != 0 ]]
}

apply_docker_group() {
    [[ -n "$DOCKER_GROUP" ]] || return 0
    if docker_enabled; then
        usermod -aG "$DOCKER_GROUP" gadget || true
    else
        gpasswd -d gadget "$DOCKER_GROUP" >/dev/null 2>&1 || true
    fi
}

# Write a root-owned, museui-readable file. Only root writes in sys/.
sys_write() {
    local tmp="$SYS/.$1.$$"
    printf '%s\n' "$2" >"$tmp"
    chgrp museui "$tmp"
    chmod 0640 "$tmp"
    mv -f "$tmp" "$SYS/$1"
}

# -- Processes ------------------------------------------------------------------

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

alive() { [[ -n "$1" ]] && kill -0 "$1" 2>/dev/null; }

# Stop a process politely, then forcefully after $2 seconds.
stop_pid() {
    local pid="$1" grace="${2:-20}" i
    alive "$pid" || return 0
    kill -TERM "$pid" 2>/dev/null || true
    for ((i = 0; i < grace * 2; i++)); do
        alive "$pid" || return 0
        sleep 0.5
    done
    kill -KILL "$pid" 2>/dev/null || true
}

start_ui() {
    # The UI never sees the token, only where it came from.
    MUSEGADGET_TOKEN_FROM_ENV="$([[ -n "$ENV_TOKEN" ]] && echo 1 || echo 0)" \
        "${AS_MUSEUI[@]}" python3 /opt/musegadget/status.py &
    ui_pid=$!
    log "web UI on :8756 (pid $ui_pid)"
}

start_daemon() {
    MUSEGADGET_SDK_TOKEN="$1" "${AS_GADGET[@]}" "$MUSEGADGET_BIN" run &
    daemon_pid=$!
    daemon_started_at=$SECONDS
    log "musegadget daemon started (pid $daemon_pid)"
}

# Waits for the old daemon to exit, so two never run at once.
stop_daemon() {
    stop_pid "$daemon_pid" 20
    daemon_pid=""
}

start_pairing() {
    local args=(pair --timeout "$PAIR_WINDOW_S")
    alive "$pair_pid" && return 0  # a window is already open
    [[ -e "$STATE/pairing.json" ]] && args+=(--force)
    : >"$SYS/pair.log"  # fresh log per window
    chgrp museui "$SYS/pair.log"
    chmod 0640 "$SYS/pair.log"
    MUSEGADGET_SDK_TOKEN="$1" "${AS_GADGET[@]}" "$MUSEGADGET_BIN" "${args[@]}" \
        >>"$SYS/pair.log" 2>&1 &
    pair_pid=$!
    sys_write pair.pid "$pair_pid"
    sys_write pair_until "$(($(date +%s) + PAIR_WINDOW_S))"
    log "pairing window opened (pid $pair_pid)"
}

shutdown() {
    stop_pid "$pair_pid" 5
    stop_daemon
    stop_pid "$ui_pid" 5
    exit 0
}

# The env token wins over the UI's. The UI's file is re-read only on change.
get_token() {
    if [[ -n "$ENV_TOKEN" ]]; then
        printf '%s' "$ENV_TOKEN"
        return 0
    fi
    local sig
    sig="$(stat -c '%i %Y %s' "$TOKEN_FILE" 2>/dev/null || true)"
    if [[ "$sig" != "$token_sig" ]]; then
        token_sig="$sig"
        token_cached="$("${RC[@]}" read-token 2>/dev/null)" || token_cached=""
    fi
    [[ -n "$token_cached" ]] && printf '%s' "$token_cached"
}

# -- Requests from the UI ------------------------------------------------------

handle_docker_request() {
    [[ -e "$UI/docker_access.request" ]] || return 0
    local want msg
    want="$("${RC[@]}" take-request docker_access)" || return 0
    [[ "$want" == 1 ]] || want=0
    sys_write docker_enabled "$want"
    apply_docker_group
    stop_daemon  # restarted below with the new groups
    next_daemon_start=0
    if [[ "$want" == 1 ]]; then
        msg="Docker access enabled — Muse can list, inspect and restart your other Umbrel apps."
    else
        msg="Docker access disabled — Muse can no longer reach the Docker socket."
    fi
    "${RC[@]}" result docker_access "$want" true "$msg"
}

handle_bluetooth_request() {
    [[ -e "$UI/bluetooth.request" ]] || return 0
    python3 /opt/musegadget/bt_fix.py request || true
}

handle_pair_request() {
    [[ -e "$UI/pair.request" ]] || return 0
    "${RC[@]}" take-request pair >/dev/null || return 0
    local token
    if token="$(get_token)"; then
        start_pairing "$token"
    fi
}

# Publish the device's identity/paired state when the SDK's files change.
sync_device_info() {
    local sig
    sig="$(stat -c '%i %Y %s' "$STATE/identity.json" "$STATE/pairing.json" 2>/dev/null || true)"
    if [[ "$sig" != "$device_sig" ]]; then
        device_sig="$sig"
        "${RC[@]}" sync-device || true
    fi
}

# Keep the daemon running with the current token, backing off on crash loops.
supervise_daemon() {
    local token delay
    if ! token="$(get_token)"; then
        stop_daemon
        token_used=""
        if [[ -z "$warned_no_token" ]]; then
            log "No SDK token yet — open the app's web UI (port 8756) to enter it."
            warned_no_token=1
        fi
        return 0
    fi
    warned_no_token=""
    if [[ "$token" != "$token_used" ]]; then  # new or changed (never logged)
        stop_daemon
        token_used="$token"
        daemon_fails=0
        next_daemon_start=0
    fi
    if [[ -n "$daemon_pid" ]] && ! alive "$daemon_pid"; then
        if ((SECONDS - daemon_started_at < 60)); then
            daemon_fails=$((daemon_fails + 1))
        else
            daemon_fails=0
        fi
        delay=0
        if ((daemon_fails > 0)); then  # 5s, 10s, 20s ... capped at 5 min
            delay=$((5 << (daemon_fails > 6 ? 6 : daemon_fails - 1)))
            if ((delay > 300)); then delay=300; fi
        fi
        next_daemon_start=$((SECONDS + delay))
        log "musegadget daemon exited; restarting in ${delay}s"
        daemon_pid=""
    fi
    if [[ -z "$daemon_pid" ]] && ((SECONDS >= next_daemon_start)); then
        start_daemon "$token"
    fi
}

# -- Main -----------------------------------------------------------------------

mkdir -p "$STATE"
chown gadget:gadget "$STATE"
chmod 700 "$STATE"
"${RC[@]}" setup
"${RC[@]}" migrate || log "migration of old settings failed; continuing"
apply_docker_group
# Set up the host's Bluetooth for pairing, like upstream's installer does.
python3 /opt/musegadget/bt_fix.py auto || log "Bluetooth setup failed; see the web UI"
trap shutdown TERM INT
start_ui

while true; do
    handle_bluetooth_request
    handle_docker_request
    handle_pair_request
    sync_device_info
    alive "$ui_pid" || start_ui
    supervise_daemon
    sleep "$LOOP_S" &  # in the background, so the trap fires promptly
    wait $! || true
done
