#!/usr/bin/env python3
"""
`agy-hub node connect`: run this machine (e.g. a Mac) as an edge node of the Abox AGY Hub.

- Starts a private copy of the AGY Hub web API on 127.0.0.1 (same code as the Hub, so discovery of local
  agy / codex / claude sessions, transcript parsing, send / new / keys all behave identically).
- Dials OUT to the Hub over HTTPS long-polling through the Abox gateway (Authorization: Bearer <ABOX_TOKEN>),
  executes each forwarded request against the private server and posts the answer back.
- Pushes a session snapshot whenever the local session list changes (and a keep-alive one periodically).
- Self-updates from the Hub bundle when the Hub's code version changes (launchd restarts us).

Config: ~/.agy-hub/node.json  {"hub_url", "node_id", "node_token", "abox_token"}  (mode 600).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import pathlib
import platform
import shutil
import socket
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

_THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(_THIS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR.parent))

from agy_hub import relay as _relay  # noqa: E402

SNAPSHOT_EVERY_S = 3.0        # how often the local session list is checked for changes (s)
SNAPSHOT_KEEPALIVE_S = 30.0   # push a snapshot at least this often even without changes (s)
BACKOFF_S = (1, 2, 5, 15, 30)  # reconnect delays after consecutive failures (s)
WORKERS = 8                   # forwarded requests executed in parallel


def _log(msg: str) -> None:
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


class EdgeNode:
    def __init__(self, cfg: Dict[str, Any], cwd: str, tmux_session: str, auto_update: bool):
        self.cfg = cfg
        self.node_id = cfg["node_id"]
        self.hub = _relay.HubClient.for_node(cfg)
        self.cwd = cwd
        self.tmux_session = tmux_session
        self.auto_update = auto_update
        self.local: Optional[_relay.HubClient] = None
        self.pool = ThreadPoolExecutor(max_workers=WORKERS)
        self._snap_hash = ""
        self._snap_ts = 0.0
        self._force_snapshot = threading.Event()

    # ---- lifecycle ----
    def run(self) -> None:
        from agy_hub import web as _web

        if (_THIS_DIR / ".node-bundle").exists():
            _ensure_cli_wrapper()
            _ensure_skill_links()

        port = _web.start_node_web_server(self.node_id, self.tmux_session, self.cwd)
        self.local = _relay.HubClient(f"http://127.0.0.1:{port}/")
        _log(f"[node {self.node_id}] local API on 127.0.0.1:{port}, hub {self.cfg['hub_url']}")
        threading.Thread(target=self._snapshot_loop, daemon=True).start()
        fails = 0
        registered = False
        while True:
            try:
                if not registered:
                    self._register()
                    registered = True
                    self._force_snapshot.set()
                    _log(f"[node {self.node_id}] ✅ 本机 ({socket.gethostname()}) 已在 AGY Hub 上线, 可在 App 中查看和新建本机对话")
                status, res = self.hub.request("GET", f"api/node/poll?wait={_relay.POLL_WAIT_S:g}", timeout=_relay.POLL_WAIT_S + 20)
                if status != 200:
                    raise RuntimeError(self._explain(status, res))
                if res.get("resync"):
                    registered = False  # Hub restarted: re-register and re-push the snapshot
                for req in res.get("requests") or []:
                    self.pool.submit(self._execute, req)
                fails = 0
            except Exception as e:  # network blip, gateway 502/503 while the Hub app wakes up, etc.
                registered = False
                delay = BACKOFF_S[min(fails, len(BACKOFF_S) - 1)]
                fails += 1
                _log(f"[node {self.node_id}] hub unreachable ({e}); retry in {delay}s")
                time.sleep(delay)

    @staticmethod
    def _explain(status: int, res: Any) -> str:
        if status == 401:
            return "401 网关拒绝: ABOX_TOKEN 无效或已轮换 (MyBox Settings 重新生成后更新 ~/.agy-hub/node.json)"
        if status == 403:
            return "403 节点令牌无效: 在 AGY Hub 设置 -> 节点里重新生成安装命令"
        detail = res.get("detail") or res.get("error") if isinstance(res, dict) else res
        return f"HTTP {status}: {str(detail)[:200]}"

    def _register(self) -> None:
        from agy_hub import web as _web
        info = {
            "hostname": socket.gethostname(),
            "os": f"{platform.system()} {platform.release()}",
            "version": _relay.bundle_version(),
            "default_cwd": self.cwd,
            "tmux": bool(shutil.which("tmux")),
            "engines": [e for e in ("agy", "codex", "claude") if shutil.which(e)],
            "python": platform.python_version(),
            "caffeinate": _web.get_caffeinate_status(),
        }
        status, res = self.hub.request("POST", "api/node/register", {"info": info}, timeout=20)
        if status != 200:
            raise RuntimeError(self._explain(status, res))
        hub_ver = str(res.get("hub_version") or "")
        # Only installs made by node_install.sh carry the marker; never overwrite a git checkout.
        managed = (_THIS_DIR / ".node-bundle").exists()
        if self.auto_update and managed and hub_ver and hub_ver != info["version"]:
            self._self_update(hub_ver)

    def _self_update(self, hub_ver: str) -> None:
        """Replace our package files with the Hub's bundle and exit; launchd (KeepAlive) restarts the new code."""
        try:
            conn_status, raw = self._fetch_bundle()
            if conn_status != 200 or not raw:
                _log(f"[node] self-update skipped: bundle HTTP {conn_status}")
                return
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
                for m in tar.getmembers():
                    name = pathlib.PurePosixPath(m.name)
                    if not m.isfile() or name.parent.name != "agy_hub" or len(name.parts) != 2:
                        continue
                    data = tar.extractfile(m).read()  # type: ignore[union-attr]
                    tmp = _THIS_DIR / (name.name + ".new")
                    tmp.write_bytes(data)
                    tmp.replace(_THIS_DIR / name.name)
            _log(f"[node] updated to hub version {hub_ver}; restarting")
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as e:
            _log(f"[node] self-update failed: {e}")

    def _fetch_bundle(self):
        import http.client
        import ssl

        base = self.hub.base
        conn = http.client.HTTPSConnection(base.netloc, timeout=60, context=ssl.create_default_context()) \
            if base.scheme == "https" else http.client.HTTPConnection(base.netloc, timeout=60)
        try:
            conn.request("GET", base.path + "api/node/bundle.tar.gz", headers=self.hub.headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    # ---- work ----
    def _execute(self, req: Dict[str, Any]) -> None:
        rid = str(req.get("rid") or "")
        method = str(req.get("method") or "GET").upper()
        path = str(req.get("path") or "/")
        t0 = time.time()
        try:
            status, body = self.local.request(method, path, req.get("body") if method == "POST" else None, timeout=40)  # type: ignore[union-attr]
        except Exception as e:
            status, body = 502, {"ok": False, "error": "node_local_error", "detail": str(e)}
        exec_ms = (time.time() - t0) * 1000
        try:
            self.hub.request("POST", "api/node/reply", {"rid": rid, "status": status, "body": body, "exec_ms": exec_ms}, timeout=30)
        except Exception as e:
            _log(f"[node] reply {rid[:8]} failed: {e}")
        if method == "POST":
            self._force_snapshot.set()  # new / rename / archive ... show up immediately

    def _snapshot_loop(self) -> None:
        from agy_hub import web as _web
        while True:
            forced = self._force_snapshot.wait(SNAPSHOT_EVERY_S)
            self._force_snapshot.clear()
            if forced:
                time.sleep(0.6)  # let a just-launched session appear on disk
            try:
                status, res = self.local.request("GET", "api/sessions?all_workspaces=1", timeout=20)  # type: ignore[union-attr]
                if status != 200:
                    continue
                sessions = res.get("sessions") or []
                caff = _web.get_caffeinate_status()
                caff_sig = (bool(caff.get("active")), int(caff.get("pid") or 0), round(float(caff.get("expires_at") or 0)))
                digest = hashlib.sha1(json.dumps([sessions, caff_sig], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                if forced or digest != self._snap_hash or time.time() - self._snap_ts > SNAPSHOT_KEEPALIVE_S:
                    st, _ = self.hub.request("POST", "api/node/snapshot", {"sessions": sessions, "caffeinate": caff}, timeout=30)
                    if st == 200:
                        self._snap_hash, self._snap_ts = digest, time.time()
            except Exception as e:
                _log(f"[node] snapshot failed: {e}")


def _ensure_cli_wrapper() -> None:
    """Point ~/.local/bin/agy-hub at this bundle. A stale standalone copy of the old single-file agy-hub there
    (no node routing: `list` misses other machines, `send abox:...` fails) is moved aside to *.bak-<ts>."""
    path = pathlib.Path.home() / ".local" / "bin" / "agy-hub"
    want = f'#!/bin/sh\n# agy-hub-node-wrapper\nexec "{sys.executable}" "{_THIS_DIR / "hub.py"}" "$@"\n'
    try:
        cur = path.read_text(encoding="utf-8", errors="replace") if path.exists() else None
        if cur == want:
            return
        if cur is not None and "agy-hub-node-wrapper" not in cur:
            if "agy-hub: Lightweight terminal multi-conversation manager" not in cur[:400]:
                return  # someone else's command: leave it alone
            bak = path.with_name(f"agy-hub.bak-{time.strftime('%Y%m%d%H%M%S')}")
            path.rename(bak)
            _log(f"[node] 旧版单文件 agy-hub 已移到 {bak}, 改用节点自带的 CLI")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(want, encoding="utf-8")
        path.chmod(0o755)
    except Exception as e:
        _log(f"[node] 更新 {path} 失败: {e}")


def _ensure_skill_links() -> None:
    """Install/sync the bundled agy-hub SKILL.md into ~/.agents/skills/agy-hub and ~/.claude/skills/agy-hub."""
    src_skill = _THIS_DIR / "SKILL.md"
    if not src_skill.is_file():
        return
    skill_dir = pathlib.Path.home() / ".agy-hub" / "skill"
    try:
        skill_dir.mkdir(parents=True, exist_ok=True)
        link_md = skill_dir / "SKILL.md"
        if link_md.is_symlink() or link_md.exists():
            if not (link_md.is_symlink() and link_md.resolve() == src_skill.resolve()):
                link_md.unlink()
                link_md.symlink_to(src_skill)
        else:
            link_md.symlink_to(src_skill)
        for base in (pathlib.Path.home() / ".agents" / "skills", pathlib.Path.home() / ".claude" / "skills"):
            base.mkdir(parents=True, exist_ok=True)
            dst = base / "agy-hub"
            if dst.is_symlink():
                if dst.resolve() != skill_dir.resolve():
                    dst.unlink()
                    dst.symlink_to(skill_dir)
            elif not dst.exists():
                dst.symlink_to(skill_dir)
                _log(f"[node] 已安装 agy-hub skill: {dst} -> {skill_dir}")
    except Exception as e:
        _log(f"[node] 同步 agy-hub skill 失败: {e}")

    # Also sync bundled llm-gateway skill + llmgw-run helper if present
    lg_src = _THIS_DIR / "LLM_GATEWAY_SKILL.md"
    if lg_src.is_file():
        lg_dir = pathlib.Path.home() / ".agy-hub" / "llm-gateway-skill"
        try:
            lg_dir.mkdir(parents=True, exist_ok=True)
            lg_md = lg_dir / "SKILL.md"
            if lg_md.is_symlink() or lg_md.exists():
                if not (lg_md.is_symlink() and lg_md.resolve() == lg_src.resolve()):
                    lg_md.unlink()
                    lg_md.symlink_to(lg_src)
            else:
                lg_md.symlink_to(lg_src)
            lg_run_src = _THIS_DIR / "llmgw-run"
            if lg_run_src.is_file():
                try:
                    os.chmod(lg_run_src, 0o755)
                except OSError:
                    pass
                sc_dir = lg_dir / "scripts"
                sc_dir.mkdir(parents=True, exist_ok=True)
                sc_link = sc_dir / "llmgw-run"
                if sc_link.is_symlink() or sc_link.exists():
                    if not (sc_link.is_symlink() and sc_link.resolve() == lg_run_src.resolve()):
                        sc_link.unlink()
                        sc_link.symlink_to(lg_run_src)
                else:
                    sc_link.symlink_to(lg_run_src)
            for base in (pathlib.Path.home() / ".agents" / "skills", pathlib.Path.home() / ".claude" / "skills"):
                base.mkdir(parents=True, exist_ok=True)
                dst = base / "llm-gateway"
                if dst.is_symlink():
                    if dst.resolve() != lg_dir.resolve():
                        dst.unlink()
                        dst.symlink_to(lg_dir)
                elif not dst.exists():
                    dst.symlink_to(lg_dir)
                    _log(f"[node] 已安装 llm-gateway skill: {dst} -> {lg_dir}")
        except Exception as e:
            _log(f"[node] 同步 llm-gateway skill 失败: {e}")


def cmd_node(argv) -> None:
    p = argparse.ArgumentParser(prog="agy-hub node", description="Run this machine as an edge node of the Abox AGY Hub.")
    sub = p.add_subparsers(dest="action")
    c = sub.add_parser("connect", help="Connect to the Hub and serve local agents (foreground; launchd keeps it alive)")
    c.add_argument("--cwd", default="~/workspace", help="Default workspace for new conversations (default: ~/workspace; created if missing)")
    c.add_argument("--session", default="agy-hub", help="tmux base session for AGY / Codex (default: agy-hub)")
    c.add_argument("--no-update", action="store_true", help="Do not self-update from the Hub bundle")
    sub.add_parser("status", help="Show node config and the Hub's node list")
    args = p.parse_args(argv)

    cfg = _relay.load_node_config()
    if not cfg:
        sys.stderr.write(f"error: {_relay.node_config_path()} missing; run the install command from AGY Hub 设置 -> 节点\n")
        sys.exit(2)
    if args.action == "status":
        status, res = _relay.HubClient.for_node(cfg).request("GET", "api/nodes", timeout=20)
        print(json.dumps({"config": {k: cfg[k] for k in ("hub_url", "node_id")}, "http": status, **(res if isinstance(res, dict) else {})},
                         ensure_ascii=False, indent=2))
        return
    if args.action != "connect":
        p.print_help()
        return
    cwd = os.path.abspath(os.path.expanduser(args.cwd))
    os.makedirs(cwd, exist_ok=True)  # CC 后台会话不信任 $HOME 本身, 默认放在其子目录
    EdgeNode(cfg, cwd, args.session, auto_update=not args.no_update).run()
