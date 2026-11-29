# Muse Gadget for Umbrel

An Umbrel Community App Store containing **Muse Gadget**: Meta's open-source
[Linux Device SDK](https://github.com/facebookincubator/muse-gadget-sdk)
(Apache-2.0) packaged as an Umbrel app. Pair it once with the Muse app on your
phone, and Muse can run shell commands, read/write files, and report device
health on your Umbrel from chat — e.g. managing your other Umbrel apps through
Docker, or reaching other LAN devices such as Home Assistant over HTTP.

> **Runs on any Umbrel** — Raspberry Pi (3B+, 4, 5, Zero 2 W), Umbrel Home,
> or Umbrel on an x86 PC or virtual machine. The image is built for both
> arm64 and amd64.
>
> **Bluetooth LE is needed once, to pair.** Raspberry Pis have it built in.
> On a mini PC, server or VM without Bluetooth, plug in a USB Bluetooth
> adapter (Bluetooth 4.0 or later) — or pass one through to the VM. The web
> UI tells you if no adapter is found or the host's Bluetooth service isn't
> running.

## Features

- **Pair in your browser** — paste your SDK token and tap Start pairing; no SSH needed after install.
- **Chat control** — ask Muse in chat to run shell commands, read/write files, or check device health on your Umbrel.
- **Docker access** — manage sibling Umbrel containers through the mounted Docker socket.
  A toggle in the web UI lets you disable this entirely if you'd rather Muse couldn't touch your other apps.
- **App integrations** — give Muse API access to 12 popular self-hosted apps
  (Home Assistant, Immich, Jellyfin, Nextcloud, Paperless-ngx, Audiobookshelf,
  Mealie, n8n, Syncthing, Sonarr, Radarr, Jellyseerr) or any custom HTTP API,
  each with its own on/off toggle. Keys are stored only on the device and are
  unreadable to Muse while disabled (except via Docker access — see Security notes).
- **Organized web UI** — Home (status, pairing), Permissions (the Docker
  toggle with an honest Can/Can't/Privacy breakdown), and Integrations pages
  behind a burger menu; "Exit App" returns to the Umbrel dashboard.
- **LAN reach** — the gadget shares your network, so it can call local HTTP APIs like Home Assistant.
- **Unprivileged by default** — the daemon runs as a non-root `gadget` user; the web UI runs as a separate `museui` user, so Muse can't change its own permissions; your token is stored with mode 600 on the device only.
- **Behind your Umbrel login** — the web UI is served through Umbrel's app proxy, so only you can open it.

## How it works

- The container runs the `musegadget` daemon as an unprivileged `gadget` user
  (the container equivalent of `install.sh --run-as gadget`). Every command
  Muse sends from chat runs as this user.
- The web UI runs as a *different* unprivileged user, `museui`, and keeps its
  settings (SDK token, Docker toggle, integration keys) in
  `/data/control`, which `gadget` can't write. Privileged actions are
  requests that a small root supervisor carries out; it never follows
  symlinks or writes into directories `gadget` controls. The UI also refuses
  requests coming from inside the container, so Muse can't flip its own
  switches by calling the page.
- Your SDK token is passed as an env var (`MUSEGADGET_SDK_TOKEN`) — it is
  never baked into the image or committed to git.
- Device identity + pairing state persist in an Umbrel-managed volume.
- The host Docker socket is mounted so the gadget can manage sibling
  containers (same privilege tradeoff as giving the host install Docker
  access, declared in the compose file instead). The entrypoint detects
  the host's docker group GID from the socket itself, and a toggle in the
  web UI can revoke the gadget's Docker access entirely.
- The host D-Bus socket is mounted so Bluetooth LE pairing with the Muse app
  works from inside the container, and so the app can set up and restart
  the host's bluetooth service (see Setup step 1).
- A setup wizard on port 8756 (behind Umbrel's app proxy and login) backs
  the Umbrel dashboard tile: first run asks for the SDK token (stored only on
  the device) and offers a one-tap pairing button — no SSH needed after
  install.
- The entrypoint supervises the daemon: it starts once a token exists,
  restarts it on failure, and picks up token changes.

## Setup

The image is prebuilt for arm64 and amd64 by GitHub Actions on every push —
there is nothing to build, and Docker pulls the right one for your machine.
After installing, open the app's web UI: it walks you through the SDK token
and pairing.

### 1. Bluetooth (automatic)

Nothing to do. Like Meta's official installer, the app sets up the host's
Bluetooth for pairing when it starts:

- enables and starts the host's `bluetooth` service;
- sets `ExchangeMTU = 256` under `[GATT]` in `/etc/bluetooth/main.conf`
  (the Muse Android app fails above it; the original is backed up first);
- runs bluetoothd with `--noplugin=battery`, via the systemd drop-in
  `/etc/systemd/system/bluetooth.service.d/zz-musegadget.conf` (the battery
  plugin makes iPhones drop the pairing).

The host's Bluetooth restarts only when one of these actually changes.
The Home page shows **Bluetooth: ready for pairing ✓**; if anything is off,
it says what and offers a **Fix Bluetooth** button that runs the same setup
again. **Undo Bluetooth changes** (under "Bluetooth settings" on Home)
restores the original settings and stops the app from re-applying them
until you tap Fix Bluetooth.

<details>
<summary>Doing it by hand (optional)</summary>

On the Umbrel host (via SSH):

```bash
sudo systemctl enable --now bluetooth
# Add under [GATT] in /etc/bluetooth/main.conf (create the section if needed):
#   ExchangeMTU = 256
sudo mkdir -p /etc/systemd/system/bluetooth.service.d
printf '[Service]\nExecStart=\nExecStart=/usr/libexec/bluetooth/bluetoothd --noplugin=battery\n' \
  | sudo tee /etc/systemd/system/bluetooth.service.d/zz-musegadget.conf
sudo systemctl daemon-reload && sudo systemctl restart bluetooth
```

(Match the `ExecStart=` path to `systemctl cat bluetooth.service` if it
differs; the `--noplugin=battery` part is what matters.)
</details>

### 2. Add this repo as a community store

In Umbrel: **App Store → Community App Stores** → add:

```text
https://github.com/thefuckisalommy/muse-on-umbrel
```

### 3. Install from the Umbrel dashboard

Install **Muse Gadget** from your new community store. Umbrel pulls the
prebuilt image and starts the app. Check progress with
`docker logs -f lommy-muse-gadget_musegadget_1`
(use `docker ps` to confirm the exact container name).

### 4. Enter your token and pair — in the app's web UI, no SSH

Open the app from the Umbrel dashboard (or browse to
`http://umbrel.local:8756`):

1. Paste your SDK token from `gadgets.muse.ai` (Account → SDK tokens) and
   save. The gadget connects within seconds.
2. Tap **Start pairing**, then on your phone: Muse app → **Settings →
   Devices → Developer mode ON → Add Device** → choose the
   `MuseGadgetXXXXXX` shown on the page. Pairing stays open 10 minutes.

If Bluetooth isn't ready, the page says why and offers **Fix Bluetooth**.

### Advanced (all optional)

- **Pre-seed the token**: create
  `~/umbrel/app-data/lommy-muse-gadget/token.env` containing
  `MUSE_GADGET_TOKEN=mgst_...` (mode 600) before installing; the setup form
  is skipped. (The host's Docker group GID is detected automatically —
  no need to set `DOCKER_GID`.)
- **Pair from the terminal**:
  `docker exec -it -u gadget $(docker ps -q -f name=musegadget_) /opt/musegadget/venv/bin/musegadget pair`
  (add `--force` to pair again). If the token was entered in the web UI,
  pass it in: add `-e MUSEGADGET_SDK_TOKEN="$(sudo cat ~/umbrel/app-data/lommy-muse-gadget/data/control/ui/sdk_token)"`
  after `-u gadget`.

## Updating the SDK

The image pins an upstream commit (`SDK_COMMIT` in the Dockerfile). To pick
up SDK changes: bump the SHA and push — GitHub Actions rebuilds the image
automatically. Then bump `version` in `umbrel-app.yml` so Umbrel offers the
update to installed users.

## Development

The app's Python lives in `lommy-muse-gadget/`:

| File | Runs as | Role |
|------|---------|------|
| `entrypoint.sh` | root | Supervises the UI, daemon and pairing; applies UI requests |
| `rootctl.py` | root | Safe file handling for the supervisor (layout, migration, requests) |
| `bt_fix.py` | root | Sets up (or undoes) the host's Bluetooth for pairing |
| `status.py` | museui | HTTP server: routing and request checks |
| `ui_pages.py` | museui | The HTML |
| `ui_state.py` | museui | Reads state, sends requests to the supervisor |
| `integrations.py` | museui | API keys and per-app toggles |

Unit tests live in `tests/` and run unprivileged, against a temporary
directory tree and a stand-in for the host's systemd. CI
(`.github/workflows/ci.yml`) runs these checks on every push and pull
request; you can run them locally:

```bash
pip install -r requirements-dev.txt   # pinned versions; Dependabot bumps them
ruff check . && ruff format --check .
mypy
pytest
shellcheck lommy-muse-gadget/entrypoint.sh tests/smoke.sh
```

CI also lints the Dockerfile with hadolint, builds the amd64 image and runs
`tests/smoke.sh` against it (needs Docker: `docker build -t muse-gadget:smoke
lommy-muse-gadget && tests/smoke.sh muse-gadget:smoke`). The image is
published to GHCR only from `main`, after all of that passes.

Report security issues privately; see [SECURITY.md](SECURITY.md).

## License

MIT — see [LICENSE](LICENSE). The bundled Muse Gadget SDK is Meta's, under
Apache-2.0.

## Security notes

- The `gadget` user is unprivileged on the host; its power comes from the
  Docker socket mount, which is effectively host-root-equivalent. This is
  inherent to managing sibling containers — same as Portainer. With Docker
  access turned off, `gadget` has no way back to it: the toggle lives in a
  root-owned file, and the web UI that changes it runs as another user and
  ignores requests from inside the container.
- The web UI requires your Umbrel login (it is served through Umbrel's app
  proxy) and rejects cross-site form posts, so another website can't drive
  it from your browser. A saved token can't be overwritten in one step: it
  has to be removed first.
- The SDK token is root-only on a normal install; here it lives in
  `token.env` (mode 600, advanced pre-seed) or in
  `/data/control/ui/sdk_token` (mode 600, readable only by the web UI's
  user) — both on the Umbrel host only, never in the image or git. The
  daemon itself needs the token, so it is in the daemon's environment,
  as on a normal install.
- Pair on a trusted network: community devices have no manufacturer
  verification.
- App-integration keys are stored in `/data/control/integrations/keys/`
  and never leave the device. Each file belongs to the web UI's user with
  group `gadget`: mode 640 while the integration is on (Muse can read it),
  600 while it is off. Muse's commands can't read a disabled key, and can't
  chmod or replace it, because they don't own it. (`/data/state/keys` is a
  symlink to the same place, for older instructions.) Exception: full Docker
  access (above) can read those key files regardless, since it is
  root-equivalent — the Docker toggle is the master switch.

## App integrations

The web UI's **App integrations** card gives Muse API-level access to
popular Umbrel apps, each with an individual toggle:

| App | Credential | Where to create it |
|-----|-----------|-------------------|
| Home Assistant | Long-lived access token | Profile → Long-lived access tokens |
| Immich | API key | Account settings → API keys |
| Jellyfin | API key | Dashboard → API keys |
| Nextcloud | App password (+ username) | Settings → Security |
| Paperless-ngx | API token | Profile → API tokens |
| Audiobookshelf | API token | Settings → Users → your user → API tokens |
| Mealie | API token | Profile → Manage API tokens |
| n8n | API key | Settings → n8n API |
| Syncthing | API key | Actions → Settings → GUI |
| Sonarr / Radarr | API key | Settings → General |
| Jellyseerr | API key | Settings → General |

Need something else? The **Add a custom integration** form at the bottom of
the card covers any HTTP API: name it, give the base URL, pick the auth
style (Bearer, custom header, `Token`, Basic, query parameter, or none),
and set a test path. It gets the same toggle, test and remove controls.

Enter the app's LAN base URL and paste the key; **Test connection** verifies
it before you rely on it. Ask Muse in chat (e.g. "list my Immich albums",
"turn off the living room lights") and it calls the app's API from your Umbrel.
`INTEGRATIONS.md` (in the app folder) documents the endpoints for contributors.

## Troubleshooting

- **Setup page keeps showing the token form after saving**: the token was
  rejected (it must be `mgst_` followed by 43 characters, exactly as
  gadgets.muse.ai shows it) — copy it fresh.
- **"Requests from inside the gadget are not allowed"**: you (or Muse) called
  the web UI from a shell inside the container. That's deliberate; use the
  page from your browser.
- **Pairing window won't open**: the daemon needs a valid token first; check
  the daemon line on the setup page.
- **"No Bluetooth adapter found"**: the machine has no Bluetooth the host
  can see (common on x86 mini PCs, servers and VMs). Plug in a USB Bluetooth
  LE adapter, or pass one through to the VM, then reload the page.
  `ls /sys/class/bluetooth` on the host should list `hci0`.
- **Pairing can't reach Bluetooth**: confirm `systemctl is-active bluetooth`
  on the host and that `/run/dbus/system_bus_socket` exists. If the service
  doesn't exist, BlueZ isn't installed: on Umbrel installed on top of Debian
  or Ubuntu, `sudo apt install bluez`.
- **Docker commands fail inside the gadget**: check the Docker toggle on the
  Permissions page — when it's off, the Docker socket isn't available at all.
  (The host's Docker group GID is detected automatically; no manual setup.)
- **Pairing fails, or drops on iPhone**: tap **Fix Bluetooth** on Home. If
  Bluetooth already shows ready, check "Bluetooth settings" there in case the
  changes were undone. The last run's message says what failed.
