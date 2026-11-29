#!/usr/bin/env python3
"""Set up the host's Bluetooth for pairing, as root, like upstream's install.sh.

Pairing with the Muse app needs three things on the host:

- bluetooth.service enabled and running;
- ``ExchangeMTU = 256`` under [GATT] in /etc/bluetooth/main.conf (the
  Android app fails above it); the original is backed up once;
- bluetoothd run with ``--noplugin=battery``, via a systemd drop-in (the
  plugin makes iPhones drop the pairing).

Usage:
    bt_fix.py auto     at startup: fix, unless the user chose Undo
    bt_fix.py request  handle ui/bluetooth.request ("fix" or "undo")

The outcome goes to /data/control/sys/bluetooth.result.
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any

import rootctl

HOST_CONF = Path("/host-bluetooth/main.conf")
BACKUP = rootctl.SYS_DIR / "main.conf.bak"
BACKUP_META = rootctl.SYS_DIR / "main.conf.bak.meta"
AUTO_OFF = rootctl.SYS_DIR / "bluetooth_auto_off"  # set by Undo

IPHONE_DROPIN = Path("/host-systemd/bluetooth.service.d/zz-musegadget.conf")
IPHONE_MARKER = "# Written by the Muse Gadget app (iPhone pairing fix)."
UNIT = "bluetooth.service"
SYSTEMD = "org.freedesktop.systemd1"

SECTION_RE = re.compile(r"\[\s*(.+?)\s*\]")
MTU_KEY_RE = re.compile(r"(?i)ExchangeMTU\s*=")
MTU_OK_RE = re.compile(r"(?i)ExchangeMTU\s*=\s*256\s*$")
MTU_LINE = "ExchangeMTU = 256"

Result = dict[str, Any]


def is_comment(line: str) -> bool:
    return line.startswith(("#", ";"))


def set_mtu(text: str) -> tuple[str, bool]:
    """Return (new_text, changed) with ExchangeMTU = 256 in [GATT].

    A minimal line edit: comments and other settings are kept, and a
    [GATT] section is appended if there is none.
    """
    out: list[str] = []
    in_gatt = gatt_seen = found = changed = False
    for line in text.splitlines():
        s = line.strip()
        if section := SECTION_RE.match(s):
            if in_gatt and not found:
                out.append(MTU_LINE)
                found = changed = True
            in_gatt = section.group(1).upper() == "GATT"
            gatt_seen = gatt_seen or in_gatt
        elif in_gatt and not is_comment(s) and MTU_KEY_RE.match(s):
            found = True
            if not MTU_OK_RE.match(s):
                out.append(MTU_LINE)
                changed = True
                continue
        out.append(line)
    if in_gatt and not found:
        out.append(MTU_LINE)
        changed = True
    elif not gatt_seen:
        if out and out[-1].strip():
            out.append("")
        out += ["[GATT]", MTU_LINE]
        changed = True
    return "\n".join(out) + "\n", changed


def add_noplugin_battery(argv: list[str]) -> tuple[list[str], bool]:
    """Return (argv, changed) with "battery" in bluetoothd's --noplugin list.

    bluetoothd honours only the last --noplugin, so an existing one is
    extended rather than shadowed.
    """
    out: list[str] = []
    merged = False
    args = iter(argv)
    for arg in args:
        if arg.startswith("--noplugin="):
            value = arg.split("=", 1)[1]
        elif arg in {"--noplugin", "-P"}:
            value = next(args, "")
        elif arg.startswith("-P"):
            value = arg[2:]
        else:
            out.append(arg)
            continue
        plugins = [p for p in value.split(",") if p]
        if "battery" in plugins:
            return argv, False
        out.append("--noplugin=" + ",".join([*plugins, "battery"]))
        merged = True
    if not merged:
        out.append("--noplugin=battery")
    return out, True


# -- Host systemd over D-Bus --------------------------------------------------------


class Systemd:
    def __init__(self) -> None:
        import dbus

        self.dbus = dbus
        self.bus = dbus.SystemBus()
        obj = self.bus.get_object(SYSTEMD, "/org/freedesktop/systemd1")
        self.mgr = dbus.Interface(obj, f"{SYSTEMD}.Manager")

    def prop(self, iface: str, name: str) -> Any:
        unit = self.bus.get_object(SYSTEMD, self.mgr.LoadUnit(UNIT))
        return self.dbus.Interface(unit, "org.freedesktop.DBus.Properties").Get(
            f"{SYSTEMD}.{iface}", name
        )

    def installed(self) -> bool:
        return str(self.prop("Unit", "LoadState")) == "loaded"

    def active(self) -> bool:
        return str(self.prop("Unit", "ActiveState")) == "active"

    def exec_start(self) -> list[str] | None:
        value = self.prop("Service", "ExecStart")
        return [str(a) for a in value[0][1]] if value else None

    def enable(self) -> None:
        with contextlib.suppress(self.dbus.DBusException):
            self.mgr.EnableUnitFiles([UNIT], False, True)

    def reload(self) -> None:
        self.mgr.Reload()

    def restart(self) -> None:
        self.mgr.RestartUnit(UNIT, "replace")


# -- Fix and undo ----------------------------------------------------------------


def fix_mtu() -> bool:
    """Apply the MTU setting; return True if main.conf changed."""
    existed = HOST_CONF.exists()
    original = HOST_CONF.read_text() if existed else ""
    new_text, changed = set_mtu(original)
    if changed:
        if not BACKUP.exists():  # keep the true original
            rootctl.write_sys(BACKUP.name, original)
            rootctl.write_sys(BACKUP_META.name, json.dumps({"existed": existed}) + "\n")
        HOST_CONF.write_text(new_text)
    return changed


def fix_iphone(systemd: Systemd) -> tuple[bool, bool]:
    """Ensure bluetoothd runs without the battery plugin.

    Returns (ok, changed). Never overwrites a drop-in this app didn't write.
    """
    if IPHONE_DROPIN.exists():
        return IPHONE_MARKER in IPHONE_DROPIN.read_text(), False
    argv = systemd.exec_start()
    if not argv:
        return False, False
    argv, changed = add_noplugin_battery(argv)
    if not changed:
        return True, False  # already disabled by the host's own config
    lines = [
        IPHONE_MARKER,
        "# Runs bluetoothd without the battery plugin, which makes iPhones drop",
        "# pairing. Use Undo in the app, or delete this file, to revert.",
        "[Service]",
        "ExecStart=",
        f"ExecStart={shlex.join(argv)}",
    ]
    IPHONE_DROPIN.parent.mkdir(parents=True, exist_ok=True)
    IPHONE_DROPIN.write_text("\n".join(lines) + "\n")
    return True, True


def fix() -> Result:
    systemd = Systemd()
    if not systemd.installed():
        return {
            "ok": False,
            "installed": False,
            "message": "BlueZ (the Linux Bluetooth service) isn't installed on the Umbrel host.",
        }
    mtu_changed = fix_mtu()
    iphone_ok, iphone_changed = fix_iphone(systemd)
    if iphone_changed:
        systemd.reload()
    systemd.enable()
    restarted = mtu_changed or iphone_changed or not systemd.active()
    if restarted:
        systemd.restart()

    message = "Bluetooth is set up for pairing."
    if not iphone_ok:
        message += (
            " The iPhone setting couldn't be applied (a custom bluetooth.service "
            "drop-in is in the way), so iPhone pairing may drop; Android is fine."
        )
    if restarted:
        message += " The host's bluetooth service was restarted."
    return {"ok": True, "installed": True, "iphone_ok": iphone_ok, "message": message}


def undo() -> Result:
    if BACKUP.exists():
        try:
            existed = json.loads(BACKUP_META.read_text()).get("existed", True)
        except (OSError, ValueError):
            existed = True
        if existed:
            HOST_CONF.write_text(BACKUP.read_text())
        else:
            HOST_CONF.unlink(missing_ok=True)
        BACKUP.unlink(missing_ok=True)
        BACKUP_META.unlink(missing_ok=True)
    if IPHONE_DROPIN.exists() and IPHONE_MARKER in IPHONE_DROPIN.read_text():
        IPHONE_DROPIN.unlink()
        with contextlib.suppress(OSError):
            IPHONE_DROPIN.parent.rmdir()  # only if now empty
    rootctl.write_sys(AUTO_OFF.name, "1\n")
    systemd = Systemd()
    systemd.reload()
    systemd.restart()
    return {
        "ok": True,
        "undone": True,
        "message": "Bluetooth changes undone; the original settings are back. "
        "Pairing may fail until you tap Fix Bluetooth again.",
    }


def run(action: str) -> None:
    if action == "fix":
        AUTO_OFF.unlink(missing_ok=True)
    try:
        result = fix() if action == "fix" else undo()
    except Exception as e:  # noqa: BLE001 - D-Bus or file errors are shown to the user
        result = {"ok": False, "message": f"Couldn't change the host's Bluetooth settings: {e}"}
    result["action"] = action
    try:
        rootctl.write_result_record("bluetooth", result)
    except OSError as e:
        print(f"bt_fix: cannot write result: {e}", file=sys.stderr)


def main(argv: list[str]) -> int:
    match argv[1:]:
        case ["auto"]:
            if not AUTO_OFF.exists():
                run("fix")
        case ["request"]:
            action = rootctl.take_request("bluetooth")
            if action in {"fix", "undo"}:
                run(action)
        case _:
            print(__doc__, file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
