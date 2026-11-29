#!/usr/bin/env python3
"""Root-side helpers for the entrypoint supervisor.

Three accounts share the container:

- ``gadget`` runs the daemon, so every command Muse sends runs as it.
  It owns /data/state.
- ``museui`` runs the web UI. It owns /data/control/ui.
- ``root`` runs this file, bt_fix.py and entrypoint.sh.

/data/control layout (a separate volume, so gadget can't rename it):

    /data/control                    root:root      0755
    /data/control/ui                 museui:museui  0700  token, requests
    /data/control/sys                root:museui    0750  results, flags, logs
    /data/control/integrations       museui:gadget  2750  registry (0640)
    /data/control/integrations/keys  museui:gadget  2750  keys: 0640 on, 0600 off

Root never writes into a directory another user controls, and reads
from them only via ``read_untrusted`` (no symlinks, regular files only).

Usage: rootctl.py setup | migrate | sync-device | read-token
       rootctl.py take-request NAME
       rootctl.py result NAME ACTION true|false MESSAGE
"""

from __future__ import annotations

import contextlib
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
ROOT_UID = ROOT_GID = 0  # tests run unprivileged and substitute their own
MAX_READ = 64 * 1024

REQUEST_RE = re.compile(r"[a-z0-9]{1,16}")
REQUEST_NAME_RE = re.compile(r"[a-z0-9_]{1,32}")
APP_ID_RE = re.compile(r"[a-z0-9][a-z0-9:-]{0,80}")
SDK_TOKEN_RE = re.compile(r"mgst_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


def uid_of(name: str) -> int:
    return pwd.getpwnam(name).pw_uid


def gid_of(name: str) -> int:
    return grp.getgrnam(name).gr_gid


def unlink_quiet(path: str | Path, dir_fd: int | None = None) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path, dir_fd=dir_fd)


# -- Reading files other users control ----------------------------------------


def read_untrusted(
    path: str | Path, limit: int = MAX_READ, dir_fd: int | None = None
) -> bytes | None:
    """Read a regular file without following a final symlink or blocking.

    Returns None if the file is missing, not regular, or over ``limit``.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = b""
        while len(data) <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data += chunk
        return None if len(data) > limit else data
    finally:
        os.close(fd)


# -- Writing --------------------------------------------------------------------


def write_file(
    path: Path, data: str | bytes, uid: int | None = None, gid: int | None = None, mode: int = 0o640
) -> None:
    """Atomically write ``data`` with the given owner and mode.

    Only for directories no less-trusted user can write to.
    """
    uid = ROOT_UID if uid is None else uid
    gid = gid_of(MUSEUI) if gid is None else gid
    if isinstance(data, str):
        data = data.encode()
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    unlink_quiet(tmp)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(tmp, flags, 0o600)
    try:
        os.write(fd, data)
        os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp.replace(path)


def write_sys(name: str, data: str | bytes, mode: int = 0o640) -> None:
    """Write a root-owned, museui-readable file into sys/."""
    write_file(SYS_DIR / name, data, uid=ROOT_UID, gid=gid_of(MUSEUI), mode=mode)


def write_result_record(name: str, record: dict) -> None:
    write_sys(f"{name}.result", json.dumps({**record, "at": int(time.time())}) + "\n")


def write_result(name: str, action: str, ok: bool, message: str) -> None:
    write_result_record(name, {"action": action, "ok": ok, "message": message})


def take_request(name: str) -> str | None:
    """Consume ui/NAME.request; return its validated value, if any."""
    path = UI_DIR / f"{name}.request"
    raw = read_untrusted(path, limit=64)
    unlink_quiet(path)
    if raw is None:
        return None
    value = raw.decode("ascii", "replace").strip().lower()
    return value if REQUEST_RE.fullmatch(value) else None


# -- Layout ---------------------------------------------------------------------


def ensure_dir(path: Path, uid: int, gid: int, mode: int) -> None:
    """Create ``path`` with this owner/mode; move aside anything that isn't a dir."""
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            path.rename(f"{path}.invalid.{int(time.time())}")
            path.mkdir(mode=0o700)
    except FileNotFoundError:
        path.mkdir(mode=0o700)
    os.chown(path, uid, gid, follow_symlinks=False)
    path.chmod(mode)


def setup() -> int:
    ui_uid, ui_gid, gadget_gid = uid_of(MUSEUI), gid_of(MUSEUI), gid_of(GADGET)
    CONTROL.mkdir(parents=True, exist_ok=True)
    os.chown(CONTROL, ROOT_UID, ROOT_GID)
    CONTROL.chmod(0o755)
    ensure_dir(UI_DIR, ui_uid, ui_gid, 0o700)
    ensure_dir(SYS_DIR, ROOT_UID, ui_gid, 0o750)
    # setgid: files the UI creates here get group gadget.
    ensure_dir(INTEG_DIR, ui_uid, gadget_gid, 0o2750)
    ensure_dir(KEYS_DIR, ui_uid, gadget_gid, 0o2750)
    return 0


# -- Migration from the pre-0.1.0-17 layout -------------------------------------


def migrate_file(
    name: str, dest: Path, owner: tuple[int, int], mode: int, valid=lambda _data: True
) -> None:
    """Copy STATE/name to ``dest`` (if dest is new and data is valid), then delete it."""
    src = STATE / name
    if not src.is_symlink() and not src.exists():
        return
    data = read_untrusted(src)
    if data is not None and not dest.exists() and valid(data):
        write_file(dest, data, uid=owner[0], gid=owner[1], mode=mode)
        print(f"migrated {src} -> {dest}")
    unlink_quiet(src)


def migrate_keys() -> None:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        dfd = os.open(STATE / "keys", flags)
    except OSError:
        return
    ui_uid, gadget_gid = uid_of(MUSEUI), gid_of(GADGET)
    try:
        for name in os.listdir(dfd):
            dest = KEYS_DIR / name
            if APP_ID_RE.fullmatch(name) and not dest.exists():
                data = read_untrusted(name, dir_fd=dfd)
                if data is not None:
                    # 0600 until the UI matches modes to the registry.
                    write_file(dest, data, uid=ui_uid, gid=gadget_gid, mode=0o600)
                    print(f"migrated key for {name}")
            unlink_quiet(name, dir_fd=dfd)
    finally:
        os.close(dfd)
    with contextlib.suppress(OSError):
        (STATE / "keys").rmdir()


def compat_link(name: str, target: Path) -> None:
    """Point the old /data/state path at the new location (never overwrites)."""
    link = STATE / name
    if link.is_symlink() or link.exists():
        return
    with contextlib.suppress(OSError):
        link.symlink_to(target)
        os.lchown(link, uid_of(GADGET), gid_of(GADGET))


def migrate() -> int:
    ui = (uid_of(MUSEUI), gid_of(MUSEUI))
    sys_file = (ROOT_UID, gid_of(MUSEUI))
    registry = (uid_of(MUSEUI), gid_of(GADGET))

    def valid_token(data: bytes) -> bool:
        return bool(SDK_TOKEN_RE.fullmatch(data.decode("ascii", "replace").strip()))

    migrate_file("sdk_token", UI_DIR / "sdk_token", ui, 0o600, valid_token)
    migrate_file(
        "docker_enabled",
        SYS_DIR / "docker_enabled",
        sys_file,
        0o640,
        lambda data: data.strip() in {b"0", b"1"},
    )
    migrate_file("integrations.json", INTEG_DIR / "integrations.json", registry, 0o640)
    migrate_file("main.conf.bak", SYS_DIR / "main.conf.bak", sys_file, 0o640)
    migrate_file("main.conf.bak.meta", SYS_DIR / "main.conf.bak.meta", sys_file, 0o640)
    migrate_keys()
    stale = (
        "bt_fix.request",
        "bt_fix.result",
        "bt_iphone.request",
        "bt_iphone.result",
        "docker_access.request",
        "docker_access.result",
        "pair_until",
        "pair.pid",
        "pair.log",
    )
    for name in stale:
        unlink_quiet(STATE / name)
    compat_link("keys", KEYS_DIR)
    compat_link("integrations.json", INTEG_DIR / "integrations.json")
    return 0


# -- Device info for the UI -----------------------------------------------------


def sync_device() -> int:
    """Publish the BLE MAC and paired flag (the SDK's files are gadget-only)."""
    mac = ""
    raw = read_untrusted(STATE / "identity.json")
    if raw:
        try:
            mac = str(json.loads(raw).get("mac", ""))
        except (ValueError, AttributeError):
            mac = ""
    if not MAC_RE.fullmatch(mac):
        mac = ""
    pairing = STATE / "pairing.json"
    paired = not pairing.is_symlink() and pairing.is_file()
    write_sys("device.json", json.dumps({"mac": mac, "paired": paired}) + "\n")
    return 0


def read_token() -> int:
    raw = read_untrusted(UI_DIR / "sdk_token", limit=256)
    token = raw.decode("ascii", "replace").strip() if raw else ""
    if not token:
        return 1
    sys.stdout.write(token)
    return 0


def main(argv: list[str]) -> int:
    match argv[1:]:
        case ["setup"]:
            return setup()
        case ["migrate"]:
            return migrate()
        case ["sync-device"]:
            return sync_device()
        case ["read-token"]:
            return read_token()
        case ["take-request", name] if REQUEST_NAME_RE.fullmatch(name):
            value = take_request(name)
            if value is None:
                return 1
            print(value)
            return 0
        case ["result", name, action, ok, message]:
            write_result(name, action, ok == "true", message)
            return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
