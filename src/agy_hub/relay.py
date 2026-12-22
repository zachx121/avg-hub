#!/usr/bin/env python3
"""
agy-hub multi-node relay (stdlib only).

Topology: the Abox web server is the Hub. Edge nodes (e.g. a Mac) run `agy-hub node connect`, which starts a
private copy of the same web server on 127.0.0.1 and dials OUT to the Hub over HTTPS long-polling (the Abox
gateway only accepts `Authorization: Bearer <ABOX_TOKEN>`, so no inbound port and no WebSocket is needed).

    browser / CLI --> Hub /api/sessions/<node>:<conv_id>/...  --(poll queue)-->  node  --> its local web.py
                                                                   <--(reply)--

Requests are forwarded verbatim, so every per-session API (messages / send / keys / prompt-reply / tasks /
new ...) works on a node exactly as on the Hub, with zero per-endpoint glue. Session ids are namespaced
`<node_id>:<conv_id>`; ids without a colon stay local to the Hub (fully backwards compatible).
"""
from __future__ import annotations

import collections
import gzip
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import secrets
import ssl
import subprocess
import tarfile
import threading
import time
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional, Tuple

POLL_WAIT_S = 25.0          # Hub holds an idle poll this long before answering with no work (s)
NODE_ONLINE_TTL_S = 60.0    # a node is online if it polled / posted within this window (s)
CALL_TIMEOUT_S = 45.0       # max wait for a node to answer one forwarded request (s)
LOCAL_NODE_ID = "abox"      # reserved id of the Hub itself
NODE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
NS_ID_RE = re.compile(r"^([a-z][a-z0-9-]{0,23}):(.+)$")
_ID_KEYS = ("conv_id", "spawned_by", "new_conv_id", "old_conv_id", "forked_from")

_PKG_DIR = pathlib.Path(__file__).resolve().parent
_BUNDLE_FILES = ("__init__.py", "hub.py", "web.py", "cc_state.py", "relay.py", "node.py", "statusline.py", "webpush.py", "web_ui.html")


def split_ns_id(conv_id: str) -> Tuple[str, str]:
    """'mac:abc' -> ('mac', 'abc'); 'abc' or 'abox:abc' -> ('', 'abc')."""
    m = NS_ID_RE.match(conv_id or "")
    if not m:
        return "", conv_id
    node, local = m.group(1), m.group(2)
    return ("" if node == LOCAL_NODE_ID else node), local


def prefix_ids(obj: Any, node_id: str) -> Any:
    """Namespace every conv_id / spawned_by inside a node's JSON answer with `<node_id>:`."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _ID_KEYS and isinstance(v, str) and v and not NS_ID_RE.match(v):
                out[k] = f"{node_id}:{v}"
            else:
                out[k] = prefix_ids(v, node_id)
        return out
    if isinstance(obj, list):
        return [prefix_ids(x, node_id) for x in obj]
    return obj


def _bundled_skill_path() -> Optional[pathlib.Path]:
    """Locate bundled agy-hub SKILL.md (either inside node bundle dir or repo skills/agy-hub/)."""
    for cand in (_PKG_DIR / "SKILL.md", _PKG_DIR.parent.parent / "skills" / "agy-hub" / "SKILL.md"):
        if cand.is_file():
            return cand
    return None


def _bundled_llmgw_skill_paths() -> Tuple[Optional[pathlib.Path], Optional[pathlib.Path]]:
    """Locate bundled llm-gateway SKILL.md and llmgw-run script."""
    skill_md = None
    for cand in (_PKG_DIR / "LLM_GATEWAY_SKILL.md", _PKG_DIR.parent.parent / "skills" / "llm-gateway" / "SKILL.md"):
        if cand.is_file():
            skill_md = cand
            break
    run_sh = None
    for cand in (_PKG_DIR / "llmgw-run", _PKG_DIR.parent.parent / "skills" / "llm-gateway" / "scripts" / "llmgw-run"):
        if cand.is_file():
            run_sh = cand
            break
    return skill_md, run_sh


def bundle_version() -> str:
    h = hashlib.sha1()
    for name in _BUNDLE_FILES:
        p = _PKG_DIR / name
        if p.is_file():
            h.update(name.encode())
            h.update(p.read_bytes())
    sp = _bundled_skill_path()
    if sp is not None:
        h.update(b"SKILL.md")
        h.update(sp.read_bytes())
    lg_md, lg_run = _bundled_llmgw_skill_paths()
    if lg_md is not None:
        h.update(b"LLM_GATEWAY_SKILL.md")
        h.update(lg_md.read_bytes())
    if lg_run is not None:
        h.update(b"llmgw-run")
        h.update(lg_run.read_bytes())
    return h.hexdigest()[:12]


def build_bundle() -> bytes:
    """tar.gz of the python package + bundled skills (no vendor assets)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in _BUNDLE_FILES:
            p = _PKG_DIR / name
            if p.is_file():
                tar.add(str(p), arcname=f"agy_hub/{name}")
        sp = _bundled_skill_path()
        if sp is not None:
            tar.add(str(sp), arcname="agy_hub/SKILL.md")
        lg_md, lg_run = _bundled_llmgw_skill_paths()
        if lg_md is not None:
            tar.add(str(lg_md), arcname="agy_hub/LLM_GATEWAY_SKILL.md")
        if lg_run is not None:
            tar.add(str(lg_run), arcname="agy_hub/llmgw-run")
    return buf.getvalue()


class _Node:
    def __init__(self, node_id: str):
        self.node_id = node_id
        self.info: Dict[str, Any] = {}
        self.caffeinate: Dict[str, Any] = {}
        self.sessions: List[Dict[str, Any]] = []
        self.sessions_ts = 0.0
        self.last_seen = 0.0
        self.queue: List[Dict[str, Any]] = []
        self.cond = threading.Condition()
        self.need_resync = True
        self.stats: "collections.deque[Dict[str, Any]]" = collections.deque(maxlen=30)  # recent call timings


class NodeRelay:
    """Hub side: node registry (tokens persisted in nodes.json) + long-poll request queue + reply rendezvous."""

    def __init__(self, data_dir: pathlib.Path):
        self._file = data_dir / "nodes.json"
        self._lock = threading.Lock()
        self._nodes: Dict[str, _Node] = {}
        self._pending: Dict[str, Dict[str, Any]] = {}  # rid -> {"event", "status", "body"}

    # ---- registry (persisted) ----
    def _load(self) -> Dict[str, Any]:
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: Dict[str, Any]) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self._file)

    def add(self, node_id: str, label: str = "") -> str:
        """Create (or rotate) a node and return its fresh plaintext token; only the sha256 is stored."""
        if not NODE_ID_RE.match(node_id) or node_id == LOCAL_NODE_ID:
            raise ValueError("node_id must match [a-z][a-z0-9-]{0,23} and not be 'abox'")
        token = secrets.token_urlsafe(24)
        with self._lock:
            data = self._load()
            data[node_id] = {
                "label": label or node_id,
                "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                "created_at": time.time(),
            }
            self._save(data)
        return token

    def rename(self, node_id: str, label: str) -> bool:
        clean = str(label or "").strip()[:40]
        if not clean:
            return False
        with self._lock:
            data = self._load()
            rec = data.get(node_id)
            if not isinstance(rec, dict):
                return False
            rec["label"] = clean
            self._save(data)
        return True

    def remove(self, node_id: str) -> bool:
        with self._lock:
            data = self._load()
            existed = data.pop(node_id, None) is not None
            self._save(data)
            self._nodes.pop(node_id, None)
        return existed

    def auth(self, node_id: str, token: str) -> bool:
        rec = self._load().get(node_id)
        if not isinstance(rec, dict) or not token:
            return False
        return secrets.compare_digest(rec.get("token_sha256", ""), hashlib.sha256(token.encode()).hexdigest())

    def _node(self, node_id: str) -> _Node:
        with self._lock:
            n = self._nodes.get(node_id)
            if n is None:
                n = self._nodes[node_id] = _Node(node_id)
            return n

    # ---- node-facing ----
    def register(self, node_id: str, info: Dict[str, Any]) -> None:
        n = self._node(node_id)
        n.info = info
        if isinstance(info.get("caffeinate"), dict):
            n.caffeinate = info["caffeinate"]
        n.last_seen = time.time()

    def snapshot(self, node_id: str, sessions: List[Dict[str, Any]], caffeinate: Optional[Dict[str, Any]] = None) -> None:
        n = self._node(node_id)
        n.sessions = sessions
        if isinstance(caffeinate, dict):
            n.caffeinate = caffeinate
        n.sessions_ts = n.last_seen = time.time()
        n.need_resync = False

    def set_caffeinate(self, node_id: str, status: Dict[str, Any]) -> None:
        if isinstance(status, dict):
            n = self._node(node_id)
            n.caffeinate = status

    def poll(self, node_id: str, wait: float = POLL_WAIT_S) -> Tuple[List[Dict[str, Any]], bool]:
        n = self._node(node_id)
        n.last_seen = time.time()
        deadline = time.time() + max(0.0, min(wait, 50.0))
        with n.cond:
            while not n.queue and time.time() < deadline:
                n.cond.wait(timeout=max(0.05, deadline - time.time()))
            items, n.queue = n.queue, []
        n.last_seen = time.time()
        with self._lock:
            for it in items:
                slot = self._pending.get(it.get("rid", ""))
                if slot is not None:
                    slot["t_pick"] = n.last_seen
        return items, (n.need_resync or not n.info)

    def reply(self, node_id: str, rid: str, status: int, body: Any, exec_ms: float = 0.0) -> None:
        self._node(node_id).last_seen = time.time()
        with self._lock:
            slot = self._pending.get(rid)
        if slot and slot.get("node") == node_id:
            slot["status"], slot["body"], slot["exec_ms"] = int(status or 502), body, float(exec_ms or 0)
            slot["event"].set()

    # ---- hub-facing ----
    def is_online(self, node_id: str) -> bool:
        n = self._nodes.get(node_id)
        return bool(n and time.time() - n.last_seen < NODE_ONLINE_TTL_S)

    def call(self, node_id: str, method: str, path: str, body: Any = None, timeout: float = CALL_TIMEOUT_S) -> Tuple[int, Any]:
        """Forward one HTTP request to a node and wait for its answer (status, parsed JSON)."""
        if not self.is_online(node_id):
            return 503, {"ok": False, "error": "node_offline", "detail": f"节点 {node_id} 当前不在线"}
        rid = uuid.uuid4().hex
        t0 = time.time()
        slot = {"event": threading.Event(), "node": node_id, "status": 504, "body": None, "t_pick": 0.0, "exec_ms": 0.0}
        with self._lock:
            self._pending[rid] = slot
        n = self._node(node_id)
        with n.cond:
            n.queue.append({"rid": rid, "method": method, "path": path, "body": body})
            n.cond.notify_all()
        try:
            if not slot["event"].wait(timeout):
                return 504, {"ok": False, "error": "node_timeout", "detail": f"节点 {node_id} 未在 {int(timeout)}s 内响应"}
            t1 = time.time()
            pick_ms = (slot["t_pick"] - t0) * 1000 if slot["t_pick"] else -1.0
            n.stats.append({
                "path": path.split("?")[0][-60:], "total_ms": round((t1 - t0) * 1000),
                "to_node_ms": round(pick_ms), "exec_ms": round(slot["exec_ms"]),
                "back_ms": round((t1 - t0) * 1000 - max(pick_ms, 0) - slot["exec_ms"]), "at": round(t1),
            })
            return slot["status"], slot["body"]
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def list_nodes(self) -> List[Dict[str, Any]]:
        out = []
        for node_id, rec in sorted(self._load().items()):
            n = self._nodes.get(node_id)
            info = n.info if n else {}
            out.append({
                "node_id": node_id,
                "label": rec.get("label") or node_id,
                "online": self.is_online(node_id),
                "last_seen": n.last_seen if n else 0.0,
                "session_count": len(n.sessions) if n else 0,
                "recent_calls": list(n.stats)[-10:] if n else [],
                **({"caffeinate": n.caffeinate} if (n and n.caffeinate) else {}),
                **{k: info.get(k) for k in ("hostname", "os", "version", "engines", "default_cwd", "tmux") if k in info},
            })
        return out

    def merged_sessions(self) -> List[Dict[str, Any]]:
        """Sessions of every online node, namespaced and tagged for the UI."""
        reg = self._load()
        out: List[Dict[str, Any]] = []
        for node_id, n in list(self._nodes.items()):
            if node_id not in reg or not self.is_online(node_id):
                continue
            label = (reg[node_id] or {}).get("label") or node_id
            for s in n.sessions:
                item = prefix_ids(s, node_id)
                item["node"] = node_id
                item["node_label"] = label
                out.append(item)
        return out


# ---------------------------------------------------------------------------------------------------------------
# Client side: used by the edge node daemon and by the `agy-hub` CLI to reach the Hub.
# ---------------------------------------------------------------------------------------------------------------

def node_config_path() -> pathlib.Path:
    base = pathlib.Path(os.environ.get("AGY_HUB_DATA_DIR", str(pathlib.Path.home() / ".agy-hub")))
    return base / "node.json"


def load_node_config() -> Dict[str, Any]:
    """{hub_url, node_id, node_token, abox_token} when this machine is an edge node, else {}."""
    try:
        cfg = json.loads(node_config_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(cfg, dict) or not cfg.get("hub_url") or not cfg.get("node_id"):
        return {}
    if os.environ.get("ABOX_TOKEN"):
        cfg["abox_token"] = os.environ["ABOX_TOKEN"]
    return cfg


def _local_hub_port() -> Optional[int]:
    """Port of the Hub web server on this machine (written by web.py at start; wsh as fallback)."""
    base = pathlib.Path(os.environ.get("AGY_HUB_DATA_DIR", str(pathlib.Path.home() / ".agy-hub")))
    try:
        rec = json.loads((base / "web.json").read_text(encoding="utf-8"))
        port = int(rec.get("port") or 0)
        if port:
            return port
    except Exception:
        pass
    try:
        out = subprocess.check_output(["wsh", "port", "agy-hub"], text=True, stderr=subprocess.DEVNULL, timeout=5)
        return int(out.strip())
    except Exception:
        return None


class HubClient:
    """Tiny JSON-over-HTTP(S) client. As an edge node it talks to the remote Hub through the Abox gateway;
    on the Hub machine itself it talks to the local web server."""

    GZIP_MIN_BYTES = 2048  # compress request bodies above this size

    def __init__(self, base_url: str, headers: Optional[Dict[str, str]] = None, gzip_body: bool = False):
        self.base = urllib.parse.urlsplit(base_url.rstrip("/") + "/")
        self.headers = headers or {}
        self.gzip_body = gzip_body
        self._ctx = ssl.create_default_context() if self.base.scheme == "https" else None
        self._tls = threading.local()  # one keep-alive connection per thread (poll loop, each worker)

    @classmethod
    def for_this_machine(cls) -> Optional["HubClient"]:
        cfg = load_node_config()
        if cfg:
            return cls.for_node(cfg)
        port = _local_hub_port()
        return cls(f"http://127.0.0.1:{port}/") if port else None

    @classmethod
    def for_node(cls, cfg: Dict[str, Any]) -> "HubClient":
        headers = {"X-Hub-Node-Id": cfg["node_id"], "X-Hub-Node-Token": cfg.get("node_token", "")}
        if cfg.get("abox_token"):
            headers["Authorization"] = "Bearer " + cfg["abox_token"]
        return cls(cfg["hub_url"], headers, gzip_body=True)

    def _conn(self, timeout: float) -> http.client.HTTPConnection:
        conn = getattr(self._tls, "conn", None)
        if conn is None:
            if self.base.scheme == "https":
                conn = http.client.HTTPSConnection(self.base.netloc, timeout=timeout, context=self._ctx)
            else:
                conn = http.client.HTTPConnection(self.base.netloc, timeout=timeout)
            self._tls.conn = conn
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        return conn

    def _drop(self) -> None:
        conn = getattr(self._tls, "conn", None)
        self._tls.conn = None
        if conn is not None:
            conn.close()

    def request(self, method: str, path: str, body: Any = None, timeout: float = 30.0) -> Tuple[int, Any]:
        """JSON request over a reused keep-alive connection; one transparent retry if the idle connection died."""
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs = dict(self.headers)
        hdrs["Accept-Encoding"] = "gzip"
        if data is not None:
            hdrs["Content-Type"] = "application/json"
            if self.gzip_body and len(data) >= self.GZIP_MIN_BYTES:
                data = gzip.compress(data, compresslevel=5)
                hdrs["Content-Encoding"] = "gzip"
        for attempt in (0, 1):
            fresh = getattr(self._tls, "conn", None) is None
            conn = self._conn(timeout)
            try:
                conn.request(method, self.base.path + path.lstrip("/"), body=data, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest, http.client.BadStatusLine,
                    ConnectionResetError, BrokenPipeError):
                self._drop()
                if attempt == 0 and not fresh:
                    continue  # server closed the idle keep-alive connection: retry once on a new one
                raise
            except Exception:
                self._drop()
                raise
            if resp.getheader("Connection", "").lower() == "close":
                self._drop()
            if resp.getheader("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                parsed = {"ok": False, "error": f"http_{resp.status}", "detail": raw[:300].decode("utf-8", "replace")}
            return resp.status, parsed
        raise RuntimeError("unreachable")
