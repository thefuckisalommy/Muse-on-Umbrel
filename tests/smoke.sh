#!/bin/bash
# Smoke-test a built image: start it, then check the things unit tests can't.
# Usage: tests/smoke.sh IMAGE
set -euo pipefail

readonly IMAGE="${1:?usage: smoke.sh IMAGE}"
readonly NAME=muse-smoke
readonly PORT=18756
readonly URL="http://127.0.0.1:$PORT"
readonly TOKEN="mgst_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"  # valid format, fake

fail() { echo "FAIL: $*" >&2; docker logs "$NAME" >&2 || true; exit 1; }
pass() { echo "ok - $*"; }
in_container() { docker exec "$NAME" "$@"; }
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# Users of the processes whose command line contains $1 (one per line).
process_users() {
    in_container python3 -c '
import pwd, sys
from pathlib import Path
for p in Path("/proc").glob("[0-9]*"):
    try:
        cmd = (p / "cmdline").read_bytes().replace(b"\0", b" ").decode()
        if sys.argv[1] in cmd and "python3 -c" not in cmd:
            print(pwd.getpwuid(p.stat().st_uid).pw_name)
    except (OSError, KeyError):
        pass' "$1"
}

cleanup
docker run -d --name "$NAME" -p "$PORT:8756" "$IMAGE" >/dev/null

# 1. The web UI comes up and asks for a token.
for _ in $(seq 60); do
    curl -fs "$URL/" -o /tmp/smoke-home.html 2>/dev/null && break
    sleep 1
done
grep -q "First, add your SDK token" /tmp/smoke-home.html || fail "web UI didn't serve the setup page"
pass "web UI serves the setup page"

# 2. Accounts and the processes that use them.
[[ "$(in_container id -u museui)" == 8756 ]] || fail "museui should have uid 8756"
[[ "$(in_container id -u gadget)" != 0 ]] || fail "gadget must not be root"
[[ "$(process_users status.py | sort -u)" == museui ]] || fail "web UI must run as museui"
pass "web UI runs as museui"

# 3. Directory layout and permissions.
expect_stat() {
    local got
    got="$(in_container stat -c '%a %U %G' "$1")"
    [[ "$got" == "$2" ]] || fail "$1 is '$got', expected '$2'"
}
expect_stat /data/state "700 gadget gadget"
expect_stat /data/control "755 root root"
expect_stat /data/control/ui "700 museui museui"
expect_stat /data/control/sys "750 root museui"
expect_stat /data/control/integrations "2750 museui gadget"
pass "control layout and permissions"

# 4. Bluetooth setup ran at startup (it reports failure here: CI has no host D-Bus).
in_container test -s /data/control/sys/bluetooth.result || fail "Bluetooth setup didn't run"
pass "Bluetooth setup ran at startup"

# 5. Muse's account can't drive the UI from inside the container.
code="$(docker exec -u gadget "$NAME" python3 -c '
import urllib.error, urllib.request
try:
    urllib.request.urlopen("http://127.0.0.1:8756/", timeout=5)
    print(200)
except urllib.error.HTTPError as e:
    print(e.code)')"
[[ "$code" == 403 ]] || fail "gadget got HTTP $code from the UI, expected 403"
pass "requests from inside the container are refused"

# 6. Cross-site POSTs are refused; same-origin ones save the token.
code="$(curl -s -o /dev/null -w '%{http_code}' -H 'Sec-Fetch-Site: cross-site' \
    --data-urlencode "token=$TOKEN" "$URL/setup")"
[[ "$code" == 403 ]] || fail "cross-site POST got $code, expected 403"
code="$(curl -s -o /dev/null -w '%{http_code}' -H 'Sec-Fetch-Site: same-origin' \
    --data-urlencode "token=$TOKEN" "$URL/setup")"
[[ "$code" == 303 ]] || fail "saving the token got $code, expected 303"
pass "token form: cross-site refused, same-origin saved"

# 7. The daemon starts as gadget once there's a token (it may then exit: the token is fake).
for _ in $(seq 20); do
    docker logs "$NAME" 2>&1 | grep -q "musegadget daemon started" && break
    sleep 1
done
docker logs "$NAME" 2>&1 | grep -q "musegadget daemon started" || fail "daemon never started"
if process_users "musegadget run" | grep -qx root; then fail "daemon runs as root"; fi
pass "daemon starts unprivileged"

# 8. A graceful stop.
docker stop -t 30 "$NAME" >/dev/null
[[ "$(docker inspect -f '{{.State.ExitCode}}' "$NAME")" == 0 ]] || fail "unclean exit"
pass "stops cleanly"
