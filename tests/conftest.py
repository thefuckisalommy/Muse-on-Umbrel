"""Shared fixtures: point every module at a temp tree instead of /data and /host-*."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent / "lommy-muse-gadget"
sys.path.insert(0, str(APP_DIR))

import bt_fix  # noqa: E402
import integrations  # noqa: E402
import rootctl  # noqa: E402
import ui_state  # noqa: E402


@dataclass
class Layout:
    root: Path
    state: Path
    control: Path
    ui: Path
    sys: Path
    integ: Path
    keys: Path
    host_conf: Path
    dropin: Path


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Layout:
    """A fresh /data + host tree; the current user stands in for root, gadget and museui."""
    state, control = tmp_path / "state", tmp_path / "control"
    lay = Layout(
        root=tmp_path,
        state=state,
        control=control,
        ui=control / "ui",
        sys=control / "sys",
        integ=control / "integrations",
        keys=control / "integrations" / "keys",
        host_conf=tmp_path / "host-bluetooth" / "main.conf",
        dropin=tmp_path / "host-systemd" / "bluetooth.service.d" / "zz-musegadget.conf",
    )
    for d in (lay.state, lay.ui, lay.sys, lay.keys, lay.host_conf.parent):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(rootctl, "uid_of", lambda _name: os.getuid())
    monkeypatch.setattr(rootctl, "gid_of", lambda _name: os.getgid())
    monkeypatch.setattr(rootctl, "ROOT_UID", os.getuid())
    monkeypatch.setattr(rootctl, "ROOT_GID", os.getgid())
    for name, value in {
        "STATE": lay.state,
        "CONTROL": lay.control,
        "UI_DIR": lay.ui,
        "SYS_DIR": lay.sys,
        "INTEG_DIR": lay.integ,
        "KEYS_DIR": lay.keys,
    }.items():
        monkeypatch.setattr(rootctl, name, value)

    for name, value in {
        "HOST_CONF": lay.host_conf,
        "BACKUP": lay.sys / "main.conf.bak",
        "BACKUP_META": lay.sys / "main.conf.bak.meta",
        "AUTO_OFF": lay.sys / "bluetooth_auto_off",
        "IPHONE_DROPIN": lay.dropin,
    }.items():
        monkeypatch.setattr(bt_fix, name, value)

    for name, value in {
        "CONTROL_DIR": lay.control,
        "UI_DIR": lay.ui,
        "SYS_DIR": lay.sys,
        "TOKEN_FILE": lay.ui / "sdk_token",
        "DEVICE_FILE": lay.sys / "device.json",
        "PAIR_REQUEST": lay.ui / "pair.request",
        "PAIR_UNTIL_FILE": lay.sys / "pair_until",
        "PAIR_PID_FILE": lay.sys / "pair.pid",
        "PAIR_LOG_FILE": lay.sys / "pair.log",
        "DOCKER_ENABLED_FILE": lay.sys / "docker_enabled",
        "BT_RESULT": lay.sys / "bluetooth.result",
        "BT_AUTO_OFF": lay.sys / "bluetooth_auto_off",
        "HOST_BT_CONF": lay.host_conf,
        "IPHONE_DROPIN": lay.dropin,
    }.items():
        monkeypatch.setattr(ui_state, name, value)
    monkeypatch.setattr(ui_state, "_bt_cache", {"at": 0.0, "value": None})
    monkeypatch.delenv("MUSEGADGET_TOKEN_FROM_ENV", raising=False)

    for name, value in {
        "CONTROL_DIR": lay.control,
        "INTEG_DIR": lay.integ,
        "KEYS_DIR": lay.keys,
        "REGISTRY": lay.integ / "integrations.json",
    }.items():
        monkeypatch.setattr(integrations, name, value)
    return lay
