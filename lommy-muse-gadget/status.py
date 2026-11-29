#!/usr/bin/env python3
"""Web UI and first-run setup for the Muse Gadget Umbrel app.

Serves port 8756 behind Umbrel's app proxy, so the Umbrel login is
required. Runs as ``museui``, not as ``gadget`` (the account Muse's
commands use), so Muse can't change its own permissions. It refuses
requests from processes inside this container, and cross-site POSTs.
"""

from __future__ import annotations

import html
import os
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer

import integrations as integ
import ui_pages as pages
import ui_state as state

PORT = int(os.environ.get("STATUS_PORT", "8756"))
MAX_POST_BYTES = 4096
Form = dict[str, str]


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # a stalled client must not wedge this single-threaded server

    # -- Plumbing ------------------------------------------------------------

    def refusal(self) -> str | None:
        """Why this request is refused, or None if it's allowed."""
        uid = state.local_peer_uid(*self.client_address[:2])
        if uid is not None and uid not in {0, os.getuid()}:
            return "Requests from inside the gadget are not allowed."
        if self.command != "POST":
            return None
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None:
            return None if site in {"same-origin", "none"} else "Cross-site request refused."
        origin = self.headers.get("Origin")  # fallback for browsers without Sec-Fetch-*
        if origin is not None:
            allowed = {self.headers.get("Host"), self.headers.get("X-Forwarded-Host")} - {None, ""}
            if urllib.parse.urlsplit(origin).netloc not in allowed:
                return "Cross-site request refused."
        return None

    def send_html(self, body: str, code: int = 200) -> None:
        data = body.encode()
        self.send_response(code)
        for name, value in (
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(data))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "same-origin"),
        ):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def render(self, view: pages.View | str, page: str, code: int = 200) -> None:
        if isinstance(view, str):
            view = pages.View(view)
        host = (self.headers.get("Host") or "").split(":")[0] or "umbrel.local"
        self.send_html(pages.shell(view.body, page=page, host=host, refresh=view.refresh), code)

    def redirect(self, to: str) -> None:
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    def back(self, form: Form) -> None:
        self.redirect(pages.page_url(form.get("page", "home")))

    def error(self, form: Form, msg: str, code: int = 400) -> None:
        page = pages.safe_page(form.get("page", "home"))
        self.render(pages.message(msg, pages.page_url(page)), page, code)

    def read_form(self) -> Form:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return {}
        if not 0 < length <= MAX_POST_BYTES:
            return {}
        return dict(urllib.parse.parse_qsl(self.rfile.read(length).decode("utf-8", "replace")))

    def log_message(self, *_args: object) -> None:
        pass  # keep the log quiet

    # -- GET -----------------------------------------------------------------

    def do_GET(self) -> None:
        if reason := self.refusal():
            self.send_html(f"<h1>{html.escape(reason)}</h1>", 403)
            return
        url = urllib.parse.urlparse(self.path)
        if url.path == "/bluetooth":
            self.render(pages.bluetooth(), "bluetooth")
            return
        if url.path != "/":
            self.send_html("<h1>Not found</h1>", 404)
            return
        page = urllib.parse.parse_qs(url.query).get("page", ["home"])[0]
        page = page if page in {"permissions", "integrations"} else "home"
        if state.token_source() is None:
            self.render(pages.setup_form(), page)
        elif page == "permissions":
            self.render(pages.permissions(page), page)
        elif page == "integrations":
            self.render(pages.integrations(page), page)
        else:
            self.render(pages.home(page), page)

    # -- POST ----------------------------------------------------------------

    def do_POST(self) -> None:
        if reason := self.refusal():
            self.send_html(f"<h1>{html.escape(reason)}</h1>", 403)
            return
        form = self.read_form()
        route = ROUTES.get(self.path)
        if route is None:
            self.send_html("<h1>Not found</h1>", 404)
            return
        route(self, form)

    def post_setup(self, form: Form) -> None:
        if state.token_source() is not None:
            # Replacing a token takes two steps (remove first), never one POST.
            self.error(form, "A token is already saved. Remove it first to replace it.", 409)
            return
        token = form.get("token", "").strip()
        if not state.TOKEN_RE.fullmatch(token):
            self.render(pages.setup_form(pages.BAD_TOKEN), "home", 400)
            return
        try:
            state.save_token(token)
        except OSError:
            self.send_html("<h1>Could not save the token.</h1>", 500)
            return
        self.back(form)

    def post_reset_token(self, form: Form) -> None:
        state.remove_token()
        self.back(form)

    def post_pair(self, form: Form) -> None:
        if state.token_source() is not None:
            state.request_pairing()
        self.back(form)

    def post_docker_toggle(self, form: Form) -> None:
        state.request_docker_toggle()
        self.back(form)

    def post_integration_set(self, form: Form) -> None:
        app = form.get("app", "")
        definition = integ.definition_for(app)
        if not definition:
            self.back(form)
            return
        key = form.get("key", "").strip()
        base_url, username = form.get("base_url", ""), form.get("username", "")
        keep_key = not key and (integ.app_state(app) or {}).get("has_key")
        if definition.get("auth") == "none" or keep_key:
            ok, msg = integ.update_config(app, base_url, username)
        else:
            ok, msg = integ.set_key(app, base_url, key, username)
        if ok:
            self.back(form)
        else:
            self.error(form, msg)

    def post_integration_toggle(self, form: Form) -> None:
        app = form.get("app", "")
        if st := integ.app_state(app):
            integ.set_enabled(app, not st["enabled"])
        self.back(form)

    def post_integration_test(self, form: Form) -> None:
        app = form.get("app", "")
        if integ.definition_for(app):
            integ.test_connection(app)
        self.back(form)

    def post_integration_remove(self, form: Form) -> None:
        app = form.get("app", "")
        if integ.definition_for(app):
            integ.remove(app)
        self.back(form)

    def post_integration_add(self, form: Form) -> None:
        ok, msg = integ.add_custom(form)
        if ok:
            self.back(form)
        else:
            self.error(form, msg)


def bt_route(name: str, action: str) -> Callable[[Handler, Form], None]:
    def route(handler: Handler, _form: Form) -> None:
        state.request_bt_fix(name, action)
        handler.redirect("/bluetooth")

    return route


ROUTES: dict[str, Callable[[Handler, Form], None]] = {
    "/setup": Handler.post_setup,
    "/reset-token": Handler.post_reset_token,
    "/pair": Handler.post_pair,
    "/docker-toggle": Handler.post_docker_toggle,
    "/bluetooth/apply": bt_route("bt_fix", "apply"),
    "/bluetooth/restore": bt_route("bt_fix", "restore"),
    "/bluetooth/iphone-apply": bt_route("bt_iphone", "apply"),
    "/bluetooth/iphone-restore": bt_route("bt_iphone", "restore"),
    "/integrations/set": Handler.post_integration_set,
    "/integrations/toggle": Handler.post_integration_toggle,
    "/integrations/test": Handler.post_integration_test,
    "/integrations/remove": Handler.post_integration_remove,
    "/integrations/add-custom": Handler.post_integration_add,
}


def main() -> None:
    os.umask(0o077)
    integ.reconcile_permissions()
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
