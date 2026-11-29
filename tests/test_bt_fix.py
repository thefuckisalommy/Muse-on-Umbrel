"""Host Bluetooth setup: config edits, and the fix/undo flow against a fake systemd."""

from __future__ import annotations

import json
from typing import ClassVar

import bt_fix
import pytest

# -- set_mtu ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("", "[GATT]\nExchangeMTU = 256\n"),
        ("[General]\nName = x\n", "[General]\nName = x\n\n[GATT]\nExchangeMTU = 256\n"),
        ("[GATT]\n#ExchangeMTU = 517\n", "[GATT]\n#ExchangeMTU = 517\nExchangeMTU = 256\n"),
        ("[GATT]\nExchangeMTU = 517\n", "[GATT]\nExchangeMTU = 256\n"),
        (
            "[GATT]\nCache = yes\n[Policy]\nX = 1\n",
            "[GATT]\nCache = yes\nExchangeMTU = 256\n[Policy]\nX = 1\n",
        ),
        # A setting outside [GATT] is ignored by BlueZ, so [GATT] still gets one.
        (
            "[General]\nExchangeMTU = 256\n",
            "[General]\nExchangeMTU = 256\n\n[GATT]\nExchangeMTU = 256\n",
        ),
    ],
)
def test_set_mtu_edits(before: str, after: str) -> None:
    assert bt_fix.set_mtu(before) == (after, True)


@pytest.mark.parametrize("text", ["[GATT]\nExchangeMTU = 256\n", "[gatt]\nexchangemtu=256\n"])
def test_set_mtu_leaves_correct_config_alone(text: str) -> None:
    assert bt_fix.set_mtu(text)[1] is False


# -- add_noplugin_battery ------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "expected", "changed"),
    [
        (["bluetoothd"], ["bluetoothd", "--noplugin=battery"], True),
        (["bluetoothd", "--noplugin=sap"], ["bluetoothd", "--noplugin=sap,battery"], True),
        (["bluetoothd", "-P", "sap"], ["bluetoothd", "--noplugin=sap,battery"], True),
        (["bluetoothd", "-Psap", "-E"], ["bluetoothd", "--noplugin=sap,battery", "-E"], True),
        (["bluetoothd", "--noplugin=battery"], ["bluetoothd", "--noplugin=battery"], False),
        (["bluetoothd", "-P", "sap,battery"], ["bluetoothd", "-P", "sap,battery"], False),
    ],
)
def test_add_noplugin_battery(argv: list[str], expected: list[str], changed: bool) -> None:
    assert bt_fix.add_noplugin_battery(argv) == (expected, changed)


# -- fix / undo -------------------------------------------------------------------


class FakeSystemd:
    """Stands in for the host's systemd; records the calls made."""

    installed_ = True
    active_ = False
    argv: ClassVar[list[str] | None] = ["/usr/libexec/bluetooth/bluetoothd"]
    calls: ClassVar[list[str]] = []

    def __init__(self) -> None:
        pass

    def installed(self) -> bool:
        return self.installed_

    def active(self) -> bool:
        return type(self).active_

    def exec_start(self) -> list[str] | None:
        return self.argv

    def enable(self) -> None:
        self.calls.append("enable")

    def reload(self) -> None:
        self.calls.append("reload")

    def restart(self) -> None:
        self.calls.append("restart")
        type(self).active_ = True


@pytest.fixture
def systemd(monkeypatch: pytest.MonkeyPatch, layout) -> type[FakeSystemd]:
    fake = type("Fake", (FakeSystemd,), {"calls": [], "active_": False})
    monkeypatch.setattr(bt_fix, "Systemd", fake)
    layout.host_conf.write_text("[General]\nName = umbrel\n")
    return fake


def result(layout) -> dict:
    return json.loads((layout.sys / "bluetooth.result").read_text())


def request(layout, action: str) -> None:
    (layout.ui / "bluetooth.request").write_text(action + "\n")
    bt_fix.main(["bt_fix.py", "request"])


def test_first_fix_applies_everything_and_restarts_once(layout, systemd) -> None:
    bt_fix.main(["bt_fix.py", "auto"])
    r = result(layout)
    assert r["ok"] and r["installed"] and r["iphone_ok"] and r["action"] == "fix"
    assert "ExchangeMTU = 256" in layout.host_conf.read_text()
    assert layout.dropin.read_text().splitlines()[-1] == (
        "ExecStart=/usr/libexec/bluetooth/bluetoothd --noplugin=battery"
    )
    assert systemd.calls == ["reload", "enable", "restart"]
    assert (layout.sys / "main.conf.bak").read_text() == "[General]\nName = umbrel\n"


def test_second_fix_changes_nothing_and_does_not_restart(layout, systemd) -> None:
    bt_fix.main(["bt_fix.py", "auto"])
    systemd.calls.clear()
    bt_fix.main(["bt_fix.py", "auto"])
    assert systemd.calls == ["enable"]
    assert "restarted" not in result(layout)["message"]


def test_inactive_service_is_restarted_even_if_config_is_right(layout, systemd) -> None:
    bt_fix.main(["bt_fix.py", "auto"])
    systemd.active_ = False
    systemd.calls.clear()
    bt_fix.main(["bt_fix.py", "auto"])
    assert systemd.calls == ["enable", "restart"]


def test_undo_restores_original_and_disables_auto_fix(layout, systemd) -> None:
    bt_fix.main(["bt_fix.py", "auto"])
    request(layout, "undo")
    assert layout.host_conf.read_text() == "[General]\nName = umbrel\n"
    assert not layout.dropin.exists()
    assert not (layout.sys / "main.conf.bak").exists()
    assert result(layout)["undone"]

    systemd.calls.clear()
    bt_fix.main(["bt_fix.py", "auto"])  # startup after Undo: leave it alone
    assert systemd.calls == []


def test_fix_button_re_enables_auto_fix(layout, systemd) -> None:
    request(layout, "undo")
    assert (layout.sys / "bluetooth_auto_off").exists()
    request(layout, "fix")
    assert not (layout.sys / "bluetooth_auto_off").exists()
    assert result(layout)["ok"]


def test_undo_of_a_conf_the_app_created_removes_it(layout, systemd) -> None:
    layout.host_conf.unlink()
    bt_fix.main(["bt_fix.py", "auto"])
    assert layout.host_conf.exists()
    request(layout, "undo")
    assert not layout.host_conf.exists()


def test_backup_keeps_the_true_original(layout, systemd) -> None:
    bt_fix.main(["bt_fix.py", "auto"])
    layout.host_conf.write_text("[GATT]\nExchangeMTU = 517\n")  # someone edits it later
    bt_fix.main(["bt_fix.py", "auto"])
    assert (layout.sys / "main.conf.bak").read_text() == "[General]\nName = umbrel\n"


def test_bluez_not_installed(layout, systemd) -> None:
    systemd.installed_ = False
    bt_fix.main(["bt_fix.py", "auto"])
    r = result(layout)
    assert r["ok"] is False and r["installed"] is False
    assert systemd.calls == []
    assert "ExchangeMTU" not in layout.host_conf.read_text()


def test_foreign_dropin_is_never_overwritten(layout, systemd) -> None:
    layout.dropin.parent.mkdir(parents=True)
    layout.dropin.write_text("[Service]\nExecStart=\nExecStart=/custom\n")
    bt_fix.main(["bt_fix.py", "auto"])
    r = result(layout)
    assert r["ok"] and r["iphone_ok"] is False and "iPhone" in r["message"]
    assert layout.dropin.read_text() == "[Service]\nExecStart=\nExecStart=/custom\n"
    request(layout, "undo")
    assert layout.dropin.exists()  # Undo leaves it alone too


def test_battery_plugin_already_off_needs_no_dropin(layout, systemd) -> None:
    systemd.argv = ["bluetoothd", "--noplugin=battery"]
    bt_fix.main(["bt_fix.py", "auto"])
    assert result(layout)["iphone_ok"] is True
    assert not layout.dropin.exists()


def test_dbus_errors_are_reported_not_raised(layout, monkeypatch) -> None:
    def broken() -> None:
        raise RuntimeError("no system bus")

    monkeypatch.setattr(bt_fix, "Systemd", broken)
    bt_fix.main(["bt_fix.py", "auto"])
    r = result(layout)
    assert r["ok"] is False and "no system bus" in r["message"]


@pytest.mark.parametrize("value", ["apply", "fix; rm -rf /", ""])
def test_unknown_requests_are_ignored(layout, systemd, value: str) -> None:
    request(layout, value)
    assert systemd.calls == []
    assert not (layout.ui / "bluetooth.request").exists()
