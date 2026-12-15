#!/usr/bin/env python3
"""Jarvis relay: runs on YOUR computer, bridges Supabase <-> local OpenJarvis.

Your phone/web app writes a message to Supabase. This helper picks it up, asks the
local OpenJarvis (`jarvis serve`, OpenAI-compatible API), and writes the reply back
a few times per second so the app shows it typing live.

It signs in as YOU (email + password), so it never needs your Supabase service key.
Only Python 3.8+ is required (no pip installs).

First run:  python jarvis_relay.py     (it asks for the settings and saves them)
"""
import getpass
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG_PATH = HERE / "relay_config.json"
KEYS = ["SUPABASE_URL", "SUPABASE_ANON_KEY", "JARVIS_EMAIL", "JARVIS_PASSWORD",
        "JARVIS_URL", "JARVIS_CMD", "JARVIS_DIR", "JARVIS_MODEL"]


# ---------------------------------------------------------------- config
def load_config():
    cfg = {}
    if CFG_PATH.exists():
        cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    for k in KEYS:
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    changed = False

    def ask(key, prompt, secret=False, default=""):
        nonlocal changed
        if key in cfg and cfg[key] is not None:
            return
        if not sys.stdin.isatty():
            cfg[key] = default
            return
        val = (getpass.getpass(prompt) if secret else input(prompt)).strip()
        cfg[key] = val or default
        changed = True

    ask("SUPABASE_URL", "Supabase project URL (https://xxxx.supabase.co): ")
    ask("SUPABASE_ANON_KEY", "Supabase anon/public key: ")
    ask("JARVIS_EMAIL", "Your app login email: ")
    ask("JARVIS_PASSWORD", "Your app login password: ", secret=True)
    ask("JARVIS_URL", "OpenJarvis address [http://localhost:8000]: ", default="http://localhost:8000")
    ask("JARVIS_CMD", "Command to start Jarvis if it isn't running (blank = I start it myself)\n"
                      "  e.g.  uv run jarvis serve   : ")
    ask("JARVIS_DIR", "Folder to run that command in (your OpenJarvis folder, blank = here): ")
    ask("JARVIS_MODEL", "Model name (blank = first model Jarvis offers): ")
    if changed:
        CFG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        try:
            os.chmod(CFG_PATH, 0o600)
        except Exception:
            pass
        print(f"Saved settings to {CFG_PATH}  (contains your password; keep it private)")
    cfg["SUPABASE_URL"] = cfg["SUPABASE_URL"].rstrip("/")
    cfg["JARVIS_URL"] = (cfg.get("JARVIS_URL") or "http://localhost:8000").rstrip("/")
    return cfg


# ---------------------------------------------------------------- http / supabase
def http(method, url, headers=None, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code} from {url.split('?')[0]}: {detail}") from None


class Supa:
    def __init__(self, cfg):
        self.url = cfg["SUPABASE_URL"]
        self.key = cfg["SUPABASE_ANON_KEY"]
        self.email = cfg["JARVIS_EMAIL"]
        self.pw = cfg["JARVIS_PASSWORD"]
        self.access = None
        self.refresh = None
        self.exp = 0

    def _auth(self, grant, payload):
        d = http("POST", f"{self.url}/auth/v1/token?grant_type={grant}", {"apikey": self.key}, payload)
        self.access = d["access_token"]
        self.refresh = d.get("refresh_token")
        self.exp = time.time() + d.get("expires_in", 3600)

    def ensure(self):
        if self.access and time.time() < self.exp - 60:
            return
        if self.access and self.refresh:
            try:
                self._auth("refresh_token", {"refresh_token": self.refresh})
                return
            except Exception:
                pass
        self._auth("password", {"email": self.email, "password": self.pw})

    def rest(self, method, path, body=None, prefer=None):
        self.ensure()
        h = {"apikey": self.key, "Authorization": "Bearer " + self.access}
        if prefer:
            h["Prefer"] = prefer
        return http(method, f"{self.url}/rest/v1/{path}", h, body)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


_last_beat = 0.0


def beat(sb, force=False):
    global _last_beat
    if force or time.time() - _last_beat > 10:
        _last_beat = time.time()
        try:
            sb.rest("POST", "devices?on_conflict=user_id", {"last_seen": now_iso()},
                    "resolution=merge-duplicates,return=minimal")
        except Exception as e:
            print("heartbeat failed:", e)


# ---------------------------------------------------------------- jarvis
_proc = None


def jarvis_up(cfg):
    try:
        urllib.request.urlopen(cfg["JARVIS_URL"] + "/v1/models", timeout=3).read()
        return True
    except Exception:
        return False


def ensure_jarvis(cfg, wait=90):
    global _proc
    if jarvis_up(cfg):
        return True
    cmd = cfg.get("JARVIS_CMD")
    if not cmd:
        return False
    if _proc is None or _proc.poll() is not None:
        print("Starting Jarvis:", cmd)
        try:
            _proc = subprocess.Popen(shlex.split(cmd, posix=(os.name != "nt")),
                                     cwd=cfg.get("JARVIS_DIR") or None,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            print("Could not start Jarvis:", e)
            return False
    end = time.time() + wait
    while time.time() < end:
        if jarvis_up(cfg):
            return True
        time.sleep(2)
    return False


def pick_model(cfg):
    if cfg.get("JARVIS_MODEL"):
        return cfg["JARVIS_MODEL"]
    try:
        d = json.loads(urllib.request.urlopen(cfg["JARVIS_URL"] + "/v1/models", timeout=5).read())
        return d["data"][0]["id"]
    except Exception:
        return None


def jarvis_chat(cfg, msgs, on_delta):
    body = {"messages": msgs, "stream": True}
    model = pick_model(cfg)
    if model:
        body["model"] = model
    req = urllib.request.Request(cfg["JARVIS_URL"] + "/v1/chat/completions",
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        if "event-stream" in r.headers.get("Content-Type", ""):
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                d = line[5:].strip()
                if not d or d == "[DONE]":
                    continue
                try:
                    delta = json.loads(d)["choices"][0]["delta"].get("content")
                except Exception:
                    continue
                if delta:
                    on_delta(delta)
        else:
            on_delta(json.loads(r.read())["choices"][0]["message"]["content"])


# ---------------------------------------------------------------- main work
def handle(sb, cfg, msg):
    cid = msg["conversation_id"]
    rows = sb.rest("GET", f"messages?conversation_id=eq.{cid}&order=created_at.asc&limit=100") or []
    hist = []
    for r in rows:
        if r["status"] == "error" or not r["content"]:
            continue
        hist.append({"role": r["role"], "content": r["content"]})
        if r["id"] == msg["id"]:
            break
    hist = hist[-30:]

    a = sb.rest("POST", "messages", {"conversation_id": cid, "role": "assistant",
                                      "content": "", "status": "streaming"},
                "return=representation")[0]
    aid = a["id"]
    state = {"buf": "", "last": 0.0}

    def patch(fields):
        sb.rest("PATCH", f"messages?id=eq.{aid}", fields, "return=minimal")

    def on_delta(d):
        state["buf"] += d
        beat(sb)
        if time.time() - state["last"] > 0.7:
            state["last"] = time.time()
            patch({"content": state["buf"]})

    try:
        if not jarvis_up(cfg) and not ensure_jarvis(cfg):
            raise RuntimeError("OpenJarvis isn't running on this computer (start it with `jarvis serve`).")
        jarvis_chat(cfg, hist, on_delta)
        patch({"content": state["buf"] or "(no response)", "status": "done"})
    except Exception as e:
        print("Error:", e)
        patch({"content": (state["buf"] + "\n\n" if state["buf"] else "") + f"⚠ {e}", "status": "error"})
    sb.rest("PATCH", f"messages?id=eq.{msg['id']}", {"status": "done"}, "return=minimal")


def main():
    cfg = load_config()
    sb = Supa(cfg)
    sb.ensure()
    print("Signed in to Supabase as", cfg["JARVIS_EMAIL"])
    if ensure_jarvis(cfg, wait=60):
        print("OpenJarvis is running at", cfg["JARVIS_URL"])
    else:
        print("OpenJarvis not reachable yet; will retry when a message arrives.")
    # recover from a previous crash
    try:
        sb.rest("PATCH", "messages?role=eq.assistant&status=in.(streaming,processing)",
                {"status": "error"}, "return=minimal")
        sb.rest("PATCH", "messages?role=eq.user&status=eq.processing",
                {"status": "done"}, "return=minimal")
    except Exception as e:
        print("cleanup skipped:", e)
    beat(sb, force=True)
    print("Waiting for messages. Press Ctrl+C to stop.")
    while True:
        try:
            beat(sb)
            rows = sb.rest("GET", "messages?role=eq.user&status=eq.pending&order=created_at.asc&limit=5") or []
            for m in rows:
                got = sb.rest("PATCH", f"messages?id=eq.{m['id']}&status=eq.pending",
                              {"status": "processing"}, "return=representation")
                if got:
                    print("Message:", m["content"][:60].replace("\n", " "))
                    handle(sb, cfg, got[0])
        except KeyboardInterrupt:
            raise
        except Exception as e:
            print("loop error:", e)
            time.sleep(5)
        time.sleep(1.5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
