#!/usr/bin/env python3
"""Status page + first-run setup wizard for the Muse Gadget Umbrel app.

Served on port 8756 behind Umbrel's app proxy (so it requires the Umbrel
login). Runs as the unprivileged 'museui' user — deliberately NOT as
'gadget', the account Muse's shell commands run as, so Muse cannot change
its own permissions (Docker access, integration toggles, the SDK token).

- No SDK token yet: shows a setup form. Submitting stores the token in
  /data/control/ui/sdk_token (mode 600); the entrypoint supervisor notices
  within seconds and starts the musegadget daemon with it.
- Token present: shows daemon/pairing state, a "Start pairing" button
  (the root supervisor runs `musegadget pair` as gadget for a 10-minute
  window, like the CLI), and a Bluetooth MTU advisory read from the host's
  /etc/bluetooth, which is mounted at /host-bluetooth.

Privileged actions are requests: this process drops a file into
/data/control/ui and the root supervisor acts on it, writing the outcome
to /data/control/sys (root-owned, readable by this user).

Requests from other processes inside this container (i.e. from Muse's
shell commands) and cross-site browser requests are refused.
"""

import html
import ipaddress
import json
import os
import re
import socket
import struct
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import integrations as integ

CONTROL_DIR = Path(os.environ.get("MUSEGADGET_CONTROL_DIR", "/data/control"))
UI_DIR = CONTROL_DIR / "ui"    # ours (museui, 0700): token + requests
SYS_DIR = CONTROL_DIR / "sys"  # root's, readable by us: results + state
PORT = int(os.environ.get("STATUS_PORT", "8756"))
TOKEN_FILE = UI_DIR / "sdk_token"
PAIR_REQUEST = UI_DIR / "pair.request"
PAIR_UNTIL_FILE = SYS_DIR / "pair_until"
PAIR_PID_FILE = SYS_DIR / "pair.pid"
PAIR_LOG_FILE = SYS_DIR / "pair.log"
DEVICE_FILE = SYS_DIR / "device.json"
HOST_BT_CONF = Path("/host-bluetooth/main.conf")
BT_FIX_REQUEST = UI_DIR / "bt_fix.request"
BT_FIX_RESULT = SYS_DIR / "bt_fix.result"
BT_BACKUP = SYS_DIR / "main.conf.bak"
BT_IPHONE_REQUEST = UI_DIR / "bt_iphone.request"
BT_IPHONE_RESULT = SYS_DIR / "bt_iphone.result"
BT_IPHONE_DROPIN = Path("/host-systemd/bluetooth.service.d/zz-musegadget.conf")
DOCKER_ENABLED_FILE = SYS_DIR / "docker_enabled"
DOCKER_ACCESS_REQUEST = UI_DIR / "docker_access.request"
DOCKER_ACCESS_RESULT = SYS_DIR / "docker_access.result"
PAIR_WINDOW_S = 600
MAX_POST_BYTES = 4096
PAGES = ("home", "permissions", "integrations", "bluetooth")

# Same check the SDK applies (musegadget.config): mgst_ + 43 base64url
# characters. A looser check would let a typo through and leave the
# daemon crash-looping on a token it rejects.
TOKEN_RE = re.compile(r"mgst_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")


def token_source():
    """'env' (token.env pre-seed), 'file' (setup wizard), or None."""
    if os.environ.get("MUSEGADGET_TOKEN_FROM_ENV") == "1":
        return "env"
    try:
        if TOKEN_FILE.stat().st_size > 0:
            return "file"
    except OSError:
        pass
    return None


def write_request(path, value):
    """Drop a request for the root supervisor (atomically, so it never
    reads a half-written file)."""
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(value + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def daemon_running():
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
        except OSError:
            continue
        if "musegadget" in cmd and " run" in cmd:
            return True
    return False


def pair_window_remaining():
    try:
        until = int(PAIR_UNTIL_FILE.read_text().strip())
    except (OSError, ValueError):
        return 0
    return max(0, until - int(time.time()))


def pair_process_running():
    """Is the background `musegadget pair` process actually alive?"""
    try:
        pid = int(PAIR_PID_FILE.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
    except OSError:
        return False
    return "musegadget" in cmd and "pair" in cmd


def pair_log_tail(n=25):
    try:
        lines = PAIR_LOG_FILE.read_text(errors="replace").splitlines()
    except OSError:
        return []
    return lines[-n:]


def device_info():
    """{"mac": ..., "paired": bool} as published by the root supervisor
    (the SDK keeps identity.json/pairing.json readable only by gadget)."""
    try:
        info = json.loads(DEVICE_FILE.read_text())
        return info if isinstance(info, dict) else {}
    except Exception:
        return {}


def identity_info():
    """Derive the BLE name and node ID from the stored MAC.

    identity.json only stores {"mac": ...}; the display names are derived
    the same way the SDK does: the node id and BLE name end in the same
    six hex digits.
    """
    mac = str(device_info().get("mac", ""))
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", mac or ""):
        return None
    suffix = mac.replace(":", "")[-6:]
    return {"ble_name": "MuseGadget" + suffix.upper(), "node_id": "homelink-" + suffix}


_BT_CACHE = {"at": 0.0, "value": None}


def bt_hardware_status():
    """What the host offers for Bluetooth LE pairing, on any Umbrel
    (Raspberry Pi, Umbrel Home, x86 mini PC, VM):

    {"adapters": [...] or None (unknown), "bluez": True/False/None}

    Adapters come from /sys/class/bluetooth, which is not namespaced, so
    the container sees the host's. BlueZ is "running" when bluetoothd owns
    org.bluez on the host's system bus. Cached for a few seconds."""
    now = time.monotonic()
    if _BT_CACHE["value"] is not None and now - _BT_CACHE["at"] < 10:
        return _BT_CACHE["value"]
    try:
        adapters = sorted(n for n in os.listdir("/sys/class/bluetooth")
                          if re.fullmatch(r"hci\d+", n))
    except FileNotFoundError:
        # The kernel creates this class only once a Bluetooth controller
        # (or the bluetooth module) is present.
        adapters = [] if os.path.isdir("/sys/class") else None
    except OSError:
        adapters = None
    try:
        import dbus

        bluez = bool(dbus.SystemBus().name_has_owner("org.bluez"))
    except Exception:  # noqa: BLE001 - no bus / no bindings: unknown
        bluez = None
    value = {"adapters": adapters, "bluez": bluez}
    _BT_CACHE.update(at=now, value=value)
    return value


def mtu_status():
    """None = host bluetooth config not visible, True = MTU capped at 256,
    False = not capped (Android pairing will fail)."""
    try:
        text = HOST_BT_CONF.read_text()
    except FileNotFoundError:
        # Some hosts ship BlueZ without a main.conf; the fix creates one.
        return False if HOST_BT_CONF.parent.is_dir() else None
    except OSError:
        return None
    in_gatt = False
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        sec = re.match(r"\[\s*(.+?)\s*\]", s)
        if sec:
            in_gatt = sec.group(1).upper() == "GATT"
            continue
        # BlueZ only honours ExchangeMTU inside [GATT].
        m = re.match(r"(?i)ExchangeMTU\s*=\s*(\d+)", s)
        if in_gatt and m:
            return int(m.group(1)) <= 256
    return False


def bt_fix_state():
    """Snapshot of the one-tap Bluetooth fix: whether the MTU cap is
    applied, whether a backup exists (restore possible), whether a
    request is pending, and the latest result."""
    try:
        pending = BT_FIX_REQUEST.exists()
    except OSError:
        pending = False
    try:
        has_backup = BT_BACKUP.exists()
    except OSError:
        has_backup = False
    result = None
    try:
        result = json.loads(BT_FIX_RESULT.read_text())
    except Exception:
        result = None
    return {"pending": pending, "has_backup": has_backup, "result": result}


def request_bt_fix(action):
    """Drop a request file for the root entrypoint to pick up. The web UI
    runs as the unprivileged gadget user and cannot touch the host's
    /etc/bluetooth itself."""
    if action not in ("apply", "restore"):
        return
    try:
        if BT_FIX_REQUEST.exists():
            return  # one already pending; don't stack them
        write_request(BT_FIX_REQUEST, action)
        try:
            BT_FIX_RESULT.unlink()  # clear the previous outcome
        except OSError:
            pass
    except OSError:
        pass


def bt_iphone_state():
    """Snapshot of the one-tap iPhone pairing fix: whether the systemd
    drop-in is present, whether a request is pending, and the latest
    result."""
    try:
        applied = BT_IPHONE_DROPIN.exists()
    except OSError:
        applied = False
    try:
        pending = BT_IPHONE_REQUEST.exists()
    except OSError:
        pending = False
    result = None
    try:
        result = json.loads(BT_IPHONE_RESULT.read_text())
    except Exception:
        result = None
    return {"applied": applied, "pending": pending, "result": result}


def request_bt_iphone(action):
    """Drop an iPhone-fix request file for the root entrypoint to pick up.
    Same privilege story as request_bt_fix: the web UI cannot write the
    host's /etc/systemd itself."""
    if action not in ("apply", "restore"):
        return
    try:
        if BT_IPHONE_REQUEST.exists():
            return  # one already pending; don't stack them
        write_request(BT_IPHONE_REQUEST, action)
        try:
            BT_IPHONE_RESULT.unlink()  # clear the previous outcome
        except OSError:
            pass
    except OSError:
        pass


def docker_access_state():
    """User toggle for whether the gadget may use the Docker socket."""
    try:
        enabled = DOCKER_ENABLED_FILE.read_text().strip() != "0"
    except OSError:
        enabled = True  # default on: container management is a headline feature
    try:
        pending = DOCKER_ACCESS_REQUEST.exists()
    except OSError:
        pending = False
    result = None
    try:
        result = json.loads(DOCKER_ACCESS_RESULT.read_text())
    except Exception:
        result = None
    return {"enabled": enabled, "pending": pending, "result": result}


def request_docker_toggle():
    """Flip the Docker-access toggle; the root entrypoint applies it and
    restarts the gadget's processes so the group change takes effect."""
    cur = docker_access_state()
    if cur["pending"]:
        return
    try:
        write_request(DOCKER_ACCESS_REQUEST, "0" if cur["enabled"] else "1")
        try:
            DOCKER_ACCESS_RESULT.unlink()
        except OSError:
            pass
    except OSError:
        pass


def pair_request_pending():
    try:
        return PAIR_REQUEST.exists()
    except OSError:
        return False


def request_pairing():
    """Ask the root supervisor to open a 10-minute BLE pairing window. It
    runs `musegadget pair` as gadget (the SDK's state is gadget's) and
    records the PID, deadline and output in sys/ so the page can tell a
    live window apart from one that died on launch."""
    if pair_window_remaining() > 0 and pair_process_running():
        return  # a window is already open; don't stack them
    try:
        write_request(PAIR_REQUEST, "open")
    except OSError:
        pass


def _peer_uid(client_ip, client_port):
    """If the TCP client is a process inside this container, return its
    uid, else None. The client's own socket shows up in this network
    namespace's /proc/net/tcp{,6} only when it is local."""
    try:
        want_ip = ipaddress.ip_address(client_ip)
    except ValueError:
        return None
    if want_ip.version == 6 and want_ip.ipv4_mapped:
        want_ip = want_ip.ipv4_mapped
    for table, width in (("/proc/net/tcp", 8), ("/proc/net/tcp6", 32)):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 8:
                continue
            addr_hex, _, port_hex = parts[1].partition(":")
            if len(addr_hex) != width or int(port_hex, 16) != client_port:
                continue
            # /proc/net/tcp prints each 32-bit word in host byte order.
            raw = b"".join(struct.pack("=I", int(addr_hex[i:i + 8], 16))
                           for i in range(0, width, 8))
            ip = ipaddress.ip_address(socket.inet_ntop(
                socket.AF_INET if width == 8 else socket.AF_INET6, raw))
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if ip == want_ip:
                return int(parts[7])
    return None


PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Muse Gadget</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 38rem; margin: 2rem auto;
       padding: 0 1rem; color: #eee; background: #111; line-height: 1.5; }}
.ok {{ color: #4ade80; }} .no {{ color: #f87171; }} .warn {{ color: #fbbf24; }}
code {{ background: #222; padding: 0.15rem 0.4rem; border-radius: 4px;
        word-break: break-all; }}
code.bigname {{ font-size: 1.35rem; font-weight: bold; padding: 0.4rem 0.8rem;
        display: inline-block; margin: 0.3rem 0; }}
.card {{ background: #1a1a1a; border: 1px solid #333; border-radius: 8px;
         padding: 1rem 1.2rem; margin: 1rem 0; }}
input[type=password] {{ width: 100%; box-sizing: border-box; padding: 0.6rem;
         font-size: 1rem; border-radius: 6px; border: 1px solid #444;
         background: #222; color: #eee; margin: 0.5rem 0; }}
input[type=text] {{ width: 100%; box-sizing: border-box; padding: 0.6rem;
         font-size: 1rem; border-radius: 6px; border: 1px solid #444;
         background: #222; color: #eee; margin: 0.5rem 0; }}
select {{ width: 100%; box-sizing: border-box; padding: 0.6rem;
         font-size: 1rem; border-radius: 6px; border: 1px solid #444;
         background: #222; color: #eee; margin: 0.5rem 0; }}
.app {{ border-top: 1px solid #333; padding: 0.8rem 0; }}
.app:first-of-type {{ border-top: 0; }}
details.app summary {{ cursor: pointer; font-size: 1.1rem; font-weight: bold;
         padding: 0.2rem 0; }}
details.app form {{ margin: 0.3rem 0; }}
button {{ padding: 0.6rem 1.2rem; font-size: 1rem; border-radius: 6px; border: 0;
          background: #4f46e5; color: #fff; cursor: pointer; }}
button:hover {{ background: #4338ca; }}
button.danger {{ background: #7f1d1d; }} button.danger:hover {{ background: #991b1b; }}
pre {{ background: #222; padding: 0.8rem; border-radius: 6px; overflow-x: auto; }}
.small {{ color: #999; font-size: 0.9rem; }}
.alert {{ border: 2px solid #f59e0b; background: #2a1f0d; }}
.alert h2 {{ color: #fbbf24; margin-top: 0; }}
.alert button {{ background: #b45309; font-weight: bold; }}
.appbar {{ position: sticky; top: 0; z-index: 50; display: flex; align-items: center;
          justify-content: space-between; background: #111; padding: 0.7rem 0;
          border-bottom: 1px solid #333; }}
.appbar-title {{ font-size: 1.25rem; font-weight: bold; }}
.appbar-actions {{ display: flex; align-items: center; gap: 0.4rem; }}
.iconbtn {{ color: #eee; text-decoration: none; font-size: 1.1rem;
            padding: 0.35rem 0.55rem; border-radius: 6px; line-height: 1; }}
.iconbtn:hover {{ background: #222; }}
.burger {{ position: relative; }}
.burger summary {{ list-style: none; cursor: pointer; font-size: 1.35rem; color: #eee;
                   padding: 0.35rem 0.55rem; border-radius: 6px; line-height: 1; }}
.burger summary::-webkit-details-marker {{ display: none; }}
.burger summary:hover {{ background: #222; }}
.burger nav {{ position: absolute; right: 0; top: calc(100% + 0.35rem); min-width: 12rem;
               background: #1c1c1c; border: 1px solid #444; border-radius: 8px;
               box-shadow: 0 10px 28px rgba(0,0,0,.55); overflow: hidden; z-index: 60; }}
.burger nav a {{ display: block; padding: 0.75rem 1.1rem; color: #eee;
                 text-decoration: none; font-size: 1rem; }}
.burger nav a:hover {{ background: #2b2b2b; }}
.burger nav a.active {{ color: #4ade80; font-weight: bold; }}
</style>{head_extra}</head><body>
<header class="appbar">
<span class="appbar-title">Muse Gadget</span>
<span class="appbar-actions">
<details class="burger">
<summary title="Menu">&#9776;</summary>
<nav>
<a href="/" class="{home_active}">Home</a>
<a href="/bluetooth" class="{bluetooth_active}">Bluetooth</a>
<a href="/?page=permissions" class="{permissions_active}">Permissions</a>
<a href="/?page=integrations" class="{integrations_active}">Integrations</a>
<a href="{umbrel_url}">Exit App</a>
</nav>
</details>
</span>
</header>
{body}
</body></html>"""


def js_string(value):
    """A JS string literal that is also safe inside an HTML attribute."""
    return html.escape(json.dumps(str(value)), quote=True)


def safe_page(value):
    return value if value in PAGES else "home"


SETUP_FORM = """
<div class="card">
<h2>First, add your SDK token</h2>
<p>Get one at <b>gadgets.muse.ai</b> (Account &rarr; SDK tokens), then paste it here.
The gadget connects within seconds — no terminal needed.</p>
{error}
<form method="post" action="/setup">
<input type="password" name="token" placeholder="mgst_…" autocomplete="off"
       autocapitalize="off" spellcheck="false">
<button type="submit">Save token</button>
</form>
<p class="small">Stored only on this device, never shown again.</p>
</div>
"""

STATUS_CARD = """
<div class="card">
<p>SDK token: <b class="ok">{token_how}</b></p>
<p>Daemon: <b class="{dcls}">{daemon}</b></p>
<p>Paired: <b class="{pcls}">{paired}</b></p>
<p>BLE name: <code>{ble}</code></p>
<p>Node ID: <code>{node}</code></p>
{bt_line}
</div>
"""

PAIR_CARD = """
<div class="card">
<h2>Pair with the Muse app</h2>
{pair_section}
</div>
"""

DOCKER_CARD = """
<div class="card">
<h2>What Muse can do on this device</h2>
{docker_html}
</div>
"""

INTEGRATIONS_CARD = """
<div class="card">
<h2>App integrations</h2>
<p class="small">Give Muse API access to your other Umbrel apps. Keys are stored
only on this device and never shown again. Turning an app off makes its key
unreadable, so Muse cannot use it until you turn it back on.</p>
{integrations_html}
</div>
"""

RESET_CARD = """
<div class="card">
<form method="post" action="/reset-token"
      onsubmit="return confirm('Remove the saved token? The gadget will disconnect until a new one is entered.')">
<input type="hidden" name="page" value="{page}">
<button type="submit" class="danger">Remove saved token</button>
</form>
</div>
"""

ENV_TOKEN_CARD = """
<div class="card">
<p class="small">The SDK token comes from <code>token.env</code> in the app's
data folder on the Umbrel host. To change or remove it, edit that file and
restart the app.</p>
</div>
"""

BT_NO_ADAPTER_BANNER = """
<div class="card alert">
<h2>&#9888; No Bluetooth adapter found</h2>
<p>The Muse app pairs with this gadget over <b>Bluetooth LE</b>, and this
Umbrel doesn't have a Bluetooth adapter the system can see. Raspberry Pis
have one built in; many mini PCs, servers and virtual machines don't.</p>
<ul>
<li>Plug in a <b>USB Bluetooth adapter</b> (Bluetooth 4.0 or later, any
adapter Linux supports) and reload this page.</li>
<li>Running Umbrel in a VM? Pass the host's Bluetooth adapter (or a USB
one) through to the VM.</li>
</ul>
<p class="small">Everything else in the app works without Bluetooth; it is
only needed once, to pair.</p>
</div>
"""

BT_NO_BLUEZ_BANNER = """
<div class="card alert">
<h2>&#9888; The host's Bluetooth service isn't running</h2>
<p>A Bluetooth adapter is present ({adapters}), but BlueZ &mdash; the
Linux Bluetooth service this app pairs through &mdash; isn't running on the
Umbrel host. On the host (via SSH):</p>
<pre>sudo systemctl enable --now bluetooth</pre>
<p class="small">If that reports that <code>bluetooth.service</code> doesn't
exist, BlueZ isn't installed on this host. On Umbrel installed on top of
Debian or Ubuntu: <code>sudo apt install bluez</code>, then run the command
above.</p>
</div>
"""

BT_BANNER = """
<div class="card alert">
<h2>&#9888; Pairing will not work yet</h2>
<p>Your Umbrel host's Bluetooth needs a one-line tweak
(<code>ExchangeMTU = 256</code>) before the Muse app can pair over
Bluetooth LE. <b>Without it, pairing fails.</b></p>
<form method="get" action="/bluetooth"><button type="submit">Review &amp; apply the fix</button></form>
</div>
"""

BT_CONFIRM = """
<div class="card">
<h2>Apply the Bluetooth fix</h2>
<p>This will change <b>one setting</b> on the Umbrel host:</p>
<ol>
<li>Back up <code>/etc/bluetooth/main.conf</code> (kept on the device, restorable below).</li>
<li>Set <code>ExchangeMTU = 256</code> under <code>[GATT]</code> — a minimal edit; comments and everything else are left alone.</li>
<li>Restart the host's <code>bluetooth</code> service so it takes effect (Bluetooth drops for a few seconds).</li>
</ol>
<p class="small">This only lowers the Bluetooth LE packet-size ceiling from 517
to 256 bytes. It does not affect classic Bluetooth audio, Wi-Fi, or any other
app's settings, and it is fully reversible.</p>
{current}
<form method="post" action="/bluetooth/apply">
<button type="submit">Apply the fix</button>
<a href="/" style="margin-left:1rem;color:#999;">Cancel</a>
</form>
<details><summary>Prefer to do it manually?</summary>
<pre>ssh umbrel@umbrel.local
# add under [GATT] in /etc/bluetooth/main.conf:
#   ExchangeMTU = 256
sudo systemctl restart bluetooth</pre>
</details>
</div>
<div class="card">
<h2>Pairing from an iPhone?</h2>
<p>BlueZ's battery plugin tries to read your iPhone's battery level, which
iPhones only answer over a bonded link. The gadget refuses to bond, so iOS
drops the pairing. The fix restarts the host's bluetooth service without the
battery plugin.</p>
<p>This writes <b>one file</b> on the Umbrel host:</p>
<ol>
<li>Create
<code>/etc/systemd/system/bluetooth.service.d/zz-musegadget.conf</code> —
a drop-in that re-runs bluetoothd with <code>--noplugin=battery</code>
(the current start command is preserved, the flag is appended).</li>
<li>Reload systemd and restart the host's <code>bluetooth</code> service
(Bluetooth drops for a few seconds).</li>
</ol>
<p class="small">Nothing else changes, and removing the file restores the
original behavior. Android pairing doesn't need this.</p>
{iphone_block}
</div>
"""

BT_APPLIED_LINE = """
<p>Host Bluetooth fix: <b class="ok">applied &#10003;</b>
<span class="small">(original config backed up)</span></p>
<form method="post" action="/bluetooth/restore" style="margin-top:0.4rem;"
      onsubmit="return confirm('Restore the original Bluetooth config and restart the bluetooth service? Pairing from Android will stop working until the fix is re-applied.')">
<button type="submit" class="danger">Restore original Bluetooth config</button>
</form>
"""


class Handler(BaseHTTPRequestHandler):
    # A stalled client must not wedge this single-threaded server forever.
    timeout = 30

    def _forbidden(self):
        """Refuse (a) processes inside this container other than root and
        this UI — i.e. Muse's shell commands, which must not be able to
        flip their own permissions through this page — and (b) for POSTs,
        browser requests coming from another site (CSRF)."""
        uid = _peer_uid(self.client_address[0], self.client_address[1])
        if uid is not None and uid not in (0, os.getuid()):
            return "Requests from inside the gadget are not allowed."
        if self.command == "POST":
            site = self.headers.get("Sec-Fetch-Site")
            if site is not None:
                if site not in ("same-origin", "none"):
                    return "Cross-site request refused."
            else:
                origin = self.headers.get("Origin")
                if origin is not None:
                    allowed = {self.headers.get("Host", ""),
                               self.headers.get("X-Forwarded-Host", "")}
                    if urllib.parse.urlsplit(origin).netloc not in allowed - {""}:
                        return "Cross-site request refused."
        return None

    def _send(self, body, code=200):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    def _render(self, body, head_extra="", page="home"):
        """Wrap a body in the app shell: sticky header, burger menu, X."""
        host = (self.headers.get("Host") or "").split(":")[0] or "umbrel.local"
        return PAGE.format(
            body=body,
            head_extra=head_extra,
            umbrel_url="//%s/" % host,
            home_active="active" if page == "home" else "",
            bluetooth_active="active" if page == "bluetooth" else "",
            permissions_active="active" if page == "permissions" else "",
            integrations_active="active" if page == "integrations" else "",
        )

    @staticmethod
    def _page_url(page):
        page = safe_page(page)
        return ("/bluetooth" if page == "bluetooth"
                else "/" if page == "home" else "/?page=" + page)

    def _redirect_page(self, form):
        return self._redirect(self._page_url(form.get("page", "home")))

    def _error_page(self, form, msg, code=400):
        page = safe_page(form.get("page", "home"))
        return self._send(
            self._render(f'<div class="card"><p class="no">{html.escape(msg)}</p>'
                         f'<p><a href="{self._page_url(page)}">Back</a></p></div>',
                         head_extra="", page=page), code)

    def _read_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_POST_BYTES:
            return {}
        raw = self.rfile.read(length).decode("utf-8", "replace")
        return dict(urllib.parse.parse_qsl(raw))

    def _bt_banner_and_line(self):
        """Banner (top of page) + status lines (in the status card) for the
        Bluetooth MTU fix and the iPhone fix, plus a head-extra for
        auto-refresh while a fix request is being applied by the root
        entrypoint. Home therefore always reflects whether Bluetooth
        setup is complete."""
        mtu = mtu_status()
        bt = bt_fix_state()
        hw = bt_hardware_status()
        head_extra = ""
        banner = ""
        line = ""

        adapters = hw["adapters"]
        if adapters == []:
            hw_banner = BT_NO_ADAPTER_BANNER
            hw_line = '<p>Bluetooth adapter: <b class="no">none found</b></p>'
        elif adapters and hw["bluez"] is False:
            hw_banner = BT_NO_BLUEZ_BANNER.format(adapters=html.escape(", ".join(adapters)))
            hw_line = ('<p>Bluetooth: <b class="no">service not running</b> '
                       '<span class="small">(adapter %s)</span></p>'
                       % html.escape(", ".join(adapters)))
        else:
            hw_banner = ""
            hw_line = ('<p>Bluetooth adapter: <b class="ok">%s &#10003;</b></p>'
                       % html.escape(", ".join(adapters)) if adapters else "")

        # iPhone fix status line: always shown so the status card reflects
        # the full Bluetooth setup state, not just the MTU fix.
        ip = bt_iphone_state()
        if ip["pending"]:
            head_extra = '<meta http-equiv="refresh" content="5">'
            iphone_line = ('<p><b class="warn">Applying the iPhone fix&hellip;</b> '
                           'this takes about 20 seconds; this page refreshes '
                           'automatically.</p>')
        elif ip["applied"]:
            iphone_line = ('<p>iPhone fix: <b class="ok">applied &#10003;</b> '
                           '<span class="small">(bluetoothd runs without the '
                           'battery plugin)</span></p>')
        else:
            iphone_line = ('<p>iPhone fix: <span class="small">not applied</span> '
                           '&mdash; <a href="/bluetooth">set up</a> '
                           '<span class="small">(only needed when pairing from an '
                           'iPhone)</span></p>')

        def result_card():
            r = bt["result"]
            if not r:
                return ""
            cls = "ok" if r.get("ok") else "no"
            when = time.strftime("%H:%M", time.localtime(r.get("at", 0)))
            return ('<div class="card"><p>Bluetooth fix (%s): <b class="%s">%s</b></p>'
                    '<p class="small">%s</p></div>'
                    % (html.escape(str(r.get("action", ""))), cls,
                       "done" if r.get("ok") else "failed",
                       html.escape(str(r.get("message", ""))) + f' <span class="small">({when})</span>'))

        if bt["pending"]:
            head_extra = '<meta http-equiv="refresh" content="5">'
            banner = ('<div class="card"><p><b class="warn">Applying the Bluetooth '
                        'fix&hellip;</b> this takes about 20 seconds; this page '
                        'refreshes automatically.</p></div>')
            line = iphone_line
        elif mtu is False:
            banner = BT_BANNER + result_card()
            line = iphone_line
        elif mtu is True:
            if bt["has_backup"]:
                line = BT_APPLIED_LINE + result_card() + iphone_line
            else:
                line = ('<p class="small">Host Bluetooth MTU: '
                        '<b class="ok">256 &#10003;</b> (set manually on the host)</p>'
                        + iphone_line)
        else:
            line = iphone_line
        if hw_banner:
            # No adapter / no BlueZ comes first: the MTU tweak can't help yet.
            banner = hw_banner + ("" if bt["pending"] else result_card())
        return head_extra, banner, hw_line + line

    def _docker_html(self, page="home"):
        """Toggle card for Docker access. Returns (html, wants_refresh)."""
        st = docker_access_state()
        if st["pending"]:
            return ('<p>Full Docker access: <b class="warn">changing&hellip;</b> '
                    'the app&apos;s processes are restarting; this takes a few seconds.</p>',
                    True)
        on = st["enabled"]
        out = (
            '<p>Full Docker access: <b class="%s">%s</b></p>'
            '<p class="small"><b>Can:</b> list, inspect, stop, start and restart your other '
            'apps&apos; containers; read their logs; run commands inside them; install or '
            'remove Umbrel apps; launch new containers. Inspecting a container reveals its '
            'configuration and environment variables &mdash; where apps keep secrets like '
            'API keys and database passwords. A privileged container is effectively full '
            'access to the Umbrel host itself.</p>'
            '<p class="small"><b>Can&apos;t:</b> anything needing you in person &mdash; '
            'entering passwords, tapping 2FA approvals on your phone &mdash; or reach into '
            'your other devices like your phone or laptop. Muse only acts when you ask it '
            'to in chat.</p>'
            '<p class="small"><b>Privacy:</b> when you ask Muse to look at an app, that '
            'app&apos;s logs and settings pass through the chat. Logs can hold personal '
            'details (file names, media titles, activity); inspecting can surface an '
            'app&apos;s secrets. The per-app key toggles on the Integrations page do not '
            'limit this &mdash; Docker access can read those key files regardless. Turning '
            'this off unplugs Docker within seconds; none of the above is possible until '
            'you turn it back on.</p>'
            '<form method="post" action="/docker-toggle">'
            '<input type="hidden" name="page" value="%s">'
            '<button type="submit">%s Docker access</button></form>'
            % ("ok" if on else "no", "enabled" if on else "disabled", page,
               "Disable" if on else "Enable"))
        if st["result"]:
            out += '<p class="small">%s</p>' % html.escape(str(st["result"].get("message", "")))
        return out, False

    def _integrations_html(self, page="home"):
        parts = []
        for st in integ.all_states():
            app = st["app"]
            if not st["has_key"]:
                badge = '<b class="no">not set up</b>'
            elif not st["enabled"]:
                badge = '<b class="no">disabled</b>'
            else:
                lt = st.get("last_test") or {}
                if lt.get("ok"):
                    badge = '<b class="ok">connected</b>'
                else:
                    badge = '<b class="warn">key saved</b>'
            block = [f'<details class="app"><summary>{html.escape(st["label"])} — {badge}</summary>']
            lt = st.get("last_test")
            if lt:
                when = time.strftime("%H:%M", time.localtime(lt.get("at", 0)))
                cls = "ok" if lt.get("ok") else "no"
                block.append(f'<p class="small">Last test ({when}): '
                             f'<b class="{cls}">{html.escape(str(lt.get("message", "")))}</b></p>')
            block.append(f'''<form method="post" action="/integrations/set">
<input type="hidden" name="page" value="{page}">
<input type="hidden" name="app" value="{app}">
<input type="text" name="base_url" placeholder="Base URL, e.g. {html.escape(st["example_base_url"])}"
       value="{html.escape(st["base_url"])}" autocapitalize="off" spellcheck="false">''')
            if st["needs_username"]:
                block.append(
                    f'<input type="text" name="username" placeholder="{html.escape(st["username_label"])}" '
                    f'value="{html.escape(st["username"])}" autocapitalize="off" spellcheck="false">')
            block.append(
                f'<input type="password" name="key" placeholder="{html.escape(st["key_label"])}'
                f'{" — leave blank to keep the saved one" if st["has_key"] else ""}" '
                f'autocomplete="off" autocapitalize="off" spellcheck="false">')
            block.append('<button type="submit">Save</button></form>')
            block.append(f'''<form method="post" action="/integrations/toggle" style="display:inline">
<input type="hidden" name="page" value="{page}">
<input type="hidden" name="app" value="{app}">
<button type="submit">{"Disable" if st["enabled"] else "Enable"}</button></form>''')
            if st["has_key"]:
                block.append(f''' <form method="post" action="/integrations/test" style="display:inline">
<input type="hidden" name="page" value="{page}">
<input type="hidden" name="app" value="{app}">
<button type="submit">Test connection</button></form>''')
                block.append(f''' <form method="post" action="/integrations/remove" style="display:inline"
onsubmit="return confirm({js_string("Remove the saved " + st["label"] + " key? Muse will lose API access to it.")})">
<input type="hidden" name="page" value="{page}">
<input type="hidden" name="app" value="{app}">
<button type="submit" class="danger">Remove</button></form>''')
            block.append(f'<p class="small">{html.escape(st["key_help"])}</p></details>')
            parts.append("\n".join(block))
        parts.append(f'''<details class="app"><summary>Add a custom integration</summary>
<p class="small">For any other app or service with an HTTP API: give it a name,
tell Muse how to authenticate, and it appears above with the same toggle,
test and remove controls.</p>
<form method="post" action="/integrations/add-custom">
<input type="hidden" name="page" value="{page}">
<input type="text" name="label" placeholder="Name, e.g. My Service" autocapitalize="off" spellcheck="false">
<input type="text" name="base_url" placeholder="Base URL, e.g. http://umbrel.local:8080" autocapitalize="off" spellcheck="false">
<select name="auth_scheme">
<option value="bearer">Bearer token (Authorization: Bearer)</option>
<option value="header">Custom header</option>
<option value="token">Token (Authorization: Token)</option>
<option value="basic">Username + password (Basic)</option>
<option value="query">Query parameter (?api_key=…)</option>
<option value="none">No authentication</option>
</select>
<input type="text" name="header" placeholder="Header name (for Custom header), e.g. X-Api-Key" autocapitalize="off" spellcheck="false">
<input type="text" name="param" placeholder="Parameter name (for Query parameter), e.g. api_key" autocapitalize="off" spellcheck="false">
<input type="text" name="username" placeholder="Username (for Basic only)" autocapitalize="off" spellcheck="false">
<input type="text" name="test_path" placeholder="Test path, e.g. /api/health (default /)" autocapitalize="off" spellcheck="false">
<input type="password" name="key" placeholder="API key / token (blank if none needed)" autocomplete="off" autocapitalize="off" spellcheck="false">
<button type="submit">Add custom integration</button></form></details>''')
        return "\n".join(parts)

    def _bluetooth_confirm_page(self):
        try:
            text = HOST_BT_CONF.read_text()
        except OSError:
            text = ""
        # Preview the [GATT] section if there is one.
        preview_lines, in_gatt, found = [], False, False
        for ln in text.splitlines():
            s = ln.strip()
            sec = re.match(r"\[\s*(.+?)\s*\]", s)
            if sec:
                if in_gatt:
                    break
                in_gatt = sec.group(1).upper() == "GATT"
                if in_gatt:
                    found = True
                    preview_lines.append(ln)
                continue
            if in_gatt:
                preview_lines.append(ln)
        preview = "\n".join(preview_lines).strip() if found else "(no [GATT] section yet)"
        current = ('<p class="small">Current <code>main.conf</code> Bluetooth '
                   'setting:</p><pre>%s</pre>' % html.escape(preview))
        # iPhone fix card: status line + apply/restore toggle + last result.
        ip = bt_iphone_state()
        head_extra = ""
        if ip["pending"]:
            head_extra = '<meta http-equiv="refresh" content="5">'
            iphone_block = ('<p><b class="warn">Applying the iPhone fix&hellip;</b> '
                            'this takes about 20 seconds; this page refreshes '
                            'automatically.</p>')
        else:
            if ip["applied"]:
                iphone_block = ('<p>iPhone fix: <b class="ok">applied &#10003;</b> '
                                '<span class="small">(bluetoothd runs without the '
                                'battery plugin)</span></p>'
                                '<form method="post" action="/bluetooth/iphone-restore" '
                                'style="margin-top:0.4rem;" onsubmit="return confirm('
                                "'Remove the iPhone fix and restart the bluetooth "
                                'service? Pairing from iPhone will stop working until '
                                "it is re-applied.')\">"
                                '<button type="submit" class="danger">Remove iPhone fix</button>'
                                '</form>')
            else:
                iphone_block = ('<p>iPhone fix: <b class="no">not applied</b></p>'
                                '<form method="post" action="/bluetooth/iphone-apply" '
                                'style="margin-top:0.4rem;">'
                                '<button type="submit">Apply iPhone fix</button></form>')
            r = ip["result"]
            if r:
                cls = "ok" if r.get("ok") else "no"
                when = time.strftime("%H:%M", time.localtime(r.get("at", 0)))
                iphone_block += ('<p class="small">Last run (%s): <b class="%s">%s</b> — %s</p>'
                                 % (when, cls,
                                    "done" if r.get("ok") else "failed",
                                    html.escape(str(r.get("message", "")))))
        return self._send(self._render(
            BT_CONFIRM.format(current=current, iphone_block=iphone_block),
            head_extra=head_extra, page="bluetooth"))

    def do_GET(self):
        refused = self._forbidden()
        if refused:
            return self._send(f"<h1>{html.escape(refused)}</h1>", 403)
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/bluetooth":
            return self._bluetooth_confirm_page()
        if parsed.path != "/":
            return self._send("<h1>Not found</h1>", 404)
        query = urllib.parse.parse_qs(parsed.query)
        page = query.get("page", ["home"])[0]
        if page not in ("home", "permissions", "integrations"):
            page = "home"
        if token_source() is None:
            return self._send(self._render(SETUP_FORM.format(error=""),
                                           head_extra="", page=page))
        paired = bool(device_info().get("paired"))
        ident = identity_info() or {}
        ble_name = ident.get("ble_name", "—")
        node_id = ident.get("node_id", "—")

        remaining = pair_window_remaining()
        proc_alive = pair_process_running()
        pair_refresh = False
        if pair_request_pending():
            pair_refresh = True
            pair_section = ("<p><b class=\"warn\">Opening the pairing window&hellip;</b> "
                            "this page refreshes automatically.</p>")
        elif remaining > 0 and proc_alive:
            until = time.strftime("%H:%M", time.localtime(time.time() + remaining))
            pair_section = (
                "<p><b class=\"ok\">Pairing is open until %s.</b></p>"
                "<p>On your phone: Muse app &rarr; Settings &rarr; Devices "
                "(Developer mode ON) &rarr; Add Device &rarr; choose</p>"
                '<p><code class="bigname">%s</code></p>' % (until, html.escape(ble_name))
            )
        elif remaining > 0 and not proc_alive:
            log_tail = "\n".join(pair_log_tail())
            pair_section = (
                "<p><b class=\"no\">The pairing window didn't stay open.</b> "
                "The Bluetooth setup process exited right away. Last output:</p>"
                "<pre>%s</pre>"
                "<p>Tap below to try again.</p>"
                '<form method="post" action="/pair">'
                f'<input type="hidden" name="page" value="{page}">'
                '<button type="submit">'
                "Retry pairing</button></form>" % html.escape(log_tail or "(no output)")
            )
        else:
            pair_section = (
                "<p>Pairing is closed. Open a 10-minute window, then add the "
                "device in the Muse app (Settings &rarr; Devices, Developer mode ON).</p>"
                '<form method="post" action="/pair">'
                f'<input type="hidden" name="page" value="{page}">'
                '<button type="submit">Start pairing</button></form>'
            )
        if paired:
            pair_section = (
                '<p><b class="ok">&#10003; This device is paired with the Muse app.</b></p>'
            ) + pair_section

        head_extra, bt_banner, bt_line = self._bt_banner_and_line()
        docker_html, docker_pending = self._docker_html(page)
        if docker_pending:
            head_extra = '<meta http-equiv="refresh" content="5">'
        if pair_refresh and page == "home":
            head_extra = '<meta http-equiv="refresh" content="3">'

        running = daemon_running()
        status_card = STATUS_CARD.format(
            token_how="via token.env" if token_source() == "env" else "saved in the app",
            dcls="ok" if running else "warn",
            daemon="running" if running else "starting…",
            pcls="ok" if paired else "no",
            paired="yes" if paired else "no",
            ble=html.escape(ble_name),
            node=html.escape(node_id),
            bt_line=bt_line,
        )
        if page == "permissions":
            body = DOCKER_CARD.format(docker_html=docker_html)
        elif page == "integrations":
            body = INTEGRATIONS_CARD.format(
                integrations_html=self._integrations_html(page))
        else:
            body = (bt_banner + status_card
                    + PAIR_CARD.format(pair_section=pair_section)
                    + (ENV_TOKEN_CARD if token_source() == "env"
                       else RESET_CARD.format(page=page)))
        self._send(self._render(body, head_extra=head_extra, page=page))

    def do_POST(self):
        refused = self._forbidden()
        if refused:
            return self._send(f"<h1>{html.escape(refused)}</h1>", 403)
        form = self._read_post()
        if self.path == "/setup":
            if token_source() is not None:
                # Replacing a working token must be a deliberate two-step
                # action (Remove saved token first), never a single POST.
                return self._error_page(form, "A token is already saved. Remove it "
                                        "first if you want to replace it.", 409)
            token = form.get("token", "").strip()
            if not TOKEN_RE.fullmatch(token):
                err = ('<p class="no">That doesn\'t look like a token — it should start '
                       'with <code>mgst_</code> followed by 43 characters. Copy it '
                       'again from gadgets.muse.ai.</p>')
                return self._send(self._render(SETUP_FORM.format(error=err), page="home"), 400)
            try:
                write_request(TOKEN_FILE, token)
            except OSError:
                return self._send("<h1>Could not save the token.</h1>", 500)
            return self._redirect_page(form)
        if self.path == "/pair":
            if token_source() is not None:
                request_pairing()
            return self._redirect_page(form)
        if self.path == "/bluetooth/apply":
            request_bt_fix("apply")
            return self._redirect("/bluetooth")
        if self.path == "/bluetooth/restore":
            request_bt_fix("restore")
            return self._redirect("/bluetooth")
        if self.path == "/bluetooth/iphone-apply":
            request_bt_iphone("apply")
            return self._redirect("/bluetooth")
        if self.path == "/bluetooth/iphone-restore":
            request_bt_iphone("restore")
            return self._redirect("/bluetooth")
        if self.path == "/docker-toggle":
            request_docker_toggle()
            return self._redirect_page(form)
        if self.path == "/integrations/set":
            app = form.get("app", "")
            definition = integ.definition_for(app)
            if definition:
                key = form.get("key", "").strip()
                if definition.get("auth") == "none" or (
                        not key and integ.app_state(app)["has_key"]):
                    # key left blank: keep the saved one, update URL/username only
                    ok, msg = integ.update_config(app, form.get("base_url", ""),
                                                  form.get("username", ""))
                else:
                    ok, msg = integ.set_key(app, form.get("base_url", ""),
                                            key, form.get("username", ""))
                if not ok:
                    return self._error_page(form, msg)
            return self._redirect_page(form)
        if self.path == "/integrations/toggle":
            app = form.get("app", "")
            if integ.definition_for(app):
                st = integ.app_state(app)
                integ.set_enabled(app, not st["enabled"])
            return self._redirect_page(form)
        if self.path == "/integrations/test":
            app = form.get("app", "")
            if integ.definition_for(app):
                integ.test_connection(app)
            return self._redirect_page(form)
        if self.path == "/integrations/remove":
            app = form.get("app", "")
            if integ.definition_for(app):
                integ.remove(app)
            return self._redirect_page(form)
        if self.path == "/integrations/add-custom":
            ok, msg = integ.add_custom(
                form.get("label", ""), form.get("base_url", ""), form.get("key", ""),
                form.get("auth_scheme", "bearer"), form.get("header", ""),
                form.get("param", ""), form.get("username", ""), form.get("test_path", "/"))
            if not ok:
                return self._error_page(form, msg)
            return self._redirect_page(form)
        if self.path == "/reset-token":
            try:
                TOKEN_FILE.unlink()
            except OSError:
                pass
            return self._redirect_page(form)
        return self._send("<h1>Not found</h1>", 404)

    def log_message(self, *args):  # keep the log quiet
        pass


if __name__ == "__main__":
    os.umask(0o077)
    integ.reconcile_permissions()
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
