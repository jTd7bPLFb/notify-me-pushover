#!/usr/bin/env python3
"""
notifyhook.py -- receive webhooks from the android app jinweijie/notify-me
                  (calls + SMS), log them, and forward to Pushover.

Stdlib only. No pip installs.

The notify-me app posts a JSON body configured as a template, default:

  {"type": "<TYPE>", "sender": "<SENDER>", "message": "<MESSAGE>", "timestamp": "<TIMESTAMP>"}

We do NOT trust that schema. Everything is logged raw, then parsed
defensively, so an unknown tag or a changed template never loses data.

Endpoints:
  POST /hook            webhook from notify-me
  GET  /health          liveness probe

Auth: shared secret in the header named by HOOK_TOKEN_HEADER (default
  X-Hook-Token). If no token is configured the endpoint refuses every
  request except from 127.0.0.1 (so you must set a token to expose it).

Config: env file passed as argv[1], or HOOK_ENV, or ./.env
  PUSHOVER_APP_TOKEN=...
  PUSHOVER_USER_KEY=...
  HOOK_TOKEN=...
  HOOK_TOKEN_HEADER=X-Hook-Token   (optional)
  LOG_FILE=./notifyhook.jsonl      (optional)
  PUSHOVER_DEVICE=                 (optional, restrict to a device)
  PUSHOVER_SOUND=                  (optional)
  PUSHOVER_PRIORITY=0              (optional, default 0; -2..2)
  DRY_RUN=0                        (1 = log only, never call Pushover)
  LISTEN_ADDR=127.0.0.1            (optional)
  LISTEN_PORT=8099                 (optional)
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"

# ---------------------------------------------------------------- config


def load_env(path):
    """Minimal .env reader: KEY=VALUE lines, # comments, no quoting tricks."""
    cfg = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                cfg[key.strip()] = val.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return cfg


def cfg_get(cfg, key, default=None):
    return os.environ.get(key) or cfg.get(key) or default


# ---------------------------------------------------------------- logging

LOG_LOCK = threading.Lock()


def log_record(path, record):
    """One JSON object per line, append-only. Never raises."""
    line = json.dumps(record, ensure_ascii=False, default=str)
    with LOG_LOCK:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception as exc:  # disk full, permissions, whatever
            sys.stderr.write("log write failed: %s\n" % exc)
            sys.stderr.write(line + "\n")


# ---------------------------------------------------------------- parsing

# The app's template tags. We try them case-insensitively and also try a
# few obvious aliases, because the README documents "<TYPE>" without
# saying what values it takes.
TYPE_KEYS = ("type", "event", "kind")
SENDER_KEYS = ("sender", "from", "number", "phone", "address")
MESSAGE_KEYS = ("message", "text", "body", "content")
TS_KEYS = ("timestamp", "ts", "time", "date")


def pick(obj, keys):
    for k in keys:
        for candidate in (k, k.upper(), k.capitalize()):
            if candidate in obj and obj[candidate] not in (None, ""):
                return obj[candidate]
    return None


def parse_payload(raw):
    """Best-effort: JSON object if possible, else {'raw': ...}."""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    # maybe form-encoded
    try:
        parsed = urllib.parse.parse_qs(raw, keep_blank_values=True)
        if parsed:
            return {k: (v[0] if len(v) == 1 else v) for k, v in parsed.items()}
    except Exception:
        pass
    return {"raw": raw}


def classify(obj):
    """Normalize into (kind, sender, message, timestamp). kind is 'call',
    'sms', or 'unknown'."""
    kind_raw = pick(obj, TYPE_KEYS)
    kind = "unknown"
    if kind_raw is not None:
        s = str(kind_raw).lower()
        if "call" in s or "miss" in s or "ring" in s:
            kind = "call"
        elif "sms" in s or "message" in s or "text" in s:
            kind = "sms"
        else:
            kind = s or "unknown"

    sender = pick(obj, SENDER_KEYS)
    message = pick(obj, MESSAGE_KEYS)
    ts = pick(obj, TS_KEYS)

    return kind, sender, message, ts


def pushover_body(kind, sender, message, ts, cfg):
    """Build the Pushover form payload. Keep it readable on the lock screen."""
    if kind == "call":
        title = "Missed call" if "miss" in str(message or "").lower() else "Incoming call"
    elif kind == "sms":
        title = "SMS"
    else:
        title = "Phone event"

    if sender:
        title = "%s: %s" % (title, sender)

    body = message if message else "(no message body)"

    data = {
        "token": cfg_get(cfg, "PUSHOVER_APP_TOKEN", ""),
        "user": cfg_get(cfg, "PUSHOVER_USER_KEY", ""),
        "title": title,
        "message": str(body)[:1024],
    }
    for key, env in (
        ("device", "PUSHOVER_DEVICE"),
        ("sound", "PUSHOVER_SOUND"),
        ("priority", "PUSHOVER_PRIORITY"),
    ):
        val = cfg_get(cfg, env)
        if val:
            data[key] = val
    return data


def send_pushover(data, cfg, timeout=15):
    """POST to Pushover. Returns (ok, detail). Never raises."""
    if cfg_get(cfg, "DRY_RUN") in ("1", "true", "yes"):
        return True, "dry-run"
    if not data.get("token") or not data.get("user"):
        return False, "missing PUSHOVER_APP_TOKEN / PUSHOVER_USER_KEY"

    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        PUSHOVER_URL, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "User-Agent": "notifyhook/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, "http %d" % resp.status
    except urllib.error.HTTPError as exc:
        return False, "http %d: %s" % (exc.code, exc.read()[:200])
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------- handler

CFG = {}
LOG_FILE = "notifyhook.jsonl"


class Handler(BaseHTTPRequestHandler):
    server_version = "notifyhook/1.0"

    def _send(self, code, payload=b"ok", ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _auth_ok(self):
        token = cfg_get(CFG, "HOOK_TOKEN")
        header = cfg_get(CFG, "HOOK_TOKEN_HEADER", "X-Hook-Token")
        if not token:
            # No token configured: allow only the loopback peer.
            return self.client_address[0] in ("127.0.0.1", "::1")
        return self.headers.get(header, "") == token

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            self._send(200, b'{"ok":true}\n', "application/json")
        else:
            self._send(404, b"not found\n")

    def do_POST(self):
        if self.path.rstrip("/") != "/hook":
            self._send(404, b"not found\n")
            return

        if not self._auth_ok():
            log_record(LOG_FILE, {
                "received_at": datetime.now(timezone.utc).isoformat(),
                "remote": self.client_address[0],
                "rejected": "bad or missing hook token",
                "path": self.path,
            })
            self._send(403, b"forbidden\n")
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length > 65536:  # 64 KiB cap; notify-me sends tiny bodies
            self._send(413, b"too large\n")
            return
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""

        received_at = datetime.now(timezone.utc).isoformat()
        obj = parse_payload(raw)
        kind, sender, message, ts = classify(obj)

        record = {
            "received_at": received_at,
            "remote": self.client_address[0],
            "kind": kind,
            "sender": sender,
            "message": message,
            "timestamp": ts,
            "raw_body": raw,
        }

        # Log once, after the Pushover attempt, so the log line carries the
        # outcome too. Pushover is best-effort; the log is not, so write it
        # even if the push fails (or the process is about to die).
        data = pushover_body(kind, sender, message, ts, CFG)
        ok, detail = send_pushover(data, CFG)
        record["pushover_ok"] = ok
        record["pushover_detail"] = detail
        log_record(LOG_FILE, record)

        # Always 200 after logging: the phone should not retry-storm because
        # Pushover was down. A failed Pushover is our problem, not the phone's.
        self._send(200, b'{"ok":true}\n', "application/json")

    def log_message(self, fmt, *args):
        # Keep the default stderr access log, but route it through our format.
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main():
    global CFG, LOG_FILE

    env_path = (
        sys.argv[1] if len(sys.argv) > 1
        else os.environ.get("HOOK_ENV", "./.env")
    )
    CFG = load_env(env_path)
    LOG_FILE = cfg_get(CFG, "LOG_FILE", "./notifyhook.jsonl")

    addr = cfg_get(CFG, "LISTEN_ADDR", "127.0.0.1")
    port = int(cfg_get(CFG, "LISTEN_PORT", "8099"))

    if not cfg_get(CFG, "HOOK_TOKEN"):
        sys.stderr.write(
            "WARNING: no HOOK_TOKEN set -- requests accepted only from "
            "127.0.0.1. Set HOOK_TOKEN to accept remote webhooks.\n")
    if not cfg_get(CFG, "PUSHOVER_APP_TOKEN") or not cfg_get(CFG, "PUSHOVER_USER_KEY"):
        sys.stderr.write(
            "WARNING: PUSHOVER_APP_TOKEN / PUSHOVER_USER_KEY not set -- "
            "events will be logged but not pushed.\n")

    httpd = ThreadingHTTPServer((addr, port), Handler)
    sys.stderr.write("notifyhook listening on http://%s:%d\n" % (addr, port))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
