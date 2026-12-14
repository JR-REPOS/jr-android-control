#!/usr/bin/env python3
"""JR Android Control — local backend.

Controls an Android phone over wireless adb reached through a TCP tunnel
(e.g. a Pinggy tunnel started from Termux on the phone). A small local
forwarder listens on 127.0.0.1:15555 and relays to the tunnel endpoint
(directly, or through an HTTPS_PROXY CONNECT tunnel when that env var is
set); adb then connects to the forwarder as if the phone were local.

The browser UI talks to this server over HTTP/JSON. Everything here is
Python 3 standard library only — no pip installs.

Configuration (environment variables):
  ANDROID_CONTROL_HOST   bind address   (default 127.0.0.1)
  ANDROID_CONTROL_PORT   bind port      (default 8765)
  ANDROID_CONTROL_TOKEN  optional Bearer token; when set, every /api
                         route requires `Authorization: Bearer <token>`
  ADB_PATH               path to adb    (default: ~/workspace/tools/
                         platform-tools/adb if it exists, else `adb`
                         from PATH)
  HTTPS_PROXY            optional proxy for reaching the tunnel endpoint

Run:  python3 backend/server.py
"""

import base64
import hmac
import json
import os
import re
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOST = os.environ.get("ANDROID_CONTROL_HOST", "127.0.0.1")
PORT = int(os.environ.get("ANDROID_CONTROL_PORT", "8765"))
TOKEN = os.environ.get("ANDROID_CONTROL_TOKEN", "")

_default_adb = os.path.expanduser("~/workspace/tools/platform-tools/adb")
ADB = os.environ.get("ADB_PATH") or (
    _default_adb if os.path.isfile(_default_adb) else "adb"
)

FORWARD_PORT = 15555
SERIAL = f"127.0.0.1:{FORWARD_PORT}"
SSH_FORWARD_PORT = 18022
TERMUX_HOME = "/data/data/com.termux/files/home"
TERMUX_BIN = "/data/data/com.termux/files/usr/bin"
HERE = os.path.dirname(os.path.abspath(__file__))
SSH_DIR = os.path.join(HERE, ".ssh-local")
SSH_KEY = os.path.join(SSH_DIR, "id_ed25519")

PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
ENDPOINT_RE = re.compile(r"^(?:tcp://)?([A-Za-z0-9.-]+):(\d{1,5})/?$")
CWD_MARKER = "__CWD__:"


class ApiError(Exception):
    def __init__(self, status, message, extra=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}


# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------

class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.tunnel = None            # {host, port, connected_at}
        self.forwarder = None         # Forwarder instance
        self.termux_cwd = TERMUX_HOME
        self.ssh_cwd = TERMUX_HOME
        self.ssh_user = None


STATE = State()


# --------------------------------------------------------------------------
# Local forwarder: 127.0.0.1:15555 -> tunnel host:port
# --------------------------------------------------------------------------

class Forwarder:
    """Listens locally and relays each connection to the tunnel endpoint.

    If HTTPS_PROXY is set, the upstream connection is opened with an HTTP
    CONNECT through that proxy; otherwise a direct TCP connection is made.
    """

    def __init__(self, host, port):
        self.host = host
        self.port = port
        self._stop = threading.Event()
        self._listener = None
        self._thread = None

    def start(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", FORWARD_PORT))
        listener.listen(8)
        listener.settimeout(0.5)
        self._listener = listener
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(
                target=self._handle, args=(client,), daemon=True
            ).start()

    def _open_upstream(self):
        """Return (socket, leftover_bytes) connected to the tunnel endpoint."""
        proxy_url = os.environ.get("HTTPS_PROXY") or os.environ.get(
            "https_proxy"
        )
        if not proxy_url:
            return socket.create_connection((self.host, self.port), timeout=30), b""

        proxy = urlparse(proxy_url)
        if not proxy.hostname:
            raise RuntimeError(f"cannot parse HTTPS_PROXY: {proxy_url!r}")
        sock = socket.create_connection(
            (proxy.hostname, proxy.port or 8080), timeout=30
        )
        lines = [
            f"CONNECT {self.host}:{self.port} HTTP/1.1",
            f"Host: {self.host}:{self.port}",
            "Proxy-Connection: Keep-Alive",
        ]
        if proxy.username:
            creds = base64.b64encode(
                f"{proxy.username}:{proxy.password or ''}".encode()
            ).decode()
            lines.append(f"Proxy-Authorization: Basic {creds}")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

        resp = b""
        while b"\r\n\r\n" not in resp and len(resp) < 16384:
            chunk = sock.recv(4096)
            if not chunk:
                break
            resp += chunk
        head, _, leftover = resp.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 200 " not in f" {status_line} " and not status_line.endswith(" 200"):
            sock.close()
            raise RuntimeError(f"proxy CONNECT failed: {status_line}")
        return sock, leftover

    def _handle(self, client):
        try:
            upstream, leftover = self._open_upstream()
        except Exception as exc:  # noqa: BLE001 - report and drop the client
            print(f"[forwarder] upstream failed: {exc}", file=sys.stderr)
            try:
                client.close()
            except OSError:
                pass
            return
        if leftover:
            try:
                client.sendall(leftover)
            except OSError:
                client.close()
                upstream.close()
                return
        self._relay(client, upstream)

    @staticmethod
    def _relay(a, b):
        try:
            while True:
                readable, _, _ = select.select([a, b], [], [], 120)
                if not readable:
                    continue
                for src in readable:
                    data = src.recv(65536)
                    if not data:
                        return
                    (b if src is a else a).sendall(data)
        except OSError:
            return
        finally:
            for sock in (a, b):
                try:
                    sock.close()
                except OSError:
                    pass


# --------------------------------------------------------------------------
# adb helpers
# --------------------------------------------------------------------------

def run_cmd(argv, timeout=30):
    """Run a local command; return (returncode, combined_output)."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError:
        raise ApiError(500, f"command not found: {argv[0]}")
    except subprocess.TimeoutExpired:
        raise ApiError(504, f"command timed out after {timeout}s: {argv[0]}")
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def adb(*args, timeout=30):
    return run_cmd([ADB, *args], timeout=timeout)


def device_state():
    try:
        _, out = adb("devices", timeout=15)
    except ApiError:
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == SERIAL:
            return parts[1]
    return None


def require_device():
    state = device_state()
    if state != "device":
        raise ApiError(
            409,
            "phone not connected"
            + (f" (adb state: {state})" if state else "")
            + " — connect with a tunnel endpoint first",
        )
    return state


def shell(command, timeout=30):
    """Run one shell command string on the phone; return its output."""
    _, out = adb("-s", SERIAL, "shell", command, timeout=timeout)
    return out


def status_payload():
    state = device_state()
    payload = {
        "connected": state == "device",
        "state": state or "disconnected",
        "model": None,
        "android": None,
        "battery": {"level": None, "status": None},
        "tunnel": STATE.tunnel,
    }
    if state == "device":
        payload["model"] = shell("getprop ro.product.model") or None
        payload["android"] = shell("getprop ro.build.version.release") or None
        battery = shell("dumpsys battery")
        level = re.search(r"^\s*level:\s*(\d+)", battery, re.M)
        bstatus = re.search(r"^\s*status:\s*(\d+)", battery, re.M)
        if level:
            payload["battery"]["level"] = int(level.group(1))
        if bstatus:
            payload["battery"]["status"] = int(bstatus.group(1))
    return payload


def screenshot_bytes():
    require_device()
    try:
        proc = subprocess.run(
            [ADB, "-s", SERIAL, "exec-out", "screencap", "-p"],
            capture_output=True,
            timeout=30,
        )
    except FileNotFoundError:
        raise ApiError(500, f"command not found: {ADB}")
    except subprocess.TimeoutExpired:
        raise ApiError(504, "screenshot timed out")
    if proc.returncode != 0 or not proc.stdout.startswith(b"\x89PNG"):
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise ApiError(502, f"screenshot failed: {detail or 'no PNG data'}")
    return proc.stdout


def ui_elements():
    require_device()
    xml = shell(
        "uiautomator dump /sdcard/ui.xml >/dev/null 2>&1; cat /sdcard/ui.xml",
        timeout=45,
    )
    elements = []
    seen = set()
    for node in re.finditer(r"<node\b[^>]*>", xml):
        tag = node.group(0)
        bounds = re.search(
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', tag
        )
        if not bounds:
            continue
        text = ""
        for attr in ("text", "content-desc"):
            match = re.search(rf'{attr}="([^"]*)"', tag)
            if match and match.group(1).strip():
                text = match.group(1).strip()
                break
        if not text:
            continue
        x1, y1, x2, y2 = (int(v) for v in bounds.groups())
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        key = (text, cx, cy)
        if key in seen:
            continue
        seen.add(key)
        elements.append({"text": text, "x": cx, "y": cy})
    return elements


def screen_size():
    try:
        out = shell("wm size")
    except ApiError:
        return None
    match = re.search(r"(\d+)x(\d+)", out)
    if match:
        return {"width": int(match.group(1)), "height": int(match.group(2))}
    return None


# --------------------------------------------------------------------------
# Input / app actions (shared by the HTTP routes and the AI step)
# --------------------------------------------------------------------------

def _int_field(body, name, default=None):
    value = body.get(name, default)
    if value is None:
        raise ApiError(400, f"missing field: {name}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"field {name} must be an integer")


def _package_field(body):
    package = str(body.get("package") or "").strip()
    if not PACKAGE_RE.match(package):
        raise ApiError(400, f"invalid package name: {package!r}")
    return package


def do_tap(x, y):
    require_device()
    return shell(f"input tap {int(x)} {int(y)}")


def do_swipe(x1, y1, x2, y2, ms=300):
    require_device()
    return shell(
        f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}"
    )


def do_text(text):
    require_device()
    # `input text` uses %s for spaces; quote the rest for the device shell.
    encoded = str(text).replace("%", "%%").replace(" ", "%s")
    return shell(f"input text {shlex.quote(encoded)}")


def do_key(key):
    require_device()
    key = str(key).strip()
    if key.isdigit():
        code = key
    elif re.fullmatch(r"[A-Za-z0-9_]+", key):
        code = {"WAKE": "WAKEUP", "RECENTS": "APP_SWITCH"}.get(key.upper(), key.upper())
        if not code.startswith("KEYCODE_"):
            code = f"KEYCODE_{code}"
    else:
        raise ApiError(400, f"invalid key: {key!r}")
    return shell(f"input keyevent {code}")


def do_open(package):
    require_device()
    if not PACKAGE_RE.match(package):
        raise ApiError(400, f"invalid package name: {package!r}")
    return shell(
        f"monkey -p {package} -c android.intent.category.LAUNCHER 1",
        timeout=30,
    )


def execute_action(action):
    """Execute one AI-proposed action dict; return a log line."""
    kind = str(action.get("action") or "").lower()
    if kind == "tap":
        do_tap(_int_field(action, "x"), _int_field(action, "y"))
        return f"tap {action['x']},{action['y']}"
    if kind == "swipe":
        do_swipe(
            _int_field(action, "x1"), _int_field(action, "y1"),
            _int_field(action, "x2"), _int_field(action, "y2"),
            _int_field(action, "ms", 300),
        )
        return "swipe"
    if kind == "text":
        do_text(action.get("text") or "")
        return f"text {action.get('text')!r}"
    if kind == "key":
        do_key(action.get("key") or "")
        return f"key {action.get('key')}"
    if kind == "open":
        do_open(_package_field(action))
        return f"open {action['package']}"
    if kind in ("done", "stuck"):
        return kind
    raise ApiError(400, f"unknown action: {kind!r}")


# --------------------------------------------------------------------------
# Connect / disconnect
# --------------------------------------------------------------------------

def connect(endpoint):
    match = ENDPOINT_RE.match(str(endpoint or "").strip())
    if not match:
        raise ApiError(
            400, "endpoint must look like tcp://host:port"
        )
    host, port = match.group(1), int(match.group(2))
    log = []

    with STATE.lock:
        if STATE.forwarder is not None:
            STATE.forwarder.stop()
            STATE.forwarder = None
            log.append("stopped previous forwarder")
    _, out = adb("disconnect", SERIAL, timeout=15)
    if out:
        log.append(out)
    time.sleep(0.3)

    forwarder = Forwarder(host, port)
    try:
        forwarder.start()
    except OSError as exc:
        raise ApiError(
            502, f"could not start local forwarder on {SERIAL}: {exc}",
            {"log": log},
        )
    with STATE.lock:
        STATE.forwarder = forwarder
        STATE.tunnel = {
            "host": host,
            "port": port,
            "connected_at": datetime.now(timezone.utc).isoformat(),
        }
    log.append(f"forwarder {SERIAL} -> {host}:{port}")
    time.sleep(0.5)

    for attempt in (1, 2):
        _, out = adb("connect", SERIAL, timeout=25)
        log.append(out or f"adb connect attempt {attempt}: no output")
        time.sleep(1)
        if device_state() == "device":
            break
        if attempt == 1:
            # A first connect can land in `offline`; one retry fixes it.
            log.append("not ready yet — disconnecting and retrying once")
            adb("disconnect", SERIAL, timeout=15)
            time.sleep(2)

    payload = status_payload()
    payload["log"] = log
    if not payload["connected"]:
        raise ApiError(
            502,
            "adb connect failed (state: "
            f"{payload['state']}). Check the tunnel is still running in "
            "Termux, Wireless debugging is on, the endpoint is current, "
            "and this computer's adb key is paired with the phone.",
            payload,
        )
    return payload


def disconnect():
    log = []
    _, out = adb("disconnect", SERIAL, timeout=15)
    if out:
        log.append(out)
    with STATE.lock:
        if STATE.forwarder is not None:
            STATE.forwarder.stop()
            STATE.forwarder = None
            log.append("forwarder stopped")
        STATE.tunnel = None
    payload = status_payload()
    payload["log"] = log
    return payload


# --------------------------------------------------------------------------
# Apps
# --------------------------------------------------------------------------

def _diskstats_array(dump, label):
    match = re.search(rf"^{re.escape(label)}:\s*\[(.*?)\]\s*$", dump, re.M)
    if not match:
        return []
    raw = match.group(1).strip()
    if not raw:
        return []
    return [item.strip().strip('"') for item in raw.split(",")]


def list_apps(include_system):
    require_device()
    flag = "" if include_system else " -3"
    listing = shell(f"pm list packages{flag}", timeout=60)
    packages = [
        line[len("package:"):].strip()
        for line in listing.splitlines()
        if line.startswith("package:")
    ]
    sizes = {}
    dump = shell("dumpsys diskstats", timeout=90)
    names = _diskstats_array(dump, "Package Names")
    app_sizes = _diskstats_array(dump, "App Sizes")
    data_sizes = _diskstats_array(dump, "App Data Sizes")
    cache_sizes = _diskstats_array(dump, "Cache Sizes")

    def _num(values, index):
        try:
            return int(values[index])
        except (IndexError, ValueError):
            return 0

    for index, name in enumerate(names):
        sizes[name] = (
            _num(app_sizes, index),
            _num(data_sizes, index),
            _num(cache_sizes, index),
        )

    apps = []
    for package in packages:
        app_b, data_b, cache_b = sizes.get(package, (0, 0, 0))
        apps.append(
            {
                "package": package,
                "app_bytes": app_b,
                "data_bytes": data_b,
                "cache_bytes": cache_b,
                "total_bytes": app_b + data_b + cache_b,
            }
        )
    apps.sort(key=lambda item: item["total_bytes"], reverse=True)
    return apps


def app_action(package, action):
    require_device()
    if action == "open":
        output = do_open(package)
    elif action == "info":
        output = shell(
            "am start -a android.settings.APPLICATION_DETAILS_SETTINGS "
            f"-d package:{package}"
        )
    elif action == "store":
        output = shell(
            "am start -a android.intent.action.VIEW "
            f"-d {shlex.quote('market://details?id=' + package)}"
        )
    elif action == "uninstall":
        output = shell(f"pm uninstall {package}", timeout=120)
        if "Success" not in output:
            raise ApiError(502, f"uninstall failed: {output or 'no output'}")
    elif action == "version":
        dump = shell(f"dumpsys package {package}", timeout=60)
        lines = [
            line.strip()
            for line in dump.splitlines()
            if "versionName" in line or "versionCode" in line
        ]
        output = "\n".join(lines) or "version not found"
    else:
        raise ApiError(
            400,
            "action must be one of: open, info, store, uninstall, version",
        )
    return {"ok": True, "package": package, "action": action, "output": output}


# --------------------------------------------------------------------------
# APK install
# --------------------------------------------------------------------------

def install_apk_file(path):
    require_device()
    _, out = adb("-s", SERIAL, "install", "-r", path, timeout=600)
    ok = "Success" in out
    if not ok:
        raise ApiError(502, f"install failed: {out or 'no output'}",
                       {"ok": False, "output": out})
    return {"ok": True, "output": out}


def install_from_url(url):
    if not re.match(r"^https?://", str(url or "")):
        raise ApiError(400, "url must start with http:// or https://")
    tmp = tempfile.NamedTemporaryFile(suffix=".apk", delete=False)
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "JR-Android-Control"}
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                while True:
                    chunk = response.read(1024 * 256)
                    if not chunk:
                        break
                    tmp.write(chunk)
        except urllib.error.URLError as exc:
            raise ApiError(502, f"download failed: {exc}")
        tmp.close()
        if os.path.getsize(tmp.name) == 0:
            raise ApiError(502, "download failed: empty file")
        return install_apk_file(tmp.name)
    finally:
        tmp.close()
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def install_from_bytes(data):
    if not data:
        raise ApiError(400, "empty upload body — send raw APK bytes")
    tmp = tempfile.NamedTemporaryFile(suffix=".apk", delete=False)
    try:
        tmp.write(data)
        tmp.close()
        return install_apk_file(tmp.name)
    finally:
        tmp.close()
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Termux (run-as) and SSH into Termux
# --------------------------------------------------------------------------

def _termux_script(command, cwd):
    return (
        f"export PATH={TERMUX_BIN}:$PATH HOME={TERMUX_HOME}; "
        f"cd {shlex.quote(cwd)} 2>/dev/null || cd {TERMUX_HOME}; "
        f"{command}; echo {CWD_MARKER}$PWD"
    )


def _run_as_termux(script, timeout=25):
    require_device()
    return shell(
        f"run-as com.termux sh -c {shlex.quote(script)}", timeout=timeout
    )


def _split_cwd(output, fallback):
    lines = output.splitlines()
    cwd = fallback
    kept = []
    for line in lines:
        if line.startswith(CWD_MARKER):
            cwd = line[len(CWD_MARKER):].strip() or fallback
        else:
            kept.append(line)
    return "\n".join(kept).strip("\n"), cwd


def termux_command(command):
    if not str(command or "").strip():
        raise ApiError(400, "missing field: command")
    output = _run_as_termux(_termux_script(command, STATE.termux_cwd))
    output, cwd = _split_cwd(output, STATE.termux_cwd)
    STATE.termux_cwd = cwd
    return {"ok": True, "output": output, "cwd": cwd}


def ssh_setup():
    require_device()
    log = []
    os.makedirs(SSH_DIR, exist_ok=True)
    if not os.path.isfile(SSH_KEY):
        _, out = run_cmd(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", SSH_KEY,
             "-C", "jr-android-control"],
            timeout=30,
        )
        log.append(out or "generated ed25519 keypair")
        try:
            os.chmod(SSH_KEY, 0o600)
        except OSError:
            pass
    else:
        log.append("existing keypair reused")
    with open(SSH_KEY + ".pub") as handle:
        public_key = handle.read().strip()

    user = _run_as_termux("id -un").strip().splitlines()
    user = user[-1].strip() if user else ""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", user or ""):
        raise ApiError(
            502,
            "could not determine the Termux user via run-as "
            f"(got {user!r}). Is Termux installed?",
            {"ok": False, "output": "\n".join(log), "public_key": public_key},
        )
    STATE.ssh_user = user
    log.append(f"termux user: {user}")

    install_script = (
        f"export PATH={TERMUX_BIN}:$PATH HOME={TERMUX_HOME}; "
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys "
        f"&& (grep -qxF {shlex.quote(public_key)} ~/.ssh/authorized_keys "
        f"|| echo {shlex.quote(public_key)} >> ~/.ssh/authorized_keys) "
        "&& chmod 600 ~/.ssh/authorized_keys && echo key-installed"
    )
    out = _run_as_termux(install_script)
    log.append(out)
    if "key-installed" not in out:
        raise ApiError(
            502, "failed to install the public key into Termux",
            {"ok": False, "output": "\n".join(log), "public_key": public_key},
        )

    out = _run_as_termux(
        f"export PATH={TERMUX_BIN}:$PATH HOME={TERMUX_HOME}; "
        "sshd 2>&1; echo sshd-started"
    )
    log.append(out)

    _, out = adb(
        "forward", f"tcp:{SSH_FORWARD_PORT}", "tcp:8022", timeout=15
    )
    log.append(out or f"adb forward tcp:{SSH_FORWARD_PORT} -> tcp:8022")

    rc, out = run_cmd(_ssh_argv(user, "echo ssh-ok"), timeout=20)
    log.append(out)
    if rc != 0 or "ssh-ok" not in out:
        raise ApiError(
            502,
            "SSH login test failed — is OpenSSH installed in Termux "
            "(`pkg install openssh`)?",
            {"ok": False, "output": "\n".join(log), "public_key": public_key},
        )
    return {"ok": True, "output": "\n".join(log), "public_key": public_key}


def _ssh_argv(user, remote_command):
    return [
        "ssh", "-i", SSH_KEY, "-p", str(SSH_FORWARD_PORT),
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        f"{user}@127.0.0.1", remote_command,
    ]


def ssh_command(command):
    if not str(command or "").strip():
        raise ApiError(400, "missing field: command")
    if not os.path.isfile(SSH_KEY):
        raise ApiError(409, "SSH not set up yet — run SSH setup first")
    user = STATE.ssh_user
    if not user:
        lines = _run_as_termux("id -un").strip().splitlines()
        user = lines[-1].strip() if lines else ""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", user or ""):
            raise ApiError(502, "could not determine the Termux user")
        STATE.ssh_user = user
    # Make sure the adb forward still exists (it drops on reconnect).
    adb("forward", f"tcp:{SSH_FORWARD_PORT}", "tcp:8022", timeout=15)
    script = (
        f"cd {shlex.quote(STATE.ssh_cwd)} 2>/dev/null || cd ~; "
        f"{command}; echo {CWD_MARKER}$PWD"
    )
    rc, out = run_cmd(_ssh_argv(user, script), timeout=25)
    output, cwd = _split_cwd(out, STATE.ssh_cwd)
    STATE.ssh_cwd = cwd
    return {"ok": rc == 0, "output": output, "cwd": cwd}


# --------------------------------------------------------------------------
# AI provider proxy (OpenAI-compatible) — the API key is used for the
# upstream call only; it is never logged, stored, or echoed back.
# --------------------------------------------------------------------------

def _redact(text, secret):
    text = str(text)
    if secret:
        text = text.replace(secret, "[redacted]")
    return text


def _provider_request(method, base_url, api_key, path, payload=None):
    """Call the provider; return (status, parsed_json_or_text)."""
    base = str(base_url or "").strip().rstrip("/")
    if not re.match(r"^https?://", base):
        raise ApiError(400, "base_url must start with http:// or https://")
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            body = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        status = exc.code
    except urllib.error.URLError as exc:
        raise ApiError(502, _redact(f"provider unreachable: {exc}", api_key))
    try:
        return status, json.loads(body)
    except ValueError:
        return status, body


def ai_models(body):
    status, result = _provider_request(
        "GET", body.get("base_url"), body.get("api_key") or "", "/models"
    )
    if status >= 400 or not isinstance(result, dict):
        detail = result if isinstance(result, str) else json.dumps(result)
        raise ApiError(
            status if 400 <= status < 600 else 502,
            _redact(detail, body.get("api_key") or ""),
            {"status": status},
        )
    models = []
    for item in result.get("data") or []:
        if isinstance(item, dict) and item.get("id"):
            models.append(str(item["id"]))
        elif isinstance(item, str):
            models.append(item)
    return {"models": models}


AI_SYSTEM_PROMPT = """You control an Android phone one step at a time.
You are given the goal, the history of previous steps, the current screen
(a screenshot and/or a list of labelled UI elements with tap coordinates).

Reply with ONE JSON object only — no markdown, no commentary:
{"action": "tap|swipe|text|key|open|done|stuck",
 "x": 0, "y": 0,
 "x1": 0, "y1": 0, "x2": 0, "y2": 0, "ms": 300,
 "text": "text to type", "key": "HOME|BACK|ENTER|...",
 "package": "com.example.app",
 "reason": "short why", "destructive": false}

Include only the fields your action needs. Prefer tapping labelled UI
elements at their given coordinates. Use "done" when the goal is achieved
and "stuck" when you cannot progress. Set "destructive": true for anything
irreversible or outward-facing: uninstalling, deleting, sending a message,
purchasing, installing, or confirming such an action — those need human
confirmation before they run."""

DESTRUCTIVE_RE = re.compile(
    r"\b(uninstall|delete|erase|wipe|factory reset|send|purchase|buy|pay|"
    r"checkout|install|remove account|log ?out|sign ?out)\b",
    re.I,
)


def _parse_action(content):
    if not isinstance(content, str):
        raise ApiError(502, "model reply had no text content")
    text = content.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ApiError(502, f"model did not return JSON: {text[:300]}")
    try:
        action = json.loads(text[start:end + 1])
    except ValueError:
        raise ApiError(502, f"model returned invalid JSON: {text[:300]}")
    if not isinstance(action, dict) or not action.get("action"):
        raise ApiError(502, f"model JSON had no action: {text[:300]}")
    return action


def _chat_completion(base_url, api_key, model, messages):
    status, result = _provider_request(
        "POST", base_url, api_key, "/chat/completions",
        {"model": model, "messages": messages, "temperature": 0.2},
    )
    return status, result


def ai_step(body):
    base_url = body.get("base_url")
    api_key = body.get("api_key") or ""
    model = str(body.get("model") or "").strip()
    goal = str(body.get("goal") or "").strip()
    history = body.get("history") or []
    if not model:
        raise ApiError(400, "missing field: model")
    if not goal:
        raise ApiError(400, "missing field: goal")
    require_device()

    log = []
    png = screenshot_bytes()
    elements = ui_elements()
    size = screen_size()
    log.append(
        f"captured screenshot ({len(png)} bytes) and "
        f"{len(elements)} UI elements"
    )

    context = {
        "goal": goal,
        "screen": size,
        "ui_elements": elements,
        "history": history[-20:] if isinstance(history, list) else [],
    }
    context_text = (
        "Current state:\n" + json.dumps(context, indent=1)
        + "\n\nChoose the single next action as JSON."
    )
    image_url = "data:image/png;base64," + base64.b64encode(png).decode()

    vision_messages = [
        {"role": "system", "content": AI_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": context_text},
                {"type": "image_url", "image_url": {"url": image_url}},
            ],
        },
    ]
    status, result = _chat_completion(base_url, api_key, model, vision_messages)

    if status >= 400:
        detail = result if isinstance(result, str) else json.dumps(result)
        if 400 <= status < 500 and re.search(
            r"image|vision|multimodal", detail, re.I
        ):
            log.append(
                "provider rejected the image — retrying text-only "
                "with UI elements"
            )
            text_messages = [
                {"role": "system", "content": AI_SYSTEM_PROMPT},
                {"role": "user", "content": context_text},
            ]
            status, result = _chat_completion(
                base_url, api_key, model, text_messages
            )
            detail = result if isinstance(result, str) else json.dumps(result)
        if status >= 400:
            raise ApiError(
                status if 400 <= status < 600 else 502,
                _redact(detail, api_key),
                {"status": status, "log": log},
            )

    try:
        content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ApiError(
            502,
            _redact(f"unexpected provider reply: {json.dumps(result)[:500]}",
                    api_key),
            {"log": log},
        )
    action = _parse_action(content)
    kind = str(action.get("action")).lower()
    reason = str(action.get("reason") or "")
    log.append(f"model proposed: {kind} — {reason}")

    destructive = bool(action.get("destructive")) or bool(
        DESTRUCTIVE_RE.search(
            " ".join(
                str(action.get(field) or "")
                for field in ("reason", "text", "package")
            )
        )
    )
    if destructive and kind not in ("done", "stuck"):
        log.append("destructive/outward action — waiting for confirmation")
        return {
            "action": action,
            "reason": reason,
            "executed": False,
            "needs_confirmation": True,
            "proposed": action,
            "log": log,
        }
    if kind in ("done", "stuck"):
        return {
            "action": action,
            "reason": reason,
            "executed": False,
            "needs_confirmation": False,
            "log": log,
        }
    log.append("executed: " + execute_action(action))
    return {
        "action": action,
        "reason": reason,
        "executed": True,
        "needs_confirmation": False,
        "log": log,
    }


def ai_execute(body):
    proposed = body.get("proposed")
    if not isinstance(proposed, dict) or not proposed.get("action"):
        raise ApiError(400, "missing field: proposed (an action object)")
    line = execute_action(proposed)
    return {
        "action": proposed,
        "reason": str(proposed.get("reason") or ""),
        "executed": True,
        "needs_confirmation": False,
        "log": [f"executed after confirmation: {line}"],
    }


# --------------------------------------------------------------------------
# HTTP layer
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "JRAndroidControl/1.0"

    # -- plumbing ---------------------------------------------------------
    def log_message(self, fmt, *args):  # keep logs free of bodies/keys
        sys.stderr.write(
            f"[{self.log_date_time_string()}] {self.command} "
            f"{urlparse(self.path).path}\n"
        )

    def _send(self, status, body, content_type="application/json",
              extra_headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Allow-Headers", "Authorization, Content-Type"
        )
        self.send_header(
            "Access-Control-Allow-Methods", "GET, POST, OPTIONS"
        )
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error(self, exc):
        payload = {"error": exc.message}
        payload.update(exc.extra)
        self._send(exc.status, payload)

    def _check_auth(self):
        if not TOKEN:
            return
        header = self.headers.get("Authorization") or ""
        expected = f"Bearer {TOKEN}"
        if not hmac.compare_digest(header, expected):
            raise ApiError(401, "missing or invalid Bearer token")

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self):
        raw = self._read_body()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise ApiError(400, "request body is not valid JSON")
        if not isinstance(parsed, dict):
            raise ApiError(400, "request body must be a JSON object")
        return parsed

    # -- routing ----------------------------------------------------------
    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        try:
            self._route_get()
        except ApiError as exc:
            self._send_error(exc)
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            self._send_error(ApiError(500, f"internal error: {exc}"))

    def do_POST(self):
        try:
            self._route_post()
        except ApiError as exc:
            self._send_error(exc)
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001
            self._send_error(ApiError(500, f"internal error: {exc}"))

    def _route_get(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/":
            self._send(200, {"ok": True, "service": "jr-android-control"})
            return
        if not path.startswith("/api"):
            raise ApiError(404, f"not found: {path}")
        self._check_auth()

        if path == "/api/status":
            self._send(200, status_payload())
        elif path == "/api/screenshot":
            png = screenshot_bytes()
            self._send(
                200, png, content_type="image/png",
                extra_headers={
                    "X-Captured-At": datetime.now(timezone.utc).isoformat(),
                    "Cache-Control": "no-store",
                },
            )
        elif path == "/api/ui":
            self._send(200, {"elements": ui_elements()})
        elif path == "/api/apps":
            query = parse_qs(parsed.query)
            include_system = (query.get("system") or ["0"])[0] in (
                "1", "true", "yes",
            )
            self._send(200, {"apps": list_apps(include_system)})
        else:
            raise ApiError(404, f"not found: {path}")

    def _route_post(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not path.startswith("/api"):
            raise ApiError(404, f"not found: {path}")
        self._check_auth()

        if path == "/api/install-upload":
            self._send(200, install_from_bytes(self._read_body()))
            return

        body = self._read_json()
        if path == "/api/connect":
            self._send(200, connect(body.get("endpoint")))
        elif path == "/api/disconnect":
            self._send(200, disconnect())
        elif path == "/api/tap":
            do_tap(_int_field(body, "x"), _int_field(body, "y"))
            self._send(200, {"ok": True})
        elif path == "/api/swipe":
            do_swipe(
                _int_field(body, "x1"), _int_field(body, "y1"),
                _int_field(body, "x2"), _int_field(body, "y2"),
                _int_field(body, "ms", 300),
            )
            self._send(200, {"ok": True})
        elif path == "/api/text":
            if "text" not in body:
                raise ApiError(400, "missing field: text")
            do_text(body["text"])
            self._send(200, {"ok": True})
        elif path == "/api/key":
            if not body.get("key"):
                raise ApiError(400, "missing field: key")
            do_key(body["key"])
            self._send(200, {"ok": True})
        elif path == "/api/open":
            do_open(_package_field(body))
            self._send(200, {"ok": True})
        elif path == "/api/shell":
            if not str(body.get("command") or "").strip():
                raise ApiError(400, "missing field: command")
            require_device()
            self._send(
                200, {"output": shell(body["command"], timeout=60)}
            )
        elif path == "/api/apps/action":
            self._send(
                200,
                app_action(
                    _package_field(body), str(body.get("action") or "")
                ),
            )
        elif path == "/api/install":
            self._send(200, install_from_url(body.get("url")))
        elif path == "/api/termux":
            self._send(200, termux_command(body.get("command")))
        elif path == "/api/ssh/setup":
            self._send(200, ssh_setup())
        elif path == "/api/ssh":
            self._send(200, ssh_command(body.get("command")))
        elif path == "/api/ai/step":
            self._send(200, ai_step(body))
        elif path == "/api/ai/execute":
            self._send(200, ai_execute(body))
        elif path == "/api/ai/models":
            self._send(200, ai_models(body))
        else:
            raise ApiError(404, f"not found: {path}")


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    auth = "Bearer token required" if TOKEN else "no auth (localhost only!)"
    print(f"JR Android Control backend listening on http://{HOST}:{PORT}",
          flush=True)
    print(f"  auth: {auth}", flush=True)
    print(f"  adb:  {ADB}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        with STATE.lock:
            if STATE.forwarder is not None:
                STATE.forwarder.stop()
        server.server_close()


if __name__ == "__main__":
    main()
