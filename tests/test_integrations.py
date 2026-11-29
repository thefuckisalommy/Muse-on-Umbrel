"""API-key integrations: storage modes, validation, and the connection test."""

from __future__ import annotations

import json
import stat
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import integrations as integ
import pytest


def mode(layout, app: str) -> int:
    return stat.S_IMODE((layout.keys / app).stat().st_mode)


def registry(layout) -> dict:
    return json.loads((layout.integ / "integrations.json").read_text())


# -- storage and toggles ----------------------------------------------------------


def test_key_is_readable_by_muse_only_while_enabled(layout) -> None:
    assert integ.set_key("immich", "http://umbrel.local:2283", "immich-key-123") == (
        True,
        "Key saved.",
    )
    assert (layout.keys / "immich").read_text() == "immich-key-123\n"
    assert mode(layout, "immich") == integ.KEY_MODE_ENABLED

    integ.set_enabled("immich", False)
    assert mode(layout, "immich") == integ.KEY_MODE_DISABLED
    assert registry(layout)["immich"]["enabled"] is False

    integ.set_enabled("immich", True)
    assert mode(layout, "immich") == integ.KEY_MODE_ENABLED


def test_new_key_keeps_an_explicit_disable(layout) -> None:
    integ.set_key("immich", "http://a", "immich-key-123")
    integ.set_enabled("immich", False)
    integ.set_key("immich", "http://a", "immich-key-456")
    assert mode(layout, "immich") == integ.KEY_MODE_DISABLED


def test_update_config_keeps_the_key(layout) -> None:
    integ.set_key("nextcloud", "http://a", "app-pass", "alice")
    assert integ.update_config("nextcloud", "http://b/", "bob") == (True, "Saved.")
    assert registry(layout)["nextcloud"] | {} == {
        "base_url": "http://b",
        "has_key": True,
        "username": "bob",
    }
    assert (layout.keys / "nextcloud").read_text() == "app-pass\n"


def test_remove_deletes_key_and_entry(layout) -> None:
    integ.set_key("immich", "http://a", "immich-key-123")
    integ.remove("immich")
    assert not (layout.keys / "immich").exists()
    assert "immich" not in registry(layout)


def test_reconcile_permissions_matches_toggles(layout) -> None:
    integ.set_key("immich", "http://a", "immich-key-123")
    integ.set_key("jellyfin", "http://a", "jellyfin-key-1")
    integ.set_enabled("immich", False)
    for app in ("immich", "jellyfin"):
        (layout.keys / app).chmod(0o644)
    integ.reconcile_permissions()
    assert mode(layout, "immich") == integ.KEY_MODE_DISABLED
    assert mode(layout, "jellyfin") == integ.KEY_MODE_ENABLED


def test_unknown_app_is_refused(layout) -> None:
    assert integ.set_key("nope", "http://a", "key-12345") == (False, "Unknown app.")
    assert integ.set_enabled("nope", True) == (False, "Unknown app.")
    assert integ.app_state("nope") is None


# -- validation -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("app", "base_url", "key", "username", "error"),
    [
        ("immich", "http://a", "short", "", "valid key"),
        ("immich", "http://a", "line\nbreak-key", "", "valid key"),
        ("immich", "ftp://a", "immich-key-123", "", "http://"),
        ("immich", "http://", "immich-key-123", "", "http://"),
        ("immich", "http://a b", "immich-key-123", "", "spaces"),
        ("nextcloud", "http://a", "app-pass", "al:ice", "Username"),
    ],
)
def test_set_key_validation(layout, app, base_url, key, username, error) -> None:
    ok, msg = integ.set_key(app, base_url, key, username)
    assert not ok and error in msg
    assert not (layout.keys / app).exists()


def custom(**fields: str) -> dict[str, str]:
    return {
        "label": "My API",
        "base_url": "http://umbrel.local:9000",
        "auth_scheme": "bearer",
        "key": "custom-key",
    } | fields


def test_add_custom_creates_an_integration(layout) -> None:
    assert integ.add_custom(custom(test_path="health")) == (True, "Key saved.")
    entry = registry(layout)["custom:my-api"]
    assert entry["custom"] and entry["test_path"] == "/health"
    assert integ.definition_for("custom:my-api")["auth"] == "bearer"
    assert "custom:my-api" in integ.known_apps()


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"label": ""}, "name"),
        ({"label": "x" * 61}, "60 characters"),
        ({"label": "!!!"}, "usable id"),
        ({"auth_scheme": "magic"}, "auth type"),
        ({"auth_scheme": "header", "header": "X\nEvil"}, "header name"),
        ({"auth_scheme": "query", "param": "a b"}, "parameter name"),
        ({"test_path": "/a b"}, "test path"),
    ],
)
def test_add_custom_validation(layout, fields: dict[str, str], error: str) -> None:
    ok, msg = integ.add_custom(custom(**fields))
    assert not ok and error in msg


def test_add_custom_rejects_duplicates_and_rolls_back_failures(layout) -> None:
    integ.add_custom(custom())
    assert integ.add_custom(custom()) == (False, "An integration with that name already exists.")
    ok, _ = integ.add_custom(custom(label="Broken", base_url="not a url"))
    assert not ok
    assert "custom:broken" not in registry(layout)


def test_no_auth_integration_counts_as_set_up_with_a_url(layout) -> None:
    integ.add_custom(custom(label="Open", auth_scheme="none", key=""))
    assert integ.app_state("custom:open")["has_key"] is True


# -- connection test ---------------------------------------------------------------


class Recorder(BaseHTTPRequestHandler):
    """Tiny API: /ok -> 200, /redirect -> 302 elsewhere, anything else -> 401."""

    seen: ClassVar[list[dict]] = []

    def do_GET(self) -> None:
        self.seen.append({"path": self.path, "headers": dict(self.headers)})
        if self.path.startswith("/ok"):
            self.send_response(200)
        elif self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "http://elsewhere.invalid/steal?x=1")
        else:
            self.send_response(401)
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def api() -> Iterator[str]:
    Recorder.seen = []
    server = HTTPServer(("127.0.0.1", 0), Recorder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_connection_ok_sends_the_right_auth(layout, api) -> None:
    integ.add_custom(
        custom(
            base_url=api, auth_scheme="header", header="X-Key", key="secret-key", test_path="/ok"
        )
    )
    assert integ.test_connection("custom:my-api") == (True, "OK (HTTP 200)")
    assert Recorder.seen[0]["headers"]["X-Key"] == "secret-key"
    assert registry(layout)["custom:my-api"]["last_test"]["ok"] is True


@pytest.mark.parametrize(
    ("scheme", "header", "value"),
    [
        ("bearer", "Authorization", "Bearer k3y-value"),
        ("token", "Authorization", "Token k3y-value"),
    ],
)
def test_auth_schemes(layout, api, scheme: str, header: str, value: str) -> None:
    integ.add_custom(custom(base_url=api, auth_scheme=scheme, key="k3y-value", test_path="/ok"))
    integ.test_connection("custom:my-api")
    assert Recorder.seen[0]["headers"][header] == value


def test_query_auth_puts_key_in_url(layout, api) -> None:
    integ.add_custom(
        custom(
            base_url=api, auth_scheme="query", param="api_key", key="k3y-value", test_path="/ok?a=1"
        )
    )
    integ.test_connection("custom:my-api")
    assert Recorder.seen[0]["path"] == "/ok?a=1&api_key=k3y-value"


def test_rejected_key(layout, api) -> None:
    integ.add_custom(custom(base_url=api, test_path="/private"))
    ok, msg = integ.test_connection("custom:my-api")
    assert not ok and "HTTP 401" in msg


def test_redirects_are_not_followed(layout, api) -> None:
    integ.add_custom(custom(base_url=api, key="secret-key", test_path="/redirect"))
    ok, msg = integ.test_connection("custom:my-api")
    assert not ok and "not followed" in msg and "elsewhere.invalid/steal" in msg
    assert len(Recorder.seen) == 1  # the key was never sent anywhere else


def test_key_never_appears_in_messages(layout) -> None:
    integ.add_custom(
        custom(base_url="http://127.0.0.1:1", auth_scheme="query", key="super-secret-key")
    )
    _, msg = integ.test_connection("custom:my-api")
    assert "super-secret-key" not in msg
    assert "super-secret-key" not in (layout.integ / "integrations.json").read_text()
    assert integ.redact("bad super-secret-key here", "super-secret-key") == "bad ••• here"


def test_disabled_integration_is_not_tested(layout, api) -> None:
    integ.add_custom(custom(base_url=api, test_path="/ok"))
    integ.set_enabled("custom:my-api", False)
    assert integ.test_connection("custom:my-api") == (False, "This integration is disabled.")
    assert Recorder.seen == []
