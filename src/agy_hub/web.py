#!/usr/bin/env python3
"""
agy-hub WebApp backend: REST API + zero-dependency RFC 6455 WebSocket PTY terminal.

Provides a complete browser-based control center for all AGY, Codex (llmbox),
and headless resident (Lark Bot) sessions managed by agy-hub.
"""

from __future__ import annotations

import argparse
import base64
import collections
import datetime
import fcntl
import getpass
import gzip
import hashlib
import hmac
import json
import os
import pathlib
import pty
import random
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

# Ensure sibling import works whether invoked as module or script
_THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

# In root devbox/container environments (non-interactive wsh launch skips .bashrc),
# Claude Code refuses --dangerously-skip-permissions unless IS_SANDBOX=1 is set.
if hasattr(os, "geteuid") and os.geteuid() == 0:
    os.environ.setdefault("IS_SANDBOX", "1")

from agy_hub import hub as _hub  # noqa: E402
from agy_hub import cc_state as _cc_state  # noqa: E402
from agy_hub import statusline as _statusline  # noqa: E402
from agy_hub import webpush as _webpush  # noqa: E402
from agy_hub import relay as _relay  # noqa: E402

_WEBPUSH_STORE = _webpush.WebPushStore(_hub.HUB_DATA_DIR / "webpush.json")
_PUSH_VISIBILITY_LOCK = threading.Lock()
_PUSH_CLIENT_VISIBLE: Dict[str, Any] = {"ts": 0.0, "visible": False, "conv_id": ""}
_PUSH_COOLDOWN_LOCK = threading.Lock()
_PUSH_LAST_SENT: Dict[str, float] = {}

_RELAY = _relay.NodeRelay(_hub.HUB_DATA_DIR)

# --- Optional LAN Password Authentication (~/.agy-hub/web-auth.json) ---
_WEB_AUTH_COOKIE = "agy_hub_auth"
_WEB_AUTH_CACHE_LOCK = threading.Lock()
_WEB_AUTH_CACHE: Dict[str, Any] = {"path": "", "sig": None, "cfg": None}
_WEB_AUTH_FAIL_LOCK = threading.Lock()
_WEB_AUTH_FAILS: Dict[str, List[float]] = {}
_WEB_AUTH_MAX_FAILS = 5
_WEB_AUTH_WINDOW_S = 300.0
_LOOPBACK_IPS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

_AUTH_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover">
<title>AGY Hub · 访问验证</title>
<style>
  :root { color-scheme: light dark; --bg:#f5f6f8; --card:#fff; --ink:#14171f; --ink2:#647084; --line:#e2e6ee; --acc:#2563eb; --err:#dc2626; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#0d1017; --card:#151923; --ink:#edf1f7; --ink2:#8b95a7; --line:#262d3d; --acc:#3b82f6; --err:#f87171; }
  }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100dvh; display:flex; align-items:center; justify-content:center; padding:20px; background:var(--bg); color:var(--ink); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }
  .card { width:100%; max-width:340px; background:var(--card); border:1px solid var(--line); border-radius:16px; padding:26px 22px 22px; box-shadow:0 12px 32px rgba(0,0,0,.08); }
  .hdr { display:flex; align-items:center; gap:10px; margin-bottom:6px; }
  .ico { width:34px; height:34px; border-radius:10px; background:color-mix(in srgb, var(--acc) 14%, transparent); color:var(--acc); display:flex; align-items:center; justify-content:center; font-size:17px; }
  h1 { margin:0; font-size:18px; font-weight:650; }
  p { margin:0 0 18px; font-size:13px; color:var(--ink2); line-height:1.5; }
  input { width:100%; height:44px; padding:0 12px; border-radius:10px; border:1px solid var(--line); background:var(--bg); color:var(--ink); font-size:16px; outline:none; }
  input:focus { border-color:var(--acc); }
  button { width:100%; height:44px; margin-top:12px; border:none; border-radius:10px; background:var(--acc); color:#fff; font-size:15px; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.6; }
  .err { margin-top:10px; font-size:12.5px; color:var(--err); min-height:18px; }
</style>
</head>
<body>
<form class="card" id="f" autocomplete="on">
  <div class="hdr"><div class="ico">🔒</div><h1>AGY Hub</h1></div>
  <p>请输入访问密码以继续使用（本机免密，局域网设备验证一次后 30 天内免输）。</p>
  <input type="text" name="username" value="agy-hub" autocomplete="username" style="display:none">
  <input id="pw" name="password" type="password" placeholder="输入访问密码" autocomplete="current-password" autofocus required>
  <button id="btn" type="submit">进入 AGY Hub</button>
  <div class="err" id="err"></div>
</form>
<script>
document.getElementById('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  const pw = document.getElementById('pw').value;
  const btn = document.getElementById('btn');
  const err = document.getElementById('err');
  err.textContent = '';
  btn.disabled = true;
  try {
    const r = await fetch('/api/auth/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({password: pw})
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok && d.ok) {
      location.reload();
      return;
    }
    err.textContent = d.detail || '密码错误，请重试';
  } catch {
    err.textContent = '网络请求失败，请检查 Wi-Fi 连接';
  } finally {
    btn.disabled = false;
  }
});
</script>
</body>
</html>"""


def _web_auth_path() -> pathlib.Path:
    return _hub.HUB_DATA_DIR / "web-auth.json"


def _load_web_auth_cfg() -> Optional[Dict[str, Any]]:
    p = _web_auth_path()
    p_str = str(p)
    try:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        with _WEB_AUTH_CACHE_LOCK:
            _WEB_AUTH_CACHE.update({"path": p_str, "sig": None, "cfg": None})
        return None
    with _WEB_AUTH_CACHE_LOCK:
        if _WEB_AUTH_CACHE["path"] == p_str and _WEB_AUTH_CACHE["sig"] == sig:
            return _WEB_AUTH_CACHE["cfg"]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("enabled"):
            data = None
    except Exception:
        data = None
    with _WEB_AUTH_CACHE_LOCK:
        _WEB_AUTH_CACHE.update({"path": p_str, "sig": sig, "cfg": data})
    return data


def set_web_auth_password(password: str, *, allow_localhost: bool = True, session_ttl_days: int = 30) -> pathlib.Path:
    pw = str(password or "")
    if len(pw) < 4:
        raise ValueError("密码长度至少需要 4 位")
    salt = secrets.token_hex(16)
    pw_hash = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), 120_000).hex()
    cfg = {
        "enabled": True,
        "password_salt": salt,
        "password_hash": pw_hash,
        "session_secret": secrets.token_hex(32),
        "allow_localhost": bool(allow_localhost),
        "session_ttl_days": max(1, int(session_ttl_days)),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    p = _web_auth_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    with _WEB_AUTH_CACHE_LOCK:
        _WEB_AUTH_CACHE.update({"path": str(p), "sig": None, "cfg": None})
    return p


def _verify_web_password(password: str, cfg: Dict[str, Any]) -> bool:
    salt_hex = str(cfg.get("password_salt") or "")
    expected_hex = str(cfg.get("password_hash") or "")
    if not salt_hex or not expected_hex or not password:
        return False
    try:
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 120_000).hex()
        return hmac.compare_digest(got, expected_hex)
    except Exception:
        return False


def _sign_auth_cookie(cfg: Dict[str, Any]) -> Tuple[str, int]:
    ttl_days = max(1, int(cfg.get("session_ttl_days") or 30))
    max_age = ttl_days * 86400
    exp = int(time.time()) + max_age
    secret = str(cfg.get("session_secret") or "").encode("utf-8")
    sig = hmac.new(secret, str(exp).encode("ascii"), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}", max_age


def _verify_auth_cookie(cookie_header: str, cfg: Dict[str, Any]) -> bool:
    if not cookie_header:
        return False
    secret = str(cfg.get("session_secret") or "").encode("utf-8")
    if not secret:
        return False
    try:
        jar = SimpleCookie()
        jar.load(cookie_header)
        morsel = jar.get(_WEB_AUTH_COOKIE)
        if not morsel:
            return False
        val = str(morsel.value or "")
        exp_s, sig = val.split(".", 1)
        if int(exp_s) < int(time.time()):
            return False
        expected = hmac.new(secret, exp_s.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


def _check_auth_rate_limit(ip: str) -> Tuple[bool, int]:
    now = time.time()
    with _WEB_AUTH_FAIL_LOCK:
        arr = [t for t in _WEB_AUTH_FAILS.get(ip, []) if (now - t) < _WEB_AUTH_WINDOW_S]
        _WEB_AUTH_FAILS[ip] = arr
        if len(arr) >= _WEB_AUTH_MAX_FAILS:
            retry_s = max(1, int(_WEB_AUTH_WINDOW_S - (now - arr[0])))
            return False, retry_s
    return True, 0


def _record_auth_failure(ip: str) -> None:
    now = time.time()
    with _WEB_AUTH_FAIL_LOCK:
        arr = [t for t in _WEB_AUTH_FAILS.get(ip, []) if (now - t) < _WEB_AUTH_WINDOW_S]
        arr.append(now)
        _WEB_AUTH_FAILS[ip] = arr


def _clear_auth_failure(ip: str) -> None:
    with _WEB_AUTH_FAIL_LOCK:
        _WEB_AUTH_FAILS.pop(ip, None)
# Set by `agy-hub node connect`: this process is an edge node's private web server, not the Hub.
_NODE_MODE: Dict[str, Any] = {"enabled": False, "node_id": ""}

_CAFFEINATE_LOCK = threading.Lock()
_CAFFEINATE_PROC: Optional[subprocess.Popen] = None
_CAFFEINATE_STATE_FILE = _hub.HUB_DATA_DIR / "caffeinate.json"
_CAFFEINATE_MAX_DURATION_S = 86400 * 7  # cap timed caffeinate at 7 days


def _caffeinate_supported() -> bool:
    return sys.platform == "darwin" and bool(shutil.which("caffeinate"))


def _pid_is_caffeinate(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        out = subprocess.check_output(["ps", "-p", str(pid), "-o", "comm="], text=True, stderr=subprocess.DEVNULL, timeout=2)
        return "caffeinate" in out.strip().lower()
    except Exception:
        return False


def _read_caffeinate_state_locked() -> Dict[str, Any]:
    global _CAFFEINATE_PROC
    if _CAFFEINATE_PROC is not None and _CAFFEINATE_PROC.poll() is not None:
        _CAFFEINATE_PROC = None
    try:
        raw = json.loads(_CAFFEINATE_STATE_FILE.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _write_caffeinate_state_locked(data: Optional[Dict[str, Any]]) -> None:
    try:
        if not data:
            _CAFFEINATE_STATE_FILE.unlink(missing_ok=True)
            return
        _CAFFEINATE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CAFFEINATE_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_CAFFEINATE_STATE_FILE)
    except Exception:
        pass


def get_caffeinate_status() -> Dict[str, Any]:
    """Return current macOS caffeinate status for this machine (zero-cost on Linux)."""
    supported = _caffeinate_supported()
    if not supported:
        return {
            "ok": True, "supported": False, "active": False,
            "pid": 0, "started_at": 0.0, "duration_s": 0, "expires_at": 0.0, "remaining_s": 0,
        }
    with _CAFFEINATE_LOCK:
        st = _read_caffeinate_state_locked()
        pid = int(st.get("pid") or 0)
        if pid and _pid_is_caffeinate(pid):
            now = time.time()
            dur = int(st.get("duration_s") or 0)
            exp = float(st.get("expires_at") or 0.0)
            if dur > 0 and exp > 0 and now >= exp + 2.0:
                _write_caffeinate_state_locked(None)
            else:
                rem = -1 if dur == 0 else max(0, int(round(exp - now)))
                return {
                    "ok": True, "supported": True, "active": True,
                    "pid": pid, "started_at": float(st.get("started_at") or 0.0),
                    "duration_s": dur, "expires_at": exp, "remaining_s": rem,
                }
        elif st:
            _write_caffeinate_state_locked(None)
    return {
        "ok": True, "supported": True, "active": False,
        "pid": 0, "started_at": 0.0, "duration_s": 0, "expires_at": 0.0, "remaining_s": 0,
    }


def _stop_caffeinate_locked() -> None:
    global _CAFFEINATE_PROC
    st = _read_caffeinate_state_locked()
    pid = int(st.get("pid") or 0)
    if pid and _pid_is_caffeinate(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if _CAFFEINATE_PROC is not None:
        try:
            _CAFFEINATE_PROC.terminate()
            _CAFFEINATE_PROC.wait(timeout=1.0)
        except Exception:
            pass
        _CAFFEINATE_PROC = None
    _write_caffeinate_state_locked(None)


def control_caffeinate(action: str = "toggle", duration_s: int = 7200) -> Tuple[int, Dict[str, Any]]:
    """Start / stop / toggle `caffeinate -ims [-t <sec>]` on macOS."""
    global _CAFFEINATE_PROC
    if not _caffeinate_supported():
        return 400, {"ok": False, "supported": False, "active": False, "error": "unsupported",
                     "detail": "仅 macOS 节点支持 caffeinate 防休眠"}
    act = (action or "toggle").strip().lower()
    if act not in ("start", "stop", "toggle"):
        return 400, {"ok": False, "error": "invalid_action", "detail": f"未知操作: {act}"}
    try:
        dur = int(duration_s)
    except Exception:
        dur = 7200
    if dur < 0:
        dur = 0
    if dur > _CAFFEINATE_MAX_DURATION_S:
        dur = _CAFFEINATE_MAX_DURATION_S

    with _CAFFEINATE_LOCK:
        st = _read_caffeinate_state_locked()
        cur_pid = int(st.get("pid") or 0)
        cur_active = bool(cur_pid and _pid_is_caffeinate(cur_pid))
        if act == "toggle":
            act = "stop" if cur_active else "start"
        if act == "stop":
            _stop_caffeinate_locked()
            return 200, {
                "ok": True, "supported": True, "active": False,
                "pid": 0, "started_at": 0.0, "duration_s": 0, "expires_at": 0.0, "remaining_s": 0,
            }
        # start (replaces any existing hub-managed caffeinate cleanly)
        if cur_active or st:
            _stop_caffeinate_locked()
        cmd = ["caffeinate", "-ims"] + (["-t", str(dur)] if dur > 0 else [])
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as e:
            return 500, {"ok": False, "supported": True, "active": False, "error": "spawn_failed", "detail": str(e)}
        _CAFFEINATE_PROC = proc
        now = time.time()
        exp = (now + dur) if dur > 0 else 0.0
        rec = {"pid": proc.pid, "started_at": now, "duration_s": dur, "expires_at": exp, "flags": "-ims"}
        _write_caffeinate_state_locked(rec)
        return 200, {
            "ok": True, "supported": True, "active": True,
            "pid": proc.pid, "started_at": now, "duration_s": dur,
            "expires_at": exp, "remaining_s": (-1 if dur == 0 else dur),
        }


# ---------------------------------------------------------------------------
# Dev CLI tools sync (abox-cli / bytedcli / briccli) — local & edge node
# ---------------------------------------------------------------------------
_TOOLS_SYNC_LOCK = threading.Lock()
_TOOLS_SYNC_STATE: Dict[str, Any] = {
    "running": False,
    "current": "",
    "started_at": 0.0,
    "finished_at": 0.0,
    "last_ok": None,
    "tools": [],
}


def get_tools_sync_status() -> Dict[str, Any]:
    with _TOOLS_SYNC_LOCK:
        snap = dict(_TOOLS_SYNC_STATE)
        snap["tools"] = list(_TOOLS_SYNC_STATE.get("tools") or [])
    if not snap["running"] and not snap["tools"]:
        snap["tools"] = _hub.check_dev_tools()
    return {"ok": True, **snap}


def start_tools_sync(only: Optional[List[str]] = None) -> Tuple[int, Dict[str, Any]]:
    with _TOOLS_SYNC_LOCK:
        if _TOOLS_SYNC_STATE["running"]:
            return 200, {"ok": True, "already_running": True, **_TOOLS_SYNC_STATE}
        _TOOLS_SYNC_STATE["running"] = True
        _TOOLS_SYNC_STATE["current"] = "starting"
        _TOOLS_SYNC_STATE["started_at"] = time.time()
        _TOOLS_SYNC_STATE["last_ok"] = None

    def _worker() -> None:
        def _cb(name: str, stage: str) -> None:
            with _TOOLS_SYNC_LOCK:
                _TOOLS_SYNC_STATE["current"] = f"{name} ({stage})"

        try:
            res = _hub.install_dev_tools(only, progress_cb=_cb)
        except Exception as e:
            res = {"ok": False, "tools": [], "error": str(e)}
        with _TOOLS_SYNC_LOCK:
            _TOOLS_SYNC_STATE["running"] = False
            _TOOLS_SYNC_STATE["current"] = ""
            _TOOLS_SYNC_STATE["finished_at"] = time.time()
            _TOOLS_SYNC_STATE["last_ok"] = bool(res.get("ok"))
            _TOOLS_SYNC_STATE["tools"] = res.get("tools") or []

    threading.Thread(target=_worker, name="tools-sync", daemon=True).start()
    return 200, get_tools_sync_status()


def _deliver_local_message(target: str, text: str, wake: bool, sender: str) -> Tuple[int, Dict[str, Any]]:
    """Deliver an already-formatted message to a conversation on THIS machine via `agy-hub send --raw`."""
    cmd = [sys.executable, str(_THIS_DIR / "hub.py"), "send", target, "--raw", "--stdin", "--allow-self"]
    if wake:
        cmd.append("--wake")
    if sender:
        cmd += ["--from", sender]
    try:
        r = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=60)
    except Exception as e:
        return 500, {"ok": False, "error": "deliver_error", "detail": str(e)}
    out = (r.stdout or "").strip() or (r.stderr or "").strip()
    try:
        res = json.loads(out) if out else {}
    except Exception:
        try:
            res = json.loads(out.splitlines()[-1])
        except Exception:
            res = {"detail": out[-400:]}
    if not isinstance(res, dict):
        res = {"detail": str(res)}
    res.setdefault("ok", r.returncode == 0)
    return (200 if r.returncode == 0 else 400), res


_PWA_MANIFEST = {
    "id": "./",
    "name": "AGY Hub",
    "short_name": "AGY Hub",
    "description": "Multi-engine AI Agent Workspace",
    "start_url": "./",
    "scope": "./",
    "display": "standalone",
    # Reuse the open App window for deep links instead of spawning new ones (front end consumes launchQueue)
    "launch_handler": {"client_mode": "focus-existing"},
    "background_color": "#ffffff",
    "theme_color": "#ffffff",
    "icons": [
        {"src": "vendor/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "vendor/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        {"src": "vendor/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"},
    ],
}

_PWA_SW_JS = r"""/* AGY Hub Service Worker — Web Push & Deep-Link Notification Click */
self.addEventListener('install', (event) => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
  let data = {};
  try {
    if (event.data) data = event.data.json();
  } catch (e) {
    try { data = { title: 'AGY Hub', body: event.data ? event.data.text() : '' }; } catch (_) {}
  }
  const title = data.title || 'AGY Hub';
  const options = {
    body: data.body || '有新的对话动态',
    icon: 'vendor/icon-192.png',
    badge: 'vendor/icon-192.png',
    tag: data.tag || 'agy-hub',
    renotify: true,
    data: {
      url: data.url || './',
      conv_id: data.conv_id || '',
    },
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

const _clientStandalone = new Map();

self.addEventListener('message', (event) => {
  const d = (event && event.data) || {};
  if (d.type === 'CLIENT_MODE' && event.source && event.source.id) {
    _clientStandalone.set(event.source.id, Boolean(d.standalone));
  }
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const payload = (event.notification && event.notification.data) || {};
  const convId = payload.conv_id || '';
  const targetUrl = new URL(payload.url || (convId ? ('./#' + convId + '/chat') : './'), self.registration.scope).href;
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clientList) => {
      const matched = clientList.filter((c) => c.url && c.url.startsWith(self.registration.scope));
      const score = (c) => {
        let s = 0;
        if (_clientStandalone.get(c.id)) s += 100;
        if (c.focused) s += 10;
        if (c.visibilityState === 'visible') s += 5;
        return s;
      };
      matched.sort((a, b) => score(b) - score(a));
      const best = matched[0];
      if (best) {
        if (convId) {
          try { best.postMessage({ type: 'OPEN_CONV', conv_id: convId, url: targetUrl }); } catch (_) {}
        }
        if ('focus' in best) return best.focus();
      }
      if (self.clients.openWindow) return self.clients.openWindow(targetUrl);
    })
  );
});
"""


def _send_lark_fallback_notice(title: str, body: str) -> None:
    """Best-effort fallback via lark-cli --as bot when Web Push is unavailable."""
    try:
        st = subprocess.check_output(["lark-cli", "auth", "status"], stderr=subprocess.DEVNULL, text=True, timeout=6)
        oid = (json.loads(st).get("identities") or {}).get("user", {}).get("openId", "")
        if not oid:
            return
        text = f"🔔 {title}\n{body}" if body else f"🔔 {title}"
        subprocess.run(
            ["lark-cli", "im", "+messages-send", "--as", "bot", "--user-id", oid, "--text", text],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except Exception:
        pass


def _is_client_watching_conv(conv_id: str) -> bool:
    """Return True if ANY active client tab/app is currently focused on this conversation."""
    if not conv_id:
        return False
    now = time.time()
    with _PUSH_VISIBILITY_LOCK:
        # Prune stale clients (> 35s without heartbeat)
        stale = [cid for cid, st in _PUSH_CLIENT_VISIBLE.items() if isinstance(st, dict) and (now - float(st.get("ts") or 0.0)) > 35.0]
        for cid in stale:
            _PUSH_CLIENT_VISIBLE.pop(cid, None)
        for st in _PUSH_CLIENT_VISIBLE.values():
            if not isinstance(st, dict):
                continue
            if st.get("visible") and (now - float(st.get("ts") or 0.0)) <= 25.0 and str(st.get("conv_id") or "") == conv_id:
                return True
    return False


def _truncate_ellipsis(text: str, max_chars: int) -> str:
    s = (text or "").strip()
    if len(s) <= max_chars:
        return s
    return s[: max(1, max_chars - 1)].rstrip() + "…"


def _format_turn_preview(raw_text: str, max_chars: int = 120) -> str:
    s = str(raw_text or "").strip()
    if not s:
        return "已完成本轮回复"
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "[图片]", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"```[a-zA-Z0-9_+-]*\n?", " ", s)
    s = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", s)
    s = re.sub(r"[`*_~]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return _truncate_ellipsis(s or "已完成本轮回复", max_chars)


_PUSH_EVENT_LOCK = threading.Lock()
_PUSH_EVENT_SEQ = 0
_PUSH_EVENTS: "collections.deque[Dict[str, Any]]" = collections.deque(maxlen=50)


def _record_push_event(
    *,
    title: str,
    body: str,
    url: str,
    tag: str,
    conv_id: str = "",
    force_local: bool = False,
) -> Dict[str, Any]:
    """Record a push notification in an in-memory ring buffer for direct browser delivery (bypasses FCM on macOS)."""
    global _PUSH_EVENT_SEQ
    with _PUSH_EVENT_LOCK:
        _PUSH_EVENT_SEQ += 1
        ev = {
            "seq": _PUSH_EVENT_SEQ,
            "ts": time.time(),
            "title": title,
            "body": body,
            "url": url,
            "tag": tag,
            "conv_id": conv_id,
            "force_local": bool(force_local),
        }
        _PUSH_EVENTS.append(ev)
        return ev


def _get_push_events_since(since_seq: int) -> Tuple[int, List[Dict[str, Any]]]:
    with _PUSH_EVENT_LOCK:
        latest = _PUSH_EVENT_SEQ
        if since_seq <= 0 or since_seq >= latest:
            return latest, []
        return latest, [ev for ev in _PUSH_EVENTS if ev["seq"] > since_seq]


def _dispatch_push_event(
    *,
    kind: str,  # "attention" | "turn_complete" | "manual"
    title: str,
    body: str,
    conv_id: str = "",
    tag: str = "",
    url: str = "",
    force: bool = False,
) -> None:
    """Deliver Web Push asynchronously (respects global config, foreground visibility, and cooldown)."""
    cfg = _WEBPUSH_STORE.get_config()
    if not force:
        if kind == "attention" and not cfg.get("attention_alerts", True):
            return
        if kind == "turn_complete" and not cfg.get("turn_complete_alerts", False):
            return
        if kind == "turn_complete" and conv_id and _hub.get_spawned_by(conv_id):
            return
        if conv_id and kind in ("attention", "turn_complete") and _is_conv_muted_for_push(conv_id):
            return
        if _is_client_watching_conv(conv_id):
            return
        cool_key = f"{kind}:{conv_id or tag}"
        now = time.time()
        with _PUSH_COOLDOWN_LOCK:
            last = _PUSH_LAST_SENT.get(cool_key, 0.0)
            if now - last < 8.0:
                return
            _PUSH_LAST_SENT[cool_key] = now

    target_url = url or (f"./#{conv_id}/chat" if conv_id else "./")
    notif_tag = tag or (f"agy-{kind}-{conv_id[:8]}" if conv_id else f"agy-{kind}")
    lark_fb = bool(cfg.get("lark_fallback"))
    _record_push_event(title=title, body=body, url=target_url, tag=notif_tag, conv_id=conv_id)

    def _worker() -> None:
        res = _WEBPUSH_STORE.broadcast(
            title=title,
            body=body,
            url=target_url,
            tag=notif_tag,
            conv_id=conv_id,
        )
        if not res.get("ok") and lark_fb:
            _send_lark_fallback_notice(title, body)

    threading.Thread(target=_worker, daemon=True).start()

WEB_UI_PATH = _THIS_DIR / "web_ui.html"
WEB_VENDOR_DIR = _THIS_DIR / "web_vendor"
UPLOAD_ROOT_DIR = pathlib.Path("/tmp/agy-hub-uploads")
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CLAUDE_PROJECTS_DIR = pathlib.Path.home() / ".claude" / "projects"
CLAUDE_TASKS_DIR = pathlib.Path.home() / ".claude" / "tasks"
_CODEX_INDEX_CACHE: Tuple[float, Dict[str, pathlib.Path]] = (0.0, {})
_CODEX_INDEX_LOCK = threading.Lock()
_SESSIONS_RESP_CACHE: Dict[Tuple[bool, bool], Tuple[float, List[Dict[str, Any]]]] = {}
_SESSIONS_RESP_LOCK = threading.Lock()
# Static file cache: str(path) -> (mtime_ns, size, raw_bytes, gz_bytes_or_none, etag)
_STATIC_FILE_CACHE: Dict[str, Tuple[int, int, bytes, Optional[bytes], str]] = {}
_STATIC_FILE_LOCK = threading.Lock()
_COMPRESSIBLE_PREFIXES = (
    "text/",
    "application/json",
    "application/javascript",
    "image/svg+xml",
)


def _is_compressible(content_type: str) -> bool:
    low = (content_type or "").lower()
    return any(low.startswith(p) for p in _COMPRESSIBLE_PREFIXES)


def _load_static_cached(fpath: pathlib.Path, content_type: str) -> Tuple[bytes, Optional[bytes], str]:
    st = fpath.stat()
    key = str(fpath)
    with _STATIC_FILE_LOCK:
        hit = _STATIC_FILE_CACHE.get(key)
        if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return hit[2], hit[3], hit[4]
    raw = fpath.read_bytes()
    etag = f'"{hashlib.sha1(raw).hexdigest()[:16]}"'
    gz = gzip.compress(raw, compresslevel=5) if (len(raw) >= 512 and _is_compressible(content_type)) else None
    with _STATIC_FILE_LOCK:
        _STATIC_FILE_CACHE[key] = (st.st_mtime_ns, st.st_size, raw, gz, etag)
    return raw, gz, etag

_PIN_ORDER_LOCK = threading.Lock()
_PIN_ORDER_PATH = _hub.PIN_ORDER_PATH
_PROJECTS_LOCK = threading.Lock()
_PROJECTS_PATH = _hub.HUB_DATA_DIR / "session-projects.json"
_READ_STATE_LOCK = threading.Lock()
_READ_STATE_PATH = _hub.HUB_DATA_DIR / "session-read-state.json"
_QUICK_ACTIONS_LOCK = threading.Lock()
_QUICK_ACTIONS_PATH = _hub.QUICK_ACTIONS_PATH


def _clean_item_orders(raw_orders: Any, valid_projs: set) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    if not isinstance(raw_orders, dict):
        return out
    for pk, arr in raw_orders.items():
        ps = str(pk).strip()
        if not ps or ps not in valid_projs or not isinstance(arr, list):
            continue
        cleaned: List[str] = []
        seen_c: set = set()
        for cid in arr:
            cs = str(cid).strip()
            if cs and cs not in seen_c:
                seen_c.add(cs)
                cleaned.append(cs)
        if cleaned:
            out[ps] = cleaned
    return out


def _load_session_projects() -> Dict[str, Any]:
    with _PROJECTS_LOCK:
        try:
            if _PROJECTS_PATH.is_file():
                raw = json.loads(_PROJECTS_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    projs: List[str] = []
                    seen: set = set()
                    for p in (raw.get("projects") or []):
                        s = str(p).strip()
                        if s and s not in seen:
                            seen.add(s)
                            projs.append(s)
                    assigns: Dict[str, str] = {}
                    for k, v in (raw.get("assignments") or {}).items():
                        ck = str(k).strip()
                        pv = str(v).strip()
                        if ck and pv:
                            assigns[ck] = pv
                            if pv not in seen:
                                seen.add(pv)
                                projs.append(pv)
                    item_orders = _clean_item_orders(raw.get("item_orders"), seen)
                    return {"projects": projs, "assignments": assigns, "item_orders": item_orders}
        except Exception:
            pass
    return {"projects": [], "assignments": {}, "item_orders": {}}


def _save_session_projects_unlocked(
    projects: List[str],
    assignments: Dict[str, str],
    item_orders: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    clean_projs: List[str] = []
    seen: set = set()
    for p in projects:
        s = str(p).strip()
        if s and s not in seen:
            seen.add(s)
            clean_projs.append(s)
    clean_assigns: Dict[str, str] = {}
    for k, v in assignments.items():
        ck = str(k).strip()
        pv = str(v).strip()
        if ck and pv:
            clean_assigns[ck] = pv
            if pv not in seen:
                seen.add(pv)
                clean_projs.append(pv)
    clean_orders = _clean_item_orders(item_orders or {}, seen)
    data: Dict[str, Any] = {"projects": clean_projs, "assignments": clean_assigns}
    if clean_orders:
        data["item_orders"] = clean_orders
    try:
        _PROJECTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _PROJECTS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_PROJECTS_PATH)
    except OSError:
        pass
    return {"projects": clean_projs, "assignments": clean_assigns, "item_orders": clean_orders}


def _save_read_state_unlocked(baseline_ts: float, sessions_map: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    clean_sessions: Dict[str, Dict[str, Any]] = {}
    for k, v in sessions_map.items():
        ck = str(k).strip()
        if not ck or not isinstance(v, dict):
            continue
        try:
            read_at = float(v.get("read_at") or 0.0)
        except (TypeError, ValueError):
            read_at = 0.0
        manual_unread = bool(v.get("manual_unread", False))
        has_muted = isinstance(v.get("muted"), bool)
        if read_at > 0 or manual_unread or has_muted:
            entry: Dict[str, Any] = {"read_at": read_at, "manual_unread": manual_unread}
            if has_muted:
                entry["muted"] = bool(v["muted"])
            clean_sessions[ck] = entry
    data = {"baseline_ts": float(baseline_ts), "sessions": clean_sessions}
    try:
        _READ_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _READ_STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_READ_STATE_PATH)
    except OSError:
        pass
    return data


def _load_read_state() -> Dict[str, Any]:
    with _READ_STATE_LOCK:
        try:
            if _READ_STATE_PATH.is_file():
                raw = json.loads(_READ_STATE_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    try:
                        baseline = float(raw.get("baseline_ts") or 0.0)
                    except (TypeError, ValueError):
                        baseline = 0.0
                    raw_sess = raw.get("sessions")
                    clean_sess: Dict[str, Dict[str, Any]] = {}
                    if isinstance(raw_sess, dict):
                        for k, v in raw_sess.items():
                            ck = str(k).strip()
                            if not ck or not isinstance(v, dict):
                                continue
                            try:
                                read_at = float(v.get("read_at") or 0.0)
                            except (TypeError, ValueError):
                                read_at = 0.0
                            entry: Dict[str, Any] = {
                                "read_at": read_at,
                                "manual_unread": bool(v.get("manual_unread", False)),
                            }
                            if isinstance(v.get("muted"), bool):
                                entry["muted"] = v["muted"]
                            clean_sess[ck] = entry
                    if baseline <= 0:
                        baseline = time.time()
                        return _save_read_state_unlocked(baseline, clean_sess)
                    return {"baseline_ts": baseline, "sessions": clean_sess}
        except Exception:
            pass
        # First-time cold start: establish baseline_ts at current time so historical sessions are not marked unread
        return _save_read_state_unlocked(time.time(), {})


def _is_session_muted(item: Dict[str, Any], read_state: Dict[str, Any]) -> bool:
    cid = str(item.get("conv_id") or "").strip()
    sessions_map = read_state.get("sessions") or {}
    rec = sessions_map.get(cid) if cid else None
    if isinstance(rec, dict) and isinstance(rec.get("muted"), bool):
        return bool(rec["muted"])
    return bool(item.get("is_resident"))


def _is_conv_muted_for_push(conv_id: str) -> bool:
    cid = str(conv_id or "").strip()
    if not cid:
        return False
    try:
        rs = _load_read_state()
        rec = (rs.get("sessions") or {}).get(cid)
        if isinstance(rec, dict) and isinstance(rec.get("muted"), bool):
            return bool(rec["muted"])
    except Exception:
        pass
    return False


def _set_session_read_state(
    conv_id: str,
    unread: Optional[bool] = None,
    read_at: Optional[float] = None,
    muted: Optional[bool] = None,
    *,
    is_resident: bool = False,
) -> Dict[str, Any]:
    cid = str(conv_id or "").strip()
    if not cid:
        return {"conv_id": "", "unread": False, "manual_unread": False, "read_at": 0.0, "muted": False}
    cur = _load_read_state()
    with _READ_STATE_LOCK:
        baseline = float(cur.get("baseline_ts") or time.time())
        sessions_map = dict(cur.get("sessions") or {})
        prev = dict(sessions_map.get(cid) or {})
        try:
            prev_read_at = float(prev.get("read_at") or 0.0)
        except (TypeError, ValueError):
            prev_read_at = 0.0
        now_ts = time.time()
        try:
            req_ts = float(read_at) if read_at is not None else 0.0
        except (TypeError, ValueError):
            req_ts = 0.0
        # Guard against absurd future timestamps from skewed clocks (allow at most +60s)
        if req_ts > now_ts + 60.0:
            req_ts = now_ts

        new_rec: Dict[str, Any] = {
            "read_at": prev_read_at,
            "manual_unread": bool(prev.get("manual_unread", False)),
        }
        if isinstance(prev.get("muted"), bool):
            new_rec["muted"] = prev["muted"]

        if isinstance(muted, bool):
            new_rec["muted"] = muted
            # Muting overrides/clears unread; unmuting advances watermark so old history does not immediately flash unread
            new_rec["manual_unread"] = False
            new_rec["read_at"] = max(prev_read_at, req_ts, now_ts)

        effective_muted = new_rec["muted"] if isinstance(new_rec.get("muted"), bool) else bool(is_resident)

        if unread is True:
            # Mute has higher priority than manual unread
            if effective_muted:
                new_rec["manual_unread"] = False
            else:
                new_rec["manual_unread"] = True
        elif unread is False:
            new_rec["manual_unread"] = False
            new_rec["read_at"] = max(prev_read_at, req_ts, now_ts)

        sessions_map[cid] = new_rec
        _save_read_state_unlocked(baseline, sessions_map)
        final_manual = False if effective_muted else bool(new_rec["manual_unread"])
        return {
            "conv_id": cid,
            "unread": final_manual,
            "manual_unread": final_manual,
            "read_at": float(new_rec["read_at"]),
            "muted": effective_muted,
        }


def _compute_session_unread(item: Dict[str, Any], read_state: Dict[str, Any]) -> Tuple[bool, bool, float, bool]:
    cid = str(item.get("conv_id") or "").strip()
    if not cid or cid.startswith("pending-") or ":pending-" in cid:
        return False, False, 0.0, False
    sessions_map = read_state.get("sessions") or {}
    rec = sessions_map.get(cid) or {}
    try:
        read_at = float(rec.get("read_at") or 0.0)
    except (TypeError, ValueError):
        read_at = 0.0
    # Mute has highest priority: suppresses both manual unread and automatic unread
    is_muted = _is_session_muted(item, read_state)
    if is_muted:
        return False, False, read_at, True
    manual_unread = bool(rec.get("manual_unread", False))
    if manual_unread:
        return True, True, read_at, False
    # Suppress automatic unread while agent is still actively working (no final reply yet)
    if str(item.get("ui_state") or "").strip().lower() == "running":
        return False, False, read_at, False
    try:
        baseline = float(read_state.get("baseline_ts") or 0.0)
    except (TypeError, ValueError):
        baseline = 0.0
    try:
        content_ts = float(item.get("content_updated_at") or 0.0)
    except (TypeError, ValueError):
        content_ts = 0.0
    try:
        updated_at = float(item.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        updated_at = 0.0
    activity_ts = content_ts if content_ts > 0.0 else updated_at
    watermark = max(read_at, baseline)
    # 0.5s tolerance avoids float rounding / same-second write jitter
    is_unread = activity_ts > (watermark + 0.5)
    return is_unread, False, read_at, False


def _set_session_project(conv_id: str, project: str, order: Optional[List[str]] = None) -> Dict[str, Any]:
    cid = str(conv_id or "").strip()
    proj = str(project or "").strip()[:60]
    cur = _load_session_projects()
    with _PROJECTS_LOCK:
        projs = list(cur["projects"])
        assigns = dict(cur["assignments"])
        orders = {k: list(v) for k, v in cur.get("item_orders", {}).items()}
        if cid:
            old_proj = assigns.get(cid, "")
            if old_proj and old_proj != proj and old_proj in orders:
                orders[old_proj] = [x for x in orders[old_proj] if x != cid]
            if proj:
                assigns[cid] = proj
                if proj not in projs:
                    projs.append(proj)
                if isinstance(order, list):
                    cleaned = [str(x).strip() for x in order if str(x).strip()]
                    if cid not in cleaned:
                        cleaned.insert(0, cid)
                    orders[proj] = cleaned
                elif proj in orders and cid not in orders[proj]:
                    orders[proj].insert(0, cid)
            else:
                assigns.pop(cid, None)
        return _save_session_projects_unlocked(projs, assigns, orders)


def _manage_project(
    action: str,
    name: str = "",
    new_name: str = "",
    order: Optional[List[str]] = None,
    project: str = "",
    item_order: Optional[List[str]] = None,
) -> Dict[str, Any]:
    nm = str(name or "").strip()[:60]
    nnm = str(new_name or "").strip()[:60]
    cur = _load_session_projects()
    with _PROJECTS_LOCK:
        projs = list(cur["projects"])
        assigns = dict(cur["assignments"])
        orders = {k: list(v) for k, v in cur.get("item_orders", {}).items()}
        if action == "reorder" and isinstance(order, list):
            ordered: List[str] = []
            seen: set = set()
            for p in order:
                s = str(p).strip()
                if s and s in projs and s not in seen:
                    seen.add(s)
                    ordered.append(s)
            for p in projs:
                if p not in seen:
                    ordered.append(p)
            projs = ordered
        elif action == "reorder_items":
            pk = str(project or nm).strip()[:60]
            if pk and pk in projs and isinstance(item_order, list):
                orders[pk] = [str(x).strip() for x in item_order if str(x).strip()]
        elif action == "create" and nm:
            if nm not in projs:
                projs.append(nm)
        elif action == "rename" and nm and nnm and nm != nnm:
            projs = [nnm if p == nm else p for p in projs]
            for k, v in list(assigns.items()):
                if v == nm:
                    assigns[k] = nnm
            if nm in orders:
                orders[nnm] = orders.pop(nm)
        elif action == "delete" and nm:
            projs = [p for p in projs if p != nm]
            for k, v in list(assigns.items()):
                if v == nm:
                    del assigns[k]
            orders.pop(nm, None)
        return _save_session_projects_unlocked(projs, assigns, orders)


def _migrate_session_project(old_id: str, new_id: str) -> None:
    if not old_id or not new_id or old_id == new_id:
        return
    cur = _load_session_projects()
    if old_id not in cur["assignments"]:
        return
    with _PROJECTS_LOCK:
        projs = list(cur["projects"])
        assigns = dict(cur["assignments"])
        orders = {k: list(v) for k, v in cur.get("item_orders", {}).items()}
        proj = assigns.pop(old_id, "")
        if proj and new_id not in assigns:
            assigns[new_id] = proj
        for pk, arr in orders.items():
            if old_id in arr:
                orders[pk] = [new_id if x == old_id else x for x in arr]
        _save_session_projects_unlocked(projs, assigns, orders)


def _sanitize_quick_actions(items: Any) -> List[Dict[str, str]]:
    if not isinstance(items, list):
        return []
    out: List[Dict[str, str]] = []
    seen: set = set()
    for idx, it in enumerate(items[:50]):
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()[:48]
        text = str(it.get("text") or "").strip()[:8000]
        if not title or not text:
            continue
        desc = str(it.get("desc") or "").strip()[:80]
        aid = str(it.get("id") or f"qa-{int(time.time()*1000)}-{idx}").strip()[:64]
        if aid in seen:
            aid = f"{aid}-{idx}"
        seen.add(aid)
        out.append({"id": aid, "title": title, "desc": desc, "text": text})
    return out


def _load_quick_actions() -> List[Dict[str, str]]:
    with _QUICK_ACTIONS_LOCK:
        if not _QUICK_ACTIONS_PATH.is_file():
            return []
        try:
            raw = json.loads(_QUICK_ACTIONS_PATH.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                raw = raw.get("items", [])
            return _sanitize_quick_actions(raw)
        except Exception:
            return []


def _save_quick_actions(items: Any) -> List[Dict[str, str]]:
    clean = _sanitize_quick_actions(items)
    with _QUICK_ACTIONS_LOCK:
        try:
            _QUICK_ACTIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = _QUICK_ACTIONS_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"items": clean, "updated_at": time.time()}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(_QUICK_ACTIONS_PATH)
        except OSError:
            pass
    return clean


def _load_pin_order() -> List[str]:
    with _PIN_ORDER_LOCK:
        if not _PIN_ORDER_PATH.is_file():
            return []
        try:
            raw = json.loads(_PIN_ORDER_PATH.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                raw = raw.get("order", [])
            if not isinstance(raw, list):
                return []
            seen: set = set()
            out: List[str] = []
            for x in raw:
                s = str(x or "").strip()
                if s and s not in seen:
                    seen.add(s)
                    out.append(s)
            return out
        except Exception:
            return []


def _save_pin_order(order: List[str]) -> List[str]:
    seen: set = set()
    clean: List[str] = []
    for x in (order or []):
        s = str(x or "").strip()
        if s and s not in seen:
            seen.add(s)
            clean.append(s)
    with _PIN_ORDER_LOCK:
        try:
            _PIN_ORDER_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = _PIN_ORDER_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"order": clean, "updated_at": time.time()}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(_PIN_ORDER_PATH)
        except OSError:
            pass
    return clean


def _update_pin_order_on_pin(conv_id: str, pinned: bool) -> List[str]:
    cid = str(conv_id or "").strip()
    if not cid:
        return _load_pin_order()
    cur = [x for x in _load_pin_order() if x != cid]
    if pinned:
        cur.insert(0, cid)
    return _save_pin_order(cur)
_CLAUDE_FILE_CACHE: Dict[str, Tuple[float, pathlib.Path]] = {}
_CLAUDE_FILE_CACHE_LOCK = threading.Lock()
_CLAUDE_SESS_CACHE: Tuple[float, List[Dict[str, Any]]] = (0.0, [])
_CLAUDE_SESS_CACHE_LOCK = threading.Lock()
_CLAUDE_FG_BUSY_CACHE: Dict[str, Tuple[float, bool, bool, Optional[Dict[str, Any]]]] = {}
_CLAUDE_FG_BUSY_LOCK = threading.Lock()
_CLAUDE_RECENT_SEND: Dict[str, float] = {}
_CLAUDE_RECENT_SEND_LOCK = threading.Lock()
_AGY_MSG_CACHE: Dict[str, Tuple[int, int, int, Optional[int], List[Dict[str, Any]], int, Optional[Dict[str, Any]], List[Dict[str, str]], float]] = {}
_AGY_MSG_CACHE_LOCK = threading.Lock()
_AGY_DB_MAXSTEP_CACHE: Dict[str, Tuple[Tuple[int, int, int, int], Optional[int]]] = {}
_AGY_DB_MAXSTEP_LOCK = threading.Lock()
_CLAUDE_MSG_CACHE: Dict[str, Tuple[int, int, int, List[Dict[str, Any]], int, Optional[Dict[str, Any]], List[Dict[str, str]], float]] = {}
_CLAUDE_MSG_CACHE_LOCK = threading.Lock()
_SNIPPET_CACHE: Dict[str, Tuple[int, int, str, Optional[float], float, float]] = {}
_SNIPPET_CACHE_LOCK = threading.Lock()

# Server-managed outgoing queue for busy sessions (persisted to disk so restarts never drop queued messages)
_MSG_QUEUE_PATH = _hub.HUB_DATA_DIR / "msg-queue.json"
_MSG_QUEUE: Dict[str, List[Dict[str, Any]]] = {}
_MSG_QUEUE_LAST_DISPATCH: Dict[str, float] = {}
_MSG_QUEUE_LOCK = threading.Lock()
_MSG_QUEUE_COND = threading.Condition(_MSG_QUEUE_LOCK)

# Global idle auto-compact config & runtime state
_AUTO_COMPACT_PATH = _hub.HUB_DATA_DIR / "auto-compact.json"
_AUTO_COMPACT_LOCK = threading.Lock()
_AUTO_COMPACT_DEFAULT_IDLE_MIN = 30
_AUTO_COMPACT_MIN_IDLE_MIN = 5
_AUTO_COMPACT_MAX_IDLE_MIN = 1440
_AUTO_COMPACT_MIN_CTX_PCT = 35.0
_AUTO_COMPACT_CHECK_INTERVAL_S = 60.0
_AUTO_COMPACT_HISTORY: Dict[str, Tuple[float, float]] = {}  # conv_id -> (last_compact_ts, last_activity_ts_at_compact)
_AUTO_COMPACT_LAST_RUN: Dict[str, Any] = {}  # {"conv_id", "title", "engine", "ts", "ctx_pct"}


def _load_auto_compact_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "enabled": False,
        "idle_minutes": _AUTO_COMPACT_DEFAULT_IDLE_MIN,
        "min_context_pct": int(_AUTO_COMPACT_MIN_CTX_PCT),
    }
    try:
        if _AUTO_COMPACT_PATH.is_file():
            raw = json.loads(_AUTO_COMPACT_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("enabled"), bool):
                    cfg["enabled"] = raw["enabled"]
                mins = raw.get("idle_minutes")
                if isinstance(mins, (int, float)) and not isinstance(mins, bool):
                    cfg["idle_minutes"] = max(_AUTO_COMPACT_MIN_IDLE_MIN, min(_AUTO_COMPACT_MAX_IDLE_MIN, int(round(mins))))
                min_ctx = raw.get("min_context_pct")
                if isinstance(min_ctx, (int, float)) and not isinstance(min_ctx, bool):
                    cfg["min_context_pct"] = max(10, min(95, int(round(min_ctx))))
    except (OSError, json.JSONDecodeError):
        pass
    return cfg


def _sync_resident_relay_auto_compact(cfg: Dict[str, Any]) -> None:
    """Best-effort sync of idle auto-compact setting to local agy-relay config.json if present."""
    relay_cfg_path = pathlib.Path.home() / ".cctb" / "agy-relay" / "config.json"
    if not relay_cfg_path.is_file():
        return
    try:
        raw = json.loads(relay_cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("autoCompact"), dict):
            return
        ac = raw["autoCompact"]
        mins = int(cfg.get("idle_minutes") or _AUTO_COMPACT_DEFAULT_IDLE_MIN)
        ac["enabled"] = bool(cfg.get("enabled"))
        ac["minHumanIdle"] = f"{mins}m"
        ac["minCompactInterval"] = f"{max(15, mins)}m"
        tmp = relay_cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(relay_cfg_path)
    except (OSError, json.JSONDecodeError, ValueError):
        pass


def _save_auto_compact_config(
    *,
    enabled: Optional[bool] = None,
    idle_minutes: Optional[int] = None,
    min_context_pct: Optional[int] = None,
) -> Dict[str, Any]:
    with _AUTO_COMPACT_LOCK:
        cfg = _load_auto_compact_config()
        if isinstance(enabled, bool):
            cfg["enabled"] = enabled
        if idle_minutes is not None:
            cfg["idle_minutes"] = max(_AUTO_COMPACT_MIN_IDLE_MIN, min(_AUTO_COMPACT_MAX_IDLE_MIN, int(idle_minutes)))
        if min_context_pct is not None:
            cfg["min_context_pct"] = max(10, min(95, int(min_context_pct)))
        try:
            _hub.HUB_DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = _AUTO_COMPACT_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(_AUTO_COMPACT_PATH)
        except OSError:
            pass
    _sync_resident_relay_auto_compact(cfg)
    return cfg


def _get_auto_compact_status() -> Dict[str, Any]:
    with _AUTO_COMPACT_LOCK:
        cfg = _load_auto_compact_config()
        last = dict(_AUTO_COMPACT_LAST_RUN) if _AUTO_COMPACT_LAST_RUN else None
    return {"config": cfg, "last_run": last}


def _tmux_pane_has_draft(win_id: str) -> bool:
    """Return True if the AGY/Codex tmux prompt box has user-typed draft text (or cursor is not at an empty prompt)."""
    try:
        xy = subprocess.check_output(
            ["tmux", "display-message", "-p", "-t", win_id, "#{cursor_x} #{cursor_y}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip().split()
        if len(xy) != 2:
            return False
        return not _hub.is_pane_prompt_empty(win_id, int(xy[0]), int(xy[1]))
    except (subprocess.SubprocessError, FileNotFoundError, ValueError):
        return False


def _idle_auto_compact_loop(tmux_session: str) -> None:
    """Background sweeper: auto-send /compact to online idle sessions once idle >= configured minutes & ctx >= threshold."""
    time.sleep(20.0)
    while True:
        try:
            cfg = _load_auto_compact_config()
            if cfg.get("enabled"):
                idle_s = float(int(cfg.get("idle_minutes") or _AUTO_COMPACT_DEFAULT_IDLE_MIN) * 60)
                min_ctx = float(cfg.get("min_context_pct") or _AUTO_COMPACT_MIN_CTX_PCT)
                cooldown_s = max(idle_s, 15.0 * 60.0)
                now = time.time()

                # 1. Online AGY / Codex tmux sessions (resident bots are handled by their own relay supervisor)
                try:
                    convs = _hub.load_conversations(tmux_session)
                except Exception:
                    convs = []
                for conv in convs:
                    if not conv.tmux_window_id or conv.resident_info or conv.conv_id.startswith("pending-"):
                        continue
                    cid = conv.conv_id
                    if _get_conv_queue(cid):
                        continue
                    try:
                        _, mtime, ctx_pct, _ = _tail_latest_snippet_and_mtime(conv)
                    except Exception:
                        continue
                    if ctx_pct is None or ctx_pct < min_ctx:
                        continue
                    turn_state = _inspect_structured_turn_state(conv)
                    phase = str(turn_state.get("phase") or "unknown")
                    if phase in ("running", "awaiting_reply"):
                        continue
                    last_ev_ts = float(turn_state.get("last_event_ts") or 0.0)
                    last_act = max(mtime, last_ev_ts, _to_epoch(conv.last_modified))
                    if last_act <= 0.0 or (now - last_act) < idle_s:
                        continue
                    prev = _AUTO_COMPACT_HISTORY.get(cid)
                    if prev and ((now - prev[0]) < cooldown_s or last_act <= prev[1] + 5.0):
                        continue
                    pending_prompt, activity = _inspect_pane_state(conv.tmux_window_id, turn_state=turn_state)
                    if pending_prompt or activity.get("busy") or _tmux_pane_has_draft(conv.tmux_window_id):
                        continue
                    ok, _ = _send_to_conv(conv, "/compact", tmux_session)
                    if ok:
                        ts_now = time.time()
                        _AUTO_COMPACT_HISTORY[cid] = (ts_now, last_act)
                        with _AUTO_COMPACT_LOCK:
                            _AUTO_COMPACT_LAST_RUN.clear()
                            _AUTO_COMPACT_LAST_RUN.update({
                                "conv_id": cid,
                                "title": conv.title or cid[:8],
                                "engine": conv.engine or "agy",
                                "ts": ts_now,
                                "ctx_pct": round(float(ctx_pct), 1),
                            })
                        sys.stderr.write(
                            f"[agy-hub auto-compact] triggered /compact for {conv.engine}:{cid[:8]} "
                            f"({conv.title or cid[:8]}) idle={int((now - last_act) // 60)}m ctx={ctx_pct:.1f}%\n"
                        )
                        sys.stderr.flush()
                        time.sleep(1.5)

                # 2. Online Claude Code background sessions
                try:
                    csessions = _load_claude_sessions()
                except Exception:
                    csessions = []
                for csess in csessions:
                    if not csess.get("has_tmux") or csess.get("is_resident"):
                        continue
                    cid = str(csess.get("conv_id") or "")
                    if not cid or _get_conv_queue(cid):
                        continue
                    ctx_pct = csess.get("context_pct")
                    if not isinstance(ctx_pct, (int, float)) or float(ctx_pct) < min_ctx:
                        continue
                    last_act = float(
                        csess.get("updated_at")
                        or csess.get("mtime")
                        or _to_epoch(csess.get("last_modified"))
                        or 0.0
                    )
                    if last_act <= 0.0 or (now - last_act) < idle_s:
                        continue
                    prev = _AUTO_COMPACT_HISTORY.get(cid)
                    if prev and ((now - prev[0]) < cooldown_s or last_act <= prev[1] + 5.0):
                        continue
                    bg_lock_key = str(csess.get("claude_bg_id") or cid)[:8]
                    try:
                        with _cc_state.cc_session_lock(bg_lock_key):
                            live_cc = _inspect_claude_live_state(csess, force_fg=True)
                            if (
                                live_cc.get("busy")
                                or live_cc.get("pending_prompt")
                                or live_cc.get("has_draft")
                                or live_cc.get("ui_state") not in ("idle", "waiting_bg")
                            ):
                                continue
                            ok, _ = _send_to_claude(csess, "/compact", verify_delivery=False)
                    except Exception:
                        ok = False
                    if ok:
                        ts_now = time.time()
                        _AUTO_COMPACT_HISTORY[cid] = (ts_now, last_act)
                        with _AUTO_COMPACT_LOCK:
                            _AUTO_COMPACT_LAST_RUN.clear()
                            _AUTO_COMPACT_LAST_RUN.update({
                                "conv_id": cid,
                                "title": str(csess.get("title") or cid[:8]),
                                "engine": "claude",
                                "ts": ts_now,
                                "ctx_pct": round(float(ctx_pct), 1),
                            })
                        sys.stderr.write(
                            f"[agy-hub auto-compact] triggered /compact for claude:{cid[:8]} "
                            f"({csess.get('title') or cid[:8]}) idle={int((now - last_act) // 60)}m ctx={float(ctx_pct):.1f}%\n"
                        )
                        sys.stderr.flush()
                        time.sleep(1.5)
        except Exception:
            pass
        time.sleep(_AUTO_COMPACT_CHECK_INTERVAL_S)


_IDEMPOTENCY_LOCK = threading.Lock()
_IDEMPOTENCY_DONE: Dict[str, Tuple[float, int, Dict[str, Any]]] = {}
_IDEMPOTENCY_INFLIGHT: Dict[str, threading.Event] = {}


def _idempotent_call(
    key: str,
    fn: Any,
    ttl_s: float = 600.0,
) -> Tuple[int, Dict[str, Any]]:
    """Deduplicate mutating calls (send/new) by client_msg_id for ttl_s seconds."""
    k = (key or "").strip()
    if not k:
        return fn()
    now = time.time()
    wait_ev: Optional[threading.Event] = None
    with _IDEMPOTENCY_LOCK:
        # Prune expired entries opportunistically
        if len(_IDEMPOTENCY_DONE) > 256:
            cutoff = now - ttl_s
            for old_k in [ok for ok, v in _IDEMPOTENCY_DONE.items() if v[0] < cutoff]:
                _IDEMPOTENCY_DONE.pop(old_k, None)
        hit = _IDEMPOTENCY_DONE.get(k)
        if hit and (now - hit[0]) < ttl_s:
            return hit[1], dict(hit[2])
        wait_ev = _IDEMPOTENCY_INFLIGHT.get(k)
        if wait_ev is None:
            my_ev = threading.Event()
            _IDEMPOTENCY_INFLIGHT[k] = my_ev
    if wait_ev is not None:
        wait_ev.wait(timeout=45.0)
        with _IDEMPOTENCY_LOCK:
            hit = _IDEMPOTENCY_DONE.get(k)
            if hit:
                return hit[1], dict(hit[2])
        return fn()
    try:
        status_code, payload = fn()
        # Cache successful (2xx) outcomes so retries never double-execute
        if 200 <= status_code < 300:
            with _IDEMPOTENCY_LOCK:
                _IDEMPOTENCY_DONE[k] = (time.time(), status_code, dict(payload))
        return status_code, payload
    finally:
        with _IDEMPOTENCY_LOCK:
            ev = _IDEMPOTENCY_INFLIGHT.pop(k, None)
        if ev is not None:
            ev.set()


def _compute_messages_rev(total: int, msgs: List[Dict[str, Any]]) -> str:
    """Content revision hash covering total + full payload of last 3 messages (prevents frontend sig collision)."""
    h = hashlib.sha1()
    h.update(f"{total}:{len(msgs)}:".encode("utf-8"))
    for m in msgs[-3:]:
        h.update(json.dumps({
            "id": m.get("id", ""),
            "role": m.get("role", ""),
            "text": m.get("text", ""),
            "thinking": m.get("thinking", ""),
            "tools": m.get("tools", []),
        }, ensure_ascii=False, sort_keys=True).encode("utf-8", errors="ignore"))
        h.update(b"\x1e")
    return h.hexdigest()[:12]


def _prompt_signature(prompt: Optional[Dict[str, Any]]) -> str:
    if not isinstance(prompt, dict):
        return ""
    opts = [
        f"{o.get('index', '')}:{o.get('label', '')}"
        for o in (prompt.get("options") or [])
        if isinstance(o, dict)
    ]
    ms = "1" if prompt.get("multi_select") else "0"
    raw = f"{prompt.get('kind', '')}|{ms}|{prompt.get('title', '')}|{'|'.join(opts)}"
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _save_msg_queue_unlocked() -> bool:
    try:
        _MSG_QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _MSG_QUEUE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_MSG_QUEUE, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(_MSG_QUEUE_PATH)
        return True
    except OSError:
        return False


def _load_msg_queue_from_disk() -> None:
    if not _MSG_QUEUE_PATH.is_file():
        return
    try:
        raw = json.loads(_MSG_QUEUE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        cutoff_ms = (time.time() - 7200.0) * 1000.0
        loaded: Dict[str, List[Dict[str, Any]]] = {}
        for cid, items in raw.items():
            if not isinstance(cid, str) or not isinstance(items, list):
                continue
            kept: List[Dict[str, Any]] = []
            for it in items:
                if not isinstance(it, dict) or not str(it.get("text") or "").strip():
                    continue
                row = dict(it)
                if float(row.get("ts") or 0.0) < cutoff_ms and not row.get("error"):
                    row["error"] = "排队已超过 2 小时（服务曾重启），请确认后重试或取消"
                kept.append(row)
            if kept:
                loaded[cid] = kept
        with _MSG_QUEUE_LOCK:
            _MSG_QUEUE.clear()
            _MSG_QUEUE.update(loaded)
    except Exception:
        pass


_load_msg_queue_from_disk()


def _get_conv_queue(conv_id: str) -> List[Dict[str, Any]]:
    with _MSG_QUEUE_LOCK:
        return [dict(x) for x in _MSG_QUEUE.get(conv_id, [])]


def _enqueue_message(conv_id: str, text: str, engine: str, *, client_msg_id: str = "") -> Dict[str, Any]:
    qid = (client_msg_id or "").strip() or f"sq-{int(time.time() * 1000)}-{random.randint(1000, 9999)}"
    item: Dict[str, Any] = {
        "id": qid,
        "text": text,
        "ts": time.time() * 1000.0,
        "engine": engine,
        "error": "",
    }
    with _MSG_QUEUE_COND:
        arr = _MSG_QUEUE.setdefault(conv_id, [])
        if client_msg_id:
            for existing in arr:
                if existing.get("id") == qid:
                    return dict(existing)
        arr.append(item)
        if not _save_msg_queue_unlocked():
            arr.pop()
            if not arr:
                _MSG_QUEUE.pop(conv_id, None)
            raise OSError("persist_queue_failed")
        _MSG_QUEUE_COND.notify_all()
    return dict(item)


def _cancel_queued_message(conv_id: str, qid: str) -> Optional[Dict[str, Any]]:
    with _MSG_QUEUE_LOCK:
        arr = _MSG_QUEUE.get(conv_id)
        if not arr:
            return None
        for i, item in enumerate(arr):
            if item.get("id") == qid:
                removed = arr.pop(i)
                if not arr:
                    _MSG_QUEUE.pop(conv_id, None)
                _save_msg_queue_unlocked()
                return dict(removed)
    return None


def _retry_queued_message(conv_id: str, qid: str) -> bool:
    with _MSG_QUEUE_COND:
        arr = _MSG_QUEUE.get(conv_id)
        if not arr:
            return False
        for item in arr:
            if item.get("id") == qid:
                item["error"] = ""
                _MSG_QUEUE_LAST_DISPATCH.pop(conv_id, None)
                _save_msg_queue_unlocked()
                _MSG_QUEUE_COND.notify_all()
                return True
    return False


def _wake_queue_dispatcher(conv_id: str) -> None:
    """Clear per-session dispatch cooldown and wake the queue dispatcher immediately."""
    if not conv_id:
        return
    with _MSG_QUEUE_COND:
        _MSG_QUEUE_LAST_DISPATCH.pop(conv_id, None)
        _MSG_QUEUE_COND.notify_all()


def _queue_dispatcher_loop(tmux_session: str) -> None:
    """Background daemon that flushes server-queued messages as soon as a session becomes idle."""
    unavail_since: Dict[str, float] = {}
    while True:
        with _MSG_QUEUE_COND:
            while not any(
                any(not x.get("error") for x in items)
                for items in _MSG_QUEUE.values()
            ):
                _MSG_QUEUE_COND.wait()
            conv_ids = list(_MSG_QUEUE.keys())

        now = time.time()
        for cid in conv_ids:
            with _MSG_QUEUE_LOCK:
                arr = _MSG_QUEUE.get(cid)
                if not arr:
                    unavail_since.pop(cid, None)
                    continue
                head = arr[0]
                if head.get("error"):
                    unavail_since.pop(cid, None)
                    continue
                if (now - _MSG_QUEUE_LAST_DISPATCH.get(cid, 0.0)) < 3.0:
                    continue
                engine = str(head.get("engine") or "")
                qid = str(head.get("id") or "")

            try:
                can_send = False
                target_unavail_reason = ""
                is_claude = (engine == "claude")
                conv_obj = None
                csess_obj = None
                if is_claude:
                    csess_obj = _find_claude_session(cid)
                    if not csess_obj:
                        target_unavail_reason = "目标 Claude 会话已不存在或已切换 ID"
                    elif csess_obj.get("is_resident"):
                        target_unavail_reason = "常驻会话不支持队列投递"
                    elif not csess_obj.get("has_tmux"):
                        target_unavail_reason = "目标 Claude 会话已离线，请点击重试唤醒"
                    else:
                        live_cc = _inspect_claude_live_state(csess_obj, force_fg=True)
                        can_send = (not live_cc["busy"]) and (not live_cc["pending_prompt"])
                else:
                    conv_obj = _find_conv_by_id(cid, tmux_session)
                    if not conv_obj:
                        target_unavail_reason = "目标会话已不存在或已切换 ID"
                    elif conv_obj.resident_info:
                        target_unavail_reason = "常驻会话不支持队列投递"
                    elif conv_obj.tmux_window_id:
                        turn_state = _inspect_structured_turn_state(conv_obj)
                        pending_prompt, activity = _inspect_pane_state(conv_obj.tmux_window_id, turn_state=turn_state)
                        can_send = (not pending_prompt) and (not activity.get("busy"))
                    else:
                        can_send = True

                if target_unavail_reason:
                    first_ts = unavail_since.setdefault(cid, now)
                    if (now - first_ts) >= 60.0:
                        with _MSG_QUEUE_LOCK:
                            arr = _MSG_QUEUE.get(cid)
                            if arr and arr[0].get("id") == qid and not arr[0].get("error"):
                                arr[0]["error"] = target_unavail_reason
                                _save_msg_queue_unlocked()
                        unavail_since.pop(cid, None)
                    continue
                unavail_since.pop(cid, None)

                if not can_send:
                    continue

                # Atomically pop all consecutive non-error plain messages as a single batch
                # so the model receives them together instead of one-by-one across turns.
                # Slash commands (starting with '/') are always dispatched individually.
                batch: List[Dict[str, Any]] = []
                with _MSG_QUEUE_LOCK:
                    arr = _MSG_QUEUE.get(cid)
                    if arr and arr[0].get("id") == qid and not arr[0].get("error"):
                        first_txt = str(arr[0].get("text") or "").lstrip()
                        if first_txt.startswith("/"):
                            batch = [arr.pop(0)]
                        else:
                            take = 0
                            for item in arr:
                                if item.get("error"):
                                    break
                                if take > 0 and str(item.get("text") or "").lstrip().startswith("/"):
                                    break
                                take += 1
                            batch = arr[:take]
                            del arr[:take]
                        if not arr:
                            _MSG_QUEUE.pop(cid, None)
                        _MSG_QUEUE_LAST_DISPATCH[cid] = time.time()
                        _save_msg_queue_unlocked()
                if not batch:
                    continue

                combined_text = "\n\n".join(
                    str(x.get("text") or "").strip()
                    for x in batch
                    if str(x.get("text") or "").strip()
                )
                try:
                    if is_claude and csess_obj:
                        bg_lock_key = str(csess_obj.get("claude_bg_id") or cid)[:8]
                        with _cc_state.cc_session_lock(bg_lock_key):
                            # Re-verify live state inside cross-process lock right before delivering
                            live_cc2 = _inspect_claude_live_state(csess_obj, force_fg=True)
                            if live_cc2["busy"] or live_cc2["pending_prompt"]:
                                # Session became busy again between poll and lock acquisition: put batch back silently
                                with _MSG_QUEUE_LOCK:
                                    _MSG_QUEUE[cid] = batch + _MSG_QUEUE.get(cid, [])
                                    _save_msg_queue_unlocked()
                                continue
                            ok, res = _send_to_claude(csess_obj, combined_text, verify_delivery=True)
                    elif conv_obj:
                        ok, res = _send_to_conv(conv_obj, combined_text, tmux_session)
                    else:
                        ok, res = False, {"error": "session_not_found"}
                except Exception as send_exc:
                    ok, res = False, {"error": "send_exception", "detail": str(send_exc)[:200]}

                if not ok:
                    batch[0]["error"] = str(res.get("detail") or res.get("error") or "send_failed")
                    with _MSG_QUEUE_LOCK:
                        _MSG_QUEUE[cid] = batch + _MSG_QUEUE.get(cid, [])
                        _save_msg_queue_unlocked()
            except Exception:
                pass

        with _MSG_QUEUE_COND:
            _MSG_QUEUE_COND.wait(timeout=1.0)


def _conv_transcript_path(conv: _hub.Conversation) -> Optional[pathlib.Path]:
    if conv.engine == "codex":
        return _find_codex_rollout_file(conv.conv_id)
    logs_dir = _hub.APP_DATA_DIR / "brain" / conv.conv_id / ".system_generated" / "logs"
    full_p = logs_dir / "transcript_full.jsonl"
    comp_p = logs_dir / "transcript.jsonl"
    return full_p if full_p.is_file() else (comp_p if comp_p.is_file() else None)


_AGENT_MSG_RE = re.compile(r"^【来自\s+(.+?)】\s*\n?", re.S)
_AGENT_ID_RE = re.compile(r"\(([0-9a-f]{6,36})\)\s*$", re.I)
_AGENT_REPLY_HINT_RE = re.compile(r"\n*（如需回复，请运行:\s*agy-hub send[^\n）]*）\s*$")
_CC_TEAMMATE_RE = re.compile(r"^<teammate-message\b([^>]*)>(.*?)</teammate-message>\s*$", re.S)
_MESSENGER_IDS = ("50639bab", "620de9e7")


def _classify_agent_message(text: str, spawned_by: str = "") -> Optional[Dict[str, Any]]:
    """Classify cross-agent messages (`【来自 ...】` / `<teammate-message>`).

    Messages from Feishu messengers or from the conversation that spawned this one
    (`spawned_by`) are shown by default; other inter-agent messages (e.g. brainstorm
    replies back to the main conversation) are hidden by default.
    """
    t = (text or "").strip()
    if not t:
        return None
    m = _AGENT_MSG_RE.match(t)
    if m:
        raw_tag = m.group(1).strip()
        body = _AGENT_REPLY_HINT_RE.sub("", t[m.end() :]).strip()
        sender_id = ""
        sender_label = raw_tag
        mid = _AGENT_ID_RE.search(raw_tag)
        if mid:
            sender_id = mid.group(1).lower()
            sender_label = raw_tag[: mid.start()].strip() or sender_id
        is_messenger = (
            "信使" in sender_label
            or any(sender_id.startswith(p) for p in _MESSENGER_IDS if sender_id)
        )
        is_parent = bool(spawned_by and sender_id and spawned_by.lower().startswith(sender_id))
        kind = "messenger" if is_messenger else ("parent" if is_parent else "agent")
        return {
            "sender": sender_label,
            "sender_id": sender_id,
            "body": body or t,
            "kind": kind,
            "hidden": not (is_messenger or is_parent),
        }
    mt = _CC_TEAMMATE_RE.match(t)
    if mt:
        attrs = mt.group(1) or ""
        body = (mt.group(2) or "").strip()
        ms = re.search(r'teammate_id="([^"]+)"', attrs)
        sender_label = ms.group(1) if ms else "Teammate"
        return {
            "sender": sender_label,
            "sender_id": "",
            "body": body or t,
            "kind": "agent",
            "hidden": True,
        }
    return None


def _classify_external_notify(text: str) -> Optional[Dict[str, Any]]:
    """Classify an external/background notification echoed into a conversation (`【外部通知 ...】`)."""
    t = (text or "").strip()
    if not t.startswith(_hub.EXT_NOTIFY_PREFIX):
        return None
    close_idx = t.find("】")
    if close_idx == -1:
        return None
    header = t[1:close_idx].strip()  # e.g. "外部通知 · 标题" or "外部通知"
    title = ""
    if "·" in header:
        title = header.split("·", 1)[1].strip()
    body = t[close_idx + 1 :].strip()
    hint = _hub.EXT_NOTIFY_AGENT_HINT
    if hint and body.endswith(hint):
        body = body[: -len(hint)].strip()
    return {
        "title": title or "外部通知",
        "body": body or title or t,
        "offline": False,
    }


def _apply_agent_message_filter(
    msgs: List[Dict[str, Any]],
    total: int,
    limit: int,
    conv_id: str,
    include_agent: bool,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Annotate external-notify & cross-agent user messages, merge offline notices, and filter hidden ones."""
    spawned_by = _hub.get_spawned_by(conv_id)
    annotated: List[Dict[str, Any]] = []
    hidden_count = 0
    for m in msgs:
        if m.get("role") == "user":
            ext_info = _classify_external_notify(str(m.get("text") or ""))
            if ext_info:
                m_copy = dict(m)
                m_copy["ext_notify"] = ext_info
                annotated.append(m_copy)
                continue
            info = _classify_agent_message(str(m.get("text") or ""), spawned_by)
            if info:
                if info["hidden"]:
                    hidden_count += 1
                    if not include_agent:
                        continue
                m_copy = dict(m)
                m_copy["from_agent"] = info
                annotated.append(m_copy)
                continue
        annotated.append(m)

    offline_recs = _hub.load_offline_external_notifies(conv_id)
    if offline_recs:
        # Insert each persisted offline notification in chronological order without disturbing existing order.
        for rec in offline_recs:
            title = str(rec.get("title") or "外部通知").strip() or "外部通知"
            body = str(rec.get("body") or "").strip()
            ts_str = str(rec.get("ts") or "")
            rec_epoch = float(rec.get("epoch") or _to_epoch(ts_str) or 0.0)
            offline_msg: Dict[str, Any] = {
                "role": "user",
                "text": f"【外部通知 · {title}】\n{body}" if body else f"【外部通知 · {title}】",
                "ts": ts_str,
                "ext_notify": {
                    "title": title,
                    "body": body or title,
                    "offline": True,
                    "error": str(rec.get("error") or ""),
                },
            }
            ins_at = len(annotated)
            if rec_epoch > 0.0:
                for idx in range(len(annotated) - 1, -1, -1):
                    m_ep = _to_epoch(annotated[idx].get("ts"))
                    if m_ep > 0.0 and m_ep <= rec_epoch:
                        ins_at = idx + 1
                        break
                    if m_ep > rec_epoch:
                        ins_at = idx
            annotated.insert(ins_at, offline_msg)

    adj_total = max(len(annotated), total - (0 if include_agent else hidden_count) + len(offline_recs))
    if limit > 0 and len(annotated) > limit:
        annotated = annotated[-limit:]
    return annotated, adj_total, hidden_count


def _is_compact_command_text(text: str) -> bool:
    s = (text or "").strip().lower()
    if not s:
        return False
    return s == "/compact" or s.startswith("/compact ") or "<command-name>/compact</command-name>" in s


def _tail_latest_snippet_and_mtime(conv: _hub.Conversation) -> Tuple[str, float, Optional[float], float]:
    """Fast O(1) tail read of transcript to get latest snippet, mtime, context pct, and non-compact content timestamp."""
    path = _conv_transcript_path(conv)
    if not path or not path.is_file():
        return "", 0.0, None, 0.0
    try:
        st = path.stat()
        mtime = float(st.st_mtime)
        key = str(path)
        with _SNIPPET_CACHE_LOCK:
            cached = _SNIPPET_CACHE.get(key)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return ("" if conv.resident_info else cached[2]), mtime, cached[3], cached[5]
        snippet = ""
        fallback_snippet = ""
        ctx_pct: Optional[float] = None
        post_compact_tok: Optional[int] = None
        content_ts: float = 0.0
        want_snippet = not bool(conv.resident_info)
        spawned_by = _hub.get_spawned_by(conv.conv_id) if want_snippet else ""
        for chunk_size in (131072, 524288):
            read_size = min(st.st_size, chunk_size)
            with open(path, "rb") as f:
                if st.st_size > read_size:
                    f.seek(st.st_size - read_size)
                chunk = f.read(read_size).decode("utf-8", errors="replace")
            lines = chunk.splitlines()
            # Drop potentially split first line if we seeked mid-file
            if st.st_size > read_size and lines:
                lines = lines[1:]
            for ln in reversed(lines):
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if conv.engine == "codex":
                    rtype = obj.get("type")
                    pl = obj.get("payload")
                    if ctx_pct is None and rtype == "event_msg" and isinstance(pl, dict) and pl.get("type") == "token_count":
                        info = pl.get("info")
                        if isinstance(info, dict):
                            max_w = int(info.get("model_context_window") or 0)
                            last_u = info.get("last_token_usage")
                            if isinstance(last_u, dict) and max_w > 0:
                                used = int(last_u.get("input_tokens") or 0) or int(last_u.get("total_tokens") or 0)
                                if used > 0:
                                    ci = _build_context_info(used, max_w)
                                    if ci:
                                        ctx_pct = float(ci["used_pct"])
                    elif rtype == "response_item" and isinstance(pl, dict):
                        ptype = pl.get("type")
                        is_content_item = False
                        if ptype == "message":
                            role = pl.get("role")
                            if role == "user":
                                items = pl.get("content")
                                parts = [it.get("text", "") for it in items if isinstance(it, dict)] if isinstance(items, list) else ([items] if isinstance(items, str) else [])
                                txt = " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
                                is_boilerplate = txt.startswith(("# AGENTS.md", "<environment_context>", "<permissions instructions>", "<collaboration_mode>", "<turn_aborted>"))
                                is_compact_cmd = _is_compact_command_text(txt)
                                if txt and not is_boilerplate and not is_compact_cmd:
                                    is_content_item = True
                                    if want_snippet and not snippet:
                                        ag_info = _classify_agent_message(txt, spawned_by)
                                        if ag_info and ag_info["hidden"]:
                                            if not fallback_snippet:
                                                fallback_snippet = _hub.sanitize_one_line(txt)[:120]
                                        else:
                                            snippet = _hub.sanitize_one_line(ag_info["body"] if ag_info else txt)[:120]
                            elif role == "assistant":
                                is_content_item = True
                        elif ptype in ("reasoning", "function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"):
                            is_content_item = True
                        if is_content_item and content_ts == 0.0:
                            ts_val = _statusline.parse_iso_timestamp(str(obj.get("timestamp") or ""))
                            if ts_val:
                                content_ts = float(ts_val)
                    elif content_ts == 0.0 and rtype == "event_msg" and isinstance(pl, dict):
                        ev_t = pl.get("type")
                        if ev_t in ("agent_message", "task_complete", "turn_aborted") or (
                            ev_t == "user_message" and not _is_compact_command_text(str(pl.get("message") or ""))
                        ):
                            ts_val = _statusline.parse_iso_timestamp(str(obj.get("timestamp") or ""))
                            if ts_val:
                                content_ts = float(ts_val)
                else:
                    stype = str(obj.get("type") or "").upper()
                    is_compact_event = False
                    if stype == "CHECKPOINT":
                        is_compact_event = True
                        if ctx_pct is None and post_compact_tok is None:
                            # Immediately after /compact, estimate post-compact context from checkpoint summary + base prompt overhead
                            out_tok = max(int(obj.get("output_tokens") or 0), 0)
                            post_compact_tok = out_tok + 15000
                    elif ctx_pct is None and stype == "PLANNER_RESPONSE":
                        max_w = _infer_agy_context_window(str(obj.get("model") or ""))
                        if post_compact_tok is not None:
                            ci = _build_context_info(post_compact_tok, max_w)
                            if ci:
                                ctx_pct = float(ci["used_pct"])
                        else:
                            in_tok = int(obj.get("input_tokens") or 0)
                            cache_tok = int(obj.get("cache_read_tokens") or 0)
                            if in_tok + cache_tok > 0:
                                ci = _build_context_info(in_tok + cache_tok, max_w)
                                if ci:
                                    ctx_pct = float(ci["used_pct"])
                    elif stype in ("USER_INPUT", "USER_MESSAGE", "USER"):
                        txt = _extract_agy_user_text(obj)
                        if _is_compact_command_text(txt):
                            is_compact_event = True
                        elif want_snippet and not snippet and txt:
                            ag_info = _classify_agent_message(txt, spawned_by)
                            if ag_info and ag_info["hidden"]:
                                if not fallback_snippet:
                                    fallback_snippet = _hub.sanitize_one_line(txt)[:120]
                            else:
                                snippet = _hub.sanitize_one_line(ag_info["body"] if ag_info else txt)[:120]
                    elif stype == "GENERIC":
                        src = str(obj.get("source") or "").upper()
                        content = obj.get("content")
                        if (
                            isinstance(content, str)
                            and src in ("USER", "USER_EXPLICIT")
                            and not content.startswith("Created At:")
                        ):
                            txt = _strip_system_tags(content)
                            if _is_compact_command_text(txt):
                                is_compact_event = True
                            elif want_snippet and not snippet and txt and not txt.startswith("[Message] timestamp="):
                                ag_info = _classify_agent_message(txt, spawned_by)
                                if ag_info and ag_info["hidden"]:
                                    if not fallback_snippet:
                                        fallback_snippet = _hub.sanitize_one_line(txt)[:120]
                                else:
                                    snippet = _hub.sanitize_one_line(ag_info["body"] if ag_info else txt)[:120]
                    if not is_compact_event and content_ts == 0.0:
                        ts_val = _statusline.parse_iso_timestamp(str(obj.get("created_at") or obj.get("timestamp") or ""))
                        if ts_val:
                            content_ts = float(ts_val)
                if (snippet or not want_snippet) and ctx_pct is not None and content_ts > 0.0:
                    break
            if ((snippet or not want_snippet) and ctx_pct is not None and content_ts > 0.0) or read_size >= st.st_size:
                break
    except OSError:
        return "", 0.0, None, 0.0

    if not snippet and fallback_snippet:
        snippet = fallback_snippet
    if ctx_pct is None and post_compact_tok is not None:
        ci = _build_context_info(post_compact_tok, _infer_agy_context_window(""))
        if ci:
            ctx_pct = float(ci["used_pct"])

    with _SNIPPET_CACHE_LOCK:
        if len(_SNIPPET_CACHE) > 256:
            _SNIPPET_CACHE.clear()
        _SNIPPET_CACHE[key] = (st.st_mtime_ns, st.st_size, snippet, ctx_pct, mtime, content_ts)
    return ("" if conv.resident_info else snippet), mtime, ctx_pct, content_ts


def _infer_agy_context_window(model: str) -> int:
    low = (model or "").lower()
    if "claude" in low or "opus" in low or "sonnet" in low or "haiku" in low:
        return 200_000
    # Antigravity CLI clamps active Gemini session context / auto-compact ceiling to 512k
    # (matching `context_window.used_percentage` reported by agy v1.5.30+).
    return 512_000


def _build_context_info(used_tokens: int, max_tokens: int) -> Optional[Dict[str, Any]]:
    if used_tokens <= 0 or max_tokens <= 0:
        return None
    pct = min(100.0, max(0.0, (used_tokens / max_tokens) * 100.0))
    return {
        "used_tokens": int(used_tokens),
        "max_tokens": int(max_tokens),
        "used_pct": round(pct, 1),
        "label": f"{_statusline.format_tokens(used_tokens)}/{_statusline.format_tokens(max_tokens)}",
    }


# ---------------------------------------------------------------------------
# Transcript parsers (AGY & Codex -> unified chat message schema)
# ---------------------------------------------------------------------------

def _strip_system_tags(text: str) -> str:
    if not text:
        return ""
    cleaned = text
    for tag in (
        "CONTEXT_SUMMARY",
        "ADDITIONAL_METADATA",
        "USER_SETTINGS_CHANGE",
        "SYSTEM_MESSAGE",
        "EPHEMERAL_MESSAGE",
    ):
        cleaned = re.sub(rf"<{tag}>[\s\S]*?</{tag}>", "", cleaned)
    cleaned = re.sub(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", r"\1", cleaned)
    cleaned = re.sub(r"</?user_message>", "", cleaned)
    return cleaned.strip()


def _extract_agy_user_text(obj: Dict[str, Any]) -> str:
    for key in ("content", "text", "message", "user_input"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return _strip_system_tags(val)
        if isinstance(val, list):
            parts: List[str] = []
            for item in val:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    t = item.get("text") or item.get("content")
                    if isinstance(t, str):
                        parts.append(t)
            joined = "\n".join(p for p in parts if p.strip())
            if joined.strip():
                return _strip_system_tags(joined)
        if isinstance(val, dict):
            t = val.get("text") or val.get("content")
            if isinstance(t, str) and t.strip():
                return _strip_system_tags(t)
    return ""


def _unquote_json_scalar(val: Any) -> str:
    s = str(val).strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            unq = json.loads(s)
            if isinstance(unq, str):
                return unq.strip()
        except Exception:
            pass
    return s


def _summarize_tool_call(tc: Any) -> Dict[str, str]:
    if not isinstance(tc, dict):
        return {"name": "tool", "summary": str(tc)[:140]}
    name = str(tc.get("name") or tc.get("tool_name") or tc.get("function", {}).get("name") or "tool")
    args = tc.get("arguments") or tc.get("args") or tc.get("input") or tc.get("function", {}).get("arguments")
    summary = ""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            summary = args.strip()[:160]
    if isinstance(args, dict):
        for k in ("toolSummary", "CommandLine", "command", "cmd", "Path", "path", "query", "Description", "Prompt", "Message"):
            if k in args and args[k]:
                summary = _unquote_json_scalar(args[k]).replace("\n", " ")[:180]
                break
        if not summary:
            cleaned_args = {k: _unquote_json_scalar(v) for k, v in args.items()}
            summary = json.dumps(cleaned_args, ensure_ascii=False)[:160]
    return {"name": name, "summary": summary}


def _get_agy_db_max_step_idx(conv_id: str) -> Optional[int]:
    """Read MAX(idx) from AGY's live SQLite conversation DB to align with /rewind truncations."""
    db_path = _hub.APP_DATA_DIR / "conversations" / f"{conv_id}.db"
    if not db_path.is_file():
        return None
    try:
        st = db_path.stat()
        wal_path = db_path.with_name(db_path.name + "-wal")
        if wal_path.is_file():
            wst = wal_path.stat()
            sig = (st.st_mtime_ns, st.st_size, wst.st_mtime_ns, wst.st_size)
        else:
            sig = (st.st_mtime_ns, st.st_size, 0, 0)
    except OSError:
        return None
    with _AGY_DB_MAXSTEP_LOCK:
        cached = _AGY_DB_MAXSTEP_CACHE.get(conv_id)
        if cached and cached[0] == sig:
            return cached[1]
    max_idx: Optional[int] = None
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        row = conn.execute("SELECT MAX(idx) FROM steps").fetchone()
        if row and row[0] is not None:
            max_idx = int(row[0])
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    with _AGY_DB_MAXSTEP_LOCK:
        if len(_AGY_DB_MAXSTEP_CACHE) > 64:
            _AGY_DB_MAXSTEP_CACHE.clear()
        _AGY_DB_MAXSTEP_CACHE[conv_id] = (sig, max_idx)
    return max_idx


_AGY_INC_CACHE: Dict[str, Dict[str, Any]] = {}
_AGY_INC_CACHE_LOCK = threading.Lock()
_CODEX_INC_CACHE: Dict[str, Dict[str, Any]] = {}
_CODEX_INC_CACHE_LOCK = threading.Lock()
_CONVS_LIST_CACHE: Dict[str, Tuple[float, List[_hub.Conversation]]] = {}
_CONVS_LIST_LOCK = threading.Lock()
_CONVS_LIST_TTL_S = 2.0


_CHECKBOX_PREFIX_RE = re.compile(r"^(?:\[([ xX✓✔])\]\s*|([☐☑])\s+)(.*)$")
_OTHER_OPTION_PREFIX_RE = re.compile(
    r"^(?:other(?:\b|\s|[:：.…（(]|$)|write[\s-]*in(?:\b|\s|[:：.…（(]|$)|type\s+(?:something|here)\b|自定义|其他|其它|输入其他|手动输入)",
    re.I,
)


def _strip_checkbox_prefix(lbl: str) -> Tuple[str, Optional[bool]]:
    """Strip leading `[ ] ` / `[x] ` / `☐ ` / `☑ ` checkbox marker from a TUI option label."""
    s = (lbl or "").strip()
    m = _CHECKBOX_PREFIX_RE.match(s)
    if not m:
        return s, None
    box_ch = m.group(1) if m.group(1) is not None else (m.group(2) or "")
    checked = box_ch in ("x", "X", "✓", "✔", "☑")
    return (m.group(3) or "").strip(), checked


def _is_other_option_label(lbl: str) -> bool:
    """Return True if an interactive TUI option label represents a free-text / custom-input entry."""
    s = (lbl or "").strip()
    if not s:
        return False
    # Checkboxed items (`[ ] ...` / `[x] ...`) are selectable options, never free-text Write-in entries.
    if _CHECKBOX_PREFIX_RE.match(s):
        return False
    low = s.lower()
    return (
        bool(_OTHER_OPTION_PREFIX_RE.match(s))
        or "tell claude what to" in low
        or "with this feedback" in low
    )


def _read_agy_pending_ask_question(conv_id: str) -> Optional[List[Dict[str, Any]]]:
    """Read structured pending `ask_question` tool call from AGY's transcript.jsonl, if still unanswered."""
    if not conv_id:
        return None
    tp = _hub.APP_DATA_DIR / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not tp.is_file():
        return None
    try:
        size = tp.stat().st_size
        with open(tp, "rb") as f:
            if size > 65536:
                f.seek(size - 65536)
                f.readline()  # discard partial first line
            raw = f.read().decode("utf-8", errors="ignore")
    except OSError:
        return None

    lines = [ln for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return None

    generic_done_after = 0
    saw_planner_after = False
    for ln in reversed(lines[-40:]):
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        src = str(obj.get("source") or "").upper()
        typ = str(obj.get("type") or "").upper()
        status = str(obj.get("status") or "").upper()
        if src == "USER" or typ == "USER_INPUT":
            return None
        if typ == "GENERIC" and status == "DONE":
            content = str(obj.get("content") or "")
            if re.search(r"(?:^|\n)A1:\s", content):
                return None
            generic_done_after += 1
            continue
        if typ == "PLANNER_RESPONSE":
            tcs = obj.get("tool_calls") or []
            ask_call = None
            if isinstance(tcs, list):
                for tc in tcs:
                    if isinstance(tc, dict) and tc.get("name") == "ask_question":
                        ask_call = tc
                        break
            if ask_call is not None:
                if saw_planner_after or (isinstance(tcs, list) and generic_done_after >= len(tcs)):
                    return None
                args = ask_call.get("args") or {}
                raw_qs = args.get("questions") if isinstance(args, dict) else None
                if isinstance(raw_qs, str):
                    try:
                        raw_qs = json.loads(raw_qs)
                    except Exception:
                        return None
                if not isinstance(raw_qs, list) or not raw_qs:
                    return None
                parsed: List[Dict[str, Any]] = []
                for q in raw_qs:
                    if not isinstance(q, dict):
                        continue
                    q_text = str(q.get("question") or "").strip()
                    opts = q.get("options")
                    if not q_text or not isinstance(opts, list) or not opts:
                        continue
                    parsed.append({
                        "question": q_text,
                        "is_multi_select": bool(q.get("is_multi_select")),
                        "options": [str(o).strip() for o in opts if str(o).strip()],
                    })
                return parsed or None
            saw_planner_after = True
    return None


def _read_complete_lines_from(path: pathlib.Path, offset: int) -> Tuple[List[str], int]:
    """Read complete newline-terminated lines from byte offset, leaving any partial tail for next read."""
    with open(path, "rb") as f:
        if offset > 0:
            f.seek(offset)
        chunk = f.read()
    if not chunk:
        return [], offset
    last_nl = chunk.rfind(b"\n")
    if last_nl < 0:
        return [], offset
    complete = chunk[: last_nl + 1]
    new_offset = offset + len(complete)
    return complete.decode("utf-8", errors="replace").splitlines(), new_offset


def parse_agy_messages(conv_id: str, limit: int = 80) -> Tuple[List[Dict[str, Any]], int, Optional[Dict[str, Any]], List[Dict[str, str]], float]:
    logs_dir = _hub.APP_DATA_DIR / "brain" / conv_id / ".system_generated" / "logs"
    full_path = logs_dir / "transcript_full.jsonl"
    compact_path = logs_dir / "transcript.jsonl"
    transcript = full_path if full_path.is_file() else compact_path
    if not transcript.is_file():
        return [], 0, None, [], 0.0

    max_step_idx = _get_agy_db_max_step_idx(conv_id)
    cache_key = str(transcript)
    try:
        st = transcript.stat()
    except OSError:
        return [], 0, None, [], 0.0

    with _AGY_INC_CACHE_LOCK:
        st_cache = _AGY_INC_CACHE.get(cache_key)
        was_clipped = bool(st_cache and st_cache.get("clipped"))
        can_inc = (
            st_cache is not None
            and st_cache["inode"] == st.st_ino
            and st.st_size >= st_cache["offset"]
            and (
                max_step_idx is None
                or st_cache["max_step_idx"] is None
                or max_step_idx >= st_cache["max_step_idx"]
            )
            and not (was_clipped and (max_step_idx != st_cache["max_step_idx"] or st.st_size > st_cache["offset"]))
        )
        if can_inc and st.st_size == st_cache["offset"] and max_step_idx == st_cache["max_step_idx"]:
            all_msgs = st_cache["messages"]
            total = len(all_msgs)
            out_msgs = all_msgs[-limit:] if (limit > 0 and total > limit) else list(all_msgs)
            return out_msgs, total, st_cache["latest_ctx"], st_cache["latest_steps"], st_cache["latest_steps_ts"]
        inc_base = {
            "inode": st_cache["inode"],
            "offset": st_cache["offset"],
            "line_idx": st_cache["line_idx"],
            "last_sidx": st_cache["last_sidx"],
            "messages": list(st_cache["messages"]),
            "latest_ctx": st_cache["latest_ctx"],
            "latest_steps": list(st_cache["latest_steps"]),
            "latest_steps_ts": st_cache["latest_steps_ts"],
        } if can_inc else None

    need_full = inc_base is None
    clipped_by_max = False
    parsed_objs: List[Tuple[int, Dict[str, Any]]] = []
    if not need_full and inc_base is not None:
        try:
            new_lines, new_offset = _read_complete_lines_from(transcript, inc_base["offset"])
        except OSError:
            return [], 0, None, [], 0.0
        cur_idx = inc_base["line_idx"]
        last_sidx = inc_base["last_sidx"]
        for line in new_lines:
            s = line.strip()
            idx_here = cur_idx
            cur_idx += 1
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            raw_sidx = obj.get("step_index")
            sidx = int(raw_sidx) if isinstance(raw_sidx, int) else None
            if max_step_idx is not None and sidx is not None and sidx > max_step_idx:
                clipped_by_max = True
                continue
            if sidx is not None:
                if sidx <= last_sidx:
                    # Rewind detected in appended lines -> fall back to full rebuild
                    need_full = True
                    break
                last_sidx = sidx
            parsed_objs.append((idx_here, obj))
        if not need_full:
            messages = inc_base["messages"]
            latest_ctx = inc_base["latest_ctx"]
            latest_steps = inc_base["latest_steps"]
            latest_steps_ts = inc_base["latest_steps_ts"]
            final_offset = new_offset
            final_line_idx = cur_idx
            final_last_sidx = last_sidx

    if need_full:
        clipped_by_max = False
        try:
            raw_lines, final_offset = _read_complete_lines_from(transcript, 0)
            # Also include a trailing line without newline if file doesn't end with \n
            if final_offset < st.st_size:
                raw_lines = transcript.read_text(encoding="utf-8", errors="replace").splitlines()
                final_offset = st.st_size
        except OSError:
            return [], 0, None, [], 0.0
        parsed_objs = []
        last_sidx = -1
        for idx, line in enumerate(raw_lines):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            raw_sidx = obj.get("step_index")
            sidx = int(raw_sidx) if isinstance(raw_sidx, int) else None
            if sidx is not None:
                if sidx <= last_sidx:
                    while parsed_objs and isinstance(parsed_objs[-1][1].get("step_index"), int) and int(parsed_objs[-1][1]["step_index"]) >= sidx:
                        parsed_objs.pop()
                last_sidx = sidx
            parsed_objs.append((idx, obj))
        if max_step_idx is not None:
            before_n = len(parsed_objs)
            parsed_objs = [
                (idx, obj)
                for idx, obj in parsed_objs
                if not (isinstance(obj.get("step_index"), int) and int(obj["step_index"]) > max_step_idx)
            ]
            if len(parsed_objs) < before_n:
                clipped_by_max = True
        messages = []
        latest_ctx = None
        latest_steps = []
        latest_steps_ts = 0.0
        final_line_idx = len(raw_lines)
        final_last_sidx = last_sidx

    # Clone tail message before mutating in incremental mode so cached snapshots stay isolated
    if not need_full and messages:
        tail_m = dict(messages[-1])
        tail_m["tools"] = list(tail_m.get("tools") or [])
        messages[-1] = tail_m

    # Merge consecutive assistant thinking/tool steps before final response or keep distinct turns cleanly
    for idx, obj in parsed_objs:

        stype = str(obj.get("type") or "").upper()
        ts = str(obj.get("created_at") or obj.get("timestamp") or "")
        step_id = str(obj.get("step_index") if obj.get("step_index") is not None else idx)

        if stype in ("USER_INPUT", "USER_MESSAGE", "USER"):
            txt = _extract_agy_user_text(obj)
            if txt:
                messages.append({
                    "id": f"u-{step_id}",
                    "role": "user",
                    "text": txt,
                    "thinking": "",
                    "tools": [],
                    "model": "",
                    "ts": ts,
                })
        elif stype == "PLANNER_RESPONSE":
            in_tok = int(obj.get("input_tokens") or 0)
            cache_tok = int(obj.get("cache_read_tokens") or 0)
            if in_tok + cache_tok > 0:
                latest_ctx = _build_context_info(in_tok + cache_tok, _infer_agy_context_window(str(obj.get("model") or "")))
            resp_text = str(
                obj.get("content")
                or obj.get("response")
                or obj.get("modified_response")
                or obj.get("text")
                or ""
            ).strip()
            thinking = str(obj.get("thinking") or "").strip()
            raw_tcs = obj.get("tool_calls")
            tools: List[Dict[str, str]] = []
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    if isinstance(tc, dict) and tc.get("name") == "update_steps":
                        parsed_steps = _parse_agy_steps_arg(tc.get("args") or tc.get("arguments"))
                        if parsed_steps:
                            latest_steps = parsed_steps
                            parsed_ts = _statusline.parse_iso_timestamp(ts) if ts else None
                            latest_steps_ts = float(parsed_ts or 0.0)
                    tools.append(_summarize_tool_call(tc))
            if not resp_text and not thinking and not tools:
                continue
            model = str(obj.get("model") or "")
            # Group intermediate tool-only assistant steps into the previous assistant bubble if it had no final text
            if (
                messages
                and messages[-1]["role"] == "assistant"
                and not messages[-1]["text"]
            ):
                prev = messages[-1]
                if thinking:
                    prev["thinking"] = (prev["thinking"] + "\n\n" + thinking).strip() if prev["thinking"] else thinking
                if tools:
                    prev["tools"].extend(tools)
                if resp_text:
                    prev["text"] = resp_text
                if model:
                    prev["model"] = model
                if ts:
                    prev["ts"] = ts
            else:
                messages.append({
                    "id": f"a-{step_id}",
                    "role": "assistant",
                    "text": resp_text,
                    "thinking": thinking,
                    "tools": tools,
                    "model": model,
                    "ts": ts,
                })
        elif stype == "CHECKPOINT":
            out_tok = max(int(obj.get("output_tokens") or 0), 0)
            prev_max = int(latest_ctx.get("max_tokens") or _infer_agy_context_window("")) if isinstance(latest_ctx, dict) else _infer_agy_context_window("")
            latest_ctx = _build_context_info(out_tok + 15000, prev_max)
            messages.append({
                "id": f"c-{step_id}",
                "role": "system",
                "kind": "compact",
                "text": "上下文已压缩",
                "thinking": "",
                "tools": [],
                "model": "",
                "ts": ts,
            })
        elif stype in ("GENERIC",):
            # Only treat GENERIC as user input when explicitly sourced from USER (never MODEL tool output)
            src = str(obj.get("source") or "").upper()
            content = obj.get("content")
            if (
                isinstance(content, str)
                and src in ("USER", "USER_EXPLICIT")
                and not content.startswith("Created At:")
            ):
                txt = _strip_system_tags(content)
                if txt and not txt.startswith("[Message] timestamp="):
                    messages.append({
                        "id": f"g-{step_id}",
                        "role": "user",
                        "text": txt,
                        "thinking": "",
                        "tools": [],
                        "model": "",
                        "ts": ts,
                    })

    with _AGY_INC_CACHE_LOCK:
        if len(_AGY_INC_CACHE) > 24:
            _AGY_INC_CACHE.clear()
        _AGY_INC_CACHE[cache_key] = {
            "inode": st.st_ino,
            "offset": final_offset,
            "line_idx": final_line_idx,
            "last_sidx": final_last_sidx,
            "max_step_idx": max_step_idx,
            "clipped": clipped_by_max,
            "messages": messages,
            "latest_ctx": latest_ctx,
            "latest_steps": latest_steps,
            "latest_steps_ts": latest_steps_ts,
        }
    total = len(messages)
    out_msgs = messages[-limit:] if (limit > 0 and total > limit) else list(messages)
    return out_msgs, total, latest_ctx, latest_steps, latest_steps_ts


_CODEX_UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)


def _find_codex_rollout_file(conv_id: str) -> Optional[pathlib.Path]:
    global _CODEX_INDEX_CACHE
    now = time.time()
    with _CODEX_INDEX_LOCK:
        ts, idx = _CODEX_INDEX_CACHE
        if (now - ts) < 30.0 and idx:
            hit = idx.get(conv_id)
            if hit and hit.is_file():
                return hit
        if (now - ts) >= 30.0 or not idx:
            sessions_dir = _hub.CODEX_HOME / "sessions"
            new_idx: Dict[str, pathlib.Path] = {}
            if sessions_dir.is_dir():
                for p in sessions_dir.rglob("*.jsonl"):
                    m = _CODEX_UUID_RE.search(p.name)
                    if m:
                        cid = m.group(1)
                        prev = new_idx.get(cid)
                        if prev is None:
                            new_idx[cid] = p
                        else:
                            try:
                                if p.stat().st_mtime > prev.stat().st_mtime:
                                    new_idx[cid] = p
                            except OSError:
                                pass
            _CODEX_INDEX_CACHE = (now, new_idx)
            idx = new_idx
        hit = idx.get(conv_id)
        return hit if (hit and hit.is_file()) else None


def parse_codex_messages(conv_id: str, limit: int = 80) -> Tuple[List[Dict[str, Any]], int, Optional[Dict[str, Any]]]:
    rollout = _find_codex_rollout_file(conv_id)
    if not rollout:
        return [], 0, None

    cache_key = str(rollout)
    try:
        st = rollout.stat()
    except OSError:
        return [], 0, None

    with _CODEX_INC_CACHE_LOCK:
        st_cache = _CODEX_INC_CACHE.get(cache_key)
        can_inc = (
            st_cache is not None
            and st_cache["inode"] == st.st_ino
            and st.st_size >= st_cache["offset"]
        )
        if can_inc and st.st_size == st_cache["offset"]:
            all_msgs = st_cache["messages"]
            total = len(all_msgs)
            out_msgs = all_msgs[-limit:] if (limit > 0 and total > limit) else list(all_msgs)
            return out_msgs, total, st_cache["latest_ctx"]
        inc_base = {
            "offset": st_cache["offset"],
            "line_idx": st_cache["line_idx"],
            "messages": list(st_cache["messages"]),
            "cur_model": st_cache["cur_model"],
            "latest_ctx": st_cache["latest_ctx"],
        } if can_inc else None

    try:
        start_offset = inc_base["offset"] if inc_base is not None else 0
        raw_lines, final_offset = _read_complete_lines_from(rollout, start_offset)
        if inc_base is None and final_offset < st.st_size:
            raw_lines = rollout.read_text(encoding="utf-8", errors="replace").splitlines()
            final_offset = st.st_size
    except OSError:
        return [], 0, None

    if inc_base is not None:
        messages = inc_base["messages"]
        if messages:
            tail_m = dict(messages[-1])
            tail_m["tools"] = list(tail_m.get("tools") or [])
            messages[-1] = tail_m
        cur_model = inc_base["cur_model"]
        latest_ctx = inc_base["latest_ctx"]
        base_idx = inc_base["line_idx"]
    else:
        messages = []
        cur_model = ""
        latest_ctx = None
        base_idx = 0

    for rel_idx, line in enumerate(raw_lines):
        idx = base_idx + rel_idx
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        rtype = obj.get("type")
        payload = obj.get("payload")
        ts = str(obj.get("timestamp") or "")

        if rtype == "turn_context" and isinstance(payload, dict):
            m = payload.get("model")
            if isinstance(m, str) and m:
                cur_model = m
            continue

        if rtype == "compacted":
            messages.append({
                "id": f"cx-c-{idx}",
                "role": "system",
                "kind": "compact",
                "text": "上下文已压缩",
                "thinking": "",
                "tools": [],
                "model": "",
                "ts": ts,
            })
            continue

        if rtype == "event_msg" and isinstance(payload, dict) and payload.get("type") == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                max_w = int(info.get("model_context_window") or 0)
                last_u = info.get("last_token_usage")
                if isinstance(last_u, dict) and max_w > 0:
                    used = int(last_u.get("input_tokens") or 0) or int(last_u.get("total_tokens") or 0)
                    if used > 0:
                        latest_ctx = _build_context_info(used, max_w)
            continue

        if rtype != "response_item" or not isinstance(payload, dict):
            continue

        ptype = payload.get("type")
        if ptype == "message":
            role = str(payload.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            content_items = payload.get("content")
            parts: List[str] = []
            if isinstance(content_items, list):
                for item in content_items:
                    if isinstance(item, dict):
                        t = item.get("text")
                        if isinstance(t, str) and t.strip():
                            parts.append(t)
            elif isinstance(content_items, str):
                parts.append(content_items)
            text = "\n".join(parts).strip()
            if not text:
                continue
            # Skip Codex boilerplate instruction blocks injected as user messages
            if role == "user" and (
                text.startswith("# AGENTS.md instructions")
                or text.startswith("<environment_context>")
                or text.startswith("<permissions instructions>")
                or text.startswith("<collaboration_mode>")
                or text.startswith("<turn_aborted>")
            ):
                continue

            if role == "assistant" and messages and messages[-1]["role"] == "assistant" and not messages[-1]["text"]:
                messages[-1]["text"] = text
                if ts:
                    messages[-1]["ts"] = ts
            else:
                messages.append({
                    "id": f"c-{idx}",
                    "role": role,
                    "text": text,
                    "thinking": "",
                    "tools": [],
                    "model": cur_model if role == "assistant" else "",
                    "ts": ts,
                })
        elif ptype == "reasoning":
            summaries = payload.get("summary")
            r_parts: List[str] = []
            if isinstance(summaries, list):
                for s in summaries:
                    if isinstance(s, dict) and isinstance(s.get("text"), str):
                        r_parts.append(s["text"])
            r_text = "\n".join(r_parts).strip()
            if not r_text:
                continue
            if messages and messages[-1]["role"] == "assistant" and not messages[-1]["text"]:
                prev = messages[-1]
                prev["thinking"] = (prev["thinking"] + "\n\n" + r_text).strip() if prev["thinking"] else r_text
            else:
                messages.append({
                    "id": f"cr-{idx}",
                    "role": "assistant",
                    "text": "",
                    "thinking": r_text,
                    "tools": [],
                    "model": cur_model,
                    "ts": ts,
                })
        elif ptype in ("function_call", "custom_tool_call"):
            tc = _summarize_tool_call({
                "name": payload.get("name") or ptype,
                "arguments": payload.get("arguments") or payload.get("input") or "",
            })
            if messages and messages[-1]["role"] == "assistant" and not messages[-1]["text"]:
                messages[-1]["tools"].append(tc)
            else:
                messages.append({
                    "id": f"ct-{idx}",
                    "role": "assistant",
                    "text": "",
                    "thinking": "",
                    "tools": [tc],
                    "model": cur_model,
                    "ts": ts,
                })

    with _CODEX_INC_CACHE_LOCK:
        if len(_CODEX_INC_CACHE) > 24:
            _CODEX_INC_CACHE.clear()
        _CODEX_INC_CACHE[cache_key] = {
            "inode": st.st_ino,
            "offset": final_offset,
            "line_idx": base_idx + len(raw_lines),
            "messages": messages,
            "cur_model": cur_model,
            "latest_ctx": latest_ctx,
        }
    total = len(messages)
    out_msgs = messages[-limit:] if (limit > 0 and total > limit) else list(messages)
    return out_msgs, total, latest_ctx


# ---------------------------------------------------------------------------
# Claude Code (`claude agents`) adapter & tail-seek transcript parser
# ---------------------------------------------------------------------------

_SESSIONS_RESP_BUILDING: set = set()
_SESSIONS_RESP_GEN = 0


def _invalidate_claude_cache() -> None:
    global _CLAUDE_SESS_CACHE, _SESSIONS_RESP_GEN
    with _CLAUDE_SESS_CACHE_LOCK:
        _CLAUDE_SESS_CACHE = (0.0, [])
    with _CLAUDE_FG_BUSY_LOCK:
        _CLAUDE_FG_BUSY_CACHE.clear()
    with _SESSIONS_RESP_LOCK:
        _SESSIONS_RESP_GEN += 1
        _SESSIONS_RESP_CACHE.clear()


def _invalidate_sessions_cache() -> None:
    global _SESSIONS_RESP_GEN
    with _SESSIONS_RESP_LOCK:
        _SESSIONS_RESP_GEN += 1
        _SESSIONS_RESP_CACHE.clear()
    with _CONVS_LIST_LOCK:
        _CONVS_LIST_CACHE.clear()


def _find_claude_transcript(session_id: str, cwd: str = "") -> Optional[pathlib.Path]:
    if not session_id or not CLAUDE_PROJECTS_DIR.is_dir():
        return None
    if cwd:
        enc = cwd.replace("/", "-")
        direct = CLAUDE_PROJECTS_DIR / enc / f"{session_id}.jsonl"
        if direct.is_file():
            return direct
    now = time.time()
    with _CLAUDE_FILE_CACHE_LOCK:
        cached = _CLAUDE_FILE_CACHE.get(session_id)
        if cached and (now - cached[0]) < 120.0 and cached[1].is_file():
            return cached[1]
    for proj_dir in CLAUDE_PROJECTS_DIR.iterdir():
        if not proj_dir.is_dir():
            continue
        cand = proj_dir / f"{session_id}.jsonl"
        if cand.is_file():
            with _CLAUDE_FILE_CACHE_LOCK:
                if len(_CLAUDE_FILE_CACHE) > 256:
                    _CLAUDE_FILE_CACHE.clear()
                _CLAUDE_FILE_CACHE[session_id] = (now, cand)
            return cand
    return None


def _strip_claude_user_tags(text: str) -> str:
    if not text:
        return ""
    cleaned = text
    for tag in (
        "system-reminder",
        "local-command-caveat",
        "local-command-stdout",
        "local-command-stderr",
        "task-notification",
        "command-message",
        "command-args",
        "lark_sender_context",
        "lark_context",
    ):
        cleaned = re.sub(rf"<{tag}>[\s\S]*?</{tag}>", "", cleaned)
    cleaned = re.sub(r"<command-name>\s*([\s\S]*?)\s*</command-name>", r"\1", cleaned)
    cleaned = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", cleaned)
    cleaned = cleaned.strip()
    if cleaned.startswith("This session is being continued from a previous conversation"):
        return ""
    return cleaned


def _claude_queued_prompt_as_user(obj: Dict[str, Any]) -> Dict[str, Any]:
    """Wrap a mid-turn `attachment.queued_command` (commandMode=prompt) as a user-row-shaped dict."""
    att = obj.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command" or att.get("commandMode") != "prompt":
        return {}
    return {"isSidechain": obj.get("isSidechain"), "message": {"role": "user", "content": att.get("prompt")}}


def _extract_claude_user_text(obj: Dict[str, Any]) -> str:
    if obj.get("isMeta") or obj.get("isSidechain"):
        return ""
    msg = obj.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return _strip_claude_user_tags(content)
    if isinstance(content, list):
        parts: List[str] = []
        for blk in content:
            if isinstance(blk, str) and blk.strip():
                parts.append(blk)
            elif isinstance(blk, dict) and blk.get("type") == "text":
                t = blk.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t)
        return _strip_claude_user_tags("\n".join(parts))
    return ""


def _tail_claude_snippet_and_mtime(path: Optional[pathlib.Path]) -> Tuple[str, float, Optional[float], float]:
    if not path or not path.is_file():
        return "", 0.0, None, 0.0
    try:
        st = path.stat()
        mtime = float(st.st_mtime)
        key = str(path)
        with _SNIPPET_CACHE_LOCK:
            cached = _SNIPPET_CACHE.get(key)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return cached[2], cached[4], cached[3], cached[5]
        snippet = ""
        fallback_snippet = ""
        ctx_pct: Optional[float] = None
        post_compact_tok: Optional[int] = None
        last_event_ts: float = 0.0
        content_ts: float = 0.0
        spawned_by = _hub.get_spawned_by(path.stem)
        for chunk_size in (262144, 1048576, 4194304):
            read_size = min(st.st_size, chunk_size)
            with open(path, "rb") as f:
                if st.st_size > read_size:
                    f.seek(st.st_size - read_size)
                chunk = f.read(read_size).decode("utf-8", errors="replace")
            lines = chunk.splitlines()
            if st.st_size > read_size and lines:
                lines = lines[1:]
            for ln in reversed(lines):
                if (last_event_ts == 0.0 or content_ts == 0.0) and '"timestamp"' in ln:
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict):
                            etype = obj.get("type")
                            ts_val = _statusline.parse_iso_timestamp(str(obj.get("timestamp") or ""))
                            if ts_val:
                                if last_event_ts == 0.0 and etype in ("user", "assistant", "system", "attachment"):
                                    last_event_ts = float(ts_val)
                                if content_ts == 0.0:
                                    is_real_content = False
                                    if etype == "assistant" and not obj.get("isSidechain"):
                                        is_real_content = True
                                    elif etype == "user" and not obj.get("isCompactSummary") and not obj.get("isMeta"):
                                        raw_msg = obj.get("message")
                                        raw_content = raw_msg.get("content") if isinstance(raw_msg, dict) else ""
                                        raw_str = raw_content if isinstance(raw_content, str) else ""
                                        if not _is_compact_command_text(raw_str) and not _is_compact_command_text(_extract_claude_user_text(obj)):
                                            is_real_content = True
                                    elif etype == "attachment":
                                        att = obj.get("attachment")
                                        if isinstance(att, dict) and att.get("type") == "queued_command":
                                            q_txt = _extract_claude_user_text(_claude_queued_prompt_as_user(obj))
                                            if q_txt and not _is_compact_command_text(q_txt):
                                                is_real_content = True
                                    if is_real_content:
                                        content_ts = float(ts_val)
                    except json.JSONDecodeError:
                        pass
                if ctx_pct is None and post_compact_tok is None and '"compact_boundary"' in ln:
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict) and obj.get("type") == "system" and obj.get("subtype") == "compact_boundary":
                            cm = obj.get("compactMetadata")
                            if isinstance(cm, dict) and int(cm.get("postTokens") or 0) > 0:
                                post_compact_tok = int(cm["postTokens"])
                    except json.JSONDecodeError:
                        pass
                if ctx_pct is None and ('"type":"assistant"' in ln or '"type": "assistant"' in ln):
                    try:
                        obj = json.loads(ln)
                        if isinstance(obj, dict) and obj.get("type") == "assistant" and not obj.get("isSidechain"):
                            msg = obj.get("message")
                            if isinstance(msg, dict):
                                max_w = _infer_claude_context_window(str(msg.get("model") or ""))
                                if post_compact_tok is not None:
                                    ci = _build_context_info(post_compact_tok, max_w)
                                    if ci:
                                        ctx_pct = float(ci["used_pct"])
                                elif isinstance(msg.get("usage"), dict):
                                    u = msg["usage"]
                                    used = (
                                        int(u.get("input_tokens") or 0)
                                        + int(u.get("cache_creation_input_tokens") or 0)
                                        + int(u.get("cache_read_input_tokens") or 0)
                                    )
                                    if used > 0:
                                        ci = _build_context_info(used, max_w)
                                        if ci:
                                            ctx_pct = float(ci["used_pct"])
                    except json.JSONDecodeError:
                        pass
                if not snippet and ('"type":"last-prompt"' in ln or '"type": "last-prompt"' in ln):
                    try:
                        obj = json.loads(ln)
                        lp = _strip_claude_user_tags(str(obj.get("lastPrompt") or ""))
                        if lp:
                            ag_info = _classify_agent_message(lp, spawned_by)
                            if ag_info and ag_info["hidden"]:
                                if not fallback_snippet:
                                    fallback_snippet = _hub.sanitize_one_line(lp)[:120]
                            else:
                                snippet = _hub.sanitize_one_line(ag_info["body"] if ag_info else lp)[:120]
                    except json.JSONDecodeError:
                        pass
                if not snippet and ('"type":"user"' in ln or '"type": "user"' in ln or '"queued_command"' in ln):
                    try:
                        obj = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict) and obj.get("type") in ("user", "attachment"):
                        txt = _extract_claude_user_text(obj if obj.get("type") == "user" else _claude_queued_prompt_as_user(obj))
                        if txt:
                            ag_info = _classify_agent_message(txt, spawned_by)
                            if ag_info and ag_info["hidden"]:
                                if not fallback_snippet:
                                    fallback_snippet = _hub.sanitize_one_line(txt)[:120]
                            else:
                                snippet = _hub.sanitize_one_line(ag_info["body"] if ag_info else txt)[:120]
                if snippet and ctx_pct is not None and last_event_ts > 0.0 and content_ts > 0.0:
                    break
            if (snippet and ctx_pct is not None and last_event_ts > 0.0 and content_ts > 0.0) or read_size >= st.st_size:
                break
        if not snippet and fallback_snippet:
            snippet = fallback_snippet
        if ctx_pct is None and post_compact_tok is not None:
            ci = _build_context_info(post_compact_tok, _infer_claude_context_window(""))
            if ci:
                ctx_pct = float(ci["used_pct"])
    except OSError:
        return "", 0.0, None, 0.0
    effective_mtime = last_event_ts if last_event_ts > 0.0 else mtime
    with _SNIPPET_CACHE_LOCK:
        if len(_SNIPPET_CACHE) > 256:
            _SNIPPET_CACHE.clear()
        _SNIPPET_CACHE[key] = (st.st_mtime_ns, st.st_size, snippet, ctx_pct, effective_mtime, content_ts)
    return snippet, effective_mtime, ctx_pct, content_ts


_CLAUDE_SETTINGS_CTX_CACHE: Tuple[int, Dict[str, int], int] = (0, {}, 0)


def _load_claude_auto_compact_windows() -> Tuple[Dict[str, int], int]:
    """Read per-model and default `autoCompactWindow` from ~/.claude/settings.json (mtime-cached)."""
    global _CLAUDE_SETTINGS_CTX_CACHE
    p = pathlib.Path.home() / ".claude" / "settings.json"
    try:
        mtime_ns = p.stat().st_mtime_ns
    except OSError:
        return {}, 0
    if _CLAUDE_SETTINGS_CTX_CACHE[0] == mtime_ns:
        return _CLAUDE_SETTINGS_CTX_CACHE[1], _CLAUDE_SETTINGS_CTX_CACHE[2]
    per_model: Dict[str, int] = {}
    default_win = 0
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            dw = int(data.get("autoCompactWindow") or 0)
            if dw > 0:
                default_win = dw
            ms = data.get("modelSettings")
            if isinstance(ms, dict):
                for mk, mv in ms.items():
                    if isinstance(mv, dict):
                        w = int(mv.get("autoCompactWindow") or 0)
                        if w > 0:
                            per_model[str(mk).strip().lower()] = w
    except Exception:
        pass
    _CLAUDE_SETTINGS_CTX_CACHE = (mtime_ns, per_model, default_win)
    return per_model, default_win


def _infer_claude_context_window(model: str) -> int:
    low = (model or "").strip().lower()
    per_model, default_win = _load_claude_auto_compact_windows()
    if low and low in per_model:
        return per_model[low]
    if default_win > 0:
        return default_win
    if any(k in low for k in ("opus-5", "sonnet-5", "fable-5", "opus-4-6", "sonnet-4-6", "1m")):
        return 1_000_000
    return 200_000


def _filter_claude_active_branch(objs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Follow parentUuid/logicalParentUuid backwards from the latest tree node so branches discarded by `/rewind` are excluded."""
    parent_of: Dict[str, str] = {}
    latest_leaf = ""
    for o in objs:
        if o.get("isSidechain"):
            continue
        u = o.get("uuid")
        if isinstance(u, str) and u:
            parent_of[u] = str(o.get("parentUuid") or o.get("logicalParentUuid") or "")
            latest_leaf = u
    if not latest_leaf:
        return [o for o in objs if not o.get("isSidechain")]
    active: set = set()
    cur = latest_leaf
    while cur and cur not in active:
        active.add(cur)
        cur = parent_of.get(cur, "")
    out: List[Dict[str, Any]] = []
    for o in objs:
        if o.get("isSidechain"):
            continue
        u = o.get("uuid")
        if isinstance(u, str) and u and u not in active:
            continue
        out.append(o)
    return out


def parse_claude_messages(
    conv_id: str,
    cwd: str = "",
    limit: int = 10,
) -> Tuple[List[Dict[str, Any]], int, Optional[Dict[str, Any]], List[Dict[str, str]], float]:
    path = _find_claude_transcript(conv_id, cwd)
    if not path or not path.is_file():
        return [], 0, None, [], 0.0
    try:
        st = path.stat()
        cache_key = str(path)
        with _CLAUDE_MSG_CACHE_LOCK:
            cached = _CLAUDE_MSG_CACHE.get(cache_key)
            if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and cached[2] == limit:
                disk_steps, disk_steps_ts = _load_claude_tasklist(conv_id)
                if disk_steps:
                    return cached[3], cached[4], cached[5], disk_steps, disk_steps_ts
                return cached[3], cached[4], cached[5], cached[6], cached[7]
    except OSError:
        return [], 0, None, [], 0.0

    # Progressive tail-seek so 140MB+ Claude transcripts stay sub-20ms
    want = max(limit, 10)
    messages: List[Dict[str, Any]] = []
    latest_ctx: Optional[Dict[str, Any]] = None
    latest_steps: List[Dict[str, str]] = []
    latest_steps_ts: float = 0.0
    reached_start = False
    bytes_read = 0

    for chunk_size in (512 * 1024, 2 * 1024 * 1024, 6 * 1024 * 1024, 16 * 1024 * 1024):
        read_size = min(st.st_size, chunk_size)
        reached_start = read_size >= st.st_size
        bytes_read = read_size
        try:
            with open(path, "rb") as f:
                if st.st_size > read_size:
                    f.seek(st.st_size - read_size)
                raw = f.read(read_size).decode("utf-8", errors="replace")
        except OSError:
            return [], 0, None, [], 0.0

        lines = raw.splitlines()
        if not reached_start and lines:
            lines = lines[1:]

        messages = []
        latest_ctx = None
        latest_steps = []
        latest_steps_ts = 0.0

        parsed_objs: List[Dict[str, Any]] = []
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and not obj.get("isSidechain"):
                parsed_objs.append(obj)
        active_objs = _filter_claude_active_branch(parsed_objs)

        for idx, obj in enumerate(active_objs):
            etype = obj.get("type")
            ts = str(obj.get("timestamp") or "")
            uid = str(obj.get("uuid") or idx)

            if etype == "system" and obj.get("subtype") == "compact_boundary":
                cm = obj.get("compactMetadata")
                if isinstance(cm, dict) and int(cm.get("postTokens") or 0) > 0:
                    prev_max = int(latest_ctx.get("max_tokens") or _infer_claude_context_window("")) if isinstance(latest_ctx, dict) else _infer_claude_context_window("")
                    latest_ctx = _build_context_info(int(cm["postTokens"]), prev_max)
                messages.append({
                    "id": f"cc-c-{uid}",
                    "role": "system",
                    "kind": "compact",
                    "text": "上下文已压缩",
                    "thinking": "",
                    "tools": [],
                    "model": "",
                    "ts": ts,
                })
            elif etype == "system" and obj.get("subtype") == "local_command":
                raw_lc = str(obj.get("content") or "")
                m_err = re.search(r"<local-command-stderr>(.*?)</local-command-stderr>", raw_lc, re.S)
                if m_err:
                    err_txt = m_err.group(1).strip()
                    if err_txt:
                        messages.append({
                            "id": f"cc-err-{uid}",
                            "role": "system",
                            "kind": "error",
                            "text": err_txt,
                            "thinking": "",
                            "tools": [],
                            "model": "",
                            "ts": ts,
                        })
            elif etype == "user" or etype == "attachment":
                # Messages that arrive mid-turn (user, peer session, Lark messenger) are written as
                # attachment.queued_command instead of a user row; treat them as user messages.
                txt = _extract_claude_user_text(obj if etype == "user" else _claude_queued_prompt_as_user(obj))
                if txt:
                    messages.append({
                        "id": f"cc-u-{uid}",
                        "role": "user",
                        "text": txt,
                        "thinking": "",
                        "tools": [],
                        "model": "",
                        "ts": ts,
                    })
            elif etype == "assistant":
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                model = str(msg.get("model") or "")
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    used = (
                        int(usage.get("input_tokens") or 0)
                        + int(usage.get("cache_creation_input_tokens") or 0)
                        + int(usage.get("cache_read_input_tokens") or 0)
                    )
                    if used > 0:
                        latest_ctx = _build_context_info(used, _infer_claude_context_window(model))
                blocks = msg.get("content")
                if not isinstance(blocks, list):
                    continue
                text_parts: List[str] = []
                think_parts: List[str] = []
                tools: List[Dict[str, str]] = []
                for blk in blocks:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text":
                        t = str(blk.get("text") or "").strip()
                        if t:
                            text_parts.append(t)
                    elif btype == "thinking":
                        th = str(blk.get("thinking") or "").strip()
                        if th:
                            think_parts.append(th)
                    elif btype == "tool_use":
                        tname = str(blk.get("name") or "tool")
                        tinput = blk.get("input")
                        if tname == "TodoWrite" and isinstance(tinput, dict) and isinstance(tinput.get("todos"), list):
                            parsed_st: List[Dict[str, str]] = []
                            for td in tinput["todos"]:
                                if isinstance(td, dict) and td.get("content"):
                                    raw_s = str(td.get("status") or "pending")
                                    mapped = "done" if raw_s == "completed" else raw_s
                                    parsed_st.append({"title": str(td["content"]), "status": mapped})
                            if parsed_st:
                                latest_steps = parsed_st
                                parsed_ts = _statusline.parse_iso_timestamp(ts) if ts else None
                                latest_steps_ts = float(parsed_ts or 0.0)
                        tools.append(_summarize_tool_call({"name": tname, "input": tinput}))

                resp_text = "\n\n".join(text_parts).strip()
                if resp_text in ("No response requested.", "No response requested"):
                    resp_text = ""
                thinking = "\n\n".join(think_parts).strip()
                if not resp_text and not thinking and not tools:
                    continue
                if messages and messages[-1]["role"] == "assistant" and not messages[-1]["text"]:
                    prev = messages[-1]
                    if thinking:
                        prev["thinking"] = (prev["thinking"] + "\n\n" + thinking).strip() if prev["thinking"] else thinking
                    if tools:
                        prev["tools"].extend(tools)
                    if resp_text:
                        prev["text"] = resp_text
                    if model:
                        prev["model"] = model
                    if ts:
                        prev["ts"] = ts
                else:
                    messages.append({
                        "id": f"cc-a-{uid}",
                        "role": "assistant",
                        "text": resp_text,
                        "thinking": thinking,
                        "tools": tools,
                        "model": model,
                        "ts": ts,
                    })

        if reached_start or len(messages) >= want + 4:
            break

    if reached_start:
        total = len(messages)
    else:
        rem_bytes = max(0, st.st_size - bytes_read)
        avg_b = max(1024, bytes_read // max(1, len(messages)))
        total = len(messages) + max(10, min(500, rem_bytes // avg_b))

    if limit > 0 and len(messages) > limit:
        messages = messages[-limit:]
    with _CLAUDE_MSG_CACHE_LOCK:
        if len(_CLAUDE_MSG_CACHE) > 32:
            _CLAUDE_MSG_CACHE.clear()
        _CLAUDE_MSG_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, limit, messages, total, latest_ctx, latest_steps, latest_steps_ts)
    disk_steps, disk_steps_ts = _load_claude_tasklist(conv_id)
    if disk_steps:
        return messages, total, latest_ctx, disk_steps, disk_steps_ts
    return messages, total, latest_ctx, latest_steps, latest_steps_ts


def _parse_agy_steps_arg(raw_args: Any) -> List[Dict[str, Any]]:
    """Parse AGY update_steps args where args or args['steps'] may be JSON-encoded strings."""
    args = raw_args
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return []
    if not isinstance(args, dict):
        return []
    raw_steps = args.get("steps")
    if isinstance(raw_steps, str):
        try:
            raw_steps = json.loads(raw_steps)
        except Exception:
            return []
    if not isinstance(raw_steps, list):
        return []
    out: List[Dict[str, Any]] = []
    for st_item in raw_steps:
        if isinstance(st_item, dict) and st_item.get("title"):
            out.append({
                "title": str(st_item.get("title")),
                "status": str(st_item.get("status") or "pending"),
            })
    return out


def _load_claude_tasklist(conv_id: str) -> Tuple[List[Dict[str, Any]], float]:
    """Read native Claude Code TaskCreate/TaskUpdate files in ~/.claude/tasks/<conv_id>/*.json."""
    tdir = CLAUDE_TASKS_DIR / conv_id
    if not conv_id or not tdir.is_dir():
        return [], 0.0
    items: List[Tuple[int, str, Dict[str, Any]]] = []
    latest_mtime = 0.0
    try:
        entries = list(tdir.iterdir())
    except OSError:
        return [], 0.0
    for fp in entries:
        if not fp.is_file() or fp.suffix != ".json":
            continue
        try:
            st = fp.stat()
            if st.st_mtime > latest_mtime:
                latest_mtime = float(st.st_mtime)
            obj = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        raw_status = str(obj.get("status") or "pending").strip().lower()
        if raw_status == "deleted":
            continue
        title = str(obj.get("subject") or obj.get("title") or "").strip()
        if not title:
            continue
        mapped_status = "done" if raw_status in ("completed", "done") else raw_status
        tid = str(obj.get("id") or fp.stem).strip()
        try:
            num_id = int(tid)
        except ValueError:
            num_id = 10**9
        desc = str(obj.get("description") or "").strip()
        if len(desc) > 220:
            desc = desc[:219] + "…"
        rec: Dict[str, Any] = {
            "id": tid,
            "title": title,
            "status": mapped_status,
        }
        if desc:
            rec["description"] = desc
        blocked_by = [str(x) for x in (obj.get("blockedBy") or []) if str(x).strip()]
        if blocked_by:
            rec["blocked_by"] = blocked_by
        items.append((num_id, tid, rec))
    items.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in items], latest_mtime


def _pick_latest_steps(
    native_steps: List[Dict[str, Any]],
    native_ts: float,
    conv_id: str,
) -> Tuple[List[Dict[str, Any]], float]:
    """Prefer engine-agnostic `agy-hub tasks` store when present; fallback to engine-native steps."""
    hub_steps, hub_ts = _hub.load_hub_tasklist(conv_id)
    if hub_steps:
        return hub_steps, hub_ts
    return native_steps, native_ts


def _read_claude_custom_title(path: Optional[pathlib.Path]) -> str:
    if not path or not path.is_file():
        return ""
    try:
        st = path.stat()
        read_size = min(st.st_size, 32768)
        with open(path, "rb") as f:
            if st.st_size > read_size:
                f.seek(st.st_size - read_size)
            chunk = f.read(read_size).decode("utf-8", errors="replace")
        for ln in reversed(chunk.splitlines()):
            if '"custom-title"' not in ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "custom-title":
                return str(obj.get("customTitle") or "").strip()
    except OSError:
        pass
    return ""


def _sync_claude_native_rename(csess: Dict[str, Any], new_title: str) -> Tuple[bool, str]:
    """Sync rename to Claude Code natively: prefer live `/rename` + verify, fallback to JSONL append when offline."""
    conv_id = str(csess.get("conv_id") or "")
    tp = _find_claude_transcript(conv_id, csess.get("workspace", ""))
    if csess.get("has_tmux") and not csess.get("is_resident") and csess.get("claude_bg_id"):
        live_cc = _inspect_claude_live_state(csess)
        if (not live_cc["busy"]) and (not live_cc["pending_prompt"]):
            ok_send, _ = _send_to_claude(csess, f"/rename {new_title}")
            if ok_send:
                deadline = time.time() + 3.2
                while time.time() < deadline:
                    if _read_claude_custom_title(tp) == new_title:
                        return True, "claude_rename"
                    time.sleep(0.25)
                if _read_claude_custom_title(tp) == new_title:
                    return True, "claude_rename"
        return False, "claude_busy_or_timeout"
    if tp and tp.is_file():
        try:
            rec = json.dumps({"type": "custom-title", "customTitle": new_title, "sessionId": conv_id}, ensure_ascii=False)
            with open(tp, "a", encoding="utf-8") as f:
                f.write("\n" + rec + "\n")
            if _read_claude_custom_title(tp) == new_title:
                return True, "claude_jsonl"
        except OSError:
            pass
    return False, "claude_no_transcript"


def _find_codex_state_db() -> Optional[pathlib.Path]:
    codex_dir = pathlib.Path.home() / ".codex"
    if not codex_dir.is_dir():
        return None
    dbs = sorted(codex_dir.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    return dbs[0] if dbs else None


def _read_codex_db_name(db_path: Optional[pathlib.Path], conv_id: str) -> Optional[str]:
    if not db_path or not db_path.is_file() or not conv_id:
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = con.execute("SELECT name FROM threads WHERE id = ?", (conv_id,)).fetchone()
            return str(row[0] or "").strip() if row else None
        finally:
            con.close()
    except Exception:
        return None


def _sync_codex_native_rename(conv: _hub.Conversation, new_title: str, tmux_session: str) -> Tuple[bool, str]:
    """Sync rename to Codex natively: prefer live tmux `/rename` + verify in state DB, fallback to SQLite update."""
    db_path = _find_codex_state_db()
    if conv.tmux_window_id and not conv.resident_info:
        pending_prompt, activity = _inspect_pane_state(conv.tmux_window_id)
        if not pending_prompt and not activity.get("busy"):
            ok_send, _ = _send_to_conv(conv, f"/rename {new_title}", tmux_session)
            if ok_send and db_path:
                deadline = time.time() + 3.2
                while time.time() < deadline:
                    if _read_codex_db_name(db_path, conv.conv_id) == new_title:
                        return True, "codex_rename"
                    time.sleep(0.25)
                if _read_codex_db_name(db_path, conv.conv_id) == new_title:
                    return True, "codex_rename"
    if db_path and db_path.is_file():
        try:
            con = sqlite3.connect(str(db_path), timeout=3.0)
            try:
                cur = con.execute("UPDATE threads SET name = ? WHERE id = ?", (new_title, conv.conv_id))
                con.commit()
                if cur.rowcount > 0:
                    return True, "codex_sqlite"
            finally:
                con.close()
        except Exception:
            pass
    return False, "codex_sync_failed"


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


_CLAUDE_TOOL_LABELS: Dict[str, str] = {
    "Bash": "执行命令…",
    "Read": "读取文件…",
    "Edit": "编辑文件…",
    "Write": "写入文件…",
    "MultiEdit": "编辑文件…",
    "NotebookEdit": "编辑 Notebook…",
    "Grep": "搜索代码…",
    "Glob": "查找文件…",
    "LS": "查看目录…",
    "WebFetch": "抓取网页…",
    "WebSearch": "搜索网页…",
    "Agent": "运行子代理…",
    "Task": "运行子代理…",
    "TodoWrite": "更新任务清单…",
}

_CLAUDE_SPINNER_RE = re.compile(
    r"(?:esc\s+to\s+interrupt|[·✢✶✻✽✳∗*]\s*[A-Za-z][A-Za-z0-9_-]{2,24}(?:…|\.\.\.))",
    re.I,
)
_CLAUDE_DONE_RE = re.compile(
    r"(?:·\s*done\s+\d{1,2}:\d{2}\s*(?:AM|PM)?|Interrupted\s*·\s*What should Claude do instead|Waiting for \d+ background)",
    re.I,
)


def _parse_claude_tail_state(raw_out: str) -> Tuple[bool, bool, Optional[Dict[str, Any]]]:
    """Extract (fg_busy, fg_explicit_idle, pending_prompt) from `claude logs <bg_id>` tail."""
    chunk = raw_out[-12000:] if len(raw_out) > 12000 else raw_out
    clean = _ANSI_ESCAPE_RE.sub("", chunk)
    lines: List[str] = []
    for seg in clean.splitlines():
        # Keep the last carriage-return overwrite on each line
        if "\r" in seg:
            parts = [p for p in seg.split("\r") if p.strip()]
            seg = parts[-1] if parts else ""
        s = seg.strip()
        if s:
            lines.append(s)
    if not lines:
        return False, False, None

    tail = lines[-36:]
    tail_small = "\n".join(tail[-6:])
    has_confirm_footer = bool(re.search(r"enter\s+to\s+(?:confirm|select|submit)", tail_small, re.I))
    # If an idle prompt `❯` appears AFTER the confirm footer, the modal is already dismissed.
    confirm_idx = -1
    if has_confirm_footer:
        for i in range(len(tail) - 1, max(-1, len(tail) - 6), -1):
            if re.search(r"enter\s+to\s+(?:confirm|select|submit)", tail[i], re.I):
                confirm_idx = i
                break
        if confirm_idx >= 0:
            for j in range(confirm_idx + 1, len(tail)):
                if tail[j] in ("❯", ">", "›") or re.match(r"^\[(?:Opus|Sonnet|Fable|Haiku)\b", tail[j], re.I):
                    confirm_idx = -1
                    break

    pending_prompt: Optional[Dict[str, Any]] = None
    if confirm_idx > 0:
        opt_re = re.compile(r"^([❯›>●○▸*])?\s*(\d+)\.\s+(.+)$")
        cc_hint_re = re.compile(
            r"(?:enter\s+to\s+(?:select|confirm|submit)|esc\s+to\s+(?:cancel|close|go\s+back)|space\s+to\s+toggle|tab\s+to\b|↑/↓|use\s+arrow)",
            re.I,
        )
        options: List[Dict[str, Any]] = []
        first_opt_idx = -1
        expected = 1
        for i in range(max(0, confirm_idx - 30), confirm_idx):
            raw_ln = tail[i]
            m = opt_re.match(raw_ln)
            if m:
                num = int(m.group(2))
                lbl = m.group(3).strip()
                if lbl and num == expected and num <= 12:
                    if first_opt_idx < 0:
                        first_opt_idx = i
                    options.append({
                        "index": num,
                        "label": lbl,
                        "is_other": _is_other_option_label(lbl),
                    })
                    expected += 1
            elif options:
                cont = raw_ln.strip()
                if cont and not (set(cont) <= set("─━═-_=·•│ ")) and not cc_hint_re.search(cont):
                    prev_lbl = options[-1]["label"]
                    need_sp = bool(prev_lbl and cont and prev_lbl[-1].isascii() and cont[0].isascii() and prev_lbl[-1] not in "-/([")
                    options[-1]["label"] = prev_lbl + (" " if need_sp else "") + cont
                    if not options[-1]["is_other"] and _is_other_option_label(options[-1]["label"]):
                        options[-1]["is_other"] = True
        if len(options) >= 2:
            title_lines: List[str] = []
            for i in range(first_opt_idx - 1, max(-1, first_opt_idx - 5), -1):
                if set(tail[i]) <= set("─━═-_=·•│ ") or cc_hint_re.search(tail[i]):
                    break
                title_lines.append(tail[i])
            title = " ".join(reversed(title_lines)).strip() or "Claude Code 需要你的确认"
            pending_prompt = {
                "kind": "choice",
                "title": title[:240],
                "options": options,
                "raw_tail": "\n".join(tail[max(0, first_opt_idx - 4) : confirm_idx + 1]),
            }

    if pending_prompt:
        return False, False, pending_prompt

    # Compare the latest busy marker vs latest explicit done/idle marker in tail[-12:]
    scan = tail[-12:]
    last_busy_idx = -1
    last_idle_idx = -1
    for idx, ln in enumerate(scan):
        if _CLAUDE_SPINNER_RE.search(ln):
            last_busy_idx = idx
        elif (
            _CLAUDE_DONE_RE.search(ln)
            or ln in ("❯", "›", ">")
            or ln.startswith(("❯ ", "❯\u00a0", "› ", "> "))
        ):
            last_idle_idx = idx
    fg_busy = last_busy_idx > last_idle_idx
    fg_explicit_idle = (last_idle_idx >= 0) and (last_idle_idx > last_busy_idx)
    return fg_busy, fg_explicit_idle, None


def _parse_claude_prompt_from_tail(raw_out: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
    fg_busy, _, pending_prompt = _parse_claude_tail_state(raw_out)
    return fg_busy, pending_prompt


def _inspect_claude_fg_tail(bg_id: str, *, force: bool = False) -> Tuple[bool, bool, Optional[Dict[str, Any]]]:
    """Inspect Claude background session log tail for (fg_busy, fg_explicit_idle, pending_prompt)."""
    if not bg_id:
        return False, False, None
    now = time.time()
    if not force:
        with _CLAUDE_FG_BUSY_LOCK:
            cached = _CLAUDE_FG_BUSY_CACHE.get(bg_id)
            if cached and (now - cached[0]) < 2.5:
                return cached[1], cached[2], cached[3]
    claude_bin = shutil.which("claude")
    busy = False
    explicit_idle = False
    prompt: Optional[Dict[str, Any]] = None
    if claude_bin:
        try:
            out = subprocess.check_output(
                [claude_bin, "logs", bg_id],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.5,
            )
            busy, explicit_idle, prompt = _parse_claude_tail_state(out)
        except Exception:
            busy, explicit_idle, prompt = False, False, None
    with _CLAUDE_FG_BUSY_LOCK:
        if len(_CLAUDE_FG_BUSY_CACHE) > 64:
            _CLAUDE_FG_BUSY_CACHE.clear()
        _CLAUDE_FG_BUSY_CACHE[bg_id] = (time.time(), busy, explicit_idle, prompt)
    return busy, explicit_idle, prompt


def _inspect_claude_fg_state(bg_id: str, *, force: bool = False) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Inspect Claude background session log tail for (fg_busy, pending_prompt)."""
    busy, _, prompt = _inspect_claude_fg_tail(bg_id, force=force)
    return busy, prompt


def _inspect_claude_fg_busy(bg_id: str) -> bool:
    return _inspect_claude_fg_tail(bg_id)[0]


def _inspect_claude_live_state(
    csess: Dict[str, Any],
    *,
    raw_busy_override: Optional[bool] = None,
    force_fg: bool = False,
) -> Dict[str, Any]:
    """Single source of truth for Claude Code live running/waiting_bg/prompt/idle state.

    Delegates to `cc_state.inspect()` which combines `~/.claude/sessions/<pid>.json`,
    `~/.claude/jobs/<short_id>/state.json`, and structured JSONL turn boundaries,
    invoking `claude logs` TUI fallback ONLY when signals are genuinely ambiguous.
    """
    is_resident = bool(csess.get("is_resident"))
    is_alive = bool(csess.get("has_tmux")) and not is_resident
    if not is_alive:
        return {
            "busy": False,
            "label": "",
            "pending_prompt": None,
            "ui_state": "idle",
            "ui_summary": "",
        }

    conv_id = str(csess.get("conv_id") or "")
    bg_id = str(csess.get("claude_bg_id") or conv_id[:8])
    cwd = str(csess.get("workspace") or "")
    now = time.time()

    with _CLAUDE_RECENT_SEND_LOCK:
        recent_send_ts = _CLAUDE_RECENT_SEND.get(conv_id, 0.0)
        if recent_send_ts and (now - recent_send_ts) > 12.0:
            _CLAUDE_RECENT_SEND.pop(conv_id, None)
            recent_send_ts = 0.0

    tpath = _find_claude_transcript(conv_id, cwd)

    def _probe_tui() -> _cc_state.TuiInfo:
        fg_b, fg_idle, cc_prompt = _inspect_claude_fg_tail(bg_id, force=force_fg)
        return _cc_state.TuiInfo(
            fg_busy=fg_b,
            fg_explicit_idle=fg_idle,
            pending_prompt=cc_prompt,
        )

    verdict = _cc_state.inspect(
        conv_id=conv_id,
        short_id=bg_id,
        transcript_path=tpath,
        is_alive_hint=is_alive,
        proc_status_hint=str(csess.get("claude_status") or ""),
        recent_send_ts=recent_send_ts,
        tui_probe=_probe_tui,
        force_proc=force_fg,
        always_probe_tui=False,
    )

    if recent_send_ts and not verdict.busy:
        with _CLAUDE_RECENT_SEND_LOCK:
            _CLAUDE_RECENT_SEND.pop(conv_id, None)

    return {
        "busy": verdict.busy,
        "label": verdict.label,
        "pending_prompt": verdict.pending_prompt,
        "ui_state": verdict.ui_state,
        "ui_summary": verdict.ui_summary,
        "bg_tasks": verdict.bg_tasks,
        "has_draft": verdict.has_draft,
    }


def _load_claude_sessions(force: bool = False) -> List[Dict[str, Any]]:
    global _CLAUDE_SESS_CACHE
    with _CLAUDE_SESS_CACHE_LOCK:
        now = time.time()
        if not force and (now - _CLAUDE_SESS_CACHE[0]) < 3.0:
            return list(_CLAUDE_SESS_CACHE[1])

        claude_bin = shutil.which("claude")
        if not claude_bin:
            return []
        try:
            out = subprocess.check_output(
                [claude_bin, "agents", "--json", "--all"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=4.0,
            )
            raw_items = json.loads(out)
            if not isinstance(raw_items, list):
                raw_items = []
        except Exception:
            return list(_CLAUDE_SESS_CACHE[1])

        ext_meta = _hub._load_ext_meta()
        sessions: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            conv_id = str(it.get("sessionId") or it.get("id") or "").strip()
            if not conv_id or conv_id in seen_ids:
                continue
            seen_ids.add(conv_id)
            bg_id = str(it.get("id") or conv_id[:8]).strip()
            cwd = str(it.get("cwd") or "")
            kind = str(it.get("kind") or "background")
            is_resident = (kind == "interactive")
            state_str = str(it.get("state") or "")
            status_str = str(it.get("status") or "")
            is_alive = (not is_resident) and (bool(it.get("pid")) or state_str in ("working", "blocked"))
            live_state = _inspect_claude_live_state(
                {
                    "conv_id": conv_id,
                    "claude_bg_id": bg_id,
                    "workspace": cwd,
                    "has_tmux": is_alive,
                    "is_resident": is_resident,
                    "claude_status": status_str,
                    "claude_state": state_str,
                },
            ) if is_alive else {
                "busy": False,
                "label": "",
                "pending_prompt": None,
                "ui_state": "idle",
                "ui_summary": "",
            }
            is_busy = bool(live_state["busy"])
            bg_only_busy = (live_state.get("ui_state") == "waiting_bg")
            raw_busy = is_busy

            uid = f"claude:{conv_id}"
            ov = ext_meta.get(uid) if isinstance(ext_meta.get(uid), dict) else {}
            title = str(ov.get("title") or it.get("name") or f"Claude ({bg_id})")
            pinned = bool(ov.get("pinned", False))
            archived = bool(ov.get("archived", False))

            tpath = _find_claude_transcript(conv_id, cwd)
            snip, live_mtime, ctx_pct, content_ts = _tail_claude_snippet_and_mtime(tpath)
            started_s = float(it.get("startedAt") or 0) / 1000.0
            updated_at = max(started_s, live_mtime)
            content_updated_at = content_ts if content_ts > 0.0 else updated_at

            fallback_label = {
                "blocked": "waiting input...",
                "idle": "waiting input...",
                "working": "working...",
                "stopped": "stopped",
                "done": "done",
            }.get(state_str or status_str, state_str or status_str or "waiting input...")
            relay_sock = pathlib.Path.home() / ".cctb" / "relay" / "inject.sock"
            inj_sock = str(relay_sock) if (is_resident and cwd.endswith("relay-hub") and relay_sock.exists()) else ""
            sessions.append({
                "conv_id": conv_id,
                "short_id": bg_id[:8],
                "claude_bg_id": bg_id,
                "engine": "claude",
                "title": title,
                "summary": snip or (fallback_label if not is_resident else (status_str or "interactive")),
                "status": "working" if is_alive else (state_str or status_str or "done"),
                "claude_busy": is_busy,
                "claude_raw_busy": raw_busy,
                "claude_bg_only": bg_only_busy,
                "claude_status": status_str,
                "claude_state": state_str,
                "pinned": pinned,
                "archived": archived,
                "workspace": cwd,
                "updated_at": updated_at,
                "content_updated_at": content_updated_at,
                "model_label": "",
                "step_count": 1,
                "tmux_window_id": "",
                "tmux_window_index": None,
                "has_tmux": is_alive,
                "is_resident": is_resident,
                "resident_state": status_str or "interactive" if is_resident else "",
                "inject_socket": inj_sock,
                "context_pct": ctx_pct,
                "spawned_by": _hub.get_spawned_by(conv_id),
                "ui_state": str(live_state.get("ui_state") or "idle"),
                "ui_summary": str(live_state.get("ui_summary") or ""),
            })

        _CLAUDE_SESS_CACHE = (time.time(), sessions)
        return list(sessions)


def _find_claude_session(conv_id: str, force: bool = False) -> Optional[Dict[str, Any]]:
    for s in _load_claude_sessions(force=force):
        if s["conv_id"] == conv_id or s["claude_bg_id"] == conv_id or (len(conv_id) >= 6 and s["conv_id"].startswith(conv_id)):
            return s
    return None


def _claude_attach_send_bytes(
    bg_id: str,
    payload: bytes,
    wait_before: float = 0.45,
    wait_after: float = 0.45,
    trailing_enter: bool = False,
    payload_steps: Optional[List[Tuple[bytes, float]]] = None,
) -> Tuple[bool, str]:
    """Briefly attach to a running `claude agents` background session PTY via unified cc_state sender."""
    return _cc_state.attach_send_bytes(
        bg_id,
        payload,
        trailing_enter=trailing_enter,
        payload_steps=payload_steps,
        quiet_s=0.35 if trailing_enter else 0.25,
        min_wait_s=wait_before,
        max_wait_s=5.0 if trailing_enter else 2.8,
        wait_after=wait_after,
        log_dir=_hub.HUB_DATA_DIR,
    )


def _send_to_claude(
    csess: Dict[str, Any],
    message: str,
    *,
    verify_delivery: bool = False,
) -> Tuple[bool, Dict[str, Any]]:
    text = message.strip()
    if not text:
        return False, {"ok": False, "error": "empty_message", "detail": "Message cannot be empty"}
    if csess.get("is_resident"):
        sock_path = str(csess.get("inject_socket") or "").strip()
        if sock_path and os.path.exists(sock_path):
            try:
                code, resp = _hub._call_unix_socket_json(
                    sock_path,
                    "POST",
                    "/inject",
                    {"text": text, "source": "agy-hub-web", "fromTitle": "AGY Hub Web"},
                )
                if 200 <= code < 300 and resp.get("ok"):
                    return True, {"ok": True, "mode": "headless", "queued": True}
                return False, {"ok": False, "error": "inject_failed", "detail": resp.get("error") or f"HTTP {code}"}
            except Exception as e:
                return False, {"ok": False, "error": "inject_error", "detail": str(e)}
        return False, {"ok": False, "error": "claude_resident_readonly", "detail": "该 Claude 会话为常驻飞书信使，请通过飞书或终端交互"}

    claude_bin = shutil.which("claude")
    if not claude_bin:
        return False, {"ok": False, "error": "claude_not_found", "detail": "claude CLI not installed"}

    cwd = csess.get("workspace") if csess.get("workspace") and os.path.isdir(csess["workspace"]) else os.getcwd()
    # If stopped / done (not alive), resume cleanly in background via `claude --bg --resume`
    if not csess.get("has_tmux"):
        cmd = [claude_bin, "--bg", "--dangerously-skip-permissions", "--resume", csess["conv_id"], text]
        try:
            r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=15.0)
            _invalidate_claude_cache()
            if r.returncode == 0:
                old_cid = csess["conv_id"]
                eff_cid, _ = _hub.sync_claude_resume_fork(
                    old_cid,
                    r.stdout or "",
                    fallback_title=str(csess.get("title") or ""),
                )
                _invalidate_claude_cache()
                res: Dict[str, Any] = {"ok": True, "mode": "claude-bg-resume"}
                if eff_cid and eff_cid != old_cid:
                    res["new_conv_id"] = eff_cid
                    res["forked_from"] = old_cid
                return True, res
            return False, {"ok": False, "error": "claude_resume_failed", "detail": (r.stderr or r.stdout or "").strip()[:240]}
        except Exception as e:
            return False, {"ok": False, "error": "claude_resume_error", "detail": str(e)}

    # Alive background session -> briefly attach PTY and send bracketed paste (or literal for slash/bang) + Enter
    bg_id = csess["claude_bg_id"]
    if "\n" not in text and (text.startswith("/") or text.startswith("!")):
        payload = text.encode("utf-8")
    else:
        payload = b"\x1b[200~" + text.encode("utf-8") + b"\x1b[201~"
    sent_at = time.time()
    ok, err = _claude_attach_send_bytes(bg_id, payload, trailing_enter=True)
    if not ok:
        _invalidate_claude_cache()
        return False, {"ok": False, "error": "claude_send_failed", "detail": err}

    confirmed = True
    if verify_delivery and not text.startswith("/") and not text.startswith("!"):
        tpath = _find_claude_transcript(csess["conv_id"], cwd)
        confirmed = _cc_state.verify_jsonl_delivery(tpath, text, sent_at, timeout_s=4.5)

    if confirmed and not text.startswith("/"):
        with _CLAUDE_RECENT_SEND_LOCK:
            _CLAUDE_RECENT_SEND[csess["conv_id"]] = time.time()
    _invalidate_claude_cache()
    if verify_delivery and not confirmed:
        return False, {
            "ok": False,
            "error": "unconfirmed_delivery",
            "detail": "消息已写入终端但 4.5s 内未在转录中确认送达，请核对或点击重试",
        }
    return True, {"ok": True, "mode": "claude-attach-pty", "confirmed": confirmed}


# ---------------------------------------------------------------------------
# Session & tmux helpers
# ---------------------------------------------------------------------------

def _to_epoch(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, datetime.datetime):
        return val.timestamp()
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


_SESSION_ATTENTION_LOCK = threading.Lock()
_SESSION_ATTENTION: Dict[str, Dict[str, Any]] = {}


def _get_session_attention(conv_id: str) -> Optional[Dict[str, Any]]:
    with _SESSION_ATTENTION_LOCK:
        rec = _SESSION_ATTENTION.get(conv_id)
        return dict(rec) if rec else None


def _update_session_attention(
    conv_id: str,
    pending_prompt: Optional[Dict[str, Any]],
    activity: Dict[str, Any],
) -> bool:
    """Update cached attention state for a conversation. Returns True if changed."""
    nxt: Optional[Dict[str, Any]] = None
    if pending_prompt:
        nxt = {
            "kind": "prompt",
            "summary": str(pending_prompt.get("title") or "等待人工确认")[:100],
            "ts": time.time(),
        }
    elif isinstance(activity, dict) and isinstance(activity.get("error"), dict):
        err = activity["error"]
        nxt = {
            "kind": str(err.get("kind") or "error"),
            "summary": str(err.get("message") or "需要处理")[:100],
            "ts": time.time(),
        }
    with _SESSION_ATTENTION_LOCK:
        prev = _SESSION_ATTENTION.get(conv_id)
        prev_sig = (prev.get("kind"), prev.get("summary")) if prev else None
        nxt_sig = (nxt.get("kind"), nxt.get("summary")) if nxt else None
        if prev_sig == nxt_sig:
            return False
        if nxt is None:
            _SESSION_ATTENTION.pop(conv_id, None)
        else:
            _SESSION_ATTENTION[conv_id] = nxt
        return True


_TURN_STATE_CACHE: Dict[str, Tuple[int, int, str, bool, int, Dict[str, Any]]] = {}
_TURN_STATE_CACHE_LOCK = threading.Lock()
_MANUAL_INTERRUPTS: Dict[str, float] = {}
_MANUAL_INTERRUPT_GRACE_SEC = 180.0


def _record_manual_interrupt(conv_id: str) -> None:
    """Record a recent user-initiated Esc/Ctrl+C stop so stall fallback won't false-fire."""
    if not conv_id:
        return
    now_ts = time.time()
    with _TURN_STATE_CACHE_LOCK:
        _MANUAL_INTERRUPTS[conv_id] = now_ts
        if len(_MANUAL_INTERRUPTS) > 256:
            cutoff = now_ts - _MANUAL_INTERRUPT_GRACE_SEC
            for k in [k for k, v in _MANUAL_INTERRUPTS.items() if v < cutoff]:
                _MANUAL_INTERRUPTS.pop(k, None)
        for ck in [ck for ck in _TURN_STATE_CACHE if f":{conv_id}:" in ck]:
            _TURN_STATE_CACHE.pop(ck, None)


def _has_recent_manual_interrupt(conv_id: str, last_event_ts: float) -> bool:
    if not conv_id:
        return False
    with _TURN_STATE_CACHE_LOCK:
        int_ts = _MANUAL_INTERRUPTS.get(conv_id, 0.0)
    if not int_ts:
        return False
    now_ts = time.time()
    if (now_ts - int_ts) > _MANUAL_INTERRUPT_GRACE_SEC:
        with _TURN_STATE_CACHE_LOCK:
            _MANUAL_INTERRUPTS.pop(conv_id, None)
        return False
    return last_event_ts <= 0.0 or int_ts >= (last_event_ts - 2.0)


def _read_tail_jsonl(path: Optional[pathlib.Path], max_bytes: int = 65536) -> List[Dict[str, Any]]:
    if not path or not path.is_file():
        return []
    try:
        st = path.stat()
        read_size = min(st.st_size, max_bytes)
        with open(path, "rb") as f:
            if st.st_size > read_size:
                f.seek(st.st_size - read_size)
            chunk = f.read(read_size).decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = chunk.splitlines()
    if st.st_size > max_bytes and lines:
        lines = lines[1:]
    objs: List[Dict[str, Any]] = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            o = json.loads(ln)
            if isinstance(o, dict):
                objs.append(o)
        except json.JSONDecodeError:
            continue
    return objs


def _inspect_structured_turn_state(conv: _hub.Conversation) -> Dict[str, Any]:
    """Read authoritative structured turn lifecycle state from engine metadata & transcript JSONL.

    Returns:
      {
        "phase": "running" | "waiting_bg" | "awaiting_reply" | "idle" | "unknown",
        "last_event_ts": float,
        "turn_done_sig": str,      # non-empty when turn finished with visible reply text
        "last_reply_text": str,
      }
    """
    now_ts = time.time()
    eng = conv.engine or "agy"
    status_str = str(conv.status or "")
    # Fresh blank sessions (`pending-@XX`, status="STARTING") have no transcript yet.
    # Never report phase="running" just because status=="STARTING", otherwise _inspect_pane_state
    # fabricates `busy: True, label: "Working..."` even after the CLI prompt is already idle/ready.
    if conv.conv_id.startswith("pending-") and status_str == "STARTING":
        phase = "unknown"
        if conv.tmux_window_id:
            try:
                ready, _ = _hub._check_pane_ready_for_input(conv.tmux_window_id)
                if ready:
                    phase = "idle"
            except Exception:
                pass
        return {
            "phase": phase,
            "last_event_ts": 0.0,
            "turn_done_sig": "",
            "last_reply_text": "",
        }
    is_running_meta = bool(getattr(conv, "is_running", False))
    step_cap = int(getattr(conv, "step_count", 0) or 0) if eng not in ("codex", "claude") else 0

    if eng == "codex":
        path = _find_codex_rollout_file(conv.conv_id)
    elif eng == "claude":
        path = _find_claude_transcript(conv.conv_id, conv.workspace or "")
    else:
        logs_dir = _hub.APP_DATA_DIR / "brain" / conv.conv_id / ".system_generated" / "logs"
        comp_p = logs_dir / "transcript.jsonl"
        full_p = logs_dir / "transcript_full.jsonl"
        path = comp_p if comp_p.is_file() else (full_p if full_p.is_file() else None)

    mtime_ns = 0
    size = 0
    cache_key = f"{eng}:{conv.conv_id}:{path or ''}"
    if path and path.is_file():
        try:
            st = path.stat()
            mtime_ns = st.st_mtime_ns
            size = st.st_size
        except OSError:
            pass

    # For time-dependent grace transitions (e.g. tool_result waiting >6s), bypass cache if phase was running/awaiting
    with _TURN_STATE_CACHE_LOCK:
        cached = _TURN_STATE_CACHE.get(cache_key)
        if (
            cached
            and cached[0] == mtime_ns
            and cached[1] == size
            and cached[2] == status_str
            and cached[3] == is_running_meta
            and cached[4] == step_cap
            and cached[5].get("phase") in ("idle", "waiting_bg")
        ):
            return dict(cached[5])

    objs = _read_tail_jsonl(path, max_bytes=65536)
    res: Dict[str, Any] = {
        "phase": "unknown",
        "last_event_ts": 0.0,
        "turn_done_sig": "",
        "last_reply_text": "",
    }

    if eng == "codex":
        # Escalate tail window when long tool outputs push task_started out of the initial 64KB tail
        def _has_codex_lifecycle(items: List[Dict[str, Any]]) -> bool:
            for item in items:
                if item.get("type") == "event_msg":
                    pl_i = item.get("payload")
                    if isinstance(pl_i, dict) and pl_i.get("type") in ("task_started", "task_complete", "turn_aborted"):
                        return True
            return False

        if path and size > 65536 and not _has_codex_lifecycle(objs):
            for win_bytes in (524288, 2097152, size + 4096):
                objs = _read_tail_jsonl(path, max_bytes=win_bytes)
                if _has_codex_lifecycle(objs) or win_bytes >= size:
                    break

        in_task = False
        turn_aborted = False
        last_complete_ts = 0.0
        last_user_ts = 0.0
        last_event_ts = 0.0
        last_role = ""
        last_assistant_text = ""
        for o in objs:
            ts = _parse_iso_ts(o.get("timestamp")) or 0.0
            if ts > last_event_ts:
                last_event_ts = ts
            rtype = o.get("type")
            pl = o.get("payload") if isinstance(o.get("payload"), dict) else {}
            if rtype == "event_msg":
                et = pl.get("type")
                if et == "task_started":
                    in_task = True
                    turn_aborted = False
                elif et == "task_complete":
                    in_task = False
                    turn_aborted = False
                    last_complete_ts = ts or last_event_ts
                elif et == "turn_aborted":
                    in_task = False
                    turn_aborted = True
            elif rtype == "response_item" and pl.get("type") == "message":
                role = pl.get("role")
                items = pl.get("content")
                parts = (
                    [it.get("text", "") for it in items if isinstance(it, dict)]
                    if isinstance(items, list)
                    else ([items] if isinstance(items, str) else [])
                )
                txt = "\n".join(p.strip() for p in parts if isinstance(p, str) and p.strip()).strip()
                if role == "user":
                    if txt and not txt.startswith(("# AGENTS.md", "<environment_context>", "<permissions instructions>", "<collaboration_mode>", "<turn_aborted>")):
                        last_role = "user"
                        last_user_ts = ts or last_event_ts
                        last_assistant_text = ""
                elif role == "assistant":
                    last_role = "assistant"
                    if txt:
                        last_assistant_text = txt
        if in_task:
            phase = "running"
        elif turn_aborted:
            phase = "idle"
        elif last_role == "user" and last_user_ts > last_complete_ts:
            phase = "awaiting_reply"
        elif objs:
            phase = "idle"
        else:
            phase = "unknown"
        res["phase"] = phase
        res["last_event_ts"] = last_event_ts
        if phase == "idle" and not turn_aborted and last_assistant_text:
            sig_hash = hashlib.sha1(last_assistant_text.encode("utf-8", errors="ignore")).hexdigest()[:10]
            res["turn_done_sig"] = f"cdx:{int(last_complete_ts or last_event_ts)}:{sig_hash}"
            res["last_reply_text"] = last_assistant_text

    elif eng == "claude":
        last_role = ""
        last_stop = ""
        last_is_tool_result = False
        last_assistant_text = ""
        last_tool_name = ""
        last_ts = 0.0
        last_ts_str = ""
        for o in _filter_claude_active_branch(objs):
            otype = o.get("type")
            if otype == "system" and o.get("subtype") == "compact_boundary":
                ts_s = str(o.get("timestamp") or "")
                ts = _parse_iso_ts(ts_s) or 0.0
                if ts > last_ts:
                    last_ts = ts
                    last_ts_str = ts_s
                last_role = "compact"
                last_stop = ""
                last_is_tool_result = False
                last_assistant_text = ""
                last_tool_name = ""
                continue
            if otype == "attachment":
                if _extract_claude_user_text(_claude_queued_prompt_as_user(o)):
                    ts_s = str(o.get("timestamp") or "")
                    ts = _parse_iso_ts(ts_s) or 0.0
                    if ts > last_ts:
                        last_ts = ts
                        last_ts_str = ts_s
                    last_role = "user"
                    last_stop = ""
                    last_is_tool_result = False
                    last_assistant_text = ""
                    last_tool_name = ""
                continue
            if otype not in ("user", "assistant"):
                continue
            msg = o.get("message") if isinstance(o.get("message"), dict) else {}
            role = str(msg.get("role") or otype)
            ts_s = str(o.get("timestamp") or "")
            ts = _parse_iso_ts(ts_s) or 0.0
            if ts > last_ts:
                last_ts = ts
                last_ts_str = ts_s
            content = msg.get("content")
            if role == "assistant":
                last_role = "assistant"
                last_stop = str(msg.get("stop_reason") or "")
                last_is_tool_result = False
                texts: List[str] = []
                tool_name_here = ""
                if isinstance(content, str) and content.strip():
                    texts.append(content.strip())
                elif isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict):
                            btype = blk.get("type")
                            if btype == "text":
                                t = str(blk.get("text") or "").strip()
                                if t:
                                    texts.append(t)
                            elif btype == "tool_use":
                                tn = str(blk.get("name") or "").strip()
                                if tn:
                                    tool_name_here = tn
                if texts:
                    last_assistant_text = "\n".join(texts)
                last_tool_name = tool_name_here if last_stop == "tool_use" else ""
            elif role == "user":
                last_stop = ""
                last_tool_name = ""
                if isinstance(content, list) and content and all(
                    isinstance(blk, dict) and blk.get("type") == "tool_result" for blk in content
                ):
                    last_role = "user"
                    last_is_tool_result = True
                else:
                    # User interruption markers (`[Request interrupted by user...]`) end the turn, not start a new one
                    u_txt = ""
                    if isinstance(content, str):
                        u_txt = content.strip()
                    elif isinstance(content, list):
                        u_txt = " ".join(
                            str(blk.get("text") or "").strip()
                            for blk in content
                            if isinstance(blk, dict) and blk.get("type") == "text"
                        ).strip()
                    if u_txt.startswith("[Request interrupted by user"):
                        last_role = "interrupted"
                    elif u_txt.startswith(("<command-name>", "<local-command-stdout>", "<local-command-caveat>")):
                        last_role = "compact"
                    else:
                        last_role = "user"
                    last_is_tool_result = False
                    last_assistant_text = ""

        if status_str in ("CASCADE_RUN_STATUS_RUNNING", "working", "STARTING"):
            phase = "running"
        elif last_role == "assistant" and last_stop == "tool_use":
            phase = "running"
        elif last_role == "user" and last_is_tool_result:
            phase = "running" if (last_ts and (now_ts - last_ts) < 8.0) else "awaiting_reply"
        elif last_role == "user":
            phase = "awaiting_reply"
        elif last_role in ("assistant", "compact", "interrupted"):
            phase = "idle"
        else:
            phase = "unknown"
        res["phase"] = phase
        res["last_event_ts"] = last_ts
        if phase == "running" and last_tool_name:
            res["active_tool"] = last_tool_name
        if phase == "idle" and last_assistant_text:
            sig_hash = hashlib.sha1(last_assistant_text.encode("utf-8", errors="ignore")).hexdigest()[:10]
            res["turn_done_sig"] = f"cc:{last_ts_str}:{sig_hash}"
            res["last_reply_text"] = last_assistant_text

    else:
        # AGY: authoritative SQLite status + not_fully_idle + transcript.jsonl step lifecycle
        # Respect conv.step_count so steps discarded by `/rewind` are never treated as live tail.
        agy_objs = objs
        if step_cap > 0:
            def _under_cap(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                out: List[Dict[str, Any]] = []
                for item in items:
                    si = item.get("step_index")
                    if isinstance(si, int) and si >= step_cap:
                        continue
                    out.append(item)
                return out

            agy_objs = _under_cap(objs)
            if not agy_objs and path and size > 65536:
                for bigger in (512 * 1024, 2 * 1024 * 1024):
                    agy_objs = _under_cap(_read_tail_jsonl(path, max_bytes=bigger))
                    if agy_objs or bigger >= size:
                        break

        active_bg_tasks: Dict[str, bool] = {}  # task_id -> is_recurring_cron
        last_step_type = ""
        last_step_status = ""
        last_step_has_tools = False
        last_event_ts = 0.0
        last_planner_text = ""
        last_planner_idx = -1
        for o in agy_objs[-60:]:
            stype = str(o.get("type") or "").upper()
            sstatus = str(o.get("status") or "").upper()
            ts = _parse_iso_ts(o.get("created_at")) or 0.0
            if ts > last_event_ts:
                last_event_ts = ts
            content_s = str(o.get("content") or "")
            content_low = content_s.lower()
            if sstatus == "RUNNING":
                m_tid = re.search(r"task id:\s*(\S+)", content_s, re.I)
                tid_key = m_tid.group(1) if m_tid else f"step-{o.get('step_index')}"
                is_cron = bool(re.search(r"Task Description:\s*Cron\b", content_s, re.I))
                active_bg_tasks[tid_key] = is_cron
            elif stype == "SYSTEM_MESSAGE":
                # Explicit terminal notifications (finished / canceled / failed / stopped)
                for m_done in re.finditer(
                    r'Task id\s+"([^"]+)"\s+(?:finished|was\s+cancel+ed|failed|stopped|completed)',
                    content_s,
                    re.I,
                ):
                    active_bg_tasks.pop(m_done.group(1), None)
                # One-shot timers & bg tasks notify via sender=<task_id> without "finished"
                # (skip periodic progress pings that say "still running", and keep recurring crons alive)
                if "still running" not in content_low:
                    for m_snd in re.finditer(r"sender=([^\s\]]+)", content_s, re.I):
                        tid_s = m_snd.group(1)
                        if tid_s in active_bg_tasks and not active_bg_tasks[tid_s]:
                            active_bg_tasks.pop(tid_s, None)
            elif stype == "GENERIC" and ("cancelled" in content_low or "canceled" in content_low):
                for m_kill in re.finditer(r'Task\s+"([^"]+)"\s+cancel+ed', content_s, re.I):
                    active_bg_tasks.pop(m_kill.group(1), None)
            last_step_type = stype
            last_step_status = sstatus
            last_step_has_tools = bool(o.get("tool_calls"))
            if stype == "CHECKPOINT":
                last_planner_text = ""
                last_planner_idx = -1
            elif stype == "PLANNER_RESPONSE":
                txt = content_s.strip()
                if txt:
                    last_planner_text = txt
                    last_planner_idx = int(o.get("step_index") or 0)
            elif stype == "USER_INPUT":
                last_planner_text = ""
                last_planner_idx = -1

        has_running_step = bool(active_bg_tasks)

        age = max(0.0, now_ts - last_event_ts) if last_event_ts else 0.0
        if status_str in ("CASCADE_RUN_STATUS_RUNNING", "working", "STARTING"):
            phase = "running"
        elif last_step_status in ("CANCELED", "CANCELLED"):
            phase = "idle"
        elif is_running_meta or has_running_step:
            phase = "waiting_bg"
        elif last_step_type == "CHECKPOINT":
            phase = "running" if last_step_status == "RUNNING" else "idle"
        elif last_step_type == "USER_INPUT":
            phase = "awaiting_reply"
        elif last_step_type == "PLANNER_RESPONSE":
            if last_planner_text:
                phase = "idle"
            elif last_step_has_tools:
                phase = "running" if age < 6.0 else "awaiting_reply"
            else:
                phase = "awaiting_reply"
        elif last_step_type in ("GENERIC", "SYSTEM_MESSAGE"):
            if last_step_status == "RUNNING" or age < 6.0:
                phase = "running"
            elif last_step_status == "DONE":
                phase = "idle"
            else:
                phase = "awaiting_reply"
        elif objs:
            phase = "idle"
        else:
            phase = "unknown"

        res["phase"] = phase
        res["last_event_ts"] = last_event_ts
        if phase in ("idle", "waiting_bg") and last_planner_text and last_planner_idx >= 0:
            sig_hash = hashlib.sha1(last_planner_text.encode("utf-8", errors="ignore")).hexdigest()[:10]
            res["turn_done_sig"] = f"agy:{last_planner_idx}:{sig_hash}"
            res["last_reply_text"] = last_planner_text

    if res.get("phase") == "awaiting_reply" and _has_recent_manual_interrupt(conv.conv_id, float(res.get("last_event_ts") or 0.0)):
        res["phase"] = "idle"

    with _TURN_STATE_CACHE_LOCK:
        if len(_TURN_STATE_CACHE) > 256:
            _TURN_STATE_CACHE.clear()
        _TURN_STATE_CACHE[cache_key] = (mtime_ns, size, status_str, is_running_meta, step_cap, dict(res))
    return res


def _attention_watchdog_loop(tmux_session: str) -> None:
    """Zero-token background watchdog driven by structured turn state + minimal tmux inspection."""
    time.sleep(2.5)
    initialized = False
    last_turn_sig: Dict[str, str] = {}
    last_phase: Dict[str, str] = {}
    while True:
        try:
            convs = _hub.load_conversations(tmux_session)
            live_ids: set = set()
            tracked_ids: set = set()
            changed = False
            now_ts = time.time()
            for c in convs:
                if c.conv_id.startswith("pending-"):
                    continue
                is_resident = bool(c.resident_info)
                has_tmux = bool(c.tmux_window_id)
                is_recent_bg_cc = (
                    not has_tmux
                    and c.engine == "claude"
                    and (
                        c.status in ("CASCADE_RUN_STATUS_RUNNING", "working", "STARTING")
                        or (now_ts - _to_epoch(c.last_modified)) <= 600.0
                    )
                )
                if not is_resident and not has_tmux and not is_recent_bg_cc:
                    continue
                tracked_ids.add(c.conv_id)
                if has_tmux and not is_resident:
                    live_ids.add(c.conv_id)

                turn_state = _inspect_structured_turn_state(c)
                cur_phase = str(turn_state.get("phase") or "unknown")
                if last_phase.get(c.conv_id) != cur_phase:
                    last_phase[c.conv_id] = cur_phase
                    changed = True
                if is_resident:
                    continue
                act: Dict[str, Any] = {"busy": turn_state["phase"] == "running", "label": ""}
                cur_att: Optional[Dict[str, Any]] = None
                if has_tmux:
                    pp, act = _inspect_pane_state(
                        c.tmux_window_id,
                        turn_state=turn_state,
                        conv_id=c.conv_id,
                        engine=c.engine,
                    )
                    att_changed = _update_session_attention(c.conv_id, pp, act)
                    cur_att = _get_session_attention(c.conv_id)
                    if att_changed:
                        changed = True
                        if initialized and cur_att:
                            att_kind = str(cur_att.get("kind") or "error")
                            att_sum = str(cur_att.get("summary") or "需要处理")
                            prefix = "⚠️ 需要输入" if att_kind == "prompt" else "🔴 异常阻塞"
                            _dispatch_push_event(
                                kind="attention",
                                title=f"{prefix} · {_truncate_ellipsis(c.title or c.conv_id[:8], 24)}",
                                body=att_sum,
                                conv_id=c.conv_id,
                            )

                done_sig = str(turn_state.get("turn_done_sig") or "")
                reply_txt = str(turn_state.get("last_reply_text") or "")
                last_ev_ts = float(turn_state.get("last_event_ts") or 0.0)
                last_ev_age = max(0.0, now_ts - last_ev_ts) if last_ev_ts else 0.0
                if done_sig and not act.get("busy") and not cur_att:
                    prev_sig = last_turn_sig.get(c.conv_id)
                    last_turn_sig[c.conv_id] = done_sig
                    if initialized and done_sig != prev_sig:
                        if prev_sig is not None or (0.0 < last_ev_age <= 120.0):
                            _dispatch_push_event(
                                kind="turn_complete",
                                title=_truncate_ellipsis(c.title or c.conv_id[:8], 28),
                                body=_format_turn_preview(reply_txt, 120),
                                conv_id=c.conv_id,
                                tag=f"agy-done-{c.conv_id[:8]}",
                            )

            initialized = True
            with _SESSION_ATTENTION_LOCK:
                stale = [cid for cid in list(_SESSION_ATTENTION.keys()) if cid not in live_ids]
                for cid in stale:
                    _SESSION_ATTENTION.pop(cid, None)
                    changed = True
            for cid in list(last_turn_sig.keys()):
                if cid not in tracked_ids:
                    last_turn_sig.pop(cid, None)
            for cid in list(last_phase.keys()):
                if cid not in tracked_ids:
                    last_phase.pop(cid, None)
            if changed:
                _invalidate_sessions_cache()
        except Exception:
            pass
        time.sleep(6.0)


def _resolve_ui_state(c: _hub.Conversation, attention: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """Single source of truth for session UI indicator: prompt | running | error | waiting_bg | idle."""
    if c.resident_info:
        ts = _inspect_structured_turn_state(c)
        phase = str(ts.get("phase") or "")
        if phase in ("running", "awaiting_reply"):
            return "running", "信使处理中…"
        return "idle", ""
    if attention and attention.get("kind") == "prompt":
        return "prompt", str(attention.get("summary") or "需要人工输入")
    if c.status == "STARTING" and c.conv_id.startswith("pending-") and c.tmux_window_id:
        try:
            ready, _ = _hub._check_pane_ready_for_input(c.tmux_window_id)
            if ready:
                return "idle", ""
        except Exception:
            pass
        return "running", "正在启动…"
    if c.status in ("CASCADE_RUN_STATUS_RUNNING", "working", "STARTING"):
        return "running", "运行中"
    if c.tmux_window_id or getattr(c, "is_running", False):
        ts = _inspect_structured_turn_state(c)
        phase = str(ts.get("phase") or "")
        if phase == "running":
            return "running", "运行中"
        if attention:
            return "error", str(attention.get("summary") or "异常/阻塞")
        if phase == "waiting_bg":
            return "waiting_bg", "后台任务运行中"
        return "idle", ""
    if attention:
        return "error", str(attention.get("summary") or "异常/阻塞")
    return "idle", ""


def _serialize_conv(c: _hub.Conversation) -> Dict[str, Any]:
    is_resident = bool(c.resident_info)
    live_snip, live_mtime, ctx_pct, content_ts = _tail_latest_snippet_and_mtime(c)
    summary = live_snip or (_hub.sanitize_one_line(c.summary)[:140] if c.summary else "")
    updated_at = max(_to_epoch(c.last_modified), live_mtime)
    content_updated_at = content_ts if content_ts > 0.0 else updated_at
    att = _get_session_attention(c.conv_id)
    ui_state, ui_summary = _resolve_ui_state(c, att)
    return {
        "conv_id": c.conv_id,
        "short_id": c.conv_id[:8],
        "engine": c.engine,
        "title": c.title or "(untitled)",
        "summary": summary,
        "status": c.status,
        "pinned": bool(c.pinned),
        "archived": bool(c.archived),
        "workspace": c.workspace or "",
        "updated_at": updated_at,
        "content_updated_at": content_updated_at,
        "model_label": c.model_label or "",
        "step_count": int(c.step_count or 0),
        "tmux_window_id": c.tmux_window_id or "",
        "tmux_window_index": c.tmux_window_index,
        "has_tmux": bool(c.tmux_window_id or c.tmux_window_index is not None),
        "is_resident": is_resident,
        "resident_state": (c.resident_info or {}).get("state", "") if is_resident else "",
        "inject_socket": _resident_inject_socket(c.resident_info) if is_resident else "",
        "context_pct": ctx_pct,
        "spawned_by": _hub.get_spawned_by(c.conv_id),
        "attention": att,
        "ui_state": ui_state,
        "ui_summary": ui_summary,
        "llmgw_app": c.llmgw_app or "",
    }


def _resident_inject_socket(info: Optional[Dict[str, Any]]) -> str:
    if not info:
        return ""
    sock = str(info.get("inject_socket") or "").strip()
    if sock and os.path.exists(sock):
        return sock
    inst_dir = str(info.get("dir") or "").strip()
    if inst_dir:
        cand = pathlib.Path(inst_dir) / "inject.sock"
        if cand.exists():
            return str(cand)
    return sock


def _find_conv_by_id(conv_id: str, session: str, *, force: bool = False) -> Optional[_hub.Conversation]:
    now = time.time()
    convs: Optional[List[_hub.Conversation]] = None
    if not force:
        with _CONVS_LIST_LOCK:
            cached = _CONVS_LIST_CACHE.get(session)
            if cached and (now - cached[0]) < _CONVS_LIST_TTL_S:
                convs = cached[1]
    if convs is None:
        convs = _hub.load_conversations(session)
        with _CONVS_LIST_LOCK:
            _CONVS_LIST_CACHE[session] = (now, convs)
    for c in convs:
        if c.conv_id == conv_id or (len(conv_id) >= 6 and c.conv_id.startswith(conv_id)):
            return c
    if not force:
        # Cache miss on a brand-new conversation -> refresh once immediately
        convs = _hub.load_conversations(session)
        with _CONVS_LIST_LOCK:
            _CONVS_LIST_CACHE[session] = (time.time(), convs)
        for c in convs:
            if c.conv_id == conv_id or (len(conv_id) >= 6 and c.conv_id.startswith(conv_id)):
                return c
    return None


def _ensure_conv_tmux_window(conv: _hub.Conversation, session: str, model: Optional[str] = None) -> Optional[str]:
    """Ensure a non-resident conversation has a live tmux window (detached). Returns window_id."""
    if conv.resident_info:
        return None
    if conv.tmux_window_id:
        return conv.tmux_window_id
    if not _hub._ensure_base_tmux_session(session):
        return None

    cwd = conv.workspace if conv.workspace and os.path.isdir(conv.workspace) else os.getcwd()
    prefix = "cdx:" if conv.engine == "codex" else ""
    win_name = _hub.truncate_display(prefix + (_hub.sanitize_one_line(conv.title) or conv.engine), 24, ellipsis="…")
    cmd_str = " ".join(shlex.quote(a) for a in _hub.engine_resume_cmd(conv, model=model))
    try:
        win_id = subprocess.check_output(
            [
                "tmux",
                "new-window",
                "-d",
                "-t",
                session,
                "-c",
                cwd,
                "-n",
                win_name,
                "-P",
                "-F",
                "#{window_id}",
                cmd_str,
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3.0,
        ).strip()
        if win_id:
            subprocess.run(
                ["tmux", "set-window-option", "-t", win_id, "@agy_conv_id", conv.uid],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
            return win_id
    except (subprocess.SubprocessError, FileNotFoundError):
        return None
    return None


def _dismiss_codex_update_prompt(win_id: str) -> None:
    """Delegate to unified harmless-prompt dismisser (AGY survey + Codex update modal)."""
    _hub._dismiss_harmless_prompts(win_id)


def _paste_text_to_tmux_window(win_id: str, text: str) -> Tuple[bool, Dict[str, Any]]:
    """Deliver raw text directly into a tmux window via bracketed paste + Enter (used for pending-@XX sessions)."""
    _dismiss_codex_update_prompt(win_id)
    ready, reason = _hub._check_pane_ready_for_input(win_id)
    if not ready:
        return False, {"ok": False, "error": "target_not_ready", "detail": reason}
    buf_name = f"agy-web-{os.getpid()}-{random.randint(1000, 9999)}"
    try:
        subprocess.run(
            ["tmux", "load-buffer", "-b", buf_name, "-"],
            input=text,
            text=True,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=3.0,
            check=True,
        )
        subprocess.run(
            ["tmux", "paste-buffer", "-p", "-b", buf_name, "-t", win_id, "-d"],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=3.0,
            check=True,
        )
        time.sleep(0.18)
        subprocess.run(
            ["tmux", "send-keys", "-t", win_id, "Enter"],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=3.0,
            check=True,
        )
        return True, {"ok": True, "mode": "tmux-pending"}
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        subprocess.run(["tmux", "delete-buffer", "-b", buf_name], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        return False, {"ok": False, "error": "tmux_paste_failed", "detail": str(e)}


def _send_keys_literal_command(win_id: str, text: str) -> Tuple[bool, Dict[str, Any]]:
    """Type a slash (/...) or bang (!...) command literally into tmux so agy/codex TUI parses it natively."""
    _dismiss_codex_update_prompt(win_id)
    ready, reason = _hub._check_pane_ready_for_input(win_id)
    if not ready:
        return False, {"ok": False, "error": "target_not_ready", "detail": reason}
    try:
        subprocess.run(
            ["tmux", "send-keys", "-t", win_id, "-l", text],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=3.0,
            check=True,
        )
        time.sleep(0.14)
        subprocess.run(
            ["tmux", "send-keys", "-t", win_id, "Enter"],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=3.0,
            check=True,
        )
        return True, {"ok": True, "mode": "tmux-literal", "sent": text}
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        return False, {"ok": False, "error": "send_keys_failed", "detail": str(e)}


_SPINNER_LINE_RE = re.compile(r"^\s*([⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷])\s+(.+)$")
_BUSY_HINT_RE = re.compile(r"esc\s+to\s+interrupt|ctrl\+c\s+to\s+cancel", re.I)
_TIP_LINE_RE = re.compile(r"^\s*[┕└╰├│]?\s*Tip\s*:", re.I)


_SHELL_CMDS = {"bash", "zsh", "sh", "fish", "dash", "ksh"}


def _get_pane_current_command(win_id: str) -> str:
    try:
        out = subprocess.check_output(
            ["tmux", "display-message", "-p", "-t", win_id, "#{pane_current_command}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.0,
        )
        return out.strip().lower()
    except (subprocess.SubprocessError, FileNotFoundError):
        return ""


def _inspect_pane_state(
    win_id: str,
    *,
    turn_state: Optional[Dict[str, Any]] = None,
    conv_id: str = "",
    engine: str = "",
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Minimal tmux pane inspector paired with authoritative structured turn_state.

    Layers:
      1. Process liveness: detect CLI exited back to shell (OS process level).
      2. Active execution: authoritative turn_state == "running" or terminal spinner label.
      3. Interactive approval / choice menus (TUI prompts not written to transcript).
      4. Terminal error extraction (4a) + strict stall fallback (4b, only when structured
         turn_state explicitly reports "awaiting_reply").
    """
    ts_phase = str((turn_state or {}).get("phase") or "unknown")
    last_ev_ts = float((turn_state or {}).get("last_event_ts") or 0.0)
    last_ev_age = max(0.0, time.time() - last_ev_ts) if last_ev_ts else 0.0
    idle_act: Dict[str, Any] = {"busy": False, "label": ""}
    if not win_id:
        return None, ({"busy": True, "label": "Working..."} if ts_phase == "running" else idle_act)
    try:
        captured = subprocess.check_output(
            ["tmux", "capture-pane", "-p", "-t", win_id, "-S", "-40"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.2,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return None, idle_act

    raw_lines = [ln.rstrip() for ln in captured.splitlines()]
    non_empty = [ln for ln in raw_lines if ln.strip()]

    # Layer 1: Process liveness — CLI exited back to interactive shell
    pane_cmd = _get_pane_current_command(win_id)
    if pane_cmd in _SHELL_CMDS:
        # Ignore brand-new windows still executing the launch shell command (<4s)
        fresh_ts = _FRESH_LAUNCH_WINDOWS.get(win_id, 0.0)
        if not (fresh_ts > 0.0 and (time.time() - fresh_ts) < 5.0):
            tail_snip = "\n".join(ln.strip() for ln in non_empty[-4:] if ln.strip())
            return None, {
                "busy": False,
                "label": "",
                "error": {
                    "kind": "exited",
                    "message": f"CLI 进程已退出（当前停在 {pane_cmd}）",
                    "detail": tail_snip[:320],
                },
            }

    if not non_empty:
        return None, idle_act

    def _is_divider_line(ln: str) -> bool:
        s = ln.strip()
        return bool(s) and set(s) <= set("─━═-_=·•│╭╮╰╯┌┐└┘├┤┬┴┼ ")

    # Detect normal active input prompt bar (`>` / `›` / `❯`, or `> <draft>` sandwiched between horizontal dividers)
    # BEFORE Layer 2 so assistant prose containing `esc to interrupt` or Braille chars cannot stuck `Working...`.
    prompt_idx = -1
    has_active_input_bar = False
    for i in range(len(non_empty) - 1, max(-1, len(non_empty) - 12), -1):
        s_ln = non_empty[i].strip()
        if s_ln in (">", "›", "❯"):
            prompt_idx = i
            has_active_input_bar = True
            break
        if re.match(r"^[>›❯]\s+\S", s_ln):
            above_div = i > 0 and _is_divider_line(non_empty[i - 1])
            below_div = any(
                _is_divider_line(non_empty[j])
                for j in range(i + 1, min(len(non_empty), i + 5))
            )
            is_codex_prompt = s_ln.startswith("›") and (
                re.match(r"^›\s+(?:Ask Codex|Improve documentation|Explain this codebase|Find and fix|Summarize)\b", s_ln, re.I)
                or any("for shortcuts" in non_empty[j].lower() or "context " in non_empty[j].lower() for j in range(i + 1, min(len(non_empty), i + 4)))
            )
            if (above_div and below_div) or is_codex_prompt:
                prompt_idx = i
                has_active_input_bar = True
                break

    # Layer 2: Active execution / spinner line (agy Braille spinner or codex 'esc to interrupt')
    # When structured turn_state is already `idle` AND an active input bar is visible, only scan
    # below the input bar (status footer) so assistant prose / code blocks never trigger fake busy.
    activity = idle_act
    if has_active_input_bar and ts_phase == "idle":
        recent_lines = non_empty[prompt_idx + 1 :]
    else:
        recent_lines = non_empty[-12:]
    for ln in reversed(recent_lines):
        m_sp = _SPINNER_LINE_RE.match(ln)
        if m_sp:
            lbl = m_sp.group(2).strip()
            lbl = re.sub(r"\s*\([^)]*interrupt[^)]*\)\s*$", "", lbl, flags=re.I).strip()
            activity = {"busy": True, "label": (lbl or "Working...")[:80]}
            break
    if not activity["busy"]:
        for ln in reversed(recent_lines):
            if _BUSY_HINT_RE.search(ln):
                if _TIP_LINE_RE.match(ln):
                    activity = {"busy": True, "label": "Working..."}
                else:
                    lbl = re.sub(r"[\s•·(]*esc\s+to\s+interrupt[\s)]*", "", ln, flags=re.I).strip(" │•·-")
                    activity = {"busy": True, "label": (lbl or "Working...")[:80]}
                break

    if activity["busy"]:
        return None, activity

    # Layer 3: Interactive choice / permission approval menus
    tail = non_empty[-30:]
    footer_text = "\n".join(tail[-5:])

    modal_footer_re = re.compile(
        r"enter\s+(?:to\s+)?(?:select|confirm|submit|continue)|↑/↓\s*(?:to\s*)?(?:navigate|move|select)|use\s+arrow\s+keys|esc\s+to\s+cancel|tab\s+to\s+toggle|\[y/n\]|\(y/n\)",
        re.I,
    )
    has_modal_footer = bool(modal_footer_re.search(footer_text))
    is_blocked = any(pat.search(footer_text) for pat in _hub._BLOCKED_PROMPT_PATTERNS)
    if (is_blocked or has_modal_footer) and not has_active_input_bar:
        # Locate the modal footer line so we only inspect lines ABOVE it and within the modal zone
        # (never crossing dividers or normal assistant prose / tool-call lines).
        footer_idx = len(tail) - 1
        for idx in range(len(tail) - 1, max(-1, len(tail) - 6), -1):
            if modal_footer_re.search(tail[idx]) or any(pat.search(tail[idx]) for pat in _hub._BLOCKED_PROMPT_PATTERNS):
                footer_idx = idx
                break

        # Determine start of modal zone above footer_idx: stop at transcript markers or divider lines
        # that separate prior assistant prose from the bottom modal.
        zone_start = 0
        for idx in range(footer_idx - 1, -1, -1):
            s_ln = tail[idx].strip()
            if re.match(r"^[○●]\s+(?:Thought|Ran|Explored|Read|Edited|Wrote)\b", s_ln):
                zone_start = idx + 1
                break
            if _is_divider_line(tail[idx]) and idx < footer_idx - 1:
                zone_start = idx + 1
                break

        option_re = re.compile(r"^\s*([›❯>●○◉▸*])?\s*(\d+)\.\s+(.+)$")
        hint_line_re = re.compile(
            r"^(?:↑/↓|enter\b|esc\b|tab\b|space\b|press\s+|use\s+arrow|type\s+to\b|select\s+an?\b)",
            re.I,
        )
        options: List[Dict[str, Any]] = []
        first_opt_idx = -1
        last_opt_end_idx = -1
        has_cursor_opt = False
        cursor_index = 1
        checked_indices: set[int] = set()
        tui_has_checkbox = bool(re.search(r"space\s+(?:to\s+)?toggle", footer_text, re.I))
        expected_num = 1
        for idx in range(zone_start, footer_idx):
            raw_ln = tail[idx]
            m = option_re.match(raw_ln)
            if m:
                cursor_ch = m.group(1) or ""
                num = int(m.group(2))
                raw_lbl = m.group(3).strip()
                if raw_lbl and num == expected_num and num <= 12:
                    if last_opt_end_idx >= 0 and (idx - last_opt_end_idx) > 4:
                        continue
                    if first_opt_idx < 0:
                        first_opt_idx = idx
                    last_opt_end_idx = idx
                    if cursor_ch:
                        has_cursor_opt = True
                        cursor_index = num
                    is_other = _is_other_option_label(raw_lbl)
                    clean_lbl, chk = _strip_checkbox_prefix(raw_lbl)
                    if chk is not None:
                        tui_has_checkbox = True
                        if chk:
                            checked_indices.add(num)
                    options.append({
                        "index": num,
                        "label": clean_lbl or raw_lbl,
                        "is_other": is_other,
                        "checked": bool(chk),
                    })
                    expected_num += 1
                    continue
            if options and (idx - last_opt_end_idx) <= 2:
                cont = raw_ln.strip()
                if (
                    cont
                    and not _is_divider_line(raw_ln)
                    and not modal_footer_re.search(cont)
                    and not hint_line_re.match(cont)
                    and not any(pat.search(cont) for pat in _hub._BLOCKED_PROMPT_PATTERNS)
                ):
                    prev_lbl = options[-1]["label"]
                    need_sp = bool(
                        prev_lbl
                        and cont
                        and prev_lbl[-1].isascii()
                        and cont[0].isascii()
                        and prev_lbl[-1] not in "-/([+"
                    )
                    options[-1]["label"] = prev_lbl + (" " if need_sp else "") + cont
                    last_opt_end_idx = idx

        # Only allow the last option (or explicit Claude feedback option) to be `is_other`
        # so mid-list choices can never be hijacked into the free-text input bar.
        if len(options) >= 2:
            for i_opt, opt_item in enumerate(options[:-1]):
                if opt_item.get("is_other") and "tell claude what to" not in str(opt_item.get("label") or "").lower():
                    opt_item["is_other"] = False

        # Require an interactive cursor indicator (›/❯/>/●/○/▸/*) on at least one numbered option
        # unless it's an explicit blocked approval prompt — prevents plain Markdown numbered lists
        # ("1. ...\n2. ...") in assistant replies from ever rendering as choice cards.
        if len(options) >= 2 and not has_cursor_opt and not is_blocked:
            options = []
            first_opt_idx = -1

        # Unnumbered arrow-navigated menus (e.g. AGY workspace trust prompt:
        # `> Yes, I trust this folder` / `No, exit` + `↑/↓ Navigate · enter Confirm`)
        if len(options) < 2 and has_modal_footer:
            nav_footer_idx = -1
            for idx in range(len(tail) - 1, max(-1, len(tail) - 6), -1):
                if re.search(r"↑/↓\s*(?:to\s*)?(?:navigate|move|select)|enter\s+(?:to\s+)?(?:select|confirm|submit)", tail[idx], re.I):
                    nav_footer_idx = idx
                    break
            if nav_footer_idx > zone_start:
                cursor_idx = -1
                for idx in range(nav_footer_idx - 1, max(zone_start - 1, nav_footer_idx - 8), -1):
                    if re.match(r"^\s*[>›❯]\s+\S", tail[idx]):
                        cursor_idx = idx
                        break
                if cursor_idx >= 0:
                    unnum: List[Dict[str, Any]] = []
                    for offset, idx in enumerate(range(cursor_idx, nav_footer_idx)):
                        lbl = re.sub(r"^\s*[>›❯]\s*", "", tail[idx]).strip()
                        if not lbl or _is_divider_line(tail[idx]):
                            continue
                        unnum.append({
                            "index": offset + 1,
                            "label": lbl,
                            "key": f"arrow:{offset}",
                            "is_other": False,
                        })
                    if len(unnum) >= 2:
                        first_opt_idx = cursor_idx
                        options = unnum

        if len(options) >= 2:
            title_lines: List[str] = []
            if first_opt_idx > zone_start:
                for ln in reversed(tail[zone_start:first_opt_idx]):
                    s = ln.strip()
                    if not s or _is_divider_line(ln):
                        if title_lines:
                            break
                        continue
                    title_lines.append(s)
                    if len(title_lines) >= 3:
                        break
            title = " ".join(reversed(title_lines)).strip() or "需要你的确认或选择"
            kind = "approval" if is_blocked and re.search(r"allow|deny|approve|permission|confirm", footer_text, re.I) else "choice"
            multi_select = tui_has_checkbox
            source = "tui"

            # Prefer AGY's authoritative structured `ask_question` tool_call from transcript.jsonl
            # so option text, multi-select mode, and Write-in index are 100% exact (no truncation
            # or regex guesswork), while keeping live cursor_index & checked_indices from the TUI.
            if conv_id and (engine or "agy").lower() == "agy" and kind == "choice":
                structured_qs = _read_agy_pending_ask_question(conv_id)
                if structured_qs:
                    q_idx: Optional[int] = None
                    m_qnum = re.search(r"\bQuestion\s+(\d+)\s*/\s*(\d+)\b", title, re.I)
                    if m_qnum:
                        q_cur = int(m_qnum.group(1))
                        q_tot = int(m_qnum.group(2))
                        if q_tot == len(structured_qs) and 1 <= q_cur <= q_tot:
                            q_idx = q_cur - 1
                    if q_idx is None and len(structured_qs) == 1:
                        q_idx = 0
                    if q_idx is None:
                        for cand_i, cand_q in enumerate(structured_qs):
                            if cand_q["question"] and cand_q["question"][:18] in title:
                                q_idx = cand_i
                                break
                    if q_idx is not None:
                        sq = structured_qs[q_idx]
                        s_opts: List[Dict[str, Any]] = []
                        for o_i, o_lbl in enumerate(sq["options"], start=1):
                            s_opts.append({
                                "index": o_i,
                                "label": o_lbl,
                                "is_other": False,
                                "checked": o_i in checked_indices,
                            })
                        # AGY CLI always appends Write-in... as the last option
                        s_opts.append({
                            "index": len(sq["options"]) + 1,
                            "label": "Write-in...",
                            "is_other": True,
                            "checked": False,
                        })
                        options = s_opts
                        multi_select = bool(sq.get("is_multi_select"))
                        title = (
                            f"Question {q_idx + 1}/{len(structured_qs)}: {sq['question']}"
                            if len(structured_qs) > 1
                            else sq["question"]
                        )
                        source = "structured"

            return {
                "kind": kind,
                "title": title[:240],
                "options": options,
                "multi_select": multi_select,
                "cursor_index": cursor_index,
                "source": source,
                "raw_tail": "\n".join(tail[-10:]),
            }, activity

        if is_blocked or re.search(r"\[y/n\]|\(y/n\)", footer_text, re.I):
            return {
                "kind": "approval",
                "title": tail[-2] if len(tail) >= 2 and not _is_divider_line(tail[-2]) else tail[-1],
                "options": [
                    {"index": 1, "label": "允许 / 确认 (y)", "key": "y", "is_other": False},
                    {"index": 2, "label": "拒绝 / 取消 (n)", "key": "n", "is_other": False},
                ],
                "raw_tail": "\n".join(tail[-8:]),
            }, activity

    # If structured state says the turn is actively running (and no interactive approval prompt
    # intercepted above), trust structured state and return busy without triggering stall errors.
    if ts_phase == "running":
        return None, {"busy": True, "label": "Working..."}

    # Layer 4: Known terminal error extraction + strict stall fallback
    anchor_idx = prompt_idx
    if anchor_idx < 0:
        anchor_idx = len(non_empty)
        if anchor_idx > 0 and ("│" in non_empty[anchor_idx - 1] or "Ctx " in non_empty[anchor_idx - 1]):
            anchor_idx -= 1

    if anchor_idx > 0:
        err_block: List[str] = []
        raw_block: List[str] = []
        for i in range(anchor_idx - 1, max(-1, anchor_idx - 14), -1):
            s_ln = non_empty[i].strip()
            if not s_ln or set(s_ln) <= set("─━═-_=·•│ "):
                if err_block:
                    break
                continue
            if re.match(r"^[>›❯]\s+\S", s_ln):
                break
            raw_block.append(s_ln)
            if re.match(r"^(?:How's the CLI experience|\[1\]\s*Good\b)", s_ln, re.I):
                continue
            err_block.append(s_ln)
        err_block.reverse()
        raw_block.reverse()

        # 4a. Structured error lines (e.g. `⚠ NOT_FOUND (code 404): ...`, Codex `■ unexpected status 403 ...`)
        # Never treat user-initiated interruptions or normal status notices (e.g. `■ Conversation interrupted`) as errors.
        _non_err_notice_re = re.compile(
            r"^[■⚠]\s*(?:Conversation\s+interrupted|Turn\s+interrupted|Interrupted\b|Model\s+changed|Switched\s+to\b|Cancelled\b|Canceled\b)",
            re.I,
        )
        _strict_cli_err_re = re.compile(
            r"^(?:■\s*(?:unexpected\s+status\s+[45]\d\d|Missing\s+environment\s+variable|stream\s+disconnected|error\b|failed\b|exceeded\b|rate\s+limit|unauthorized|forbidden)|⚠\s*(?:[A-Z][A-Z0-9_]{2,}\s*\(code\s+\d+\)|API\s+Error|Error\s*:|Request\s+failed|Rate\s+limit|HTTP\s+[45]\d\d|RESOURCE_EXHAUSTED|NOT_FOUND|UNAVAILABLE|DEADLINE_EXCEEDED|INTERNAL|PERMISSION_DENIED|UNAUTHENTICATED|INVALID_ARGUMENT|Quota|Timeout|overloaded))",
            re.I,
        )
        has_error_id = any(re.match(r"^Error\s+ID\s*:", bl, re.I) for bl in err_block)
        err_msg = ""
        err_detail = ""
        for idx_bl, bl in enumerate(err_block):
            if re.match(r"^Error\s+ID\s*:", bl, re.I):
                err_detail = bl.strip()
            elif _non_err_notice_re.match(bl):
                continue
            elif bl.startswith("⚠\ufe0f"):
                # Emoji warning `⚠️` is used by assistant Markdown replies, never by CLI error banners.
                continue
            elif (
                _strict_cli_err_re.match(bl)
                or (has_error_id and bl.startswith(("⚠", "■")))
                or (
                    ts_phase not in ("idle", "waiting_bg")
                    and (
                        bl.startswith("■")
                        or re.match(
                            r"^(?:API\s+Error|Error\s*:|Request\s+failed|Rate\s+limit|RESOURCE_EXHAUSTED|NOT_FOUND|UNAVAILABLE|DEADLINE_EXCEEDED|HTTP\s+[45]\d\d|unexpected\s+status\s+[45]\d\d)\b",
                            bl,
                            re.I,
                        )
                    )
                )
            ):
                if not err_msg:
                    parts_err = [bl.lstrip("⚠■ ").strip()]
                    if bl.startswith("■"):
                        for cont in err_block[idx_bl + 1 : idx_bl + 4]:
                            if cont.startswith(("■", "⚠", "•", "○", "●")) or re.match(r"^Error\s+ID\s*:", cont, re.I):
                                break
                            parts_err.append(cont.strip())
                    err_msg = " ".join(p for p in parts_err if p)
        if err_msg:
            return None, {
                **activity,
                "error": {
                    "kind": "error",
                    "message": err_msg[:260],
                    "detail": err_detail[:160],
                },
            }

        # 4b. Strict stall fallback:
        # Only fires when structured turn_state explicitly reports "awaiting_reply"
        # (never when "running", "waiting_bg", or "idle"), and CLI is back at `>` or stalled >= 6s.
        if ts_phase == "awaiting_reply" and (prompt_idx >= 0 or last_ev_age >= 6.0):
            # Exclude lines that are purely normal tool/thought lines if nothing else abnormal appeared
            visible_tail = [
                ln for ln in raw_block[-6:]
                if not re.match(r"^[○●]\s+(?:Thought|Ran|Explored|Read|Edited|Wrote)\b", ln)
            ]
            snippet = "\n".join(visible_tail[-4:] if visible_tail else raw_block[-4:]).strip()
            return None, {
                **activity,
                "error": {
                    "kind": "stalled",
                    "message": "对话已暂停且未生成回复（终端最后输出如下）",
                    "detail": snippet[:360] if snippet else "请切换至原始终端查看详情，或点击重试。",
                },
            }

    return None, activity


def _reply_interactive_prompt(
    win_id: str,
    option_index: Optional[int],
    custom_text: str,
    raw_key: str = "",
    *,
    selected_indices: Optional[List[int]] = None,
    multi_select: bool = False,
    cur_prompt: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Submit a selection, multi-select set, or custom text answer to an active TUI choice/approval prompt."""
    if not win_id:
        return False, {"ok": False, "error": "no_active_terminal"}

    def _send_key(*args: str) -> None:
        r = subprocess.run(["tmux", "send-keys", "-t", win_id, *args], stderr=subprocess.PIPE, text=True, timeout=2.0)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or f"tmux send-keys exit {r.returncode}").strip())

    def _capture_tail() -> str:
        try:
            return subprocess.check_output(
                ["tmux", "capture-pane", "-p", "-t", win_id, "-S", "-20"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.2,
            )
        except (subprocess.SubprocessError, FileNotFoundError):
            return ""

    def _move_cursor(cur_idx: int, target_idx: int) -> int:
        diff = target_idx - cur_idx
        key = "Down" if diff > 0 else "Up"
        for _ in range(min(20, abs(diff))):
            _send_key(key)
            time.sleep(0.05)
        return target_idx

    try:
        if raw_key in ("y", "n", "Escape", "Enter"):
            _send_key(raw_key)
            if raw_key in ("y", "n"):
                time.sleep(0.08)
                _send_key("Enter")
            return True, {"ok": True}

        if raw_key.startswith("arrow:") and raw_key[6:].isdigit():
            steps = min(10, int(raw_key[6:]))
            for _ in range(steps):
                _send_key("Down")
                time.sleep(0.06)
            _send_key("Enter")
            return True, {"ok": True}

        is_ms = bool(multi_select or (cur_prompt and cur_prompt.get("multi_select")) or selected_indices is not None)
        if is_ms:
            cur_idx = int((cur_prompt or {}).get("cursor_index") or 1)
            cur_opts = (cur_prompt or {}).get("options") or []
            cur_checked = {
                int(o["index"])
                for o in cur_opts
                if isinstance(o, dict) and o.get("checked") and not o.get("is_other")
            }
            other_opt = next((o for o in cur_opts if isinstance(o, dict) and o.get("is_other")), None)
            target_checked = {int(i) for i in (selected_indices or []) if isinstance(i, int) and i >= 1}
            if not target_checked and not custom_text:
                return False, {"ok": False, "error": "empty_reply", "detail": "请至少勾选一个选项或填写自定义内容"}

            # Toggle diff via Up/Down + Space (aligns with AGY CLI `↑/↓ Navigate · space Toggle · enter Submit All`)
            for idx in sorted(target_checked ^ cur_checked):
                cur_idx = _move_cursor(cur_idx, idx)
                _send_key("Space")
                time.sleep(0.08)

            if custom_text:
                w_idx = int(other_opt["index"]) if other_opt else (option_index or 0)
                if w_idx >= 1:
                    cur_idx = _move_cursor(cur_idx, w_idx)
                    # Try Space first (never prematurely submits); if Write-in... stays unopened, press Enter
                    _send_key("Space")
                    time.sleep(0.15)
                    snap = _capture_tail()
                    if re.search(r"write[\s-]*in\.\.\.", snap, re.I):
                        _send_key("Enter")
                        time.sleep(0.15)
                    _send_key("-l", custom_text)
                    time.sleep(0.1)
                    _send_key("Enter")
                    time.sleep(0.18)
                    # If confirming Write-in returned to the multi-select list, send final Enter to Submit All
                    snap2 = _capture_tail()
                    if re.search(r"space\s+(?:to\s+)?toggle|enter\s+(?:to\s+)?submit", snap2, re.I):
                        _send_key("Enter")
                else:
                    _send_key("-l", custom_text)
                    time.sleep(0.1)
                    _send_key("Enter")
            else:
                _send_key("Enter")
            return True, {"ok": True}

        if option_index is not None and option_index >= 1:
            # Type the option number directly (supported by agy/codex numbered menus)
            _send_key("-l", str(option_index))
            time.sleep(0.14)
            if custom_text:
                # If typing the number only highlighted `Write-in...` without opening its input box, press Enter first
                snap = _capture_tail()
                if re.search(r"^\s*[>›❯]\s*" + str(option_index) + r"\.\s+write[\s-]*in\.\.\.", snap, re.I | re.M):
                    _send_key("Enter")
                    time.sleep(0.14)
                _send_key("-l", custom_text)
                time.sleep(0.1)
            _send_key("Enter")
            return True, {"ok": True}

        if custom_text:
            _send_key("-l", custom_text)
            time.sleep(0.1)
            _send_key("Enter")
            return True, {"ok": True}

        return False, {"ok": False, "error": "empty_reply"}
    except (subprocess.SubprocessError, FileNotFoundError, RuntimeError) as e:
        return False, {"ok": False, "error": "prompt_reply_failed", "detail": str(e)}


_FRESH_LAUNCH_WINDOWS: Dict[str, float] = {}


def _transcript_path_for_handoff(conv_id: str, engine: str, cwd: str = "") -> str:
    if engine == "codex":
        p = _find_codex_rollout_file(conv_id)
        return str(p) if p else ""
    if engine == "claude":
        p = _find_claude_transcript(conv_id, cwd=cwd)
        return str(p) if p else ""
    p = _hub.APP_DATA_DIR / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    return str(p) if p.is_file() else ""


def _build_handoff_prompt(conv_id: str, engine: str, title: str, cwd: str = "") -> str:
    """Build a concise, lossless handoff prompt carrying recent turns + full transcript path."""
    msgs: List[Dict[str, Any]] = []
    try:
        if engine == "codex":
            msgs, _, _ = parse_codex_messages(conv_id, limit=24)
        elif engine == "claude":
            msgs, _, _, _, _ = parse_claude_messages(conv_id, cwd=cwd, limit=24)
        else:
            msgs, _, _, _, _ = parse_agy_messages(conv_id, limit=24)
    except Exception:
        msgs = []

    turns: List[str] = []
    total_chars = 0
    max_total = 10000
    for m in msgs[-16:]:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        txt = str(m.get("text") or "").strip()
        if not txt:
            continue
        if len(txt) > 1200:
            txt = txt[:1160].rstrip() + "\n...(已截断)"
        who = "用户" if role == "user" else f"原助手({engine})"
        entry = f"[{who}]\n{txt}"
        if total_chars + len(entry) > max_total and turns:
            break
        turns.append(entry)
        total_chars += len(entry)

    tpath = _transcript_path_for_handoff(conv_id, engine, cwd=cwd)
    eng_names = {"agy": "Antigravity (agy)", "codex": "Codex", "claude": "Claude Code"}
    src_name = eng_names.get(engine, engine)
    lines = [
        f"你正在从 {src_name} 接棒继续推进对话「{title}」（原会话 ID: {conv_id[:8]}）。",
        "原对话的标题、Workspace（Milestones & Resources）已自动迁移到本对话。",
    ]
    if tpath:
        lines.append(f"如需查阅完整历史细节或工具输出，可直接只读原会话记录：{tpath}")
    if turns:
        lines.append("")
        lines.append("==== 最近对话上下文（按时间顺序）====")
        lines.append("\n\n".join(turns))
        lines.append("==== 上下文结束 ====")
    lines.append("")
    lines.append("请先用 2~4 句话简要确认你已接手上述上下文与当前进度，然后等待我指示下一步。")
    return "\n".join(lines)


def _migrate_session_metadata(
    old_id: str,
    old_engine: str,
    new_id: str,
    new_engine: str,
    *,
    was_pinned: bool = False,
    new_conv: Optional[_hub.Conversation] = None,
) -> None:
    """Copy Milestones, Resources, and Pin status/order from old session to new session."""
    if not new_id or new_id.startswith("pending-") or new_id == old_id:
        return
    try:
        ms, _ = _hub.load_hub_tasklist(old_id)
        if ms:
            _hub.save_hub_tasklist(new_id, ms)
    except Exception:
        pass
    try:
        res, _ = _hub.load_hub_resources(old_id)
        if res:
            _hub.save_hub_resources(new_id, res, preserve_user_renamed=False)
    except Exception:
        pass
    if was_pinned:
        try:
            if new_engine == "claude":
                _hub._save_ext_meta_field(f"claude:{new_id}", "pinned", True)
            elif new_conv is not None:
                _hub.save_conv_pinned(new_conv, True)
            else:
                _hub._save_ext_meta_field(f"{new_engine}:{new_id}", "pinned", True)
            order = _load_pin_order()
            if old_id in order:
                order = [new_id if x == old_id else x for x in order]
            elif new_id not in order:
                order = [new_id] + order
            _save_pin_order(order)
        except Exception:
            pass
    try:
        _migrate_session_project(old_id, new_id)
    except Exception:
        pass


def _finalize_new_session_bg(
    tmux_session: str,
    win_id: str,
    engine: str,
    title: str,
    handoff_from: Optional[Dict[str, Any]] = None,
) -> None:
    """Wait asynchronously for a freshly launched tmux window to bind its real conv_id & apply custom title."""
    deadline = time.time() + 25.0
    while time.time() <= deadline:
        if engine == "codex":
            _dismiss_codex_update_prompt(win_id)
        try:
            convs = _hub.load_conversations(tmux_session)
        except Exception:
            convs = []
        matched = None
        has_win = False
        for c in convs:
            if c.tmux_window_id == win_id:
                has_win = True
                if not c.conv_id.startswith("pending-"):
                    matched = c
                    break
        if matched is not None:
            if title:
                try:
                    _hub.save_conv_title(matched, title)
                    prefix = "cdx:" if matched.engine == "codex" else ""
                    _hub.sync_tmux_window_name(win_id, prefix + title)
                except Exception:
                    pass
            if handoff_from:
                _migrate_session_metadata(
                    handoff_from["conv_id"],
                    handoff_from["engine"],
                    matched.conv_id,
                    matched.engine,
                    was_pinned=bool(handoff_from.get("pinned")),
                    new_conv=matched,
                )
            else:
                try:
                    _migrate_session_project(f"pending-{win_id}", matched.conv_id)
                except Exception:
                    pass
            _invalidate_sessions_cache()
            return
        if not has_win and (time.time() - _FRESH_LAUNCH_WINDOWS.get(win_id, 0.0)) > 5.0:
            return
        time.sleep(0.45)


def _send_to_conv(conv: _hub.Conversation, message: str, session: str) -> Tuple[bool, Dict[str, Any]]:
    text = message.strip()
    if not text:
        return False, {"ok": False, "error": "empty_message", "detail": "Message cannot be empty"}

    # Headless resident (e.g. Lark Bot) -> inject via Unix socket directly
    if conv.resident_info:
        sock_path = _resident_inject_socket(conv.resident_info)
        if not sock_path or not os.path.exists(sock_path):
            return False, {"ok": False, "error": "inject_socket_missing", "detail": "Resident inject socket not available"}
        try:
            code, resp = _hub._call_unix_socket_json(
                sock_path,
                "POST",
                "/inject",
                {
                    "text": text,
                    "source": "agy-hub-web",
                    "fromTitle": "AGY Hub Web",
                },
            )
            if 200 <= code < 300 and resp.get("ok"):
                return True, {"ok": True, "mode": "headless", "queued": True}
            return False, {"ok": False, "error": "inject_failed", "detail": resp.get("error") or f"HTTP {code}"}
        except Exception as e:
            return False, {"ok": False, "error": "inject_error", "detail": str(e)}

    # Interactive agy / codex: ensure tmux window exists, then deliver via agy-hub send --raw
    just_launched = not bool(conv.tmux_window_id)
    win_id = _ensure_conv_tmux_window(conv, session)
    if not win_id:
        return False, {"ok": False, "error": "tmux_launch_failed", "detail": "Failed to open tmux window for session"}

    fresh_ts = _FRESH_LAUNCH_WINDOWS.get(win_id, 0.0)
    is_fresh = fresh_ts > 0.0 and (time.time() - fresh_ts) < 15.0
    if just_launched or conv.conv_id.startswith("pending-") or is_fresh:
        # Wait for agy/codex TUI prompt to become ready before pasting so early first messages are never dropped
        deadline = time.time() + 12.0
        while time.time() < deadline:
            _dismiss_codex_update_prompt(win_id)
            ready, _ = _hub._check_pane_ready_for_input(win_id)
            if ready:
                _FRESH_LAUNCH_WINDOWS.pop(win_id, None)
                break
            time.sleep(0.3)
    else:
        _dismiss_codex_update_prompt(win_id)

    # Single-line slash (/...) or bang (!...) commands must be typed literally (not bracketed-pasted)
    # so agy/codex TUI triggers native slash command / shell execution inside the conversation context.
    if "\n" not in text and (text.startswith("/") or text.startswith("!")):
        return _send_keys_literal_command(win_id, text)

    # Fresh blank Codex/AGY sessions have conv_id='pending-@XX' until their first message creates a rollout/transcript.
    # Paste directly into their live tmux window and wait briefly for the real conv_id to bind.
    if conv.conv_id.startswith("pending-"):
        ok, res = _paste_text_to_tmux_window(win_id, text)
        if not ok:
            return False, res
        bound_conv = None
        deadline = time.time() + 4.0
        while time.time() < deadline:
            for c in _hub.load_conversations(session):
                if c.tmux_window_id == win_id and not c.conv_id.startswith("pending-"):
                    bound_conv = c
                    break
            if bound_conv is not None:
                break
            time.sleep(0.35)
        if bound_conv is not None:
            _migrate_session_project(conv.conv_id, bound_conv.conv_id)
            _invalidate_sessions_cache()
            res["new_conv_id"] = bound_conv.conv_id
            ser = _serialize_conv(bound_conv)
            ser["project"] = _load_session_projects()["assignments"].get(bound_conv.conv_id, "")
            res["session"] = ser
        return True, res

    # Deliver using agy-hub send --raw --stdin so user sees their exact prompt (no cross-agent envelope)
    hub_script = str(_THIS_DIR / "hub.py")
    try:
        proc = subprocess.run(
            [sys.executable, hub_script, "send", conv.conv_id, "--raw", "--stdin", "--session", session],
            input=text,
            text=True,
            capture_output=True,
            timeout=15.0,
            check=False,
        )
        out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            data = {"ok": proc.returncode == 0, "raw": out}
        return (proc.returncode == 0 and bool(data.get("ok"))), data
    except (OSError, subprocess.SubprocessError) as e:
        return False, {"ok": False, "error": "send_subprocess_error", "detail": str(e)}


def _read_tail_text(path: pathlib.Path, max_bytes: int = 16384, max_lines: int = 40) -> str:
    try:
        st = path.stat()
        read_sz = min(st.st_size, max_bytes)
        with open(path, "rb") as f:
            if st.st_size > read_sz:
                f.seek(st.st_size - read_sz)
            raw = f.read(read_sz).decode("utf-8", errors="replace")
        raw = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", raw)
        lines = raw.splitlines()
        if st.st_size > read_sz and lines:
            lines = lines[1:]
        return "\n".join(lines[-max_lines:]).strip()
    except OSError:
        return ""


def _inspect_agy_conv_tasks(conv_id: str, include_subagents: bool = True) -> Dict[str, Any]:
    """Collect background tasks, subagents (and one level of their nested tasks), and latest steps for an AGY session."""
    brain_dir = _hub.APP_DATA_DIR / "brain" / conv_id
    logs_dir = brain_dir / ".system_generated" / "logs"
    tasks_dir = brain_dir / ".system_generated" / "tasks"
    tpath = logs_dir / "transcript.jsonl"
    if not tpath.is_file():
        tpath = logs_dir / "transcript_full.jsonl"

    tasks_map: Dict[str, Dict[str, Any]] = {}
    subagents_map: Dict[str, Dict[str, Any]] = {}
    latest_steps: List[Dict[str, str]] = []
    latest_action = ""
    latest_mtime = 0.0

    if tpath.is_file():
        try:
            latest_mtime = float(tpath.stat().st_mtime)
            raw_lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            raw_lines = []

        pending_sub_calls: List[Tuple[str, str]] = []  # [(role, prompt)]
        pending_cmd_titles: Dict[int, str] = {}
        for idx, ln in enumerate(raw_lines):
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            stype = str(obj.get("type") or "").upper()
            content = str(obj.get("content") or "")

            if stype == "PLANNER_RESPONSE":
                tcs = obj.get("tool_calls")
                if isinstance(tcs, list):
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            continue
                        tname = str(tc.get("name") or "")
                        args = tc.get("args") or tc.get("arguments")
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except Exception:
                                args = {}
                        if not isinstance(args, dict):
                            args = {}
                        if tname == "update_steps":
                            parsed = _parse_agy_steps_arg(args)
                            if parsed:
                                latest_steps = parsed
                        elif tname == "invoke_subagent":
                            role = _unquote_json_scalar(args.get("Role") or "Subagent")
                            pr = _unquote_json_scalar(args.get("Prompt") or "")[:120]
                            pending_sub_calls.append((role, pr))
                        elif tname == "run_command":
                            summary = _unquote_json_scalar(args.get("toolSummary") or args.get("CommandLine") or "Background command")[:100]
                            pending_cmd_titles[idx] = summary
                            latest_action = f"run_command: {summary}"
                        elif tname:
                            s = _summarize_tool_call(tc)
                            latest_action = f"{s['name']}: {s['summary']}"[:100]
                elif content.strip():
                    latest_action = _hub.sanitize_one_line(content)[:100]

            elif stype == "GENERIC":
                body_after_hdr = re.sub(r"^(?:(?:Created|Completed) At:[^\n]*\n)+", "", content)
                is_cmd_output = body_after_hdr.startswith("Command exited with code") or body_after_hdr.startswith("Command output:")

                # Task cancelled via manage_task (ignore arbitrary command output)
                if not is_cmd_output:
                    for m_can in re.finditer(r'Task\s+"([^"]+)"\s+(?:cancelled|canceled|stopped|killed)', body_after_hdr, re.I):
                        c_tid = m_can.group(1).split("/")[-1]
                        if c_tid in tasks_map:
                            tasks_map[c_tid]["status"] = "done"

                # Background task spawn (must be actual tool result, not grep/log output)
                m_bg = None if is_cmd_output else re.match(
                    r"(?:[^\n]*\n){0,3}[^\n]*background task with task id:\s*([^\s\n]+)",
                    body_after_hdr,
                )
                if m_bg:
                    full_tid = m_bg.group(1).strip()
                    short_tid = full_tid.split("/")[-1]
                    title = ""
                    m_desc = re.search(r"Task Description:\s*(.+)", body_after_hdr)
                    if m_desc:
                        title = m_desc.group(1).strip()[:100]
                    if not title:
                        for back in range(idx - 1, max(-1, idx - 6), -1):
                            if back in pending_cmd_titles:
                                title = pending_cmd_titles[back]
                                break
                    entry_ts = _statusline.parse_iso_timestamp(str(obj.get("created_at") or ""))
                    if not entry_ts:
                        m_ca = re.search(r"Created At:\s*(\S+)", content)
                        if m_ca:
                            entry_ts = _statusline.parse_iso_timestamp(m_ca.group(1))
                    tasks_map[short_tid] = {
                        "id": short_tid,
                        "full_id": full_tid,
                        "title": title or short_tid,
                        "status": "running",
                        "exit_code": None,
                        "updated_at": float(entry_ts or 0.0),
                        "size": 0,
                        "log_tail": "",
                    }
                # Subagent creation result (must start with exact tool result header, never command/file output)
                if include_subagents and body_after_hdr.startswith("Created the following subagent:"):
                    m_cid = re.search(r'"conversationId"\s*:\s*"([^"]+)"', body_after_hdr)
                    if m_cid:
                        sub_id = m_cid.group(1).strip()
                        role, pr = pending_sub_calls.pop(0) if pending_sub_calls else ("Subagent", "")
                        entry_ts = _statusline.parse_iso_timestamp(str(obj.get("created_at") or ""))
                        subagents_map[sub_id] = {
                            "id": sub_id,
                            "short_id": sub_id[:8],
                            "role": role,
                            "prompt": pr,
                            "status": "running",
                            "latest_action": "",
                            "updated_at": float(entry_ts or 0.0),
                            "log_tail": "",
                            "tasks": [],
                        }
                # Re-dispatching work to an existing subagent via send_message
                if include_subagents and body_after_hdr.startswith('Message sent to "'):
                    m_to = re.match(r'Message sent to "([^"]+)"', body_after_hdr)
                    if m_to:
                        sub_id = m_to.group(1).strip()
                        if sub_id in subagents_map:
                            entry_ts = _statusline.parse_iso_timestamp(str(obj.get("created_at") or ""))
                            subagents_map[sub_id]["status"] = "running"
                            if entry_ts:
                                subagents_map[sub_id]["updated_at"] = float(entry_ts)

            elif stype == "SYSTEM_MESSAGE":
                # Task finished notification (commands with exit code, timers, or cancelled tasks)
                for m_fin in re.finditer(r'Task id "([^"]+)" finished', content):
                    short_tid = m_fin.group(1).split("/")[-1]
                    if short_tid in tasks_map:
                        m_rc = re.search(r"Command exited with code (\d+)", content[m_fin.start():m_fin.start() + 400])
                        if m_rc:
                            rc = int(m_rc.group(1))
                            tasks_map[short_tid]["status"] = "done" if rc == 0 else "failed"
                            tasks_map[short_tid]["exit_code"] = rc
                        else:
                            tasks_map[short_tid]["status"] = "done"
                # Timer or task message delivered with sender=<conv_id>/task-<N>
                for m_tsnd in re.finditer(r"sender=[^\s/]+/(task-\d+)", content):
                    short_tid = m_tsnd.group(1)
                    if short_tid in tasks_map and tasks_map[short_tid]["status"] == "running":
                        if "still running" not in content.lower():
                            tasks_map[short_tid]["status"] = "done"
                # Subagent completion / reply message
                m_snd = re.search(r"sender=([0-9a-f-]{8,})(?:\s|$)", content)
                if m_snd:
                    snd = m_snd.group(1)
                    if snd in subagents_map:
                        subagents_map[snd]["status"] = "done"

    # Enrich EVERY known task with its actual .log stat & expire stale running states accurately
    now_ts = time.time()
    if tasks_dir.is_dir():
        # First stat logs for all tasks discovered in transcript (not just newest 20!)
        for tid, rec in tasks_map.items():
            lp = tasks_dir / f"{tid}.log"
            if lp.is_file():
                try:
                    st = lp.stat()
                    rec["updated_at"] = float(st.st_mtime)
                    rec["size"] = int(st.st_size)
                    if rec["status"] == "running" and (now_ts - float(st.st_mtime)) > 600.0:
                        rec["status"] = "done"
                except OSError:
                    pass
            elif rec["status"] == "running" and rec["updated_at"] > 0 and (now_ts - rec["updated_at"]) > 600.0:
                rec["status"] = "done"

        # Also include recent log files that weren't in transcript (e.g. truncated/compacted)
        for lp in sorted(tasks_dir.glob("task-*.log"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
            tid = lp.stem
            if tid in tasks_map:
                continue
            try:
                st = lp.stat()
            except OSError:
                continue
            tasks_map[tid] = {
                "id": tid,
                "full_id": f"{conv_id}/{tid}",
                "title": tid,
                "status": "done",
                "exit_code": None,
                "updated_at": float(st.st_mtime),
                "size": int(st.st_size),
                "log_tail": "",
            }

    # Enrich subagents with their own live transcript & nested background tasks (1 level deep)
    subagents_list: List[Dict[str, Any]] = []
    if include_subagents:
        for sub_id, srec in subagents_map.items():
            child = _inspect_agy_conv_tasks(sub_id, include_subagents=False)
            if child["latest_action"]:
                srec["latest_action"] = child["latest_action"]
            if child["updated_at"] > 0:
                srec["updated_at"] = child["updated_at"]
            srec["tasks"] = child["tasks"][:8]
            srec["steps"] = child["steps"]
            if any(t["status"] == "running" for t in srec["tasks"]):
                srec["status"] = "running"
            elif child["updated_at"] > 0 and (now_ts - child["updated_at"]) < 45.0:
                srec["status"] = "running"
            subagents_list.append(srec)

    tasks_list = sorted(
        tasks_map.values(),
        key=lambda x: (0 if x["status"] == "running" else 1, -float(x.get("updated_at") or 0)),
    )[:18]
    # Read log tails only for the top 18 displayed tasks
    if tasks_dir.is_dir():
        for rec in tasks_list:
            lp = tasks_dir / f"{rec['id']}.log"
            if lp.is_file():
                rec["log_tail"] = _read_tail_text(lp, max_bytes=12288, max_lines=32)
    subagents_list.sort(
        key=lambda x: (0 if x["status"] == "running" else 1, -float(x.get("updated_at") or 0))
    )
    subagents_list = subagents_list[:12]

    running_count = sum(1 for t in tasks_list if t["status"] == "running") + sum(
        1 for s in subagents_list if s["status"] == "running"
    )
    return {
        "tasks": tasks_list,
        "subagents": subagents_list,
        "steps": latest_steps,
        "running_count": running_count,
        "latest_action": latest_action,
        "updated_at": latest_mtime,
    }


def _collect_claude_tasks(conv_id: str, cwd: str) -> Dict[str, Any]:
    """Collect Claude Code background shells (/tmp/claude-0/.../tasks/*.output), subagents/forks, and TodoWrite steps."""
    now = time.time()
    enc = (cwd or "/root/workspace").replace("/", "-")
    tasks_list: List[Dict[str, Any]] = []
    subagents_list: List[Dict[str, Any]] = []

    # 1. Background shell output files in /tmp/claude-0/<enc>/<conv_id>/tasks/*.output
    tmp_tasks_dir = pathlib.Path(f"/tmp/claude-0/{enc}/{conv_id}/tasks")
    if tmp_tasks_dir.is_dir():
        for op in sorted(tmp_tasks_dir.glob("*.output"), key=lambda x: x.stat().st_mtime, reverse=True)[:18]:
            try:
                st = op.stat()
            except OSError:
                continue
            age = now - float(st.st_mtime)
            tail = _read_tail_text(op, max_bytes=12288, max_lines=32)
            first_line = next((ln.strip() for ln in tail.splitlines() if ln.strip()), "")
            tasks_list.append({
                "id": op.stem,
                "title": f"shell {op.stem}" + (f" · {first_line[:44]}" if first_line else ""),
                "status": "running" if age < 180.0 else "done",
                "exit_code": None,
                "updated_at": float(st.st_mtime),
                "size": int(st.st_size),
                "log_tail": tail,
            })

    # 2. Subagents / forks in ~/.claude/projects/<enc>/<conv_id>/subagents/agent-*.jsonl
    sub_dir = CLAUDE_PROJECTS_DIR / enc / conv_id / "subagents"
    if sub_dir.is_dir():
        for sp in sorted(sub_dir.glob("agent-*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)[:12]:
            try:
                st = sp.stat()
            except OSError:
                continue
            age = now - float(st.st_mtime)
            role = sp.stem
            prompt = ""
            latest_action = ""
            try:
                with open(sp, "rb") as f:
                    head = f.read(min(st.st_size, 8192)).decode("utf-8", errors="replace")
                for ln in head.splitlines():
                    try:
                        d = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    if d.get("type") == "user":
                        pt = _extract_claude_user_text(d)
                        if pt:
                            prompt = _hub.sanitize_one_line(pt)[:110]
                            role = prompt[:36] or sp.stem
                            break
                tail_raw = _read_tail_text(sp, max_bytes=24576, max_lines=30)
                for ln in reversed(tail_raw.splitlines()):
                    try:
                        d = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    if d.get("type") == "assistant" and isinstance(d.get("message"), dict):
                        for blk in reversed(d["message"].get("content") or []):
                            if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                latest_action = _hub.sanitize_one_line(str(blk["text"]))[:110]
                                break
                            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                                tc = _summarize_tool_call({"name": blk.get("name"), "input": blk.get("input")})
                                latest_action = f"{tc['name']}: {tc['summary']}"[:110]
                                break
                        if latest_action:
                            break
            except OSError:
                pass
            subagents_list.append({
                "id": sp.stem,
                "short_id": sp.stem.replace("agent-", "")[:8],
                "role": role,
                "prompt": prompt,
                "status": "running" if age < 120.0 else "done",
                "latest_action": latest_action,
                "updated_at": float(st.st_mtime),
                "log_tail": "",
                "tasks": [],
            })

    steps_list, _ = _load_claude_tasklist(conv_id)
    if not steps_list:
        _, _, _, steps_list, _ = parse_claude_messages(conv_id, cwd=cwd, limit=10)
    milestones, _ = _hub.load_hub_tasklist(conv_id)
    resources, _ = _hub.load_hub_resources(conv_id)
    running_count = sum(1 for t in tasks_list if t["status"] == "running") + sum(
        1 for s in subagents_list if s["status"] == "running"
    )
    return {
        "tasks": tasks_list,
        "subagents": subagents_list,
        "steps": steps_list,
        "milestones": milestones,
        "resources": resources,
        "running_count": running_count,
    }


_TTADK_QUOTA_REFRESH_LOCK = threading.Lock()
_TTADK_QUOTA_LAST_TRIGGER = 0.0
_TTADK_QUOTA_STALE_SECS = 180.0
_TTADK_QUOTA_MIN_INTERVAL_SECS = 30.0
_TTADK_KIND_LABELS = {
    "llmbox.daily": "Daily",
    "llmbox.hourly": "Hourly",
    "agentplan.period": "Base",
    "agentplan.addon": "Addon",
}


def _ttadk_quota_cache_path() -> pathlib.Path:
    return pathlib.Path.home() / ".ttadk" / "cache" / "agentplan-quota.json"


def _parse_iso_ts(val: Any) -> Optional[float]:
    if not isinstance(val, str) or not val.strip():
        return None
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _fmt_ttadk_amount(unit: str, raw: Any) -> str:
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return ""
    if unit == "milli_usd":
        return f"${num / 1000.0:.2f}"
    abs_n = abs(num)
    if abs_n >= 1_000_000:
        val = num / 1_000_000.0
        txt = f"{val:.0f}M" if abs_n >= 10_000_000 else f"{val:.1f}M"
    elif abs_n >= 1_000:
        val = num / 1_000.0
        txt = f"{val:.0f}k" if abs_n >= 10_000 else f"{val:.1f}k"
    else:
        txt = f"{num:.0f}" if float(num).is_integer() else f"{num:.2f}"
    return txt if unit == "token" else f"{txt} {unit}"


def _find_ttadk_bin() -> Optional[str]:
    found = shutil.which("ttadk")
    if found:
        return found
    home = pathlib.Path.home()
    for cand in (
        home / ".npm-global" / "bin" / "ttadk",
        home / ".local" / "bin" / "ttadk",
        pathlib.Path("/usr/local/bin/ttadk"),
    ):
        if cand.is_file() and os.access(str(cand), os.X_OK):
            return str(cand)
    return None


def _trigger_ttadk_quota_refresh(force: bool = False) -> bool:
    global _TTADK_QUOTA_LAST_TRIGGER
    ttadk_bin = _find_ttadk_bin()
    if not ttadk_bin:
        return False
    now = time.time()
    with _TTADK_QUOTA_REFRESH_LOCK:
        if not force and (now - _TTADK_QUOTA_LAST_TRIGGER) < _TTADK_QUOTA_MIN_INTERVAL_SECS:
            return False
        _TTADK_QUOTA_LAST_TRIGGER = now
    env = dict(os.environ)
    bin_dir = str(pathlib.Path(ttadk_bin).parent)
    if bin_dir not in (env.get("PATH") or "").split(os.pathsep):
        env["PATH"] = bin_dir + os.pathsep + (env.get("PATH") or "")
    try:
        subprocess.Popen(
            [ttadk_bin, "agentplan", "quota", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        return True
    except OSError:
        return False


def _read_ttadk_quota_summary() -> Dict[str, Any]:
    now = time.time()
    cpath = _ttadk_quota_cache_path()
    out: Dict[str, Any] = {
        "available": bool(_find_ttadk_bin()),
        "fetched_at": 0.0,
        "agent_plan_enabled": False,
        "items": [],
    }
    raw: Any = None
    if cpath.is_file():
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            raw = None
    if not isinstance(raw, dict):
        if out["available"]:
            _trigger_ttadk_quota_refresh(force=False)
        return out

    fetched_ts = _parse_iso_ts(raw.get("fetchedAt")) or 0.0
    out["fetched_at"] = fetched_ts
    out["agent_plan_enabled"] = bool(raw.get("agentPlanEnabled"))
    if out["available"] and (fetched_ts <= 0 or (now - fetched_ts) > _TTADK_QUOTA_STALE_SECS):
        _trigger_ttadk_quota_refresh(force=False)

    quotas = raw.get("quotas")
    if not isinstance(quotas, list):
        return out

    for q in quotas:
        if not isinstance(q, dict):
            continue
        kind = str(q.get("kind") or "")
        unit = str(q.get("unit") or "token")
        label = _TTADK_KIND_LABELS.get(kind) or str(q.get("title") or kind or "Quota")
        try:
            used_v = float(q.get("used")) if q.get("used") is not None else None
        except (TypeError, ValueError):
            used_v = None
        try:
            limit_v = float(q.get("limit")) if q.get("limit") is not None else None
        except (TypeError, ValueError):
            limit_v = None
        try:
            rem_v = float(q.get("remaining")) if q.get("remaining") is not None else None
        except (TypeError, ValueError):
            rem_v = None
        if used_v is not None and limit_v is not None and limit_v > 0:
            pct = round(max(0.0, min(100.0, used_v / limit_v * 100.0)), 1)
        elif rem_v is not None and limit_v is not None and limit_v > 0:
            pct = round(max(0.0, min(100.0, (limit_v - rem_v) / limit_v * 100.0)), 1)
        else:
            pct = 0.0
        rts = _parse_iso_ts(q.get("resets_at"))
        rsecs = max(0.0, rts - now) if (rts is not None and rts > now) else None
        out["items"].append({
            "kind": kind,
            "label": label,
            "unit": unit,
            "used_pct": pct,
            "used_label": _fmt_ttadk_amount(unit, used_v) if used_v is not None else "",
            "limit_label": _fmt_ttadk_amount(unit, limit_v) if limit_v is not None else "",
            "remaining_label": _fmt_ttadk_amount(unit, rem_v) if rem_v is not None else "",
            "reset_secs": int(rsecs) if rsecs is not None else None,
            "reset_label": _statusline.format_duration(rsecs) if rsecs is not None else "",
        })
    return out


_CLAUDE_QUOTA_LOCK = threading.Lock()
_CLAUDE_QUOTA_LAST_TRIGGER = 0.0
_CLAUDE_QUOTA_COOLDOWN_UNTIL = 0.0
_CLAUDE_QUOTA_STALE_SECS = 240.0
_CLAUDE_QUOTA_MIN_INTERVAL_SECS = 60.0
_CLAUDE_QUOTA_FORCE_MIN_INTERVAL_SECS = 15.0
_CLAUDE_QUOTA_429_COOLDOWN_SECS = 300.0
_CLAUDE_USAGE_API_URL = "https://api.anthropic.com/api/oauth/usage"


def _claude_quota_cache_path() -> pathlib.Path:
    return _hub.HUB_DATA_DIR / "claude-quota-cache.json"


def _read_claude_oauth_token() -> Optional[str]:
    cred_path = pathlib.Path.home() / ".claude" / ".credentials.json"
    if not cred_path.is_file():
        return None
    try:
        data = json.loads(cred_path.read_text(encoding="utf-8", errors="replace"))
        oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
        tok = oauth.get("accessToken") if isinstance(oauth, dict) else None
        return str(tok).strip() if isinstance(tok, str) and tok.strip() else None
    except Exception:
        return None


def _fetch_claude_quota_worker() -> None:
    global _CLAUDE_QUOTA_COOLDOWN_UNTIL
    tok = _read_claude_oauth_token()
    if not tok:
        return
    req = urllib.request.Request(
        _CLAUDE_USAGE_API_URL,
        headers={
            "Authorization": f"Bearer {tok}",
            "anthropic-beta": "oauth-2025-04-20",
            "Accept": "application/json",
            "User-Agent": "claude-code/2.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status != 200:
                return
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            with _CLAUDE_QUOTA_LOCK:
                _CLAUDE_QUOTA_COOLDOWN_UNTIL = time.time() + _CLAUDE_QUOTA_429_COOLDOWN_SECS
        return
    except Exception:
        return
    if not isinstance(payload, dict):
        return
    snapshot = {
        "fetched_at": time.time(),
        "five_hour": payload.get("five_hour") if isinstance(payload.get("five_hour"), dict) else None,
        "seven_day": payload.get("seven_day") if isinstance(payload.get("seven_day"), dict) else None,
        "extra_usage": payload.get("extra_usage") if isinstance(payload.get("extra_usage"), dict) else None,
    }
    cpath = _claude_quota_cache_path()
    try:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = cpath.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(cpath)
    except OSError:
        pass


def _trigger_claude_quota_refresh(force: bool = False) -> bool:
    global _CLAUDE_QUOTA_LAST_TRIGGER
    if not _read_claude_oauth_token():
        return False
    now = time.time()
    min_gap = _CLAUDE_QUOTA_FORCE_MIN_INTERVAL_SECS if force else _CLAUDE_QUOTA_MIN_INTERVAL_SECS
    with _CLAUDE_QUOTA_LOCK:
        if now < _CLAUDE_QUOTA_COOLDOWN_UNTIL:
            return False
        if (now - _CLAUDE_QUOTA_LAST_TRIGGER) < min_gap:
            return False
        _CLAUDE_QUOTA_LAST_TRIGGER = now
    t = threading.Thread(target=_fetch_claude_quota_worker, daemon=True)
    t.start()
    return True


def _parse_claude_window(win: Any, now: float) -> Optional[Dict[str, Any]]:
    if not isinstance(win, dict):
        return None
    raw_pct = win.get("utilization_precise")
    if raw_pct is None:
        raw_pct = win.get("utilization")
    try:
        pct = round(max(0.0, min(100.0, float(raw_pct))), 1)
    except (TypeError, ValueError):
        return None
    rts = _parse_iso_ts(win.get("resets_at"))
    rsecs = max(0.0, rts - now) if (rts is not None and rts > now) else None
    return {
        "used_pct": pct,
        "reset_secs": int(rsecs) if rsecs is not None else None,
        "reset_label": _statusline.format_duration(rsecs) if rsecs is not None else "",
    }


def _read_claude_quota_summary() -> Dict[str, Any]:
    now = time.time()
    has_tok = bool(_read_claude_oauth_token())
    out: Dict[str, Any] = {
        "available": has_tok,
        "fetched_at": 0.0,
        "five_hour": None,
        "seven_day": None,
        "extra_usage": None,
    }
    cpath = _claude_quota_cache_path()
    raw: Any = None
    if cpath.is_file():
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            raw = None
    if not isinstance(raw, dict):
        if has_tok:
            _trigger_claude_quota_refresh(force=False)
        return out

    fetched_ts = float(raw.get("fetched_at") or 0.0)
    out["fetched_at"] = fetched_ts
    if has_tok and (fetched_ts <= 0 or (now - fetched_ts) > _CLAUDE_QUOTA_STALE_SECS):
        _trigger_claude_quota_refresh(force=False)

    out["five_hour"] = _parse_claude_window(raw.get("five_hour"), now)
    out["seven_day"] = _parse_claude_window(raw.get("seven_day"), now)

    extra = raw.get("extra_usage")
    if isinstance(extra, dict) and extra.get("is_enabled"):
        try:
            dec = int(extra.get("decimal_places") if extra.get("decimal_places") is not None else 2)
            scale = float(10 ** max(0, dec))
            used_c = float(extra.get("used_credits") or 0.0) / scale
            lim_c = float(extra.get("monthly_limit") or 0.0) / scale
            cur = str(extra.get("currency") or "USD").upper()
            pct_e = round(max(0.0, min(100.0, float(extra.get("utilization") or 0.0))), 1)
            label = f"{cur} {used_c:.2f}/{lim_c:.2f} ({round(pct_e)}%)" if lim_c > 0 else f"{cur} {used_c:.2f}"
            out["extra_usage"] = {
                "enabled": True,
                "used_pct": pct_e,
                "label": label,
            }
        except (TypeError, ValueError):
            pass
    return out


_AGY_REF_DOC_URL = "https://antigravity.google/docs/cli/reference.md"
_SLASH_CACHE_TTL_SEC = 86400.0
_SLASH_CACHE_LOCK = threading.Lock()
_SLASH_MEM_CACHE: Optional[Dict[str, Any]] = None
_SLASH_FETCHING = False

_AGY_SLASH_ZH_DESC: Dict[str, str] = {
    "/compact": "压缩当前对话上下文（可附焦点说明）",
    "/rewind": "回退对话历史到指定节点（终端交互菜单）",
    "/usage": "查询账户额度并刷新状态栏",
    "/plan": "复杂任务先分步规划再执行",
    "/goal": "长程自主目标模式（彻底完成再停）",
    "/model": "切换模型（终端交互菜单）",
    "/effort": "切换思考深度（终端交互菜单）",
    "/context": "查看当前上下文占用可视化面板",
    "/diff": "查看代码变更与提交差异面板",
    "/fork": "从当前对话分叉一个新并行会话",
    "/btw": "后台顺口提问（不打断当前主对话）",
    "/swarm": "拉起多 Agent 协作 Swarm 共享消息板",
    "/swarm board": "全屏打开 Swarm 实时消息板",
    "/grill-me": "通过互动访谈对齐设计决策",
    "/boost": "深度思考、多视角与严格验证",
    "/teamwork": "多 Agent 协作完成大任务",
    "/learn": "把本次经验沉淀为 skill / rule",
    "/schedule": "定时任务或倒计时提醒",
    "/browser": "浏览器检索与网页交互",
    "/config": "打开交互式配置编辑器",
    "/agents": "管理自定义 Agent 与后台子代理",
    "/tasks": "查看后台 Shell 任务与日志",
    "/artifact": "打开 Artifact 审阅面板",
    "/skills": "查看或重载已加载的 Skills",
    "/mcp": "管理 MCP 服务连接",
    "/hooks": "查看已启用的 Hook 脚本",
    "/permissions": "管理命令与工具权限规则",
    "/plugin": "管理插件安装与启停",
    "/resume": "切换或恢复历史对话",
    "/rename": "重命名当前对话标题",
    "/clear": "清空终端并开启新对话",
    "/copy": "复制最近一条回复或 /btw 回答",
    "/thinking": "开关完整思考过程流式展示（on/off）",
    "/changelog": "查看 AGY CLI 版本更新日志",
    "/credits": "查看剩余额度与账单信息",
    "/help": "打开命令与快捷键帮助面板",
    "/add-dir": "将目录添加到当前工作区",
    "/open": "用系统默认编辑器打开指定文件",
    "/projects": "管理本地或云端项目",
    "/remote-control": "开关当前会话的远程控制",
    "/statusline": "自定义底部状态栏",
    "/keybindings": "打开快捷键配置面板",
    "/title": "设置或开关终端窗口标题更新",
    "/feedback": "提交产品反馈",
    "/voice": "语音对话或语音听写输入",
    "/credentials": "管理远程云端密钥凭证",
    "/logout": "退出登录并清除本地凭证",
    "/exit": "关闭当前终端会话",
    "/agy-customizations": "加载自定义规则/Skill/MCP 参考",
    "/antigravity-guide": "查询 Antigravity 官方使用文档",
    "/migrate-agent-settings": "从 Claude/Codex/Cursor 迁移配置",
}

_AGY_OPEN_TERM_CMDS = {
    "/model", "/effort", "/rewind", "/config", "/context", "/diff",
    "/agents", "/tasks", "/artifact", "/skills", "/mcp", "/hooks",
    "/permissions", "/plugin", "/resume", "/changelog", "/statusline",
    "/keybindings", "/help", "/feedback", "/projects", "/swarm board",
}

_AGY_IMMEDIATE_CMDS = {
    "/compact", "/usage", "/clear", "/copy", "/credits", "/fork", "/exit",
}

_AGY_PINNED_ORDER = [
    "/compact", "/rewind", "/usage", "/plan", "/goal", "/model", "/effort",
    "/context", "/diff", "/fork", "/btw", "/swarm", "/grill-me", "/boost",
    "/teamwork", "/learn", "/schedule", "/browser", "/config", "/agents",
    "/tasks", "/artifact", "/skills", "/mcp", "/permissions", "/resume",
    "/rename", "/clear", "/copy", "/thinking", "/changelog", "/help",
]


def _default_agy_slash_commands() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for cmd in _AGY_PINNED_ORDER:
        out.append({
            "cmd": cmd,
            "desc": _AGY_SLASH_ZH_DESC.get(cmd, cmd),
            "immediate": cmd in _AGY_IMMEDIATE_CMDS,
            "openTerm": cmd in _AGY_OPEN_TERM_CMDS,
        })
    return out


def _strip_md_inline(text: str) -> str:
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text or "")
    s = re.sub(r"[`*_~]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_agy_reference_slash_commands(md_text: str) -> List[Dict[str, Any]]:
    """Parse `## Core slash commands` table from official AGY CLI reference.md."""
    m_sec = re.search(r"^##\s+Core slash commands\s*$", md_text, re.M)
    if not m_sec:
        return []
    rest = md_text[m_sec.end():]
    m_next = re.search(r"^##\s+", rest, re.M)
    sec = rest[:m_next.start()] if m_next else rest

    seen: set = set()
    parsed: List[Dict[str, Any]] = []
    for raw_line in sec.splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or line.count("|") < 4:
            continue
        cols = [c.strip() for c in line.strip("|").split("|")]
        if len(cols) < 4:
            continue
        if cols[0].lower() == "command" or set(cols[0].replace(" ", "")) <= {"-", ":"}:
            continue
        purpose_clean = _strip_md_inline(cols[3])
        if "removed from antigravity cli" in purpose_clean.lower():
            continue
        # Extract command token(s) like `/rewind` or `/swarm board`, dropping `<arg>` / `[opt]`
        cmd_raw = _strip_md_inline(cols[0])
        m_cmd = re.match(r"^(/[a-z0-9][a-z0-9-]*(?:\s+[a-z0-9][a-z0-9-]*)?)", cmd_raw, re.I)
        if not m_cmd:
            continue
        cmd = m_cmd.group(1).strip().lower()
        if cmd in seen:
            continue
        seen.add(cmd)
        # Auto-detect interactive overlays/panels from official purpose wording too
        p_low = purpose_clean.lower()
        is_panel = (cmd in _AGY_OPEN_TERM_CMDS) or any(
            kw in p_low for kw in ("interactive ", " panel", " overlay", " picker", " viewer", " editor")
        )
        is_imm = (cmd in _AGY_IMMEDIATE_CMDS) and not is_panel
        desc = _AGY_SLASH_ZH_DESC.get(cmd) or purpose_clean[:90]
        parsed.append({
            "cmd": cmd,
            "desc": desc,
            "immediate": is_imm,
            "openTerm": is_panel,
        })

    if not parsed:
        return []
    # Keep high-frequency commands at the top, followed by remaining official commands in doc order
    rank = {c: i for i, c in enumerate(_AGY_PINNED_ORDER)}
    parsed.sort(key=lambda x: (0, rank[x["cmd"]]) if x["cmd"] in rank else (1, 0))
    return parsed


def _slash_cache_path() -> pathlib.Path:
    return _hub.HUB_DATA_DIR / "slash-commands-cache.json"


def _fetch_agy_slash_commands_live(timeout: float = 6.0) -> Optional[List[Dict[str, Any]]]:
    req = urllib.request.Request(
        _AGY_REF_DOC_URL,
        headers={"User-Agent": "agy-hub/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except Exception:
        return None
    items = _parse_agy_reference_slash_commands(raw)
    if len(items) < 10:
        return None
    payload = {
        "updated_at": time.time(),
        "source_url": _AGY_REF_DOC_URL,
        "agy": items,
    }
    try:
        p = _slash_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass
    with _SLASH_CACHE_LOCK:
        global _SLASH_MEM_CACHE
        _SLASH_MEM_CACHE = payload
    return items


def _refresh_slash_cache_async() -> None:
    global _SLASH_FETCHING
    with _SLASH_CACHE_LOCK:
        if _SLASH_FETCHING:
            return
        _SLASH_FETCHING = True

    def _worker() -> None:
        global _SLASH_FETCHING
        try:
            _fetch_agy_slash_commands_live(timeout=6.0)
        finally:
            with _SLASH_CACHE_LOCK:
                _SLASH_FETCHING = False

    threading.Thread(target=_worker, daemon=True, name="slash-doc-sync").start()


def _get_slash_commands(force_refresh: bool = False) -> Dict[str, Any]:
    global _SLASH_MEM_CACHE
    now = time.time()
    if force_refresh:
        live = _fetch_agy_slash_commands_live(timeout=6.0)
        if live:
            return {"agy": live, "source": "live", "updated_at": time.time()}

    with _SLASH_CACHE_LOCK:
        mem = _SLASH_MEM_CACHE
    if isinstance(mem, dict) and isinstance(mem.get("agy"), list) and mem["agy"]:
        age = now - float(mem.get("updated_at") or 0.0)
        if age >= _SLASH_CACHE_TTL_SEC:
            _refresh_slash_cache_async()
        return {"agy": mem["agy"], "source": "cache", "updated_at": float(mem.get("updated_at") or 0.0)}

    # Try loading from disk cache
    p = _slash_cache_path()
    if p.is_file():
        try:
            disk = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(disk, dict) and isinstance(disk.get("agy"), list) and disk["agy"]:
                with _SLASH_CACHE_LOCK:
                    _SLASH_MEM_CACHE = disk
                age = now - float(disk.get("updated_at") or 0.0)
                if age >= _SLASH_CACHE_TTL_SEC:
                    _refresh_slash_cache_async()
                return {"agy": disk["agy"], "source": "cache", "updated_at": float(disk.get("updated_at") or 0.0)}
        except Exception:
            pass

    # No cache yet: return built-in fallback immediately and warm cache in background
    _refresh_slash_cache_async()
    return {"agy": _default_agy_slash_commands(), "source": "builtin", "updated_at": 0.0}


def _read_quota_summary() -> Dict[str, Any]:
    now = time.time()
    cache = _statusline._read_quota_cache_unlocked(_statusline._quota_cache_path())
    buckets = cache.get("buckets", {}) if isinstance(cache, dict) else {}
    out: Dict[str, Any] = {
        "updated_at": float(cache.get("updated_at") or 0.0),
        "last_usage_refresh_at": float(cache.get("last_usage_refresh_at") or 0.0),
        "buckets": {},
        "ttadk": _read_ttadk_quota_summary(),
        "claude": _read_claude_quota_summary(),
    }
    has_expired = False
    for k, v in buckets.items():
        if not isinstance(v, dict):
            continue
        rts = v.get("reset_ts")
        if isinstance(rts, (int, float)) and rts <= now:
            has_expired = True
            continue
        rsecs = max(0.0, float(rts) - now) if isinstance(rts, (int, float)) else None
        out["buckets"][k] = {
            "used_pct": round(float(v.get("used_pct", 0.0)), 1),
            "reset_secs": int(rsecs) if rsecs is not None else None,
            "reset_label": _statusline.format_duration(rsecs) if rsecs is not None else "",
            "source": v.get("source", ""),
        }
    _statusline._maybe_spawn_bg_refresh(cache, has_expired, now)
    return out


# ---------------------------------------------------------------------------
# Zero-dependency RFC 6455 WebSocket helpers
# ---------------------------------------------------------------------------

def _ws_accept_key(sec_key: str) -> str:
    digest = hashlib.sha1((sec_key.strip() + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _ws_send_frame(sock: socket.socket, payload: bytes, opcode: int = 0x1) -> None:
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    sock.sendall(bytes(header) + payload)


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock: socket.socket) -> Optional[Tuple[int, bytes]]:
    hdr = _recv_exact(sock, 2)
    if hdr is None:
        return None
    b1, b2 = hdr[0], hdr[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        ext = _recv_exact(sock, 2)
        if ext is None:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _recv_exact(sock, 8)
        if ext is None:
            return None
        length = struct.unpack("!Q", ext)[0]
    if length > 4 * 1024 * 1024:
        return None
    mask_key = _recv_exact(sock, 4) if masked else None
    if masked and mask_key is None:
        return None
    payload = _recv_exact(sock, length) if length > 0 else b""
    if payload is None:
        return None
    if masked and mask_key is not None and payload:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def _set_pty_winsize(fd: int, cols: int, rows: int) -> None:
    c = max(20, min(400, int(cols)))
    r = max(5, min(200, int(rows)))
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))
    except OSError:
        pass


def _bridge_ws_pty(sock: socket.socket, conv_id: str, session: str, cols: int, rows: int) -> None:
    conv = _find_conv_by_id(conv_id, session)
    csess = None if conv else _find_claude_session(conv_id, force=True)
    if not conv and not csess:
        _ws_send_frame(sock, b"\r\n[AGY Hub] Session not found.\r\n")
        return

    grouped = ""
    win_id = ""
    if csess:
        if csess.get("is_resident"):
            _ws_send_frame(sock, b"\r\n[AGY Hub] Interactive resident Claude session cannot attach terminal here. Use Chat view.\r\n")
            return
        claude_bin = shutil.which("claude")
        if not claude_bin:
            _ws_send_frame(sock, b"\r\n[AGY Hub] claude CLI not found.\r\n")
            return
        spawn_cmd = [claude_bin, "attach", csess["claude_bg_id"]]
    else:
        assert conv is not None
        if conv.resident_info:
            _ws_send_frame(sock, b"\r\n[AGY Hub] Headless resident session does not support interactive terminal. Use Chat mode.\r\n")
            return

        win_id = _ensure_conv_tmux_window(conv, session) or ""
        if not win_id:
            _ws_send_frame(sock, b"\r\n[AGY Hub] Failed to open tmux window.\r\n")
            return

        # Create an isolated grouped tmux session so this browser tab never steals focus from other clients
        grouped = f"{session}-web-{os.getpid()}-{random.randint(1000, 9999)}"
        try:
            subprocess.run(
                ["tmux", "new-session", "-d", "-t", session, "-s", grouped],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                timeout=3.0,
                check=True,
            )
            subprocess.run(
                ["tmux", "set-option", "-t", grouped, "status", "off"],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                ["tmux", "select-window", "-t", f"{grouped}:{win_id}"],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
        except (subprocess.SubprocessError, FileNotFoundError):
            _ws_send_frame(sock, b"\r\n[AGY Hub] Failed to create grouped tmux session.\r\n")
            return
        spawn_cmd = ["tmux", "attach-session", "-t", grouped]

    master_fd, slave_fd = pty.openpty()
    _set_pty_winsize(slave_fd, cols, rows)
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env.pop("TMUX", None)

    proc: Optional[subprocess.Popen[bytes]] = None
    try:
        proc = subprocess.Popen(
            spawn_cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1

        # Nudge agy statusline redraw on initial attach
        if win_id:
            _hub._nudge_window_redraw(win_id)

        sock.settimeout(10.0)
        last_rx = time.time()
        last_ping = last_rx
        while True:
            if proc.poll() is not None:
                break
            try:
                rlist, _, _ = select.select([sock, master_fd], [], [], 1.0)
            except (OSError, ValueError):
                break

            now_ws = time.time()
            if not rlist:
                if (now_ws - last_rx) >= 50.0:
                    break
                if (now_ws - last_ping) >= 20.0:
                    try:
                        _ws_send_frame(sock, b"hb", opcode=0x9)
                        last_ping = now_ws
                    except OSError:
                        break
                continue

            if master_fd in rlist:
                try:
                    data = os.read(master_fd, 16384)
                except OSError:
                    break
                if not data:
                    break
                try:
                    _ws_send_frame(sock, data, opcode=0x2)
                except OSError:
                    break

            if sock in rlist:
                try:
                    frame = _ws_read_frame(sock)
                except OSError:
                    break
                if frame is None:
                    break
                last_rx = time.time()
                opcode, payload = frame
                if opcode == 0x8:  # Close
                    try:
                        _ws_send_frame(sock, b"", opcode=0x8)
                    except OSError:
                        pass
                    break
                elif opcode == 0x9:  # Ping
                    try:
                        _ws_send_frame(sock, payload, opcode=0xA)
                    except OSError:
                        pass
                elif opcode == 0xA:  # Pong
                    continue
                elif opcode in (0x1, 0x2):
                    if opcode == 0x1 and payload.startswith(b'{"type":"resize"'):
                        try:
                            ctrl = json.loads(payload.decode("utf-8"))
                            if isinstance(ctrl, dict) and ctrl.get("type") == "resize":
                                _set_pty_winsize(master_fd, int(ctrl.get("cols", 120)), int(ctrl.get("rows", 36)))
                                continue
                        except Exception:
                            pass
                    try:
                        os.write(master_fd, payload)
                    except OSError:
                        break
    finally:
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if grouped:
            subprocess.run(
                ["tmux", "kill-session", "-t", grouped],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------

def _cleanup_orphan_web_tmux_sessions() -> None:
    """Kill stale `*-web-<pid>-*` grouped tmux sessions whose owner PID no longer exists."""
    try:
        out = subprocess.check_output(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3.0,
        )
    except Exception:
        return
    pat = re.compile(r"-web-(\d+)-\d+$")
    for name in out.splitlines():
        name = name.strip()
        m = pat.search(name)
        if not m:
            continue
        pid = int(m.group(1))
        if pid == os.getpid():
            continue
        alive = True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
        if not alive:
            subprocess.run(["tmux", "kill-session", "-t", name], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=2.0)


class AgyHubWebServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], tmux_session: str, default_cwd: str):
        super().__init__(server_address, AgyHubWebHandler)
        self.tmux_session = tmux_session
        threading.Thread(target=_cleanup_orphan_web_tmux_sessions, daemon=True).start()
        self.default_cwd = default_cwd
        threading.Thread(
            target=_attention_watchdog_loop,
            args=(tmux_session,),
            daemon=True,
        ).start()


class AgyHubWebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Quiet normal polling logs; only log errors if needed
        pass

    def _accepts_gzip(self) -> bool:
        ae = self.headers.get("Accept-Encoding") or ""
        return "gzip" in ae.lower()

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        use_gz = len(body) >= 512 and self._accepts_gzip()
        payload = gzip.compress(body, compresslevel=5) if use_gz else body
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        cache_control: str = "no-store",
        etag: Optional[str] = None,
        gz_body: Optional[bytes] = None,
    ) -> None:
        if etag:
            inm = (self.headers.get("If-None-Match") or "").strip()
            if inm and (inm == etag or etag in [x.strip() for x in inm.split(",")]):
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache_control)
                self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                return
        use_gz = False
        payload = body
        if self._accepts_gzip() and len(body) >= 512 and _is_compressible(content_type):
            payload = gz_body if gz_body is not None else gzip.compress(body, compresslevel=5)
            use_gz = True
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(payload)

    def _send_static_file(self, fpath: pathlib.Path, content_type: str, cache_control: str) -> None:
        raw, gz, etag = _load_static_cached(fpath, content_type)
        self._send_bytes(raw, content_type, cache_control=cache_control, etag=etag, gz_body=gz)

    def _send_file_range(
        self,
        fpath: pathlib.Path,
        content_type: str,
        cache_control: str = "private, max-age=300",
        head_only: bool = False,
        download: bool = False,
    ) -> None:
        """Stream a local file with HTTP Range (206 Partial Content) support for video seeking."""
        try:
            file_size = fpath.stat().st_size
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        range_hdr = (self.headers.get("Range") or "").strip()
        start = 0
        end = max(0, file_size - 1)
        status = 200
        if range_hdr and file_size > 0:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr)
            if not m or (not m.group(1) and not m.group(2)):
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            s_str, e_str = m.group(1), m.group(2)
            if not s_str:
                suffix = int(e_str)
                if suffix <= 0:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start = max(0, file_size - suffix)
                end = file_size - 1
            else:
                start = int(s_str)
                end = int(e_str) if e_str else file_size - 1
                if start >= file_size or end < start:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, file_size - 1)
            status = 206

        length = (end - start + 1) if file_size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache_control)
        disp = "attachment" if download else "inline"
        fname = fpath.name or "media.mp4"
        ascii_name = re.sub(r'[^A-Za-z0-9._-]+', '_', fname).strip('_') or "media.mp4"
        utf8_name = urllib.parse.quote(fname, safe="")
        self.send_header("Content-Disposition", f'{disp}; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}')
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()
        if head_only or length <= 0:
            return
        try:
            with fpath.open("rb") as fh:
                if start > 0:
                    fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _serve_local_media(self, qs: Dict[str, List[str]], head_only: bool = False) -> None:
        raw_p = urllib.parse.unquote((qs.get("path") or [""])[0] or "").strip()
        if raw_p.startswith("file://"):
            raw_p = urllib.parse.unquote(urllib.parse.urlsplit(raw_p).path)
        if not raw_p or not raw_p.startswith("/"):
            self.send_error(HTTPStatus.BAD_REQUEST, "invalid media path")
            return
        try:
            fpath = pathlib.Path(raw_p).resolve()
        except Exception:
            self.send_error(HTTPStatus.BAD_REQUEST, "invalid media path")
            return
        home_dir = pathlib.Path.home().resolve()
        server: AgyHubWebServer = self.server  # type: ignore[assignment]
        allowed_roots = [
            (home_dir / "workspace").resolve(),
            (home_dir / "Downloads").resolve(),
            (home_dir / "Desktop").resolve(),
            (home_dir / "Movies").resolve(),
            (home_dir / "Pictures").resolve(),
            (home_dir / "Documents").resolve(),
            pathlib.Path("/tmp").resolve(),
            (home_dir / ".gemini").resolve(),
            (home_dir / ".claude").resolve(),
            (home_dir / ".codex").resolve(),
            (home_dir / ".agents").resolve(),
            _hub.HUB_DATA_DIR.resolve(),
        ]
        if getattr(server, "default_cwd", ""):
            try:
                allowed_roots.append(pathlib.Path(server.default_cwd).resolve())
            except Exception:
                pass
        if not any(fpath == r or r in fpath.parents for r in allowed_roots):
            self.send_error(HTTPStatus.FORBIDDEN, "path outside allowed roots")
            return
        ext_map = {
            ".mp4": "video/mp4",
            ".m4v": "video/mp4",
            ".webm": "video/webm",
            ".mov": "video/quicktime",
            ".ogv": "video/ogg",
            ".mkv": "video/x-matroska",
        }
        ctype = ext_map.get(fpath.suffix.lower())
        if not ctype:
            self.send_error(HTTPStatus.FORBIDDEN, "unsupported media type")
            return
        if not fpath.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "media not found")
            return
        try:
            if fpath.stat().st_size > 500 * 1024 * 1024:
                self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "media too large")
                return
        except OSError:
            self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "failed to stat media")
            return
        want_dl = str((qs.get("download") or [""])[0] or "").strip().lower() in ("1", "true", "yes")
        self._send_file_range(
            fpath,
            ctype,
            cache_control="private, max-age=300",
            head_only=head_only,
            download=want_dl,
        )

    def do_HEAD(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if not self._require_web_auth("HEAD", path):
            return
        if path == "/api/local-media":
            self._serve_local_media(qs, head_only=True)
            return
        if path.startswith("/api/uploads/"):
            rel = urllib.parse.unquote(path[len("/api/uploads/"):]).lstrip("/")
            try:
                target = (UPLOAD_ROOT_DIR / rel).resolve()
                root = UPLOAD_ROOT_DIR.resolve()
                if not str(target).startswith(str(root) + os.sep) or not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                ext = target.suffix.lower()
                ctype = {
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".webp": "image/webp",
                    ".gif": "image/gif",
                    ".pdf": "application/pdf",
                    ".mp4": "video/mp4",
                    ".m4v": "video/mp4",
                    ".webm": "video/webm",
                    ".mov": "video/quicktime",
                    ".ogv": "video/ogg",
                    ".mkv": "video/x-matroska",
                }.get(ext, "application/octet-stream")
                self._send_file_range(target, ctype, cache_control="public, max-age=3600", head_only=True)
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)

    def _read_json_body(self, max_bytes: int = 2 * 1024 * 1024) -> Dict[str, Any]:
        pre = getattr(self, "_prefetched_body", None)
        if pre is not None:
            self._prefetched_body = None
            return pre
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0 or length > max_bytes:
            return {}
        raw = self.rfile.read(length)
        if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _handle_node_routes(self, method: str, parsed: urllib.parse.SplitResult) -> bool:
        """Multi-node relay endpoints and transparent forwarding of `<node>:<conv_id>` requests. True if handled."""
        path = parsed.path
        if not (path.startswith("/api/node") or path.startswith("/api/sessions") or path == "/api/caffeinate" or path.startswith("/api/tools/")):
            return False

        # --- local host dev CLI tools sync (abox-cli / bytedcli / briccli) ---
        if path == "/api/tools/status" and method == "GET":
            self._send_json(get_tools_sync_status())
            return True
        if path == "/api/tools/install" and method == "POST":
            body = self._read_json_body()
            only = body.get("only") if isinstance(body.get("only"), list) else None
            st, res = start_tools_sync(only)
            self._send_json(res, status=st)
            return True

        # --- local host caffeinate (executed on macOS edge node or local macOS Hub) ---
        if path == "/api/caffeinate":
            if method == "GET":
                self._send_json(get_caffeinate_status())
                return True
            if method == "POST":
                body = self._read_json_body()
                st, res = control_caffeinate(str(body.get("action") or "toggle"), int(body.get("duration_s", 7200)))
                self._send_json(res, status=st)
                return True

        # --- edge node <-> Hub channel (authenticated by per-node token on top of the gateway) ---
        if path in ("/api/node/register", "/api/node/poll", "/api/node/reply", "/api/node/snapshot"):
            node_id = (self.headers.get("X-Hub-Node-Id") or "").strip()
            if not _RELAY.auth(node_id, (self.headers.get("X-Hub-Node-Token") or "").strip()):
                self._send_json({"ok": False, "error": "node_unauthorized"}, status=403)
                return True
            if path == "/api/node/poll":
                qs = urllib.parse.parse_qs(parsed.query)
                wait = float((qs.get("wait") or [str(_relay.POLL_WAIT_S)])[0] or _relay.POLL_WAIT_S)
                items, resync = _RELAY.poll(node_id, wait)
                self._send_json({"ok": True, "requests": items, "resync": resync})
                return True
            body = self._read_json_body(max_bytes=64 * 1024 * 1024)
            if path == "/api/node/register":
                info = body.get("info") if isinstance(body.get("info"), dict) else {}
                _RELAY.register(node_id, info)
                self._send_json({"ok": True, "hub_version": _relay.bundle_version()})
            elif path == "/api/node/snapshot":
                sessions = body.get("sessions") if isinstance(body.get("sessions"), list) else []
                caff = body.get("caffeinate") if isinstance(body.get("caffeinate"), dict) else None
                _RELAY.snapshot(node_id, sessions, caffeinate=caff)
                self._send_json({"ok": True})
            else:
                _RELAY.reply(node_id, str(body.get("rid") or ""), int(body.get("status") or 502), body.get("body"),
                             exec_ms=float(body.get("exec_ms") or 0))
                self._send_json({"ok": True})
            return True

        # --- node bootstrap assets (fetched by the Mac install script through the gateway) ---
        if method == "GET" and path == "/api/node/bundle.tar.gz":
            self._send_bytes(_relay.build_bundle(), "application/gzip")
            return True
        if method == "GET" and path == "/api/node/version":
            self._send_json({"ok": True, "version": _relay.bundle_version()})
            return True
        if method == "GET" and path == "/api/node/install.sh":
            script = (_THIS_DIR / "node_install.sh").read_text(encoding="utf-8")
            self._send_bytes(script.encode("utf-8"), "text/x-shellscript; charset=utf-8")
            return True

        # --- node management (browser / CLI on the Hub) ---
        if method == "GET" and path == "/api/nodes":
            self._send_json({"ok": True, "nodes": _RELAY.list_nodes(), "local_node": _NODE_MODE["node_id"] or _relay.LOCAL_NODE_ID})
            return True
        if method == "POST" and path in ("/api/nodes/add", "/api/nodes/remove", "/api/nodes/rename"):
            body = self._read_json_body()
            node_id = str(body.get("node_id") or "").strip().lower()
            if path.endswith("/remove"):
                self._send_json({"ok": _RELAY.remove(node_id), "nodes": _RELAY.list_nodes()})
                return True
            if path.endswith("/rename"):
                ok = _RELAY.rename(node_id, str(body.get("label") or "").strip())
                self._send_json({"ok": ok, "nodes": _RELAY.list_nodes()}, status=200 if ok else 400)
                return True
            try:
                token = _RELAY.add(node_id, str(body.get("label") or "").strip())
            except ValueError as e:
                self._send_json({"ok": False, "error": "invalid_node_id", "detail": str(e)}, status=400)
                return True
            self._send_json({"ok": True, "node_id": node_id, "node_token": token, "nodes": _RELAY.list_nodes()})
            return True

        m_caff = re.fullmatch(r"/api/nodes/([^/]+)/caffeinate", path)
        if m_caff and method in ("GET", "POST"):
            node_id = urllib.parse.unquote(m_caff.group(1)).strip().lower()
            body = self._read_json_body() if method == "POST" else None
            st, res = _RELAY.call(node_id, method, "/api/caffeinate", body, timeout=15)
            if st == 200 and isinstance(res, dict) and res.get("ok"):
                _RELAY.set_caffeinate(node_id, res)
            self._send_json(res if isinstance(res, dict) else {"ok": False, "detail": str(res)}, status=st)
            return True

        m_tools = re.fullmatch(r"/api/nodes/([^/]+)/tools/(status|install)", path)
        if m_tools and method in ("GET", "POST"):
            node_id = urllib.parse.unquote(m_tools.group(1)).strip().lower()
            sub = m_tools.group(2)
            body = self._read_json_body() if method == "POST" else None
            if node_id in ("abox", _relay.LOCAL_NODE_ID):
                if sub == "status":
                    self._send_json(get_tools_sync_status())
                else:
                    only = body.get("only") if isinstance(body, dict) and isinstance(body.get("only"), list) else None
                    st, res = start_tools_sync(only)
                    self._send_json(res, status=st)
                return True
            st, res = _RELAY.call(node_id, method, f"/api/tools/{sub}", body, timeout=20)
            self._send_json(res if isinstance(res, dict) else {"ok": False, "detail": str(res)}, status=st)
            return True

        # --- cross-node messaging: deliver on this machine / route to the right machine ---
        if method == "POST" and path == "/api/node/deliver":
            body = self._read_json_body()
            status, res = _deliver_local_message(
                str(body.get("target") or ""), str(body.get("text") or ""), bool(body.get("wake")), str(body.get("from") or "")
            )
            self._send_json(res, status=status)
            return True
        if method == "POST" and path == "/api/node/xsend":
            body = self._read_json_body()
            node_id, local_target = _relay.split_ns_id(str(body.get("to") or ""))
            fwd = {"target": local_target, "text": body.get("text") or "", "wake": bool(body.get("wake")), "from": body.get("from") or ""}
            if node_id:
                status, res = _RELAY.call(node_id, "POST", "/api/node/deliver", fwd, timeout=70)
            else:
                status, res = _deliver_local_message(fwd["target"], fwd["text"], fwd["wake"], fwd["from"])
            self._send_json(res if isinstance(res, dict) else {"ok": False, "detail": str(res)}, status=status)
            return True
        if method == "GET" and path == "/api/node/sessions":
            server: AgyHubWebServer = self.server  # type: ignore[assignment]
            local = [] if _NODE_MODE["enabled"] else [
                {"conv_id": f"{_relay.LOCAL_NODE_ID}:{r['conversation_id']}", "short_id": r.get("short_id"), "engine": r.get("engine"),
                 "title": r.get("title"), "status": r.get("status"), "workspace": r.get("workspace")}
                for r in _hub.list_communicable_sessions(server.tmux_session)
            ]
            self._send_json({"ok": True, "sessions": local + _RELAY.merged_sessions(), "nodes": _RELAY.list_nodes()})
            return True

        # --- transparent forwarding of per-session APIs to the owning node ---
        m = re.fullmatch(r"/api/sessions/([^/]+)(/.*)?", path)
        target_node, local_path = "", ""
        if m:
            node_id, local_id = _relay.split_ns_id(urllib.parse.unquote(m.group(1)))
            if node_id:
                target_node = node_id
                local_path = "/api/sessions/" + urllib.parse.quote(local_id, safe="") + (m.group(2) or "")
        body: Any = None
        if method == "POST" and path == "/api/sessions/new":
            body = self._read_json_body()
            node_id = str(body.pop("node", "") or "").strip()
            if node_id and node_id != _relay.LOCAL_NODE_ID:
                target_node, local_path = node_id, path
            else:
                self._prefetched_body = body  # local launch continues in do_POST
                return False
        if not target_node:
            return False
        if method == "POST" and body is None:
            body = self._read_json_body(max_bytes=64 * 1024 * 1024)
        if parsed.query:
            local_path += "?" + parsed.query
        status, res = _RELAY.call(target_node, method, local_path, body)
        if isinstance(res, dict):
            res = _relay.prefix_ids(res, target_node)
            if isinstance(res.get("session"), dict):
                res["session"]["node"] = target_node
            if m and res.get("new_conv_id"):
                old_ns_id = urllib.parse.unquote(m.group(1))
                new_ns_id = str(res["new_conv_id"])
                if new_ns_id and new_ns_id != old_ns_id:
                    try:
                        _migrate_session_project(old_ns_id, new_ns_id)
                    except Exception:
                        pass
                    if isinstance(res.get("session"), dict) and not res["session"].get("project"):
                        res["session"]["project"] = _load_session_projects()["assignments"].get(new_ns_id, "")
        self._send_json(res if res is not None else {"ok": False, "error": "empty_reply"}, status=status)
        return True

    def _client_ip(self) -> str:
        try:
            return str(self.client_address[0] or "")
        except Exception:
            return ""

    def _is_local_direct_client(self) -> bool:
        ip = self._client_ip()
        if ip not in _LOOPBACK_IPS:
            return False
        # Do not exempt loopback if forwarded by a reverse proxy
        if self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP"):
            return False
        return True

    def _require_web_auth(self, method: str, path: str) -> bool:
        """Enforce optional LAN password auth. Returns True if request is authorized."""
        cfg = _load_web_auth_cfg()
        if not cfg:
            return True
        if cfg.get("allow_localhost", True) and self._is_local_direct_client():
            return True
        # Auth endpoints & node relay channel (has its own X-Hub-Node-Token)
        if path in ("/api/auth/login", "/api/auth/logout") or path.startswith("/api/node/"):
            return True
        if _verify_auth_cookie(self.headers.get("Cookie", ""), cfg):
            return True
        # Optional header-based auth for programmatic clients
        hdr_pw = (self.headers.get("X-Agy-Hub-Password") or "").strip()
        if hdr_pw and _verify_web_password(hdr_pw, cfg):
            return True
        # Unauthorized: render login HTML for browser page loads, 401 JSON for API/WS
        if method == "GET" and not path.startswith("/api/") and not path.endswith("/ws/term") and path != "/ws/term":
            data = _AUTH_LOGIN_HTML.encode("utf-8")
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return False
        self._send_json({"ok": False, "error": "auth_required", "detail": "需要密码登录"}, status=401)
        return False

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        server: AgyHubWebServer = self.server  # type: ignore[assignment]

        if not self._require_web_auth("GET", path):
            return

        # WebSocket upgrade for live PTY terminal
        if path.endswith("/ws/term") or path == "/ws/term":
            if (self.headers.get("Upgrade") or "").lower() != "websocket":
                self._send_json({"ok": False, "error": "websocket_required"}, status=426)
                return
            sec_key = self.headers.get("Sec-WebSocket-Key", "")
            if not sec_key:
                self._send_json({"ok": False, "error": "missing_ws_key"}, status=400)
                return
            conv_id = (qs.get("id") or [""])[0].strip()
            if _relay.split_ns_id(conv_id)[0]:
                self._send_json({"ok": False, "error": "remote_term_unsupported", "detail": "远程节点会话暂不支持实时终端"}, status=501)
                return
            cols = int((qs.get("cols") or ["120"])[0] or 120)
            rows = int((qs.get("rows") or ["36"])[0] or 36)

            accept = _ws_accept_key(sec_key)
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
            self.connection.sendall(resp)
            self.close_connection = True
            _bridge_ws_pty(self.connection, conv_id, server.tmux_session, cols, rows)
            return

        if self._handle_node_routes("GET", parsed):
            return

        # Uploaded preview assets (only within UPLOAD_ROOT_DIR)
        if path.startswith("/api/uploads/"):
            rel = urllib.parse.unquote(path[len("/api/uploads/"):]).lstrip("/")
            try:
                target = (UPLOAD_ROOT_DIR / rel).resolve()
                root = UPLOAD_ROOT_DIR.resolve()
                if not str(target).startswith(str(root) + os.sep) or not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                ext = target.suffix.lower()
                ctype = {
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".webp": "image/webp",
                    ".gif": "image/gif",
                    ".pdf": "application/pdf",
                    ".mp4": "video/mp4",
                    ".m4v": "video/mp4",
                    ".webm": "video/webm",
                    ".mov": "video/quicktime",
                    ".ogv": "video/ogg",
                    ".mkv": "video/x-matroska",
                }.get(ext, "application/octet-stream")
                if ctype.startswith("video/"):
                    self._send_file_range(target, ctype, cache_control="public, max-age=3600")
                else:
                    self._send_bytes(target.read_bytes(), ctype, cache_control="public, max-age=3600")
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND)
            return

        # PWA manifest & Service Worker (for iOS 16.4+ / Chrome Web Push)
        if path == "/manifest.webmanifest" or path.endswith("/manifest.webmanifest"):
            raw = json.dumps(_PWA_MANIFEST, ensure_ascii=False).encode("utf-8")
            self._send_bytes(raw, "application/manifest+json; charset=utf-8", cache_control="no-cache")
            return

        if path == "/sw.js" or path.endswith("/sw.js"):
            self._send_bytes(
                _PWA_SW_JS.encode("utf-8"),
                "application/javascript; charset=utf-8",
                cache_control="no-cache, no-store, must-revalidate",
            )
            return

        if path == "/api/push/status":
            try:
                st = _WEBPUSH_STORE.get_status()
                self._send_json({"ok": True, **st})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if path == "/api/auto-compact":
            try:
                self._send_json({"ok": True, **_get_auto_compact_status()})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        # Root favicon / apple-touch-icon shortcuts
        if path in ("/favicon.svg", "/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            fname = "favicon.svg" if path.endswith(".svg") else "apple-touch-icon.png"
            fpath = WEB_VENDOR_DIR / fname
            if fpath.is_file():
                ctype = "image/svg+xml" if fname.endswith(".svg") else "image/png"
                self._send_static_file(fpath, ctype, cache_control="public, max-age=86400")
                return

        # Static vendor assets (xterm.js, katex, css, fonts, icons)
        if "/vendor/" in path:
            rel_v = path.split("/vendor/", 1)[1].lstrip("/")
            if not rel_v or ".." in rel_v.split("/"):
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            fpath = (WEB_VENDOR_DIR / rel_v).resolve()
            if not str(fpath).startswith(str(WEB_VENDOR_DIR.resolve())) or not fpath.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            fname = fpath.name
            if fname.endswith(".css"):
                ctype = "text/css; charset=utf-8"
            elif fname.endswith(".svg"):
                ctype = "image/svg+xml"
            elif fname.endswith(".png"):
                ctype = "image/png"
            elif fname.endswith(".ico"):
                ctype = "image/x-icon"
            elif fname.endswith(".woff2"):
                ctype = "font/woff2"
            elif fname.endswith(".woff"):
                ctype = "font/woff"
            elif fname.endswith(".ttf"):
                ctype = "font/ttf"
            else:
                ctype = "application/javascript; charset=utf-8"
            self._send_static_file(fpath, ctype, cache_control="public, max-age=86400")
            return

        # Main SPA HTML (mtime-checked ETag cache: instant 304 when unchanged, hot-reloads on edit)
        if path in ("/", "/index.html"):
            if not WEB_UI_PATH.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "web_ui.html missing")
                return
            self._send_static_file(WEB_UI_PATH, "text/html; charset=utf-8", cache_control="no-cache")
            return

        # REST API
        if path == "/api/local-media":
            self._serve_local_media(qs, head_only=False)
            return

        if path == "/api/local-image":
            raw_p = urllib.parse.unquote((qs.get("path") or [""])[0] or "").strip()
            if raw_p.startswith("file://"):
                raw_p = urllib.parse.unquote(urllib.parse.urlsplit(raw_p).path)
            if not raw_p or not raw_p.startswith("/"):
                self.send_error(HTTPStatus.BAD_REQUEST, "invalid image path")
                return
            try:
                fpath = pathlib.Path(raw_p).resolve()
            except Exception:
                self.send_error(HTTPStatus.BAD_REQUEST, "invalid image path")
                return
            home_dir = pathlib.Path.home().resolve()
            allowed_roots = [
                (home_dir / "workspace").resolve(),
                (home_dir / "Downloads").resolve(),
                (home_dir / "Desktop").resolve(),
                (home_dir / "Movies").resolve(),
                (home_dir / "Pictures").resolve(),
                (home_dir / "Documents").resolve(),
                pathlib.Path("/tmp").resolve(),
                (home_dir / ".gemini").resolve(),
                (home_dir / ".claude").resolve(),
                (home_dir / ".codex").resolve(),
                (home_dir / ".agents").resolve(),
                _hub.HUB_DATA_DIR.resolve(),
            ]
            if getattr(server, "default_cwd", ""):
                try:
                    allowed_roots.append(pathlib.Path(server.default_cwd).resolve())
                except Exception:
                    pass
            if not any(fpath == r or r in fpath.parents for r in allowed_roots):
                self.send_error(HTTPStatus.FORBIDDEN, "path outside allowed roots")
                return
            ext_map = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".gif": "image/gif",
                ".svg": "image/svg+xml",
                ".bmp": "image/bmp",
            }
            ctype = ext_map.get(fpath.suffix.lower())
            if not ctype:
                self.send_error(HTTPStatus.FORBIDDEN, "unsupported image type")
                return
            if not fpath.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "image not found")
                return
            try:
                if fpath.stat().st_size > 25 * 1024 * 1024:
                    self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "image too large")
                    return
                self._send_bytes(fpath.read_bytes(), ctype, cache_control="private, max-age=300")
            except OSError:
                self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "failed to read image")
            return

        if path == "/api/meta":
            refresh_models = (qs.get("refresh_models") or ["0"])[0] in ("1", "true", "yes")
            llmgw_sources = _hub.available_llmgw_sources()
            llmgw_app = _hub.available_llmgw_app()
            agy_models = _hub.list_agy_models_live(force=refresh_models)
            if not agy_models:
                agy_models = [
                    {"id": "gemini-4-neon", "label": "Gemini 4 Neon", "desc": "个人额度 · 默认推荐", "efforts": ["low", "medium", "high", "xhigh"]},
                    {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon", "desc": "个人额度 · 重型旗舰", "efforts": ["low", "medium", "high"]},
                    {"id": "gemini-helium", "label": "Gemini Helium", "desc": "个人额度 · 新高速主力", "efforts": ["low", "medium", "high", "xhigh"]},
                    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "desc": "个人额度 · 3P 旗舰", "efforts": ["low", "medium", "high"]},
                ]
            if llmgw_sources:
                src_labels = " / ".join(s["label"] for s in llmgw_sources)
                agy_models.append(
                    {
                        "id": "llmgw:neon",
                        "label": "Gemini 4 Neon",
                        "desc": f"公司额度 · {src_labels}",
                        "llmgw_app": llmgw_sources[0]["id"],
                        "is_llmgw": True,
                        "efforts": ["low", "medium", "high", "xhigh"],
                    }
                )
            self._send_json({
                "ok": True,
                "default_cwd": server.default_cwd,
                "tmux_session": server.tmux_session,
                "hostname": socket.gethostname(),
                "nodes": _RELAY.list_nodes(),
                "quick_actions": _load_quick_actions(),
                "llmgw_app": llmgw_app,
                "llmgw_sources": llmgw_sources,
                "models": {
                    "agy": agy_models,
                    "codex": [
                        {"id": "gemini", "label": "Gemini 4 Neon (LLMBox)", "desc": "公司企业额度 · 默认 medium"},
                        {"id": "llmbox-hydrogen", "label": "Gemini 4 Hydrogen (LLMBox)", "desc": "公司企业额度"},
                        {"id": "6.1-sol", "label": "GPT 6.1 Sol (LLMBox)", "desc": "公司企业额度 · 默认 medium"},
                        {"id": "6.2-sol", "label": "GPT 6.2 Sol (LLMBox)", "desc": "公司企业额度 · 默认 medium"},
                        {"id": "terra", "label": "GPT 5.6 Terra (LLMBox)", "desc": "公司企业额度"},
                    ],
                    "claude": [
                        {"id": "claude-fable-5-2", "label": "Claude Fable 5.2", "desc": "最高旗舰 · 深度推理"},
                        {"id": "claude-opus-5-6", "label": "Claude Opus 5.6", "desc": "最新主力旗舰 · 强综合能力"},
                        {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "desc": "主力旗舰 · 稳定版本"},
                        {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "desc": "均衡主力 · 日常高效"},
                        {"id": "claude-opus-5", "label": "Claude Opus 5", "desc": "经典版本 · 更多模型"},
                        {"id": "claude-sonnet-5", "label": "Claude Sonnet 5", "desc": "经典版本 · 更多模型"},
                    ],
                },
            })
            return

        if path == "/api/quota":
            self._send_json({"ok": True, **_read_quota_summary()})
            return

        if path == "/api/slash-commands":
            force = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            self._send_json({"ok": True, **_get_slash_commands(force_refresh=force)})
            return

        if path == "/api/sessions":
            all_ws = (qs.get("all_workspaces") or ["1"])[0] in ("1", "true", "yes")
            show_arch = (qs.get("show_archived") or ["0"])[0] in ("1", "true", "yes")
            cache_k = (all_ws, show_arch)
            need_build = False
            build_gen = 0
            items: List[Dict[str, Any]] = []
            with _SESSIONS_RESP_LOCK:
                now_s = time.time()
                cached_resp = _SESSIONS_RESP_CACHE.get(cache_k)
                if cached_resp and (now_s - cached_resp[0]) < 3.5:
                    items = cached_resp[1]
                elif cache_k in _SESSIONS_RESP_BUILDING and cached_resp:
                    # Single-flight: return stale snapshot immediately instead of blocking behind another builder
                    items = cached_resp[1]
                else:
                    need_build = True
                    build_gen = _SESSIONS_RESP_GEN
                    _SESSIONS_RESP_BUILDING.add(cache_k)
            if need_build:
                try:
                    convs = _hub.load_conversations(server.tmux_session)
                    built: List[Dict[str, Any]] = []
                    cwd_norm = os.path.normpath(server.default_cwd)
                    for c in convs:
                        if not show_arch and c.archived and not c.resident_info:
                            continue
                        if (
                            not show_arch
                            and c.step_count == 0
                            and not c.tmux_window_id
                            and not c.is_open_lock
                            and not c.conv_id.startswith("pending-")
                            and not c.resident_info
                            and not c.pinned
                        ):
                            continue
                        if not all_ws and not c.resident_info and c.workspace:
                            if os.path.normpath(c.workspace) != cwd_norm:
                                continue
                        built.append(_serialize_conv(c))
                    for cs in _load_claude_sessions():
                        if not show_arch and cs.get("archived") and not cs.get("is_resident"):
                            continue
                        if not all_ws and not cs.get("is_resident") and cs.get("workspace"):
                            if os.path.normpath(cs["workspace"]) != cwd_norm:
                                continue
                        built.append(cs)
                    items = built
                    with _SESSIONS_RESP_LOCK:
                        if _SESSIONS_RESP_GEN == build_gen:
                            _SESSIONS_RESP_CACHE[cache_k] = (time.time(), built)
                finally:
                    with _SESSIONS_RESP_LOCK:
                        _SESSIONS_RESP_BUILDING.discard(cache_k)
            items = items + _RELAY.merged_sessions()
            proj_data = _load_session_projects()
            proj_assigns = proj_data["assignments"]
            read_state = _load_read_state()
            enriched_items = []
            for it in items:
                is_unread, manual_unread, read_at, is_muted = _compute_session_unread(it, read_state)
                enriched_items.append({
                    **it,
                    "project": proj_assigns.get(it.get("conv_id", ""), ""),
                    "unread": is_unread,
                    "manual_unread": manual_unread,
                    "read_at": read_at,
                    "muted": is_muted,
                })
            items = enriched_items
            try:
                push_since = int((qs.get("push_since") or ["0"])[0] or "0")
            except ValueError:
                push_since = 0
            push_seq, push_events = _get_push_events_since(push_since)
            self._send_json({
                "ok": True,
                "sessions": items,
                "pin_order": _load_pin_order(),
                "projects": proj_data["projects"],
                "project_item_orders": proj_data.get("item_orders", {}),
                "push_seq": push_seq,
                "push_events": push_events,
                **({"nodes": _RELAY.list_nodes()} if not _NODE_MODE["enabled"] else {}),
                "count": len(items),
                "now": time.time(),
            })
            return

        m_pane = re.fullmatch(r"/api/sessions/([^/]+)/pane", path)
        if m_pane:
            conv_id = urllib.parse.unquote(m_pane.group(1))
            lines_n = max(10, min(200, int((qs.get("lines") or ["40"])[0] or 40)))
            conv = _find_conv_by_id(conv_id, server.tmux_session)
            if not conv or not conv.tmux_window_id:
                self._send_json({"ok": False, "error": "no_active_terminal"}, status=404)
                return
            try:
                cap = subprocess.check_output(
                    ["tmux", "capture-pane", "-p", "-t", conv.tmux_window_id, "-S", f"-{lines_n}"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=2.0,
                )
            except (subprocess.SubprocessError, FileNotFoundError) as e:
                self._send_json({"ok": False, "error": "capture_failed", "detail": str(e)}, status=500)
                return
            self._send_json({
                "ok": True,
                "window_id": conv.tmux_window_id,
                "pane_cmd": _get_pane_current_command(conv.tmux_window_id),
                "text": cap,
            })
            return

        m_tasks = re.fullmatch(r"/api/sessions/([^/]+)/tasks", path)
        if m_tasks:
            conv_id = urllib.parse.unquote(m_tasks.group(1))
            conv = _find_conv_by_id(conv_id, server.tmux_session)
            if conv:
                milestones, _ = _hub.load_hub_tasklist(conv.conv_id)
                resources, _ = _hub.load_hub_resources(conv.conv_id)
                if conv.engine == "agy":
                    info = _inspect_agy_conv_tasks(conv.conv_id, include_subagents=True)
                    info["milestones"] = milestones
                    info["resources"] = resources
                else:
                    info = {"tasks": [], "subagents": [], "steps": [], "milestones": milestones, "resources": resources, "running_count": 0}
                self._send_json({"ok": True, "now": time.time(), **info})
                return
            csess = _find_claude_session(conv_id)
            if csess:
                info = _collect_claude_tasks(csess["conv_id"], csess.get("workspace", ""))
                self._send_json({"ok": True, "now": time.time(), **info})
                return
            self._send_json({"ok": False, "error": "not_found"}, status=404)
            return

        m_msg = re.fullmatch(r"/api/sessions/([^/]+)/messages", path)
        if m_msg:
            conv_id = urllib.parse.unquote(m_msg.group(1))
            limit = int((qs.get("limit") or ["80"])[0] or 80)
            include_agent = str((qs.get("include_agent") or ["0"])[0]).strip().lower() in ("1", "true", "yes")
            fetch_limit = limit if include_agent else (limit + 30)
            conv = _find_conv_by_id(conv_id, server.tmux_session)
            if not conv:
                csess = _find_claude_session(conv_id)
                if not csess:
                    self._send_json({"ok": False, "error": "not_found"}, status=404)
                    return
                msgs, total, ctx_info, steps_list, steps_ts = parse_claude_messages(
                    csess["conv_id"], cwd=csess.get("workspace", ""), limit=fetch_limit
                )
                msgs, total, hidden_agent_count = _apply_agent_message_filter(
                    msgs, total, limit, csess["conv_id"], include_agent
                )
                live_cc = _inspect_claude_live_state(csess)
                cc_prompt = live_cc["pending_prompt"]
                if isinstance(cc_prompt, dict):
                    cc_prompt = {**cc_prompt, "sig": _prompt_signature(cc_prompt)}
                activity = {
                    "busy": bool(live_cc["busy"]),
                    "label": str(live_cc["label"] or ""),
                }
                csess_out = dict(csess)
                csess_out["claude_busy"] = bool(live_cc["busy"])
                csess_out["ui_state"] = str(live_cc["ui_state"] or "idle")
                csess_out["ui_summary"] = str(live_cc["ui_summary"] or "")
                self._send_json({
                    "ok": True,
                    "session": csess_out,
                    "messages": msgs,
                    "total": total,
                    "rev": _compute_messages_rev(total, msgs),
                    "hidden_agent_count": hidden_agent_count,
                    "context": ctx_info,
                    "steps": steps_list,
                    "steps_updated_at": steps_ts,
                    "queued": _get_conv_queue(csess["conv_id"]),
                    "now": time.time(),
                    "pending_prompt": cc_prompt,
                    "activity": activity,
                })
                return
            if conv.engine == "codex":
                msgs, total, ctx_info = parse_codex_messages(conv.conv_id, limit=fetch_limit)
                steps_list: List[Dict[str, str]] = []
                steps_ts = 0.0
            else:
                msgs, total, ctx_info, steps_list, steps_ts = parse_agy_messages(conv.conv_id, limit=fetch_limit)
            msgs, total, hidden_agent_count = _apply_agent_message_filter(
                msgs, total, limit, conv.conv_id, include_agent
            )
            pending_prompt = None
            activity: Dict[str, Any] = {"busy": False, "label": ""}
            if conv.resident_info:
                turn_state = _inspect_structured_turn_state(conv)
                phase = str(turn_state.get("phase") or "")
                if phase in ("running", "awaiting_reply"):
                    activity = {
                        "busy": True,
                        "label": "信使正在思考/处理中…" if phase == "running" else "已收到消息，等待信使响应…",
                    }
            elif conv.tmux_window_id:
                turn_state = _inspect_structured_turn_state(conv)
                pending_prompt, activity = _inspect_pane_state(
                    conv.tmux_window_id,
                    turn_state=turn_state,
                    conv_id=conv.conv_id,
                    engine=conv.engine,
                )
                if _update_session_attention(conv.conv_id, pending_prompt, activity):
                    _invalidate_sessions_cache()
            if isinstance(pending_prompt, dict):
                pending_prompt = {**pending_prompt, "sig": _prompt_signature(pending_prompt)}
            sess_out = _serialize_conv(conv)
            if conv.resident_info:
                if activity.get("busy"):
                    sess_out["ui_state"] = "running"
                    sess_out["ui_summary"] = str(activity.get("label") or "信使处理中…")
            else:
                pending_pane_ready: Optional[bool] = None
                if conv.conv_id.startswith("pending-") and conv.tmux_window_id:
                    try:
                        pane_ready_val, _ = _hub._check_pane_ready_for_input(conv.tmux_window_id)
                    except Exception:
                        pane_ready_val = False
                    pending_pane_ready = bool(pane_ready_val)
                    sess_out["pane_ready"] = pending_pane_ready
                if pending_prompt:
                    sess_out["ui_state"] = "prompt"
                    sess_out["ui_summary"] = str(pending_prompt.get("title") or "等待输入")
                elif activity.get("busy"):
                    sess_out["ui_state"] = "running"
                    sess_out["ui_summary"] = str(activity.get("label") or "运行中")
                elif isinstance(activity.get("error"), dict) and activity["error"].get("message"):
                    sess_out["ui_state"] = "error"
                    sess_out["ui_summary"] = str(activity["error"].get("message") or "异常/报错")
                elif pending_pane_ready is not None:
                    if pending_pane_ready:
                        sess_out["ui_state"] = "idle"
                        sess_out["ui_summary"] = ""
                    else:
                        sess_out["ui_state"] = "running"
                        sess_out["ui_summary"] = "正在启动…"
            self._send_json({
                "ok": True,
                "session": sess_out,
                "messages": msgs,
                "total": total,
                "rev": _compute_messages_rev(total, msgs),
                "hidden_agent_count": hidden_agent_count,
                "context": ctx_info,
                "steps": steps_list,
                "steps_updated_at": steps_ts,
                "queued": _get_conv_queue(conv.conv_id),
                "now": time.time(),
                "pending_prompt": pending_prompt,
                "activity": activity,
            })
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        server: AgyHubWebServer = self.server  # type: ignore[assignment]

        if path == "/api/auth/login":
            cfg = _load_web_auth_cfg()
            if not cfg:
                self._send_json({"ok": True, "auth_enabled": False})
                return
            ip = self._client_ip()
            allowed, retry_s = _check_auth_rate_limit(ip)
            if not allowed:
                self._send_json(
                    {"ok": False, "error": "rate_limited", "detail": f"尝试次数过多，请 {retry_s} 秒后再试"},
                    status=429,
                )
                return
            body = self._read_json_body()
            pw = str(body.get("password") or "")
            if not _verify_web_password(pw, cfg):
                _record_auth_failure(ip)
                self._send_json({"ok": False, "error": "invalid_password", "detail": "密码错误，请重试"}, status=401)
                return
            _clear_auth_failure(ip)
            tok, max_age = _sign_auth_cookie(cfg)
            payload = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Set-Cookie",
                f"{_WEB_AUTH_COOKIE}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}",
            )
            self.end_headers()
            self.wfile.write(payload)
            return

        if path == "/api/auth/logout":
            payload = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Set-Cookie",
                f"{_WEB_AUTH_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
            )
            self.end_headers()
            self.wfile.write(payload)
            return

        if not self._require_web_auth("POST", path):
            return

        # Hub-global project management & assignment (works uniformly for local & remote-node sessions)
        if path == "/api/projects":
            body = self._read_json_body()
            act = str(body.get("action") or "create").strip()
            if act == "reorder":
                raw_order = body.get("order")
                if not isinstance(raw_order, list):
                    self._send_json({"ok": False, "error": "invalid_order"}, status=400)
                    return
                saved = _manage_project("reorder", order=[str(x) for x in raw_order])
                self._send_json({"ok": True, "projects": saved["projects"], "project_item_orders": saved["item_orders"]})
                return
            if act == "reorder_items":
                proj_name = str(body.get("project") or body.get("name") or "").strip()
                raw_order = body.get("order")
                if not proj_name or not isinstance(raw_order, list):
                    self._send_json({"ok": False, "error": "invalid_item_order"}, status=400)
                    return
                saved = _manage_project("reorder_items", project=proj_name, item_order=[str(x) for x in raw_order])
                self._send_json({"ok": True, "projects": saved["projects"], "project_item_orders": saved["item_orders"]})
                return
            name = str(body.get("name") or "").strip()
            new_name = str(body.get("new_name") or "").strip()
            if not name:
                self._send_json({"ok": False, "error": "empty_name"}, status=400)
                return
            saved = _manage_project(act, name, new_name)
            self._send_json({"ok": True, "projects": saved["projects"], "project_item_orders": saved["item_orders"]})
            return

        m_proj = re.fullmatch(r"/api/sessions/([^/]+)/project", path)
        if m_proj:
            conv_id = urllib.parse.unquote(m_proj.group(1))
            body = self._read_json_body()
            proj = str(body.get("project") or "").strip()
            raw_order = body.get("order")
            order_list = [str(x) for x in raw_order] if isinstance(raw_order, list) else None
            saved = _set_session_project(conv_id, proj, order=order_list)
            self._send_json({
                "ok": True,
                "conv_id": conv_id,
                "project": saved["assignments"].get(conv_id, ""),
                "projects": saved["projects"],
                "project_item_orders": saved["item_orders"],
            })
            return

        m_read = re.fullmatch(r"/api/sessions/([^/]+)/read-state", path)
        if m_read:
            conv_id = urllib.parse.unquote(m_read.group(1))
            body = self._read_json_body()
            want_unread = bool(body.get("unread")) if "unread" in body else None
            want_muted = body.get("muted") if isinstance(body.get("muted"), bool) else None
            raw_read_at = body.get("read_at")
            is_res = bool(body.get("is_resident", False))
            saved = _set_session_read_state(
                conv_id,
                unread=want_unread,
                read_at=raw_read_at,
                muted=want_muted,
                is_resident=is_res,
            )
            self._send_json({"ok": True, **saved})
            return

        if self._handle_node_routes("POST", parsed):
            return

        if path == "/api/push/subscribe":
            body = self._read_json_body()
            sub = body.get("subscription") if isinstance(body.get("subscription"), dict) else body
            device = str(body.get("device") or self.headers.get("User-Agent") or "")[:80]
            try:
                res = _WEBPUSH_STORE.upsert_subscription(sub, device=device)
                self._send_json({"ok": True, **res, **_WEBPUSH_STORE.get_status()})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/push/unsubscribe":
            body = self._read_json_body()
            ep = str(body.get("endpoint") or "").strip()
            sid = str(body.get("id") or "").strip()
            removed = _WEBPUSH_STORE.remove_subscription(endpoint=ep, sub_id=sid)
            self._send_json({"ok": True, "removed": removed, **_WEBPUSH_STORE.get_status()})
            return

        if path == "/api/push/subscription-toggle":
            body = self._read_json_body()
            sid = str(body.get("id") or "").strip()
            enabled = bool(body.get("enabled", True))
            updated = _WEBPUSH_STORE.set_subscription_enabled(sid, enabled) if sid else False
            self._send_json({"ok": updated, "enabled": enabled, **_WEBPUSH_STORE.get_status()}, status=200 if updated else 404)
            return

        if path == "/api/push/config":
            body = self._read_json_body()
            att = body.get("attention_alerts") if isinstance(body.get("attention_alerts"), bool) else None
            tc = body.get("turn_complete_alerts") if isinstance(body.get("turn_complete_alerts"), bool) else None
            lark_fb = body.get("lark_fallback") if isinstance(body.get("lark_fallback"), bool) else None
            cfg = _WEBPUSH_STORE.update_config(
                attention_alerts=att,
                turn_complete_alerts=tc,
                lark_fallback=lark_fb,
            )
            self._send_json({"ok": True, "config": cfg})
            return

        if path == "/api/auto-compact":
            body = self._read_json_body()
            en = body.get("enabled") if isinstance(body.get("enabled"), bool) else None
            mins_raw = body.get("idle_minutes")
            mins_val: Optional[int] = None
            if mins_raw is not None:
                try:
                    mins_val = int(round(float(mins_raw)))
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "invalid_idle_minutes"}, status=400)
                    return
            min_ctx_raw = body.get("min_context_pct")
            min_ctx_val: Optional[int] = None
            if min_ctx_raw is not None:
                try:
                    min_ctx_val = int(round(float(min_ctx_raw)))
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "invalid_min_context_pct"}, status=400)
                    return
            _save_auto_compact_config(enabled=en, idle_minutes=mins_val, min_context_pct=min_ctx_val)
            self._send_json({"ok": True, **_get_auto_compact_status()})
            return

        if path == "/api/push/heartbeat":
            body = self._read_json_body()
            cid = str(body.get("client_id") or "default").strip()[:64] or "default"
            with _PUSH_VISIBILITY_LOCK:
                _PUSH_CLIENT_VISIBLE[cid] = {
                    "ts": time.time(),
                    "visible": bool(body.get("visible")),
                    "conv_id": str(body.get("conv_id") or ""),
                }
            self._send_json({"ok": True})
            return

        if path == "/api/push/test":
            body = self._read_json_body()
            target_ep = str(body.get("endpoint") or "").strip()
            title = str(body.get("title") or "AGY Hub 测试通知").strip()
            msg = str(body.get("body") or "系统级推送通道已打通！点击可直达 AGY Hub。").strip()
            ev = _record_push_event(title=title, body=msg, url="./", tag="agy-hub-test", force_local=True)
            res = _WEBPUSH_STORE.broadcast(
                title=title,
                body=msg,
                url="./",
                tag="agy-hub-test",
                target_endpoint=target_ep,
            )
            res["event"] = ev
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if path == "/api/push/send":
            body = self._read_json_body()
            title = str(body.get("title") or "AGY Hub").strip()
            msg = str(body.get("body") or "").strip()
            conv_id = str(body.get("conv_id") or "").strip()
            tag = str(body.get("tag") or "agy-hub-manual").strip()
            url = str(body.get("url") or (f"./#{conv_id}/chat" if conv_id else "./")).strip()
            _record_push_event(title=title, body=msg, url=url, tag=tag, conv_id=conv_id)
            res = _WEBPUSH_STORE.broadcast(
                title=title,
                body=msg,
                url=url,
                tag=tag,
                conv_id=conv_id,
            )
            if not res.get("ok") and body.get("lark_fallback"):
                _send_lark_fallback_notice(title, msg)
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if path == "/api/upload":
            body = self._read_json_body(max_bytes=int(MAX_UPLOAD_BYTES * 1.45))
            b64 = str(body.get("data_base64") or "").strip()
            if not b64:
                self._send_json({"ok": False, "error": "empty_file"}, status=400)
                return
            if "," in b64 and b64.startswith("data:"):
                b64 = b64.split(",", 1)[1]
            try:
                raw = base64.b64decode(b64, validate=False)
            except Exception:
                self._send_json({"ok": False, "error": "invalid_base64"}, status=400)
                return
            if len(raw) > MAX_UPLOAD_BYTES:
                self._send_json({"ok": False, "error": "file_too_large", "detail": "文件超过 20MB 上限"}, status=413)
                return
            orig_name = os.path.basename(str(body.get("name") or "upload.bin")).strip() or "upload.bin"
            safe_name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", orig_name)[:80]
            mime = str(body.get("mime") or "").lower()
            day = datetime.datetime.now().strftime("%Y%m%d")
            dest_dir = UPLOAD_ROOT_DIR / day
            dest_dir.mkdir(parents=True, exist_ok=True)
            uid = f"{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
            dest = dest_dir / f"{uid}_{safe_name}"
            dest.write_bytes(raw)
            is_img = mime.startswith("image/") or dest.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic")
            self._send_json({
                "ok": True,
                "path": str(dest),
                "name": orig_name,
                "size": len(raw),
                "is_image": is_img,
                "url": f"api/uploads/{day}/{urllib.parse.quote(dest.name)}",
            })
            return

        body = self._read_json_body()

        if path == "/api/quota/refresh":
            engine = str(body.get("engine") or "").strip().lower()
            started = False
            if engine in ("", "agy"):
                try:
                    subprocess.Popen(
                        [sys.executable, str(_THIS_DIR / "statusline.py"), "--refresh-quota", "--force"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                        close_fds=True,
                    )
                    started = True
                except OSError:
                    pass
            if engine in ("", "codex", "ttadk"):
                if _trigger_ttadk_quota_refresh(force=True):
                    started = True
            if engine in ("", "claude"):
                if _trigger_claude_quota_refresh(force=True):
                    started = True
            self._send_json({"ok": True, "started": started, "engine": engine or "all"})
            return

        if path == "/api/sessions/new":
            engine = str(body.get("engine") or "agy").strip()
            if engine not in ("agy", "codex", "claude"):
                self._send_json({"ok": False, "error": "invalid_engine"}, status=400)
                return
            installed_engines = [
                e for e, ok_e in (
                    ("agy", bool(shutil.which("agy"))),
                    ("codex", bool(shutil.which("codex") or _hub._find_ttadk_bin())),
                    ("claude", bool(shutil.which("claude"))),
                ) if ok_e
            ]
            if engine not in installed_engines:
                avail_s = ", ".join(installed_engines) if installed_engines else "无"
                self._send_json({
                    "ok": False,
                    "error": "engine_not_installed",
                    "detail": f"当前节点未安装 {engine}，可用引擎: {avail_s}",
                    "available_engines": installed_engines,
                }, status=400)
                return
            model = str(body.get("model") or "").strip() or None
            effort = str(body.get("effort") or "").strip() or None
            title = str(body.get("title") or "").strip() or None
            prompt = str(body.get("prompt") or "").strip()
            cwd = os.path.abspath(str(body.get("cwd") or server.default_cwd))
            if not os.path.isdir(cwd):
                self._send_json({"ok": False, "error": "invalid_cwd", "detail": f"Directory not found: {cwd}"}, status=400)
                return

            if engine == "claude":
                claude_bin = shutil.which("claude")
                if not claude_bin:
                    self._send_json({"ok": False, "error": "claude_not_found", "detail": "claude CLI not installed"}, status=500)
                    return
                # permission_mode: "bypass" (default, skip all approvals) or a Claude mode such as "manual" /
                # "acceptEdits" / "plan", where tool approvals surface as prompt cards in the App
                perm = str(body.get("permission_mode") or "bypass").strip()
                if perm not in ("bypass", "manual", "acceptEdits", "auto", "dontAsk", "plan"):
                    self._send_json({"ok": False, "error": "invalid_permission_mode"}, status=400)
                    return
                cmd = [claude_bin, "--bg"] + (["--dangerously-skip-permissions"] if perm == "bypass" else ["--permission-mode", perm])
                if model:
                    cmd += ["--model", model]
                if effort:
                    cmd += ["--effort", effort]
                if title:
                    cmd += ["--name", title]
                if prompt:
                    cmd.append(prompt)
                try:
                    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=15.0)
                except Exception as e:
                    self._send_json({"ok": False, "error": "claude_launch_error", "detail": str(e)}, status=500)
                    return
                if r.returncode != 0:
                    self._send_json(
                        {"ok": False, "error": "claude_launch_failed", "detail": (r.stderr or r.stdout or "").strip()[:240]},
                        status=500,
                    )
                    return
                _invalidate_claude_cache()
                bg_id = ""
                m_id = re.search(r"\b([0-9a-f]{8}(?:-[0-9a-f-]{28})?)\b", (r.stdout or "").strip())
                if m_id:
                    bg_id = m_id.group(1)
                csess = None
                deadline = time.time() + 1.5
                while time.time() < deadline and bg_id:
                    csess = _find_claude_session(bg_id, force=True)
                    if csess:
                        break
                    time.sleep(0.25)
                self._send_json({
                    "ok": True,
                    "bound": csess is not None,
                    "claude_bg_id": bg_id,
                    "session": csess,
                })
                return
            if not _hub._ensure_base_tmux_session(server.tmux_session):
                self._send_json({"ok": False, "error": "tmux_unavailable"}, status=500)
                return

            llmgw_app = ""
            if engine == "agy":
                resolved_model, llmgw_app = _hub.parse_agy_model_spec(model, effort=effort)
                if llmgw_app and not _hub.available_llmgw_app(llmgw_app):
                    err_msg = (
                        "ttadk_sso_missing: TTADK SSO 未登录或已过期，请先执行 ttadk auth login sso"
                        if llmgw_app == "ttadk"
                        else f"llmgw_sk_missing: 未配置 ~/.config/llmbox/apps/{llmgw_app}.env"
                    )
                    self._send_json({"ok": False, "error": err_msg}, status=400)
                    return
            else:
                resolved_model = _hub.resolve_model_alias(engine, model)
            launched = _hub.launch_new_session_tmux(
                session=server.tmux_session,
                prompt=prompt,
                cwd=cwd,
                engine=engine,
                model=resolved_model,
                effort=effort,
                title_override=title,
                detached=True,
                llmgw_app=llmgw_app,
            )
            if not launched:
                self._send_json({"ok": False, "error": "launch_failed"}, status=500)
                return
            win_id, _ = launched
            _FRESH_LAUNCH_WINDOWS[win_id] = time.time()
            # Fast return: immediately locate the live pending-@XX (or already-bound) session
            # without blocking up to 10s waiting for disk UUID creation.
            matched: Optional[_hub.Conversation] = None
            pending_conv: Optional[_hub.Conversation] = None
            for c in _hub.load_conversations(server.tmux_session):
                if c.tmux_window_id == win_id:
                    if not c.conv_id.startswith("pending-"):
                        matched = c
                        break
                    pending_conv = c
            chosen = matched or pending_conv
            if matched is not None and title:
                _hub.save_conv_title(matched, title)
                prefix = "cdx:" if matched.engine == "codex" else ""
                _hub.sync_tmux_window_name(win_id, prefix + title)
                matched.title = title
            else:
                threading.Thread(
                    target=_finalize_new_session_bg,
                    args=(server.tmux_session, win_id, engine, title),
                    daemon=True,
                ).start()

            _invalidate_sessions_cache()
            self._send_json({
                "ok": True,
                "bound": matched is not None,
                "tmux_window_id": win_id,
                "session": _serialize_conv(chosen) if chosen else None,
            })
            return

        if path == "/api/sessions/pin-order":
            raw_order = body.get("order")
            if not isinstance(raw_order, list):
                self._send_json({"ok": False, "error": "invalid_order"}, status=400)
                return
            saved = _save_pin_order([str(x) for x in raw_order])
            self._send_json({"ok": True, "pin_order": saved})
            return

        if path == "/api/quick-actions":
            raw_items = body.get("items")
            if not isinstance(raw_items, list):
                self._send_json({"ok": False, "error": "invalid_items"}, status=400)
                return
            saved = _save_quick_actions(raw_items)
            self._send_json({"ok": True, "items": saved})
            return

        m_res_ren = re.fullmatch(r"/api/sessions/([^/]+)/resources/rename", path)
        if m_res_ren:
            conv_id = urllib.parse.unquote(m_res_ren.group(1))
            new_title = str(body.get("title") or "").strip()
            res_id = str(body.get("id") or "").strip()
            target = str(body.get("target") or "").strip()
            if not new_title:
                self._send_json({"ok": False, "error": "empty_title"}, status=400)
                return
            try:
                matched, saved, updated_at = _hub.rename_hub_resource(
                    conv_id, new_title, res_id=res_id, target=target
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            if not matched:
                self._send_json({"ok": False, "error": "resource_not_found"}, status=404)
                return
            self._send_json({"ok": True, "item": matched, "resources": saved, "updated_at": updated_at})
            return

        m_sw = re.fullmatch(r"/api/sessions/([^/]+)/switch-agent", path)
        if m_sw:
            conv_id = urllib.parse.unquote(m_sw.group(1))
            target_engine = str(body.get("engine") or "").strip().lower()
            target_model = str(body.get("model") or "").strip()
            target_effort = str(body.get("effort") or "").strip()
            if target_engine not in ("agy", "codex", "claude"):
                self._send_json({"ok": False, "error": "invalid_engine"}, status=400)
                return

            conv = _find_conv_by_id(conv_id, server.tmux_session)
            csess = None if conv else _find_claude_session(conv_id, force=True)
            if not conv and not csess:
                self._send_json({"ok": False, "error": "not_found"}, status=404)
                return
            if (conv and conv.resident_info) or (csess and csess.get("is_resident")):
                self._send_json({"ok": False, "error": "resident_not_supported"}, status=400)
                return

            cur_engine = conv.engine if conv else "claude"
            cur_id = conv.conv_id if conv else str(csess["conv_id"])
            cur_title = (conv.title if conv else str(csess.get("title") or "")).strip() or "新对话"
            cur_cwd = (conv.workspace if conv else str(csess.get("workspace") or "")).strip() or server.default_cwd
            if not os.path.isdir(cur_cwd):
                cur_cwd = server.default_cwd
            was_pinned = bool(conv.pinned if conv else csess.get("pinned"))
            target_llmgw_app = ""
            if target_engine == "agy":
                resolved_model_opt, target_llmgw_app = _hub.parse_agy_model_spec(target_model, effort=target_effort or None)
                resolved_model = resolved_model_opt or ""
                if target_llmgw_app and not _hub.available_llmgw_app(target_llmgw_app):
                    err_msg = (
                        "ttadk_sso_missing: TTADK SSO 未登录或已过期，请先执行 ttadk auth login sso"
                        if target_llmgw_app == "ttadk"
                        else f"llmgw_sk_missing: 未配置 ~/.config/llmbox/apps/{target_llmgw_app}.env"
                    )
                    self._send_json({"ok": False, "error": err_msg}, status=400)
                    return
            else:
                resolved_model = _hub.resolve_model_alias(target_engine, target_model) if target_model else ""

            # Case 1: Same engine -> switch model in-place (or restart_resume when AGY quota source changes)
            if target_engine == cur_engine:
                if cur_engine == "agy" and conv and (target_llmgw_app != (conv.llmgw_app or "")):
                    # Quota source changed (Personal <-> LLMGateway): persist new llmgw_app and restart tmux with `agy -r <id> --model <m>`
                    _hub._save_ext_meta_field(conv.uid, "llmgw_app", target_llmgw_app)
                    conv.llmgw_app = target_llmgw_app
                    if conv.tmux_window_id:
                        try:
                            subprocess.run(
                                ["tmux", "kill-window", "-t", conv.tmux_window_id],
                                stderr=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                timeout=3.0,
                            )
                        except Exception:
                            pass
                        conv.tmux_window_id = None
                    new_win = _ensure_conv_tmux_window(conv, server.tmux_session, model=resolved_model or None)
                    if not new_win:
                        self._send_json({"ok": False, "error": "restart_resume_failed"}, status=500)
                        return
                    conv.tmux_window_id = new_win
                    _FRESH_LAUNCH_WINDOWS[new_win] = time.time()
                    _invalidate_sessions_cache()
                    self._send_json({
                        "ok": True,
                        "mode": "restart_resume",
                        "conv_id": cur_id,
                        "llmgw_app": target_llmgw_app,
                        "model": resolved_model,
                        "session": _serialize_conv(conv),
                    })
                    return
                cmd_txt = f"/model {resolved_model}".strip() if resolved_model else "/model"
                if cur_engine == "claude":
                    ok, res = _send_to_claude(csess, cmd_txt)
                    # When switching models mid-conversation, Claude Code pops a `Switch model?`
                    # confirmation (`1. Yes, switch to ...`). Auto-confirm it since the user already
                    # explicitly clicked "切换模型" in the WebApp modal.
                    if ok and resolved_model and csess and csess.get("has_tmux") and csess.get("claude_bg_id"):
                        bg_id_sw = str(csess["claude_bg_id"])
                        def _auto_confirm_cc_model_switch(bid: str = bg_id_sw) -> None:
                            for wait_s in (0.9, 1.0):
                                time.sleep(wait_s)
                                _, pp = _inspect_claude_fg_state(bid, force=True)
                                if pp and "switch model" in str(pp.get("title") or "").lower():
                                    _claude_attach_send_bytes(bid, b"\r", wait_before=0.35, wait_after=0.3)
                                    _inspect_claude_fg_state(bid, force=True)
                                    _invalidate_claude_cache()
                                    break
                        threading.Thread(target=_auto_confirm_cc_model_switch, daemon=True).start()
                else:
                    ok, res = _send_to_conv(conv, cmd_txt, server.tmux_session)
                self._send_json(
                    {"ok": ok, "mode": "in_place", "conv_id": cur_id, "command": cmd_txt, **res},
                    status=200 if ok else 400,
                )
                return

            # Case 2: Cross-engine lossless handoff -> launch target engine, migrate title/workspace/pin, close old
            handoff_prompt = _build_handoff_prompt(cur_id, cur_engine, cur_title, cwd=cur_cwd)
            handoff_meta = {"conv_id": cur_id, "engine": cur_engine, "pinned": was_pinned}

            def _retire_old_session() -> None:
                try:
                    if conv:
                        if conv.tmux_window_id:
                            subprocess.run(
                                ["tmux", "kill-window", "-t", conv.tmux_window_id],
                                stderr=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                timeout=3.0,
                            )
                        if was_pinned:
                            _hub.save_conv_pinned(conv, False)
                    elif csess:
                        cbin = shutil.which("claude")
                        if cbin and csess.get("has_tmux") and csess.get("claude_bg_id"):
                            subprocess.run(
                                [cbin, "stop", csess["claude_bg_id"]],
                                stderr=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                timeout=8.0,
                            )
                        if was_pinned:
                            _hub._save_ext_meta_field(f"claude:{cur_id}", "pinned", False)
                except Exception:
                    pass

            if target_engine == "claude":
                claude_bin = shutil.which("claude")
                if not claude_bin:
                    self._send_json({"ok": False, "error": "claude_not_installed"}, status=500)
                    return
                cmd = [claude_bin, "--bg"]
                if resolved_model:
                    cmd += ["--model", resolved_model]
                if target_effort:
                    cmd += ["--effort", target_effort]
                if cur_title:
                    cmd += ["--name", cur_title]
                cmd.append(handoff_prompt)
                try:
                    r = subprocess.run(cmd, cwd=cur_cwd, capture_output=True, text=True, timeout=20.0)
                except Exception as exc:
                    self._send_json({"ok": False, "error": "claude_launch_error", "detail": str(exc)}, status=500)
                    return
                if r.returncode != 0:
                    self._send_json(
                        {"ok": False, "error": "claude_launch_failed", "detail": (r.stderr or r.stdout or "").strip()[:240]},
                        status=500,
                    )
                    return
                _invalidate_claude_cache()
                bg_id = ""
                m_id = re.search(r"\b([0-9a-f]{8}(?:-[0-9a-f-]{28})?)\b", (r.stdout or "").strip())
                if m_id:
                    bg_id = m_id.group(1)
                new_csess = None
                deadline = time.time() + 3.0
                while time.time() < deadline and bg_id:
                    new_csess = _find_claude_session(bg_id, force=True)
                    if new_csess:
                        break
                    time.sleep(0.25)
                new_id = str(new_csess["conv_id"]) if new_csess else bg_id
                if new_id:
                    if cur_title:
                        _hub._save_ext_meta_field(f"claude:{new_id}", "title", cur_title)
                    _migrate_session_metadata(cur_id, cur_engine, new_id, "claude", was_pinned=was_pinned)
                    if new_csess:
                        new_csess["title"] = cur_title
                        new_csess["pinned"] = was_pinned
                _retire_old_session()
                _invalidate_sessions_cache()
                _invalidate_claude_cache()
                self._send_json({
                    "ok": True,
                    "mode": "handoff",
                    "old_conv_id": cur_id,
                    "new_conv_id": new_id,
                    "claude_bg_id": bg_id,
                    "session": new_csess,
                })
                return

            # Target is agy or codex
            if not _hub._ensure_base_tmux_session(server.tmux_session):
                self._send_json({"ok": False, "error": "tmux_unavailable"}, status=500)
                return
            launched = _hub.launch_new_session_tmux(
                session=server.tmux_session,
                prompt=handoff_prompt,
                cwd=cur_cwd,
                engine=target_engine,
                model=resolved_model or None,
                effort=target_effort or None,
                title_override=cur_title,
                detached=True,
                llmgw_app=target_llmgw_app if target_engine == "agy" else "",
            )
            if not launched:
                self._send_json({"ok": False, "error": "launch_failed"}, status=500)
                return
            win_id, _ = launched
            _FRESH_LAUNCH_WINDOWS[win_id] = time.time()
            matched_new: Optional[_hub.Conversation] = None
            pending_new: Optional[_hub.Conversation] = None
            deadline = time.time() + 2.0
            while time.time() <= deadline:
                for c in _hub.load_conversations(server.tmux_session):
                    if c.tmux_window_id == win_id:
                        if not c.conv_id.startswith("pending-"):
                            matched_new = c
                            break
                        pending_new = c
                if matched_new is not None:
                    break
                time.sleep(0.25)
            chosen = matched_new or pending_new
            if matched_new is not None:
                if cur_title:
                    _hub.save_conv_title(matched_new, cur_title)
                    prefix = "cdx:" if matched_new.engine == "codex" else ""
                    _hub.sync_tmux_window_name(win_id, prefix + cur_title)
                    matched_new.title = cur_title
                _migrate_session_metadata(
                    cur_id, cur_engine, matched_new.conv_id, matched_new.engine,
                    was_pinned=was_pinned, new_conv=matched_new,
                )
                matched_new.pinned = was_pinned
            else:
                threading.Thread(
                    target=_finalize_new_session_bg,
                    args=(server.tmux_session, win_id, target_engine, cur_title, handoff_meta),
                    daemon=True,
                ).start()
            _retire_old_session()
            _invalidate_sessions_cache()
            _invalidate_claude_cache()
            self._send_json({
                "ok": True,
                "mode": "handoff",
                "old_conv_id": cur_id,
                "new_conv_id": chosen.conv_id if chosen else "",
                "tmux_window_id": win_id,
                "session": _serialize_conv(chosen) if chosen else None,
            })
            return

        m_act = re.fullmatch(r"/api/sessions/([^/]+)/(send|queue|queue-cancel|queue-retry|rename|pin|archive|close|ensure-tmux|keys|prompt-reply)", path)
        if m_act:
            conv_id = urllib.parse.unquote(m_act.group(1))
            action = m_act.group(2)
            conv = _find_conv_by_id(conv_id, server.tmux_session)
            if not conv:
                csess = _find_claude_session(conv_id, force=(action in ("send", "close", "keys")))
                if not csess:
                    self._send_json({"ok": False, "error": "not_found"}, status=404)
                    return
                uid = f"claude:{csess['conv_id']}"
                if action == "send":
                    cmsg_id = str(body.get("client_msg_id") or "").strip()
                    st_code, res = _idempotent_call(
                        f"send:{csess['conv_id']}:{cmsg_id}" if cmsg_id else "",
                        lambda: (lambda r: (200 if r[0] else 400, r[1]))(_send_to_claude(csess, str(body.get("message") or ""))),
                    )
                    if st_code == 200 and isinstance(res, dict) and res.get("ok"):
                        _set_session_read_state(csess["conv_id"], unread=False)
                    self._send_json(res, status=st_code)
                    return
                if action == "queue":
                    msg_txt = str(body.get("message") or "").strip()
                    if not msg_txt:
                        self._send_json({"ok": False, "error": "empty_message"}, status=400)
                        return
                    try:
                        item = _enqueue_message(
                            csess["conv_id"],
                            msg_txt,
                            "claude",
                            client_msg_id=str(body.get("client_msg_id") or ""),
                        )
                    except OSError:
                        self._send_json({"ok": False, "error": "queue_persist_failed"}, status=500)
                        return
                    self._send_json({"ok": True, "item": item, "queued": _get_conv_queue(csess["conv_id"])})
                    return
                if action == "queue-cancel":
                    qid = str(body.get("qid") or "").strip()
                    removed = _cancel_queued_message(csess["conv_id"], qid)
                    if not removed:
                        self._send_json({"ok": False, "error": "already_sent_or_missing"}, status=404)
                        return
                    self._send_json({"ok": True, "removed": removed, "queued": _get_conv_queue(csess["conv_id"])})
                    return
                if action == "queue-retry":
                    qid = str(body.get("qid") or "").strip()
                    ok_r = _retry_queued_message(csess["conv_id"], qid)
                    self._send_json({"ok": ok_r, "queued": _get_conv_queue(csess["conv_id"])}, status=200 if ok_r else 404)
                    return
                if action == "rename":
                    new_title = str(body.get("title") or "").strip()
                    if not new_title:
                        self._send_json({"ok": False, "error": "empty_title"}, status=400)
                        return
                    synced_native, via = _sync_claude_native_rename(csess, new_title)
                    ok = _hub._save_ext_meta_field(uid, "title", new_title)
                    _invalidate_claude_cache()
                    self._send_json({"ok": ok, "title": new_title, "synced_native": synced_native, "via": via})
                    return
                if action == "pin":
                    pinned = bool(body.get("pinned"))
                    ok = _hub._save_ext_meta_field(uid, "pinned", pinned)
                    pin_order = _update_pin_order_on_pin(csess["conv_id"], pinned) if ok else _load_pin_order()
                    _invalidate_claude_cache()
                    self._send_json({"ok": ok, "pinned": pinned, "pin_order": pin_order})
                    return
                if action == "close":
                    if csess.get("is_resident"):
                        self._send_json({"ok": False, "error": "resident_cannot_close"}, status=400)
                        return
                    claude_bin = shutil.which("claude")
                    closed = False
                    if claude_bin and csess.get("has_tmux") and csess.get("claude_bg_id"):
                        r = subprocess.run(
                            [claude_bin, "stop", csess["claude_bg_id"]],
                            stderr=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            timeout=8.0,
                        )
                        closed = (r.returncode == 0)
                    unpinned = False
                    if csess.get("pinned"):
                        unpinned = bool(_hub._save_ext_meta_field(uid, "pinned", False))
                        if unpinned:
                            _update_pin_order_on_pin(csess["conv_id"], False)
                    _invalidate_claude_cache()
                    _invalidate_sessions_cache()
                    self._send_json({"ok": True, "closed": closed, "unpinned": unpinned})
                    return
                if action == "archive":
                    archived = bool(body.get("archived", True))
                    ok = _hub._save_ext_meta_field(uid, "archived", archived)
                    if ok and archived and body.get("close_window", True) and csess.get("has_tmux") and not csess.get("is_resident"):
                        claude_bin = shutil.which("claude")
                        if claude_bin and csess.get("claude_bg_id"):
                            subprocess.run(
                                [claude_bin, "stop", csess["claude_bg_id"]],
                                stderr=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                timeout=8.0,
                            )
                    _invalidate_claude_cache()
                    self._send_json({"ok": ok, "archived": archived})
                    return
                if action == "prompt-reply":
                    if csess.get("is_resident") or not csess.get("has_tmux") or not csess.get("claude_bg_id"):
                        self._send_json({"ok": False, "error": "no_active_terminal"}, status=400)
                        return
                    bid = str(csess["claude_bg_id"])
                    expected_sig = str(body.get("prompt_sig") or "").strip()
                    key_raw = str(body.get("key") or "").strip().lower()
                    custom_txt = str(body.get("custom_text") or "").strip()
                    opt_idx = body.get("option_index")
                    payload_b = b""
                    payload_steps: Optional[List[Tuple[bytes, float]]] = None
                    if key_raw == "esc":
                        payload_b = b"\x1b"
                    else:
                        steps_seq: List[Tuple[bytes, float]] = []
                        if opt_idx is not None and str(opt_idx).isdigit():
                            idx_i = max(1, int(opt_idx))
                            for _ in range(idx_i - 1):
                                steps_seq.append((b"\x1b[B", 0.08))
                            if steps_seq:
                                steps_seq[-1] = (b"\x1b[B", 0.12)
                        if custom_txt:
                            steps_seq.append((custom_txt.encode("utf-8"), 0.12))
                        steps_seq.append((b"\r", 0.0))
                        payload_steps = steps_seq
                    with _cc_state.cc_session_lock(bid[:8]):
                        if expected_sig:
                            cur_live = _inspect_claude_live_state(csess, force_fg=True)
                            cur_pp = cur_live.get("pending_prompt")
                            if not cur_pp:
                                _, cur_pp = _inspect_claude_fg_state(bid, force=True)
                            if _prompt_signature(cur_pp) != expected_sig:
                                self._send_json({"ok": False, "error": "prompt_stale", "detail": "该确认弹窗已变化或已关闭，请刷新后重试"}, status=409)
                                return
                        ok, err = _claude_attach_send_bytes(
                            bid,
                            payload_b,
                            wait_before=0.35,
                            wait_after=0.3,
                            payload_steps=payload_steps,
                        )
                    _inspect_claude_fg_state(bid, force=True)
                    _invalidate_claude_cache()
                    self._send_json({"ok": ok, "detail": err}, status=200 if ok else 400)
                    return
                if action == "keys":
                    if csess.get("is_resident") or not csess.get("has_tmux"):
                        self._send_json({"ok": False, "error": "no_active_terminal"}, status=400)
                        return
                    key = str(body.get("key") or "").strip()
                    key_bytes = {
                        "ctrl_c": b"\x03",
                        "esc": b"\x1b",
                        "tab": b"\t",
                        "shift_tab": b"\x1b[Z",
                        "up": b"\x1b[A",
                        "down": b"\x1b[B",
                        "enter": b"\r",
                    }.get(key)
                    if not key_bytes:
                        self._send_json({"ok": False, "error": "invalid_key"}, status=400)
                        return
                    bid = str(csess["claude_bg_id"])
                    with _cc_state.cc_session_lock(bid[:8]):
                        if key == "esc" and not body.get("force"):
                            cur_live = _inspect_claude_live_state(csess, force_fg=True)
                            if not cur_live.get("busy") and not cur_live.get("pending_prompt"):
                                self._send_json(
                                    {"ok": False, "error": "not_running", "detail": "当前无正在运行的前台步骤，已忽略 Esc 以防误触 rewind"},
                                    status=409,
                                )
                                return
                        ok, err = _claude_attach_send_bytes(bid, key_bytes, wait_before=0.35, wait_after=0.25)
                    _invalidate_claude_cache()
                    if ok and key in ("esc", "ctrl_c"):
                        _wake_queue_dispatcher(csess["conv_id"])
                    self._send_json({"ok": ok, "detail": err}, status=200 if ok else 400)
                    return
                if action == "ensure-tmux":
                    self._send_json({"ok": True, "claude_bg_id": csess.get("claude_bg_id", "")})
                    return
                self._send_json({"ok": False, "error": "unsupported_action"}, status=400)
                return

            if action == "send":
                cmsg_id = str(body.get("client_msg_id") or "").strip()
                st_code, res = _idempotent_call(
                    f"send:{conv.conv_id}:{cmsg_id}" if cmsg_id else "",
                    lambda: (lambda r: (200 if r[0] else 400, r[1]))(_send_to_conv(conv, str(body.get("message") or ""), server.tmux_session)),
                )
                if st_code == 200 and isinstance(res, dict) and res.get("ok"):
                    _set_session_read_state(conv.conv_id, unread=False)
                self._send_json(res, status=st_code)
                return

            if action == "queue":
                msg_txt = str(body.get("message") or "").strip()
                if not msg_txt:
                    self._send_json({"ok": False, "error": "empty_message"}, status=400)
                    return
                try:
                    item = _enqueue_message(
                        conv.conv_id,
                        msg_txt,
                        conv.engine,
                        client_msg_id=str(body.get("client_msg_id") or ""),
                    )
                except OSError:
                    self._send_json({"ok": False, "error": "queue_persist_failed"}, status=500)
                    return
                self._send_json({"ok": True, "item": item, "queued": _get_conv_queue(conv.conv_id)})
                return

            if action == "queue-cancel":
                qid = str(body.get("qid") or "").strip()
                removed = _cancel_queued_message(conv.conv_id, qid)
                if not removed:
                    self._send_json({"ok": False, "error": "already_sent_or_missing"}, status=404)
                    return
                self._send_json({"ok": True, "removed": removed, "queued": _get_conv_queue(conv.conv_id)})
                return

            if action == "queue-retry":
                qid = str(body.get("qid") or "").strip()
                ok_r = _retry_queued_message(conv.conv_id, qid)
                self._send_json({"ok": ok_r, "queued": _get_conv_queue(conv.conv_id)}, status=200 if ok_r else 404)
                return

            if action == "ensure-tmux":
                if conv.resident_info:
                    self._send_json({"ok": False, "error": "resident_no_terminal"}, status=400)
                    return
                win_id = _ensure_conv_tmux_window(conv, server.tmux_session)
                self._send_json({"ok": bool(win_id), "tmux_window_id": win_id or ""})
                return

            if action == "rename":
                new_title = str(body.get("title") or "").strip()
                if not new_title:
                    self._send_json({"ok": False, "error": "empty_title"}, status=400)
                    return
                synced_native = True
                via = "agy_annotation"
                if conv.engine == "codex":
                    synced_native, via = _sync_codex_native_rename(conv, new_title, server.tmux_session)
                ok = _hub.save_conv_title(conv, new_title)
                if ok and conv.tmux_window_id:
                    prefix = "cdx:" if conv.engine == "codex" else ""
                    _hub.sync_tmux_window_name(conv.tmux_window_id, prefix + new_title)
                    _hub._nudge_window_redraw(conv.tmux_window_id)
                _invalidate_sessions_cache()
                self._send_json({"ok": ok, "title": new_title, "synced_native": synced_native, "via": via})
                return

            if action == "pin":
                pinned = bool(body.get("pinned"))
                ok = _hub.save_conv_pinned(conv, pinned)
                pin_order = _update_pin_order_on_pin(conv.conv_id, pinned) if ok else _load_pin_order()
                _invalidate_sessions_cache()
                self._send_json({"ok": ok, "pinned": pinned, "pin_order": pin_order})
                return

            if action == "close":
                if conv.resident_info:
                    self._send_json({"ok": False, "error": "resident_cannot_close"}, status=400)
                    return
                closed = False
                if conv.tmux_window_id:
                    r = subprocess.run(
                        ["tmux", "kill-window", "-t", conv.tmux_window_id],
                        stderr=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                    )
                    closed = (r.returncode == 0)
                unpinned = False
                if conv.pinned:
                    unpinned = bool(_hub.save_conv_pinned(conv, False))
                    if unpinned:
                        _update_pin_order_on_pin(conv.conv_id, False)
                _invalidate_sessions_cache()
                self._send_json({"ok": True, "closed": closed, "unpinned": unpinned})
                return

            if action == "archive":
                archived = bool(body.get("archived", True))
                ok = _hub.save_conv_archived(conv, archived)
                if ok and archived and body.get("close_window", True) and conv.tmux_window_id and not conv.resident_info:
                    subprocess.run(
                        ["tmux", "kill-window", "-t", conv.tmux_window_id],
                        stderr=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                    )
                _invalidate_sessions_cache()
                self._send_json({"ok": ok, "archived": archived})
                return

            if action == "prompt-reply":
                if conv.resident_info or not conv.tmux_window_id:
                    self._send_json({"ok": False, "error": "no_active_terminal"}, status=400)
                    return
                expected_sig = str(body.get("prompt_sig") or "").strip()
                cur_pp, _ = _inspect_pane_state(
                    conv.tmux_window_id,
                    conv_id=conv.conv_id,
                    engine=conv.engine,
                )
                if expected_sig and _prompt_signature(cur_pp) != expected_sig:
                    self._send_json({"ok": False, "error": "prompt_stale", "detail": "该确认弹窗已变化或已关闭，请刷新后重试"}, status=409)
                    return
                opt_idx = body.get("option_index")
                opt_int = int(opt_idx) if opt_idx is not None and str(opt_idx).isdigit() else None
                raw_sel = body.get("selected_indices")
                sel_indices: Optional[List[int]] = None
                if isinstance(raw_sel, list):
                    sel_indices = [int(x) for x in raw_sel if str(x).isdigit() and int(x) >= 1]
                ok, res = _reply_interactive_prompt(
                    conv.tmux_window_id,
                    opt_int,
                    str(body.get("custom_text") or "").strip(),
                    str(body.get("key") or "").strip(),
                    selected_indices=sel_indices,
                    multi_select=bool(body.get("multi_select")),
                    cur_prompt=cur_pp,
                )
                self._send_json(res, status=200 if ok else 400)
                return

            if action == "keys":
                if conv.resident_info or not conv.tmux_window_id:
                    self._send_json({"ok": False, "error": "no_active_terminal"}, status=400)
                    return
                key = str(body.get("key") or "").strip()
                key_map = {
                    "ctrl_c": ["C-c"],
                    "esc": ["Escape"],
                    "tab": ["Tab"],
                    "shift_tab": ["BTab"],
                    "up": ["Up"],
                    "down": ["Down"],
                    "enter": ["Enter"],
                }
                if key == "usage":
                    subprocess.run(["tmux", "send-keys", "-t", conv.tmux_window_id, "-l", "/usage"], stderr=subprocess.DEVNULL)
                    time.sleep(0.08)
                    subprocess.run(["tmux", "send-keys", "-t", conv.tmux_window_id, "Enter"], stderr=subprocess.DEVNULL)
                    self._send_json({"ok": True, "key": key})
                    return
                if key == "redraw":
                    _hub._nudge_window_redraw(conv.tmux_window_id)
                    self._send_json({"ok": True, "key": key})
                    return
                if key not in key_map:
                    self._send_json({"ok": False, "error": "unsupported_key"}, status=400)
                    return
                subprocess.run(
                    ["tmux", "send-keys", "-t", conv.tmux_window_id, *key_map[key]],
                    stderr=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
                if key in ("esc", "ctrl_c"):
                    _record_manual_interrupt(conv.conv_id)
                    _wake_queue_dispatcher(conv.conv_id)
                flushed_queued = False
                if key in ("esc", "ctrl_c") and body.get("flush_queued"):
                    hint_raw = str(body.get("queued_hint") or "").strip()
                    hint_core = hint_raw.splitlines()[0].strip()[:12] if hint_raw else ""
                    if hint_core:
                        for _ in range(10):
                            time.sleep(0.15)
                            try:
                                cap = subprocess.check_output(
                                    ["tmux", "capture-pane", "-p", "-t", conv.tmux_window_id, "-S", "-15"],
                                    stderr=subprocess.DEVNULL,
                                    text=True,
                                    timeout=1.5,
                                )
                            except (subprocess.SubprocessError, FileNotFoundError):
                                break
                            matched = False
                            for ln in reversed(cap.splitlines()):
                                s_ln = ln.strip()
                                if (s_ln.startswith(">") or s_ln.startswith("›") or s_ln.startswith("❯")) and hint_core in s_ln:
                                    matched = True
                                    break
                            if matched:
                                time.sleep(0.08)
                                subprocess.run(
                                    ["tmux", "send-keys", "-t", conv.tmux_window_id, "Enter"],
                                    stderr=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL,
                                )
                                flushed_queued = True
                                break
                self._send_json({"ok": True, "key": key, "flushed_queued": flushed_queued})
                return

        self.send_error(HTTPStatus.NOT_FOUND)


def run_web_server(
    host: str = "0.0.0.0",
    port: int = 8765,
    tmux_session: str = _hub.TMUX_SESSION_DEFAULT,
    cwd: Optional[str] = None,
) -> None:
    default_cwd = os.path.abspath(cwd or os.getcwd())
    threading.Thread(target=_queue_dispatcher_loop, args=(tmux_session,), daemon=True).start()
    threading.Thread(target=_idle_auto_compact_loop, args=(tmux_session,), daemon=True).start()
    _hub.list_agy_models_live()
    httpd = AgyHubWebServer((host, port), tmux_session=tmux_session, default_cwd=default_cwd)
    sys.stderr.write(f"[agy-hub web] Listening on http://{host}:{port} (session={tmux_session}, cwd={default_cwd})\n")
    sys.stderr.flush()
    try:  # lets the local `agy-hub` CLI reach this Hub for cross-node list / send / new
        _hub.HUB_DATA_DIR.mkdir(parents=True, exist_ok=True)
        (_hub.HUB_DATA_DIR / "web.json").write_text(json.dumps({"port": httpd.server_address[1], "pid": os.getpid()}), encoding="utf-8")
    except OSError:
        pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def start_node_web_server(node_id: str, tmux_session: str, cwd: str) -> int:
    """Edge-node mode: serve the same API on an ephemeral 127.0.0.1 port in a background thread; returns the port."""
    _NODE_MODE.update(enabled=True, node_id=node_id)
    default_cwd = os.path.abspath(cwd)
    threading.Thread(target=_queue_dispatcher_loop, args=(tmux_session,), daemon=True).start()
    threading.Thread(target=_idle_auto_compact_loop, args=(tmux_session,), daemon=True).start()
    _hub.list_agy_models_live()
    httpd = AgyHubWebServer(("127.0.0.1", 0), tmux_session=tmux_session, default_cwd=default_cwd)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return int(httpd.server_address[1])


def main(argv: Optional[List[str]] = None) -> None:
    p = argparse.ArgumentParser(prog="agy-hub web", description="Run the AGY Hub WebApp (REST API + live WebSocket PTY).")
    p.add_argument("--host", default=os.environ.get("AGY_HUB_WEB_HOST", "0.0.0.0"), help="Bind host (default: 0.0.0.0)")
    p.add_argument("--port", type=int, default=int(os.environ.get("WSH_PORT") or os.environ.get("AGY_HUB_WEB_PORT") or "8765"), help="Listen port (default: $WSH_PORT or 8765)")
    p.add_argument("--session", default=_hub.TMUX_SESSION_DEFAULT, help=f"tmux base session (default: {_hub.TMUX_SESSION_DEFAULT})")
    p.add_argument("--cwd", default=None, help="Default workspace directory")
    p.add_argument("--set-password", nargs="?", const="", default=None, help="Set LAN access password in ~/.agy-hub/web-auth.json and exit (omit value to prompt)")
    args = p.parse_args(argv)
    if args.set_password is not None:
        pw = args.set_password if args.set_password else getpass.getpass("设置局域网访问密码 (至少4位): ")
        path = set_web_auth_password(pw)
        print(f"已启用局域网密码保护（本机 127.0.0.1 免密），配置已写入: {path}")
        return
    run_web_server(host=args.host, port=args.port, tmux_session=args.session, cwd=args.cwd)


if __name__ == "__main__":
    main()
