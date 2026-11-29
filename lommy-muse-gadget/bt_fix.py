#!/usr/bin/env python3
"""Apply or revert the host Bluetooth fixes, as root.

entrypoint.sh runs this when the web UI drops a request into
/data/control/ui. Each request holds "apply" or "restore":

- ``bt_fix``: sets ``ExchangeMTU = 256`` under [GATT] in the host's
  /etc/bluetooth/main.conf (backed up first). The Muse Android app fails
  when BlueZ negotiates a larger MTU.
- ``bt_iphone``: adds a systemd drop-in that runs bluetoothd with
  ``--noplugin=battery``. That plugin makes BlueZ ask iPhones to bond,
  the gadget refuses, and iOS drops the pairing.

Results go to /data/control/sys/<name>.result.
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path

import rootctl

HOST_CONF = Path("/host-bluetooth/main.conf")
BACKUP = rootctl.SYS_DIR / "main.conf.bak"
BACKUP_META = rootctl.SYS_DIR / "main.conf.bak.meta"

IPHONE_DROPIN = Path("/host-systemd/bluetooth.service.d/zz-musegadget.conf")
IPHONE_MARKER = "# Written by the Muse Gadget app (iPhone pairing fix)."

SECTION_RE = re.compile(r"\[\s*(.+?)\s*\]")
MTU_KEY_RE = re.compile(r"(?i)ExchangeMTU\s*=")
MTU_OK_RE = re.compile(r"(?i)ExchangeMTU\s*=\s*256\s*$")
MTU_LINE = "ExchangeMTU = 256"
MANUAL_RESTART = "run `sudo systemctl restart bluetooth` on the host."
MANUAL_RELOAD = (
    "run `sudo systemctl daemon-reload && sudo systemctl restart bluetooth` on the host."
)

Outcome = tuple[bool, str]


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


def mtu_is_set(text: str) -> bool:
    return any(
        not is_comment(s) and MTU_OK_RE.match(s)
        for s in (line.strip() for line in text.splitlines())
    )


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


# -- systemd over D-Bus -----------------------------------------------------------


def systemd_manager():
    import dbus

    bus = dbus.SystemBus()
    obj = bus.get_object("org.freedesktop.systemd1", "/org/freedesktop/systemd1")
    return bus, dbus.Interface(obj, "org.freedesktop.systemd1.Manager")


def restart_bluetooth(reload: bool = False) -> None:
    _, mgr = systemd_manager()
    if reload:
        mgr.Reload()  # daemon-reload, so drop-in changes apply
    mgr.RestartUnit("bluetooth.service", "replace")


def bluetooth_argv() -> list[str] | None:
    """bluetooth.service's current ExecStart argv, or None if unreadable."""
    import dbus

    bus, mgr = systemd_manager()
    try:
        unit = bus.get_object("org.freedesktop.systemd1", mgr.GetUnit("bluetooth.service"))
        props = dbus.Interface(unit, "org.freedesktop.DBus.Properties")
        exec_start = props.Get("org.freedesktop.systemd1.Service", "ExecStart")
    except dbus.DBusException:
        return None
    return [str(a) for a in exec_start[0][1]] if exec_start else None


def try_restart(reload: bool = False) -> str | None:
    """Restart bluetooth; return an error message instead of raising."""
    try:
        restart_bluetooth(reload)
    except Exception as e:  # noqa: BLE001 - any D-Bus failure is reported to the user
        return str(e)
    return None


# -- MTU fix ---------------------------------------------------------------------


def apply_mtu() -> Outcome:
    existed = HOST_CONF.exists()
    original = HOST_CONF.read_text() if existed else ""
    new_text, changed = set_mtu(original)
    if not changed:
        return True, "ExchangeMTU = 256 is already set — nothing changed."
    if not BACKUP.exists():  # back up once; never overwrite the original
        rootctl.write_sys(BACKUP.name, original)
        rootctl.write_sys(BACKUP_META.name, json.dumps({"existed": existed}) + "\n")
    HOST_CONF.write_text(new_text)

    error = try_restart()
    note = (
        "bluetooth service restarted."
        if error is None
        else f"config updated but bluetooth couldn't be restarted ({error}); {MANUAL_RESTART}"
    )
    try:
        verified = mtu_is_set(HOST_CONF.read_text())
    except OSError:
        verified = False
    if not verified:
        return False, f"Wrote the config but verification failed — {note}"
    if error is None:
        return True, (
            "Fix applied: original config backed up, ExchangeMTU = 256 set under "
            "[GATT], bluetooth restarted. You can now pair from the Muse app."
        )
    return True, f"Fix applied to the config file. {note}"


def restore_mtu() -> Outcome:
    if not BACKUP.exists():
        return False, "No backup found — nothing to restore."
    try:
        existed = json.loads(BACKUP_META.read_text()).get("existed", True)
    except (OSError, ValueError):
        existed = True
    if existed:
        HOST_CONF.write_text(BACKUP.read_text())
    else:
        HOST_CONF.unlink(missing_ok=True)
    # Drop the backup, so a later apply backs up the then-current config.
    BACKUP.unlink(missing_ok=True)
    BACKUP_META.unlink(missing_ok=True)

    error = try_restart()
    if error is None:
        return True, "Original Bluetooth config restored. bluetooth service restarted."
    return True, (
        f"Original Bluetooth config restored, but bluetooth couldn't be restarted "
        f"({error}); {MANUAL_RESTART}"
    )


# -- iPhone fix ----------------------------------------------------------------


def apply_iphone() -> Outcome:
    try:
        if IPHONE_DROPIN.exists():
            if IPHONE_MARKER in IPHONE_DROPIN.read_text():
                return True, "iPhone fix is already applied — nothing changed."
            return False, (
                f"{IPHONE_DROPIN} already exists but wasn't written by this app — "
                "refusing to overwrite it. Remove it by hand if you're sure."
            )
    except OSError as e:
        return False, f"Could not check the systemd drop-in dir: {e}"

    argv = bluetooth_argv()
    if not argv:
        return False, (
            "Could not read bluetooth.service's start command from the host — "
            "use the manual steps in the setup guide instead."
        )
    argv, changed = add_noplugin_battery(argv)
    if not changed:
        return True, "bluetoothd already runs without the battery plugin — nothing changed."

    dropin = "\n".join(
        [
            IPHONE_MARKER,
            "# Runs bluetoothd without the battery plugin, which makes iPhones drop",
            "# pairing. Remove this file (or use Restore in the app) to undo.",
            "[Service]",
            "ExecStart=",
            f"ExecStart={shlex.join(argv)}",
            "",
        ]
    )
    try:
        IPHONE_DROPIN.parent.mkdir(parents=True, exist_ok=True)
        IPHONE_DROPIN.write_text(dropin)
    except OSError as e:
        return False, f"Could not write the systemd drop-in: {e}"

    if error := try_restart(reload=True):
        return False, f"Drop-in written, but restarting bluetooth failed ({error}); {MANUAL_RELOAD}"
    return True, (
        "iPhone fix applied: bluetoothd now starts with --noplugin=battery and the "
        "bluetooth service was restarted. Pairing from iPhone should work now."
    )


def restore_iphone() -> Outcome:
    try:
        if not IPHONE_DROPIN.exists():
            return True, "iPhone fix isn't applied — nothing to restore."
        IPHONE_DROPIN.unlink()
    except OSError as e:
        return False, f"Could not remove the drop-in: {e}"
    with contextlib.suppress(OSError):
        IPHONE_DROPIN.parent.rmdir()  # only if now empty

    if error := try_restart(reload=True):
        return False, f"Drop-in removed, but restarting bluetooth failed ({error}); {MANUAL_RELOAD}"
    return True, (
        "iPhone fix removed: bluetoothd is back to its original start command and "
        "the bluetooth service was restarted."
    )


# -- Request handling ------------------------------------------------------------

FIXES: dict[str, dict[str, Callable[[], Outcome]]] = {
    "bt_fix": {"apply": apply_mtu, "restore": restore_mtu},
    "bt_iphone": {"apply": apply_iphone, "restore": restore_iphone},
}


def process(name: str) -> None:
    """Handle ui/NAME.request, if one is pending."""
    action = rootctl.take_request(name)
    if action is None:
        return
    handler = FIXES[name].get(action)
    try:
        ok, message = handler() if handler else (False, f"Unknown request: {action!r}.")
    except Exception as e:  # noqa: BLE001 - never crash the supervisor loop
        ok, message = False, f"Fix failed: {e}"
    try:
        rootctl.write_result(name, action, ok, message)
    except OSError as e:
        print(f"bt_fix: cannot write result: {e}", file=sys.stderr)


def main() -> int:
    for name in FIXES:
        process(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
