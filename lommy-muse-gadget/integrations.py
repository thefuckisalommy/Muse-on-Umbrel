#!/usr/bin/env python3
"""API integrations: give Muse keys for the user's other apps, per-app toggles.

Runs in the web UI as ``museui``. Muse's commands run as ``gadget``, which
is in the files' group but owns nothing here:

- Keys live in /data/control/integrations/keys/<app>: mode 0640 while
  enabled (Muse can read), 0600 while disabled (only the UI can). gadget
  can't chmod files it doesn't own or replace files in this directory.
- The registry (base URLs, toggles, last test) is integrations.json, 0640.

Key material never appears in messages or errors.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CONTROL_DIR = Path(os.environ.get("MUSEGADGET_CONTROL_DIR", "/data/control"))
INTEG_DIR = CONTROL_DIR / "integrations"
KEYS_DIR = INTEG_DIR / "keys"
REGISTRY = INTEG_DIR / "integrations.json"
KEY_MODE_ENABLED = 0o640
KEY_MODE_DISABLED = 0o600

Result = tuple[bool, str]
Definition = dict[str, Any]

# Built-in apps. Defaults: auth "bearer", no username, GET test_path.
APPS: dict[str, Definition] = {
    "homeassistant": {
        "label": "Home Assistant",
        "key_label": "Long-lived access token",
        "key_help": "Home Assistant → click your profile → Long-lived access tokens → Create token",
        "test_path": "/api/",
        "example_base_url": "http://homeassistant.local:8123",
    },
    "immich": {
        "label": "Immich",
        "key_label": "API key",
        "key_help": "Immich → Account settings → API keys → New API key",
        "test_path": "/api/server-info",
        "auth": "header",
        "header": "x-api-key",
        "example_base_url": "http://umbrel.local:2283",
    },
    "jellyfin": {
        "label": "Jellyfin",
        "key_label": "API key",
        "key_help": "Jellyfin → Dashboard → API keys → New API key",
        "test_path": "/System/Info",
        "auth": "header",
        "header": "X-Emby-Token",
        "example_base_url": "http://umbrel.local:8096",
    },
    "nextcloud": {
        "label": "Nextcloud",
        "key_label": "App password",
        "key_help": "Nextcloud → Settings → Security → Create new app password",
        "needs_username": True,
        "test_path": "/ocs/v1.php/cloud/capabilities",
        "auth": "basic",
        "extra_headers": {"OCS-APIRequest": "true"},
        "example_base_url": "http://umbrel.local:8080",
    },
    "paperless": {
        "label": "Paperless-ngx",
        "key_label": "API token",
        "key_help": "Paperless-ngx → Profile (top right) → API tokens → Create token",
        "test_path": "/api/documents/",
        "auth": "token",
        "example_base_url": "http://umbrel.local:8000",
    },
    "audiobookshelf": {
        "label": "Audiobookshelf",
        "key_label": "API token",
        "key_help": "Audiobookshelf → Settings → Users → click your user → API tokens → Create",
        "test_path": "/api/libraries",
        "example_base_url": "http://umbrel.local:13378",
    },
    "mealie": {
        "label": "Mealie",
        "key_label": "API token",
        "key_help": "Mealie → click your profile → Manage API tokens → New token",
        "test_path": "/api/app/about",
        "example_base_url": "http://umbrel.local:9000",
    },
    "n8n": {
        "label": "n8n",
        "key_label": "API key",
        "key_help": "n8n → Settings → n8n API → Create an API key",
        "test_path": "/api/v1/workflows",
        "auth": "header",
        "header": "X-N8N-API-KEY",
        "example_base_url": "http://umbrel.local:5678",
    },
    "syncthing": {
        "label": "Syncthing",
        "key_label": "API key",
        "key_help": "Syncthing → Actions → Settings → GUI → API key (or generate one)",
        "test_path": "/rest/system/status",
        "auth": "header",
        "header": "X-API-Key",
        "example_base_url": "http://umbrel.local:8384",
    },
    "sonarr": {
        "label": "Sonarr",
        "key_label": "API key",
        "key_help": "Sonarr → Settings → General → API Key",
        "test_path": "/api/v3/system/status",
        "auth": "header",
        "header": "X-Api-Key",
        "example_base_url": "http://umbrel.local:8989",
    },
    "radarr": {
        "label": "Radarr",
        "key_label": "API key",
        "key_help": "Radarr → Settings → General → API Key",
        "test_path": "/api/v3/system/status",
        "auth": "header",
        "header": "X-Api-Key",
        "example_base_url": "http://umbrel.local:7878",
    },
    "jellyseerr": {
        "label": "Jellyseerr",
        "key_label": "API key",
        "key_help": "Jellyseerr → Settings → General → API key",
        "test_path": "/api/v1/status",
        "auth": "header",
        "header": "X-Api-Key",
        "example_base_url": "http://umbrel.local:5055",
    },
}

AUTH_SCHEMES = ("bearer", "header", "token", "basic", "query", "none")

# Loose minimum lengths, to catch obvious paste mistakes.
KEY_RE = {
    "homeassistant": r".{8,}",
    "immich": r".{8,}",
    "jellyfin": r".{8,}",
    "nextcloud": r".{4,}",
}
# http.client rejects control characters with an error that quotes the value.
NO_CTRL_RE = re.compile(r"[^\x00-\x1f\x7f]*")
HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}")
PARAM_NAME_RE = re.compile(r"[A-Za-z0-9_.~-]{1,64}")


# -- Storage ----------------------------------------------------------------------


def load_registry() -> dict[str, dict[str, Any]]:
    try:
        reg = json.loads(REGISTRY.read_text())
    except (OSError, ValueError):
        return {}
    return reg if isinstance(reg, dict) else {}


def atomic_write(path: Path, text: str, mode: int) -> None:
    """Write via temp file + rename. The setgid dirs give new files group gadget."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, text.encode())
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp.replace(path)


def save_registry(reg: Mapping[str, Any]) -> None:
    atomic_write(REGISTRY, json.dumps(reg, indent=2) + "\n", 0o640)


def update_entry(app: str, **fields: Any) -> dict[str, Any]:
    reg = load_registry()
    entry = reg.setdefault(app, {})
    entry.update(fields)
    save_registry(reg)
    return entry


def key_path(app: str) -> Path:
    return KEYS_DIR / app


def apply_key_mode(app: str, enabled: bool) -> None:
    with contextlib.suppress(OSError):
        key_path(app).chmod(KEY_MODE_ENABLED if enabled else KEY_MODE_DISABLED)


def reconcile_permissions() -> None:
    """Match every key file's mode to its toggle (e.g. after a migration)."""
    reg = load_registry()
    try:
        names = [p.name for p in KEYS_DIR.iterdir() if not p.name.startswith(".")]
    except OSError:
        return
    for name in names:
        apply_key_mode(name, reg.get(name, {}).get("enabled", True))


# -- Definitions and state ----------------------------------------------------------


def definition_for(app: str) -> Definition | None:
    """A built-in app's definition, or one built from a custom registry entry."""
    if app in APPS:
        return APPS[app]
    entry = load_registry().get(app, {})
    if not entry.get("custom"):
        return None
    scheme = entry.get("auth_scheme", "bearer")
    return {
        "label": entry.get("label", app),
        "key_label": "API key / token",
        "key_help": "Custom integration — paste the credential this service expects.",
        "needs_username": scheme == "basic",
        "auth": scheme,
        "header": entry.get("header", "X-Api-Key"),
        "param": entry.get("param", "api_key"),
        "test_path": entry.get("test_path", "/"),
        "example_base_url": entry.get("base_url", ""),
        "custom": True,
    }


def known_apps() -> list[str]:
    reg = load_registry()
    customs = [k for k, v in reg.items() if k.startswith("custom:") and v.get("custom")]
    return [*APPS, *customs]


def app_state(app: str) -> dict[str, Any] | None:
    """Definition merged with stored state, as the UI renders it."""
    definition = definition_for(app)
    if not definition:
        return None
    stored = load_registry().get(app, {})
    if definition.get("auth") == "none":
        has_key = bool(stored.get("base_url"))  # nothing to store but the URL
    else:
        try:
            has_key = key_path(app).stat().st_size > 0
        except OSError:
            has_key = False
    return {
        "app": app,
        "label": definition["label"],
        "key_label": definition["key_label"],
        "key_help": definition["key_help"],
        "needs_username": definition.get("needs_username", False),
        "username_label": "Username",
        "example_base_url": definition.get("example_base_url", "http://umbrel.local"),
        "base_url": stored.get("base_url", ""),
        "username": stored.get("username", ""),
        "enabled": stored.get("enabled", True),
        "has_key": has_key,
        "last_test": stored.get("last_test"),
        "custom": definition.get("custom", False),
    }


def all_states() -> list[dict[str, Any]]:
    return [s for app in known_apps() if (s := app_state(app))]


# -- Validation -------------------------------------------------------------------


def clean_base_url(base_url: str) -> tuple[str, str | None]:
    """Return (url, error)."""
    url = (base_url or "").strip().rstrip("/")
    if " " in url or not NO_CTRL_RE.fullmatch(url):
        return "", "Base URL can't contain spaces or control characters."
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "", "Base URL must start with http:// or https://."
    return url, None


def username_error(username: str) -> str | None:
    if ":" in username or not NO_CTRL_RE.fullmatch(username):
        return "Username can't contain ':' or control characters."
    return None


def valid_key(app: str, key: str) -> bool:
    return bool(NO_CTRL_RE.fullmatch(key) and re.fullmatch(KEY_RE.get(app, r".{4,}"), key))


def redact(message: str, secret: str) -> str:
    if len(secret) >= 4:
        for form in (secret, urllib.parse.quote(secret)):
            message = message.replace(form, "•••")
    return message


def validate_config(definition: Definition, base_url: str, username: str) -> tuple[str, str | None]:
    url, error = clean_base_url(base_url)
    if not error and definition.get("needs_username"):
        error = username_error(username)
    return url, error


# -- Actions ----------------------------------------------------------------------


def set_key(app: str, base_url: str, key: str, username: str = "") -> Result:
    """Store or replace an app's key. A previously disabled app stays disabled."""
    definition = definition_for(app)
    if not definition:
        return False, "Unknown app."
    key, username = (key or "").strip(), (username or "").strip()
    if not valid_key(app, key):
        return False, "That doesn't look like a valid key — check for a paste mistake."
    url, error = validate_config(definition, base_url, username)
    if error:
        return False, error
    try:
        atomic_write(key_path(app), key + "\n", KEY_MODE_DISABLED)  # toggle decides below
    except OSError:
        return False, "Could not save the key."
    fields: dict[str, Any] = {"base_url": url, "has_key": True}
    if definition.get("needs_username"):
        fields["username"] = username
    entry = update_entry(app, **fields)
    entry.setdefault("enabled", True)
    apply_key_mode(app, entry["enabled"])
    return True, "Key saved."


def update_config(app: str, base_url: str, username: str = "") -> Result:
    """Update the base URL / username, keeping the saved key."""
    definition = definition_for(app)
    if not definition:
        return False, "Unknown app."
    username = (username or "").strip()
    url, error = validate_config(definition, base_url, username)
    if error:
        return False, error
    fields: dict[str, Any] = {"base_url": url}
    if definition.get("needs_username"):
        fields["username"] = username
    update_entry(app, **fields)
    return True, "Saved."


def set_enabled(app: str, enabled: bool) -> Result:
    if not definition_for(app):
        return False, "Unknown app."
    update_entry(app, enabled=enabled)
    apply_key_mode(app, enabled)  # the real enforcement
    return True, "Enabled." if enabled else "Disabled."


def remove(app: str) -> Result:
    if not definition_for(app):
        return False, "Unknown app."
    key_path(app).unlink(missing_ok=True)
    reg = load_registry()
    reg.pop(app, None)
    save_registry(reg)
    return True, "Removed."


def add_custom(form: Mapping[str, str]) -> Result:
    """Add a custom integration from the UI form's fields."""
    label = form.get("label", "").strip()
    scheme = form.get("auth_scheme", "bearer")
    header = form.get("header", "").strip() or "X-Api-Key"
    param = form.get("param", "").strip() or "api_key"
    test_path = form.get("test_path", "").strip() or "/"
    if not test_path.startswith("/"):
        test_path = "/" + test_path

    if not label:
        return False, "Give the integration a name."
    if len(label) > 60 or not NO_CTRL_RE.fullmatch(label):
        return False, "Keep the name under 60 characters, without control characters."
    if scheme not in AUTH_SCHEMES:
        return False, "Unknown auth type."
    if scheme == "header" and not HEADER_NAME_RE.fullmatch(header):
        return False, "That isn't a valid HTTP header name."
    if scheme == "query" and not PARAM_NAME_RE.fullmatch(param):
        return False, "Use letters, digits, '_', '-', '.' or '~' for the parameter name."
    if " " in test_path or not NO_CTRL_RE.fullmatch(test_path):
        return False, "The test path can't contain spaces or control characters."
    slug = "custom:" + re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    if slug == "custom:":
        return False, "That name doesn't make a usable id."
    reg = load_registry()
    if slug in reg:
        return False, "An integration with that name already exists."

    reg[slug] = {
        "custom": True,
        "label": label,
        "base_url": "",
        "auth_scheme": scheme,
        "header": header,
        "param": param,
        "test_path": test_path,
        "enabled": True,
    }
    save_registry(reg)
    key, base_url = form.get("key", ""), form.get("base_url", "")
    username = form.get("username", "")
    if scheme == "none" or not key.strip():
        ok, msg = update_config(slug, base_url, username)
    else:
        ok, msg = set_key(slug, base_url, key, username)
    if not ok:
        remove(slug)  # roll back the entry just created
    return ok, msg


# -- Connection test ------------------------------------------------------------


def auth_headers(definition: Definition, key: str, username: str = "") -> dict[str, str]:
    """Auth headers for a definition ("query" puts the key in the URL instead)."""
    match definition.get("auth", "bearer"):
        case "bearer":
            return {"Authorization": f"Bearer {key}"}
        case "header":
            return {definition.get("header", "X-Api-Key"): key}
        case "token":
            return {"Authorization": f"Token {key}"}
        case "basic":
            creds = base64.b64encode(f"{username}:{key}".encode()).decode()
            return {"Authorization": f"Basic {creds}"}
    return {}


def test_url(definition: Definition, base_url: str, key: str) -> str:
    url = base_url + definition.get("test_path", "/")
    if definition.get("auth") == "query":
        sep = "&" if "?" in url else "?"
        param = urllib.parse.quote(definition.get("param", "api_key"))
        url = f"{url}{sep}{param}={urllib.parse.quote(key)}"
    return url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib would resend the key to the new location."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None  # urllib then raises HTTPError for the 3xx


NO_REDIRECT_OPENER = urllib.request.build_opener(NoRedirect)


def probe(definition: Definition, state: Mapping[str, Any], key: str) -> Result:
    url = test_url(definition, state["base_url"], key)
    headers = auth_headers(definition, key, state["username"])
    headers.update(definition.get("extra_headers", {}))
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with NO_REDIRECT_OPENER.open(req, timeout=10) as resp:
            if 200 <= resp.status < 300:
                return True, f"OK (HTTP {resp.status})"
            return False, f"Unexpected HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            where = urllib.parse.urlsplit(e.headers.get("Location") or "")
            target = f" to {where.scheme}://{where.netloc}{where.path}" if where.netloc else ""
            return False, (
                f"HTTP {e.code} redirect{target} — not followed. "
                "Use the final address as the base URL."
            )
        return False, f"HTTP {e.code} — the key was rejected or the path is wrong."
    except urllib.error.URLError as e:
        return False, f"Could not reach {state['base_url']}: {e.reason}."
    except Exception as e:  # noqa: BLE001 - reported to the user, never raised
        return False, f"Connection failed: {e}."


def test_connection(app: str) -> Result:
    """Probe the app's API with the stored key and record the outcome."""
    definition, state = definition_for(app), app_state(app)
    if not definition or not state:
        return False, "Unknown app."
    if not state["has_key"]:
        return False, "No key saved yet."
    if not state["enabled"]:
        return False, "This integration is disabled."
    if not state["base_url"]:
        return False, "No base URL saved yet."
    key = ""
    if definition.get("auth") != "none":
        try:
            key = key_path(app).read_text().strip()
        except OSError:
            return False, "Could not read the saved key."
    ok, msg = probe(definition, state, key)
    msg = redact(msg, key)
    update_entry(app, last_test={"ok": ok, "at": int(time.time()), "message": msg})
    return ok, msg
