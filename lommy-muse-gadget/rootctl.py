#!/usr/bin/env python3
"""Root-side helpers for the entrypoint supervisor.

Everything here runs as root inside the container, so it must never trust
a path that a less privileged user can write to. Three accounts matter:

- ``gadget``: runs the musegadget daemon and therefore every shell command
  Muse sends from chat. It owns /data/state (the SDK's state dir).
- ``museui``: runs the web UI (status.py). It owns /data/control/ui.
- ``root``: this file, bt_fix.py and entrypoint.sh.

Layout of /data/control (its own volume, so gadget cannot rename it):

    /data/control                root:root      0755
    /data/control/ui             museui:museui  0700  token + UI requests
    /data/control/sys            root:museui    0750  results, flags, logs
    /data/control/integrations   museui:gadget  2750  registry (0640)
    /data/control/integrations/keys
                                 museui:gadget  2750  keys: 0640 on, 0600 off

Files in /data/state and /data/control/ui are read with O_NOFOLLOW, as
regular files only, with a size cap, and are never chowned or written by
root. Root writes only into /data/control/sys, which nobody else can write.

Usage (from entrypoint.sh):
    rootctl.py setup              create/repair the layout
    rootctl.py migrate            move pre-0.1.0-17 control files out of /data/state
    rootctl.py take-request NAME  print and delete ui/NAME.request
    rootctl.py sync-device        refresh sys/device.json (BLE MAC, paired)
"""

import grp
import json
import os
import pwd
import re
import stat
import sys
import time
from pathlib import Path

STATE = Path(os.environ.get("MUSEGADGET_STATE_DIR", "/data/state"))
CONTROL = Path(os.environ.get("MUSEGADGET_CONTROL_DIR", "/data/control"))
UI_DIR = CONTROL / "ui"
SYS_DIR = CONTROL / "sys"
INTEG_DIR = CONTROL / "integrations"
KEYS_DIR = INTEG_DIR / "keys"

GADGET = "gadget"
MUSEUI = "museui"
MAX_READ = 64 * 1024
REQUEST_RE = re.compile(r"[a-z0-9]{1,16}")
APP_ID_RE = re.compile(r"[a-z0-9][a-z0-9:-]{0,80}")
SDK_TOKEN_RE = re.compile(r"mgst_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


def _uid(name):
    return pwd.getpwnam(name).pw_uid


def _gid(name):
    return grp.getgrnam(name).gr_gid


# -- Safe reads of files other users control --------------------------------

def read_untrusted(path, limit=MAX_READ, dir_fd=None):
    """Read a regular file without following a symlink in its last
    component, without blocking on FIFOs/devices, and capped at ``limit``
    bytes. Returns bytes, or None if it is missing or not a regular file."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, total = [], 0
        while total <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > limit:
            return None
        return b"".join(chunks)
    finally:
        os.close(fd)


def _unlink_quiet(path, dir_fd=None):
    try:
        os.unlink(path, dir_fd=dir_fd)
    except OSError:
        pass


# -- Writes into directories only root (and their owner) can write -----------

def write_file(path, data, uid=0, gid=None, mode=0o640):
    """Atomically write ``data`` to ``path``. Only call this for paths in a
    directory no unprivileged user can write to (sys/), or in a directory
    whose owner is the intended owner of the file (we never follow links:
    the temp file is created with O_EXCL and renamed over the target)."""
    path = Path(path)
    if gid is None:
        gid = _gid(MUSEUI)
    if isinstance(data, str):
        data = data.encode()
    tmp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    _unlink_quiet(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                 | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, data)
        os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def write_sys(name, data, mode=0o640):
    """Write a root-owned, museui-readable file into sys/."""
    write_file(SYS_DIR / name, data, uid=0, gid=_gid(MUSEUI), mode=mode)


def write_result(name, action, ok, message):
    write_sys(name + ".result", json.dumps({
        "action": action,
        "ok": bool(ok),
        "message": message,
        "at": int(time.time()),
    }) + "\n")


def take_request(name):
    """Return the (lower-cased, validated) content of ui/NAME.request and
    delete it, or None if there is no valid request."""
    path = UI_DIR / (name + ".request")
    raw = read_untrusted(path, limit=64)
    _unlink_quiet(path)
    if raw is None:
        return None
    value = raw.decode("ascii", "replace").strip().lower()
    return value if REQUEST_RE.fullmatch(value) else None


# -- Layout -------------------------------------------------------------------

def _ensure_dir(path, uid, gid, mode):
    """Create ``path`` (parent must be root-owned) and force owner/mode.
    Anything that is not a real directory is moved out of the way."""
    try:
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            os.rename(path, "%s.invalid.%d" % (path, int(time.time())))
            raise FileNotFoundError
    except FileNotFoundError:
        os.mkdir(path, 0o700)
    os.chown(path, uid, gid, follow_symlinks=False)
    os.chmod(path, mode)


def setup():
    root, ui_uid, ui_gid, g_gid = 0, _uid(MUSEUI), _gid(MUSEUI), _gid(GADGET)
    CONTROL.mkdir(parents=True, exist_ok=True)
    os.chown(CONTROL, root, root)
    os.chmod(CONTROL, 0o755)
    _ensure_dir(UI_DIR, ui_uid, ui_gid, 0o700)
    _ensure_dir(SYS_DIR, root, ui_gid, 0o750)
    # setgid so files museui creates here are group gadget (readable by
    # Muse when the UI grants 0640, unreadable at 0600).
    _ensure_dir(INTEG_DIR, ui_uid, g_gid, 0o2750)
    _ensure_dir(KEYS_DIR, ui_uid, g_gid, 0o2750)
    return 0


# -- One-time migration from the old layout ------------------------------------

def _migrate_file(src_name, dest, uid, gid, mode, validate=None):
    """Copy STATE/src_name (untrusted) to ``dest`` if dest doesn't exist yet,
    then delete the source."""
    src = STATE / src_name
    try:
        os.lstat(src)
    except OSError:
        return
    data = read_untrusted(src)
    if data is not None and not dest.exists():
        if validate is None or validate(data):
            write_file(dest, data, uid=uid, gid=gid, mode=mode)
            print("migrated %s -> %s" % (src, dest))
    _unlink_quiet(src)


def _migrate_keys():
    try:
        dfd = os.open(STATE / "keys", os.O_RDONLY | os.O_DIRECTORY
                      | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return
    ui_uid, g_gid = _uid(MUSEUI), _gid(GADGET)
    try:
        for name in os.listdir(dfd):
            if APP_ID_RE.fullmatch(name):
                data = read_untrusted(name, dir_fd=dfd)
                dest = KEYS_DIR / name
                if data is not None and not dest.exists():
                    # 0600 until the UI reconciles modes with the registry
                    write_file(dest, data, uid=ui_uid, gid=g_gid, mode=0o600)
                    print("migrated key for %s" % name)
            _unlink_quiet(name, dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        os.rmdir(STATE / "keys")
    except OSError:
        pass


def _compat_link(name, target):
    """Leave a symlink in /data/state pointing at the new location, so Muse
    habits like `cat /data/state/keys/immich` keep working. Created with
    os.symlink (never follows anything) and handed to gadget with lchown."""
    link = STATE / name
    try:
        os.lstat(link)
        return  # something is already there; leave it alone
    except FileNotFoundError:
        pass
    try:
        os.symlink(target, link)
        os.lchown(link, _uid(GADGET), _gid(GADGET))
    except OSError:
        pass


def migrate():
    ui_uid, ui_gid, g_gid = _uid(MUSEUI), _gid(MUSEUI), _gid(GADGET)
    _migrate_file("sdk_token", UI_DIR / "sdk_token", ui_uid, ui_gid, 0o600,
                  validate=lambda d: SDK_TOKEN_RE.fullmatch(d.decode("ascii", "replace").strip()))
    _migrate_file("docker_enabled", SYS_DIR / "docker_enabled", 0, ui_gid, 0o640,
                  validate=lambda d: d.strip() in (b"0", b"1"))
    _migrate_file("integrations.json", INTEG_DIR / "integrations.json", ui_uid, g_gid, 0o640)
    _migrate_file("main.conf.bak", SYS_DIR / "main.conf.bak", 0, ui_gid, 0o640)
    _migrate_file("main.conf.bak.meta", SYS_DIR / "main.conf.bak.meta", 0, ui_gid, 0o640)
    _migrate_keys()
    # Stale requests/results/pair bookkeeping from the old layout: drop them.
    for name in ("bt_fix.request", "bt_fix.result", "bt_iphone.request",
                 "bt_iphone.result", "docker_access.request",
                 "docker_access.result", "pair_until", "pair.pid", "pair.log"):
        _unlink_quiet(STATE / name)
    _compat_link("keys", str(KEYS_DIR))
    _compat_link("integrations.json", str(INTEG_DIR / "integrations.json"))
    return 0


# -- Device info snapshot for the UI ------------------------------------------------

def sync_device():
    """The SDK keeps identity.json/pairing.json at mode 600 in gadget's
    state dir, which the UI cannot read. Publish just what the UI shows."""
    mac = ""
    raw = read_untrusted(STATE / "identity.json")
    if raw:
        try:
            mac = str(json.loads(raw).get("mac", ""))
        except Exception:
            mac = ""
    if not MAC_RE.fullmatch(mac):
        mac = ""
    try:
        paired = stat.S_ISREG(os.lstat(STATE / "pairing.json").st_mode)
    except OSError:
        paired = False
    write_sys("device.json", json.dumps({"mac": mac, "paired": paired}) + "\n")
    return 0


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    cmd = argv[1]
    if cmd == "setup":
        return setup()
    if cmd == "migrate":
        return migrate()
    if cmd == "sync-device":
        return sync_device()
    if cmd == "read-token":
        raw = read_untrusted(UI_DIR / "sdk_token", limit=256)
        token = raw.decode("ascii", "replace").strip() if raw else ""
        if not token:
            return 1
        sys.stdout.write(token)
        return 0
    if cmd == "take-request" and len(argv) == 3 and REQUEST_RE.fullmatch(argv[2].replace("_", "")):
        value = take_request(argv[2])
        if value is None:
            return 1
        print(value)
        return 0
    if cmd == "result" and len(argv) == 6:
        write_result(argv[2], argv[3], argv[4] == "true", argv[5])
        return 0
    print("unknown command", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
