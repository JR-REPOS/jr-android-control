# JR Android Control

Control an Android phone from your browser — live screen, tap/swipe/type,
app manager, APK install, a Termux terminal, SSH into Termux, and an
AI agent that can drive the phone step by step — over **wireless adb**
reached through a free TCP tunnel. No Tailscale, no USB cable, no PC
sitting next to the phone.

Built and tested with a Samsung Galaxy A12 (720×1600), but nothing in the
code is model-specific: any Android phone with Wireless debugging and
Termux should work.

The UI is a single static `index.html` (no build step, no secrets in it).
The backend is a single Python 3 file using **only the standard library**.

## Architecture

```
┌─────────┐   Termux ssh -R    ┌──────────────┐
│  Phone  │ ─────────────────▶ │ Pinggy TCP   │
│         │  wireless adb on   │ tunnel       │
│ Termux  │  127.0.0.1:<port>  │ tcp://host:… │
└─────────┘                    └──────┬───────┘
                                      │ relayed by the backend's
                                      │ local forwarder (127.0.0.1:15555,
                                      │ via HTTPS_PROXY CONNECT if set)
┌─────────┐   HTTP/JSON        ┌──────▼───────┐   adb connect 127.0.0.1:15555
│ Browser │ ─────────────────▶ │   Backend    │ ─────────────────▶ phone
│  UI     │ ◀───────────────── │ backend/     │
└─────────┘                    │ server.py    │
                               └──────┬───────┘
                                      │ OpenAI-compatible HTTPS
                               ┌──────▼───────┐
                               │ AI provider  │  (only for AI steps /
                               │ (your key)   │   model listing)
                               └──────────────┘
```

- The phone exposes wireless adb on its own loopback; Termux forwards it
  out through a Pinggy TCP tunnel, which prints a public `tcp://host:port`.
- The backend starts a local forwarder on `127.0.0.1:15555` that relays to
  that endpoint, then `adb connect`s to the forwarder. From then on every
  feature is plain adb.
- The browser UI talks only to the backend. AI provider calls are proxied
  by the backend so the key never has to be embedded in the page.

## Phone setup (once per session)

1. **Developer options**: Settings → About phone → tap *Build number*
   seven times, then Settings → Developer options → **Wireless debugging
   ON**. Note the port in the "IP address & Port" line (it rotates when
   toggled, on reboot, or on Wi-Fi change).
2. **Termux**: install Termux from
   [F-Droid](https://f-droid.org/packages/com.termux/) (the Play Store
   build is outdated). Inside Termux, install OpenSSH once:
   `pkg install openssh`.
3. Keep the phone awake and plugged in, then in Termux:

   ```sh
   termux-wake-lock
   ssh -p 443 -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 \
       -R0:127.0.0.1:<PORT> tcp@free.pinggy.io
   ```

   Replace `<PORT>` with the Wireless debugging port from step 1.
   Pinggy prints a `tcp://<host>:<port>` address — paste that into the UI
   and hit **Connect**.

Notes:

- The free Pinggy tunnel lasts **~60 minutes**; when it expires, re-run
  the ssh command and connect with the new address.
- **Pairing**: the first time a *new* computer connects, Android requires
  pairing. On the phone choose *Pair device with pairing code*, tunnel the
  **pairing** port the same way, run
  `adb pair 127.0.0.1:15555` on the backend machine and enter the 6-digit
  code, then re-tunnel the normal connect port and connect as usual.
  After that the paired key is remembered.
- If the first connect lands in `offline` state, the backend disconnects
  and retries once automatically.

## Backend

You need Python 3 and `adb` (Android platform-tools:
<https://developer.android.com/tools/releases/platform-tools>).

```sh
python3 backend/server.py
```

It listens on `http://127.0.0.1:8765` by default. Environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `ANDROID_CONTROL_HOST` | `127.0.0.1` | Bind address |
| `ANDROID_CONTROL_PORT` | `8765` | Bind port |
| `ANDROID_CONTROL_TOKEN` | *(unset)* | If set, every `/api` route requires `Authorization: Bearer <token>` |
| `ADB_PATH` | `~/workspace/tools/platform-tools/adb` if present, else `adb` on PATH | Path to the adb binary |
| `HTTPS_PROXY` | *(unset)* | If set, the forwarder reaches the tunnel endpoint via HTTP CONNECT through this proxy |

> **Token auth is strongly recommended if the backend is exposed beyond
> localhost.** Anyone who can reach the backend can fully control the
> phone. Set `ANDROID_CONTROL_TOKEN` to a long random value and enter the
> same token in the UI. On plain localhost with no other users, leaving it
> unset is fine.

## UI usage

Either:

- open `index.html` locally in your browser, or
- use the hosted copy at
  [jr-android-control.puter.site](https://jr-android-control.puter.site).

Set the **backend URL** in the UI (default `http://127.0.0.1:8765`), paste
the `tcp://…` tunnel address from Termux, and connect.

**Mixed-content note:** the hosted page is served over HTTPS but calls
your backend over `http://127.0.0.1`. Chrome treats loopback as
potentially trustworthy and allows this; Firefox and Safari may block it.
If the hosted page can't reach the backend, open `index.html` locally
instead, or put the backend behind an HTTPS tunnel/reverse proxy (with a
token set!).

**One-command HTTPS tunnel:** from the repo root, run
`powershell -ExecutionPolicy Bypass -File .\start-android-control-tunnel.ps1`
(Windows) or `bash start-android-control-tunnel.sh` (Linux/macOS). The
script generates a fresh token, starts the backend, health-checks it,
prints what to paste into the hosted page, then opens a Pinggy HTTPS
tunnel (`ssh -p 443 -R0:localhost:8765 free.pinggy.io`, ~60 minutes on
the free tier). Ctrl+C stops both. A longer-lived alternative is a
Cloudflare quick tunnel: `cloudflared tunnel --url http://localhost:8765`.

## AI providers

The AI agent works with any OpenAI-compatible provider (chat completions
with image input preferred; text-only models fall back to the UI element
list automatically).

- API keys are stored **only in your browser's localStorage**, masked in
  the UI, and are sent to your own backend solely for the
  `/api/ai/step` and `/api/ai/models` calls.
- The backend uses the key for that one upstream request; it never logs,
  stores, or echoes it back.
- The agent proposes one action per step. Anything destructive or
  outward-facing (uninstall, delete, send, purchase, install) is **not**
  executed until you confirm it in the UI.

## Security notes

- The public page contains **no secrets** — no keys, tokens, or tunnel
  addresses. Everything sensitive lives on your machine or in your
  browser.
- Protect the backend with `ANDROID_CONTROL_TOKEN` whenever it is
  reachable by anyone but you.
- The Pinggy endpoint is public while the tunnel lives, but wireless adb
  is TLS and only accepts the paired computer's key, so strangers who
  find the address can't drive the phone.
- **Disconnect when done** (UI button, or Ctrl+C the Termux ssh) to close
  the tunnel.
- The SSH keypair the backend generates for Termux SSH lives in
  `backend/.ssh-local/` and is gitignored — don't commit or share it.

## Features

- Connect/disconnect via tunnel endpoint, with status (model, Android
  version, battery, tunnel age) and an automatic offline-retry
- Live screenshot with tap/swipe on the image, plus hardware keys
  (Home, Back, Recents, power, volume…)
- Type text, launch apps by package, arbitrary adb shell commands
- UI hierarchy dump (labelled elements with tap coordinates)
- App manager: installed apps with app/data/cache sizes, open, app info,
  Play Store page, version, uninstall
- APK install from a URL or by uploading the file
- Termux terminal (`run-as com.termux`) with a persistent working directory
- One-click SSH setup into Termux (keypair generation, key install,
  sshd start, adb forward) and an SSH terminal, also with persistent cwd
- AI agent: screenshot + UI elements to any OpenAI-compatible model, one
  action per step, confirmation gate for destructive/outward actions,
  model listing from the provider

## Licence

MIT — see [LICENSE](LICENSE).

---

Created by Jamie Reddin · <https://github.com/JR-REPOS>
