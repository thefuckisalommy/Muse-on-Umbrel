"""HTML for the web UI. Every function returns markup; nothing here has side effects."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from html import escape
from typing import Any

import integrations as integ
import ui_state as state

PAGES = ("home", "permissions", "integrations", "bluetooth")
NAV = (
    ("home", "/", "Home"),
    ("bluetooth", "/bluetooth", "Bluetooth"),
    ("permissions", "/?page=permissions", "Permissions"),
    ("integrations", "/?page=integrations", "Integrations"),
)
CHECK = "&#10003;"
INPUT_ATTRS = 'autocapitalize="off" spellcheck="false"'


@dataclass
class View:
    body: str
    refresh: int | None = None  # seconds; for pages waiting on the supervisor


def safe_page(value: str) -> str:
    return value if value in PAGES else "home"


def page_url(page: str) -> str:
    return {key: url for key, url, _ in NAV}[safe_page(page)]


def js_string(value: str) -> str:
    """A JS string literal that is safe inside an HTML attribute."""
    return escape(json.dumps(value), quote=True)


def clock(timestamp: float) -> str:
    return time.strftime("%H:%M", time.localtime(timestamp))


def card(inner: str, cls: str = "card") -> str:
    return f'<div class="{cls}">{inner}</div>'


def text_input(name: str, placeholder: str, value: str = "", *, secret: bool = False) -> str:
    kind = "password" if secret else "text"
    extra = ' autocomplete="off"' if secret else f' value="{escape(value)}"'
    return (
        f'<input type="{kind}" name="{name}" placeholder="{escape(placeholder)}"{extra} '
        f"{INPUT_ATTRS}>"
    )


def hidden(**fields: str) -> str:
    return "".join(
        f'<input type="hidden" name="{name}" value="{escape(value)}">'
        for name, value in fields.items()
    )


def post_button(
    action: str,
    label: str,
    *,
    page: str = "",
    confirm: str = "",
    danger: bool = False,
    inline: bool = False,
    **fields: str,
) -> str:
    attrs = ' style="display:inline"' if inline else ""
    if confirm:
        attrs += f' onsubmit="return confirm({js_string(confirm)})"'
    cls = ' class="danger"' if danger else ""
    page_field = hidden(page=page) if page else ""
    return (
        f'<form method="post" action="{action}"{attrs}>{page_field}{hidden(**fields)}'
        f'<button type="submit"{cls}>{label}</button></form>'
    )


def outcome(result: dict[str, Any] | None) -> str:
    """'done'/'failed' plus the message of a supervisor result."""
    if not result:
        return ""
    ok = result.get("ok")
    return (
        f'<b class="{"ok" if ok else "no"}">{"done" if ok else "failed"}</b> — '
        f"{escape(str(result.get('message', '')))} "
        f'<span class="small">({clock(result.get("at", 0))})</span>'
    )


# -- Shell --------------------------------------------------------------------

CSS = """
body { font-family: system-ui, sans-serif; max-width: 38rem; margin: 2rem auto;
       padding: 0 1rem; color: #eee; background: #111; line-height: 1.5; }
.ok { color: #4ade80; } .no { color: #f87171; } .warn { color: #fbbf24; }
code { background: #222; padding: 0.15rem 0.4rem; border-radius: 4px; word-break: break-all; }
code.bigname { font-size: 1.35rem; font-weight: bold; padding: 0.4rem 0.8rem;
               display: inline-block; margin: 0.3rem 0; }
.card { background: #1a1a1a; border: 1px solid #333; border-radius: 8px;
        padding: 1rem 1.2rem; margin: 1rem 0; }
input[type=password], input[type=text], select {
        width: 100%; box-sizing: border-box; padding: 0.6rem; font-size: 1rem;
        border-radius: 6px; border: 1px solid #444; background: #222; color: #eee;
        margin: 0.5rem 0; }
.app { border-top: 1px solid #333; padding: 0.8rem 0; }
.app:first-of-type { border-top: 0; }
details.app summary { cursor: pointer; font-size: 1.1rem; font-weight: bold; padding: 0.2rem 0; }
details.app form { margin: 0.3rem 0; }
button { padding: 0.6rem 1.2rem; font-size: 1rem; border-radius: 6px; border: 0;
         background: #4f46e5; color: #fff; cursor: pointer; }
button:hover { background: #4338ca; }
button.danger { background: #7f1d1d; } button.danger:hover { background: #991b1b; }
pre { background: #222; padding: 0.8rem; border-radius: 6px; overflow-x: auto; }
.small { color: #999; font-size: 0.9rem; }
.alert { border: 2px solid #f59e0b; background: #2a1f0d; }
.alert h2 { color: #fbbf24; margin-top: 0; }
.alert button { background: #b45309; font-weight: bold; }
.appbar { position: sticky; top: 0; z-index: 50; display: flex; align-items: center;
          justify-content: space-between; background: #111; padding: 0.7rem 0;
          border-bottom: 1px solid #333; }
.appbar-title { font-size: 1.25rem; font-weight: bold; }
.burger { position: relative; }
.burger summary { list-style: none; cursor: pointer; font-size: 1.35rem; color: #eee;
                  padding: 0.35rem 0.55rem; border-radius: 6px; line-height: 1; }
.burger summary::-webkit-details-marker { display: none; }
.burger summary:hover { background: #222; }
.burger nav { position: absolute; right: 0; top: calc(100% + 0.35rem); min-width: 12rem;
              background: #1c1c1c; border: 1px solid #444; border-radius: 8px;
              box-shadow: 0 10px 28px rgba(0,0,0,.55); overflow: hidden; z-index: 60; }
.burger nav a { display: block; padding: 0.75rem 1.1rem; color: #eee;
                text-decoration: none; font-size: 1rem; }
.burger nav a:hover { background: #2b2b2b; }
.burger nav a.active { color: #4ade80; font-weight: bold; }
"""


def shell(body: str, *, page: str, host: str, refresh: int | None = None) -> str:
    """Wrap a page body in the app chrome (header + menu)."""
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    links = "".join(
        f'<a href="{url}" class="{"active" if key == page else ""}">{label}</a>'
        for key, url, label in NAV
    )
    exit_url = f"//{escape(host)}/"
    return f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Muse Gadget</title><style>{CSS}</style>{meta}</head><body>
<header class="appbar"><span class="appbar-title">Muse Gadget</span>
<details class="burger"><summary title="Menu">&#9776;</summary>
<nav>{links}<a href="{exit_url}">Exit App</a></nav></details></header>
{body}
</body></html>"""


def message(text: str, back: str) -> str:
    return card(f'<p class="no">{escape(text)}</p><p><a href="{back}">Back</a></p>')


# -- Setup --------------------------------------------------------------------

BAD_TOKEN = (
    '<p class="no">That doesn\'t look like a token — it should start with '
    "<code>mgst_</code> followed by 43 characters. Copy it again from gadgets.muse.ai.</p>"
)


def setup_form(error: str = "") -> str:
    return card(f"""<h2>First, add your SDK token</h2>
<p>Get one at <b>gadgets.muse.ai</b> (Account &rarr; SDK tokens), then paste it here.
The gadget connects within seconds — no terminal needed.</p>
{error}
<form method="post" action="/setup">
{text_input("token", "mgst_…", secret=True)}
<button type="submit">Save token</button>
</form>
<p class="small">Stored only on this device, never shown again.</p>""")


# -- Home ---------------------------------------------------------------------

BT_NO_ADAPTER = card(
    """<h2>&#9888; No Bluetooth adapter found</h2>
<p>The Muse app pairs with this gadget over <b>Bluetooth LE</b>, and this Umbrel
doesn't have a Bluetooth adapter the system can see. Raspberry Pis have one built
in; many mini PCs, servers and virtual machines don't.</p>
<ul>
<li>Plug in a <b>USB Bluetooth adapter</b> (Bluetooth 4.0 or later, any adapter
Linux supports) and reload this page.</li>
<li>Running Umbrel in a VM? Pass the host's Bluetooth adapter (or a USB one)
through to the VM.</li>
</ul>
<p class="small">Everything else in the app works without Bluetooth; it is only
needed once, to pair.</p>""",
    "card alert",
)

BT_NO_BLUEZ = """<h2>&#9888; The host's Bluetooth service isn't running</h2>
<p>A Bluetooth adapter is present ({adapters}), but BlueZ &mdash; the Linux
Bluetooth service this app pairs through &mdash; isn't running on the Umbrel
host. On the host (via SSH):</p>
<pre>sudo systemctl enable --now bluetooth</pre>
<p class="small">If that reports that <code>bluetooth.service</code> doesn't exist,
BlueZ isn't installed on this host. On Umbrel installed on top of Debian or Ubuntu:
<code>sudo apt install bluez</code>, then run the command above.</p>"""

BT_MTU_NEEDED = card(
    """<h2>&#9888; Pairing will not work yet</h2>
<p>Your Umbrel host's Bluetooth needs a one-line tweak (<code>ExchangeMTU = 256</code>)
before the Muse app can pair over Bluetooth LE. <b>Without it, pairing fails.</b></p>
<form method="get" action="/bluetooth">
<button type="submit">Review &amp; apply the fix</button></form>""",
    "card alert",
)

APPLYING = (
    '<p><b class="warn">Applying the {what}&hellip;</b> this takes about 20 seconds; '
    "this page refreshes automatically.</p>"
)


def bluetooth_status() -> tuple[str, str, int | None]:
    """(banner, status lines, refresh) describing the host's Bluetooth setup."""
    hw = state.bt_hardware()
    mtu = state.mtu_status()
    fix = state.bt_fix_state()
    iphone = state.bt_iphone_state()
    refresh = 5 if fix["pending"] or iphone["pending"] else None

    adapters = hw["adapters"]
    names = escape(", ".join(adapters or []))
    if adapters == []:
        hw_banner = BT_NO_ADAPTER
        lines = '<p>Bluetooth adapter: <b class="no">none found</b></p>'
    elif adapters and hw["bluez"] is False:
        hw_banner = card(BT_NO_BLUEZ.format(adapters=names), "card alert")
        lines = (
            '<p>Bluetooth: <b class="no">service not running</b> '
            f'<span class="small">(adapter {names})</span></p>'
        )
    else:
        hw_banner = ""
        lines = f'<p>Bluetooth adapter: <b class="ok">{names} {CHECK}</b></p>' if adapters else ""

    last = (
        card(
            f"<p>Bluetooth fix ({escape(str(fix['result'].get('action', '')))}): "
            f"{outcome(fix['result'])}</p>"
        )
        if fix["result"]
        else ""
    )
    banner = ""
    if fix["pending"]:
        banner = card(APPLYING.format(what="Bluetooth fix"))
    elif mtu is False:
        banner = BT_MTU_NEEDED + last
    elif mtu is True and fix["has_backup"]:
        lines += (
            f'<p>Host Bluetooth fix: <b class="ok">applied {CHECK}</b> '
            '<span class="small">(original config backed up)</span></p>'
            + post_button(
                "/bluetooth/restore",
                "Restore original Bluetooth config",
                danger=True,
                confirm="Restore the original Bluetooth config and restart the bluetooth "
                "service? Pairing from Android will stop working until the fix is re-applied.",
            )
            + last
        )
    elif mtu is True:
        lines += (
            f'<p class="small">Host Bluetooth MTU: <b class="ok">256 {CHECK}</b> '
            "(set manually on the host)</p>"
        )
    if hw_banner:  # no adapter / no BlueZ: the MTU tweak can't help yet
        banner = hw_banner + ("" if fix["pending"] else last)

    if iphone["pending"]:
        lines += APPLYING.format(what="iPhone fix")
    elif iphone["applied"]:
        lines += (
            f'<p>iPhone fix: <b class="ok">applied {CHECK}</b> '
            '<span class="small">(bluetoothd runs without the battery plugin)</span></p>'
        )
    else:
        lines += (
            '<p>iPhone fix: <span class="small">not applied</span> &mdash; '
            '<a href="/bluetooth">set up</a> '
            '<span class="small">(only needed when pairing from an iPhone)</span></p>'
        )
    return banner, lines, refresh


def pair_section(page: str, ble_name: str) -> tuple[str, int | None]:
    remaining = state.pair_window_remaining()
    alive = state.pair_process_running()
    if state.pair_request_pending():
        return (
            '<p><b class="warn">Opening the pairing window&hellip;</b> this page '
            "refreshes automatically.</p>",
            3,
        )
    if remaining > 0 and alive:
        until = clock(time.time() + remaining)
        return (
            f'<p><b class="ok">Pairing is open until {until}.</b></p>'
            "<p>On your phone: Muse app &rarr; Settings &rarr; Devices (Developer mode ON) "
            "&rarr; Add Device &rarr; choose</p>"
            f'<p><code class="bigname">{escape(ble_name)}</code></p>'
        ), None
    if remaining > 0:
        log = escape("\n".join(state.pair_log_tail()) or "(no output)")
        return (
            '<p><b class="no">The pairing window didn\'t stay open.</b> '
            f"The Bluetooth setup process exited right away. Last output:</p><pre>{log}</pre>"
            "<p>Tap below to try again.</p>" + post_button("/pair", "Retry pairing", page=page)
        ), None
    return (
        "<p>Pairing is closed. Open a 10-minute window, then add the device in the Muse "
        "app (Settings &rarr; Devices, Developer mode ON).</p>"
        + post_button("/pair", "Start pairing", page=page)
    ), None


def home(page: str = "home") -> View:
    paired = bool(state.device_info().get("paired"))
    ident = state.identity() or {}
    ble_name = ident.get("ble_name", "—")
    running = state.daemon_running()
    from_env = state.token_source() == "env"

    banner, bt_lines, bt_refresh = bluetooth_status()
    pairing, pair_refresh = pair_section(page, ble_name)
    if paired:
        pairing = f'<p><b class="ok">{CHECK} Paired with the Muse app.</b></p>{pairing}'

    token_how = "via token.env" if from_env else "saved in the app"
    status = card(f"""<p>SDK token: <b class="ok">{token_how}</b></p>
<p>Daemon: <b class="{"ok" if running else "warn"}">{"running" if running else "starting…"}</b></p>
<p>Paired: <b class="{"ok" if paired else "no"}">{"yes" if paired else "no"}</b></p>
<p>BLE name: <code>{escape(ble_name)}</code></p>
<p>Node ID: <code>{escape(ident.get("node_id", "—"))}</code></p>
{bt_lines}""")

    if from_env:
        token_card = card(
            '<p class="small">The SDK token comes from <code>token.env</code> in the app\'s '
            "data folder on the Umbrel host. To change or remove it, edit that file and "
            "restart the app.</p>"
        )
    else:
        token_card = card(
            post_button(
                "/reset-token",
                "Remove saved token",
                page=page,
                danger=True,
                confirm="Remove the saved token? The gadget disconnects until you enter a new one.",
            )
        )
    body = banner + status + card(f"<h2>Pair with the Muse app</h2>{pairing}") + token_card
    return View(body, pair_refresh or bt_refresh)


# -- Permissions --------------------------------------------------------------

DOCKER_EXPLAINER = """
<p class="small"><b>Can:</b> list, inspect, stop, start and restart your other apps&apos;
containers; read their logs; run commands inside them; install or remove Umbrel apps;
launch new containers. Inspecting a container reveals its configuration and environment
variables &mdash; where apps keep secrets like API keys and database passwords. A
privileged container is effectively full access to the Umbrel host itself.</p>
<p class="small"><b>Can&apos;t:</b> anything needing you in person &mdash; entering
passwords, tapping 2FA approvals on your phone &mdash; or reach into your other devices
like your phone or laptop. Muse only acts when you ask it to in chat.</p>
<p class="small"><b>Privacy:</b> when you ask Muse to look at an app, that app&apos;s logs
and settings pass through the chat. Logs can hold personal details (file names, media
titles, activity); inspecting can surface an app&apos;s secrets. The per-app key toggles
on the Integrations page do not limit this &mdash; Docker access can read those key files
regardless. Turning this off unplugs Docker within seconds; none of the above is possible
until you turn it back on.</p>"""


def permissions(page: str = "permissions") -> View:
    docker = state.docker_access_state()
    if docker["pending"]:
        inner = (
            '<p>Full Docker access: <b class="warn">changing&hellip;</b> the app&apos;s '
            "processes are restarting; this takes a few seconds.</p>"
        )
        return View(card(f"<h2>What Muse can do on this device</h2>{inner}"), 5)
    on = docker["enabled"]
    inner = (
        f'<p>Full Docker access: <b class="{"ok" if on else "no"}">'
        f"{'enabled' if on else 'disabled'}</b></p>{DOCKER_EXPLAINER}"
        + post_button("/docker-toggle", f"{'Disable' if on else 'Enable'} Docker access", page=page)
    )
    if docker["result"]:
        inner += f'<p class="small">{escape(str(docker["result"].get("message", "")))}</p>'
    return View(card(f"<h2>What Muse can do on this device</h2>{inner}"))


# -- Integrations ---------------------------------------------------------------

CUSTOM_FORM = f"""<details class="app"><summary>Add a custom integration</summary>
<p class="small">For any other app or service with an HTTP API: give it a name, tell Muse
how to authenticate, and it appears above with the same toggle, test and remove controls.</p>
<form method="post" action="/integrations/add-custom">
{{page_field}}
{text_input("label", "Name, e.g. My Service")}
{text_input("base_url", "Base URL, e.g. http://umbrel.local:8080")}
<select name="auth_scheme">
<option value="bearer">Bearer token (Authorization: Bearer)</option>
<option value="header">Custom header</option>
<option value="token">Token (Authorization: Token)</option>
<option value="basic">Username + password (Basic)</option>
<option value="query">Query parameter (?api_key=…)</option>
<option value="none">No authentication</option>
</select>
{text_input("header", "Header name (for Custom header), e.g. X-Api-Key")}
{text_input("param", "Parameter name (for Query parameter), e.g. api_key")}
{text_input("username", "Username (for Basic only)")}
{text_input("test_path", "Test path, e.g. /api/health (default /)")}
{text_input("key", "API key / token (blank if none needed)", secret=True)}
<button type="submit">Add custom integration</button></form></details>"""


def integration_block(st: dict[str, Any], page: str) -> str:
    app, label = st["app"], st["label"]
    last = st.get("last_test") or {}
    if not st["has_key"]:
        badge = '<b class="no">not set up</b>'
    elif not st["enabled"]:
        badge = '<b class="no">disabled</b>'
    elif last.get("ok"):
        badge = '<b class="ok">connected</b>'
    else:
        badge = '<b class="warn">key saved</b>'

    parts = [f'<details class="app"><summary>{escape(label)} — {badge}</summary>']
    if last:
        cls = "ok" if last.get("ok") else "no"
        parts.append(
            f'<p class="small">Last test ({clock(last.get("at", 0))}): '
            f'<b class="{cls}">{escape(str(last.get("message", "")))}</b></p>'
        )
    keep = " — leave blank to keep the saved one" if st["has_key"] else ""
    fields = [text_input("base_url", f"Base URL, e.g. {st['example_base_url']}", st["base_url"])]
    if st["needs_username"]:
        fields.append(text_input("username", st["username_label"], st["username"]))
    fields.append(text_input("key", st["key_label"] + keep, secret=True))
    parts.append(
        f'<form method="post" action="/integrations/set">{hidden(page=page, app=app)}'
        f'{"".join(fields)}<button type="submit">Save</button></form>'
    )
    parts.append(
        post_button(
            "/integrations/toggle",
            "Disable" if st["enabled"] else "Enable",
            page=page,
            inline=True,
            app=app,
        )
    )
    if st["has_key"]:
        parts.append(
            post_button("/integrations/test", "Test connection", page=page, inline=True, app=app)
        )
        parts.append(
            post_button(
                "/integrations/remove",
                "Remove",
                page=page,
                inline=True,
                danger=True,
                app=app,
                confirm=f"Remove the saved {label} key? Muse will lose API access to it.",
            )
        )
    parts.append(f'<p class="small">{escape(st["key_help"])}</p></details>')
    return "\n".join(parts)


def integrations(page: str = "integrations") -> View:
    blocks = [integration_block(st, page) for st in integ.all_states()]
    blocks.append(CUSTOM_FORM.format(page_field=hidden(page=page)))
    intro = (
        '<p class="small">Give Muse API access to your other Umbrel apps. Keys are stored '
        "only on this device and never shown again. Turning an app off makes its key "
        "unreadable, so Muse cannot use it until you turn it back on.</p>"
    )
    return View(card("<h2>App integrations</h2>" + intro + "\n".join(blocks)))


# -- Bluetooth --------------------------------------------------------------------

MTU_CONFIRM = """<h2>Apply the Bluetooth fix</h2>
<p>This will change <b>one setting</b> on the Umbrel host:</p>
<ol>
<li>Back up <code>/etc/bluetooth/main.conf</code> (kept on the device, restorable below).</li>
<li>Set <code>ExchangeMTU = 256</code> under <code>[GATT]</code> — a minimal edit; comments
and everything else are left alone.</li>
<li>Restart the host's <code>bluetooth</code> service so it takes effect (Bluetooth drops
for a few seconds).</li>
</ol>
<p class="small">This only lowers the Bluetooth LE packet-size ceiling from 517 to 256
bytes. It does not affect classic Bluetooth audio, Wi-Fi, or any other app's settings,
and it is fully reversible.</p>
<p class="small">Current <code>main.conf</code> Bluetooth setting:</p><pre>{preview}</pre>
<form method="post" action="/bluetooth/apply">
<button type="submit">Apply the fix</button>
<a href="/" style="margin-left:1rem;color:#999;">Cancel</a>
</form>
<details><summary>Prefer to do it manually?</summary>
<pre>ssh umbrel@umbrel.local
# add under [GATT] in /etc/bluetooth/main.conf:
#   ExchangeMTU = 256
sudo systemctl restart bluetooth</pre>
</details>"""

IPHONE_CONFIRM = """<h2>Pairing from an iPhone?</h2>
<p>BlueZ's battery plugin tries to read your iPhone's battery level, which iPhones only
answer over a bonded link. The gadget refuses to bond, so iOS drops the pairing. The fix
restarts the host's bluetooth service without the battery plugin.</p>
<p>This writes <b>one file</b> on the Umbrel host:</p>
<ol>
<li>Create <code>/etc/systemd/system/bluetooth.service.d/zz-musegadget.conf</code> — a
drop-in that re-runs bluetoothd with <code>--noplugin=battery</code> (the current start
command is preserved, the flag is appended).</li>
<li>Reload systemd and restart the host's <code>bluetooth</code> service (Bluetooth drops
for a few seconds).</li>
</ol>
<p class="small">Nothing else changes, and removing the file restores the original
behavior. Android pairing doesn't need this.</p>
{status}"""


def bluetooth() -> View:
    iphone = state.bt_iphone_state()
    if iphone["pending"]:
        status, refresh = APPLYING.format(what="iPhone fix"), 5
    else:
        refresh = None
        if iphone["applied"]:
            status = (
                f'<p>iPhone fix: <b class="ok">applied {CHECK}</b> '
                '<span class="small">(bluetoothd runs without the battery plugin)</span></p>'
                + post_button(
                    "/bluetooth/iphone-restore",
                    "Remove iPhone fix",
                    danger=True,
                    confirm="Remove the iPhone fix and restart the bluetooth service? "
                    "Pairing from iPhone will stop working until it is re-applied.",
                )
            )
        else:
            status = '<p>iPhone fix: <b class="no">not applied</b></p>' + post_button(
                "/bluetooth/iphone-apply", "Apply iPhone fix"
            )
        if iphone["result"]:
            status += f'<p class="small">Last run: {outcome(iphone["result"])}</p>'
    body = card(MTU_CONFIRM.format(preview=escape(state.gatt_preview())))
    body += card(IPHONE_CONFIRM.format(status=status))
    return View(body, refresh)
