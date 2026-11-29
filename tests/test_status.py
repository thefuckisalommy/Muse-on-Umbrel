"""The web UI over real HTTP: request checks, token setup, routes and escaping."""

from __future__ import annotations

import http.client
import json
import threading
import urllib.parse
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import HTTPServer

import pytest
import status
import ui_state as state

TOKEN = "mgst_" + "A" * 43
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}


@dataclass
class Response:
    status: int
    location: str
    body: str
    headers: dict[str, str]


Client = Callable[..., Response]


@pytest.fixture
def ui(layout, monkeypatch) -> Iterator[Client]:
    monkeypatch.setattr(state, "bt_hardware", lambda: {"adapters": ["hci0"], "bluez": True})
    server = HTTPServer(("127.0.0.1", 0), status.Handler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()

    def request(method: str, path: str, form: dict | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        body = urllib.parse.urlencode(form or {}) if method == "POST" else None
        hdrs = {"Content-Type": "application/x-www-form-urlencoded", **(headers or {})}
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        result = Response(
            resp.status,
            resp.getheader("Location") or "",
            resp.read().decode(),
            dict(resp.getheaders()),
        )
        conn.close()
        return result

    yield request
    server.shutdown()
    server.server_close()


def post(ui: Client, path: str, **form: str) -> Response:
    return ui("POST", path, form, SAME_ORIGIN)


# -- who may call ---------------------------------------------------------------


def test_processes_inside_the_container_are_refused(ui, monkeypatch) -> None:
    monkeypatch.setattr(state, "local_peer_uid", lambda *_a: 4242)  # e.g. gadget
    assert ui("GET", "/").status == 403
    assert post(ui, "/docker-toggle").status == 403
    assert not (state.UI_DIR / "docker_access.request").exists()


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},  # e.g. another Umbrel app on another port
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
    ],
)
def test_cross_site_posts_are_refused(ui, headers: dict) -> None:
    assert ui("POST", "/setup", {"token": TOKEN}, headers).status == 403
    assert state.token_source() is None


@pytest.mark.parametrize(
    "headers",
    [
        SAME_ORIGIN,
        {"Sec-Fetch-Site": "none"},
        {},
        {"Origin": "http://umbrel.local:8756", "Host": "umbrel.local:8756"},
    ],
)
def test_same_origin_posts_are_allowed(ui, headers: dict) -> None:
    assert ui("POST", "/setup", {"token": TOKEN}, headers).status == 303


def test_security_headers(ui) -> None:
    headers = ui("GET", "/").headers
    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"


# -- token setup ----------------------------------------------------------------


def test_setup_flow(ui) -> None:
    assert "First, add your SDK token" in ui("GET", "/").body
    bad = post(ui, "/setup", token="mgst_short")
    assert bad.status == 400 and "43 characters" in bad.body
    assert post(ui, "/setup", token=TOKEN).status == 303
    assert (state.UI_DIR / "sdk_token").read_text() == TOKEN + "\n"
    assert "Pair with the Muse app" in ui("GET", "/").body


def test_saved_token_cannot_be_replaced_in_one_step(ui) -> None:
    post(ui, "/setup", token=TOKEN)
    assert post(ui, "/setup", token="mgst_" + "B" * 42 + "A").status == 409
    assert (state.UI_DIR / "sdk_token").read_text() == TOKEN + "\n"
    assert post(ui, "/reset-token", page="home").location == "/"
    assert state.token_source() is None


def test_env_token_hides_the_remove_button(ui, monkeypatch) -> None:
    monkeypatch.setenv("MUSEGADGET_TOKEN_FROM_ENV", "1")
    body = ui("GET", "/").body
    assert "token.env" in body and "Remove saved token" not in body


# -- pages and routes -------------------------------------------------------------


@pytest.fixture
def logged_in(ui) -> Client:
    post(ui, "/setup", token=TOKEN)
    return ui


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("/", "Pair with the Muse app"),
        ("/?page=permissions", "Full Docker access"),
        ("/?page=integrations", "Add a custom integration"),
        ("/?page=<script>", "Pair with the Muse app"),
    ],
)
def test_pages_render(logged_in, path: str, text: str) -> None:
    resp = logged_in("GET", path)
    assert resp.status == 200 and text in resp.body
    assert "<script>" not in resp.body


def test_unknown_paths(logged_in) -> None:
    assert logged_in("GET", "/nope").status == 404
    assert post(logged_in, "/nope").status == 404
    assert post(logged_in, "/bluetooth/apply").status == 404  # old route


def test_old_bluetooth_page_redirects_home(logged_in) -> None:
    assert logged_in("GET", "/bluetooth").location == "/"


@pytest.mark.parametrize(
    ("path", "request_file", "value"),
    [
        ("/pair", "pair.request", "open"),
        ("/docker-toggle", "docker_access.request", "0"),
        ("/bluetooth/fix", "bluetooth.request", "fix"),
        ("/bluetooth/undo", "bluetooth.request", "undo"),
    ],
)
def test_buttons_send_requests_to_the_supervisor(logged_in, path, request_file, value) -> None:
    assert post(logged_in, path, page="home").status == 303
    assert (state.UI_DIR / request_file).read_text() == value + "\n"


def test_pending_bluetooth_fix_refreshes_the_page(logged_in) -> None:
    post(logged_in, "/bluetooth/fix")
    body = logged_in("GET", "/").body
    assert "fixing" in body and 'http-equiv="refresh"' in body


def test_bluetooth_banner_offers_fix_until_ready(logged_in, layout) -> None:
    assert 'action="/bluetooth/fix"' in logged_in("GET", "/").body
    layout.host_conf.write_text("[GATT]\nExchangeMTU = 256\n")
    (layout.sys / "bluetooth.result").write_text(json.dumps({"ok": True, "iphone_ok": True}))
    body = logged_in("GET", "/").body
    assert "ready for pairing" in body and 'action="/bluetooth/fix"' not in body
    assert 'action="/bluetooth/undo"' in body


# -- integrations through the UI ------------------------------------------------------


def test_integration_errors_escape_the_page_field(logged_in) -> None:
    resp = post(
        logged_in,
        "/integrations/set",
        app="immich",
        base_url="ftp://x",
        key="immich-key-123",
        page='"><script>alert(1)</script>',
    )
    assert resp.status == 400 and "http:// or https://" in resp.body
    assert "<script>alert" not in resp.body and 'href="/">Back' in resp.body


def test_custom_integration_round_trip(logged_in) -> None:
    resp = post(
        logged_in,
        "/integrations/add-custom",
        label="O'Brien API",
        base_url="http://umbrel.local:9",
        auth_scheme="bearer",
        key="abcdefgh",
        page="integrations",
    )
    assert resp.location == "/?page=integrations"
    body = logged_in("GET", "/?page=integrations").body
    # The label sits safely inside a JS confirm() in an HTML attribute.
    assert "confirm(&quot;Remove the saved O&#x27;Brien API key?" in body
    post(logged_in, "/integrations/toggle", app="custom:o-brien-api", page="integrations")
    assert "disabled" in logged_in("GET", "/?page=integrations").body


def test_blank_key_keeps_the_saved_one(logged_in, layout) -> None:
    post(logged_in, "/integrations/set", app="immich", base_url="http://a", key="immich-key-123")
    post(logged_in, "/integrations/set", app="immich", base_url="http://b", key="")
    assert (layout.keys / "immich").read_text() == "immich-key-123\n"
    assert (
        json.loads((layout.integ / "integrations.json").read_text())["immich"]["base_url"]
        == "http://b"
    )
