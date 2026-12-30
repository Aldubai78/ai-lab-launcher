#!/usr/bin/env python3
"""
AI Lab Launcher — Headless API Controller (Omarchy/Linux)

A small Flask control surface for the AI Lab Launcher services. Lets Doug
start/stop/status/log-query services on Allen's request — WITHOUT needing the
GUI open, and WITHOUT auto-managing anything.

Design principles (from the 2026-09-11 refactor obituary — avoid all 7 failures):
  - ONE source of truth: reads the same services.json the GUI uses; controls the
    same tmux sessions. No second AppState, no sync thread, no cooldown.
  - The GUI remains the primary control surface; this is an optional on-demand
    channel. If both act, tmux is the arbiter (idempotent guards everywhere).
  - Simple: thin HTTP wrapper over proven tmux subprocess calls.

Bound to 127.0.0.1 only (local, not exposed).

Endpoints:
  GET  /health          -> {ok, services_count}
  GET  /status          -> {services: {key: {name, port, running, tmux_session}}}
  POST /start/<key>     -> start a service (idempotent)
  POST /stop/<key>      -> gracefully stop (Ctrl+C) then kill if needed
  GET  /logs/<key>      -> recent terminal output from the tmux pane
  GET  /services        -> full service definitions
  POST /reload          -> refresh in-memory SERVICES cache from services.json (no restart)
  PUT  /services/<key>  -> single-writer service edit (updates cache + file in sync)

Run:  ~/ai-lab-launcher/venv/bin/python launcher_api.py   (or via launcher-api script)
Port: 5557 (configurable via AILAB_API_PORT)
"""

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, request

# ── Config ────────────────────────────────────────────────────────
APP_DIR = Path.home() / ".openclaw/workspace/projects/ai-lab-launcher"
SERVICES_FILE = APP_DIR / "services.json"
SERVICES_EXAMPLE = APP_DIR / "services.json.example"
API_HOST = "127.0.0.1"
API_PORT = int(os.environ.get("AILAB_API_PORT", "5557"))

# Fallback built-in defaults (mirror launcher.py) if services.json missing.
# These are the GigaAI-native definitions (synced to services.json 2026-12-19,
# fix #2c: storm removed - NAS-resident; host/ctx/key/log flags matched to live).
BUILTIN_DEFAULTS = {
    "vision": {
        "name": "Vision Server", "port": 8083, "tmux_session": "vision_server",
        "log_file": "~/ai-lab-launcher/logs/vision.log",
        "command": "/home/allen/llama.cpp/build/bin/llama-server -m ~/llama.cpp/models/Qwen_Qwen3-VL-8B-Instruct-Q6_K_L.gguf --mmproj ~/llama.cpp/models/mmproj-Qwen3VL-8B-Instruct-F16.gguf --host 0.0.0.0 --api-key-file /home/allen/.config/llama/api.key --port 8083 --ctx-size 8192 -ngl 99 --flash-attn on",
    },
    "archivist": {
        "name": "Archivist (Qwen3.5-9B)", "port": 8081, "tmux_session": "archivist",
        "log_file": "~/ai-lab-launcher/logs/archivist.log",
        "command": "CUDA_VISIBLE_DEVICES=0 /home/allen/llama.cpp/build/bin/llama-server -m ~/llama.cpp/models/Qwen3.5-9B-Q6_K.gguf --ctx-size 65536 -ngl 99 --jinja --flash-attn on --reasoning off --temp 0.7 --top-p 0.8 --top-k 20 --min-p 0.0 --presence-penalty 1.5 --repeat-penalty 1.0 -b 2048 -ub 1024 --host 0.0.0.0 --api-key-file ~/.config/llama/api.key --port 8081",
    },
    "embedding": {
        "name": "Embedding Server", "port": 8082, "tmux_session": "embedding_server",
        "log_file": "~/ai-lab-launcher/logs/embedding.log",
        "command": "CUDA_VISIBLE_DEVICES=0 /home/allen/llama.cpp/build/bin/llama-server -m /home/allen/llama.cpp/models/nomic-embed-text-v1.5.Q8_0.gguf --alias nomic-embed --embedding --host 0.0.0.0 --api-key-file ~/.config/llama/api.key --port 8082 --ctx-size 32768 -b 8192 -ub 8192 --parallel 4 -ngl 99 --override-kv nomic-bert.context_length=int:8192 --rope-scaling yarn --rope-freq-scale 0.75",
    },
}

app = Flask(__name__)


# ── Service loading ───────────────────────────────────────────────
def load_services():
    """Load services from services.json, falling back to built-in defaults.
    Mirrors launcher.py _load_services() so GUI and API see the same config."""
    for path in (SERVICES_FILE, SERVICES_EXAMPLE):
        if path.exists():
            try:
                data = json.loads(path.read_text())
                # Strip private keys (_order, _standard, etc.)
                return {k: v for k, v in data.items() if not k.startswith("_")}
            except (json.JSONDecodeError, OSError):
                continue
    return dict(BUILTIN_DEFAULTS)


SERVICES = load_services()


# ── tmux helpers (same proven calls as launcher.py, no WSL prefix) ──
def tmux_session_exists(session):
    try:
        r = subprocess.run(["tmux", "has-session", "-t", session],
                           capture_output=True, text=True, timeout=3)
        return r.returncode == 0
    except Exception:
        return False


def port_open(port):
    """TCP health check — same as launcher.py _check_health for port>0."""
    if not port:
        return False
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        res = s.connect_ex(("127.0.0.1", port))
        s.close()
        return res == 0
    except Exception:
        return False


def is_running(key):
    """A service counts as running if its tmux session exists OR its port is open.
    Port-open catches servers started outside tmux too."""
    svc = SERVICES.get(key)
    if not svc:
        return False
    if tmux_session_exists(svc["tmux_session"]):
        return True
    return port_open(svc.get("port", 0))


# ── Shared start helper (used by /start route AND boot-start thread) ──
def start_service_tmux(key):
    """Start a service's tmux session. Returns (ok: bool, error: str|None)."""
    svc = SERVICES.get(key)
    if not svc:
        return False, f"unknown service '{key}'"
    if tmux_session_exists(svc["tmux_session"]):
        return True, None  # idempotent — already running

    log_file = os.path.expanduser(svc.get("log_file", f"~/ai-lab-launcher/logs/{key}.log"))
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    command = svc["command"]

    # Same launch pattern as launcher.py _start_service (bash -c, tee to log,
    # tail -f /dev/null + wait to keep the session alive after the process exits)
    tmux_cmd = (
        f"bash -c 'export PYTHONUNBUFFERED=1; {command} 2>&1 | tee {log_file}; "
        f"tail -f /dev/null & wait'"
    )
    try:
        subprocess.run(
            ["tmux", "new-session", "-d", "-s", svc["tmux_session"],
             "-x", "220", "-y", "60", tmux_cmd],
            check=True, capture_output=True, text=True, timeout=10,
        )
        return True, None
    except subprocess.CalledProcessError as e:
        return False, f"tmux new-session failed: {e.stderr or e}"
    except FileNotFoundError:
        return False, "tmux not found"
    except subprocess.TimeoutExpired:
        return False, "tmux new-session timed out"


# ── Boot-start: standard group, sequenced with health waits ──────
def load_standard_group():
    """Read the _standard key list from raw services.json (load_services strips _ keys)."""
    try:
        data = json.loads(SERVICES_FILE.read_text())
        std = data.get("_standard", [])
        return [k for k in std if k in SERVICES]
    except (OSError, json.JSONDecodeError):
        return []


def _log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def wait_for_service(key, timeout_s=600, poll_s=5):
    """Poll until the service's port answers. Returns True if healthy in time.
    Note: the tmux session stays alive even if the server process dies
    (tail -f guard), so the port is the only reliable health signal."""
    svc = SERVICES.get(key, {})
    port = svc.get("port", 0)
    if not port:
        return True  # portless service — session existence is the check
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(poll_s)
    return False


def boot_start_standard():
    """Start the _standard group in order, waiting for each to be healthy
    before starting the next (VRAM-safe sequencing). Runs in a daemon thread
    so the API server binds immediately."""
    group = load_standard_group()
    if not group:
        _log("boot-start: no _standard group found — nothing to do")
        return
    _log(f"boot-start: starting standard group: {', '.join(group)}")
    for key in group:
        name = SERVICES[key].get("name", key)
        if is_running(key):
            _log(f"boot-start: '{name}' already running — skipping")
            continue
        ok, err = start_service_tmux(key)
        if not ok:
            _log(f"boot-start: FAILED to start '{name}': {err} — aborting chain")
            return
        _log(f"boot-start: '{name}' launched — waiting for health (port "
             f"{SERVICES[key].get('port')}, up to 600s)...")
        if not wait_for_service(key):
            _log(f"boot-start: '{name}' did not become healthy in time — "
                 f"aborting remaining chain (check log: "
                 f"{os.path.expanduser(SERVICES[key].get('log_file', ''))})")
            return
        _log(f"boot-start: '{name}' healthy ✓")
    _log("boot-start: standard group fully up ✓")


# ── Routes ────────────────────────────────────────────────────────
@app.route("/health")
def health():
    return jsonify({"ok": True, "services_count": len(SERVICES), "pid": os.getpid()})


@app.route("/status")
def status():
    out = {}
    for key, svc in SERVICES.items():
        port = svc.get("port", 0)
        out[key] = {
            "name": svc.get("name", key),
            "port": port,
            "running": is_running(key),
            "port_open": port_open(port) if port else False,
            "tmux_session": svc.get("tmux_session", ""),
        }
    return jsonify({"services": out})


@app.route("/services")
def services():
    return jsonify({"services": SERVICES})


@app.route("/reload", methods=["POST"])
def reload_services():
    """fix #1 (2026-12-19): refresh the in-memory SERVICES cache from services.json
    WITHOUT a process restart. The old workflow required restarting the API, whose
    --boot-start-standard flag then cycled the whole service stack. Now: edit the
    file, POST /reload, done — services keep running."""
    global SERVICES
    SERVICES = load_services()
    _log(f"reload: SERVICES cache refreshed from disk ({len(SERVICES)} services)")
    return jsonify({"ok": True, "services_count": len(SERVICES)})


@app.route("/services/<key>", methods=["PUT"])
def put_service(key):
    """fix #5 (2026-12-19): single-writer service edit. The GUI (or curl) sends the
    full definition; we validate, update the live cache, and read-modify-write the
    file (preserving _order/_standard metadata). One owner keeps cache and file in
    sync instead of two processes racing on the same JSON."""
    global SERVICES
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "expected JSON object"}), 400
    missing = [f for f in ("name", "port", "tmux_session", "command") if f not in data]
    if missing:
        return jsonify({"ok": False, "error": f"missing fields: {missing}"}), 400
    definition = {k: v for k, v in data.items() if not k.startswith("_")}
    SERVICES[key] = definition
    try:
        file_data = {}
        if SERVICES_FILE.exists():
            try:
                file_data = json.loads(SERVICES_FILE.read_text())
            except (json.JSONDecodeError, OSError):
                file_data = {}
        file_data[key] = definition
        order = file_data.get("_order")
        if not isinstance(order, list):
            order = [k for k in file_data if not k.startswith("_")]
        if key not in order:
            order.append(key)
        file_data["_order"] = order
        SERVICES_FILE.write_text(json.dumps(file_data, indent=2))
    except OSError as e:
        return jsonify({"ok": False, "error": f"file write failed: {e}"}), 500
    _log(f"put_service: '{key}' updated via API (cache + file in sync)")
    return jsonify({"ok": True, "key": key})


@app.route("/start/<key>", methods=["POST"])
def start(key):
    svc = SERVICES.get(key)
    if not svc:
        return jsonify({"ok": False, "error": f"unknown service '{key}'"}), 404

    # Idempotent guard — same as launcher.py
    if tmux_session_exists(svc["tmux_session"]):
        return jsonify({"ok": True, "key": key, "already_running": True,
                        "message": f"'{svc.get('name', key)}' already running"})

    ok, err = start_service_tmux(key)
    if not ok:
        return jsonify({"ok": False, "key": key, "error": err}), 500

    return jsonify({"ok": True, "key": key, "started": True,
                    "message": f"starting '{svc.get('name', key)}' (tmux session {svc['tmux_session']})"})


@app.route("/stop/<key>", methods=["POST"])
def stop(key):
    svc = SERVICES.get(key)
    if not svc:
        return jsonify({"ok": False, "error": f"unknown service '{key}'"}), 404

    session = svc["tmux_session"]
    if not tmux_session_exists(session):
        # Not in tmux — maybe started elsewhere. Try port-based note.
        return jsonify({"ok": True, "key": key, "not_in_tmux": True,
                        "message": f"'{svc.get('name', key)}' not running in tmux "
                                   f"(may be running outside the launcher)"})

    # Graceful: Ctrl+C, give it a moment, then kill the session if still alive.
    try:
        subprocess.run(["tmux", "send-keys", "-t", session, "C-c"],
                       capture_output=True, text=True, timeout=3)
    except Exception:
        pass

    import time
    time.sleep(2)
    killed = False
    if tmux_session_exists(session):
        try:
            subprocess.run(["tmux", "kill-session", "-t", session],
                           capture_output=True, text=True, timeout=3)
            killed = True
        except Exception:
            pass

    return jsonify({"ok": True, "key": key, "stopped": True, "force_killed": killed,
                    "message": f"stopped '{svc.get('name', key)}'"})


@app.route("/shutdown", methods=["POST"])
def shutdown():
    """Graceful stop of the standard group (used by systemd ExecStop).
    Sends Ctrl+C to each tmux session, waits briefly, kills stragglers."""
    group = load_standard_group()
    stopped = []
    for key in reversed(group):
        svc = SERVICES.get(key)
        if not svc:
            continue
        session = svc["tmux_session"]
        if not tmux_session_exists(session):
            continue
        try:
            subprocess.run(["tmux", "send-keys", "-t", session, "C-c"],
                           capture_output=True, text=True, timeout=3)
            stopped.append(key)
        except Exception:
            pass
    # Give servers a moment to shut down cleanly, then kill anything left
    time.sleep(3)
    killed = []
    for key in stopped:
        session = SERVICES[key]["tmux_session"]
        if tmux_session_exists(session):
            try:
                subprocess.run(["tmux", "kill-session", "-t", session],
                               capture_output=True, text=True, timeout=3)
                killed.append(key)
            except Exception:
                pass
    return jsonify({"ok": True, "grace_sent": stopped, "force_killed": killed,
                    "message": f"shutdown complete ({len(stopped)} stopped, {len(killed)} force-killed)"})


@app.route("/logs/<key>")
def logs(key):
    lines = request.args.get("lines", "100", type=int)
    svc = SERVICES.get(key)
    if not svc:
        return jsonify({"ok": False, "error": f"unknown service '{key}'"}), 404

    session = svc["tmux_session"]
    if not tmux_session_exists(session):
        return jsonify({"ok": False, "key": key,
                        "error": "service not running in tmux (no session)"}), 404
    try:
        r = subprocess.run(
            ["tmux", "capture-pane", "-t", session, "-J", "-p", "-S", f"-{lines}"],
            capture_output=True, text=True, timeout=3,
        )
        output = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", r.stdout).strip()
        return jsonify({"ok": True, "key": key, "output": output or "(empty session)"})
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "key": key, "error": "timeout reading terminal"}), 500
    except Exception as e:
        return jsonify({"ok": False, "key": key, "error": str(e)}), 500


# ── Main ──────────────────────────────────────────────────────────
if __name__ == "__main__":
    boot_start = "--boot-start-standard" in sys.argv or \
        os.environ.get("AILAB_BOOT_START", "") == "1"

    print(f"AI Lab Launcher API — headless controller")
    print(f"  services.json : {SERVICES_FILE if SERVICES_FILE.exists() else '(missing — using built-in defaults)'}")
    print(f"  services      : {', '.join(SERVICES.keys())}")
    print(f"  boot-start    : {'standard group ON' if boot_start else 'off'}")
    print(f"  listening     : http://{API_HOST}:{API_PORT}")
    print(f"  endpoints     : /health /status /services /start/<key> /stop/<key> /logs/<key> /shutdown")

    if boot_start:
        t = threading.Thread(target=boot_start_standard, daemon=True)
        t.start()

    app.run(host=API_HOST, port=API_PORT, debug=False)
