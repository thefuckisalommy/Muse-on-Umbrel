"""Web UI state: Bluetooth readiness, identity, requests, and the local-peer check."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import pytest
import ui_state as state

READY_HW = {"adapters": ["hci0"], "bluez": True}


@pytest.mark.parametrize(
    ("conf", "expected"),
    [
        ("[GATT]\nExchangeMTU = 256\n", True),
        ("[GATT]\nExchangeMTU = 200\n", True),
        ("[GATT]\nExchangeMTU = 517\n", False),
        ("[GATT]\n#ExchangeMTU = 256\n", False),
        ("[General]\nExchangeMTU = 256\n", False),  # wrong section
        (None, False),  # BlueZ without main.conf: the fix creates it
    ],
)
def test_mtu_status(layout, conf: str | None, expected: bool) -> None:
    if conf is not None:
        layout.host_conf.write_text(conf)
    assert state.mtu_status() is expected


def test_mtu_status_unknown_without_host_mount(layout) -> None:
    layout.host_conf.parent.rmdir()
    assert state.mtu_status() is None


def test_bluetooth_ready_when_both_settings_are_applied(layout, monkeypatch) -> None:
    monkeypatch.setattr(state, "bt_hardware", lambda: READY_HW)
    layout.host_conf.write_text("[GATT]\nExchangeMTU = 256\n")
    bt = state.bluetooth_state()
    assert bt["mtu_ok"] and not bt["iphone_ok"]

    layout.dropin.parent.mkdir(parents=True)
    layout.dropin.write_text("x")
    assert state.bluetooth_state()["iphone_ok"]


def test_iphone_ok_from_result_when_host_already_disabled_plugin(layout, monkeypatch) -> None:
    monkeypatch.setattr(state, "bt_hardware", lambda: READY_HW)
    (layout.sys / "bluetooth.result").write_text(json.dumps({"ok": True, "iphone_ok": True}))
    assert state.bluetooth_state()["iphone_ok"]


@pytest.mark.parametrize(
    ("entries", "expected"),
    [(None, []), ([], []), (["hci0", "hci0:64", "hci1"], ["hci0", "hci1"])],
)
def test_bt_hardware_adapters(layout, monkeypatch, entries, expected) -> None:
    sys_class = layout.root / "sys" / "class"
    sys_class.mkdir(parents=True)
    if entries is not None:  # None: the kernel never created the class
        for name in entries:
            (sys_class / "bluetooth" / name).mkdir(parents=True)
    monkeypatch.setattr(state, "SYS_CLASS_BT", sys_class / "bluetooth")
    assert state.bt_hardware()["adapters"] == expected


def test_request_is_written_once_and_clears_old_result(layout) -> None:
    (layout.sys / "bluetooth.result").write_text("{}")
    state.request_bluetooth("fix")
    state.request_bluetooth("undo")  # ignored: one is already pending
    assert (layout.ui / "bluetooth.request").read_text() == "fix\n"
    assert not (layout.sys / "bluetooth.result").exists()
    state.request_bluetooth("reboot")  # not an action
    assert state.bluetooth_state()["pending"]


def test_docker_toggle_requests_the_opposite(layout) -> None:
    assert state.docker_access_state()["enabled"] is True  # default on
    state.request_docker_toggle()
    assert (layout.ui / "docker_access.request").read_text() == "0\n"
    (layout.ui / "docker_access.request").unlink()
    (layout.sys / "docker_enabled").write_text("0\n")
    state.request_docker_toggle()
    assert (layout.ui / "docker_access.request").read_text() == "1\n"


def test_token_source(layout, monkeypatch) -> None:
    assert state.token_source() is None
    state.save_token("mgst_x")
    assert state.token_source() == "file"
    monkeypatch.setenv("MUSEGADGET_TOKEN_FROM_ENV", "1")
    assert state.token_source() == "env"
    monkeypatch.delenv("MUSEGADGET_TOKEN_FROM_ENV")
    state.remove_token()
    assert state.token_source() is None


@pytest.mark.parametrize(
    ("token", "valid"),
    [("mgst_" + "A" * 43, True), ("mgst_" + "A" * 42 + "B", False), ("mgst_short", False)],
)
def test_token_format_matches_the_sdk(token: str, valid: bool) -> None:
    assert bool(state.TOKEN_RE.fullmatch(token)) is valid


@pytest.mark.parametrize(
    ("device", "expected"),
    [
        (
            {"mac": "aa:bb:cc:dd:ee:ff"},
            {"ble_name": "MuseGadgetDDEEFF", "node_id": "homelink-ddeeff"},
        ),
        ({"mac": "nonsense"}, None),
        ({}, None),
    ],
)
def test_identity(layout, device: dict, expected) -> None:
    (layout.sys / "device.json").write_text(json.dumps(device))
    assert state.identity() == expected


def test_pairing_window(layout) -> None:
    assert state.pair_window_remaining() == 0
    (layout.sys / "pair_until").write_text("9999999999")
    assert state.pair_window_remaining() > 0
    (layout.sys / "pair.pid").write_text(str(os.getpid()))  # this process isn't `musegadget pair`
    assert state.pair_process_running() is False


# -- local_peer_uid -------------------------------------------------------------

TCP_HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"


def tcp_row(addr_hex: str, port: int, uid: int) -> str:
    return f"   0: {addr_hex}:{port:04X} 0100007F:2034 01 00000000:00000000 00:00000000 00000000 {uid:5d}\n"


def test_local_peer_uid_from_sample_tables(tmp_path) -> None:
    tcp, tcp6 = tmp_path / "tcp", tmp_path / "tcp6"
    tcp.write_text(TCP_HEADER + tcp_row("0100007F", 40000, 1000))  # 127.0.0.1, little-endian
    tcp6.write_text(TCP_HEADER + tcp_row("0000000000000000FFFF00000100007F", 40001, 1001))
    tables = ((str(tcp), 8, socket.AF_INET), (str(tcp6), 32, socket.AF_INET6))
    assert state.local_peer_uid("127.0.0.1", 40000, tables) == 1000
    assert state.local_peer_uid("::ffff:127.0.0.1", 40000, tables) == 1000
    assert state.local_peer_uid("127.0.0.1", 40001, tables) == 1001  # v4-mapped in tcp6
    assert state.local_peer_uid("10.0.0.5", 40000, tables) is None  # remote client
    assert state.local_peer_uid("not-an-ip", 40000, tables) is None


@pytest.mark.skipif(not Path("/proc/net/tcp").exists(), reason="needs Linux /proc")
def test_local_peer_uid_finds_a_real_local_client() -> None:
    server = socket.create_server(("127.0.0.1", 0))
    client = socket.create_connection(server.getsockname())
    conn, (ip, port) = server.accept()
    try:
        assert state.local_peer_uid(ip, port) == os.getuid()
    finally:
        for s in (conn, client, server):
            s.close()
