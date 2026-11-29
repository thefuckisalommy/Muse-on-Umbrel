# Security policy

This app can give Muse root-equivalent access to your Umbrel (through Docker),
so security reports are taken seriously.

## Reporting a vulnerability

Please **don't open a public issue**. Report it privately through GitHub:
**Security → Report a vulnerability** on this repository. Include what an
attacker could do, the steps to reproduce it, and the app version (shown in
the Umbrel app store).

## Scope

In scope: this repository's code — the web UI, the root supervisor, the
Bluetooth setup, the integrations key store, and how the container is
configured.

Out of scope: Meta's Muse Gadget SDK itself (report those upstream at
https://github.com/facebookincubator/muse-gadget-sdk), umbrelOS, and the
Muse apps and service.

## Design notes for reviewers

- Muse's commands run as `gadget`; the web UI runs as `museui`; only the
  supervisor (`entrypoint.sh`, `rootctl.py`, `bt_fix.py`) runs as root.
- Root never writes into a directory another user controls, and reads their
  files only without following symlinks.
- The web UI sits behind Umbrel's login, refuses cross-site POSTs, and
  refuses requests from processes inside the container.
- With Docker access on, `gadget` is root-equivalent on the host by design.
