"""Root-side file handling: never follow links, validate everything, migrate safely."""

from __future__ import annotations

import json
import os
import stat

import pytest
import rootctl

TOKEN = "mgst_" + "A" * 43


@pytest.fixture
def victim(tmp_path):
    """A file only root should touch; planted symlinks point here."""
    path = tmp_path / "victim"
    path.write_text("SAFE")
    return path


# -- read_untrusted ---------------------------------------------------------------


def test_reads_regular_file(tmp_path) -> None:
    (tmp_path / "f").write_bytes(b"hello")
    assert rootctl.read_untrusted(tmp_path / "f") == b"hello"


def test_refuses_symlink(tmp_path, victim) -> None:
    (tmp_path / "link").symlink_to(victim)
    assert rootctl.read_untrusted(tmp_path / "link") is None


def test_refuses_fifo_without_blocking(tmp_path) -> None:
    os.mkfifo(tmp_path / "fifo")
    assert rootctl.read_untrusted(tmp_path / "fifo") is None


def test_refuses_directory_and_missing(tmp_path) -> None:
    assert rootctl.read_untrusted(tmp_path) is None
    assert rootctl.read_untrusted(tmp_path / "missing") is None


def test_refuses_oversized_file(tmp_path) -> None:
    (tmp_path / "big").write_bytes(b"x" * 101)
    assert rootctl.read_untrusted(tmp_path / "big", limit=100) is None
    assert rootctl.read_untrusted(tmp_path / "big", limit=101) == b"x" * 101


# -- requests and results ------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "expected"), [("fix\n", "fix"), ("  UNDO ", "undo"), ("1", "1")]
)
def test_take_request_returns_value_and_deletes(layout, content: str, expected: str) -> None:
    (layout.ui / "x.request").write_text(content)
    assert rootctl.take_request("x") == expected
    assert not (layout.ui / "x.request").exists()


@pytest.mark.parametrize("content", ["", "fix; reboot", "a" * 17, "fix\nundo"])
def test_take_request_rejects_bad_values(layout, content: str) -> None:
    (layout.ui / "x.request").write_text(content)
    assert rootctl.take_request("x") is None
    assert not (layout.ui / "x.request").exists()


def test_take_request_ignores_symlink(layout, victim) -> None:
    (layout.ui / "x.request").symlink_to(victim)
    assert rootctl.take_request("x") is None
    assert victim.read_text() == "SAFE"


def test_write_file_is_atomic_with_mode(layout) -> None:
    target = layout.sys / "out"
    rootctl.write_file(target, "data", uid=os.getuid(), gid=os.getgid(), mode=0o640)
    assert target.read_text() == "data"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert [p.name for p in layout.sys.iterdir()] == ["out"]  # no temp file left


def test_write_result_record(layout) -> None:
    rootctl.write_result("docker_access", "1", True, "ok")
    record = json.loads((layout.sys / "docker_access.result").read_text())
    assert record["ok"] is True and record["message"] == "ok" and record["at"] > 0


# -- layout ---------------------------------------------------------------------


def test_setup_creates_layout_and_moves_imposters_aside(layout) -> None:
    layout.ui.rmdir()
    layout.ui.write_text("not a dir")
    rootctl.setup()
    modes = {
        d: stat.S_IMODE(d.stat().st_mode)
        for d in (layout.ui, layout.sys, layout.integ, layout.keys)
    }
    assert modes == {layout.ui: 0o700, layout.sys: 0o750, layout.integ: 0o2750, layout.keys: 0o2750}
    assert any(p.name.startswith("ui.invalid.") for p in layout.control.iterdir())


# -- migration from /data/state -----------------------------------------------------


def test_migrate_moves_settings_and_leaves_compat_links(layout) -> None:
    (layout.state / "sdk_token").write_text(TOKEN + "\n")
    (layout.state / "docker_enabled").write_text("0\n")
    (layout.state / "integrations.json").write_text('{"immich": {"enabled": false}}')
    (layout.state / "keys").mkdir()
    (layout.state / "keys" / "immich").write_text("secret")
    (layout.state / "pair.log").write_text("old")

    rootctl.migrate()

    assert (layout.ui / "sdk_token").read_text().strip() == TOKEN
    assert (layout.sys / "docker_enabled").read_text() == "0\n"
    assert json.loads((layout.integ / "integrations.json").read_text()) == {
        "immich": {"enabled": False}
    }
    key = layout.keys / "immich"
    assert key.read_text() == "secret" and stat.S_IMODE(key.stat().st_mode) == 0o600
    assert not (layout.state / "pair.log").exists()
    assert (layout.state / "keys").resolve() == layout.keys
    assert (layout.state / "integrations.json").is_symlink()


def test_migrate_never_follows_planted_symlinks(layout, victim) -> None:
    for name in ("docker_enabled", "sdk_token", "docker_access.result", "main.conf.bak"):
        (layout.state / name).symlink_to(victim)
    (layout.state / "keys").mkdir()
    (layout.state / "keys" / "immich").symlink_to(victim)

    rootctl.migrate()

    assert victim.read_text() == "SAFE"
    assert not (layout.sys / "docker_enabled").exists()
    assert not (layout.ui / "sdk_token").exists()
    assert not (layout.keys / "immich").exists()


@pytest.mark.parametrize(
    ("name", "content", "dest"),
    [("sdk_token", "mgst_typo", "ui/sdk_token"), ("docker_enabled", "yes", "sys/docker_enabled")],
)
def test_migrate_drops_invalid_values(layout, name: str, content: str, dest: str) -> None:
    (layout.state / name).write_text(content)
    rootctl.migrate()
    assert not (layout.control / dest).exists()
    assert not (layout.state / name).exists()


def test_migrate_does_not_overwrite_newer_settings(layout) -> None:
    (layout.ui / "sdk_token").write_text("new")
    (layout.state / "sdk_token").write_text(TOKEN)
    rootctl.migrate()
    assert (layout.ui / "sdk_token").read_text() == "new"


def test_migrate_twice_is_harmless(layout) -> None:
    rootctl.migrate()
    rootctl.migrate()
    assert (layout.state / "keys").is_symlink()


# -- device info ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("identity", "mac"),
    [
        ('{"mac": "aa:bb:cc:dd:ee:ff"}', "aa:bb:cc:dd:ee:ff"),
        ('{"mac": "<script>"}', ""),
        ("not json", ""),
    ],
)
def test_sync_device_publishes_only_a_valid_mac(layout, identity: str, mac: str) -> None:
    (layout.state / "identity.json").write_text(identity)
    rootctl.sync_device()
    assert json.loads((layout.sys / "device.json").read_text()) == {"mac": mac, "paired": False}


def test_sync_device_paired_requires_a_real_file(layout, victim) -> None:
    (layout.state / "pairing.json").symlink_to(victim)
    rootctl.sync_device()
    assert json.loads((layout.sys / "device.json").read_text())["paired"] is False
    (layout.state / "pairing.json").unlink()
    (layout.state / "pairing.json").write_text("{}")
    rootctl.sync_device()
    assert json.loads((layout.sys / "device.json").read_text())["paired"] is True


# -- CLI --------------------------------------------------------------------------


def test_cli_rejects_bad_request_names_and_unknown_commands(layout, capsys) -> None:
    assert rootctl.main(["rootctl", "take-request", "../etc/passwd"]) == 2
    assert rootctl.main(["rootctl", "nope"]) == 2


def test_cli_read_token(layout, capsys) -> None:
    assert rootctl.main(["rootctl", "read-token"]) == 1
    (layout.ui / "sdk_token").write_text(f"  {TOKEN}\n")
    assert rootctl.main(["rootctl", "read-token"]) == 0
    assert capsys.readouterr().out == TOKEN
