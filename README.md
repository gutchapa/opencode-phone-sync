# opencode-phone-sync

![Digest view on a phone](docs/demo.gif)

A phone-friendly web UI for a local [OpenCode](https://opencode.ai) server, plus a
tiny stdlib-only reverse proxy that supplies the upstream credentials.

Three parts: `index.html` (single-file UI), `serve.py` (proxy + static host), and
`tools/session-digest.py` (renders the per-turn digest the UI shows).

## Why

The OpenCode UI is built for a terminal or desktop. This lets you read a running
session and send messages from a phone, over Tailscale or your LAN, without a
middleman app, without ads, and with attachments.

The chat view is a digest, not a wall of tool cards: each turn shows what you
asked, what the agent concluded, and one collapsed line for the tools it used.

No ads, no accounts, no telemetry, no "upgrade" prompts. Attach photos and files
straight from the phone, answer the agent's questions, stop a run that is going
the wrong way, and see when every message was sent.

## Features

- Digest of the active session's recent turns, newest at the bottom. Each turn
  is two boxes: what you sent, and what the agent concluded.
- Tool calls collapse to one line (`12 tools - edit×3, shell×9`); tap it to see
  the full list. Every call carries an `ok`/`FAIL` mark.
- Files the agent edited or wrote appear as chips under its reply.
- Your box and the agent's box each end with a name and a timestamp (`me`/`you`)
  in the browser's local timezone. The raw transcript is not shown.
- `+ New` starts a fresh session that inherits the agent and model of the one
  you are in. The `x` on a session row deletes that session after a confirmation.
- Slash commands: `/model` (searchable picker over every model the server
  reports), `/compact`, `/fork`, `/export`, `/new`, `/stop`. Project commands
  such as `/init` and `/review` come from the server and show up in the same
  list as you type `/`.
- `/cd /absolute/path` moves the open session to another directory;
  `/new /absolute/path` creates one there. The header shows the directory's
  agent and model.
- Typing `@` lists files from the session directory (`/api/fs/find`) and inserts
  the chosen path.
- Pending question forms render as cards: single select, multi-select, boolean,
  text, and free-text override, with `Send` and `Don't answer`.
- Stop button that interrupts the running turn.
- Photo and file attachments (32 MB request cap, images downscaled to 1600 px).
  Every attachment is written to the server first (`POST /upload`), and its
  absolute path is added to the message so the agent can unzip, convert or open
  it with its own tools; images are also sent inline so the model can see them
  without touching the filesystem.
- Web Push notification when a turn finishes: the proxy watches the session it
  just started and pushes a notification through the browser's push service, so
  the phone alerts even when locked. Tap the bell to subscribe.
- No external assets, no telemetry, no CDN, no framework.

## Requirements

- Python 3.9+ on the machine running the proxy. No third-party packages, except
  `cryptography` for Web Push notifications; without it the proxy still runs and
  the bell reports notifications unavailable.
- A running `opencode serve` reachable on `127.0.0.1:4096` by default.
- `tools/session-digest.py` running alongside the proxy and reachable at
  `/digest` (see Run). It reads the same OpenCode API and renders the digest.
- A phone on the same Tailscale tailnet. The proxy binds to loopback and is
  reached through `tailscale serve`, which supplies TLS. Any equivalent private
  network plus a TLS terminator works too; do not expose the port publicly.

## Run

```bash
export OPENCODE_USERNAME=opencode          # optional, this is the default
export OPENCODE_PASSWORD='<your-password>' # required; the proxy exits without it
export OPENCODE_SYNC_HOST=127.0.0.1        # loopback only; reach it through tailscale serve

python3 serve.py
```

Then open `https://<machine>.<tailnet>.ts.net` and enter the same username and
password in the Connect dialog.

The digest view needs its renderer running as a second process:

```bash
python3 tools/session-digest.py --serve 8899 --directory /path/to/your/project
```

`--directory` is the project whose sessions the page lists by default; opening a
session by id works regardless. Expose it under the same origin as the app so the
UI can fetch it:

```bash
tailscale serve --bg --https=443 --set-path=/digest http://127.0.0.1:8899
```

The page is then at `https://<machine>.<tailnet>.ts.net/digest` and the app's
chat view fills itself from `/digest/api/digest`. Without that route the chat
shows `digest unavailable: 404`.

Environment variables:

| Variable | Default | Meaning |
| --- | --- | --- |
| `OPENCODE_PASSWORD` | none, required | password required from clients and sent upstream |
| `OPENCODE_SERVER_PASSWORD` | none | alternative name for the above |
| `OPENCODE_USERNAME` | `opencode` | basic-auth username |
| `OPENCODE_UPSTREAM_HOST` | `127.0.0.1` | where `opencode serve` listens |
| `OPENCODE_UPSTREAM_PORT` | `4096` | upstream port |
| `OPENCODE_SYNC_HOST` | `0.0.0.0` | listen address; use `127.0.0.1` with tailscale serve |
| `OPENCODE_SYNC_PORT` | `8787` | listen port |
| `OPENCODE_UPLOAD_DIR` | `<serve.py dir>/uploads` | where phone attachments are written |
| `OPENCODE_PUSH_STATE` | `<serve.py dir>/push-state.json` | VAPID key + browser subscriptions, mode `600` |

Use the system interpreter on macOS (`/usr/bin/python3`) if a per-app firewall
such as LuLu blocks a uv- or Homebrew-managed Python on the Tailscale interface.

## Attachments

Files picked on the phone are `POST`ed to `/upload?name=<file>` on the proxy,
which needs the same Basic auth as the API. The proxy sanitises the name, drops
the directory part, and writes it as `600` into `OPENCODE_UPLOAD_DIR`
(default `<serve.py dir>/uploads`, `700`), as
`YYYYMMDD-HHMMSS-<rand>-<name>`. The UI then appends the absolute paths to the
message text, so the agent can `unzip`, `pdftotext`, `git apply` and so on.

Images are additionally sent inline, so the model can look at them even if it
never opens the file. Nothing is ever deleted automatically; clean the directory
when it grows.

## Notifications

Tap the bell above the session list and allow notifications. The page registers
`/sw.js`, subscribes with the server's VAPID key, and `POST`s the subscription to
`/push/subscribe` (Basic auth, stored in `OPENCODE_PUSH_STATE`, mode `600`).

When a turn is started through the proxy (`/:id/prompt` or `/command` returns
2xx), a background thread polls `GET /api/session/:id` every 3 s and, as soon as
`time.idle` is newer than the turn's start, sends one push per subscription:
title "OpenCode finished", body is the session title.

Constraints worth knowing:

- iOS only delivers Web Push to a PWA added to the Home Screen (iOS 16.4+);
  Safari in a tab registers but never shows the notification. Android Chrome
  works without installing.
- The notification payload travels through the browser vendor's push service
  (Apple/Google/Mozilla) — that is how Web Push works, and the body is only the
  session title.
- `cryptography` is needed for the aes128gcm encryption and the ES256 VAPID JWT;
  if the import fails, `/push/key` reports `enabled: false` and the bell says so.

## HTTPS with Tailscale (recommended)

Plain HTTP over Tailscale is encrypted by WireGuard but browsers still call it
insecure, and a direct LAN IP is plaintext. Terminate TLS with `tailscale serve`
and keep the proxy on loopback:

```bash
# once, in the Tailscale admin console: DNS -> HTTPS Certificates -> Enable HTTPS
tailscale serve --bg --https=443 http://127.0.0.1:8787
tailscale serve status
```

The UI is then at `https://<machine>.<tailnet>.ts.net`, certificate issued by
Let's Encrypt and renewed automatically, reachable from your tailnet only. The
proxy on `127.0.0.1:8787` is not reachable from the LAN or from other tailnet
nodes directly.

`tailscale serve` keeps its configuration across reboots. The proxy itself does
not, unless you run it as a login agent.

## Run at login (macOS, optional)

`run.sh` reads the password from the login Keychain, so no secret sits in a plist
or in shell history.

```bash
security add-generic-password -s opencode-phone-sync -a opencode -w  # prompts once

mkdir -p ~/opencode-phone-sync
cp serve.py index.html run.sh ~/opencode-phone-sync/
cp launchd/local.opencode-phone-sync.plist ~/Library/LaunchAgents/
# replace YOUR_USER in the plist with your short username, then:
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.opencode-phone-sync.plist
```

`KeepAlive` restarts the proxy if it exits. Check it with:

```bash
launchctl print gui/$(id -u)/local.opencode-phone-sync | grep -E "state|pid"
tail -n 20 ~/opencode-phone-sync/launchd.log
```

To stop it: `launchctl bootout gui/$(id -u)/local.opencode-phone-sync`.

## Security

Read this before exposing the port.

- Serve it over TLS. With `tailscale serve` that is automatic and tailnet-only;
  without TLS the Basic-auth header is protected only by the underlying VPN.
- Every `/api/*` and `/global/*` request must carry the Basic `Authorization`
  header matching `OPENCODE_USERNAME` / `OPENCODE_PASSWORD`. Anything else gets
  `401` with a `WWW-Authenticate` challenge, compared with
  `hmac.compare_digest`. The static `index.html` is served without auth so the
  login form can load.
- Requests arriving with `Sec-Fetch-Site: cross-site` are rejected with `403`,
  which blocks drive-by form posts from other sites. Command-line clients do not
  send that header and are unaffected.
- No CORS headers are sent. The UI is same-origin, and other origins cannot read
  proxied responses.
- The static page is served with `Content-Security-Policy`
  (`default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline';
  img-src data: blob:; connect-src 'self'`), `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and no `Server`
  version banner.
- Message bodies are stripped of HTML through an inert `DOMParser` document, so
  markup in model output cannot run scripts or trigger image loads.
- Request bodies are capped at 32 MB, malformed `Content-Length` values get
  `400`, and idle sockets time out after 30 s.
- The API it proxies can run shell commands through the agent. Treat the port as
  equivalent to a shell on the host, and do not expose it to the public internet.

Known limitations, by design: there is no rate limiting on the auth check, the
browser keeps the password in `localStorage` so it is readable by any script that
manages to run in the page, and a single shared Basic credential is used rather
than per-user accounts.

Put it behind something that terminates TLS and checks credentials: `tailscale
serve`, Caddy, nginx, or an SSH tunnel. Do not expose it to the public internet.

## Layout

```
index.html              UI: sessions, digest, forms, attachments
serve.py                static host for index.html + reverse proxy to opencode serve
tools/session-digest.py digest renderer: /digest page and /digest/api/digest
```
