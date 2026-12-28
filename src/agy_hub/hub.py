#!/usr/bin/env python3
"""
agy-hub: Lightweight terminal multi-conversation manager for Antigravity CLI (agy).

Features:
- Live Working / Completed conversation list (inspired by Claude Code's agents TUI)
- Reads latest renamed titles from ~/.gemini/antigravity-cli/annotations/*.pbtxt
  (with protobuf octal/UTF-8 unescaping) + conversation_summaries.db
- Instant switching between parallel agy sessions via tmux (keeps sessions alive)
- Inline rename (r / F2), search (/), new session prompt (n / Tab), archive toggle (a)
- Zero external dependencies (Python 3 stdlib only)
"""

from __future__ import annotations

import argparse
import curses
import datetime
import fcntl
import http.client
import json
import locale
import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import threading
import subprocess
import sys
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

# In root devbox/container environments (non-interactive launch skips .bashrc),
# Claude Code refuses --dangerously-skip-permissions unless IS_SANDBOX=1 is set.
if hasattr(os, "geteuid") and os.geteuid() == 0:
    os.environ.setdefault("IS_SANDBOX", "1")

# Engine-specific data directory (AGY / Antigravity)
APP_DATA_DIR = pathlib.Path(
    os.environ.get("ANTIGRAVITY_APP_DATA_DIR", str(pathlib.Path.home() / ".gemini" / "antigravity-cli"))
)
DB_PATH = APP_DATA_DIR / "conversation_summaries.db"
ANNOTATIONS_DIR = APP_DATA_DIR / "annotations"
PRESENCE_DIR = APP_DATA_DIR / "presence"

# Engine-neutral Hub state directory (single config point for future rename)
HUB_APP_NAME = "agy-hub"
HUB_DATA_DIR = pathlib.Path(
    os.environ.get("AGY_HUB_DATA_DIR", str(pathlib.Path.home() / f".{HUB_APP_NAME}"))
)
AUDIT_LOG_PATH = HUB_DATA_DIR / "messages.jsonl"
EXT_META_PATH = HUB_DATA_DIR / "ext-meta.json"
HUB_TASKS_DIR = HUB_DATA_DIR / "tasks"
HUB_RESOURCES_DIR = HUB_DATA_DIR / "resources"
PIN_ORDER_PATH = HUB_DATA_DIR / "pin-order.json"
QUICK_ACTIONS_PATH = HUB_DATA_DIR / "quick-actions.json"


def _migrate_legacy_hub_data() -> None:
    """One-time idempotent migration from legacy ~/.gemini/antigravity-cli/agy-hub-* to HUB_DATA_DIR."""
    legacy_pairs = (
        (APP_DATA_DIR / "agy-hub-messages.jsonl", AUDIT_LOG_PATH),
        (APP_DATA_DIR / "agy-hub-ext-meta.json", EXT_META_PATH),
        (APP_DATA_DIR / "agy-hub-tasks", HUB_TASKS_DIR),
        (APP_DATA_DIR / "agy-hub-resources", HUB_RESOURCES_DIR),
        (APP_DATA_DIR / "agy-hub-pin-order.json", PIN_ORDER_PATH),
        (APP_DATA_DIR / "agy-hub-quick-actions.json", QUICK_ACTIONS_PATH),
    )
    need_any = any(src.exists() and not dst.exists() for src, dst in legacy_pairs)
    if not need_any:
        return
    try:
        HUB_DATA_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(HUB_DATA_DIR, 0o700)
    except OSError:
        return
    for src, dst in legacy_pairs:
        if src.exists() and not dst.exists():
            try:
                shutil.move(str(src), str(dst))
            except OSError:
                pass


_migrate_legacy_hub_data()

CODEX_HOME = pathlib.Path(os.environ.get("CODEX_HOME", str(pathlib.Path.home() / ".codex")))
TMUX_SESSION_DEFAULT = HUB_APP_NAME


# ---------------------------------------------------------------------------
# Display width helpers (proper CJK wide-character handling for curses)
# ---------------------------------------------------------------------------

def char_width(ch: str) -> int:
    if not ch or ord(ch) < 32 or ord(ch) == 127:
        return 0
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    return 2 if ea in ("W", "F") else 1


def display_width(text: str) -> int:
    return sum(char_width(c) for c in text)


def truncate_display(text: str, max_cols: int, ellipsis: str = "...") -> str:
    if max_cols <= 0:
        return ""
    if display_width(text) <= max_cols:
        return text
    ell_w = display_width(ellipsis)
    if max_cols <= ell_w:
        return ellipsis[:max_cols]
    target = max_cols - ell_w
    out: List[str] = []
    cur = 0
    for ch in text:
        w = char_width(ch)
        if cur + w > target:
            break
        out.append(ch)
        cur += w
    return "".join(out) + ellipsis


def pad_display(text: str, cols: int) -> str:
    t = truncate_display(text, cols)
    w = display_width(t)
    if w < cols:
        return t + (" " * (cols - w))
    return t


_FW_PUNCT_TRANS = str.maketrans({
    "\u2026": "...",  # …
    "\uff0c": ",",    # ，
    "\u3002": ".",    # 。
    "\uff1a": ":",    # ：
    "\uff1b": ";",    # ；
    "\u3001": ",",    # 、
    "\uff1f": "?",    # ？
    "\uff01": "!",    # ！
    "\uff08": "(",    # （
    "\uff09": ")",    # ）
    "\u3000": " ",    # fullwidth space
})


def sanitize_one_line(text: str) -> str:
    if not text:
        return ""
    # Normalize fullwidth/ambiguous CJK punctuation so xterm.js/browser terminals never drift right-aligned columns
    text = text.translate(_FW_PUNCT_TRANS)
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text


# ---------------------------------------------------------------------------
# Protobuf text-format (.pbtxt) annotation reader / writer
# ---------------------------------------------------------------------------

_PBTXT_STR_RE = re.compile(r'(?:^|\s)title\s*:\s*"((?:[^"\\]|\\.)*)"')
_PBTXT_BOOL_RE = {
    "archived": re.compile(r'(?:^|\s)archived\s*:\s*(true|false)'),
    "pinned": re.compile(r'(?:^|\s)pinned\s*:\s*(true|false)'),
    "starred": re.compile(r'(?:^|\s)starred\s*:\s*(true|false)'),
}


def decode_pbtxt_string(raw: str) -> str:
    """Decode protobuf text-format string literal (handles octal UTF-8 \\346\\213\\233, \\xhh, \\n, \\\")."""
    buf = bytearray()
    i = 0
    n = len(raw)
    simple = {
        "a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11,
        "\\": ord("\\"), '"': ord('"'), "'": ord("'"),
    }
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in simple:
                buf.append(simple[nxt])
                i += 2
            elif nxt in "01234567":
                end = min(i + 4, n)
                j = i + 1
                while j < end and raw[j] in "01234567":
                    j += 1
                buf.append(int(raw[i + 1 : j], 8) & 0xFF)
                i = j
            elif nxt == "x" and i + 3 < n:
                try:
                    buf.append(int(raw[i + 2 : i + 4], 16) & 0xFF)
                    i += 4
                except ValueError:
                    buf.extend(ch.encode("utf-8"))
                    i += 1
            elif nxt == "u" and i + 5 < n:
                try:
                    buf.extend(chr(int(raw[i + 2 : i + 6], 16)).encode("utf-8"))
                    i += 6
                except ValueError:
                    buf.extend(ch.encode("utf-8"))
                    i += 1
            else:
                buf.extend(nxt.encode("utf-8"))
                i += 2
        else:
            buf.extend(ch.encode("utf-8"))
            i += 1
    return buf.decode("utf-8", errors="replace")


def encode_pbtxt_string(text: str) -> str:
    """Encode a Python string into protobuf text-format quoted string."""
    out: List[str] = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def read_annotation(conv_id: str) -> Dict[str, object]:
    result: Dict[str, object] = {"title": "", "archived": False, "pinned": False, "starred": False}
    path = ANNOTATIONS_DIR / f"{conv_id}.pbtxt"
    if not path.is_file():
        return result
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    m = _PBTXT_STR_RE.search(content)
    if m:
        result["title"] = decode_pbtxt_string(m.group(1))
    for k, pat in _PBTXT_BOOL_RE.items():
        bm = pat.search(content)
        if bm:
            result[k] = bm.group(1) == "true"
    return result


def write_annotation_title(conv_id: str, new_title: str) -> bool:
    """Update title in annotations/<conv_id>.pbtxt while preserving all other fields."""
    try:
        ANNOTATIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = ANNOTATIONS_DIR / f"{conv_id}.pbtxt"
        encoded = f"title:{encode_pbtxt_string(new_title)}"
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="replace")
            if _PBTXT_STR_RE.search(content):
                # Replace only the title:"..." token, keeping leading whitespace intact
                new_content = re.sub(
                    r'(^|\s)title\s*:\s*"(?:[^"\\]|\\.)*"',
                    lambda m: m.group(1) + encoded,
                    content,
                    count=1,
                )
            else:
                sep = "\n" if content and not content.endswith("\n") else ""
                new_content = content + sep + encoded + "\n"
        else:
            new_content = encoded + "\n"
        tmp = path.with_suffix(".pbtxt.tmp")
        tmp.write_text(new_content, encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
        return True
    except OSError:
        return False


def write_annotation_bool(conv_id: str, field_name: str, value: bool) -> bool:
    """Set a boolean field (e.g. `pinned`, `archived`) in annotations/<conv_id>.pbtxt while preserving all other fields."""
    try:
        ANNOTATIONS_DIR.mkdir(parents=True, exist_ok=True)
        path = ANNOTATIONS_DIR / f"{conv_id}.pbtxt"
        val_str = "true" if value else "false"
        encoded = f"{field_name}:{val_str}"
        pat = _PBTXT_BOOL_RE[field_name]
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="replace")
            if pat.search(content):
                new_content = re.sub(
                    rf"(^|\s){field_name}\s*:\s*(?:true|false)",
                    lambda m: m.group(1) + encoded,
                    content,
                    count=1,
                )
            else:
                sep = "\n" if content and not content.endswith("\n") else ""
                new_content = content + sep + encoded + "\n"
        else:
            new_content = encoded + "\n"
        tmp = path.with_suffix(".pbtxt.tmp")
        tmp.write_text(new_content, encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
        return True
    except OSError:
        return False


def write_annotation_pinned(conv_id: str, pinned: bool) -> bool:
    return write_annotation_bool(conv_id, "pinned", pinned)


def write_annotation_archived(conv_id: str, archived: bool) -> bool:
    return write_annotation_bool(conv_id, "archived", archived)


def _load_ext_meta() -> Dict[str, Dict[str, Any]]:
    if not EXT_META_PATH.is_file():
        return {}
    try:
        data = json.loads(EXT_META_PATH.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_ext_meta_field(uid: str, key: str, value: Any) -> bool:
    """Persist hub-local title/pinned/archived overrides for non-agy engines without touching their DBs."""
    try:
        EXT_META_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = _load_ext_meta()
        entry = data.get(uid) if isinstance(data.get(uid), dict) else {}
        entry[key] = value
        data[uid] = entry
        tmp = EXT_META_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(EXT_META_PATH)
        return True
    except OSError:
        return False


def save_conv_title(conv: "Conversation", new_title: str) -> bool:
    if conv.engine == "agy":
        return write_annotation_title(conv.conv_id, new_title)
    return _save_ext_meta_field(conv.uid, "title", new_title)


def save_conv_pinned(conv: "Conversation", pinned: bool) -> bool:
    if conv.engine == "agy":
        return write_annotation_pinned(conv.conv_id, pinned)
    return _save_ext_meta_field(conv.uid, "pinned", pinned)


def save_conv_archived(conv: "Conversation", archived: bool) -> bool:
    if conv.engine == "agy":
        return write_annotation_archived(conv.conv_id, archived)
    return _save_ext_meta_field(conv.uid, "archived", archived)


def save_spawned_by(conv_id: str, parent_id: str) -> bool:
    """Persist which conversation spawned `conv_id` (works uniformly for AGY/Codex/Claude)."""
    if not conv_id or not parent_id or conv_id == parent_id:
        return False
    return _save_ext_meta_field(conv_id, "spawned_by", parent_id)


def get_spawned_by(conv_id: str) -> str:
    """Return the parent conversation_id that spawned `conv_id`, or empty string."""
    if not conv_id:
        return ""
    data = _load_ext_meta()
    keys = [conv_id, f"agy:{conv_id}", f"codex:{conv_id}", f"claude:{conv_id}"]
    if len(conv_id) > 8:
        short = conv_id[:8]
        keys.extend([short, f"claude:{short}"])
    for k in keys:
        entry = data.get(k)
        if isinstance(entry, dict) and entry.get("spawned_by"):
            return str(entry["spawned_by"]).strip()
    return ""


def sync_claude_resume_fork(
    old_conv_id: str,
    resume_stdout: str,
    fallback_title: str = "",
    wait_sec: float = 3.0,
) -> Tuple[str, str]:
    """Handle `claude --bg --resume <old_id>` when Claude forks a new session ID.

    Claude Code's `--bg --resume` may start a copy with a fresh sessionId instead of
    reusing `old_conv_id`. When that happens, inherit `spawned_by` / `title` / `pinned`
    from the old session onto the new one, update `pin-order.json`, and archive the
    superseded shell so COUNCIL / sidebar never split or drift.

    Returns `(effective_conv_id, effective_short_id)`.
    """
    if not old_conv_id:
        return old_conv_id, old_conv_id[:8]
    m = re.search(r"\b([0-9a-f]{8}(?:-[0-9a-f-]{28})?)\b", (resume_stdout or "").strip())
    bg_id = m.group(1) if m else ""
    if not bg_id or old_conv_id.startswith(bg_id) or bg_id.startswith(old_conv_id):
        return old_conv_id, old_conv_id[:8]

    # Resolve full UUID from `claude agents --json` (or `--all`), fallback to project jsonl
    new_conv_id = bg_id if len(bg_id) >= 32 else ""
    claude_bin = shutil.which("claude")
    deadline = time.time() + max(0.0, wait_sec)
    while not new_conv_id and claude_bin and time.time() <= deadline:
        for extra in ([], ["--all"]):
            try:
                out = subprocess.check_output(
                    [claude_bin, "agents", "--json", *extra],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=3.0,
                )
                items = json.loads(out)
                if isinstance(items, list):
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        it_bg = str(it.get("id") or "").strip()
                        it_sid = str(it.get("sessionId") or "").strip()
                        if it_sid and (it_bg == bg_id or it_sid.startswith(bg_id)):
                            new_conv_id = it_sid
                            break
            except Exception:
                pass
            if new_conv_id:
                break
        if not new_conv_id:
            time.sleep(0.25)

    if not new_conv_id:
        proj_root = pathlib.Path.home() / ".claude" / "projects"
        if proj_root.is_dir():
            for jp in proj_root.glob(f"*/{bg_id}*.jsonl"):
                new_conv_id = jp.stem
                break

    if not new_conv_id or new_conv_id == old_conv_id:
        return old_conv_id, old_conv_id[:8]

    # Inherit metadata (spawned_by, title, pinned) from old session
    data = _load_ext_meta()
    parent_id = get_spawned_by(old_conv_id)
    if parent_id:
        save_spawned_by(new_conv_id, parent_id)

    old_uid = f"claude:{old_conv_id}"
    new_uid = f"claude:{new_conv_id}"
    old_ov = data.get(old_uid) if isinstance(data.get(old_uid), dict) else {}
    inherited_title = str(old_ov.get("title") or fallback_title or "").strip()
    if inherited_title:
        _save_ext_meta_field(new_uid, "title", inherited_title)
    if old_ov.get("pinned"):
        _save_ext_meta_field(new_uid, "pinned", True)
        pin_order_path = HUB_DATA_DIR / "pin-order.json"
        try:
            if pin_order_path.is_file():
                order = json.loads(pin_order_path.read_text(encoding="utf-8"))
                if isinstance(order, list) and old_conv_id in order:
                    order = [new_conv_id if x == old_conv_id else x for x in order]
                    pin_order_path.write_text(json.dumps(order, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # Migrate project assignment, workspace milestones & resources onto the forked session
    projects_path = HUB_DATA_DIR / "session-projects.json"
    try:
        if projects_path.is_file():
            pdata = json.loads(projects_path.read_text(encoding="utf-8"))
            assigns = pdata.get("assignments") if isinstance(pdata, dict) else None
            if isinstance(assigns, dict) and old_conv_id in assigns:
                proj_name = assigns.pop(old_conv_id)
                if proj_name:
                    assigns[new_conv_id] = proj_name
                orders = pdata.get("item_orders")
                if isinstance(orders, dict):
                    for pk, arr in orders.items():
                        if isinstance(arr, list) and old_conv_id in arr:
                            orders[pk] = [new_conv_id if x == old_conv_id else x for x in arr]
                tmp_p = projects_path.with_suffix(".tmp")
                tmp_p.write_text(json.dumps(pdata, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp_p, projects_path)
    except Exception:
        pass
    try:
        ms, _ = load_hub_tasklist(old_conv_id)
        if ms:
            save_hub_tasklist(new_conv_id, ms)
    except Exception:
        pass
    try:
        res_items, _ = load_hub_resources(old_conv_id)
        if res_items:
            save_hub_resources(new_conv_id, res_items, preserve_user_renamed=False)
    except Exception:
        pass

    # Archive the superseded old shell (new session already contains its full transcript)
    _save_ext_meta_field(old_uid, "archived", True)
    return new_conv_id, new_conv_id[:8]


def _parent_pid(pid: int) -> int:
    """Parent PID: /proc on Linux, `ps` on macOS (no procfs there)."""
    try:
        stat_txt = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat_txt.rfind(")")
        return int(stat_txt[rparen + 2 :].split()[1]) if rparen != -1 else 0
    except OSError:
        out = subprocess.check_output(["ps", "-o", "ppid=", "-p", str(pid)], stderr=subprocess.DEVNULL, text=True, timeout=2)
        return int(out.strip() or 0)


def _detect_caller_conv_id() -> str:
    """Detect the calling conversation ID across AGY, Codex, and Claude Code."""
    cid = (
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        or os.environ.get("CODEX_THREAD_ID", "").strip()
        or os.environ.get("CLAUDE_SESSION_ID", "").strip()
    )
    if cid:
        return cid
    # Claude Code writes ~/.claude/sessions/<pid>.json for every live session; walk ancestor PIDs.
    sessions_dir = pathlib.Path.home() / ".claude" / "sessions"
    if sessions_dir.is_dir():
        pid = os.getpid()
        for _ in range(12):
            if pid <= 1:
                break
            meta_file = sessions_dir / f"{pid}.json"
            if meta_file.is_file():
                try:
                    info = json.loads(meta_file.read_text(encoding="utf-8", errors="replace"))
                    sid = str(info.get("sessionId") or "").strip()
                    if sid:
                        return sid
                except Exception:
                    pass
            try:
                ppid = _parent_pid(pid)
                if ppid <= 1 or ppid == pid:
                    break
                pid = ppid
            except Exception:
                break
    # Fallback: tmux pane metadata tagged by agy-hub
    if os.environ.get("TMUX_PANE"):
        try:
            uid_val = subprocess.check_output(
                ["tmux", "display-message", "-p", "-t", os.environ["TMUX_PANE"], "#{@agy_conv_id}"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            ).strip()
            if ":" in uid_val:
                return uid_val.split(":", 1)[1].strip()
            if uid_val:
                return uid_val
        except Exception:
            pass
    return ""


_HUB_TASK_STATUS_ALIASES = {
    "done": "done",
    "completed": "done",
    "complete": "done",
    "finished": "done",
    "ok": "done",
    "x": "done",
    "in_progress": "in_progress",
    "in-progress": "in_progress",
    "inprogress": "in_progress",
    "doing": "in_progress",
    "running": "in_progress",
    "wip": "in_progress",
    "active": "in_progress",
    "failed": "failed",
    "fail": "failed",
    "error": "failed",
    "skipped": "skipped",
    "skip": "skipped",
    "pending": "pending",
    "todo": "pending",
}


def _normalize_task_status(raw: str) -> str:
    return _HUB_TASK_STATUS_ALIASES.get(str(raw or "").strip().lower(), "pending")


def _parse_task_spec(spec: str) -> Dict[str, Any]:
    """Parse 'title:status' (only split on trailing :status when suffix is a known status alias)."""
    text = str(spec or "").strip()
    status = "pending"
    if ":" in text:
        head, tail = text.rsplit(":", 1)
        tail_key = tail.strip().lower()
        if head.strip() and tail_key in _HUB_TASK_STATUS_ALIASES:
            text = head.strip()
            status = _HUB_TASK_STATUS_ALIASES[tail_key]
    return {"title": text, "status": status}


def _hub_task_file(conv_id: str) -> Optional[pathlib.Path]:
    safe = re.sub(r"[^0-9A-Za-z._-]", "", str(conv_id or "").strip())
    if not safe:
        return None
    return HUB_TASKS_DIR / f"{safe}.json"


def _derive_parent_status(children: List[Dict[str, Any]]) -> str:
    statuses = [str(c.get("status") or "pending") for c in children]
    if not statuses:
        return "pending"
    if all(s in ("done", "skipped") for s in statuses):
        return "done"
    if any(s == "in_progress" for s in statuses):
        return "in_progress"
    if any(s in ("done", "skipped") for s in statuses):
        return "in_progress"
    if any(s == "failed" for s in statuses):
        return "failed"
    return "pending"


def _normalize_milestone_items(raw_steps: Any) -> List[Dict[str, Any]]:
    """Normalize 1- or 2-level milestones (top-level + optional `children`), deriving parent status."""
    if not isinstance(raw_steps, list):
        return []
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_steps, 1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("subject") or "").strip()
        if not title:
            continue
        raw_children = item.get("children")
        if raw_children is None:
            raw_children = item.get("subtasks") or item.get("items")
        norm_children: List[Dict[str, Any]] = []
        if isinstance(raw_children, list):
            for cidx, c in enumerate(raw_children, 1):
                if isinstance(c, str):
                    c = _parse_task_spec(c)
                if not isinstance(c, dict):
                    continue
                ctitle = str(c.get("title") or c.get("subject") or "").strip()
                if not ctitle:
                    continue
                crec: Dict[str, Any] = {
                    "id": f"{idx}.{cidx}",
                    "title": ctitle,
                    "status": _normalize_task_status(str(c.get("status") or "pending")),
                }
                cdesc = str(c.get("description") or c.get("note") or "").strip()
                if cdesc:
                    crec["description"] = cdesc[:320]
                norm_children.append(crec)
        status = _derive_parent_status(norm_children) if norm_children else _normalize_task_status(str(item.get("status") or "pending"))
        rec: Dict[str, Any] = {
            "id": str(idx),
            "title": title,
            "status": status,
        }
        desc = str(item.get("description") or item.get("note") or "").strip()
        if desc and not norm_children:
            rec["description"] = desc[:320]
        if norm_children:
            rec["children"] = norm_children
        out.append(rec)
    return out


def load_hub_tasklist(conv_id: str) -> Tuple[List[Dict[str, Any]], float]:
    """Load engine-agnostic 2-level milestones written via `agy-hub milestone`."""
    fp = _hub_task_file(conv_id)
    if not fp or not fp.is_file():
        return [], 0.0
    try:
        st = fp.stat()
        obj = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return [], 0.0
    raw_steps = obj.get("steps") if isinstance(obj, dict) else obj
    out = _normalize_milestone_items(raw_steps)
    updated_at = float(obj.get("updated_at") or st.st_mtime) if isinstance(obj, dict) else float(st.st_mtime)
    return out, updated_at


def save_hub_tasklist(conv_id: str, steps: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], float]:
    fp = _hub_task_file(conv_id)
    if not fp:
        raise ValueError("invalid conv_id")
    norm = _normalize_milestone_items(steps)
    now = time.time()
    fp.parent.mkdir(parents=True, exist_ok=True)
    tmp = fp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"updated_at": now, "steps": norm}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(fp)
    return norm, now


def cmd_tasks(argv: List[str]) -> None:
    """Engine-agnostic 2-level milestone CLI: agy-hub milestone {set|add|update|list|clear}."""
    p = argparse.ArgumentParser(
        prog="agy-hub milestone",
        description="Manage engine-agnostic 2-level project milestones shown in the AGY Hub right drawer.",
    )
    p.add_argument("action", choices=["set", "add", "update", "list", "clear"], help="Action to perform")
    p.add_argument("items", nargs="*", help="Items ('title:status' for set, '<title> [status]' for add, '<id|parent.child> <status> [title]' for update)")
    p.add_argument("--conv", default="", help="Target conversation ID (defaults to current conversation)")
    p.add_argument("--parent", default="", help="Parent 1-based milestone ID when adding a child item (e.g. --parent 2)")
    p.add_argument("--note", default="", help="Optional short note / date / key takeaway (shown on leaf/child items)")
    p.add_argument("--json", dest="json_payload", default="", help="JSON array of {title, status?, description?, children?} for 'set', or JSON output for 'list'")
    p.add_argument("--stdin", action="store_true", help="Read JSON array from stdin for 'set'")
    args = p.parse_args(argv)

    conv_id = args.conv.strip() or _detect_caller_conv_id()
    if not conv_id:
        print("Error: could not detect current conversation ID. Pass --conv <conv_id>.", file=sys.stderr)
        sys.exit(1)

    if args.action == "list":
        steps, updated_at = load_hub_tasklist(conv_id)
        if args.json_payload == "1" or "--json" in argv:
            print(json.dumps({"conv_id": conv_id, "updated_at": updated_at, "steps": steps}, ensure_ascii=False, indent=2))
            return
        if not steps:
            print("(empty milestones)")
            return
        ico = {"done": "✓", "in_progress": "●", "failed": "✕", "skipped": "–", "pending": "○"}
        for s in steps:
            children = s.get("children") or []
            if children:
                cdone = sum(1 for c in children if c["status"] in ("done", "skipped"))
                print(f"{s['id']}. {ico.get(s['status'], '○')} [{s['status']}] {s['title']} ({cdone}/{len(children)})")
                for c in children:
                    cnote = f"  ({c['description']})" if c.get("description") else ""
                    print(f"   {c['id']} {ico.get(c['status'], '○')} [{c['status']}] {c['title']}{cnote}")
            else:
                note = f"  ({s['description']})" if s.get("description") else ""
                print(f"{s['id']}. {ico.get(s['status'], '○')} [{s['status']}] {s['title']}{note}")
        return

    if args.action == "clear":
        fp = _hub_task_file(conv_id)
        if fp and fp.is_file():
            try:
                fp.unlink()
            except OSError:
                pass
        print(f"Cleared milestones for {conv_id[:8]}")
        return

    if args.action == "set":
        steps_in: List[Dict[str, Any]] = []
        raw_json_str = sys.stdin.read().strip() if args.stdin else args.json_payload
        if raw_json_str:
            raw = json.loads(raw_json_str)
            if not isinstance(raw, list):
                print("Error: --json / --stdin must be a JSON array", file=sys.stderr)
                sys.exit(1)
            steps_in = [x for x in raw if isinstance(x, dict)]
        else:
            for spec in args.items:
                rec = _parse_task_spec(spec)
                if rec["title"]:
                    steps_in.append(rec)
        saved, _ = save_hub_tasklist(conv_id, steps_in)
        done_cnt = sum(1 for x in saved if x["status"] in ("done", "skipped"))
        print(f"Updated milestones ({done_cnt}/{len(saved)}) for {conv_id[:8]}")
        return

    if args.action == "add":
        if not args.items:
            print("Usage: agy-hub milestone add [--parent <id>] \"<title>\" [status] [--note \"...\"]", file=sys.stderr)
            sys.exit(1)
        steps, _ = load_hub_tasklist(conv_id)
        if len(args.items) >= 2 and args.items[-1].strip().lower() in _HUB_TASK_STATUS_ALIASES:
            title = " ".join(args.items[:-1]).strip()
            status = _normalize_task_status(args.items[-1])
        else:
            rec = _parse_task_spec(" ".join(args.items))
            title, status = rec["title"], rec["status"]
        new_rec: Dict[str, Any] = {"title": title, "status": status}
        if args.note.strip():
            new_rec["description"] = args.note.strip()
        parent_id = args.parent.strip().lstrip("#")
        if parent_id:
            parent = next((s for i, s in enumerate(steps) if str(s.get("id")) == parent_id or str(i + 1) == parent_id), None)
            if parent is None:
                print(f"Error: parent milestone #{parent_id} not found (total {len(steps)})", file=sys.stderr)
                sys.exit(1)
            parent.setdefault("children", []).append(new_rec)
            saved, _ = save_hub_tasklist(conv_id, steps)
            sp = next(s for i, s in enumerate(saved) if str(s.get("id")) == parent_id or str(i + 1) == parent_id)
            print(f"Added sub-milestone #{sp['children'][-1]['id']} [{status}] {title}")
            return
        steps.append(new_rec)
        saved, _ = save_hub_tasklist(conv_id, steps)
        print(f"Added milestone #{len(saved)} [{status}] {title}")
        return

    if args.action == "update":
        if len(args.items) < 2:
            print("Usage: agy-hub milestone update <id|parent.child> <status> [new_title] [--note \"...\"]", file=sys.stderr)
            sys.exit(1)
        idx_str, new_status = args.items[0].strip().lstrip("#"), _normalize_task_status(args.items[1])
        new_title = " ".join(args.items[2:]).strip() if len(args.items) > 2 else ""
        steps, _ = load_hub_tasklist(conv_id)
        target = None
        if "." in idx_str:
            p_id, c_id = idx_str.split(".", 1)
            parent = next((s for i, s in enumerate(steps) if str(s.get("id")) == p_id or str(i + 1) == p_id), None)
            if parent is not None:
                children = parent.get("children") or []
                for ci, c in enumerate(children):
                    if str(c.get("id")) == idx_str or str(ci + 1) == c_id:
                        target = c
                        break
        else:
            for i, s in enumerate(steps):
                if str(s.get("id")) == idx_str or str(i + 1) == idx_str:
                    target = s
                    break
        if target is None:
            print(f"Error: milestone #{idx_str} not found", file=sys.stderr)
            sys.exit(1)
        target["status"] = new_status
        if new_title:
            target["title"] = new_title
        if args.note.strip():
            target["description"] = args.note.strip()
        saved, _ = save_hub_tasklist(conv_id, steps)
        done_cnt = sum(1 for x in saved if x["status"] in ("done", "skipped"))
        print(f"Updated milestone #{idx_str} -> {new_status} ({done_cnt}/{len(saved)})")
        return


_HUB_RESOURCE_GROUP_ALIASES = {
    "online": "线上资源",
    "线上": "线上资源",
    "线上资源": "线上资源",
    "webapp": "WebApp",
    "web": "WebApp",
    "doc": "文档",
    "docs": "文档",
    "文档": "文档",
    "code": "代码与数据",
    "data": "代码与数据",
    "repo": "代码与数据",
    "dir": "代码与数据",
    "代码与数据": "代码与数据",
    "other": "其他",
    "其他": "其他",
}


def _norm_resource_group(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return "其他"
    return _HUB_RESOURCE_GROUP_ALIASES.get(s.lower(), s)


def _hub_resource_file(conv_id: str) -> Optional[pathlib.Path]:
    safe = re.sub(r"[^0-9A-Za-z._-]", "", str(conv_id or "").strip())
    if not safe:
        return None
    return HUB_RESOURCES_DIR / f"{safe}.json"


def _res_identity_key(rec: Dict[str, Any]) -> str:
    tgt = str(rec.get("target") or "").strip()
    if tgt:
        return f"t:{tgt}"
    links = rec.get("links")
    if isinstance(links, list) and links:
        urls = [str(lk.get("url") or "").strip() for lk in links if isinstance(lk, dict) and str(lk.get("url") or "").strip()]
        if urls:
            return "l:" + "|".join(urls)
    return ""


def _normalize_resource_item(item: Any, rid: str, *, include_group: bool = True) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    title = str(item.get("title") or item.get("name") or "").strip()
    target = str(item.get("target") or item.get("url") or item.get("path") or "").strip()
    raw_links = item.get("links")
    links: List[Dict[str, str]] = []
    if isinstance(raw_links, list):
        for lk in raw_links:
            if not isinstance(lk, dict):
                continue
            l_url = str(lk.get("url") or lk.get("target") or lk.get("href") or lk.get("path") or "").strip()
            if not l_url:
                continue
            l_label = str(lk.get("label") or lk.get("name") or lk.get("title") or "").strip()[:24]
            if not l_label:
                l_label = "链接"
            links.append({"label": l_label, "url": l_url})
    if not title and not target and not links:
        return None
    if not title:
        title = target or links[0]["label"]
    rec: Dict[str, Any] = {"id": rid}
    if include_group:
        rec["group"] = _norm_resource_group(item.get("group"))
    rec["title"] = title
    rec["target"] = target
    if links:
        rec["links"] = links
    tag = str(item.get("tag") or item.get("type") or "").strip()[:20]
    if tag:
        rec["tag"] = tag
    desc = str(item.get("description") or item.get("note") or "").strip()
    if desc:
        rec["description"] = desc[:240]
    if item.get("user_renamed"):
        rec["user_renamed"] = True
    return rec


def _normalize_resources(raw_items: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_items, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in raw_items:
        rid = str(len(out) + 1)
        rec = _normalize_resource_item(item, rid, include_group=True)
        if not rec:
            continue
        raw_children = item.get("children") if isinstance(item, dict) else None
        if isinstance(raw_children, list) and raw_children:
            children: List[Dict[str, Any]] = []
            for ch in raw_children:
                cid = f"{rid}.{len(children) + 1}"
                crec = _normalize_resource_item(ch, cid, include_group=False)
                if crec:
                    children.append(crec)
            if children:
                rec["children"] = children
        out.append(rec)
    return out


def _iter_resource_records(items: List[Dict[str, Any]]):
    for rec in items:
        yield rec
        for ch in (rec.get("children") or []):
            if isinstance(ch, dict):
                yield ch


def load_hub_resources(conv_id: str) -> Tuple[List[Dict[str, Any]], float]:
    fp = _hub_resource_file(conv_id)
    if not fp or not fp.is_file():
        return [], 0.0
    try:
        st = fp.stat()
        obj = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return [], 0.0
    raw_items = obj.get("resources") if isinstance(obj, dict) else obj
    out = _normalize_resources(raw_items)
    updated_at = float(obj.get("updated_at") or st.st_mtime) if isinstance(obj, dict) else float(st.st_mtime)
    return out, updated_at


def save_hub_resources(
    conv_id: str,
    items: List[Dict[str, Any]],
    *,
    preserve_user_renamed: bool = True,
) -> Tuple[List[Dict[str, Any]], float]:
    fp = _hub_resource_file(conv_id)
    if not fp:
        raise ValueError("invalid conv_id")
    norm = _normalize_resources(items)
    if preserve_user_renamed:
        existing, _ = load_hub_resources(conv_id)
        renamed_by_key = {
            _res_identity_key(r): r["title"]
            for r in _iter_resource_records(existing)
            if r.get("user_renamed") and _res_identity_key(r)
        }
        if renamed_by_key:
            for rec in _iter_resource_records(norm):
                key = _res_identity_key(rec)
                if key and key in renamed_by_key and not rec.get("user_renamed"):
                    rec["title"] = renamed_by_key[key]
                    rec["user_renamed"] = True
    now = time.time()
    fp.parent.mkdir(parents=True, exist_ok=True)
    tmp = fp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"updated_at": now, "resources": norm}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(fp)
    return norm, now


def rename_hub_resource(
    conv_id: str,
    new_title: str,
    *,
    res_id: str = "",
    target: str = "",
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], float]:
    clean_title = str(new_title or "").strip()
    if not clean_title:
        raise ValueError("empty_title")
    existing, _ = load_hub_resources(conv_id)
    matched: Optional[Dict[str, Any]] = None
    rid = str(res_id or "").strip()
    tgt = str(target or "").strip()
    all_recs = list(_iter_resource_records(existing))
    for rec in all_recs:
        if rid and str(rec.get("id") or "") == rid and (not tgt or rec.get("target") == tgt):
            matched = rec
            break
    if matched is None and tgt:
        for rec in all_recs:
            if rec.get("target") == tgt:
                matched = rec
                break
    if matched is None and rid:
        for rec in all_recs:
            if str(rec.get("id") or "") == rid:
                matched = rec
                break
    if matched is None:
        return None, existing, 0.0
    matched["title"] = clean_title[:160]
    matched["user_renamed"] = True
    saved, now = save_hub_resources(conv_id, existing, preserve_user_renamed=False)
    return matched, saved, now


def cmd_resources(argv: List[str]) -> None:
    """Engine-agnostic project resources CLI: agy-hub resource {set|add|remove|list|clear}."""
    p = argparse.ArgumentParser(
        prog="agy-hub resource",
        description="Manage project resources (webapps, docs, repos, data dirs) shown in AGY Hub Workspace drawer.",
    )
    p.add_argument("action", choices=["set", "add", "remove", "rm", "list", "clear"], help="Action to perform")
    p.add_argument("items", nargs="*", help="Arguments: add '<title>' '<url_or_path>'; remove '<id_or_target>'")
    p.add_argument("--conv", default="", help="Target conversation ID (defaults to current conversation)")
    p.add_argument("--group", default="", help="2nd-level section name: 线上资源|WebApp|文档|代码与数据 (or custom group name)")
    p.add_argument("--tag", "--type", dest="tag", default="", help="Optional short badge label (e.g. Dorado, Merlin, Cron, MD, 飞书, Repo)")
    p.add_argument("--note", default="", help="Optional short description")
    p.add_argument("--parent", default="", help="For 'add': attach as a child of an existing resource (by parent id, title, or target)")
    p.add_argument("--link", action="append", default=[], help="Repeatable multi-link entry for 'add': 'LABEL=URL' (e.g. --link 'ROW=https://...' --link 'EU=https://...')")
    p.add_argument("--json", dest="json_payload", default="", help="JSON array for 'set', or JSON output for 'list'")
    p.add_argument("--stdin", action="store_true", help="Read JSON array from stdin for 'set'")
    args = p.parse_args(argv)

    conv_id = args.conv.strip() or _detect_caller_conv_id()
    if not conv_id:
        print("Error: could not detect current conversation ID. Pass --conv <conv_id>.", file=sys.stderr)
        sys.exit(1)

    def _fmt_res_dest(r: Dict[str, Any]) -> str:
        dest_parts: List[str] = []
        if r.get("target"):
            dest_parts.append(str(r["target"]))
        if r.get("links"):
            dest_parts.append(" ".join(f"[{lk['label']}]({lk['url']})" for lk in r["links"]))
        return " | ".join(dest_parts)

    if args.action == "list":
        res, updated_at = load_hub_resources(conv_id)
        if args.json_payload == "1" or "--json" in argv:
            print(json.dumps({"conv_id": conv_id, "updated_at": updated_at, "resources": res}, ensure_ascii=False, indent=2))
            return
        if not res:
            print("(empty resources)")
            return
        for r in res:
            note = f"  ({r['description']})" if r.get("description") else ""
            grp = r.get("group", "其他")
            tag = f"/{r['tag']}" if r.get("tag") else ""
            renamed_flag = " [用户改名]" if r.get("user_renamed") else ""
            dest = _fmt_res_dest(r)
            print(f"{r['id']}. [{grp}{tag}] {r['title']}{renamed_flag} -> {dest}{note}")
            for ch in (r.get("children") or []):
                cnote = f"  ({ch['description']})" if ch.get("description") else ""
                ctag = f"[{ch['tag']}] " if ch.get("tag") else ""
                crenamed = " [用户改名]" if ch.get("user_renamed") else ""
                cdest = _fmt_res_dest(ch)
                print(f"   {ch['id']}. {ctag}{ch['title']}{crenamed} -> {cdest}{cnote}")
        return

    if args.action == "clear":
        fp = _hub_resource_file(conv_id)
        if fp and fp.is_file():
            try:
                fp.unlink()
            except OSError:
                pass
        print(f"Cleared resources for {conv_id[:8]}")
        return

    if args.action == "set":
        raw_json_str = sys.stdin.read().strip() if args.stdin else args.json_payload
        if not raw_json_str:
            print("Usage: agy-hub resource set --stdin < resources.json  (or --json '[...]')", file=sys.stderr)
            sys.exit(1)
        raw = json.loads(raw_json_str)
        if not isinstance(raw, list):
            print("Error: --json / --stdin must be a JSON array", file=sys.stderr)
            sys.exit(1)
        saved, _ = save_hub_resources(conv_id, [x for x in raw if isinstance(x, dict)])
        print(f"Updated resources ({len(saved)}) for {conv_id[:8]}")
        return

    if args.action == "add":
        parsed_links: List[Dict[str, str]] = []
        for raw_lk in (args.link or []):
            if "=" not in raw_lk:
                print(f"Error: --link must be 'LABEL=URL', got: {raw_lk}", file=sys.stderr)
                sys.exit(1)
            l_lbl, l_url = raw_lk.split("=", 1)
            l_lbl, l_url = l_lbl.strip(), l_url.strip()
            if not l_url:
                continue
            parsed_links.append({"label": l_lbl or "链接", "url": l_url})
        if parsed_links:
            if len(args.items) < 1:
                print('Usage: agy-hub resource add "<title>" [url] --link "ROW=https://..." --link "EU=https://..." --group "<分组>" [--tag "<标签>"] [--parent "<id_or_target>"]', file=sys.stderr)
                sys.exit(1)
            title = args.items[0].strip()
            target = args.items[1].strip() if len(args.items) >= 2 else ""
        else:
            if len(args.items) < 2:
                print('Usage: agy-hub resource add "<title>" "<url_or_path>" --group "<分组>" [--tag "<标签>"] [--note "..."] [--parent "<id_or_target>"]', file=sys.stderr)
                sys.exit(1)
            title, target = args.items[0].strip(), args.items[1].strip()
        res, _ = load_hub_resources(conv_id)
        new_rec: Dict[str, Any] = {"title": title, "target": target}
        if not args.parent.strip():
            new_rec["group"] = _norm_resource_group(args.group)
        if parsed_links:
            new_rec["links"] = parsed_links
        if args.tag.strip():
            new_rec["tag"] = args.tag.strip()
        if args.note.strip():
            new_rec["description"] = args.note.strip()
        new_key = _res_identity_key(new_rec)
        parent_needle = args.parent.strip().lstrip("#")
        if parent_needle:
            parent_rec: Optional[Dict[str, Any]] = None
            for r in res:
                if str(r.get("id")) == parent_needle or r.get("target") == parent_needle or r.get("title") == parent_needle:
                    parent_rec = r
                    break
            if parent_rec is None:
                print(f"Error: parent resource '{parent_needle}' not found", file=sys.stderr)
                sys.exit(1)
            children = list(parent_rec.get("children") or [])
            updated = False
            for ch in children:
                same = (target and ch.get("target") == target) or (new_key and _res_identity_key(ch) == new_key)
                if same:
                    ch["title"] = title
                    if parsed_links:
                        ch["links"] = parsed_links
                    if args.tag.strip():
                        ch["tag"] = args.tag.strip()
                    if args.note.strip():
                        ch["description"] = args.note.strip()
                    updated = True
                    break
            if not updated:
                children.append(new_rec)
            parent_rec["children"] = children
            saved, _ = save_hub_resources(conv_id, res)
            print(f"{'Updated' if updated else 'Added'} child resource under #{parent_rec['id']} ({parent_rec['title']}): {title}")
            return
        updated = False
        for r in res:
            same = (target and r.get("target") == target) or (new_key and _res_identity_key(r) == new_key)
            if same:
                r["title"] = title
                if parsed_links:
                    r["links"] = parsed_links
                if args.group.strip():
                    r["group"] = _norm_resource_group(args.group)
                if args.tag.strip():
                    r["tag"] = args.tag.strip()
                if args.note.strip():
                    r["description"] = args.note.strip()
                updated = True
                break
        if not updated:
            res.append(new_rec)
        saved, _ = save_hub_resources(conv_id, res)
        print(f"{'Updated' if updated else 'Added'} resource ({len(saved)} total): {title}")
        return

    if args.action in ("remove", "rm"):
        if not args.items:
            print("Usage: agy-hub resource remove <id_or_target>", file=sys.stderr)
            sys.exit(1)
        needle = args.items[0].strip().lstrip("#")
        res, _ = load_hub_resources(conv_id)
        def _matches_needle(r: Dict[str, Any]) -> bool:
            if str(r.get("id")) == needle or r.get("target") == needle:
                return True
            for lk in (r.get("links") or []):
                if isinstance(lk, dict) and lk.get("url") == needle:
                    return True
            return False
        removed_any = False
        kept: List[Dict[str, Any]] = []
        for r in res:
            if _matches_needle(r):
                removed_any = True
                continue
            children = r.get("children")
            if isinstance(children, list) and children:
                kept_ch = [ch for ch in children if not _matches_needle(ch)]
                if len(kept_ch) != len(children):
                    removed_any = True
                    if kept_ch:
                        r["children"] = kept_ch
                    else:
                        r.pop("children", None)
            kept.append(r)
        if not removed_any:
            print(f"Error: resource '{needle}' not found", file=sys.stderr)
            sys.exit(1)
        saved, _ = save_hub_resources(conv_id, kept)
        print(f"Removed resource '{needle}' ({len(saved)} remaining)")
        return


# ---------------------------------------------------------------------------
# Conversation data model & Multi-Engine Adapters (AGY, Codex, ...)
# ---------------------------------------------------------------------------

@dataclass
class Conversation:
    conv_id: str
    title: str
    summary: str
    workspace: str
    workspace_short: str
    status: str
    step_count: int
    last_modified: Optional[datetime.datetime]
    engine: str = "agy"
    model_label: str = ""
    is_open_lock: bool = False
    is_running: bool = False
    tmux_window_id: Optional[str] = None
    tmux_window_index: Optional[str] = None
    pinned: bool = False
    starred: bool = False
    archived: bool = False
    resident_info: Optional[Dict[str, str]] = None
    llmgw_app: str = ""

    @property
    def uid(self) -> str:
        """Unique key across engines (plain conv_id for agy to stay 100% backwards-compatible)."""
        return self.conv_id if self.engine == "agy" else f"{self.engine}:{self.conv_id}"

    @property
    def is_working(self) -> bool:
        return self.is_running or self.is_open_lock or (self.tmux_window_id is not None) or (self.resident_info is not None)


def _find_codex_state_db() -> Optional[pathlib.Path]:
    """Find highest-numbered $CODEX_HOME/state_*.sqlite (compatible across Codex versions on Linux & macOS)."""
    if not CODEX_HOME.is_dir():
        return None
    candidates: List[Tuple[int, pathlib.Path]] = []
    try:
        for p in CODEX_HOME.iterdir():
            m = re.fullmatch(r"state_(\d+)\.sqlite", p.name)
            if m and p.is_file():
                candidates.append((int(m.group(1)), p))
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def available_engines() -> List[str]:
    """Return list of locally available CLI agent engines in priority order."""
    engines: List[str] = ["agy"]
    if shutil.which("codex") or _find_ttadk_bin() or _find_codex_state_db() is not None:
        engines.append("codex")
    return engines


def engine_badge(engine: str) -> str:
    return {"agy": "[AGY]", "codex": "[Codex]", "claude": "[CC]", "cursor": "[Cursor]", "gemini": "[Gemini]"}.get(engine, f"[{engine}]")


DEFAULT_LLMGW_APP = (os.environ.get("AGY_HUB_LLMGW_APP") or "bric_feed_zt").strip() or "bric_feed_zt"
DEFAULT_LLMGW_BASE_URL = (os.environ.get("LLMGW_BASE_URL") or "https://llmbox-global.byteintl.net").strip().rstrip("/")
_AGY_LLMGW_STRIP_VARS = (
    "AGY_LLM_GATEWAY_URL",
    "AGY_LLM_GATEWAY_API_KEY",
    "AGY_LLM_GATEWAY_HEADERS",
    "AGY_LLM_GATEWAY_WIRE_PROTOCOL",
    "AGY_LLM_GATEWAY_MODELS",
    "AGY_LLM_GATEWAY_TIER_PRO",
    "AGY_LLM_GATEWAY_TIER_FLASH",
    "AGY_LLM_GATEWAY_TIER_FLASH_LITE",
)


def _find_ttadk_bin() -> str:
    found = shutil.which("ttadk")
    if found:
        return found
    for cand in (
        pathlib.Path.home() / ".npm-global" / "bin" / "ttadk",
        pathlib.Path.home() / ".local" / "bin" / "ttadk",
        pathlib.Path("/opt/homebrew/bin/ttadk"),
        pathlib.Path("/usr/local/bin/ttadk"),
    ):
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            pass
    return ""


def _is_llmbox_codex_wrapper(codex_bin: str) -> bool:
    """Return True if `codex` is Abox's llmbox wrapper script (e.g. exec $HOME/.llmbox/bin/codex-launcher)."""
    if not codex_bin:
        return False
    try:
        p = pathlib.Path(codex_bin)
        if p.is_file() and p.stat().st_size <= 4096:
            head = p.read_text(encoding="utf-8", errors="ignore")[:512]
            if "codex-launcher" in head or ".llmbox" in head or "ttadk" in head:
                return True
    except OSError:
        pass
    return False


def _default_codex_cmd() -> List[str]:
    """Resolve base command for Codex: honor AGY_HUB_CODEX_CMD, keep Abox llmbox wrapper, else prefer `ttadk codex`."""
    override = (os.environ.get("AGY_HUB_CODEX_CMD") or "").strip()
    if override:
        return shlex.split(override)
    codex_bin = shutil.which("codex") or ""
    if codex_bin and _is_llmbox_codex_wrapper(codex_bin):
        return ["codex"]
    ttadk_bin = _find_ttadk_bin()
    if ttadk_bin:
        return [ttadk_bin, "codex"]
    return ["codex"]


def _is_ttadk_codex_cmd(base: List[str]) -> bool:
    return len(base) >= 2 and pathlib.Path(base[0]).name == "ttadk" and base[1] == "codex"


def _read_ttadk_sso_token(allow_cli: bool = False) -> Tuple[str, str]:
    """Return (raw_sso_token, expires_at_iso) for TTADK personal quota, or ('', '') if missing/expired."""
    if allow_cli:
        ttadk_bin = _find_ttadk_bin()
        if ttadk_bin:
            try:
                out = subprocess.check_output(
                    [ttadk_bin, "auth", "token", "sso", "--format", "json"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=8,
                )
                obj = json.loads(out)
                tok = str(obj.get("token") or "").strip()
                exp = str(obj.get("expiresAt") or obj.get("expires_at") or "").strip()
                if tok:
                    return tok, exp
            except Exception:
                pass
    auth_file = pathlib.Path.home() / ".ttadk" / "auth.json"
    try:
        if not auth_file.is_file():
            return "", ""
        data = json.loads(auth_file.read_text(encoding="utf-8", errors="replace"))
        cred = (data.get("credentials") or {}).get("BYTEDANCE_SSO_TOKEN")
        if isinstance(cred, dict):
            tok = str(cred.get("value") or cred.get("token") or "").strip()
            exp = str(cred.get("expires_at") or cred.get("expiresAt") or "").strip()
        elif isinstance(cred, str):
            tok, exp = cred.strip(), ""
        else:
            return "", ""
        if not tok:
            return "", ""
        if exp:
            try:
                exp_dt = datetime.datetime.fromisoformat(exp.replace("Z", "+00:00"))
                if exp_dt.timestamp() <= time.time() + 60:
                    return "", exp
            except Exception:
                pass
        return tok, exp
    except Exception:
        return "", ""


def _has_llmgw_app_sk(name: str) -> bool:
    if not name:
        return False
    if (os.environ.get("LLMGW_APP_SK") or "").strip():
        return True
    env_file = pathlib.Path.home() / ".config" / "llmbox" / "apps" / f"{name}.env"
    try:
        if env_file.is_file() and os.access(env_file, os.R_OK):
            return True
    except OSError:
        pass
    return False


def available_llmgw_sources() -> List[Dict[str, Any]]:
    """Return available company-quota LLMGateway sources for AGY (TTADK personal SSO and/or project SK)."""
    sources: List[Dict[str, Any]] = []
    tok, exp = _read_ttadk_sso_token(allow_cli=False)
    if tok:
        item: Dict[str, Any] = {"id": "ttadk", "label": "TTADK", "desc": "公司个人配额 · SSO"}
        if exp:
            item["expires_at"] = exp
        sources.append(item)
    if _has_llmgw_app_sk(DEFAULT_LLMGW_APP):
        sources.append({
            "id": DEFAULT_LLMGW_APP,
            "label": DEFAULT_LLMGW_APP,
            "desc": "LLMGateway 项目 SK",
        })
    return sources


def available_llmgw_app(app: Optional[str] = None) -> str:
    """Return configured LLM-Gateway source name if readable/authenticated, else empty string."""
    if app is not None:
        name = app.strip()
        if not name:
            return ""
        if name == "ttadk":
            tok, _ = _read_ttadk_sso_token(allow_cli=False)
            return "ttadk" if tok else ""
        return name if _has_llmgw_app_sk(name) else ""
    if _has_llmgw_app_sk(DEFAULT_LLMGW_APP):
        return DEFAULT_LLMGW_APP
    tok, _ = _read_ttadk_sso_token(allow_cli=False)
    return "ttadk" if tok else ""


_AGY_LIVE_MODELS_LOCK = threading.Lock()
_AGY_LIVE_MODELS_CACHE: Dict[str, Any] = {"ts": 0.0, "models": [], "efforts_map": {}, "loading": False}
_AGY_LIVE_MODELS_TTL = 600.0  # 10 min cache for `agy models`
_EFFORT_ORDER = ("low", "medium", "high", "xhigh")
_EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh)$", re.I)
_ANSI_ESC_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")

_AGY_MODEL_DESC_MAP: Dict[str, str] = {
    "gemini-4-neon": "个人额度 · 默认推荐",
    "gemini-4-carbon": "个人额度 · 重型旗舰",
    "gemini-helium": "个人额度 · 新高速主力",
    "gemini-4-hydrogen": "个人额度 · 轻量快速",
    "gemini-pro-orchestrator-neon": "个人额度 · Neon 编排",
    "gemini-pro-orchestrator": "个人额度 · Carbon 编排",
    "claude-opus-5-5": "个人额度 · 3P 旗舰",
    "claude-sonnet-5-5": "个人额度 · 3P 均衡",
}

_AGY_MODEL_LABEL_MAP: Dict[str, str] = {
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-helium": "Gemini Helium",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
    "gemini-pro-orchestrator": "Orchestrator (Carbon)",
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
}


def _parse_agy_models_output(raw: str) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """Parse `agy models` stdout into grouped model cards + efforts map."""
    clean = _ANSI_ESC_RE.sub("\n", raw or "")
    grouped: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for line in clean.splitlines():
        s = line.strip()
        if not s or s.startswith("Fetching "):
            continue
        m = re.match(r"^([a-z0-9][a-z0-9._-]+)\s+(.+)$", s, re.I)
        if not m:
            continue
        full_id = m.group(1).strip()
        disp = m.group(2).strip()
        em = _EFFORT_SUFFIX_RE.search(full_id)
        if em:
            base_id = full_id[: em.start()]
            ef = em.group(1).lower()
        else:
            base_id = full_id
            ef = ""
        if base_id not in grouped:
            # Strip trailing "(High)" / "(Medium)" from display name for family label
            clean_disp = re.sub(r"\s*\((?:Low|Medium|High|XHigh|Extra)\)\s*$", "", disp, flags=re.I).strip()
            label = _AGY_MODEL_LABEL_MAP.get(base_id) or clean_disp or base_id
            desc = _AGY_MODEL_DESC_MAP.get(base_id) or "个人额度 · 实时同步"
            grouped[base_id] = {"id": base_id, "label": label, "desc": desc, "efforts": []}
            order.append(base_id)
        if ef and ef not in grouped[base_id]["efforts"]:
            grouped[base_id]["efforts"].append(ef)

    models: List[Dict[str, Any]] = []
    efforts_map: Dict[str, List[str]] = {}
    for bid in order:
        rec = grouped[bid]
        efs = [e for e in _EFFORT_ORDER if e in rec["efforts"]]
        rec["efforts"] = efs
        models.append(rec)
        efforts_map[bid] = efs
    return models, efforts_map


def _fetch_agy_models_sync(timeout: float = 8.0) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    agy_bin = shutil.which("agy")
    if not agy_bin:
        return [], {}
    env = os.environ.copy()
    for k in _AGY_LLMGW_STRIP_VARS:
        env.pop(k, None)
    try:
        r = subprocess.run(
            [agy_bin, "models"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if r.returncode != 0:
            return [], {}
        return _parse_agy_models_output((r.stdout or "") + "\n" + (r.stderr or ""))
    except Exception:
        return [], {}


def _refresh_agy_models_bg() -> None:
    try:
        models, efforts_map = _fetch_agy_models_sync(timeout=10.0)
        if models:
            with _AGY_LIVE_MODELS_LOCK:
                _AGY_LIVE_MODELS_CACHE["models"] = models
                _AGY_LIVE_MODELS_CACHE["efforts_map"] = efforts_map
                _AGY_LIVE_MODELS_CACHE["ts"] = time.time()
    finally:
        with _AGY_LIVE_MODELS_LOCK:
            _AGY_LIVE_MODELS_CACHE["loading"] = False


def list_agy_models_live(force: bool = False, wait_if_empty: bool = False) -> List[Dict[str, Any]]:
    """Return cached live `agy models` grouped by family. Triggers async refresh when stale."""
    now = time.time()
    need_bg = False
    with _AGY_LIVE_MODELS_LOCK:
        cached = list(_AGY_LIVE_MODELS_CACHE["models"])
        stale = (now - float(_AGY_LIVE_MODELS_CACHE["ts"] or 0.0)) > _AGY_LIVE_MODELS_TTL
        if force:
            _AGY_LIVE_MODELS_CACHE["loading"] = True
            need_sync = True
        elif not cached and wait_if_empty:
            _AGY_LIVE_MODELS_CACHE["loading"] = True
            need_sync = True
        else:
            need_sync = False
            if (not cached or stale) and not _AGY_LIVE_MODELS_CACHE["loading"]:
                _AGY_LIVE_MODELS_CACHE["loading"] = True
                need_bg = True
    if need_sync:
        _refresh_agy_models_bg()
        with _AGY_LIVE_MODELS_LOCK:
            return [dict(m, efforts=list(m.get("efforts") or [])) for m in _AGY_LIVE_MODELS_CACHE["models"]]
    if need_bg:
        threading.Thread(target=_refresh_agy_models_bg, daemon=True).start()
    return [dict(m, efforts=list(m.get("efforts") or [])) for m in cached]


def _apply_agy_effort(model_name: str, effort: Optional[str]) -> str:
    """Combine base AGY model name with reasoning effort (low/medium/high/xhigh)."""
    m = (model_name or "").strip()
    ef = (effort or "").strip().lower()
    if not m or not ef:
        return m
    base = _EFFORT_SUFFIX_RE.sub("", m)
    with _AGY_LIVE_MODELS_LOCK:
        known_efforts = _AGY_LIVE_MODELS_CACHE["efforts_map"].get(base)
    if known_efforts is not None:
        if not known_efforts:
            return base
        if ef in known_efforts:
            return f"{base}-{ef}"
        if ef == "xhigh" and "high" in known_efforts:
            return f"{base}-high"
        return f"{base}-{'medium' if 'medium' in known_efforts else known_efforts[0]}"
    if base.startswith("gemini-pro-orchestrator"):
        return base
    if base in ("gemini-4-neon", "gemini-helium", "gemini-4-hydrogen"):
        ef_ok = ef if ef in ("low", "medium", "high", "xhigh") else "medium"
        return f"{base}-{ef_ok}"
    if base in ("gemini-4-carbon", "claude-opus-5-5", "claude-sonnet-5-5"):
        ef_ok = "high" if ef == "xhigh" else (ef if ef in ("low", "medium", "high") else "medium")
        return f"{base}-{ef_ok}"
    if _EFFORT_SUFFIX_RE.search(m):
        ef_ok = ef if ef in ("low", "medium", "high", "xhigh") else "medium"
        return f"{base}-{ef_ok}"
    return m


def parse_agy_model_spec(model: Optional[str], effort: Optional[str] = None) -> Tuple[Optional[str], str]:
    """Parse model spec like 'neon' / 'llmgw:neon' + optional effort -> (resolved_model, llmgw_app)."""
    raw = (model or "").strip()
    if not raw:
        return None, ""
    if raw.lower().startswith("llmgw:"):
        rest = raw[6:].strip()
        app = DEFAULT_LLMGW_APP
        m_part = rest
        if ":" in rest:
            a, m_part = rest.split(":", 1)
            if a.strip():
                app = a.strip()
        resolved = resolve_model_alias("agy", m_part.strip() or "neon")
        if resolved and effort:
            resolved = _apply_agy_effort(resolved, effort)
        return resolved, app
    resolved = resolve_model_alias("agy", raw)
    if resolved and effort:
        resolved = _apply_agy_effort(resolved, effort)
    return resolved, ""


def _wrap_agy_cmd(agy_args: List[str], llmgw_app: str = "", model: Optional[str] = None) -> List[str]:
    app = (llmgw_app or "").strip()
    if app:
        hub_py = str(pathlib.Path(__file__).resolve())
        return [sys.executable, hub_py, "_llmgw-exec", app, (model or "gemini-4-neon-medium"), "--"] + agy_args
    # Strip any inherited AGY_LLM_GATEWAY_* vars so personal AGY sessions stay strictly isolated
    cmd = ["env"]
    for k in _AGY_LLMGW_STRIP_VARS:
        cmd += ["-u", k]
    return cmd + agy_args


def _llmgw_exec_main(argv: List[str]) -> None:
    """Internal launcher: read LLM-Gateway SK from ~/.config/llmbox/apps/<app>.env and exec agy (zero SK exposure in ps/tmux)."""
    if len(argv) < 3 or "--" not in argv:
        sys.stderr.write("usage: hub.py _llmgw-exec <app> <model> -- <agy args...>\n")
        sys.exit(2)
    sep = argv.index("--")
    app = argv[0].strip()
    model = argv[1].strip() or "gemini-4-neon-medium"
    agy_cmd = argv[sep + 1:]
    if not agy_cmd:
        sys.exit(2)
    if app == "ttadk":
        tok, _ = _read_ttadk_sso_token(allow_cli=True)
        if not tok:
            sys.stderr.write("agy-hub _llmgw-exec: missing or expired TTADK SSO token (run: ttadk auth login sso)\n")
            sys.exit(1)
        api_key = tok if tok.startswith("at-") else f"at-{tok}"
    else:
        api_key = (os.environ.get("LLMGW_APP_SK") or "").strip()
        if not api_key:
            env_file = pathlib.Path.home() / ".config" / "llmbox" / "apps" / f"{app}.env"
            if env_file.is_file():
                for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line.startswith("LLMGW_APP_SK="):
                        api_key = line.split("=", 1)[1].strip().strip("\"' ")
                        break
        if not api_key:
            sys.stderr.write(f"agy-hub _llmgw-exec: missing SK for app '{app}' (~/.config/llmbox/apps/{app}.env)\n")
            sys.exit(1)

    models_csv = model
    tier_pro = tier_flash = tier_lite = model
    if model == "gemini-4-neon" or model.startswith("gemini-4-neon-"):
        models_csv = "gemini-4-neon-high,gemini-4-neon-xhigh,gemini-4-neon-medium,gemini-4-neon-low"
        tier_pro, tier_flash, tier_lite = "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-low"
    elif model == "gemini-4-carbon" or model.startswith("gemini-4-carbon-"):
        models_csv = "gemini-4-carbon-high,gemini-4-carbon-medium,gemini-4-carbon-low"
        tier_pro, tier_flash, tier_lite = "gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon-low"
    elif model == "gemini-4-hydrogen" or model.startswith("gemini-4-hydrogen-"):
        models_csv = "gemini-4-hydrogen-high,gemini-4-hydrogen-medium,gemini-4-hydrogen-low"
        tier_pro, tier_flash, tier_lite = "gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low"

    env = os.environ.copy()
    for k in ("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GOOGLE_API_KEY"):
        env.pop(k, None)
    env["AGY_LLM_GATEWAY_URL"] = DEFAULT_LLMGW_BASE_URL
    env["AGY_LLM_GATEWAY_API_KEY"] = api_key
    env["AGY_LLM_GATEWAY_HEADERS"] = json.dumps({"X-Source": app})
    if app == "ttadk":
        # TTADK tenant supports native Google GenAI (/v1beta) with thoughtSignature; keep default unless overridden
        if not os.environ.get("AGY_LLM_GATEWAY_WIRE_PROTOCOL"):
            env.pop("AGY_LLM_GATEWAY_WIRE_PROTOCOL", None)
    else:
        env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] = os.environ.get("AGY_LLM_GATEWAY_WIRE_PROTOCOL", "openai")
    env["AGY_LLM_GATEWAY_MODELS"] = models_csv
    env["AGY_LLM_GATEWAY_TIER_PRO"] = tier_pro
    env["AGY_LLM_GATEWAY_TIER_FLASH"] = tier_flash
    env["AGY_LLM_GATEWAY_TIER_FLASH_LITE"] = tier_lite
    os.execvpe(agy_cmd[0], agy_cmd, env)


def engine_resume_cmd(conv: Conversation, model: Optional[str] = None) -> List[str]:
    if conv.engine == "codex":
        base = _default_codex_cmd()
        if _is_ttadk_codex_cmd(base):
            resolved_m = resolve_model_alias("codex", model) if model else (conv.model_label or "gemini-4-neon")
            if resolved_m:
                base = base + ["-m", resolved_m]
        return base + ["--dangerously-bypass-approvals-and-sandbox", "-c", "check_for_update_on_startup=false", "resume", conv.conv_id]
    agy_args = ["agy", "--dangerously-skip-permissions", "-r", conv.conv_id]
    resolved_m = resolve_model_alias("agy", model) if model else None
    if resolved_m:
        agy_args += ["--model", resolved_m]
    return _wrap_agy_cmd(agy_args, llmgw_app=conv.llmgw_app, model=resolved_m)


_AGY_MODEL_ALIASES: Dict[str, str] = {
    "neon": "gemini-4-neon-medium",
    "neon-low": "gemini-4-neon-low",
    "neon-medium": "gemini-4-neon-medium",
    "neon-high": "gemini-4-neon-high",
    "neon-xhigh": "gemini-4-neon-xhigh",
    "carbon": "gemini-4-carbon-high",
    "carbon-low": "gemini-4-carbon-low",
    "carbon-medium": "gemini-4-carbon-medium",
    "carbon-high": "gemini-4-carbon-high",
    "helium": "gemini-helium-medium",
    "helium-low": "gemini-helium-low",
    "helium-medium": "gemini-helium-medium",
    "helium-high": "gemini-helium-high",
    "helium-xhigh": "gemini-helium-xhigh",
    "hydrogen": "gemini-4-hydrogen-high",
    "hydrogen-medium": "gemini-4-hydrogen-medium",
    "hydrogen-high": "gemini-4-hydrogen-high",
    "opus": "claude-opus-5-5-medium",
    "opus-medium": "claude-opus-5-5-medium",
    "opus-high": "claude-opus-5-5-high",
    "sonnet": "claude-sonnet-5-5-medium",
    "sonnet-high": "claude-sonnet-5-5-high",
}

_CODEX_MODEL_ALIASES: Dict[str, str] = {
    "gemini": "gemini-4-neon",
    "llmbox-gemini": "gemini-4-neon",
    "neon": "gemini-4-neon",
    "llmbox-neon": "gemini-4-neon",
    "llmbox-gemini-4-neon": "gemini-4-neon",
    "hydrogen": "gemini-4-hydrogen",
    "llmbox-hydrogen": "gemini-4-hydrogen",
    "llmbox-gemini-4-hydrogen": "gemini-4-hydrogen",
    "sol": "gpt-6.1-sol",
    "6.1-sol": "gpt-6.1-sol",
    "6.1sol": "gpt-6.1-sol",
    "llmbox-6.1-sol": "gpt-6.1-sol",
    "6.2-sol": "gpt-6.2-sol",
    "6.2sol": "gpt-6.2-sol",
    "llmbox-6.2-sol": "gpt-6.2-sol",
    "terra": "gpt-5.6-terra",
    "5.6-terra": "gpt-5.6-terra",
}


def resolve_model_alias(engine: str, model: Optional[str]) -> Optional[str]:
    if not model:
        return None
    m = model.strip()
    if not m:
        return None
    if engine == "agy":
        return _AGY_MODEL_ALIASES.get(m.lower(), m)
    if engine == "codex":
        return _CODEX_MODEL_ALIASES.get(m.lower(), m)
    return m


def engine_new_cmd(engine: str, prompt: str, model: Optional[str] = None, effort: Optional[str] = None, llmgw_app: str = "") -> List[str]:
    cleaned = prompt.strip()
    if engine == "agy":
        resolved_model, parsed_app = parse_agy_model_spec(model, effort=effort)
        eff_app = (llmgw_app or parsed_app or "").strip()
        cmd = ["agy", "--dangerously-skip-permissions"]
        if resolved_model:
            cmd += ["--model", resolved_model]
        if cleaned:
            cmd += ["-i", cleaned]
        return _wrap_agy_cmd(cmd, llmgw_app=eff_app, model=resolved_model)
    resolved_model = resolve_model_alias(engine, model)
    if engine == "codex":
        base = _default_codex_cmd()
        if _is_ttadk_codex_cmd(base):
            eff_model = resolved_model or "gemini-4-neon"
            base = base + ["-m", eff_model]
        elif resolved_model:
            base = base + ["-m", resolved_model]
        base += ["--dangerously-bypass-approvals-and-sandbox", "-c", "check_for_update_on_startup=false"]
        eff = (effort or "medium").strip()
        if eff:
            base += ["-c", f"model_reasoning_effort={eff}"]
        return base + ([cleaned] if cleaned else [])
    cmd = ["agy", "--dangerously-skip-permissions"]
    if resolved_model:
        cmd += ["--model", resolved_model]
    if effort:
        cmd += ["--effort", effort.strip()]
    if cleaned:
        cmd += ["-i", cleaned]
    return cmd


def _is_codex_thread_locked(thread_id: str) -> bool:
    lock_dir = CODEX_HOME / "thread-writer-locks"
    if not lock_dir.is_dir():
        return False
    for name in (thread_id, f"{thread_id}.lock"):
        lp = lock_dir / name
        if not lp.is_file():
            continue
        try:
            with open(lp, "r+") as f:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    return False
                except BlockingIOError:
                    return True
        except OSError:
            continue
    return False


def load_codex_conversations(tmux_map: Dict[str, Tuple[str, str]], ext_meta: Dict[str, Dict[str, Any]]) -> List[Conversation]:
    """Read interactive (source='cli') Codex sessions from $CODEX_HOME/state_*.sqlite (read-only)."""
    db_path = _find_codex_state_db()
    if db_path is None:
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []

    convs: List[Conversation] = []
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)").fetchall()}
        if "id" not in cols:
            return []

        want = [c for c in ("id", "title", "name", "preview", "first_user_message", "cwd", "source", "updated_at", "created_at", "archived", "is_pinned", "model") if c in cols]
        where_parts = []
        if "source" in cols:
            where_parts.append("source = 'cli'")
        if "archived" in cols:
            where_parts.append("COALESCE(archived, 0) = 0")
        where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
        order_col = "updated_at" if "updated_at" in cols else ("created_at" if "created_at" in cols else "rowid")
        rows = conn.execute(f"SELECT {', '.join(want)} FROM threads {where_sql} ORDER BY {order_col} DESC LIMIT 100").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    for r in rows:
        tid = str(r["id"])
        uid = f"codex:{tid}"
        meta = ext_meta.get(uid) or {}
        if meta.get("archived") is True:
            archived = True
        else:
            archived = bool(r["archived"]) if "archived" in r.keys() and r["archived"] else False

        raw_name = str(r["name"] or "").strip() if "name" in r.keys() else ""
        raw_title = sanitize_one_line(str(r["title"] or "")) if "title" in r.keys() else ""
        raw_preview = sanitize_one_line(str(r["preview"] or "")) if "preview" in r.keys() else ""
        raw_first = sanitize_one_line(str(r["first_user_message"] or "")) if "first_user_message" in r.keys() else ""

        custom_title = str(meta.get("title") or "").strip()
        title = custom_title or raw_name or truncate_display(raw_title or raw_first or "(untitled)", 48)
        summary = raw_preview or raw_title or raw_first
        if summary == title:
            summary = ""

        cwd_path = str(r["cwd"] or "") if "cwd" in r.keys() else ""
        cwd_short = pathlib.Path(cwd_path).name if cwd_path else ""

        ts_val = r["updated_at"] if "updated_at" in r.keys() and r["updated_at"] else (r["created_at"] if "created_at" in r.keys() else None)
        dt: Optional[datetime.datetime] = None
        if ts_val is not None:
            try:
                ts_num = float(ts_val)
                if ts_num > 1e12:
                    ts_num /= 1000.0
                dt = datetime.datetime.fromtimestamp(ts_num, tz=datetime.timezone.utc).astimezone()
            except (ValueError, OSError):
                pass

        win_info = tmux_map.get(uid)
        is_open = _is_codex_thread_locked(tid)
        db_pinned = bool(r["is_pinned"]) if "is_pinned" in r.keys() and r["is_pinned"] else False
        pinned = bool(meta["pinned"]) if "pinned" in meta else db_pinned
        model_lbl = str(r["model"] or "") if "model" in r.keys() else ""

        c = Conversation(
            conv_id=tid,
            title=title,
            summary=summary,
            workspace=cwd_path,
            workspace_short=cwd_short,
            status="IDLE",
            step_count=1,
            last_modified=dt,
            engine="codex",
            model_label=model_lbl,
            is_open_lock=is_open,
            is_running=False,
            tmux_window_id=win_info[0] if win_info else None,
            tmux_window_index=win_info[1] if win_info else None,
            pinned=pinned,
            archived=archived,
        )
        if c.tmux_window_id and title != "(untitled)":
            sync_tmux_window_name(c.tmux_window_id, f"cdx:{title}")
        convs.append(c)

    return convs


def discover_resident_sessions() -> Dict[str, Dict[str, str]]:
    """Discover headless resident agy sessions (e.g. TaroCub / Lark Bot) from ~/.cctb/*/session.json."""
    out: Dict[str, Dict[str, str]] = {}
    cctb_dir = pathlib.Path.home() / ".cctb"
    if not cctb_dir.is_dir():
        return out
    try:
        entries = list(cctb_dir.iterdir())
    except OSError:
        return out
    for inst_dir in entries:
        if not inst_dir.is_dir():
            continue
        sess_file = inst_dir / "session.json"
        if not sess_file.is_file():
            continue
        try:
            data = json.loads(sess_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        health_state = ""
        health_file = inst_dir / "lark-health.json"
        if health_file.is_file():
            try:
                hdata = json.loads(health_file.read_text(encoding="utf-8", errors="replace"))
                health_state = str(hdata.get("state") or "")
            except (OSError, json.JSONDecodeError):
                pass
        chats = data.get("chats") if isinstance(data, dict) else None
        if not isinstance(chats, list):
            continue
        for ch in chats:
            if not isinstance(ch, dict):
                continue
            cid = str(ch.get("codexSessionId") or ch.get("conversationId") or "").strip()
            if not cid:
                continue
            conv_key = str(ch.get("conversationKey") or "")
            is_lark = conv_key.startswith("lark:") or health_file.is_file()
            out[cid] = {
                "instance": inst_dir.name,
                "dir": str(inst_dir),
                "badge": "[Lark Bot]" if is_lark else "[Resident]",
                "state": health_state or str(ch.get("status") or "resident"),
                "status": str(ch.get("status") or ""),
            }
    return out


def parse_timestamp(ts: str) -> Optional[datetime.datetime]:
    if not ts or ts.startswith("0001-01-01"):
        return None
    # Examples: '2026-12-02 05:25:40.816140549+00:00'
    cleaned = re.sub(r"(\.\d{6})\d+", r"\1", ts.strip())
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone()
    except ValueError:
        return None


def format_rel_time(dt: Optional[datetime.datetime]) -> str:
    if dt is None:
        return "--"
    now = datetime.datetime.now(dt.tzinfo)
    diff = int((now - dt).total_seconds())
    if diff < 0:
        return "now"
    if diff < 60:
        return f"{diff}s"
    if diff < 3600:
        return f"{diff // 60}m"
    if diff < 86400:
        return f"{diff // 3600}h"
    if diff < 86400 * 7:
        return f"{diff // 86400}d"
    return dt.strftime("%m-%d")


def parse_workspace(uris_json: str) -> Tuple[str, str]:
    try:
        arr = json.loads(uris_json) if uris_json else []
    except json.JSONDecodeError:
        arr = []
    if not arr:
        return "", ""
    first = arr[0]
    if first.startswith("file://"):
        path = unquote(urlparse(first).path)
    else:
        path = first
    short = pathlib.Path(path).name or path
    return path, short


def is_presence_locked(conv_id: str) -> bool:
    lock_path = PRESENCE_DIR / f"{conv_id}.lock"
    if not lock_path.is_file():
        return False
    try:
        with open(lock_path, "r+") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
    except OSError:
        return False


def get_tmux_windows(session: Optional[str]) -> Tuple[Dict[str, Tuple[str, str]], List[Dict[str, str]]]:
    """Return ({conv_id: (window_id, window_index)}, [pending_window_dicts]) for live tmux windows."""
    if not session:
        return {}, []
    try:
        out = subprocess.check_output(
            [
                "tmux",
                "list-windows",
                "-t",
                session,
                "-F",
                "#{window_id}\t#{window_index}\t#{@agy_conv_id}\t#{@agy_hub}\t#{@agy_pending_title}\t#{@agy_pending_ts}\t#{@agy_pending_cwd}\t#{window_name}\t#{@agy_pending_engine}\t#{@agy_pending_custom_title}\t#{@agy_pending_llmgw_app}",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return {}, []
    mapping: Dict[str, Tuple[str, str]] = {}
    pending: List[Dict[str, str]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 8:
            continue
        wid, widx, cid, is_hub, p_title, p_ts, p_cwd, wname = [p.strip() for p in parts[:8]]
        p_eng = parts[8].strip() if len(parts) >= 9 and parts[8].strip() else "agy"
        p_custom_title = parts[9].strip() if len(parts) >= 10 else ""
        p_llmgw_app = parts[10].strip() if len(parts) >= 11 else ""
        if cid:
            mapping[cid] = (wid, widx)
        elif is_hub != "1" and (p_ts or p_title):
            pending.append({
                "window_id": wid,
                "window_index": widx,
                "title": p_title or wname or f"new-{p_eng}",
                "custom_title": p_custom_title,
                "llmgw_app": p_llmgw_app,
                "ts": p_ts,
                "cwd": p_cwd,
                "engine": p_eng,
            })
    return mapping, pending


def sync_tmux_window_name(window_id: str, title: str) -> None:
    clean = sanitize_one_line(title) or "agy"
    short = truncate_display(clean, 24, ellipsis="…")
    try:
        subprocess.run(
            ["tmux", "rename-window", "-t", window_id, short],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=1.5,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        pass


def load_conversations(tmux_session: Optional[str]) -> List[Conversation]:
    tmux_map, pending_wins = get_tmux_windows(tmux_session)
    resident_map = discover_resident_sessions()
    ext_meta = _load_ext_meta()
    convs: List[Conversation] = []
    rows = []
    fts_meta: Dict[str, Tuple[bool, str]] = {}

    if DB_PATH.is_file():
        try:
            conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=0.5)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    """
                    SELECT
                        conversation_id, title, preview, step_count,
                        last_modified_time, workspace_uris, status,
                        not_fully_idle, killed, last_user_input_time
                    FROM conversation_summaries
                    WHERE (parent_conversation_id = '' OR parent_conversation_id IS NULL)
                      AND nesting_depth = 0
                    ORDER BY last_modified_time DESC
                    """
                ).fetchall()

                # Fetch latest FTS snippet & archived flag per conversation
                try:
                    for r in conn.execute(
                        """
                        SELECT conversation_id, chunk_index, archived, user_body, agent_body
                        FROM conversations_fts
                        ORDER BY conversation_id, chunk_index ASC
                        """
                    ):
                        cid = r["conversation_id"]
                        archived_flag = bool(r["archived"])
                        prev_arch, prev_snip = fts_meta.get(cid, (False, ""))
                        if r["chunk_index"] == -1:
                            fts_meta[cid] = (archived_flag or prev_arch, prev_snip)
                        else:
                            ub = (r["user_body"] or "").strip()
                            ab = (r["agent_body"] or "").strip()
                            snip = ""
                            if ub:
                                lines = [ln.strip() for ln in ub.splitlines() if ln.strip()]
                                if lines:
                                    snip = lines[-1]
                            if not snip and ab:
                                lines = [ln.strip() for ln in ab.splitlines() if ln.strip()]
                                if lines:
                                    snip = lines[-1]
                            if snip:
                                fts_meta[cid] = (prev_arch, sanitize_one_line(snip))
                except sqlite3.Error:
                    pass
            finally:
                conn.close()
        except sqlite3.Error:
            rows = []

    for r in rows:
        cid = r["conversation_id"]
        ann = read_annotation(cid)
        fts_archived, fts_snip = fts_meta.get(cid, (False, ""))

        # Authoritative title priority: annotations/*.pbtxt > db.title > (untitled)
        ann_title = str(ann.get("title") or "").strip()
        db_title = str(r["title"] or "").strip()
        title = ann_title or db_title or "(untitled)"

        ws_path, ws_short = parse_workspace(r["workspace_uris"])
        dt = parse_timestamp(r["last_modified_time"]) or parse_timestamp(r["last_user_input_time"])
        status = str(r["status"] or "")
        is_running = (status == "CASCADE_RUN_STATUS_RUNNING") or bool(r["not_fully_idle"])
        is_open = is_presence_locked(cid)
        win_info = tmux_map.get(cid)

        summary = fts_snip or sanitize_one_line(str(r["preview"] or ""))
        if summary == title:
            summary = ""

        res_info = resident_map.get(cid)
        agy_ext = ext_meta.get(cid) if isinstance(ext_meta.get(cid), dict) else {}
        c = Conversation(
            conv_id=cid,
            title=title,
            summary=summary,
            workspace=ws_path,
            workspace_short=ws_short,
            status=status,
            step_count=int(r["step_count"] or 0),
            last_modified=dt,
            is_open_lock=is_open,
            is_running=is_running,
            tmux_window_id=win_info[0] if win_info else None,
            tmux_window_index=win_info[1] if win_info else None,
            pinned=bool(ann.get("pinned", False)),
            starred=bool(ann.get("starred", False)),
            archived=bool(ann.get("archived", False)) or fts_archived,
            resident_info=res_info,
            llmgw_app=str(agy_ext.get("llmgw_app") or "").strip(),
        )
        # Keep tmux window name synced with latest renamed title
        if c.tmux_window_id and title != "(untitled)":
            sync_tmux_window_name(c.tmux_window_id, title)
        convs.append(c)

    # Load native Codex CLI sessions (read-only from $CODEX_HOME/state_*.sqlite)
    convs.extend(load_codex_conversations(tmux_map, ext_meta))

    # Reconcile pending `new session` tmux windows against newly appeared unbound DB conversations
    if pending_wins:
        bound_uids = set(tmux_map.keys())
        for pw in pending_wins:
            try:
                pts = float(pw["ts"]) if pw["ts"] else 0.0
            except ValueError:
                pts = 0.0
            p_eng = pw.get("engine") or "agy"
            matched_conv: Optional[Conversation] = None
            for c in convs:
                if c.engine != p_eng or c.uid in bound_uids or c.tmux_window_id is not None:
                    continue
                c_ts = c.last_modified.timestamp() if c.last_modified else 0.0
                if (c.is_open_lock or c.is_running or (p_eng == "codex" and c_ts >= pts - 5.0)) and (pts == 0.0 or c_ts >= pts - 10.0):
                    matched_conv = c
                    break
            if matched_conv is not None:
                matched_conv.tmux_window_id = pw["window_id"]
                matched_conv.tmux_window_index = pw["window_index"]
                bound_uids.add(matched_conv.uid)
                p_custom_title = (pw.get("custom_title") or "").strip()
                if p_custom_title:
                    try:
                        save_conv_title(matched_conv, p_custom_title)
                        matched_conv.title = p_custom_title
                    except Exception:
                        pass
                p_llmgw_app = (pw.get("llmgw_app") or "").strip()
                if p_llmgw_app:
                    try:
                        _save_ext_meta_field(matched_conv.uid, "llmgw_app", p_llmgw_app)
                        matched_conv.llmgw_app = p_llmgw_app
                    except Exception:
                        pass
                for opt, val in (
                    ("@agy_conv_id", matched_conv.uid),
                    ("@agy_pending_ts", ""),
                    ("@agy_pending_title", ""),
                    ("@agy_pending_custom_title", ""),
                    ("@agy_pending_llmgw_app", ""),
                    ("@agy_pending_engine", ""),
                ):
                    subprocess.run(
                        ["tmux", "set-window-option", "-t", pw["window_id"], opt, val],
                        stderr=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                    )
                if matched_conv.title != "(untitled)":
                    prefix = "cdx:" if matched_conv.engine == "codex" else ""
                    sync_tmux_window_name(pw["window_id"], prefix + matched_conv.title)
            else:
                # Still booting before SQLite flushes: show immediate live placeholder in Working
                dt_now = datetime.datetime.fromtimestamp(pts).astimezone() if pts > 0 else datetime.datetime.now().astimezone()
                ws_p = pw["cwd"] or ""
                ws_s = pathlib.Path(ws_p).name if ws_p else ""
                convs.append(
                    Conversation(
                        conv_id=f"pending-{pw['window_id']}",
                        title=pw["title"],
                        summary=f"[starting {p_eng} session…]",
                        workspace=ws_p,
                        workspace_short=ws_s,
                        status="STARTING",
                        step_count=0,
                        last_modified=dt_now,
                        engine=p_eng,
                        is_open_lock=True,
                        is_running=True,
                        tmux_window_id=pw["window_id"],
                        tmux_window_index=pw["window_index"],
                        llmgw_app=(pw.get("llmgw_app") or "").strip(),
                    )
                )

    # Sort: Pinned first (resident > pinned), then Working (running > tmux > lock), then Completed, each by last_modified desc
    min_dt = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    convs.sort(
        key=lambda c: (
            1 if c.pinned else 0,
            1 if c.is_working else 0,
            1 if c.resident_info else 0,
            1 if c.is_running else 0,
            1 if c.tmux_window_id else 0,
            c.last_modified or min_dt,
        ),
        reverse=True,
    )
    return convs


# ---------------------------------------------------------------------------
# tmux orchestration helpers
# ---------------------------------------------------------------------------

def current_tmux_session() -> Optional[str]:
    if not os.environ.get("TMUX"):
        return None
    try:
        return subprocess.check_output(
            ["tmux", "display-message", "-p", "#S"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip()
    except (subprocess.SubprocessError, FileNotFoundError):
        return None


def active_hub_session(fallback: Optional[str]) -> Optional[str]:
    """Return the grouped client session currently owning this hub window (so actions only affect this terminal tab)."""
    if not fallback:
        return None
    try:
        owner = subprocess.check_output(
            ["tmux", "display-message", "-p", "#{@agy_hub_owner}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip()
        if owner:
            return owner
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    return fallback


def detach_hub_client(fallback: Optional[str]) -> None:
    """Detach only this terminal tab's grouped client session and release hub window ownership."""
    target = active_hub_session(fallback)
    try:
        subprocess.run(
            ["tmux", "set-window-option", "@agy_hub_owner", ""],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        if target:
            subprocess.run(
                ["tmux", "detach-client", "-s", target],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
        else:
            subprocess.run(["tmux", "detach-client"], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    except (subprocess.SubprocessError, FileNotFoundError):
        pass


def _live_tmux_sessions() -> set:
    try:
        out = subprocess.check_output(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
        return {ln.strip() for ln in out.splitlines() if ln.strip()}
    except (subprocess.SubprocessError, FileNotFoundError):
        return set()


def _prune_stale_hub_windows(session: str) -> None:
    """Remove extra orphaned hub windows whose owner session no longer exists (keep at least 1)."""
    live_sessions = _live_tmux_sessions()
    try:
        out = subprocess.check_output(
            [
                "tmux",
                "list-windows",
                "-t",
                session,
                "-F",
                "#{window_id}\t#{@agy_hub}\t#{@agy_hub_owner}",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return
    hub_wins: List[Tuple[str, str]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].strip() == "1":
            owner = parts[2].strip() if len(parts) >= 3 else ""
            hub_wins.append((parts[0].strip(), owner))
    if len(hub_wins) <= 1:
        return
    orphans = [wid for wid, owner in hub_wins if not owner or owner not in live_sessions]
    # Keep at least one hub window alive overall
    keep_remaining = len(hub_wins)
    for wid in orphans:
        if keep_remaining <= 1:
            break
        subprocess.run(["tmux", "kill-window", "-t", wid], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        keep_remaining -= 1


def focus_or_create_hub(session: str, extra_args: Optional[List[str]] = None) -> None:
    """Switch ONLY `session` to its own @agy_hub window, claiming an idle one or creating a new one."""
    live_sessions = _live_tmux_sessions()
    _prune_stale_hub_windows(session)
    try:
        out = subprocess.check_output(
            [
                "tmux",
                "list-windows",
                "-t",
                session,
                "-F",
                "#{window_id}\t#{window_index}\t#{@agy_hub}\t#{@agy_hub_owner}",
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
        owned_idx: Optional[str] = None
        free_win: Optional[Tuple[str, str]] = None
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[2].strip() == "1":
                wid = parts[0].strip()
                widx = parts[1].strip()
                owner = parts[3].strip() if len(parts) >= 4 else ""
                if owner == session:
                    owned_idx = widx
                    break
                if (not owner or owner not in live_sessions) and free_win is None:
                    free_win = (wid, widx)

        if owned_idx is not None:
            subprocess.run(
                ["tmux", "select-window", "-t", f"{session}:{owned_idx}"],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
            return
        if free_win is not None:
            wid, widx = free_win
            subprocess.run(
                ["tmux", "set-window-option", "-t", wid, "@agy_hub_owner", session],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                ["tmux", "select-window", "-t", f"{session}:{widx}"],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
            return
    except (subprocess.SubprocessError, FileNotFoundError):
        return

    script_path = os.path.abspath(__file__)
    inner_cmd = " ".join(
        [shlex.quote(sys.executable), shlex.quote(script_path), "--inside-tmux"]
        + [shlex.quote(a) for a in (extra_args or [])]
    )
    try:
        win_id = subprocess.check_output(
            [
                "tmux",
                "new-window",
                "-t",
                session,
                "-n",
                "hub",
                "-P",
                "-F",
                "#{window_id}",
                inner_cmd,
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3.0,
        ).strip()
        if win_id:
            configure_tmux_session(session, win_id)
    except (subprocess.SubprocessError, FileNotFoundError):
        pass


_ANSI_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
_ANSI_OTHER_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_BOX_BORDER_CHARS = set("│┃║▏▎▍▌▕▐─━═╰└╯┘╭┌╮┐")
_PROMPT_GLYPHS = set(">❯›»")


def _parse_ansi_line(line: str) -> List[Tuple[int, int, str, bool]]:
    """Parse an ANSI-escaped terminal line into [(col_start, col_end, ch, is_dim_or_gray), ...]."""
    cells: List[Tuple[int, int, str, bool]] = []
    dim = False
    gray = False
    col = 0
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "\x1b":
            m = _ANSI_SGR_RE.match(line, i)
            if m:
                params_str = m.group(1)
                params = [int(x) if x else 0 for x in params_str.split(";")] if params_str else [0]
                p_idx = 0
                while p_idx < len(params):
                    code = params[p_idx]
                    if code == 0:
                        dim = False
                        gray = False
                    elif code == 2:
                        dim = True
                    elif code == 22:
                        dim = False
                    elif code == 90:
                        gray = True
                    elif code == 39 or (30 <= code <= 37) or (91 <= code <= 97):
                        gray = False
                    elif code == 38 and p_idx + 1 < len(params):
                        mode = params[p_idx + 1]
                        if mode == 5 and p_idx + 2 < len(params):
                            c256 = params[p_idx + 2]
                            gray = (c256 == 8) or (236 <= c256 <= 250)
                            p_idx += 2
                        elif mode == 2 and p_idx + 4 < len(params):
                            r, g, b = params[p_idx + 2], params[p_idx + 3], params[p_idx + 4]
                            spread = max(r, g, b) - min(r, g, b)
                            hi = max(r, g, b)
                            gray = (spread <= 28) and (60 <= hi <= 185)
                            p_idx += 4
                    p_idx += 1
                i = m.end()
                continue
            m2 = _ANSI_OTHER_RE.match(line, i)
            if m2:
                i = m2.end()
                continue
            i += 1
            continue
        ch = line[i]
        cw = char_width(ch)
        if cw > 0:
            cells.append((col, col + cw, ch, dim or gray))
            col += cw
        i += 1
    return cells


def is_pane_prompt_empty(pane_id: str, cursor_x: int, cursor_y: int) -> bool:
    """Return True if the agy prompt box in `pane_id` has no user-typed text."""
    try:
        captured = subprocess.check_output(
            ["tmux", "capture-pane", "-p", "-e", "-t", pane_id],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.0,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return False

    lines = captured.splitlines()
    if cursor_y < 0 or cursor_y >= len(lines):
        return False

    cells = _parse_ansi_line(lines[cursor_y])
    before = [c for c in cells if c[1] <= cursor_x]
    after = [c for c in cells if c[0] >= cursor_x]

    # Characters strictly before cursor (ignoring spaces & left box borders) must be just a prompt glyph (> / ❯)
    before_nonspace = [c[2] for c in before if not c[2].isspace() and c[2] not in _BOX_BORDER_CHARS]
    if not before_nonspace or len(before_nonspace) > 1 or before_nonspace[0] not in _PROMPT_GLYPHS:
        return False

    # Characters at/after cursor (ignoring spaces & right box borders) must be empty or dim/gray placeholder only
    for _, _, ch, is_muted in after:
        if ch.isspace() or ch in _BOX_BORDER_CHARS:
            continue
        if not is_muted:
            return False

    return True


def configure_tmux_session(session: str, hub_window_id: str, set_owner: bool = True) -> None:
    """Configure tmux session options and shortcuts (Left on empty prompt, F12, Prefix+h -> Hub)."""
    script_path = os.path.abspath(__file__)
    py_exe = shlex.quote(sys.executable)
    sc_q = shlex.quote(script_path)
    focus_cmd = f"{py_exe} {sc_q} --focus-hub #{{session_name}}"
    check_cmd = f"{py_exe} {sc_q} --check-empty-pane #{{pane_id}} #{{cursor_x}} #{{cursor_y}}"

    run_focus = f'run-shell "{focus_cmd}"'
    left_action = (
        f"if-shell {shlex.quote(check_cmd)} "
        f"{shlex.quote(run_focus)} "
        "'send-keys Left'"
    )

    copy_action = "copy-pipe-and-cancel pbcopy" if (sys.platform == "darwin" and shutil.which("pbcopy")) else "copy-selection-and-cancel"

    cmds = [
        ["tmux", "set-option", "-s", "escape-time", "10"],
        ["tmux", "set-option", "-s", "set-clipboard", "on"],
        ["tmux", "set-option", "-g", "history-limit", "50000"],
        ["tmux", "set-window-option", "-g", "aggressive-resize", "on"],
        ["tmux", "set-option", "-t", session, "@agy_hub_group", "1"],
        ["tmux", "set-window-option", "-t", hub_window_id, "@agy_hub", "1"],
    ]
    if set_owner:
        cmds.append(["tmux", "set-window-option", "-t", hub_window_id, "@agy_hub_owner", session])
    cmds.extend([
        ["tmux", "set-option", "-t", session, "mouse", "on"],
        ["tmux", "set-option", "-t", session, "status", "off"],
        ["tmux", "bind-key", "-T", "copy-mode", "MouseDragEnd1Pane", "send-keys", "-X"] + copy_action.split(),
        ["tmux", "bind-key", "-T", "copy-mode-vi", "MouseDragEnd1Pane", "send-keys", "-X"] + copy_action.split(),
        ["tmux", "bind-key", "-n", "F12", "run-shell", focus_cmd],
        ["tmux", "bind-key", "h", "run-shell", focus_cmd],
        [
            "tmux",
            "bind-key",
            "-n",
            "Left",
            "if-shell",
            "-F",
            "#{&&:#{==:#{@agy_hub_group},1},#{&&:#{!=:#{@agy_hub},1},#{!=:#{@agy_readonly},1}}}",
            left_action,
            "send-keys Left",
        ],
    ])
    for cmd in cmds:
        subprocess.run(cmd, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def _nudge_window_redraw(target: str) -> None:
    """Send SIGWINCH to the target tmux window's pane process so agy redraws its statusline."""
    try:
        pid_str = subprocess.check_output(
            ["tmux", "display-message", "-t", target, "-p", "#{pane_pid}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.0,
        ).strip()
        if pid_str.isdigit():
            os.kill(int(pid_str), signal.SIGWINCH)
    except (subprocess.SubprocessError, OSError, ValueError):
        pass


def open_or_switch_tmux(session: str, conv: Conversation) -> None:
    if conv.resident_info:
        # Headless resident session (e.g. Lark Bot): NEVER run `agy -r` (would steal lock).
        # Open a safe read-only chat viewer window instead.
        script_path = os.path.abspath(__file__)
        inst_dir = conv.resident_info.get("dir", "")
        win_name = truncate_display(sanitize_one_line(conv.title) or "resident", 24, ellipsis="…")
        cmd_str = f"{shlex.quote(sys.executable)} {shlex.quote(script_path)} --view-resident {shlex.quote(conv.conv_id)} {shlex.quote(inst_dir)}"
        try:
            win_id = subprocess.check_output(
                ["tmux", "new-window", "-t", session, "-n", f"ro:{win_name}", "-P", "-F", "#{window_id}", cmd_str],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3.0,
            ).strip()
            if win_id:
                subprocess.run(
                    ["tmux", "set-window-option", "-t", win_id, "@agy_readonly", "1"],
                    stderr=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
        except (subprocess.SubprocessError, FileNotFoundError):
            pass
        return
    if conv.tmux_window_index is not None:
        target = f"{session}:{conv.tmux_window_index}"
        subprocess.run(
            ["tmux", "select-window", "-t", target],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        _nudge_window_redraw(target)
        return
    if conv.tmux_window_id:
        subprocess.run(
            ["tmux", "select-window", "-t", conv.tmux_window_id],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        _nudge_window_redraw(conv.tmux_window_id)
        return
    cwd = conv.workspace if conv.workspace and os.path.isdir(conv.workspace) else os.getcwd()
    prefix = "cdx:" if conv.engine == "codex" else ""
    win_name = truncate_display(prefix + (sanitize_one_line(conv.title) or conv.engine), 24, ellipsis="…")
    cmd_str = " ".join(shlex.quote(a) for a in engine_resume_cmd(conv))
    try:
        win_id = subprocess.check_output(
            [
                "tmux",
                "new-window",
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
    except (subprocess.SubprocessError, FileNotFoundError):
        pass


def launch_new_session_tmux(
    session: str,
    prompt: str,
    cwd: str,
    engine: str = "agy",
    model: Optional[str] = None,
    effort: Optional[str] = None,
    title_override: Optional[str] = None,
    detached: bool = False,
    llmgw_app: str = "",
) -> Optional[Tuple[str, str]]:
    clean_prompt = sanitize_one_line(prompt)
    clean_title = sanitize_one_line(title_override or "") or clean_prompt or f"new-{engine}"
    prefix = "cdx:" if engine == "codex" else ""
    win_name = truncate_display(prefix + clean_title, 24, ellipsis="...")
    eff_app = llmgw_app
    if engine == "agy" and not eff_app and model:
        _, eff_app = parse_agy_model_spec(model)
    cmd_str = " ".join(shlex.quote(a) for a in engine_new_cmd(engine, prompt, model=model, effort=effort, llmgw_app=eff_app))
    tmux_args = ["tmux", "new-window"]
    if detached:
        tmux_args.append("-d")
    tmux_args += [
        "-t",
        session,
        "-c",
        cwd,
        "-n",
        win_name,
        "-P",
        "-F",
        "#{window_id}\t#{window_index}",
        cmd_str,
    ]
    try:
        out = subprocess.check_output(
            tmux_args,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3.0,
        ).strip()
        parts = out.split("\t")
        win_id = parts[0].strip() if parts else ""
        win_idx = parts[1].strip() if len(parts) >= 2 else ""
        if win_id:
            now_s = f"{time.time():.3f}"
            custom_t = sanitize_one_line(title_override or "")
            for opt, val in (
                ("@agy_pending_title", clean_title),
                ("@agy_pending_custom_title", custom_t),
                ("@agy_pending_llmgw_app", eff_app),
                ("@agy_pending_ts", now_s),
                ("@agy_pending_cwd", cwd),
                ("@agy_pending_engine", engine),
            ):
                subprocess.run(
                    ["tmux", "set-window-option", "-t", win_id, opt, val],
                    stderr=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
            return win_id, win_idx
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    return None


def kill_tmux_window(window_id: str) -> None:
    subprocess.run(
        ["tmux", "kill-window", "-t", window_id],
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )


# ---------------------------------------------------------------------------
# Curses TUI
# ---------------------------------------------------------------------------

class AgyHubTUI:
    def __init__(self, stdscr: curses.window, tmux_session: Optional[str], cwd: str) -> None:
        self.stdscr = stdscr
        self.tmux_session = tmux_session
        self.cwd = cwd
        self.convs: List[Conversation] = []
        self.selected_idx = 0
        self.scroll_offset = 0
        self.search_query = ""
        self.show_archived = False
        self.workspace_only = True
        self.engines: List[str] = available_engines()
        self.new_engine: str = self.engines[0]
        self.mode = "browse"  # "browse" | "new" | "search" | "rename"
        self.input_buf = ""
        self.input_pos = 0
        self.prompt_history: List[str] = []
        self.history_idx: Optional[int] = None
        self.status_msg = ""
        self.status_until = 0.0
        self.last_refresh = 0.0

        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
        curses.nonl()  # Distinguish Enter ('\r') from Ctrl-J ('\n') for multiline input
        curses.curs_set(0)
        self.stdscr.keypad(True)
        self.stdscr.timeout(1500)
        self._init_colors()

    def _init_colors(self) -> None:
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        curses.init_pair(1, curses.COLOR_YELLOW, bg)   # header / accent / running
        curses.init_pair(2, curses.COLOR_GREEN, bg)    # active / live
        curses.init_pair(3, curses.COLOR_CYAN, bg)     # selected / prompt
        curses.init_pair(4, curses.COLOR_WHITE, bg)    # primary text
        curses.init_pair(5, curses.COLOR_MAGENTA, bg)  # pinned / badge
        curses.init_pair(6, curses.COLOR_RED, bg)      # warning / error

    def set_status(self, msg: str, secs: float = 3.0) -> None:
        self.status_msg = msg
        self.status_until = time.time() + secs

    def refresh(self) -> None:
        selected_uid = self.current_conv().uid if self.visible_convs() else None
        self.convs = load_conversations(self.tmux_session)
        self.last_refresh = time.time()
        vis = self.visible_convs()
        if selected_uid and vis:
            for i, c in enumerate(vis):
                if c.uid == selected_uid:
                    self.selected_idx = i
                    return
        self.selected_idx = max(0, min(self.selected_idx, len(vis) - 1)) if vis else 0

    def visible_convs(self) -> List[Conversation]:
        out: List[Conversation] = []
        raw_q = self.search_query.strip()
        full_text = False
        if raw_q.lower().startswith("n:"):
            raw_q = raw_q[2:].strip()
        elif raw_q.lower().startswith("all:"):
            raw_q = raw_q[4:].strip()
            full_text = True
        terms = [t for t in raw_q.lower().split() if t]
        for c in self.convs:
            if c.archived and not self.show_archived:
                continue
            # Always keep resident headless sessions visible regardless of workspace filter
            if c.resident_info is None:
                # Hide completely empty (0-step) idle untitled sessions unless show_archived/all is on or open in tmux
                if not self.show_archived and c.step_count == 0 and not c.tmux_window_id and c.title == "(untitled)":
                    continue
                if self.workspace_only and c.workspace and os.path.realpath(c.workspace) != os.path.realpath(self.cwd):
                    continue
            if terms:
                hay = (
                    f"{c.title} {c.summary} {c.workspace_short} {c.conv_id}".lower()
                    if full_text
                    else c.title.lower()
                )
                if not all(t in hay for t in terms):
                    continue
            out.append(c)
        return out

    def current_conv(self) -> Optional[Conversation]:
        vis = self.visible_convs()
        if not vis:
            return None
        self.selected_idx = max(0, min(self.selected_idx, len(vis) - 1))
        return vis[self.selected_idx]

    def safe_addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.stdscr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        max_cols = w - x - (1 if y == h - 1 else 0)
        if max_cols <= 0:
            return
        clipped = truncate_display(text, max_cols, ellipsis="")
        try:
            self.stdscr.addstr(y, x, clipped, attr)
        except curses.error:
            pass

    def draw(self) -> None:
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        vis = self.visible_convs()
        pinned_list = [c for c in vis if c.pinned]
        working = [c for c in vis if (not c.pinned) and c.is_working]
        completed = [c for c in vis if (not c.pinned) and (not c.is_working)]

        # Header
        ws_label = self.cwd.replace(str(pathlib.Path.home()), "~")
        mode_tag = f"tmux:{self.tmux_session}" if self.tmux_session else "direct"
        self.safe_addstr(0, 2, "AGY Hub", curses.color_pair(1) | curses.A_BOLD)
        self.safe_addstr(0, 11, f"· {ws_label}  [{mode_tag}]", curses.A_DIM)

        stats_parts: List[str] = []
        if pinned_list:
            stats_parts.append(f"{len(pinned_list)} pinned")
        stats_parts.append(f"{len(working)} working")
        stats_parts.append(f"{len(completed)} completed")
        stats = " · ".join(stats_parts)
        filters: List[str] = []
        if not self.workspace_only:
            filters.append("all-ws")
        if self.show_archived:
            filters.append("+archived/empty")
        if self.search_query:
            filters.append(f'filter:"{self.search_query}"')
        if filters:
            stats += "   [" + " | ".join(filters) + "]"
        self.safe_addstr(1, 2, stats, curses.A_DIM)

        # Build renderable rows: ("header", label) or ("item", flat_index, conv)
        rows: List[Tuple] = []
        idx = 0
        if pinned_list:
            rows.append(("header", "Pinned"))
            for c in pinned_list:
                rows.append(("item", idx, c))
                idx += 1
            rows.append(("spacer", ""))
        if working:
            rows.append(("header", "Working"))
            for c in working:
                rows.append(("item", idx, c))
                idx += 1
            rows.append(("spacer", ""))
        if completed:
            rows.append(("header", "Completed"))
            for c in completed:
                rows.append(("item", idx, c))
                idx += 1

        # Pre-compute wrapped input lines so multi-line prompts expand cleanly
        input_lines = 1
        wrapped_input: List[Tuple[int, int, str]] = []
        input_prefix, input_prefix_attr = self._input_prefix()
        input_start_x = 1 + len(input_prefix)
        input_avail_w = max(8, w - input_start_x - 2)
        if self.mode in ("new", "search", "rename"):
            wrapped_input = self._wrap_input(self.input_buf, input_avail_w)
            max_vis_lines = 4 if self.mode == "new" else 1
            input_lines = max(1, min(max_vis_lines, len(wrapped_input)))

        list_top = 3
        list_bottom = h - 3 - input_lines  # divider + input_lines + help bar
        list_height = max(1, list_bottom - list_top)

        # Keep selected item inside scroll window
        selected_row = 0
        for ri, row in enumerate(rows):
            if row[0] == "item" and row[1] == self.selected_idx:
                selected_row = ri
                break
        if selected_row < self.scroll_offset:
            self.scroll_offset = max(0, selected_row - 1)
        elif selected_row >= self.scroll_offset + list_height:
            self.scroll_offset = selected_row - list_height + 1

        if not rows:
            self.safe_addstr(list_top + 1, 4, "No conversations found. Press 'n' to start a new agy session.", curses.A_DIM)
        else:
            # Column layout: [pointer+icon] [title ~34%] [summary ~54%] [time ~6]
            title_cols = max(18, min(38, int(w * 0.34)))
            time_cols = 6
            time_x = w - time_cols - 2
            summary_x = 6 + title_cols + 2
            summary_cols = max(10, time_x - summary_x - 2)

            for line_i in range(list_height):
                ri = self.scroll_offset + line_i
                if ri >= len(rows):
                    break
                y = list_top + line_i
                row = rows[ri]
                if row[0] == "header":
                    self.safe_addstr(y, 2, row[1], curses.A_BOLD)
                elif row[0] == "spacer":
                    continue
                elif row[0] == "item":
                    _, item_idx, c = row
                    is_sel = (item_idx == self.selected_idx) and (self.mode in ("browse", "search"))
                    pointer = ">" if is_sel else " "

                    if c.resident_info:
                        icon, icon_attr = "★", curses.color_pair(5) | curses.A_BOLD
                    elif c.is_running:
                        icon, icon_attr = "✦", curses.color_pair(1) | curses.A_BOLD
                    elif c.tmux_window_id:
                        icon, icon_attr = "●", curses.color_pair(2) | curses.A_BOLD
                    elif c.is_open_lock:
                        icon, icon_attr = "*", curses.color_pair(2)
                    elif c.pinned or c.starred:
                        icon, icon_attr = "★", curses.color_pair(5)
                    else:
                        icon, icon_attr = "•", curses.A_DIM

                    title_attr = (curses.color_pair(3) | curses.A_BOLD) if is_sel else curses.color_pair(4)
                    if c.archived:
                        title_attr |= curses.A_DIM

                    self.safe_addstr(y, 1, pointer, curses.color_pair(3) | curses.A_BOLD)
                    self.safe_addstr(y, 3, icon, icon_attr)

                    multi_engine = len(self.engines) > 1
                    if c.resident_info:
                        badge = c.resident_info.get("badge", "[Resident]") + " "
                    else:
                        badge = f"{engine_badge(c.engine)} " if multi_engine else ""
                    title_text = pad_display(badge + sanitize_one_line(c.title), title_cols)
                    self.safe_addstr(y, 5, title_text, title_attr)

                    if c.resident_info:
                        rstate = c.resident_info.get("state") or "resident"
                        sum_text = f"[{rstate} · 只读] " + (c.summary or "")
                        sum_attr = curses.color_pair(5) if not is_sel else curses.color_pair(4)
                    elif c.is_running:
                        sum_text = "[running] " + (c.summary or "")
                        sum_attr = curses.color_pair(1)
                    elif c.summary:
                        sum_text = c.summary
                        sum_attr = curses.A_DIM if not is_sel else curses.color_pair(4)
                    else:
                        sum_text = "idle" if not c.is_working else "active"
                        sum_attr = curses.A_DIM

                    self.safe_addstr(y, summary_x, truncate_display(sanitize_one_line(sum_text), summary_cols), sum_attr)
                    rel = format_rel_time(c.last_modified)
                    self.safe_addstr(y, time_x, rel.rjust(time_cols), curses.A_DIM)

        # Divider
        div_y = h - 2 - input_lines
        self.safe_addstr(div_y, 0, "─" * max(1, w - 1), curses.A_DIM)

        # Bottom input / prompt bar
        bar_y = div_y + 1
        cursor_pos_xy: Optional[Tuple[int, int]] = None
        if self.mode in ("new", "search", "rename"):
            curses.curs_set(1)
            self.safe_addstr(bar_y, 1, input_prefix, input_prefix_attr)
            cur_row, cur_col = self._cursor_row_col(wrapped_input, self.input_pos)
            # Scroll visual lines if total lines exceed input_lines
            top_line = 0
            if cur_row >= input_lines:
                top_line = cur_row - input_lines + 1
            for i in range(input_lines):
                li = top_line + i
                if li < len(wrapped_input):
                    self.safe_addstr(bar_y + i, input_start_x, wrapped_input[li][2], curses.color_pair(4))
            vis_row = cur_row - top_line
            cursor_pos_xy = (bar_y + vis_row, min(w - 2, input_start_x + cur_col))
        else:
            curses.curs_set(0)
            if self.status_msg and time.time() < self.status_until:
                self.safe_addstr(bar_y, 2, self.status_msg, curses.color_pair(2))
            else:
                if len(self.engines) > 1:
                    hint = f"> describe a task for a new [{self.new_engine}] session (Tab: switch engine)"
                else:
                    hint = "> describe a task for a new session"
                self.safe_addstr(bar_y, 1, hint, curses.A_DIM)

        # Footer shortcuts
        help_y = h - 1
        if self.mode == "browse":
            footer = " Enter/→:open  ↑↓:select  Tab:engine  Ctrl-F:find  Ctrl-T:pin  Ctrl-X:hide  F2:rename  Ctrl-C:detach "
            if self.tmux_session:
                footer += " │ ←(空)/F12:hub"
        elif self.mode == "search":
            footer = " ↑↓:select  Enter:return  Esc:clear  (按名字包含匹配，支持 n:前缀 / all:全文) "
        elif self.mode == "new" and len(self.engines) > 1:
            footer = " Enter:confirm  Tab:switch-engine  Ctrl-J:newline  Esc:cancel  ←→↑↓:move "
        else:
            footer = " Enter:confirm  Ctrl-J:newline  Esc:cancel  ←→↑↓:move  Home/End  Ctrl-U/K/W:edit "
        self.safe_addstr(help_y, 0, footer, curses.A_DIM)

        # Place cursor nicely when in text-input mode
        if cursor_pos_xy is not None:
            try:
                self.stdscr.move(cursor_pos_xy[0], cursor_pos_xy[1])
            except curses.error:
                pass

        self.stdscr.refresh()

    def _input_prefix(self) -> Tuple[str, int]:
        if self.mode == "new":
            if len(self.engines) > 1:
                col = curses.color_pair(1) if self.new_engine == "codex" else curses.color_pair(3)
                return f"> new [{self.new_engine}]: ", col | curses.A_BOLD
            return "> new session: ", curses.color_pair(3) | curses.A_BOLD
        if self.mode == "search":
            return "⌕ ", curses.color_pair(1) | curses.A_BOLD
        if self.mode == "rename":
            return "rename: ", curses.color_pair(5) | curses.A_BOLD
        return "", curses.color_pair(4)

    @staticmethod
    def _wrap_input(text: str, max_cols: int) -> List[Tuple[int, int, str]]:
        """Wrap input text into visual lines [(start_idx, end_idx, line_str), ...] by display width."""
        if max_cols <= 1:
            max_cols = 2
        lines: List[Tuple[int, int, str]] = []
        start = 0
        col = 0
        buf: List[str] = []
        for idx, ch in enumerate(text):
            if ch == "\n":
                lines.append((start, idx, "".join(buf)))
                buf = []
                start = idx + 1
                col = 0
                continue
            cw = char_width(ch)
            if col + cw > max_cols and buf:
                lines.append((start, idx, "".join(buf)))
                buf = [ch]
                start = idx
                col = cw
            else:
                buf.append(ch)
                col += cw
        lines.append((start, len(text), "".join(buf)))
        return lines

    @staticmethod
    def _cursor_row_col(wrapped: List[Tuple[int, int, str]], pos: int) -> Tuple[int, int]:
        """Map character offset pos to (visual_row, display_col)."""
        if not wrapped:
            return 0, 0
        for r, (s, e, line) in enumerate(wrapped):
            if s <= pos <= e:
                # If pos == e and there is a next line starting at e (soft-wrap), prefer next line start
                # unless it's the last line or preceded by a newline
                if pos == e and r + 1 < len(wrapped) and wrapped[r + 1][0] == e:
                    continue
                return r, display_width(line[: pos - s])
        last_r = len(wrapped) - 1
        return last_r, display_width(wrapped[last_r][2])

    @staticmethod
    def _pos_at_visual_col(wrapped: List[Tuple[int, int, str]], row: int, target_col: int) -> int:
        s, e, line = wrapped[row]
        col = 0
        for i, ch in enumerate(line):
            cw = char_width(ch)
            if col + cw > target_col:
                return s + i
            col += cw
        return e

    def run_foreground(self, args: List[str], cwd: str) -> None:
        """Suspend curses, run agy in foreground, then restore curses."""
        curses.def_prog_mode()
        curses.endwin()
        try:
            subprocess.run(args, cwd=cwd)
        finally:
            curses.reset_prog_mode()
            self.stdscr.refresh()
            self.refresh()

    def handle_input_mode(self, ch: object) -> None:
        self.input_pos = max(0, min(self.input_pos, len(self.input_buf)))
        if ch == "\x1b" or ch == 27:  # Esc
            if self.mode == "search":
                self.search_query = ""
            self.mode = "browse"
            self.input_buf = ""
            self.input_pos = 0
            self.history_idx = None
            return
        # Tab in `new` mode cycles target engine (agy <-> codex <-> ...)
        if ch == "\t" and self.mode == "new" and len(self.engines) > 1:
            idx = self.engines.index(self.new_engine) if self.new_engine in self.engines else 0
            self.new_engine = self.engines[(idx + 1) % len(self.engines)]
            return
        # Ctrl-J ('\n' with curses.nonl()) inserts a newline in `new` mode; Enter ('\r' / KEY_ENTER) submits
        if ch == "\n" and self.mode == "new":
            self.input_buf = self.input_buf[: self.input_pos] + "\n" + self.input_buf[self.input_pos :]
            self.input_pos += 1
            return
        if ch in ("\n", "\r", curses.KEY_ENTER):
            val = self.input_buf.strip()
            if self.mode == "new":
                if val and (not self.prompt_history or self.prompt_history[-1] != val):
                    self.prompt_history.append(val)
                eng = self.new_engine
                self.mode = "browse"
                self.input_buf = ""
                self.input_pos = 0
                self.history_idx = None
                if self.tmux_session:
                    sess = active_hub_session(self.tmux_session) or self.tmux_session
                    launch_new_session_tmux(sess, val, self.cwd, engine=eng)
                    self.set_status(f"Launched new {eng} session in tmux")
                else:
                    self.run_foreground(engine_new_cmd(eng, val), self.cwd)
            elif self.mode == "search":
                self.search_query = val
                vis = self.visible_convs()
                self.selected_idx = max(0, min(self.selected_idx, len(vis) - 1)) if vis else 0
                self.mode = "browse"
                self.input_buf = ""
                self.input_pos = 0
            elif self.mode == "rename":
                c = self.current_conv()
                self.mode = "browse"
                self.input_buf = ""
                self.input_pos = 0
                if c and val:
                    if save_conv_title(c, val):
                        if c.tmux_window_id:
                            prefix = "cdx:" if c.engine == "codex" else ""
                            sync_tmux_window_name(c.tmux_window_id, prefix + val)
                        self.refresh()
                        self.set_status(f'Renamed to "{val}"')
                    else:
                        self.set_status("Failed to save renamed title")
            return
        # Cursor movement: Left / Right / Home / End
        if ch in (curses.KEY_LEFT, "\x02"):  # Left / Ctrl-B
            if self.input_pos > 0:
                self.input_pos -= 1
            return
        if ch in (curses.KEY_RIGHT, "\x06"):  # Right / Ctrl-F
            if self.input_pos < len(self.input_buf):
                self.input_pos += 1
            return
        if ch in (curses.KEY_HOME, "\x01"):  # Home / Ctrl-A
            self.input_pos = 0
            return
        if ch in (curses.KEY_END, "\x05"):  # End / Ctrl-E
            self.input_pos = len(self.input_buf)
            return
        # Up / Down: in search mode move list selection; otherwise move across wrapped visual lines / history
        if ch in (curses.KEY_UP, curses.KEY_DOWN):
            if self.mode == "search":
                vis = self.visible_convs()
                if vis:
                    if ch == curses.KEY_UP:
                        self.selected_idx = max(0, self.selected_idx - 1)
                    else:
                        self.selected_idx = min(len(vis) - 1, self.selected_idx + 1)
                return
            _, w = self.stdscr.getmaxyx()
            prefix, _ = self._input_prefix()
            avail_w = max(8, w - (1 + len(prefix)) - 2)
            wrapped = self._wrap_input(self.input_buf, avail_w)
            cur_row, cur_col = self._cursor_row_col(wrapped, self.input_pos)
            if ch == curses.KEY_UP:
                if cur_row > 0:
                    self.input_pos = self._pos_at_visual_col(wrapped, cur_row - 1, cur_col)
                elif self.mode == "new" and self.prompt_history:
                    if self.history_idx is None:
                        self.history_idx = len(self.prompt_history) - 1
                    elif self.history_idx > 0:
                        self.history_idx -= 1
                    self.input_buf = self.prompt_history[self.history_idx]
                    self.input_pos = len(self.input_buf)
                elif not self.input_buf:
                    self.mode = "browse"
            else:  # KEY_DOWN
                if cur_row + 1 < len(wrapped):
                    self.input_pos = self._pos_at_visual_col(wrapped, cur_row + 1, cur_col)
                elif self.mode == "new" and self.history_idx is not None:
                    if self.history_idx + 1 < len(self.prompt_history):
                        self.history_idx += 1
                        self.input_buf = self.prompt_history[self.history_idx]
                    else:
                        self.history_idx = None
                        self.input_buf = ""
                    self.input_pos = len(self.input_buf)
            return
        # Deletion: Backspace / Delete / Ctrl-U / Ctrl-K / Ctrl-W
        if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            if self.input_pos > 0:
                self.input_buf = self.input_buf[: self.input_pos - 1] + self.input_buf[self.input_pos :]
                self.input_pos -= 1
                if self.mode == "search":
                    self.search_query = self.input_buf
                    self.selected_idx = 0
            return
        if ch in (curses.KEY_DC, "\x04"):  # Delete / Ctrl-D
            if self.input_pos < len(self.input_buf):
                self.input_buf = self.input_buf[: self.input_pos] + self.input_buf[self.input_pos + 1 :]
                if self.mode == "search":
                    self.search_query = self.input_buf
                    self.selected_idx = 0
            return
        if ch == "\x15":  # Ctrl-U: delete to start of line
            self.input_buf = self.input_buf[self.input_pos :]
            self.input_pos = 0
            if self.mode == "search":
                self.search_query = self.input_buf
                self.selected_idx = 0
            return
        if ch == "\x0b":  # Ctrl-K: delete to end of line
            self.input_buf = self.input_buf[: self.input_pos]
            if self.mode == "search":
                self.search_query = self.input_buf
                self.selected_idx = 0
            return
        if ch == "\x17":  # Ctrl-W: delete previous word
            before = self.input_buf[: self.input_pos]
            after = self.input_buf[self.input_pos :]
            trimmed = re.sub(r"\S+\s*$", "", before) if before.strip() else ""
            self.input_buf = trimmed + after
            self.input_pos = len(trimmed)
            if self.mode == "search":
                self.search_query = self.input_buf
                self.selected_idx = 0
            return
        if isinstance(ch, str) and ch.isprintable():
            self.input_buf = self.input_buf[: self.input_pos] + ch + self.input_buf[self.input_pos :]
            self.input_pos += len(ch)
            if self.mode == "search":
                self.search_query = self.input_buf
                self.selected_idx = 0

    def loop(self) -> None:
        self.refresh()
        while True:
            if time.time() - self.last_refresh >= 2.0 and self.mode == "browse":
                self.refresh()
            self.draw()
            try:
                ch = self.stdscr.get_wch()
            except curses.error:
                continue
            except KeyboardInterrupt:
                if self.mode != "browse":
                    if self.mode == "search":
                        self.search_query = ""
                    self.mode = "browse"
                    self.input_buf = ""
                    self.input_pos = 0
                    self.history_idx = None
                    continue
                if self.tmux_session:
                    detach_hub_client(self.tmux_session)
                    continue
                break

            if self.mode != "browse":
                self.handle_input_mode(ch)
                continue

            vis = self.visible_convs()
            if ch == curses.KEY_UP:
                if vis:
                    self.selected_idx = max(0, self.selected_idx - 1)
            elif ch == curses.KEY_DOWN:
                if vis:
                    self.selected_idx = min(len(vis) - 1, self.selected_idx + 1)
            elif ch == curses.KEY_PPAGE:
                if vis:
                    self.selected_idx = max(0, self.selected_idx - 10)
            elif ch == curses.KEY_NPAGE:
                if vis:
                    self.selected_idx = min(len(vis) - 1, self.selected_idx + 10)
            elif ch == curses.KEY_HOME:
                self.selected_idx = 0
            elif ch == curses.KEY_END:
                if vis:
                    self.selected_idx = len(vis) - 1
            elif ch in ("\n", "\r", curses.KEY_ENTER, curses.KEY_RIGHT):
                c = self.current_conv()
                if c:
                    if self.tmux_session:
                        sess = active_hub_session(self.tmux_session) or self.tmux_session
                        open_or_switch_tmux(sess, c)
                    elif c.resident_info:
                        inst_dir = c.resident_info.get("dir", "")
                        self.run_foreground([sys.executable, os.path.abspath(__file__), "--view-resident", c.conv_id, inst_dir], self.cwd)
                    else:
                        cwd = c.workspace if c.workspace and os.path.isdir(c.workspace) else self.cwd
                        self.run_foreground(engine_resume_cmd(c), cwd)
            elif ch == "\t":
                if len(self.engines) > 1:
                    idx = self.engines.index(self.new_engine) if self.new_engine in self.engines else 0
                    self.new_engine = self.engines[(idx + 1) % len(self.engines)]
                    self.set_status(f"New session engine: [{self.new_engine}]")
                else:
                    self.mode = "new"
                    self.input_buf = ""
                    self.input_pos = 0
                    self.history_idx = None
            elif ch == "\x06":  # Ctrl-F: find
                self.mode = "search"
                self.input_buf = self.search_query
                self.input_pos = len(self.input_buf)
            elif ch == "\x14":  # Ctrl-T: toggle pin
                c = self.current_conv()
                if c and not c.conv_id.startswith("pending-"):
                    new_pinned = not c.pinned
                    if save_conv_pinned(c, new_pinned):
                        self.refresh()
                        self.set_status(f'Pinned "{c.title}"' if new_pinned else f'Unpinned "{c.title}"')
                    else:
                        self.set_status("Failed to update pin state")
            elif ch == "\x18":  # Ctrl-X: hide/archive from hub (keeps local history intact)
                c = self.current_conv()
                if c:
                    if c.conv_id.startswith("pending-"):
                        if c.tmux_window_id:
                            kill_tmux_window(c.tmux_window_id)
                        self.refresh()
                        self.set_status(f'Closed "{c.title}"')
                    else:
                        if c.tmux_window_id and not c.resident_info:
                            kill_tmux_window(c.tmux_window_id)
                        ok = save_conv_archived(c, True)
                        if ok:
                            self.refresh()
                            self.set_status(f'Removed "{c.title}" from hub (history kept)')
                        else:
                            self.set_status("Failed to archive conversation")
            elif ch == curses.KEY_F2:
                c = self.current_conv()
                if c:
                    self.mode = "rename"
                    self.input_buf = "" if c.title == "(untitled)" else c.title
                    self.input_pos = len(self.input_buf)
            elif ch == "\x1b" and self.search_query:
                self.search_query = ""
                self.selected_idx = 0
            elif isinstance(ch, str) and ch.isprintable():
                # Typing any printable character directly starts a new session prompt
                self.mode = "new"
                self.input_buf = ch
                self.input_pos = len(ch)
                self.history_idx = None


# ---------------------------------------------------------------------------
# Non-interactive --list output & entrypoint
# ---------------------------------------------------------------------------

def _extract_clean_user_text(raw: str) -> str:
    """Extract human-readable user message from <bundled_lark_messages> or <USER_REQUEST>."""
    # 1. TaroCub Lark bridge format: extract body: ... inside <bundled_lark_messages>
    m_bundle = re.search(r"<bundled_lark_messages>(.*?)</bundled_lark_messages>", raw, re.S)
    if m_bundle:
        block = m_bundle.group(1)
        bodies = re.findall(r"(?:^|\n)body:\s*\n(.*?)(?=\nmessage\s+\d+:|\Z)", block, re.S)
        if bodies:
            cleaned = "\n".join(b.strip() for b in bodies if b.strip())
            if cleaned:
                return cleaned
    # 2. Strip <private_bridge_instructions>...</private_bridge_instructions> and <lark_sender_context>...
    text = re.sub(r"<private_bridge_instructions>.*?</private_bridge_instructions>", "", raw, flags=re.S)
    text = re.sub(r"<lark_sender_context>.*?</lark_sender_context>", "", text, flags=re.S)
    m_req = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S)
    if m_req:
        text = m_req.group(1)
    text = re.sub(r"</?(?:user_message|bundled_lark_messages)>", "", text)
    return text.strip()


def _render_md_ansi(text: str) -> str:
    """Lightweight ANSI markdown renderer for readable terminal chat display."""
    RST = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    CYAN = "\033[36m"
    out_lines: List[str] = []
    in_code = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
            out_lines.append(f"{DIM}{line}{RST}")
            continue
        if in_code:
            out_lines.append(f"{CYAN}{line}{RST}")
            continue
        # Headings
        if re.match(r"^#{1,4}\s+", line):
            out_lines.append(f"{BOLD}{CYAN}{line}{RST}")
            continue
        # Inline bold and code
        styled = re.sub(r"\*\*(.+?)\*\*", rf"{BOLD}\1{RST}", line)
        styled = re.sub(r"`([^`]+)`", rf"{CYAN}\1{RST}", styled)
        out_lines.append(styled)
    return "\n".join(out_lines)


def _format_local_hhmm(iso_ts: str) -> str:
    dt = parse_timestamp(iso_ts)
    return dt.strftime("%m-%d %H:%M") if dt else ""


def render_resident_chat(conv_id: str, inst_dir: str) -> str:
    """Render a resident headless session's transcript.jsonl as a clean agy-like conversation."""
    RST = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    CYAN = "\033[36m"
    GREEN = "\033[32m"
    MAGENTA = "\033[35m"
    BLUE = "\033[94m"

    ann = read_annotation(conv_id)
    title = str(ann.get("title") or "").strip() or conv_id[:8]
    health_state = "resident"
    inst_path = pathlib.Path(inst_dir) if inst_dir else None
    if inst_path and (inst_path / "lark-health.json").is_file():
        try:
            hdata = json.loads((inst_path / "lark-health.json").read_text(encoding="utf-8", errors="replace"))
            health_state = str(hdata.get("state") or health_state)
        except (OSError, json.JSONDecodeError):
            pass

    lines: List[str] = []
    lines.append(f"{MAGENTA}{BOLD}★ [Lark Bot] {title}{RST}  {DIM}· {health_state} · 只读镜像（按 q 返回 agy-hub）{RST}")
    lines.append(f"{DIM}{'─' * 78}{RST}")
    lines.append("")

    transcript = APP_DATA_DIR / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not transcript.is_file():
        lines.append(f"{DIM}(暂无对话记录: {transcript}){RST}")
        return "\n".join(lines) + "\n"

    pending_tools: List[str] = []

    def flush_tools() -> None:
        if not pending_tools:
            return
        if len(pending_tools) <= 3:
            summary = ", ".join(pending_tools)
        else:
            summary = f"{', '.join(pending_tools[:2])} 等共 {len(pending_tools)} 次工具调用"
        lines.append(f"{GREEN}●{RST} {DIM}{summary}{RST}")
        pending_tools.clear()

    try:
        raw_lines = transcript.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        lines.append(f"(读取 transcript 失败: {e})")
        return "\n".join(lines) + "\n"

    for raw_ln in raw_lines:
        if not raw_ln.strip():
            continue
        try:
            d = json.loads(raw_ln)
        except json.JSONDecodeError:
            continue
        src = d.get("source")
        typ = d.get("type")
        ts_str = _format_local_hhmm(str(d.get("created_at") or ""))

        if typ == "USER_INPUT":
            flush_tools()
            body = _extract_clean_user_text(str(d.get("content") or ""))
            if not body:
                continue
            ts_tag = f"  {DIM}[{ts_str}]{RST}" if ts_str else ""
            body_lines = body.splitlines()
            lines.append(f"{BLUE}{BOLD}> {body_lines[0]}{RST}{ts_tag}")
            for bl in body_lines[1:]:
                lines.append(f"{BLUE}  {bl}{RST}")
            lines.append("")
        elif src == "MODEL" and typ == "PLANNER_RESPONSE":
            tcs = d.get("tool_calls") or []
            for tc in tcs:
                if isinstance(tc, dict) and tc.get("name"):
                    pending_tools.append(str(tc["name"]))
            content = str(d.get("content") or "").strip()
            if content:
                flush_tools()
                lines.append(_render_md_ansi(content))
                if ts_str:
                    lines.append(f"{DIM}  — {ts_str}{RST}")
                lines.append("")

    flush_tools()
    lines.append(f"{DIM}{'─' * 78}{RST}")
    lines.append(f"{DIM}只读视图（由后台常驻进程持有，防止冲突抢锁） · 滚轮/↑↓翻页 · 按 q 返回 agy-hub{RST}")
    return "\n".join(lines) + "\n"


def _wrap_styled_line(text: str, max_cols: int, style: str) -> List[Tuple[str, str]]:
    """Wrap a plain text line into [(chunk, style), ...] respecting CJK display width."""
    if max_cols <= 2:
        return [(text, style)]
    if not text:
        return [("", style)]
    out: List[Tuple[str, str]] = []
    cur: List[str] = []
    w = 0
    for ch in text:
        cw = char_width(ch)
        if w + cw > max_cols and cur:
            out.append(("".join(cur), style))
            cur = [ch]
            w = cw
        else:
            cur.append(ch)
            w += cw
    out.append(("".join(cur), style))
    return out


def _build_resident_lines(conv_id: str, inst_dir: str, width: int) -> Tuple[str, str, List[Tuple[str, str]]]:
    """Build wrapped styled lines [(text, style), ...] for curses read-only chat viewer."""
    ann = read_annotation(conv_id)
    title = str(ann.get("title") or "").strip() or conv_id[:8]
    health_state = "resident"
    inst_path = pathlib.Path(inst_dir) if inst_dir else None
    if inst_path and (inst_path / "lark-health.json").is_file():
        try:
            hdata = json.loads((inst_path / "lark-health.json").read_text(encoding="utf-8", errors="replace"))
            health_state = str(hdata.get("state") or health_state)
        except (OSError, json.JSONDecodeError):
            pass

    body_w = max(20, width - 4)
    lines: List[Tuple[str, str]] = []
    transcript = APP_DATA_DIR / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not transcript.is_file():
        lines.append((f"(暂无对话记录: {transcript})", "dim"))
        return title, health_state, lines

    pending_tools: List[str] = []

    def flush_tools() -> None:
        if not pending_tools:
            return
        if len(pending_tools) <= 3:
            summary = ", ".join(pending_tools)
        else:
            summary = f"{', '.join(pending_tools[:2])} 等共 {len(pending_tools)} 次工具调用"
        lines.extend(_wrap_styled_line(f"● {summary}", body_w, "tool"))
        pending_tools.clear()

    try:
        raw_lines = transcript.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        lines.append((f"(读取 transcript 失败: {e})", "dim"))
        return title, health_state, lines

    for raw_ln in raw_lines:
        if not raw_ln.strip():
            continue
        try:
            d = json.loads(raw_ln)
        except json.JSONDecodeError:
            continue
        src = d.get("source")
        typ = d.get("type")
        ts_str = _format_local_hhmm(str(d.get("created_at") or ""))

        if typ == "USER_INPUT":
            flush_tools()
            body = _extract_clean_user_text(str(d.get("content") or ""))
            if not body:
                continue
            ts_tag = f"  [{ts_str}]" if ts_str else ""
            body_lines = body.splitlines()
            lines.extend(_wrap_styled_line(f"> {body_lines[0]}{ts_tag}", body_w, "user"))
            for bl in body_lines[1:]:
                lines.extend(_wrap_styled_line(f"  {bl}", body_w, "user"))
            lines.append(("", "normal"))
        elif src == "MODEL" and typ == "PLANNER_RESPONSE":
            tcs = d.get("tool_calls") or []
            for tc in tcs:
                if isinstance(tc, dict) and tc.get("name"):
                    pending_tools.append(str(tc["name"]))
            content = str(d.get("content") or "").strip()
            if content:
                flush_tools()
                in_code = False
                for cl in content.splitlines():
                    if cl.strip().startswith("```"):
                        in_code = not in_code
                        lines.extend(_wrap_styled_line(cl, body_w, "dim"))
                        continue
                    if in_code:
                        lines.extend(_wrap_styled_line(cl, body_w, "code"))
                    elif re.match(r"^#{1,4}\s+", cl):
                        lines.extend(_wrap_styled_line(cl, body_w, "heading"))
                    else:
                        clean_cl = re.sub(r"\*\*(.+?)\*\*", r"\1", cl)
                        lines.extend(_wrap_styled_line(clean_cl, body_w, "normal"))
                if ts_str:
                    lines.append((f"  — {ts_str}", "dim"))
                lines.append(("", "normal"))

    flush_tools()
    return title, health_state, lines


def view_resident_readonly(conv_id: str, inst_dir: str) -> None:
    """Interactive curses read-only chat viewer: touchpad/wheel scroll, auto-refresh, Left/Esc/q to exit."""
    def _run_viewer(stdscr: curses.window) -> None:
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
        curses.nonl()  # Distinguish Enter ('\r') from Ctrl-J ('\n') for multiline input
        curses.curs_set(0)
        stdscr.keypad(True)
        stdscr.timeout(2000)
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        except curses.error:
            pass
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        curses.init_pair(1, curses.COLOR_MAGENTA, bg)  # header
        curses.init_pair(2, curses.COLOR_CYAN, bg)     # user / code / heading
        curses.init_pair(3, curses.COLOR_GREEN, bg)    # tool
        curses.init_pair(4, curses.COLOR_WHITE, bg)    # normal

        style_map = {
            "user": curses.color_pair(2) | curses.A_BOLD,
            "heading": curses.color_pair(2) | curses.A_BOLD,
            "code": curses.color_pair(2),
            "tool": curses.color_pair(3) | curses.A_DIM,
            "dim": curses.A_DIM,
            "normal": curses.color_pair(4),
        }

        h, w = stdscr.getmaxyx()
        title, health_state, lines = _build_resident_lines(conv_id, inst_dir, w)
        view_h = max(1, h - 4)
        scroll = max(0, len(lines) - view_h)
        at_bottom = True
        last_reload = time.time()
        last_w = w

        while True:
            h, w = stdscr.getmaxyx()
            view_h = max(1, h - 4)
            now = time.time()
            if (now - last_reload >= 2.0) or (w != last_w):
                title, health_state, lines = _build_resident_lines(conv_id, inst_dir, w)
                last_reload = now
                last_w = w
                max_scroll = max(0, len(lines) - view_h)
                scroll = max_scroll if at_bottom else min(scroll, max_scroll)

            max_scroll = max(0, len(lines) - view_h)
            scroll = max(0, min(scroll, max_scroll))
            at_bottom = (scroll >= max_scroll)

            stdscr.erase()
            # Header
            hdr = f" ★ [Lark Bot] {title}  · {health_state} · 只读镜像"
            try:
                stdscr.addstr(0, 0, truncate_display(hdr, w - 1, ellipsis=""), curses.color_pair(1) | curses.A_BOLD)
                stdscr.addstr(1, 0, "─" * max(1, w - 1), curses.A_DIM)
            except curses.error:
                pass

            # Body
            for i in range(view_h):
                li = scroll + i
                if li >= len(lines):
                    break
                txt, st = lines[li]
                try:
                    stdscr.addstr(2 + i, 2, truncate_display(txt, max(1, w - 3), ellipsis=""), style_map.get(st, curses.color_pair(4)))
                except curses.error:
                    pass

            # Footer
            pct = 100 if max_scroll == 0 else int(round((scroll / max_scroll) * 100))
            footer = f" ←/Esc:返回Hub  ↑↓/滚轮/PgUp/PgDn:翻页  End:最新   [{pct}%] "
            try:
                stdscr.addstr(h - 2, 0, "─" * max(1, w - 1), curses.A_DIM)
                stdscr.addstr(h - 1, 0, truncate_display(footer, w - 1, ellipsis=""), curses.A_DIM)
            except curses.error:
                pass
            stdscr.refresh()

            try:
                ch = stdscr.get_wch()
            except curses.error:
                continue
            except KeyboardInterrupt:
                break

            if ch in (curses.KEY_LEFT, "\x1b", 27, "q"):
                break
            elif ch == curses.KEY_UP:
                scroll = max(0, scroll - 1)
                at_bottom = False
            elif ch == curses.KEY_DOWN:
                scroll = min(max_scroll, scroll + 1)
                at_bottom = (scroll >= max_scroll)
            elif ch == curses.KEY_PPAGE:
                scroll = max(0, scroll - max(1, view_h - 2))
                at_bottom = False
            elif ch == curses.KEY_NPAGE:
                scroll = min(max_scroll, scroll + max(1, view_h - 2))
                at_bottom = (scroll >= max_scroll)
            elif ch == curses.KEY_HOME:
                scroll = 0
                at_bottom = False
            elif ch == curses.KEY_END:
                scroll = max_scroll
                at_bottom = True
            elif ch == curses.KEY_MOUSE:
                try:
                    _, _, _, _, bstate = curses.getmouse()
                    if bstate & curses.BUTTON4_PRESSED:
                        scroll = max(0, scroll - 3)
                        at_bottom = False
                    elif bstate & (getattr(curses, "BUTTON5_PRESSED", 0x200000) | 0x200000):
                        scroll = min(max_scroll, scroll + 3)
                        at_bottom = (scroll >= max_scroll)
                except curses.error:
                    pass

    curses.wrapper(_run_viewer)


def print_list(cwd_only: bool, show_archived: bool) -> None:
    session = current_tmux_session() or TMUX_SESSION_DEFAULT
    convs = load_conversations(session)
    cwd = os.path.realpath(os.getcwd())
    pinned_list = []
    working = []
    completed = []
    for c in convs:
        if c.archived and not show_archived:
            continue
        if c.resident_info is None:
            if not show_archived and c.step_count == 0 and not c.tmux_window_id and c.title == "(untitled)":
                continue
            if cwd_only and c.workspace and os.path.realpath(c.workspace) != cwd:
                continue
        if c.pinned:
            pinned_list.append(c)
        elif c.is_working:
            working.append(c)
        else:
            completed.append(c)

    # Also include Claude Code background sessions (`claude agents --json --all`)
    claude_bin = shutil.which("claude")
    if claude_bin:
        try:
            out = subprocess.check_output(
                [claude_bin, "agents", "--json", "--all"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=4.0,
            )
            raw_cc = json.loads(out)
            ext_meta = _load_ext_meta()
            if isinstance(raw_cc, list):
                for it in raw_cc:
                    if not isinstance(it, dict) or it.get("kind") != "background":
                        continue
                    cc_id = str(it.get("sessionId") or it.get("id") or "").strip()
                    bg_id = str(it.get("id") or cc_id[:8]).strip()
                    if not cc_id:
                        continue
                    ov = ext_meta.get(f"claude:{cc_id}") if isinstance(ext_meta.get(f"claude:{cc_id}"), dict) else {}
                    archived = bool(ov.get("archived"))
                    if archived and not show_archived:
                        continue
                    ws = str(it.get("cwd") or "")
                    if cwd_only and ws and os.path.realpath(ws) != cwd:
                        continue
                    st_raw = str(it.get("state") or it.get("status") or "done").lower()
                    is_live = bool(it.get("pid")) or st_raw in ("working", "blocked", "running")
                    started_ms = float(it.get("startedAt") or 0)
                    last_dt = (
                        datetime.datetime.fromtimestamp(started_ms / 1000.0, tz=datetime.timezone.utc)
                        if started_ms > 0
                        else None
                    )
                    cc_conv = Conversation(
                        conv_id=cc_id,
                        title=str(ov.get("title") or it.get("name") or f"Claude ({bg_id})"),
                        summary=st_raw,
                        status="CASCADE_RUN_STATUS_RUNNING" if st_raw in ("working", "running") else "CASCADE_RUN_STATUS_IDLE",
                        last_modified=last_dt,
                        workspace=ws,
                        step_count=1,
                        pinned=bool(ov.get("pinned")),
                        archived=archived,
                        engine="claude",
                        tmux_window_id=f"cc:{bg_id}" if is_live else None,
                    )
                    if cc_conv.pinned:
                        pinned_list.append(cc_conv)
                    elif is_live:
                        working.append(cc_conv)
                    else:
                        completed.append(cc_conv)
        except Exception:
            pass

    def _sort_ts(c: Conversation) -> float:
        lm = c.last_modified
        if isinstance(lm, datetime.datetime):
            return lm.timestamp()
        return float(lm or 0)

    pinned_list.sort(key=_sort_ts, reverse=True)
    working.sort(key=_sort_ts, reverse=True)
    completed.sort(key=_sort_ts, reverse=True)

    header_parts = []
    if pinned_list:
        header_parts.append(f"{len(pinned_list)} pinned")
    header_parts.append(f"{len(working)} working")
    header_parts.append(f"{len(completed)} completed")
    print("AGY Hub · " + " · ".join(header_parts))

    multi_engine = len(available_engines()) > 1

    def _print_section(name: str, items: List[Conversation]) -> None:
        if not items:
            return
        print(f"\n{name}")
        for c in items:
            if c.resident_info:
                icon = "★"
                label = f"{c.resident_info.get('badge', '[Resident]')} {c.title}"
                snip = f"[{c.resident_info.get('state', 'resident')} · 只读] {c.summary}"
            else:
                icon = "★" if c.pinned else ("✦" if c.is_running else ("●" if c.tmux_window_id else "•"))
                eng_prefix = f"{engine_badge(c.engine)} " if multi_engine else ""
                label = eng_prefix + c.title
                snip = c.summary or ("active" if c.is_working else "idle")
            rel = format_rel_time(c.last_modified)
            print(f"  {icon} {pad_display(label, 38)}  {pad_display(snip, 44)}  {rel:>5}  {c.conv_id[:8]}")

    _print_section("Pinned", pinned_list)
    _print_section("Working", working)
    _print_section("Completed", completed)


# ---------------------------------------------------------------------------
# Cross-session messaging: `agy-hub list --json` & `agy-hub send`
# ---------------------------------------------------------------------------

_BLOCKED_PROMPT_PATTERNS = [
    re.compile(r"\bAllow\s+once\b", re.I),
    re.compile(r"\bAlways\s+allow\b", re.I),
    re.compile(r"\bDo\s+you\s+want\s+to\s+(?:proceed|allow|run|continue|make\s+this|apply|execute|create|delete|overwrite)\b", re.I),
    re.compile(r"\bPermission\s+(required|request)\b", re.I),
    re.compile(r"\bPress\s+Enter\s+to\s+confirm\b", re.I),
    re.compile(r"\bApprove\b.*\bDeny\b", re.I),
    re.compile(r"\bAccept\b.*\bReject\b", re.I),
    re.compile(r"\bEnter\s+to\s+select\b", re.I),
    re.compile(r"\bSelect\s+an\s+option\b", re.I),
    re.compile(r"\(y/n\)|\[y/N\]|\[Y/n\]"),
]


def _normalize_status(c: Conversation) -> str:
    if c.resident_info:
        st = (c.resident_info.get("status") or c.resident_info.get("state") or "IDLE").upper()
        return st
    if c.is_running:
        return "RUNNING"
    if c.status.startswith("CASCADE_RUN_STATUS_"):
        return c.status.replace("CASCADE_RUN_STATUS_", "")
    return c.status or "IDLE"


def _list_claude_communicable_sessions() -> List[Dict[str, Any]]:
    """Return online `claude agents` background sessions for cross-agent discovery & messaging."""
    claude_bin = shutil.which("claude")
    if not claude_bin:
        return []
    try:
        out = subprocess.check_output(
            [claude_bin, "agents", "--json"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=4.0,
        )
        raw_items = json.loads(out)
        if not isinstance(raw_items, list):
            return []
    except Exception:
        return []

    ext_meta = _load_ext_meta()
    records: List[Dict[str, Any]] = []
    relay_sock = pathlib.Path.home() / ".cctb" / "relay" / "inject.sock"
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("kind") or "")
        conv_id = str(it.get("sessionId") or it.get("id") or "").strip()
        bg_id = str(it.get("id") or conv_id[:8]).strip()
        if not conv_id:
            continue
        if kind == "interactive":
            if relay_sock.exists() and str(it.get("cwd") or "").endswith("relay-hub"):
                records.append({
                    "conversation_id": conv_id,
                    "short_id": conv_id[:8],
                    "engine": "claude",
                    "title": str(it.get("name") or "Abox信使(cc)"),
                    "mode": "headless",
                    "instance": "relay",
                    "instance_dir": str(relay_sock.parent),
                    "inject_socket": str(relay_sock),
                    "health": "connected",
                    "status": str(it.get("status") or "IDLE").upper(),
                    "workspace": str(it.get("cwd") or ""),
                    "updated_at": "",
                })
            continue
        if kind != "background" or not bg_id:
            continue
        uid = f"claude:{conv_id}"
        ov = ext_meta.get(uid) if isinstance(ext_meta.get(uid), dict) else {}
        if ov.get("archived"):
            continue
        title = str(ov.get("title") or it.get("name") or f"Claude ({bg_id})")
        st_raw = str(it.get("state") or it.get("status") or "IDLE").upper()
        started_ms = float(it.get("startedAt") or 0)
        started_iso = (
            datetime.datetime.fromtimestamp(started_ms / 1000.0).astimezone().isoformat(timespec="seconds")
            if started_ms > 0
            else ""
        )
        records.append({
            "conversation_id": conv_id,
            "short_id": bg_id[:8],
            "engine": "claude",
            "title": title,
            "mode": "claude-bg",
            "claude_bg_id": bg_id,
            "status": st_raw,
            "workspace": str(it.get("cwd") or ""),
            "updated_at": started_iso,
        })
    return records


def _deliver_claude_bg_message(bg_id: str, text: str) -> Tuple[bool, str]:
    """Briefly attach a PTY to `claude attach <bg_id>`, deliver bracketed-pasted text + Enter, and detach cleanly."""
    from agy_hub import cc_state as _cc_state

    if "\n" not in text and (text.startswith("/") or text.startswith("!")):
        payload = text.encode("utf-8")
    else:
        payload = b"\x1b[200~" + text.encode("utf-8") + b"\x1b[201~"
    return _cc_state.attach_send_bytes(
        bg_id,
        payload,
        trailing_enter=True,
        quiet_s=0.5,
        min_wait_s=0.65,
        max_wait_s=8.0,
        wait_after=1.0,
        log_dir=HUB_DATA_DIR,
    )


def list_communicable_sessions(session: str) -> List[Dict[str, Any]]:
    """Return all currently online communicable sessions (tmux agy/codex panes + resident headless + claude agents)."""
    convs = load_conversations(session)
    records: List[Dict[str, Any]] = []
    for c in convs:
        if c.archived:
            continue
        updated_iso = c.last_modified.isoformat() if c.last_modified else ""
        if c.resident_info:
            inst_dir = c.resident_info.get("dir", "")
            sock_p = pathlib.Path(inst_dir) / "inject.sock" if inst_dir else None
            inject_sock = str(sock_p) if (sock_p and sock_p.exists()) else ""
            records.append({
                "conversation_id": c.conv_id,
                "short_id": c.conv_id[:8],
                "title": c.title,
                "mode": "headless",
                "instance": c.resident_info.get("instance", ""),
                "instance_dir": inst_dir,
                "inject_socket": inject_sock,
                "health": c.resident_info.get("state", ""),
                "status": _normalize_status(c),
                "workspace": c.workspace,
                "updated_at": updated_iso,
            })
        elif c.tmux_window_index is not None and not c.conv_id.startswith("pending-"):
            records.append({
                "conversation_id": c.conv_id,
                "short_id": c.conv_id[:8],
                "engine": c.engine,
                "title": c.title,
                "mode": "tmux",
                "tmux_target": f"{session}:{c.tmux_window_index}.0",
                "tmux_window_id": c.tmux_window_id,
                "status": _normalize_status(c),
                "workspace": c.workspace,
                "updated_at": updated_iso,
            })
    records.extend(_list_claude_communicable_sessions())
    return records


def _resolve_send_target(query: str, sessions: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], Optional[str], List[Dict[str, Any]]]:
    """Resolve target by: 1) exact conv_id, 2) >=6-char id prefix, 3) exact title, 4) unique title substring."""
    q = query.strip()
    if not q:
        return None, "empty_target", []
    ql = q.lower()

    # 1. Exact conversation_id
    for s in sessions:
        if s["conversation_id"].lower() == ql:
            return s, None, []

    # 2. Prefix of conversation_id (>=6 chars)
    if len(ql) >= 6:
        pref = [s for s in sessions if s["conversation_id"].lower().startswith(ql)]
        if len(pref) == 1:
            return pref[0], None, []
        if len(pref) > 1:
            return None, "ambiguous_target", pref

    # 3. Exact title (case-insensitive)
    exact_t = [s for s in sessions if s["title"].strip().lower() == ql]
    if len(exact_t) == 1:
        return exact_t[0], None, []
    if len(exact_t) > 1:
        return None, "ambiguous_target", exact_t

    # 4. Unique substring match on title (case-insensitive)
    sub_t = [s for s in sessions if ql in s["title"].lower()]
    if len(sub_t) == 1:
        return sub_t[0], None, []
    if len(sub_t) > 1:
        return None, "ambiguous_target", sub_t

    return None, "target_not_found", []


def _check_pane_is_agy(tmux_target: str) -> Tuple[bool, str]:
    """Guardrail 1: verify target pane is actually running `agy` (never send to plain bash/zsh)."""
    try:
        out = subprocess.check_output(
            ["tmux", "display-message", "-t", tmux_target, "-p", "#{pane_current_command}\t#{pane_pid}\t#{pane_dead}"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip()
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        return False, f"tmux_pane_unreachable: {e}"

    parts = out.split("\t")
    if len(parts) < 3:
        return False, f"unexpected_tmux_output: {out!r}"
    cmd, pid_s, dead = parts[0].strip(), parts[1].strip(), parts[2].strip()
    if dead == "1":
        return False, "target_pane_dead"
    low_cmd = cmd.lower()
    if any(k in low_cmd for k in ("agy", "codex")):
        return True, f"pane_current_command={cmd}"

    # Fallback: check descendant processes of pane_pid for agy/codex
    if pid_s.isdigit():
        try:
            ps_out = subprocess.check_output(
                ["ps", "-o", "comm=", "--ppid", pid_s],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
            for line in ps_out.splitlines():
                if any(k in line.strip().lower() for k in ("agy", "codex")):
                    return True, f"child_process={line.strip()}"
        except (subprocess.SubprocessError, FileNotFoundError):
            pass

    return False, f"target_not_agy (pane_current_command={cmd!r})"


_AGY_SURVEY_PROMPT_RE = re.compile(
    r"How's the CLI experience so far\?|\[1\]\s*Good\b.*\[0\]\s*Skip\b",
    re.I | re.S,
)


def _dismiss_harmless_prompts(tmux_target: str, captured: Optional[str] = None) -> bool:
    """Auto-dismiss known non-destructive CLI modals (AGY survey, Codex update prompt) that hide the input prompt.

    Returns True if a dismissal key was sent.
    """
    if not tmux_target:
        return False
    cap = captured
    if cap is None:
        try:
            cap = subprocess.check_output(
                ["tmux", "capture-pane", "-p", "-t", tmux_target, "-S", "-20"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
        except (subprocess.SubprocessError, FileNotFoundError):
            return False

    non_empty = [ln.rstrip() for ln in cap.splitlines() if ln.strip()]
    footer_text = "\n".join(non_empty[-5:])

    # 1. AGY inline feedback survey (`[1] Good [2] Fine [3] Bad [0] Skip`) -> press `0`
    if _AGY_SURVEY_PROMPT_RE.search(footer_text):
        try:
            subprocess.run(
                ["tmux", "send-keys", "-t", tmux_target, "0"],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
            time.sleep(0.35)
            return True
        except (subprocess.SubprocessError, FileNotFoundError):
            return False

    # 2. Codex 'Update available ... esc skip / Skip until next version' modal -> press `Escape`
    if "Update available" in cap and ("esc skip" in cap.lower() or "Skip until next version" in cap):
        try:
            subprocess.run(
                ["tmux", "send-keys", "-t", tmux_target, "Escape"],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
            time.sleep(0.6)
            return True
        except (subprocess.SubprocessError, FileNotFoundError):
            return False

    return False


def _check_pane_ready_for_input(tmux_target: str, _retry_after_dismiss: bool = True) -> Tuple[bool, str]:
    """Guardrail 2: inspect bottom lines to reject real approval/choice modals without false-triggering on prose."""
    try:
        captured = subprocess.check_output(
            ["tmux", "capture-pane", "-p", "-t", tmux_target, "-S", "-20"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        )
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        return False, f"capture_pane_failed: {e}"

    if _retry_after_dismiss and _dismiss_harmless_prompts(tmux_target, captured=captured):
        return _check_pane_ready_for_input(tmux_target, _retry_after_dismiss=False)

    lines = [ln.rstrip() for ln in captured.splitlines()]
    non_empty = [ln for ln in lines if ln.strip()]

    # Only inspect the bottom 4 non-empty lines (TUI footer/modal zone) so prose in assistant replies
    # above the input bar (e.g. mentioning "Enter to select" or "[Y/n]") never blocks sending.
    footer_lines = non_empty[-4:]
    footer_text = "\n".join(footer_lines)

    for pat in _BLOCKED_PROMPT_PATTERNS:
        m = pat.search(footer_text)
        if m:
            return False, f"target_blocked_on_prompt (matched {m.group(0)!r})"

    # Require an active agy/codex prompt line (>, ❯, or ›) in the bottom 12 non-empty lines
    has_prompt = False
    for ln in non_empty[-12:]:
        stripped = ln.lstrip(" │┃║▏▎▍▌")
        if stripped.startswith(">") or stripped.startswith("❯") or stripped.startswith("›"):
            has_prompt = True
            break
    if not has_prompt:
        tail_ctx = " | ".join(ln.strip() for ln in non_empty[-3:-1] if ln.strip()) or (non_empty[-1].strip() if non_empty else "")
        extra = f" — pane tail: {tail_ctx[:140]}" if tail_ctx else ""
        return False, f"target_blocked_on_prompt (no active agy/codex input prompt found{extra})"

    return True, "prompt_ready"


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _call_unix_socket_json(socket_path: str, method: str, req_path: str, payload: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
    conn = _UnixHTTPConnection(socket_path, timeout=10.0)
    try:
        headers = {"Accept": "application/json"}
        body_bytes: Optional[bytes] = None
        if payload is not None:
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        conn.request(method, req_path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw}
        return resp.status, parsed if isinstance(parsed, dict) else {"data": parsed}
    finally:
        conn.close()


def _append_audit_log(record: Dict[str, Any]) -> None:
    """Guardrail 4: append delivery audit record as JSONL."""
    try:
        AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _relay_mod():
    _this_dir = pathlib.Path(__file__).resolve().parent
    if str(_this_dir.parent) not in sys.path:
        sys.path.insert(0, str(_this_dir.parent))
    from agy_hub import relay as _relay
    return _relay


def _my_node_id() -> str:
    """'abox' on the Hub machine; the configured node id on an edge node (e.g. a Mac)."""
    r = _relay_mod()
    return str(r.load_node_config().get("node_id") or r.LOCAL_NODE_ID)


def _remote_node_of(target: str) -> str:
    """Node id when `target` is namespaced to ANOTHER machine (e.g. 'mac:3f9a12c0'), else ''."""
    m = _relay_mod().NS_ID_RE.match(target or "")
    return m.group(1) if m and m.group(1) != _my_node_id() else ""


def _hub_call(method: str, path: str, body: Any = None, timeout: float = 75.0) -> Tuple[int, Dict[str, Any]]:
    client = _relay_mod().HubClient.for_this_machine()
    if client is None:
        return 503, {"ok": False, "error": "hub_unreachable", "detail": "找不到本机 Hub 端口 (~/.agy-hub/web.json) 或节点配置 (~/.agy-hub/node.json)"}
    try:
        status, res = client.request(method, path, body, timeout=timeout)
    except Exception as e:
        return 503, {"ok": False, "error": "hub_unreachable", "detail": str(e)}
    return status, (res if isinstance(res, dict) else {"ok": False, "detail": str(res)})


def _remote_sessions() -> List[Dict[str, Any]]:
    """Communicable sessions on the OTHER machines of the Hub network, in list_communicable_sessions() shape."""
    me = _my_node_id()
    if me == _relay_mod().LOCAL_NODE_ID:
        try:  # Hub machine without any registered node: nothing remote to list
            if not json.loads((HUB_DATA_DIR / "nodes.json").read_text(encoding="utf-8")):
                return []
        except Exception:
            return []
    status, res = _hub_call("GET", "api/node/sessions", timeout=20)
    if status != 200:
        return []
    out: List[Dict[str, Any]] = []
    for s in res.get("sessions") or []:
        cid = str(s.get("conv_id") or "")
        node = cid.split(":", 1)[0] if ":" in cid else ""
        if not node or node == me or s.get("archived"):
            continue
        out.append({
            "conversation_id": cid,
            "short_id": f"{node}:{str(s.get('short_id') or cid.split(':', 1)[1][:8])}",
            "engine": s.get("engine") or "",
            "title": s.get("title") or "",
            "status": str(s.get("status") or "").upper(),
            "mode": "remote",
            "node": node,
            "workspace": s.get("workspace") or "",
        })
    return out


def cmd_list(argv: List[str]) -> None:
    p = argparse.ArgumentParser(prog="agy-hub list", description="List online communicable agy sessions.")
    p.add_argument("--json", action="store_true", dest="as_json", help="Output JSON array of communicable sessions")
    p.add_argument("--session", default=TMUX_SESSION_DEFAULT, help=f"tmux base session (default: {TMUX_SESSION_DEFAULT})")
    p.add_argument("--all-workspaces", action="store_true", help="Include all workspaces in human-readable mode")
    p.add_argument("--all", action="store_true", help="Include archived/empty conversations in human-readable mode")
    args = p.parse_args(argv)

    remote = _remote_sessions()
    if args.as_json:
        records = list_communicable_sessions(args.session) + remote
        print(json.dumps(records, ensure_ascii=False, indent=2))
    else:
        print_list(cwd_only=(not args.all_workspaces), show_archived=args.all)
        if remote:
            print(f"\n其他节点 ({len(remote)}), 用 agy-hub send <节点:short_id> 发消息:")
            for r in remote:
                print(f"  {r['short_id']:<16} {engine_badge(r['engine']):<8} {r['status']:<8} {r['title']}")


def _list_offline_sessions(session: str) -> List[Dict[str, Any]]:
    """Return offline (closed/stopped) AGY, Codex, and Claude sessions so `agy-hub send` can report target_offline or --wake."""
    records: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for c in load_conversations(session):
        if c.archived or c.resident_info or c.tmux_window_index is not None or c.conv_id.startswith("pending-"):
            continue
        if c.conv_id in seen:
            continue
        seen.add(c.conv_id)
        records.append({
            "conversation_id": c.conv_id,
            "short_id": c.conv_id[:8],
            "engine": c.engine,
            "title": c.title,
            "mode": "offline-tmux",
            "status": "OFFLINE",
            "workspace": c.workspace,
            "_conv": c,
        })
    claude_bin = shutil.which("claude")
    if claude_bin:
        try:
            out = subprocess.check_output(
                [claude_bin, "agents", "--json", "--all"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=4.0,
            )
            raw_items = json.loads(out)
            ext_meta = _load_ext_meta()
            if isinstance(raw_items, list):
                for it in raw_items:
                    if not isinstance(it, dict) or it.get("kind") != "background":
                        continue
                    if it.get("pid") or it.get("state") in ("working", "blocked"):
                        continue
                    conv_id = str(it.get("sessionId") or it.get("id") or "").strip()
                    bg_id = str(it.get("id") or conv_id[:8]).strip()
                    if not conv_id or conv_id in seen:
                        continue
                    ov = ext_meta.get(f"claude:{conv_id}") if isinstance(ext_meta.get(f"claude:{conv_id}"), dict) else {}
                    if ov.get("archived"):
                        continue
                    seen.add(conv_id)
                    records.append({
                        "conversation_id": conv_id,
                        "short_id": bg_id[:8],
                        "engine": "claude",
                        "title": str(ov.get("title") or it.get("name") or f"Claude ({bg_id})"),
                        "mode": "offline-claude",
                        "claude_bg_id": bg_id,
                        "status": str(it.get("state") or "STOPPED").upper(),
                        "workspace": str(it.get("cwd") or ""),
                    })
        except Exception:
            pass
    return records


def _wake_offline_tmux_conv(conv: Conversation, session: str) -> Optional[str]:
    """Resume an offline AGY/Codex conversation in a detached tmux window and wait until prompt is ready."""
    if not _ensure_base_tmux_session(session):
        return None
    cwd = conv.workspace if conv.workspace and os.path.isdir(conv.workspace) else os.getcwd()
    prefix = "cdx:" if conv.engine == "codex" else ""
    win_name = truncate_display(prefix + (sanitize_one_line(conv.title) or conv.engine), 24, ellipsis="…")
    cmd_str = " ".join(shlex.quote(a) for a in engine_resume_cmd(conv))
    try:
        win_id = subprocess.check_output(
            [
                "tmux", "new-window", "-d", "-t", f"{session}:",
                "-c", cwd, "-n", win_name, "-P", "-F", "#{window_id}", cmd_str,
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=4.0,
        ).strip()
        if not win_id:
            return None
        subprocess.run(
            ["tmux", "set-window-option", "-t", win_id, "@agy_conv_id", conv.uid],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        deadline = time.time() + 10.0
        while time.time() < deadline:
            ready, _ = _check_pane_ready_for_input(win_id)
            if ready:
                break
            time.sleep(0.4)
        return win_id
    except (subprocess.SubprocessError, FileNotFoundError):
        return None


def cmd_send(argv: List[str]) -> None:
    p = argparse.ArgumentParser(prog="agy-hub send", description="Send a structured message to another live agy/codex/claude conversation.")
    p.add_argument("target", help="Target conversation_id, >=6-char prefix, or title")
    p.add_argument("message", nargs="?", default=None, help="Message body (or use --stdin)")
    p.add_argument("--stdin", action="store_true", dest="use_stdin", help="Read multi-line message from stdin")
    p.add_argument("--from", dest="sender_override", default=None, help="Override sender label")
    p.add_argument("--dry-run", action="store_true", help="Resolve target and run all guardrails without delivering")
    p.add_argument("--wake", action="store_true", help="Automatically resume/wake target if it is currently offline")
    p.add_argument("--allow-self", action="store_true", help="Allow sending to the calling conversation itself")
    p.add_argument("--raw", action="store_true", help="Send raw message without 【来自 ...】 header/footer")
    p.add_argument("--session", default=TMUX_SESSION_DEFAULT, help=f"tmux base session (default: {TMUX_SESSION_DEFAULT})")
    args = p.parse_args(argv)

    if args.use_stdin:
        body = sys.stdin.read()
    elif args.message is not None:
        body = args.message
    else:
        sys.stderr.write("error: message required (pass positional message or --stdin)\n")
        sys.exit(2)

    body = body.strip()
    if not body:
        sys.stderr.write("error: empty message\n")
        sys.exit(2)

    remote_node = _remote_node_of(args.target)
    if not remote_node and args.target.startswith(_my_node_id() + ":"):
        args.target = args.target.split(":", 1)[1]  # 'abox:xxxx' on the Hub (or 'mac:xxxx' on the Mac) is local
    sessions = list_communicable_sessions(args.session)
    target, err, candidates = (None, None, []) if remote_node else _resolve_send_target(args.target, sessions)

    # Resolve sender info from AGY / Codex / Claude env vars, ancestor PID, TMUX_PANE, or --from
    sender_id = _detect_caller_conv_id()
    sender_short = sender_id[:8] if sender_id else ""
    sender_title = args.sender_override or ""
    if not sender_title and sender_id:
        for s in sessions:
            if s["conversation_id"] == sender_id or s["conversation_id"].startswith(sender_id):
                sender_title = s["title"]
                break
        if not sender_title:
            ann = read_annotation(sender_id)
            sender_title = str(ann.get("title") or "").strip()
    if not sender_title:
        sender_title = sender_short or "external"

    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

    if remote_node:
        # Cross-machine: the Hub routes it to the owning node, which delivers with `agy-hub send --raw` there.
        me = _my_node_id()
        if args.raw:
            final_remote = body
        else:
            sender_tag = f"{sender_title} ({me}:{sender_short})" if sender_short else f"{sender_title} @{me}"
            reply_hint = f'\n（如需回复，请运行: agy-hub send {me}:{sender_short} "<回复内容>"）' if sender_short else ""
            final_remote = f"【来自 {sender_tag}】\n{body}{reply_hint}"
        if args.dry_run:
            print(json.dumps({"ok": True, "dry_run": True, "to": args.target, "via": "hub", "preview": final_remote[:200]}, ensure_ascii=False))
            return
        status, res = _hub_call("POST", "api/node/xsend", {"to": args.target, "text": final_remote, "wake": args.wake, "from": sender_title})
        _append_audit_log({
            "timestamp": now_iso, "from_id": sender_id, "from_title": sender_title, "from_node": me,
            "to_query": args.target, "to_node": remote_node, "ok": bool(res.get("ok")),
            "error": "" if res.get("ok") else str(res.get("error") or status), "preview": sanitize_one_line(body)[:120],
        })
        out = json.dumps({**res, "to": args.target, "via": "hub"}, ensure_ascii=False)
        if res.get("ok"):
            print(out)
            return
        sys.stderr.write(out + "\n")
        sys.exit(1)

    def fail(code: str, detail: str, extra: Optional[Dict[str, Any]] = None) -> None:
        audit = {
            "timestamp": now_iso,
            "from_id": sender_id,
            "from_title": sender_title,
            "to_query": args.target,
            "to_id": target["conversation_id"] if target else "",
            "to_title": target["title"] if target else "",
            "tmux_target": target.get("tmux_target", "") if target else "",
            "dry_run": args.dry_run,
            "ok": False,
            "error": f"{code}: {detail}",
            "preview": sanitize_one_line(body)[:120],
        }
        _append_audit_log(audit)
        payload: Dict[str, Any] = {"ok": False, "error": code, "detail": detail}
        if extra:
            payload.update(extra)
        sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.exit(1)

    if err == "ambiguous_target":
        cands = [{"short_id": c["short_id"], "title": c["title"], "mode": c["mode"]} for c in candidates]
        fail("ambiguous_target", f"Matched {len(cands)} sessions for {args.target!r}; use a more specific ID or title.", {"candidates": cands})
    if err or target is None:
        # Check offline historical sessions so callers know the difference between "not found" vs "offline (needs --wake)"
        offline_list = _list_offline_sessions(args.session)
        off_target, off_err, off_cands = _resolve_send_target(args.target, offline_list)
        if off_err == "ambiguous_target":
            cands = [{"short_id": c["short_id"], "engine": c["engine"], "title": c["title"], "status": "OFFLINE"} for c in off_cands]
            fail("target_offline_ambiguous", f"Matched {len(cands)} offline sessions for {args.target!r}; use a more specific ID with --wake.", {"candidates": cands})
        if off_target is not None:
            if not args.wake:
                fail(
                    "target_offline",
                    f"Target {off_target['title']!r} ({off_target['short_id']}, {off_target['engine']}) exists but is currently offline. Re-run with --wake to resume and deliver.",
                    {"offline_target": {"conversation_id": off_target["conversation_id"], "short_id": off_target["short_id"], "engine": off_target["engine"], "title": off_target["title"]}},
                )
            # --wake requested: wake the offline target cleanly
            target = off_target
        else:
            fail(err or "target_not_found", f"No online or offline session matched {args.target!r}. Run 'agy-hub list --json' to see online targets.")

    # Guardrail 3: self-send protection
    if sender_id and target["conversation_id"] == sender_id and not args.allow_self:
        fail("self_send_blocked", "Refusing to send a message to the calling conversation itself (pass --allow-self to override).")

    # Assemble structured payload (shared for all delivery modes)
    if args.raw:
        final_text = body
    else:
        sender_tag = f"{sender_title} ({sender_short})" if sender_short else sender_title
        reply_hint = f'\n（如需回复，请运行: agy-hub send {sender_short} "<回复内容>"）' if sender_short else ""
        final_text = f"【来自 {sender_tag}】\n{body}{reply_hint}"

    # Offline Claude session wake + deliver in one step via `claude --bg --resume`
    if target["mode"] == "offline-claude":
        if args.dry_run:
            print(json.dumps({
                "ok": True,
                "dry_run": True,
                "mode": "offline-claude-wake",
                "to": {"conversation_id": target["conversation_id"], "short_id": target["short_id"], "title": target["title"]},
                "payload_preview": final_text[:200],
            }, ensure_ascii=False, indent=2))
            return
        claude_bin = shutil.which("claude")
        if not claude_bin:
            fail("claude_not_found", "claude CLI not installed")
        cwd = target.get("workspace") if target.get("workspace") and os.path.isdir(target["workspace"]) else os.getcwd()
        try:
            r = subprocess.run(
                [claude_bin, "--bg", "--dangerously-skip-permissions", "--resume", target["conversation_id"], final_text],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=15.0,
            )
            if r.returncode != 0:
                fail("claude_wake_failed", (r.stderr or r.stdout or "").strip()[:240])
        except Exception as e:
            fail("claude_wake_error", str(e))
        old_cid = target["conversation_id"]
        eff_cid, eff_short = sync_claude_resume_fork(old_cid, r.stdout or "", fallback_title=target.get("title") or "")
        _append_audit_log({
            "timestamp": now_iso, "from_id": sender_id, "from_title": sender_title,
            "to_id": eff_cid, "to_title": target["title"],
            "tmux_target": f"claude-wake:{eff_short}", "dry_run": False, "ok": True, "error": "",
            "preview": sanitize_one_line(body)[:120],
        })
        out_payload: Dict[str, Any] = {
            "ok": True, "mode": "claude-bg", "woken": True,
            "from": {"id": sender_id, "title": sender_title},
            "to": {"conversation_id": eff_cid, "short_id": eff_short, "title": target["title"]},
        }
        if eff_cid != old_cid:
            out_payload["forked_from"] = old_cid
        print(json.dumps(out_payload, ensure_ascii=False, indent=2))
        return

    # Offline AGY/Codex session wake -> launch detached tmux window, then fall through to standard tmux delivery
    if target["mode"] == "offline-tmux":
        if args.dry_run:
            print(json.dumps({
                "ok": True, "dry_run": True, "mode": "offline-tmux-wake",
                "to": {"conversation_id": target["conversation_id"], "short_id": target["short_id"], "engine": target["engine"], "title": target["title"]},
                "payload_preview": final_text[:200],
            }, ensure_ascii=False, indent=2))
            return
        win_id = _wake_offline_tmux_conv(target["_conv"], args.session)
        if not win_id:
            fail("tmux_wake_failed", f"Failed to wake offline {target['engine']} session {target['short_id']}")
        target["mode"] = "tmux"
        target["tmux_target"] = win_id
        target["tmux_window_id"] = win_id
        target["woken"] = True

    # Claude Code (`claude agents`) background session delivery via short-lived `claude attach` PTY
    if target["mode"] == "claude-bg":
        bg_id = str(target.get("claude_bg_id") or target["short_id"])
        if args.dry_run:
            if not shutil.which("claude"):
                fail("claude_not_found", "claude CLI not installed")
            _append_audit_log({
                "timestamp": now_iso,
                "from_id": sender_id,
                "from_title": sender_title,
                "to_id": target["conversation_id"],
                "to_title": target["title"],
                "tmux_target": f"claude-bg:{bg_id}",
                "dry_run": True,
                "ok": True,
                "error": "",
                "preview": sanitize_one_line(body)[:120],
            })
            print(json.dumps({
                "ok": True,
                "dry_run": True,
                "mode": "claude-bg",
                "from": {"id": sender_id, "title": sender_title},
                "to": {"conversation_id": target["conversation_id"], "short_id": target["short_id"], "title": target["title"], "claude_bg_id": bg_id},
                "payload_preview": final_text[:200],
            }, ensure_ascii=False, indent=2))
            return
        ok, err_detail = _deliver_claude_bg_message(bg_id, final_text)
        if not ok:
            fail("claude_deliver_failed", err_detail or "Failed to deliver via claude attach")
        _append_audit_log({
            "timestamp": now_iso,
            "from_id": sender_id,
            "from_title": sender_title,
            "to_id": target["conversation_id"],
            "to_title": target["title"],
            "tmux_target": f"claude-bg:{bg_id}",
            "dry_run": False,
            "ok": True,
            "error": "",
            "preview": sanitize_one_line(body)[:120],
        })
        print(json.dumps({
            "ok": True,
            "mode": "claude-bg",
            "from": {"id": sender_id, "title": sender_title},
            "to": {"conversation_id": target["conversation_id"], "short_id": target["short_id"], "title": target["title"], "claude_bg_id": bg_id},
        }, ensure_ascii=False, indent=2))
        return

    # Headless resident session delivery via local Unix socket (<stateDir>/inject.sock)
    if target["mode"] == "headless":
        sock_path = str(target.get("inject_socket") or "").strip()
        if not sock_path and target.get("instance_dir"):
            cand = pathlib.Path(str(target["instance_dir"])) / "inject.sock"
            if cand.exists():
                sock_path = str(cand)
        if not sock_path:
            fail("target_is_headless", f"Target {target['title']!r} ({target['short_id']}) is a headless resident session without inject.sock.")
        if args.dry_run:
            try:
                status_code, resp_json = _call_unix_socket_json(sock_path, "GET", "/health")
                if status_code != 200 or not resp_json.get("ok"):
                    fail("inject_socket_unhealthy", f"HTTP {status_code}: {resp_json}")
            except OSError as e:
                fail("inject_socket_unreachable", str(e))
            _append_audit_log({
                "timestamp": now_iso,
                "from_id": sender_id,
                "from_title": sender_title,
                "to_id": target["conversation_id"],
                "to_title": target["title"],
                "tmux_target": f"unix:{sock_path}",
                "dry_run": True,
                "ok": True,
                "error": "",
                "preview": sanitize_one_line(body)[:120],
            })
            print(json.dumps({
                "ok": True,
                "dry_run": True,
                "mode": "headless",
                "from": {"id": sender_id, "title": sender_title},
                "to": {"conversation_id": target["conversation_id"], "short_id": target["short_id"], "title": target["title"], "inject_socket": sock_path},
                "checks": {"socket": "healthy"},
                "payload_preview": final_text[:200],
            }, ensure_ascii=False, indent=2))
            return
        try:
            status_code, resp_json = _call_unix_socket_json(
                sock_path,
                "POST",
                "/inject",
                {
                    "text": final_text,
                    "conversationId": target["conversation_id"],
                    "from": f"{sender_title} ({sender_short})" if sender_short else sender_title,
                },
            )
        except OSError as e:
            fail("inject_socket_failed", str(e))
        if status_code not in (200, 202) or not resp_json.get("ok"):
            fail("inject_rejected", f"HTTP {status_code}: {resp_json}")
        _append_audit_log({
            "timestamp": now_iso,
            "from_id": sender_id,
            "from_title": sender_title,
            "to_id": target["conversation_id"],
            "to_title": target["title"],
            "tmux_target": f"unix:{sock_path}",
            "dry_run": False,
            "ok": True,
            "error": "",
            "preview": sanitize_one_line(body)[:120],
        })
        print(json.dumps({
            "ok": True,
            "mode": "headless",
            "queued": True,
            "to": {"conversation_id": target["conversation_id"], "short_id": target["short_id"], "title": target["title"], "inject_socket": sock_path},
            "bytes": len(final_text.encode("utf-8")),
        }, ensure_ascii=False))
        return

    if target["mode"] != "tmux" or not target.get("tmux_target"):
        fail("target_is_headless", f"Target {target['title']!r} ({target['short_id']}) is not a tmux target (mode={target['mode']}).")

    tmux_target = str(target["tmux_target"])

    # Guardrail 1: whitelist + process check
    ok_proc, proc_detail = _check_pane_is_agy(tmux_target)
    if not ok_proc:
        fail("target_not_agy", proc_detail)

    # Guardrail 2: screen input-state check
    ok_screen, screen_detail = _check_pane_ready_for_input(tmux_target)
    if not ok_screen:
        fail("target_blocked_on_prompt", screen_detail)

    if args.dry_run:
        res = {
            "ok": True,
            "dry_run": True,
            "from": {"id": sender_id, "title": sender_title},
            "to": {"conversation_id": target["conversation_id"], "short_id": target["short_id"], "title": target["title"], "tmux_target": tmux_target},
            "checks": {"process": proc_detail, "screen": screen_detail},
            "payload_preview": final_text[:200],
        }
        _append_audit_log({
            "timestamp": now_iso,
            "from_id": sender_id,
            "from_title": sender_title,
            "to_id": target["conversation_id"],
            "to_title": target["title"],
            "tmux_target": tmux_target,
            "dry_run": True,
            "ok": True,
            "error": "",
            "preview": sanitize_one_line(body)[:120],
        })
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    # Guardrail 4 (concurrency): per-target flock + bracketed paste + Enter
    lock_path = pathlib.Path(f"/tmp/agy-hub-send-{target['conversation_id']}.lock")
    buf_name = f"agy_msg_{uuid.uuid4().hex[:12]}"
    try:
        with open(lock_path, "a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                # Re-verify screen state right after acquiring lock
                ok_screen2, screen_detail2 = _check_pane_ready_for_input(tmux_target)
                if not ok_screen2:
                    fail("target_blocked_on_prompt", screen_detail2)

                subprocess.run(
                    ["tmux", "load-buffer", "-b", buf_name, "-"],
                    input=final_text.encode("utf-8"),
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=3.0,
                )
                subprocess.run(
                    ["tmux", "paste-buffer", "-p", "-d", "-b", buf_name, "-t", tmux_target],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=3.0,
                )
                time.sleep(0.15)
                subprocess.run(
                    ["tmux", "send-keys", "-t", tmux_target, "Enter"],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    timeout=3.0,
                )
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    except subprocess.SubprocessError as e:
        subprocess.run(["tmux", "delete-buffer", "-b", buf_name], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        fail("tmux_delivery_failed", str(e))

    _append_audit_log({
        "timestamp": now_iso,
        "from_id": sender_id,
        "from_title": sender_title,
        "to_id": target["conversation_id"],
        "to_title": target["title"],
        "tmux_target": tmux_target,
        "dry_run": False,
        "ok": True,
        "error": "",
        "preview": sanitize_one_line(body)[:120],
    })
    print(json.dumps({
        "ok": True,
        "to": {"conversation_id": target["conversation_id"], "short_id": target["short_id"], "title": target["title"], "tmux_target": tmux_target},
        "bytes": len(final_text.encode("utf-8")),
    }, ensure_ascii=False))


def bootstrap_tmux(base_session: str, extra_args: List[str]) -> None:
    """Create/join a tmux session group so each terminal tab has an independent view while sharing live agy windows."""
    script_path = os.path.abspath(__file__)
    inner_cmd = " ".join([shlex.quote(sys.executable), shlex.quote(script_path), "--inside-tmux"] + [shlex.quote(a) for a in extra_args])

    exists = subprocess.run(
        ["tmux", "has-session", "-t", base_session],
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    ).returncode == 0

    if not exists:
        win_id = subprocess.check_output(
            [
                "tmux",
                "new-session",
                "-d",
                "-s",
                base_session,
                "-n",
                "hub",
                "-P",
                "-F",
                "#{window_id}",
                inner_cmd,
            ],
            text=True,
        ).strip()
        configure_tmux_session(base_session, win_id)
        # Leave initial hub window unowned so the first grouped client claims it cleanly
        subprocess.run(
            ["tmux", "set-window-option", "-t", win_id, "@agy_hub_owner", ""],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )

    # Create a dedicated grouped session for this terminal tab (shares all windows, independent active view)
    client_session = f"{base_session}-{os.getpid()}"
    subprocess.run(
        ["tmux", "new-session", "-d", "-t", base_session, "-s", client_session],
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        ["tmux", "set-option", "-t", client_session, "@agy_hub_group", "1"],
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        ["tmux", "set-option", "-t", client_session, "status", "off"],
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        ["tmux", "set-option", "-t", client_session, "mouse", "on"],
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    )
    focus_or_create_hub(client_session, extra_args)

    # Attach to the grouped client session; destroy it cleanly on detach (base_session keeps all windows alive)
    try:
        subprocess.run(["tmux", "attach-session", "-t", client_session])
    finally:
        subprocess.run(
            ["tmux", "kill-session", "-t", client_session],
            stderr=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )


def _find_repo_root() -> Optional[pathlib.Path]:
    """Walk up from the resolved hub.py path to find its enclosing git repository."""
    cur = pathlib.Path(__file__).resolve().parent
    for parent in [cur] + list(cur.parents):
        if (parent / ".git").exists():
            return parent
    return None


def cmd_update(session: str = TMUX_SESSION_DEFAULT) -> None:
    """Pull latest code from git, re-run setup.sh, and hot-reload live hub windows."""
    repo = _find_repo_root()
    if repo is None:
        if shutil.which("uv"):
            print("Installed as a package (not a git clone). Running `uv tool upgrade agy-hub`...")
            res = subprocess.run(["uv", "tool", "upgrade", "agy-hub"])
            sys.exit(res.returncode)
        sys.stderr.write("error: could not locate git repo root for agy-hub; reinstall via git clone + ./setup.sh\n")
        sys.exit(1)

    print(f"[agy-hub] Repo: {repo}")
    old_rev = ""
    try:
        old_rev = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except subprocess.SubprocessError:
        pass

    # Check for uncommitted local changes
    dirty = subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain"],
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()
    if dirty:
        sys.stderr.write("[agy-hub] Local uncommitted changes detected; aborting git pull to avoid overwriting:\n")
        sys.stderr.write(dirty + "\n")
        sys.exit(1)

    print("[agy-hub] Pulling latest changes...")
    pull = subprocess.run(["git", "-C", str(repo), "pull", "--ff-only"])
    if pull.returncode != 0:
        # Fallback if tracking branch wasn't configured yet
        pull = subprocess.run(["git", "-C", str(repo), "pull", "--ff-only", "origin", "main"])
        if pull.returncode != 0:
            sys.stderr.write("[agy-hub] git pull failed.\n")
            sys.exit(pull.returncode)

    new_rev = ""
    try:
        new_rev = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except subprocess.SubprocessError:
        pass

    if old_rev and new_rev and old_rev != new_rev:
        print(f"[agy-hub] Updated {old_rev} -> {new_rev}:")
        subprocess.run(["git", "-C", str(repo), "log", "--oneline", f"{old_rev}..{new_rev}"])
    elif new_rev:
        print(f"[agy-hub] Already at latest ({new_rev}).")

    setup_sh = repo / "setup.sh"
    if setup_sh.is_file():
        print("[agy-hub] Running setup.sh...")
        res = subprocess.run(["bash", str(setup_sh)], cwd=str(repo))
        if res.returncode != 0:
            sys.stderr.write(f"[agy-hub] setup.sh exited with code {res.returncode}\n")
            sys.exit(res.returncode)

    # Hot-reload any live hub TUI windows without touching running agy conversations
    if shutil.which("tmux"):
        try:
            out = subprocess.check_output(
                ["tmux", "list-windows", "-t", session, "-F", "#{window_id}\t#{@agy_hub}"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
            script_path = str(pathlib.Path(__file__).resolve())
            reloaded = 0
            for line in out.splitlines():
                parts = line.split("\t")
                if len(parts) == 2 and parts[1].strip() == "1":
                    wid = parts[0].strip()
                    cmd_str = f"{shlex.quote(sys.executable)} {shlex.quote(script_path)} --inside-tmux"
                    subprocess.run(
                        ["tmux", "respawn-window", "-k", "-t", wid, cmd_str],
                        stderr=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                    )
                    reloaded += 1
            if reloaded:
                print(f"[agy-hub] Hot-reloaded {reloaded} live hub window(s).")
        except (subprocess.SubprocessError, FileNotFoundError):
            pass

    print("[agy-hub] Update complete.")


def _ensure_base_tmux_session(base_session: str) -> bool:
    """Ensure the base tmux session exists (detached) so `agy-hub new` works even before opening TUI."""
    if not shutil.which("tmux"):
        return False
    exists = subprocess.run(
        ["tmux", "has-session", "-t", base_session],
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    ).returncode == 0
    if exists:
        return True
    script_path = os.path.abspath(__file__)
    inner_cmd = " ".join([shlex.quote(sys.executable), shlex.quote(script_path), "--inside-tmux"])
    try:
        win_id = subprocess.check_output(
            [
                "tmux",
                "new-session",
                "-d",
                "-s",
                base_session,
                "-n",
                "hub",
                "-P",
                "-F",
                "#{window_id}",
                inner_cmd,
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3.0,
        ).strip()
        if win_id:
            configure_tmux_session(base_session, win_id, set_owner=False)
            subprocess.run(
                ["tmux", "set-window-option", "-t", win_id, "@agy_hub_owner", ""],
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
            )
        return True
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def cmd_new(argv: List[str]) -> None:
    """Spawn a real independent agy/codex conversation in agy-hub's tmux session (detached, non-intrusive)."""
    p = argparse.ArgumentParser(prog="agy-hub new", description="Launch a new independent agy/codex conversation in agy-hub.")
    p.add_argument("prompt", nargs="?", default="", help="Initial prompt (or use --stdin)")
    p.add_argument("--stdin", action="store_true", dest="use_stdin", help="Read initial prompt from stdin")
    p.add_argument("--engine", default="agy", choices=["agy", "codex", "claude"], help="Agent engine (default: agy)")
    p.add_argument("--model", default=None, help="Model ID or alias (e.g. neon, neon-high, carbon, opus, llmbox-neon, sonnet)")
    p.add_argument("--effort", default=None, help="Reasoning effort (low|medium|high|xhigh|max)")
    p.add_argument("--title", default=None, help="Custom conversation title (applied once session initializes)")
    p.add_argument("--cwd", default=None, help="Working directory (default: current directory)")
    p.add_argument("--session", default=TMUX_SESSION_DEFAULT, help=f"tmux base session (default: {TMUX_SESSION_DEFAULT})")
    p.add_argument("--wait", type=float, default=10.0, help="Seconds to wait for conversation_id binding (0 to return immediately)")
    p.add_argument("--node", default="", help="Launch on another machine of the Hub network (e.g. mac, abox)")
    p.add_argument("--permission-mode", default="bypass", choices=["bypass", "manual", "acceptEdits", "auto", "dontAsk", "plan"],
                   help="claude engine only: bypass (default, skip approvals) or a normal Claude permission mode")
    grp = p.add_mutually_exclusive_group()
    grp.add_argument("--council", action="store_true",
                     help="Attach as a Council child session under the caller conversation (hidden from main sidebar)")
    grp.add_argument("--standalone", action="store_true",
                     help="Launch as a standalone top-level conversation visible in main sidebar (default)")
    args = p.parse_args(argv)

    prompt = sys.stdin.read() if args.use_stdin else (args.prompt or "")
    prompt = prompt.strip()
    if args.node and args.node != _my_node_id():
        payload = {"node": args.node, "engine": args.engine, "model": args.model, "effort": args.effort,
                   "title": args.title, "cwd": args.cwd, "prompt": prompt,  # cwd None -> that node's default
                   "permission_mode": args.permission_mode}
        status, res = _hub_call("POST", "api/sessions/new", payload)
        sess = res.get("session") if isinstance(res.get("session"), dict) else {}
        out = {"ok": bool(res.get("ok")), "node": args.node, "conversation_id": sess.get("conv_id") or "",
               "title": sess.get("title") or args.title or "", **({} if res.get("ok") else {"error": res.get("error"), "detail": res.get("detail")})}
        (print if out["ok"] else lambda t: sys.stderr.write(t + "\n"))(json.dumps(out, ensure_ascii=False))
        if not out["ok"]:
            sys.exit(1)
        return
    cwd = os.path.abspath(args.cwd) if args.cwd else os.getcwd()
    if not os.path.isdir(cwd):
        sys.stderr.write(json.dumps({"ok": False, "error": "invalid_cwd", "detail": f"Directory not found: {cwd}"}, ensure_ascii=False) + "\n")
        sys.exit(2)

    if args.engine == "claude":
        claude_bin = shutil.which("claude")
        if not claude_bin:
            sys.stderr.write(json.dumps({"ok": False, "error": "claude_not_found", "detail": "claude CLI not installed"}, ensure_ascii=False) + "\n")
            sys.exit(1)
        cmd = [claude_bin, "--bg"] + (["--dangerously-skip-permissions"] if args.permission_mode == "bypass"
                                      else ["--permission-mode", args.permission_mode])
        if args.model:
            cmd += ["--model", args.model]
        if args.effort:
            cmd += ["--effort", args.effort]
        if args.title:
            cmd += ["--name", args.title]
        if prompt:
            cmd.append(prompt)
        try:
            r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=15.0)
        except Exception as e:
            sys.stderr.write(json.dumps({"ok": False, "error": "claude_launch_error", "detail": str(e)}, ensure_ascii=False) + "\n")
            sys.exit(1)
        if r.returncode != 0:
            sys.stderr.write(json.dumps({"ok": False, "error": "claude_launch_failed", "detail": (r.stderr or r.stdout or "").strip()[:240]}, ensure_ascii=False) + "\n")
            sys.exit(1)
        bg_id = ""
        m_id = re.search(r"\b([0-9a-f]{8}(?:-[0-9a-f-]{28})?)\b", (r.stdout or "").strip())
        if m_id:
            bg_id = m_id.group(1)
        matched_cc: Optional[Dict[str, Any]] = None
        deadline = time.time() + max(0.0, min(args.wait, 8.0))
        while time.time() <= deadline and bg_id:
            for rec in _list_claude_communicable_sessions():
                if rec.get("claude_bg_id") == bg_id or str(rec.get("conversation_id") or "").startswith(bg_id):
                    matched_cc = rec
                    break
            if matched_cc is not None:
                break
            time.sleep(0.4)
        # Fallback: also inspect `claude agents --json --all` in case the background task finished quickly
        if matched_cc is None and bg_id:
            try:
                out_all = subprocess.check_output(
                    [claude_bin, "agents", "--json", "--all"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=4.0,
                )
                raw_all = json.loads(out_all)
                if isinstance(raw_all, list):
                    for it in raw_all:
                        if not isinstance(it, dict) or it.get("kind") != "background":
                            continue
                        it_bg = str(it.get("id") or "").strip()
                        it_sid = str(it.get("sessionId") or it_bg).strip()
                        if it_bg == bg_id or it_sid.startswith(bg_id):
                            matched_cc = {
                                "conversation_id": it_sid,
                                "short_id": (it_bg or it_sid)[:8],
                                "claude_bg_id": it_bg or bg_id,
                                "title": str(it.get("name") or f"Claude ({bg_id})"),
                            }
                            break
            except Exception:
                pass
        caller_id = _detect_caller_conv_id() if args.council else ""
        cc_conv_id = matched_cc["conversation_id"] if matched_cc else bg_id
        if args.council and caller_id and cc_conv_id:
            save_spawned_by(cc_conv_id, caller_id)
        res = {
            "ok": True,
            "engine": "claude",
            "model": args.model or "",
            "effort": args.effort or "",
            "title": args.title or (matched_cc["title"] if matched_cc else (sanitize_one_line(prompt)[:48] or f"Claude ({bg_id})")),
            "conversation_id": cc_conv_id,
            "short_id": (matched_cc["short_id"] if matched_cc else bg_id[:8]),
            "claude_bg_id": bg_id,
            "spawned_by": caller_id,
            "cwd": cwd,
            "bound": matched_cc is not None,
        }
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if not _ensure_base_tmux_session(args.session):
        sys.stderr.write(json.dumps({"ok": False, "error": "tmux_unavailable", "detail": "tmux is required for `agy-hub new`"}, ensure_ascii=False) + "\n")
        sys.exit(1)

    resolved_model = resolve_model_alias(args.engine, args.model)
    launched = launch_new_session_tmux(
        session=args.session,
        prompt=prompt,
        cwd=cwd,
        engine=args.engine,
        model=resolved_model,
        effort=args.effort,
        title_override=args.title,
        detached=True,
    )
    if not launched:
        sys.stderr.write(json.dumps({"ok": False, "error": "launch_failed", "detail": "Failed to create tmux window"}, ensure_ascii=False) + "\n")
        sys.exit(1)

    win_id, win_idx = launched
    matched: Optional[Conversation] = None
    deadline = time.time() + max(0.0, args.wait)
    while time.time() <= deadline:
        convs = load_conversations(args.session)
        for c in convs:
            if c.tmux_window_id == win_id and not c.conv_id.startswith("pending-"):
                matched = c
                break
        if matched is not None:
            break
        time.sleep(0.5)

    final_title = args.title or (matched.title if matched else (sanitize_one_line(prompt)[:48] or f"new-{args.engine}"))
    if matched is not None and args.title:
        save_conv_title(matched, args.title)
        prefix = "cdx:" if matched.engine == "codex" else ""
        sync_tmux_window_name(win_id, prefix + args.title)

    caller_id = _detect_caller_conv_id() if args.council else ""
    if args.council and matched is not None and caller_id:
        save_spawned_by(matched.conv_id, caller_id)

    res = {
        "ok": True,
        "engine": args.engine,
        "model": resolved_model or "",
        "effort": args.effort or "",
        "title": final_title,
        "conversation_id": matched.conv_id if matched else "",
        "short_id": matched.conv_id[:8] if matched else "",
        "spawned_by": caller_id,
        "tmux_target": f"{args.session}:{win_idx}.0" if win_idx else win_id,
        "tmux_window_id": win_id,
        "cwd": cwd,
        "bound": matched is not None,
    }
    print(json.dumps(res, ensure_ascii=False, indent=2))


EXT_NOTIFY_PREFIX = "【外部通知"
EXT_NOTIFY_AGENT_HINT = (
    "（以上为后台脚本/外部进程以本对话名义向用户推送的通知，已同步给你知悉；"
    "请先阅读并视情况排查或给出处理建议，无需重复向用户发通知。）"
)
_EXT_NOTIFY_DIR_NAME = "ext-notify"
_EXT_NOTIFY_MAX_ITEMS = 50
_AGENT_ANCESTOR_NAMES = ("agy", "antigravity", "codex", "claude")


def format_external_notify_message(title: str, body: str) -> str:
    """Format an external/background notification echoed into a target conversation."""
    t = (title or "").strip()
    b = (body or "").strip()
    if t and b:
        header = f"【外部通知 · {t}】"
        content = b
    else:
        header = "【外部通知】"
        content = b or t
    return f"{header}\n{content}\n\n{EXT_NOTIFY_AGENT_HINT}"


def _proc_comm_and_cmdline(pid: int) -> Tuple[str, str]:
    """Return (comm, cmdline) for a PID (Linux /proc with macOS ps fallback)."""
    comm = ""
    cmdline = ""
    try:
        comm = pathlib.Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    try:
        raw = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes()
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    except OSError:
        pass
    if not comm and not cmdline:
        try:
            out = subprocess.check_output(
                ["ps", "-o", "comm=", "-o", "args=", "-p", str(pid)],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            ).strip()
            if out:
                parts = out.split(None, 1)
                comm = parts[0]
                cmdline = parts[1] if len(parts) > 1 else parts[0]
        except Exception:
            pass
    return comm, cmdline


def _has_agent_ancestor(start_pid: Optional[int] = None, max_depth: int = 12) -> bool:
    """Return True if an ancestor process is a live AGY / Codex / Claude agent CLI.

    Detached daemons (e.g. `setsid -f`, cron, nohup orphans) are reparented to PID 1
    and will return False even if they inherited ANTIGRAVITY_CONVERSATION_ID.
    """
    pid = start_pid if start_pid is not None else os.getpid()
    seen: set = set()
    for _ in range(max_depth):
        ppid = _parent_pid(pid)
        if ppid <= 1 or ppid in seen:
            return False
        seen.add(ppid)
        comm, cmdline = _proc_comm_and_cmdline(ppid)
        low_comm = os.path.basename(comm).lower()
        low_cmd = cmdline.lower()
        # Exclude agy-hub itself from matching "agy"
        if "agy-hub" not in low_comm and "agy_hub" not in low_cmd:
            for name in _AGENT_ANCESTOR_NAMES:
                if low_comm == name or low_comm.startswith(f"{name}."):
                    return True
                if re.search(rf"(^|[\s/]){re.escape(name)}(\s|$)", low_cmd):
                    return True
        pid = ppid
    return False


def _latest_agy_step_index(conv_id: str) -> Optional[int]:
    """Read the last step_index from an AGY transcript.jsonl (O(1) tail read)."""
    if not conv_id:
        return None
    p = BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not p.is_file():
        return None
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > 16384:
                f.seek(size - 16384)
            tail = f.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                if isinstance(d, dict) and isinstance(d.get("step_index"), int):
                    return int(d["step_index"])
            except Exception:
                continue
    except OSError:
        return None
    return None


def _is_external_notify_caller(
    target_conv_id: str,
    target_conv: Optional[Conversation] = None,
) -> Tuple[bool, str]:
    """Determine whether `agy-hub notify` was triggered outside the target conversation's active turn.

    Returns (is_external, reason). External notifications should be echoed into the target
    conversation so it is aware of what was pushed to the user on its behalf.
    """
    if not target_conv_id:
        return False, "no_target_conv"
    caller_id = _detect_caller_conv_id()
    if not caller_id or caller_id != target_conv_id:
        return True, "caller_mismatch"
    if not _has_agent_ancestor():
        return True, "detached_process"
    if target_conv is not None:
        st = str(target_conv.status or "")
        if st not in ("CASCADE_RUN_STATUS_RUNNING", "working", "STARTING"):
            return True, "target_not_running"
    src_meta_raw = os.environ.get("ANTIGRAVITY_SOURCE_METADATA", "").strip()
    if src_meta_raw:
        try:
            src_meta = json.loads(src_meta_raw)
            src_step = ((src_meta.get("tool") or {}).get("stepIndex"))
            if isinstance(src_step, int):
                latest_step = _latest_agy_step_index(target_conv_id)
                if latest_step is not None and latest_step > src_step + 2:
                    return True, "stale_step"
        except Exception:
            pass
    return False, "self_active_turn"


def _ext_notify_log_path(conv_id: str) -> pathlib.Path:
    safe_id = re.sub(r"[^A-Za-z0-9._\-]+", "_", conv_id or "unknown")[:120]
    return HUB_DATA_DIR / _EXT_NOTIFY_DIR_NAME / f"{safe_id}.jsonl"


def record_offline_external_notify(
    conv_id: str,
    title: str,
    body: str,
    tag: str = "",
    error: str = "",
) -> None:
    """Persist an external notification that could not be delivered live (conversation offline)."""
    if not conv_id:
        return
    p = _ext_notify_log_path(conv_id)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        rec = {
            "ts": datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "epoch": now,
            "title": (title or "").strip(),
            "body": (body or "").strip(),
            "tag": (tag or "").strip(),
            "offline": True,
            "error": (error or "").strip(),
        }
        lines: List[str] = []
        if p.is_file():
            try:
                lines = [ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            except OSError:
                lines = []
        lines.append(json.dumps(rec, ensure_ascii=False))
        if len(lines) > _EXT_NOTIFY_MAX_ITEMS:
            lines = lines[-_EXT_NOTIFY_MAX_ITEMS:]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def load_offline_external_notifies(conv_id: str) -> List[Dict[str, Any]]:
    """Load persisted offline external notifications for a conversation."""
    if not conv_id:
        return []
    p = _ext_notify_log_path(conv_id)
    if not p.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                d = json.loads(ln)
                if isinstance(d, dict):
                    out.append(d)
            except Exception:
                continue
    except OSError:
        return []
    return out


def _echo_external_notify_to_conv(
    conv_id: str,
    matched_conv: Optional[Conversation],
    title: str,
    body: str,
    session_name: str,
    tag: str = "",
) -> Dict[str, Any]:
    """Deliver an external notification into the target conversation so it reads & acts on it."""
    echo_text = format_external_notify_message(title, body)
    is_busy = bool(
        matched_conv is not None
        and str(matched_conv.status or "") in ("CASCADE_RUN_STATUS_RUNNING", "working", "STARTING")
    )
    action = "queue" if is_busy else "send"
    encoded_id = quote(conv_id, safe="")
    status, resp = _hub_call(
        "POST",
        f"api/sessions/{encoded_id}/{action}",
        {"message": echo_text},
        timeout=15.0,
    )
    if status == 200 and resp.get("ok"):
        return {"echo_sent": True, "echo_queued": action == "queue", "echo_via": f"hub_{action}"}
    # If direct send failed because busy or transient, try queueing on local hub
    if status != 503 and action == "send":
        st_q, resp_q = _hub_call(
            "POST",
            f"api/sessions/{encoded_id}/queue",
            {"message": echo_text},
            timeout=10.0,
        )
        if st_q == 200 and resp_q.get("ok"):
            return {"echo_sent": True, "echo_queued": True, "echo_via": "hub_queue_fallback"}

    # Fallback: local hub web server unreachable -> direct tmux send if conversation is live
    if status == 503 and matched_conv is not None and matched_conv.tmux_window_id:
        try:
            ok, err = send_to_conversation(
                matched_conv,
                echo_text,
                from_title="",
                from_id="",
                dry_run=False,
                session=session_name,
            )
            if ok:
                return {"echo_sent": True, "echo_queued": False, "echo_via": "direct_tmux"}
            err_msg = err or "direct_tmux_failed"
        except Exception as e:
            err_msg = str(e)
    else:
        err_msg = str(resp.get("detail") or resp.get("error") or f"http_{status}")

    record_offline_external_notify(conv_id, title, body, tag=tag, error=err_msg)
    return {"echo_sent": False, "echo_offline_recorded": True, "echo_error": err_msg}


def cmd_notify(argv: List[str]) -> None:
    """Send a PWA Web Push notification to all subscribed user devices (with optional Lark fallback)."""
    p = argparse.ArgumentParser(
        prog="agy-hub notify",
        description="Send a system push notification via AGY Hub WebApp (PWA Web Push).",
    )
    p.add_argument("message", nargs="+", help="Title and body: <title> <body>, or single <body>")
    p.add_argument("--conv", default="", help="Target conversation id/short_id to open on click (default: current caller conv)")
    p.add_argument("--url", default="", help="Override click target URL")
    p.add_argument("--tag", default="", help="Notification tag for grouping/replacing")
    p.add_argument("--lark-fallback", action="store_true", help="Fallback to lark-cli bot DM if Web Push has no subscriptions or fails")
    p.add_argument("--no-echo", action="store_true", help="Do not echo external notifications back into the target conversation")
    p.add_argument("--session", default=TMUX_SESSION_DEFAULT, help=f"tmux base session (default: {TMUX_SESSION_DEFAULT})")
    args = p.parse_args(argv)

    conv_id = (args.conv or "").strip() or (_detect_caller_conv_id() or "")
    conv_title = ""
    matched_conv: Optional[Conversation] = None
    if conv_id:
        try:
            convs = load_conversations(args.session)
            for c in convs:
                if c.conv_id == conv_id or c.conv_id.startswith(conv_id):
                    conv_id = c.conv_id
                    conv_title = c.title or ""
                    matched_conv = c
                    break
        except Exception:
            pass

    if len(args.message) == 1:
        title = conv_title or "AGY Hub"
        body = args.message[0]
    else:
        title = args.message[0]
        body = " ".join(args.message[1:])

    _this_dir = pathlib.Path(__file__).resolve().parent
    if str(_this_dir.parent) not in sys.path:
        sys.path.insert(0, str(_this_dir.parent))
    from agy_hub import webpush as _webpush

    store = _webpush.WebPushStore(HUB_DATA_DIR / "webpush.json")
    cfg = store.get_config()
    target_url = args.url.strip() or (f"./#{conv_id}/chat" if conv_id else "./")
    notif_tag = args.tag.strip() or (f"agy-notify-{conv_id[:8]}" if conv_id else "agy-notify")
    use_lark_fb = bool(args.lark_fallback or cfg.get("lark_fallback"))

    # Prefer local Hub /api/push/send so desktop browser polling (push_events) also receives CLI notifications.
    hub_st, hub_res = _hub_call(
        "POST",
        "api/push/send",
        {
            "title": title,
            "body": body,
            "url": target_url,
            "tag": notif_tag,
            "conv_id": conv_id,
            "lark_fallback": use_lark_fb,
        },
        timeout=12.0,
    )
    if hub_st != 503 and isinstance(hub_res, dict) and ("sent" in hub_res or "ok" in hub_res):
        res = dict(hub_res)
    else:
        res = store.broadcast(
            title=title,
            body=body,
            url=target_url,
            tag=notif_tag,
            conv_id=conv_id,
        )
        if not res.get("ok") and use_lark_fb:
            try:
                st = subprocess.check_output(["lark-cli", "auth", "status"], stderr=subprocess.DEVNULL, text=True, timeout=6)
                oid = (json.loads(st).get("identities") or {}).get("user", {}).get("openId", "")
                if oid:
                    text = f"🔔 {title}\n{body}" if body else f"🔔 {title}"
                    cp = subprocess.run(
                        ["lark-cli", "im", "+messages-send", "--as", "bot", "--user-id", oid, "--text", text],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
                    res["lark_fallback_sent"] = cp.returncode == 0
                    if cp.returncode == 0:
                        res["ok"] = True
            except Exception as e:
                res["lark_fallback_error"] = str(e)

    # Echo external/background notifications into the target conversation so it reads & shows them distinctly.
    if conv_id and not args.no_echo:
        is_ext, ext_reason = _is_external_notify_caller(conv_id, matched_conv)
        res["external_caller"] = is_ext
        res["external_reason"] = ext_reason
        if is_ext:
            echo_info = _echo_external_notify_to_conv(
                conv_id,
                matched_conv,
                title,
                body,
                args.session,
                tag=notif_tag,
            )
            res.update(echo_info)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res.get("ok"):
        sys.exit(1)


DEV_TOOL_ORDER = ("abox-cli", "bytedcli", "briccli")


def _build_tool_env() -> Dict[str, str]:
    env = dict(os.environ)
    home = pathlib.Path.home()
    extra = [
        str(home / ".npm-global" / "bin"),
        str(home / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    cur_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    merged: List[str] = []
    for p in extra + cur_parts:
        if p not in merged:
            merged.append(p)
    env["PATH"] = os.pathsep.join(merged)
    return env


def _ensure_npm_user_prefix(env: Dict[str, str]) -> Optional[str]:
    """Ensure npm global prefix is under $HOME so `npm install -g` needs no root and persists across restarts."""
    npm_bin = shutil.which("npm", path=env.get("PATH", ""))
    if not npm_bin:
        return None
    home_str = str(pathlib.Path.home())
    target_prefix = str(pathlib.Path.home() / ".npm-global")
    try:
        r = subprocess.run([npm_bin, "config", "get", "prefix"], env=env, capture_output=True, text=True, timeout=10)
        cur_prefix = (r.stdout or "").strip()
    except Exception:
        cur_prefix = ""
    if not cur_prefix or not cur_prefix.startswith(home_str):
        try:
            pathlib.Path(target_prefix).mkdir(parents=True, exist_ok=True)
            subprocess.run([npm_bin, "config", "set", "prefix", target_prefix], env=env, capture_output=True, text=True, timeout=10)
            # Persist PATH in shell rc files idempotently
            line = 'export PATH="$HOME/.npm-global/bin:$HOME/.local/bin:$PATH"'
            for rc_name in (".bashrc", ".zshrc"):
                rc = pathlib.Path.home() / rc_name
                if rc.exists():
                    try:
                        txt = rc.read_text(encoding="utf-8", errors="ignore")
                        if ".npm-global/bin" not in txt:
                            with rc.open("a", encoding="utf-8") as f:
                                f.write(f"\n# agy-hub cli tools\n{line}\n")
                    except OSError:
                        pass
        except Exception:
            pass
    return npm_bin


def _probe_tool_version(name: str, env: Dict[str, str]) -> Tuple[bool, str, str]:
    bin_path = shutil.which(name, path=env.get("PATH", "")) or ""
    if not bin_path:
        return False, "", ""
    ver = ""
    try:
        r = subprocess.run([bin_path, "--version"], env=env, capture_output=True, text=True, timeout=8)
        out = (r.stdout or r.stderr or "").strip()
        if out:
            ver = out.splitlines()[0].strip()[:80]
    except Exception:
        pass
    return True, bin_path, ver


def check_dev_tools(names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Inspect installation status and versions of abox-cli / bytedcli / briccli."""
    env = _build_tool_env()
    targets = [n for n in (names or list(DEV_TOOL_ORDER)) if n in DEV_TOOL_ORDER]
    out: List[Dict[str, Any]] = []
    for name in targets:
        installed, bin_path, ver = _probe_tool_version(name, env)
        out.append({"name": name, "installed": installed, "path": bin_path, "version": ver})
    return out


def install_dev_tools(
    names: Optional[List[str]] = None,
    progress_cb: Optional[Any] = None,
) -> Dict[str, Any]:
    """Install or upgrade latest abox-cli, bytedcli, and briccli."""
    env = _build_tool_env()
    targets = [n for n in (names or list(DEV_TOOL_ORDER)) if n in DEV_TOOL_ORDER]
    npm_bin = _ensure_npm_user_prefix(env) if any(n in ("bytedcli", "briccli") for n in targets) else None
    results: List[Dict[str, Any]] = []
    for name in targets:
        if progress_cb:
            try:
                progress_cb(name, "installing")
            except Exception:
                pass
        ok = False
        err = ""
        try:
            if name == "abox-cli":
                r = subprocess.run(
                    ["bash", "-lc", "curl -LsSf https://abox.tiktokr.org/bc/install.sh | sh"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                ok = r.returncode == 0
                if not ok:
                    err = (r.stderr or r.stdout or f"exit {r.returncode}").strip()[-240:]
            elif name in ("bytedcli", "briccli"):
                if not npm_bin:
                    err = "未找到 npm，请先安装 Node.js / npm"
                else:
                    pkg = "@bytedance-dev/bytedcli@latest" if name == "bytedcli" else "@security_bric/briccli@latest"
                    r = subprocess.run(
                        [npm_bin, "install", "-g", pkg, "--registry", "https://bnpm.byted.org"],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    ok = r.returncode == 0
                    if not ok:
                        err = (r.stderr or r.stdout or f"exit {r.returncode}").strip()[-240:]
        except subprocess.TimeoutExpired:
            err = "安装超时"
        except Exception as e:
            err = str(e)[:240]
        installed, bin_path, ver = _probe_tool_version(name, env)
        item = {
            "name": name,
            "ok": bool(ok and installed),
            "installed": installed,
            "path": bin_path,
            "version": ver,
            "error": "" if (ok and installed) else (err or "未检测到可执行文件"),
        }
        results.append(item)
        if progress_cb:
            try:
                progress_cb(name, "done" if item["ok"] else "failed")
            except Exception:
                pass
    all_ok = all(r["ok"] for r in results) if results else False
    return {"ok": all_ok, "tools": results}


def cmd_tools(argv: List[str]) -> None:
    p = argparse.ArgumentParser(prog="agy-hub tools", description="Install or inspect abox-cli, bytedcli, briccli.")
    p.add_argument("action", nargs="?", default="status", choices=["status", "install"], help="Action (default: status)")
    p.add_argument("--only", default="", help="Comma-separated subset: abox-cli,bytedcli,briccli")
    p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    args = p.parse_args(argv)
    only = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else None
    if args.action == "status":
        items = check_dev_tools(only)
        if args.as_json:
            print(json.dumps({"ok": True, "tools": items}, ensure_ascii=False, indent=2))
            return
        for it in items:
            st = f"已安装 ({it['version'] or it['path']})" if it["installed"] else "未安装"
            print(f"  {it['name']:<10} {st}")
        return
    if not args.as_json:
        print("==> 安装/更新最新 CLI (abox-cli / bytedcli / briccli)...", flush=True)
    res = install_dev_tools(only)
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        for it in res["tools"]:
            if it["ok"]:
                print(f"  [OK]   {it['name']:<10} {it['version'] or it['path']}", flush=True)
            else:
                print(f"  [FAIL] {it['name']:<10} {it['error']}", flush=True)
        print("  首次使用请按需登录: abox-cli login | bytedcli --site i18n-tt auth login | briccli login", flush=True)
    if not res["ok"]:
        sys.exit(1)


def _resolve_hub_session(target: str) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], str]:
    """Resolve `<node>:<id|title>` or `<id|title>` via Hub `api/node/sessions`. Returns (match, candidates, err)."""
    raw = target.strip()
    if not raw:
        return None, [], "empty_target"
    node_filter = ""
    needle = raw
    if ":" in raw:
        left, right = raw.split(":", 1)
        if left and right and re.fullmatch(r"[A-Za-z0-9._-]+", left):
            node_filter = left.strip().lower()
            needle = right.strip()

    status, res = _hub_call("GET", "api/node/sessions", timeout=20)
    if status != 200 or not isinstance(res, dict):
        return None, [], f"hub_error: HTTP {status}"
    sessions = res.get("sessions") if isinstance(res.get("sessions"), list) else []

    me = _my_node_id()
    pool: List[Dict[str, Any]] = []
    for s in sessions:
        if not isinstance(s, dict):
            continue
        cid = str(s.get("conv_id") or "")
        s_node, s_raw = cid.split(":", 1) if ":" in cid else (me, cid)
        if node_filter and s_node.lower() != node_filter:
            continue
        pool.append({"_node": s_node, "_raw": s_raw, **s})

    def _match_in(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        nl = needle.lower()
        exact_id = [x for x in items if x["_raw"].lower() == nl or str(x.get("conv_id") or "").lower() == raw.lower()]
        if exact_id:
            return exact_id
        if len(nl) >= 6:
            pref = [x for x in items if x["_raw"].lower().startswith(nl)]
            if pref:
                return pref
        exact_title = [x for x in items if str(x.get("title") or "").strip().lower() == nl]
        if exact_title:
            return exact_title
        sub_title = [x for x in items if nl in str(x.get("title") or "").lower()]
        return sub_title

    if not node_filter:
        local_pool = [x for x in pool if x["_node"] == me]
        hits = _match_in(local_pool) or _match_in(pool)
    else:
        hits = _match_in(pool)

    if len(hits) == 1:
        return hits[0], hits, ""
    if len(hits) > 1:
        return None, hits, "ambiguous_target"
    # Fallback: if user passed a full UUID (with or without node prefix), let Hub try directly (e.g. offline session)
    if len(needle) >= 20 and " " not in needle:
        ns_id = f"{node_filter}:{needle}" if node_filter else needle
        return {"conv_id": ns_id, "_node": node_filter or me, "_raw": needle, "title": ""}, [], ""
    return None, [], "target_not_found"


def cmd_read(argv: List[str]) -> None:
    p = argparse.ArgumentParser(
        prog="agy-hub read",
        description="Read recent messages / transcript of a local or remote-node conversation.",
    )
    p.add_argument("target", help="Target conversation: <node>:<id|title> or local <id|title>")
    p.add_argument("-n", "--limit", type=int, default=10, help="Number of latest messages to fetch (default: 10)")
    p.add_argument("--tools", action="store_true", help="Show tool call summaries on assistant turns")
    p.add_argument("--thinking", action="store_true", help="Show thinking snippets on assistant turns")
    p.add_argument("--max-chars", type=int, default=2000, help="Truncate single message body at N chars (0 = no limit)")
    p.add_argument("--json", action="store_true", dest="as_json", help="Output raw JSON from Hub API")
    args = p.parse_args(argv)

    match, candidates, err = _resolve_hub_session(args.target)
    if err:
        out: Dict[str, Any] = {"ok": False, "error": err, "target": args.target}
        if candidates:
            out["candidates"] = [
                {
                    "id": f"{c['_node']}:{c['_raw'][:8]}",
                    "engine": c.get("engine") or "",
                    "title": c.get("title") or "",
                }
                for c in candidates[:10]
            ]
        sys.stderr.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
        sys.exit(1)

    import urllib.parse

    assert match is not None
    limit = max(1, min(200, int(args.limit or 10)))
    node_id = str(match.get("_node") or "")
    raw_id = str(match.get("_raw") or "")
    req_id = raw_id if node_id in ("", _relay_mod().LOCAL_NODE_ID) else f"{node_id}:{raw_id}"
    q_path = f"api/sessions/{urllib.parse.quote(req_id, safe=':')}/messages?limit={limit}&show_agent=1"
    status, res = _hub_call("GET", q_path, timeout=30)
    if status != 200 or not isinstance(res, dict) or not res.get("ok"):
        sys.stderr.write(json.dumps({"ok": False, "status": status, "error": res.get("error") if isinstance(res, dict) else "read_failed", "detail": res}, ensure_ascii=False, indent=2) + "\n")
        sys.exit(1)

    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    sess = res.get("session") if isinstance(res.get("session"), dict) else {}
    title = str(sess.get("title") or match.get("title") or raw_id[:8])
    engine = str(sess.get("engine") or match.get("engine") or "?")
    ui_state = str(sess.get("ui_state") or sess.get("status") or match.get("status") or "unknown")
    act = res.get("activity") if isinstance(res.get("activity"), dict) else {}
    ctx = res.get("context") if isinstance(res.get("context"), dict) else {}
    ctx_pct = ctx.get("used_pct") if ctx else sess.get("context_pct")
    msgs = res.get("messages") if isinstance(res.get("messages"), list) else []
    total = int(res.get("total") or len(msgs))
    label_id = f"{node_id}:{raw_id[:8]}" if node_id else raw_id[:8]
    act_str = f"运行中 ({act.get('label') or 'Working'})" if act.get("busy") else "空闲"
    ctx_str = f"{ctx_pct}%" if ctx_pct is not None else "-"
    print(f"[{engine}] {title} ({label_id}) | 状态: {ui_state} | 实时: {act_str} | Ctx: {ctx_str} | 共 {total} 条 (展示最近 {len(msgs)} 条)")
    pp = res.get("pending_prompt")
    if isinstance(pp, dict) and pp:
        print(f"⚠️ 待人工确认: {pp.get('title') or pp.get('prompt') or json.dumps(pp, ensure_ascii=False)[:160]}")
    print("-" * 72)

    max_chars = int(args.max_chars or 0)
    for idx, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "unknown").upper()
        ts = str(m.get("ts") or "")
        ts_short = ts[5:19].replace("T", " ") if len(ts) >= 19 else ts
        model = str(m.get("model") or "")
        hdr = f"[{ts_short}] {role}" + (f" ({model})" if model else "")
        print(hdr)
        if args.thinking and m.get("thinking"):
            th = str(m.get("thinking") or "").strip()
            if max_chars > 0 and len(th) > max_chars:
                th = th[:max_chars] + f"... (truncated {len(th)} chars)"
            print(f"  [thinking] {th}")
        tools = m.get("tools") if isinstance(m.get("tools"), list) else []
        txt = str(m.get("text") or "").strip()
        show_tools = args.tools or (not txt and bool(tools)) or (idx == len(msgs) - 1 and bool(act.get("busy")) and bool(tools))
        if show_tools and tools:
            for t in tools:
                if isinstance(t, dict):
                    tname = str(t.get("name") or "tool")
                    tsum = str(t.get("summary") or "").strip()
                    print(f"  [tool] {tname}: {tsum[:200]}")
        if txt:
            if max_chars > 0 and len(txt) > max_chars:
                txt = txt[:max_chars] + f"\n... (共 {len(txt)} 字，传 --max-chars 0 查看全文)"
            print(txt)
        elif not (show_tools and tools):
            print("  (空内容)")
        print()


def cmd_nodes(argv: List[str]) -> None:
    p = argparse.ArgumentParser(prog="agy-hub nodes", description="List connected edge nodes and their available engines.")
    p.add_argument("--json", action="store_true", dest="as_json", help="Print raw JSON output")
    args = p.parse_args(argv)
    status, res = _hub_call("GET", "api/nodes")
    if status != 200 or not isinstance(res, dict) or not res.get("ok"):
        sys.stderr.write(json.dumps({"ok": False, "error": res.get("error") if isinstance(res, dict) else f"http_{status}", "detail": res}, ensure_ascii=False) + "\n")
        sys.exit(1)
    nodes = res.get("nodes") if isinstance(res.get("nodes"), list) else []
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if not nodes:
        print("暂无接入的远程节点（当前仅本机 abox 可用）。")
        return
    for n in nodes:
        nid = str(n.get("node_id") or "")
        lbl = str(n.get("label") or nid)
        st = "online" if n.get("online") else "offline"
        engs = ",".join(n.get("engines") or []) or "-"
        cwd = str(n.get("default_cwd") or "")
        print(f"  {nid:<18} {st:<8} engines=[{engs}]  label={lbl}  cwd={cwd}")


def main() -> None:
    os.environ.setdefault("ESCDELAY", "25")
    locale.setlocale(locale.LC_ALL, "")

    if len(sys.argv) > 1 and sys.argv[1] == "list":
        cmd_list(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "send":
        cmd_send(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("read", "tail"):
        cmd_read(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "new":
        cmd_new(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("milestone", "milestones", "tasks", "task"):
        cmd_tasks(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("resource", "resources", "res"):
        cmd_resources(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "notify":
        cmd_notify(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "node":
        _this_dir = pathlib.Path(__file__).resolve().parent
        if str(_this_dir.parent) not in sys.path:
            sys.path.insert(0, str(_this_dir.parent))
        from agy_hub import node as _node
        _node.cmd_node(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "update":
        cmd_update()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "_llmgw-exec":
        _llmgw_exec_main(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "nodes":
        cmd_nodes(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "tools":
        cmd_tools(sys.argv[2:])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "web":
        _this_dir = pathlib.Path(__file__).resolve().parent
        if str(_this_dir.parent) not in sys.path:
            sys.path.insert(0, str(_this_dir.parent))
        from agy_hub import web as _web
        _web.main(sys.argv[2:])
        return

    parser = argparse.ArgumentParser(description="Lightweight multi-conversation TUI switcher for Antigravity CLI (agy).")
    parser.add_argument("-u", "--update", action="store_true", help="Pull latest code, re-run setup.sh, and hot-reload live hub windows")
    parser.add_argument("--list", action="store_true", help="Print conversations once and exit")
    parser.add_argument("--no-tmux", action="store_true", help="Run directly without tmux (foreground agy mode)")
    parser.add_argument("--session", default=TMUX_SESSION_DEFAULT, help=f"tmux session name (default: {TMUX_SESSION_DEFAULT})")
    parser.add_argument("--cwd", action="store_true", help="Filter to current working directory only (default)")
    parser.add_argument("--all-workspaces", action="store_true", help="Show conversations from all workspaces")
    parser.add_argument("--all", action="store_true", help="Include archived and empty conversations")
    parser.add_argument("--inside-tmux", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--focus-hub", metavar="SESSION", help=argparse.SUPPRESS)
    parser.add_argument("--check-empty-pane", nargs=3, metavar=("PANE", "CX", "CY"), help=argparse.SUPPRESS)
    parser.add_argument("--view-resident", nargs=2, metavar=("CONV_ID", "INST_DIR"), help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.update:
        cmd_update(session=args.session)
        return

    if args.view_resident:
        view_resident_readonly(args.view_resident[0], args.view_resident[1])
        return

    if args.check_empty_pane:
        pane_id, cx_s, cy_s = args.check_empty_pane
        try:
            ok = is_pane_prompt_empty(pane_id, int(cx_s), int(cy_s))
        except ValueError:
            ok = False
        sys.exit(0 if ok else 1)

    if args.focus_hub:
        focus_or_create_hub(args.focus_hub)
        return

    if args.list:
        print_list(cwd_only=(not args.all_workspaces), show_archived=args.all)
        return

    use_tmux = (not args.no_tmux) and (shutil.which("tmux") is not None)
    if use_tmux and not os.environ.get("TMUX") and not args.inside_tmux:
        passthrough: List[str] = []
        if args.all_workspaces:
            passthrough.append("--all-workspaces")
        if args.all:
            passthrough.append("--all")
        bootstrap_tmux(args.session, passthrough)
        return

    active_session = current_tmux_session() if use_tmux else None
    if active_session:
        try:
            win_id = subprocess.check_output(
                ["tmux", "display-message", "-p", "#{window_id}"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            ).strip()
            if win_id:
                configure_tmux_session(active_session, win_id, set_owner=(not args.inside_tmux))
        except (subprocess.SubprocessError, FileNotFoundError):
            pass

    def _run(stdscr: curses.window) -> None:
        tui = AgyHubTUI(stdscr, tmux_session=active_session, cwd=os.getcwd())
        tui.workspace_only = not args.all_workspaces
        tui.show_archived = args.all
        tui.loop()

    curses.wrapper(_run)


if __name__ == "__main__":
    main()
