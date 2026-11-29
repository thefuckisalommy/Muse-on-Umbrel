"""State the web UI reads, and requests it sends to the root supervisor.

The UI (user ``museui``) never acts with privilege itself: it writes a
request into /data/control/ui and the supervisor writes the outcome into
/data/control/sys, which the UI can read but not change.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import socket
import struct
import time
from pathlib import Path
from typing import Any

CONTROL_DIR = Path(os.environ.get("MUSEGADGET_CONTROL_DIR", "/data/control"))
UI_DIR = CONTROL_DIR / "ui"  # ours: token + requests
SYS_DIR = CONTROL_DIR / "sys"  # root's: results + state

TOKEN_FILE = UI_DIR / "sdk_token"
DEVICE_FILE = SYS_DIR / "device.json"
PAIR_REQUEST = UI_DIR / "pair.request"
PAIR_UNTIL_FILE = SYS_DIR / "pair_until"
PAIR_PID_FILE = SYS_DIR / "pair.pid"
PAIR_LOG_FILE = SYS_DIR / "pair.log"
DOCKER_ENABLED_FILE = SYS_DIR / "docker_enabled"
BT_BACKUP = SYS_DIR / "main.conf.bak"
HOST_BT_CONF = Path("/host-bluetooth/main.conf")
IPHONE_DROPIN = Path("/host-systemd/bluetooth.service.d/zz-musegadget.conf")

# The SDK's own token format (musegadget.config): mgst_ + 43 base64url chars.
TOKEN_RE = re.compile(r"mgst_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
SECTION_RE = re.compile(r"\[\s*(.+?)\s*\]")
MTU_RE = re.compile(r"(?i)ExchangeMTU\s*=\s*(\d+)")


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


# -- Requests -----------------------------------------------------------------


def write_request(path: Path, value: str) -> None:
    """Write atomically, so the supervisor never reads half a request."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(value + "\n")
    tmp.chmod(0o600)
    tmp.replace(path)


def request(name: str, value: str) -> None:
    """Send one request unless one is already pending; clear the old result."""
    path = UI_DIR / f"{name}.request"
    if exists(path):
        return
    with contextlib.suppress(OSError):
        write_request(path, value)
        (SYS_DIR / f"{name}.result").unlink(missing_ok=True)


def request_state(name: str) -> dict[str, Any]:
    return {
        "pending": exists(UI_DIR / f"{name}.request"),
        "result": read_json(SYS_DIR / f"{name}.result"),
    }


# -- Token and daemon -----------------------------------------------------------


def token_source() -> str | None:
    """'env' (token.env pre-seed), 'file' (entered in the UI), or None."""
    if os.environ.get("MUSEGADGET_TOKEN_FROM_ENV") == "1":
        return "env"
    try:
        return "file" if TOKEN_FILE.stat().st_size > 0 else None
    except OSError:
        return None


def save_token(token: str) -> None:
    write_request(TOKEN_FILE, token)


def remove_token() -> None:
    TOKEN_FILE.unlink(missing_ok=True)


def cmdline(pid: int | str) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except OSError:
        return ""


def daemon_running() -> bool:
    return any(
        "musegadget" in cmd and " run" in cmd
        for cmd in map(cmdline, filter(str.isdigit, os.listdir("/proc")))
    )


# -- Device and pairing ---------------------------------------------------------


def device_info() -> dict[str, Any]:
    """{"mac", "paired"} as published by the supervisor."""
    return read_json(DEVICE_FILE) or {}


def identity() -> dict[str, str] | None:
    """BLE name and node ID, derived from the MAC the way the SDK does."""
    mac = str(device_info().get("mac", ""))
    if not MAC_RE.fullmatch(mac):
        return None
    suffix = mac.replace(":", "")[-6:]
    return {"ble_name": f"MuseGadget{suffix.upper()}", "node_id": f"homelink-{suffix}"}


def pair_window_remaining() -> int:
    try:
        until = int(PAIR_UNTIL_FILE.read_text().strip())
    except (OSError, ValueError):
        return 0
    return max(0, until - int(time.time()))


def pair_process_running() -> bool:
    try:
        pid = int(PAIR_PID_FILE.read_text().strip())
    except (OSError, ValueError):
        return False
    cmd = cmdline(pid)
    return "musegadget" in cmd and "pair" in cmd


def pair_log_tail(lines: int = 25) -> list[str]:
    try:
        return PAIR_LOG_FILE.read_text(errors="replace").splitlines()[-lines:]
    except OSError:
        return []


def pair_request_pending() -> bool:
    return exists(PAIR_REQUEST)


def request_pairing() -> None:
    if pair_window_remaining() > 0 and pair_process_running():
        return  # a window is already open
    with contextlib.suppress(OSError):
        write_request(PAIR_REQUEST, "open")


# -- Docker access --------------------------------------------------------------


def docker_access_state() -> dict[str, Any]:
    try:
        enabled = DOCKER_ENABLED_FILE.read_text().strip() != "0"
    except OSError:
        enabled = True  # default on
    return {"enabled": enabled, **request_state("docker_access")}


def request_docker_toggle() -> None:
    state = docker_access_state()
    if not state["pending"]:
        request("docker_access", "0" if state["enabled"] else "1")


# -- Bluetooth --------------------------------------------------------------------

_bt_cache: dict[str, Any] = {"at": 0.0, "value": None}


def bt_hardware() -> dict[str, Any]:
    """{"adapters": [...] | None, "bluez": bool | None}; None means unknown.

    /sys/class/bluetooth isn't namespaced, so it lists the host's adapters.
    BlueZ is running when something owns org.bluez on the system bus.
    """
    now = time.monotonic()
    if _bt_cache["value"] is not None and now - _bt_cache["at"] < 10:
        return _bt_cache["value"]
    sys_bt = Path("/sys/class/bluetooth")
    adapters: list[str] | None
    try:
        adapters = sorted(p.name for p in sys_bt.iterdir() if re.fullmatch(r"hci\d+", p.name))
    except FileNotFoundError:  # created only once a controller is present
        adapters = [] if sys_bt.parent.is_dir() else None
    except OSError:
        adapters = None
    try:
        import dbus

        bluez = bool(dbus.SystemBus().name_has_owner("org.bluez"))
    except Exception:  # noqa: BLE001 - no bus or bindings: unknown
        bluez = None
    value = {"adapters": adapters, "bluez": bluez}
    _bt_cache.update(at=now, value=value)
    return value


def mtu_status() -> bool | None:
    """True if ExchangeMTU <= 256 in [GATT], False if not, None if unknown."""
    try:
        text = HOST_BT_CONF.read_text()
    except FileNotFoundError:  # BlueZ without main.conf: the fix creates it
        return False if HOST_BT_CONF.parent.is_dir() else None
    except OSError:
        return None
    in_gatt = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if section := SECTION_RE.match(line):
            in_gatt = section.group(1).upper() == "GATT"
        elif in_gatt and (m := MTU_RE.match(line)):
            return int(m.group(1)) <= 256
    return False


def gatt_preview() -> str:
    """The [GATT] section of the host's main.conf, for the confirm page."""
    try:
        text = HOST_BT_CONF.read_text()
    except OSError:
        text = ""
    lines: list[str] = []
    for raw in text.splitlines():
        if section := SECTION_RE.match(raw.strip()):
            if lines:
                break
            if section.group(1).upper() == "GATT":
                lines.append(raw)
        elif lines:
            lines.append(raw)
    return "\n".join(lines).strip() if lines else "(no [GATT] section yet)"


def bt_fix_state() -> dict[str, Any]:
    return {"has_backup": exists(BT_BACKUP), **request_state("bt_fix")}


def bt_iphone_state() -> dict[str, Any]:
    return {"applied": exists(IPHONE_DROPIN), **request_state("bt_iphone")}


def request_bt_fix(name: str, action: str) -> None:
    if name in {"bt_fix", "bt_iphone"} and action in {"apply", "restore"}:
        request(name, action)


# -- Who is calling -----------------------------------------------------------------


def local_peer_uid(client_ip: str, client_port: int) -> int | None:
    """The uid of the client process if it runs in this container, else None.

    A local client's own socket appears in this namespace's /proc/net/tcp*;
    a remote client's (e.g. Umbrel's app proxy) doesn't.
    """
    try:
        want = ipaddress.ip_address(client_ip)
    except ValueError:
        return None
    want = getattr(want, "ipv4_mapped", None) or want
    for table, width, family in (
        ("/proc/net/tcp", 8, socket.AF_INET),
        ("/proc/net/tcp6", 32, socket.AF_INET6),
    ):
        try:
            rows = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) < 8:
                continue
            addr_hex, _, port_hex = fields[1].partition(":")
            if len(addr_hex) != width or int(port_hex, 16) != client_port:
                continue
            # Each 32-bit word is printed in host byte order.
            raw = b"".join(
                struct.pack("=I", int(addr_hex[i : i + 8], 16)) for i in range(0, width, 8)
            )
            ip = ipaddress.ip_address(socket.inet_ntop(family, raw))
            if (getattr(ip, "ipv4_mapped", None) or ip) == want:
                return int(fields[7])
    return None
