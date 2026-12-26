#!/usr/bin/env python3
"""
agy-statusline: Custom status line renderer for Antigravity CLI (agy).

Displays:
- Active model (and effort)
- Context window usage bar, percentage, and token count
- 5h and 1-week (7d) quota usage + reset countdown (auto-detects bucket keys & durations)

Enable inside agy:
    /statusline /root/.local/bin/agy-statusline

Disable / reset:
    /statusline reset
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import pathlib
import random
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

_ANSI_STRIP_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
_PBTXT_TITLE_RE = re.compile(r'(?:^|\s)title\s*:\s*"((?:[^"\\]|\\.)*)"')
_USAGE_LINE_RE = re.compile(
    r"^\s*(?P<group>Gemini\b.*?|Claude\b.*?|GPT\b.*?)\s+"
    r"(?P<window>Five[- ]Hour|5[- ]?Hour|Weekly|7[- ]?Day)\s+Limit\s+Remaining\s+"
    r"(?P<rem>\d+(?:\.\d+)?)%"
    r"(?:\s+(?P<rest>.*))?$",
    re.IGNORECASE,
)
_USAGE_TS_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})[T\s]+(?P<hm>\d{2}:\d{2})(?::(?P<sec>\d{2}))?"
    r"(?:\s*(?P<tz>Z|[+-]\d{2}(?::?\d{2})?))?"
)

_CACHE_VERSION = 1
_CYCLE_TOLERANCE_SECS = 120.0
_BG_REFRESH_INTERVAL_SECS = 300.0
_BG_REFRESH_EXPIRED_INTERVAL_SECS = 30.0
_LOCK_WAIT_SECS = 0.15


def _app_data_dir() -> pathlib.Path:
    return pathlib.Path(
        os.environ.get("ANTIGRAVITY_APP_DATA_DIR", str(pathlib.Path.home() / ".gemini" / "antigravity-cli"))
    )


def _quota_cache_path() -> pathlib.Path:
    override = os.environ.get("AGY_STATUSLINE_QUOTA_CACHE", "").strip()
    if override:
        return pathlib.Path(override)
    return _app_data_dir() / "agy-quota-cache.json"


def _decode_pbtxt_string(raw: str) -> str:
    buf = bytearray()
    i, n = 0, len(raw)
    simple = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34, "'": 39}
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in simple:
                buf.append(simple[nxt])
                i += 2
            elif nxt in "01234567":
                j = i + 1
                while j < min(i + 4, n) and raw[j] in "01234567":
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
            else:
                buf.extend(nxt.encode("utf-8"))
                i += 2
        else:
            buf.extend(ch.encode("utf-8"))
            i += 1
    return buf.decode("utf-8", errors="replace")


def _read_annotation_title(conv_id: str) -> str:
    if not conv_id:
        return ""
    ann_file = _app_data_dir() / "annotations" / f"{conv_id}.pbtxt"
    if not ann_file.is_file():
        return ""
    try:
        m = _PBTXT_TITLE_RE.search(ann_file.read_text(encoding="utf-8", errors="replace"))
        return _decode_pbtxt_string(m.group(1)).strip() if m else ""
    except OSError:
        return ""


def _char_width(ch: str) -> int:
    if not ch or ord(ch) < 32 or ord(ch) == 127 or unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _visible_width(text: str) -> int:
    plain = _ANSI_STRIP_RE.sub("", text)
    return sum(_char_width(c) for c in plain)


def _truncate_display(text: str, max_cols: int) -> str:
    if max_cols <= 0:
        return ""
    if _visible_width(text) <= max_cols:
        return text
    if max_cols <= 1:
        return "…"[:max_cols]
    out: List[str] = []
    cur = 0
    for ch in text:
        w = _char_width(ch)
        if cur + w > max_cols - 1:
            break
        out.append(ch)
        cur += w
    return "".join(out) + "…"

# ANSI color helpers
RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"


def color_for_used_pct(pct: float) -> str:
    if pct >= 85:
        return RED
    if pct >= 60:
        return YELLOW
    return GREEN


def format_tokens(n: Optional[int]) -> str:
    if not n or n <= 0:
        return "0"
    if n >= 1_000_000:
        val = n / 1_000_000
        return f"{val:.1f}M" if val < 10 else f"{val:.0f}M"
    if n >= 1_000:
        val = n / 1_000
        return f"{val:.1f}k" if val < 10 else f"{val:.0f}k"
    return str(n)


def format_duration(secs: Optional[float]) -> str:
    if secs is None:
        return ""
    s = int(max(0, secs))
    if s < 60:
        return f"{s}s"
    mins = s // 60
    if mins < 60:
        return f"{mins}m"
    hours = mins // 60
    rem_m = mins % 60
    if hours < 24:
        return f"{hours}h{rem_m:02d}m" if rem_m else f"{hours}h"
    days = hours // 24
    rem_h = hours % 24
    return f"{days}d{rem_h}h" if rem_h else f"{days}d"


def parse_iso_timestamp(ts: Optional[str]) -> Optional[float]:
    if not ts or not isinstance(ts, str):
        return None
    cleaned = ts.strip()
    if not cleaned or cleaned.startswith("1970-01-01"):
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    # Normalize +HH or +HHMM timezone offsets to +HH:MM for Python 3.9/3.10 fromisoformat
    m_tz = re.search(r"([+-])(\d{2})(?::?(\d{2}))?$", cleaned)
    if m_tz:
        sign, hh, mm = m_tz.group(1), m_tz.group(2), m_tz.group(3) or "00"
        cleaned = cleaned[: m_tz.start()] + f"{sign}{hh}:{mm}"
    cleaned = re.sub(r"(\.\d{6})\d+", r"\1", cleaned)
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def seconds_until_iso(ts: Optional[str], now: Optional[float] = None) -> Optional[float]:
    epoch = parse_iso_timestamp(ts)
    if epoch is None:
        return None
    cur = time.time() if now is None else now
    return max(0.0, epoch - cur)


def progress_bar(pct: float, width: int = 8) -> str:
    clamped = max(0.0, min(100.0, pct))
    filled = int(round((clamped / 100.0) * width))
    return "▓" * filled + "░" * (width - filled)


def render_context(payload: Dict[str, Any]) -> Optional[str]:
    cw = payload.get("context_window")
    if not isinstance(cw, dict):
        return None

    size = cw.get("context_window_size") or cw.get("max_tokens") or 0
    in_tok = cw.get("total_input_tokens") or cw.get("input_tokens") or 0
    out_tok = cw.get("total_output_tokens") or cw.get("output_tokens") or 0
    # In agy, total_input_tokens reflects current context window occupancy (matching used_percentage)
    used_tok = cw.get("used_tokens") or (in_tok if in_tok > 0 else out_tok)

    used_pct = cw.get("used_percentage")
    if used_pct is None and cw.get("remaining_percentage") is not None:
        used_pct = 100.0 - float(cw["remaining_percentage"])
    if used_pct is None and size > 0:
        used_pct = (used_tok / size) * 100.0

    if used_pct is None:
        return None

    pct = float(used_pct)
    # Normalize if given as 0..1 fraction while tokens > 0 and size > 0
    if 0.0 < pct <= 1.0 and size > 0 and used_tok > size * 0.01:
        pct *= 100.0

    # When agy reports used_percentage against its effective auto-compact ceiling (e.g. 512k)
    # while context_window_size is still the raw model capacity (1.0M), align the displayed
    # denominator with the effective ceiling so "77% (392k/512k)" stays mathematically consistent.
    disp_size = size
    if size >= 900_000 and used_tok > 0 and pct > 0:
        inferred_cap = used_tok / (pct / 100.0)
        if 450_000 <= inferred_cap <= 560_000:
            disp_size = 512_000

    col = color_for_used_pct(pct)
    bar = progress_bar(pct, width=8)
    tok_part = f" ({format_tokens(used_tok)}/{format_tokens(disp_size)})" if disp_size > 0 else ""
    return f"{DIM}Ctx{RESET} {col}{bar} {pct:.0f}%{RESET}{DIM}{tok_part}{RESET}"


def extract_buckets(payload: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """Normalize quota / rate_limits structures into a flat list of (bucket_name, bucket_dict)."""
    buckets: List[Tuple[str, Dict[str, Any]]] = []

    def visit(obj: Any, prefix: str = "") -> None:
        if isinstance(obj, dict):
            # Is this dict itself a quota bucket?
            bucket_keys = {
                "remaining_fraction",
                "remaining_amount",
                "remaining_percentage",
                "used_percentage",
                "utilization",
                "reset_time",
                "reset_in_seconds",
            }
            if any(k in obj for k in bucket_keys):
                name = str(obj.get("id") or obj.get("name") or obj.get("label") or prefix or "quota")
                buckets.append((name, obj))
                return
            for k, v in obj.items():
                next_prefix = f"{prefix}.{k}" if prefix else str(k)
                visit(v, next_prefix)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                visit(item, f"{prefix}[{idx}]")

    for top_key in ("quota", "quotas", "rate_limits", "usage"):
        if top_key in payload and payload[top_key]:
            visit(payload[top_key], "")
    return buckets


def bucket_used_pct(b: Dict[str, Any]) -> Optional[float]:
    if b.get("used_percentage") is not None:
        v = float(b["used_percentage"])
        return v * 100.0 if 0.0 < v <= 1.0 and b.get("used_percentage") != 1 else v
    if b.get("utilization") is not None:
        v = float(b["utilization"])
        return v * 100.0 if v <= 1.0 else v
    if b.get("remaining_fraction") is not None:
        return (1.0 - float(b["remaining_fraction"])) * 100.0
    if b.get("remaining_percentage") is not None:
        v = float(b["remaining_percentage"])
        return (1.0 - v) * 100.0 if 0.0 <= v <= 1.0 and "." in str(b["remaining_percentage"]) else (100.0 - v)
    return None


def bucket_reset_ts(b: Dict[str, Any], now: Optional[float] = None) -> Optional[float]:
    cur = time.time() if now is None else now
    rt = b.get("reset_time") or b.get("resets_at")
    if isinstance(rt, str) and rt.strip():
        if rt.strip().startswith("1970-01-01"):
            return None
        parsed = parse_iso_timestamp(rt)
        if parsed is not None:
            return parsed
    if b.get("reset_ts") is not None:
        try:
            v = float(b["reset_ts"])
            return v if v > 86400 else None
        except (TypeError, ValueError):
            pass
    if b.get("reset_in_seconds") is not None:
        try:
            v = float(b["reset_in_seconds"])
            return (cur + v) if v > 0 else None
        except (TypeError, ValueError):
            pass
    return None


def bucket_reset_secs(b: Dict[str, Any], now: Optional[float] = None) -> Optional[float]:
    cur = time.time() if now is None else now
    rts = bucket_reset_ts(b, now=cur)
    if rts is None:
        return None
    rem = rts - cur
    return rem if rem > 0 else None


def _canonical_bucket_key(name: str, reset_secs: Optional[float]) -> str:
    low = name.lower().strip()
    fam = ""
    if "gemini" in low:
        fam = "gemini"
    elif any(k in low for k in ("3p", "claude", "opus", "sonnet", "haiku", "anthropic", "gpt")):
        fam = "3p"
    win = classify_window(low, reset_secs)
    if fam and win == "5h":
        return f"{fam}-5h"
    if fam and win == "1w":
        return f"{fam}-weekly"
    return low or "quota"


def _is_entry_expired(entry: Dict[str, Any], now: float) -> bool:
    rts = entry.get("reset_ts")
    return isinstance(rts, (int, float)) and rts <= now


def _merge_bucket_entry(
    cached: Optional[Dict[str, Any]],
    incoming: Dict[str, Any],
    now: float,
    *,
    authoritative: bool = False,
    fetch_started_at: Optional[float] = None,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Merge a single quota bucket monotonically.

    Returns (chosen_entry, changed_vs_cached).
    Prevents stale background conversations from overwriting newer cycle resets
    or higher within-cycle usage.
    """
    inc_expired = _is_entry_expired(incoming, now)
    cached_expired = cached is not None and _is_entry_expired(cached, now)

    if authoritative:
        if inc_expired:
            return (None if cached_expired else cached), False
        # Authoritative `agy usage --json` always reflects live server truth,
        # including mid-cycle free resets where used_pct drops within the same reset_ts.
        changed = (
            cached is None
            or abs(float(cached.get("used_pct", -1.0)) - float(incoming.get("used_pct", -2.0))) > 0.01
            or cached.get("reset_ts") != incoming.get("reset_ts")
            or cached.get("source") != incoming.get("source")
        )
        return incoming, changed

    # Non-authoritative (from a conversation's statusLine payload)
    if inc_expired:
        return (None if cached_expired else cached), False

    if cached is None or cached_expired:
        return incoming, True

    c_rts = cached.get("reset_ts")
    i_rts = incoming.get("reset_ts")
    c_used = float(cached.get("used_pct", 0.0))
    i_used = float(incoming.get("used_pct", 0.0))

    # Started window (future reset_ts) beats unstarted window (reset_ts=None)
    if c_rts is None and isinstance(i_rts, (int, float)):
        return incoming, True
    if isinstance(c_rts, (int, float)) and i_rts is None:
        return cached, False

    if isinstance(c_rts, (int, float)) and isinstance(i_rts, (int, float)):
        # Newer quota cycle strictly wins
        if i_rts > c_rts + _CYCLE_TOLERANCE_SECS:
            return incoming, True
        if c_rts > i_rts + _CYCLE_TOLERANCE_SECS:
            return cached, False
        # Protect authoritative `agy_usage` snapshots from stale conversation payloads
        # within the same cycle (e.g. old sessions reporting pre-reset high usage).
        if cached.get("source") == "agy_usage":
            return cached, False
        # Same cycle (both non-authoritative): usage increases monotonically
        if i_used > c_used + 0.01:
            return incoming, True
        return cached, False

    # Both unstarted (reset_ts is None)
    if cached.get("source") == "agy_usage":
        return cached, False
    if i_used > c_used + 0.01:
        return incoming, True
    return cached, False


def _read_quota_cache_unlocked(cache_path: pathlib.Path) -> Dict[str, Any]:
    try:
        raw = cache_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("buckets"), dict):
            return data
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {"version": _CACHE_VERSION, "updated_at": 0.0, "last_usage_refresh_at": 0.0, "buckets": {}}


def _atomic_write_json(path: pathlib.Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{random.randint(1000, 999999)}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _acquire_lock_with_timeout(lock_path: pathlib.Path, timeout_secs: float) -> Optional[Any]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        return None
    deadline = time.monotonic() + timeout_secs
    while True:
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                try:
                    fd.close()
                except OSError:
                    pass
                return None
            time.sleep(0.01)
        except OSError:
            try:
                fd.close()
            except OSError:
                pass
            return None


def _update_quota_cache(
    incoming_buckets: Dict[str, Dict[str, Any]],
    now: float,
    *,
    authoritative: bool = False,
    fetch_started_at: Optional[float] = None,
    mark_usage_refresh: bool = False,
) -> Dict[str, Any]:
    """Thread/process-safe read-merge-write of the shared quota cache."""
    cache_path = _quota_cache_path()
    current = _read_quota_cache_unlocked(cache_path)

    # Fast-path check without acquiring lock: skip disk write if nothing would change
    if not mark_usage_refresh:
        would_change = False
        cur_buckets = current.get("buckets", {})
        for key, inc in incoming_buckets.items():
            _, changed = _merge_bucket_entry(
                cur_buckets.get(key),
                inc,
                now,
                authoritative=authoritative,
                fetch_started_at=fetch_started_at,
            )
            if changed:
                would_change = True
                break
        if not would_change:
            return current

    lock_path = cache_path.with_suffix(".lock")
    lock_fd = _acquire_lock_with_timeout(lock_path, _LOCK_WAIT_SECS)
    if lock_fd is None:
        # Never block statusline rendering if lock is busy; merge in-memory only
        merged = dict(current.get("buckets", {}))
        for key, inc in incoming_buckets.items():
            chosen, _ = _merge_bucket_entry(
                merged.get(key), inc, now, authoritative=authoritative, fetch_started_at=fetch_started_at
            )
            if chosen is not None:
                merged[key] = chosen
        return {**current, "buckets": merged}

    try:
        # Re-read under lock so concurrent writers never clobber each other
        disk = _read_quota_cache_unlocked(cache_path)
        disk_buckets = dict(disk.get("buckets", {}))
        any_changed = False

        # Prune expired buckets from disk cache
        for k in list(disk_buckets.keys()):
            if _is_entry_expired(disk_buckets[k], now):
                del disk_buckets[k]
                any_changed = True

        for key, inc in incoming_buckets.items():
            chosen, changed = _merge_bucket_entry(
                disk_buckets.get(key),
                inc,
                now,
                authoritative=authoritative,
                fetch_started_at=fetch_started_at,
            )
            if chosen is None:
                if key in disk_buckets:
                    del disk_buckets[key]
                    any_changed = True
            else:
                if changed:
                    disk_buckets[key] = chosen
                    any_changed = True

        if mark_usage_refresh:
            disk["last_usage_refresh_at"] = now
            any_changed = True

        if any_changed:
            disk["version"] = _CACHE_VERSION
            disk["updated_at"] = now
            disk["buckets"] = disk_buckets
            try:
                _atomic_write_json(cache_path, disk)
            except OSError:
                pass
        else:
            disk["buckets"] = disk_buckets
        return disk
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            lock_fd.close()
        except OSError:
            pass


def parse_agy_usage_json(output: str, now: float) -> Dict[str, Dict[str, Any]]:
    """Parse `agy usage --json` structured output into canonical quota bucket entries."""
    buckets: Dict[str, Dict[str, Any]] = {}
    text = (output or "").strip()
    if not text:
        return buckets
    data: Any = None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        idx = text.find("{")
        if idx >= 0:
            try:
                data = json.loads(text[idx:])
            except (json.JSONDecodeError, ValueError):
                return buckets
        else:
            return buckets

    if not isinstance(data, dict):
        return buckets

    cmd = data.get("command")
    cmd_data = cmd.get("data") if isinstance(cmd, dict) else None
    groups = (cmd_data.get("groups") if isinstance(cmd_data, dict) else None) or data.get("groups")
    if not isinstance(groups, list):
        return buckets

    for grp in groups:
        if not isinstance(grp, dict):
            continue
        grp_name = str(grp.get("name") or "").strip()
        raw_buckets = grp.get("buckets")
        if not isinstance(raw_buckets, list):
            continue
        for b in raw_buckets:
            if not isinstance(b, dict) or b.get("disabled"):
                continue
            used = bucket_used_pct(b)
            if used is None:
                continue
            rt_raw = b.get("reset_time") or b.get("resets_at")
            rt_str: Optional[str] = None
            reset_ts: Optional[float] = None
            if isinstance(rt_raw, str) and rt_raw.strip() and not rt_raw.strip().startswith("1970-01-01"):
                parsed_ts = parse_iso_timestamp(rt_raw.strip())
                if parsed_ts is not None:
                    reset_ts = parsed_ts
                    rt_str = rt_raw.strip()
            rsecs = (reset_ts - now) if (reset_ts is not None and reset_ts > now) else None

            raw_id = str(b.get("id") or "").strip().lower()
            if raw_id in ("gemini-5h", "gemini-weekly", "3p-5h", "3p-weekly"):
                key = raw_id
            else:
                hint = f"{grp_name} {b.get('window') or ''} {b.get('name') or ''} {raw_id}"
                key = _canonical_bucket_key(hint, rsecs)

            buckets[key] = {
                "used_pct": round(max(0.0, min(100.0, float(used))), 4),
                "reset_time": rt_str,
                "reset_ts": reset_ts,
                "updated_at": now,
                "source": "agy_usage",
            }
    return buckets


def parse_agy_usage_output(output: str, now: float) -> Dict[str, Dict[str, Any]]:
    """Parse `agy usage` CLI output into canonical quota bucket entries."""
    buckets: Dict[str, Dict[str, Any]] = {}
    cleaned_out = _ANSI_STRIP_RE.sub("", output or "")
    for raw_line in cleaned_out.splitlines():
        # Strip spinner frames separated by \r
        line = raw_line.split("\r")[-1].strip()
        if not line:
            continue
        m = _USAGE_LINE_RE.match(line)
        if not m:
            continue
        group = m.group("group").lower()
        win = m.group("window").lower()
        try:
            rem_pct = float(m.group("rem"))
        except ValueError:
            continue
        used_pct = max(0.0, min(100.0, 100.0 - rem_pct))
        fam = "gemini" if "gemini" in group else "3p"
        wkey = "5h" if ("five" in win or "5" in win) else "weekly"
        key = f"{fam}-{wkey}"

        rest = (m.group("rest") or "").strip()
        reset_time: Optional[str] = None
        reset_ts: Optional[float] = None
        m_ts = _USAGE_TS_RE.search(rest)
        if m_ts and not m_ts.group("date").startswith("1970-01-01"):
            sec = m_ts.group("sec") or "00"
            tz = m_ts.group("tz") or ""
            iso_str = f"{m_ts.group('date')}T{m_ts.group('hm')}:{sec}{tz}"
            parsed = parse_iso_timestamp(iso_str)
            if parsed is not None:
                reset_ts = parsed
                reset_time = iso_str

        buckets[key] = {
            "used_pct": round(used_pct, 4),
            "reset_time": reset_time,
            "reset_ts": reset_ts,
            "updated_at": now,
            "source": "agy_usage",
        }
    return buckets


def _maybe_spawn_bg_refresh(cache_data: Dict[str, Any], has_expired_payload: bool, now: float) -> None:
    if os.environ.get("AGY_STATUSLINE_NO_BG_REFRESH") == "1":
        return
    last_refresh = float(cache_data.get("last_usage_refresh_at") or 0.0)
    min_interval = _BG_REFRESH_EXPIRED_INTERVAL_SECS if has_expired_payload else _BG_REFRESH_INTERVAL_SECS
    if now - last_refresh < min_interval:
        return

    # Quick mtime throttle on the refresh lock file to avoid spawning storms
    refresh_lock = _quota_cache_path().with_name("agy-quota-refresh.lock")
    try:
        if refresh_lock.exists() and (now - refresh_lock.stat().st_mtime) < 15.0:
            return
    except OSError:
        pass

    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--refresh-quota"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        pass


def run_bg_refresh(force: bool = False) -> None:
    """Single-instance background refresher that runs `agy usage --json` and updates shared cache."""
    cache_path = _quota_cache_path()
    refresh_lock = cache_path.with_name("agy-quota-refresh.lock")
    refresh_lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        lfd = open(refresh_lock, "a+", encoding="utf-8")
    except OSError:
        return
    try:
        try:
            fcntl.flock(lfd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            return

        now = time.time()
        try:
            os.utime(refresh_lock, (now, now))
        except OSError:
            pass

        # Double-check after acquiring lock (thundering-herd guard)
        if not force:
            cur = _read_quota_cache_unlocked(cache_path)
            last_refresh = float(cur.get("last_usage_refresh_at") or 0.0)
            if now - last_refresh < _BG_REFRESH_EXPIRED_INTERVAL_SECS:
                return

        agy_bin = shutil.which("agy") or str(pathlib.Path.home() / ".local" / "bin" / "agy")
        if not os.path.isfile(agy_bin):
            return

        fetch_started_at = time.time()
        parsed: Dict[str, Dict[str, Any]] = {}
        try:
            res = subprocess.run(
                [agy_bin, "usage", "--json"],
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
            )
            done_at = time.time()
            parsed = parse_agy_usage_json(res.stdout or "", done_at)
        except (OSError, subprocess.SubprocessError):
            done_at = time.time()

        # Fallback to plain-text `agy usage` for older CLI versions without `--json`
        if not parsed:
            try:
                res_txt = subprocess.run(
                    [agy_bin, "usage"],
                    capture_output=True,
                    text=True,
                    timeout=12,
                    check=False,
                )
                done_at = time.time()
                parsed = parse_agy_usage_output((res_txt.stdout or "") + "\n" + (res_txt.stderr or ""), done_at)
            except (OSError, subprocess.SubprocessError):
                return

        if parsed:
            _update_quota_cache(
                parsed,
                done_at,
                authoritative=True,
                fetch_started_at=fetch_started_at,
                mark_usage_refresh=True,
            )
    finally:
        try:
            fcntl.flock(lfd.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            lfd.close()
        except OSError:
            pass


def model_family_hint(payload: Dict[str, Any]) -> str:
    m = payload.get("model")
    if isinstance(m, dict):
        text = f"{m.get('id', '')} {m.get('display_name', '')}".lower()
    else:
        text = str(m or "").lower()
    if "gemini" in text:
        return "gemini"
    for fam in ("claude", "opus", "sonnet", "haiku", "gpt", "o1", "o3", "o4"):
        if fam in text:
            return "3p"
    return ""


def classify_window(name: str, reset_secs: Optional[float]) -> Optional[str]:
    low = name.lower()
    if any(k in low for k in ("5h", "5_h", "five_hour", "five-hour", "5hr", "short", "session")):
        return "5h"
    if any(k in low for k in ("7d", "7_d", "week", "1w", "1_w", "weekly", "seven_day")):
        return "1w"
    if reset_secs is not None:
        # 5-hour rolling window resets in <= 6h; weekly resets in > 6h (up to 7d+)
        if reset_secs <= 6 * 3600:
            return "5h"
        if reset_secs > 6 * 3600:
            return "1w"
    return None


def render_quota(payload: Dict[str, Any], now: Optional[float] = None) -> List[str]:
    cur_now = time.time() if now is None else now
    raw_buckets = extract_buckets(payload)

    incoming_map: Dict[str, Dict[str, Any]] = {}
    has_expired = False

    for name, b in raw_buckets:
        if b.get("disabled"):
            continue
        used = bucket_used_pct(b)
        if used is None:
            continue
        rts = bucket_reset_ts(b, now=cur_now)
        rsecs = (rts - cur_now) if (rts is not None and rts > cur_now) else None
        if rts is not None and rts <= cur_now:
            has_expired = True
        key = _canonical_bucket_key(name, rsecs)
        rt_raw = b.get("reset_time") or b.get("resets_at")
        rt_str = str(rt_raw).strip() if isinstance(rt_raw, str) and not str(rt_raw).strip().startswith("1970-01-01") else None
        entry = {
            "used_pct": round(max(0.0, min(100.0, float(used))), 4),
            "reset_time": rt_str,
            "reset_ts": rts,
            "updated_at": cur_now,
            "source": "payload",
        }
        prev_inc = incoming_map.get(key)
        if prev_inc is None:
            incoming_map[key] = entry
        else:
            chosen_inc, _ = _merge_bucket_entry(prev_inc, entry, cur_now)
            if chosen_inc is not None:
                incoming_map[key] = chosen_inc

    cache_data = _update_quota_cache(incoming_map, cur_now)
    cached_buckets = cache_data.get("buckets", {})
    if any(_is_entry_expired(v, cur_now) for v in cached_buckets.values() if isinstance(v, dict)):
        has_expired = True

    _maybe_spawn_bg_refresh(cache_data, has_expired, cur_now)

    # Combine shared cache buckets with any valid incoming buckets
    effective_buckets: Dict[str, Dict[str, Any]] = {}
    for k, v in cached_buckets.items():
        if isinstance(v, dict) and not _is_entry_expired(v, cur_now):
            effective_buckets[k] = v
    for k, v in incoming_map.items():
        if not _is_entry_expired(v, cur_now) and k not in effective_buckets:
            effective_buckets[k] = v

    if not effective_buckets:
        return []

    fam = model_family_hint(payload)

    def score_bucket(name: str) -> int:
        s = 0
        low = name.lower()
        if fam == "gemini" and "gemini" in low:
            s += 20
        elif fam == "3p" and any(k in low for k in ("3p", "claude", "opus", "sonnet", "anthropic", "gpt")):
            s += 20
        elif fam and fam in low:
            s += 20
        return s

    chosen: Dict[str, Tuple[int, str, float, Optional[float]]] = {}
    fallback: List[Tuple[str, float, Optional[float]]] = []

    for name, b in effective_buckets.items():
        used = b.get("used_pct")
        if used is None:
            continue
        used_f = float(used)
        rts = b.get("reset_ts")
        rsecs = (float(rts) - cur_now) if isinstance(rts, (int, float)) and float(rts) > cur_now else None
        kind = classify_window(name, rsecs)
        sc = score_bucket(name)
        if kind in ("5h", "1w"):
            prev = chosen.get(kind)
            if prev is None or sc > prev[0]:
                chosen[kind] = (sc, name, used_f, rsecs)
        else:
            fallback.append((name, used_f, rsecs))

    parts: List[str] = []
    for label in ("5h", "1w"):
        if label in chosen:
            _, _, used, rsecs = chosen[label]
            col = color_for_used_pct(used)
            bar = progress_bar(used, width=6)
            rst = f" {DIM}↺{format_duration(rsecs)}{RESET}" if rsecs is not None else ""
            parts.append(f"{DIM}{label}{RESET} {col}{bar} {used:.0f}%{RESET}{rst}")

    # If neither 5h nor 1w matched, show up to 2 raw buckets so info is never lost
    if not parts and fallback:
        for name, used, rsecs in fallback[:2]:
            short = name.split(".")[-1][:12]
            col = color_for_used_pct(used)
            bar = progress_bar(used, width=6)
            rst = f" {DIM}↺{format_duration(rsecs)}{RESET}" if rsecs is not None else ""
            parts.append(f"{DIM}{short}{RESET} {col}{bar} {used:.0f}%{RESET}{rst}")

    return parts


def render_mode(payload: Dict[str, Any]) -> Optional[str]:
    raw_mode = (
        payload.get("cycle_mode")
        or payload.get("execution_mode")
        or payload.get("permission_mode")
        or payload.get("mode")
    )
    if isinstance(raw_mode, dict):
        raw_mode = raw_mode.get("name") or raw_mode.get("id") or raw_mode.get("mode")
    if not raw_mode:
        return None
    mode_str = str(raw_mode).strip()
    if not mode_str:
        return None
    low = mode_str.lower().replace("_", "-")
    display_map = {
        "auto": ("auto", MAGENTA),
        "auto-approve": ("auto", MAGENTA),
        "accept-edits": ("accept-edits", YELLOW),
        "plan": ("plan", CYAN),
        "default": ("default", DIM),
    }
    label, col = display_map.get(low, (low, MAGENTA))
    return f"{col}{label}{RESET}"


def render_model(payload: Dict[str, Any]) -> Optional[str]:
    m = payload.get("model")
    model_part = ""
    if isinstance(m, dict):
        name = str(m.get("display_name") or m.get("id") or "").strip()
        effort = str(m.get("effort") or "").strip()
        if name and effort and f"({effort.lower()})" not in name.lower():
            model_part = f"{CYAN}{BOLD}{name}{RESET} {DIM}({effort}){RESET}"
        elif name:
            model_part = f"{CYAN}{BOLD}{name}{RESET}"
    elif isinstance(m, str) and m.strip():
        model_part = f"{CYAN}{BOLD}{m.strip()}{RESET}"

    mode_part = render_mode(payload)
    if model_part and mode_part:
        return f"{model_part} {DIM}·{RESET} {mode_part}"
    return model_part or mode_part or None


def main() -> None:
    if "--refresh-quota" in sys.argv:
        run_bg_refresh(force=("--force" in sys.argv))
        return

    raw = sys.stdin.read().strip()
    if not raw:
        return
    if os.environ.get("AGY_STATUSLINE_DEBUG") == "1" or "--debug" in sys.argv:
        try:
            with open("/tmp/agy-statusline-last.json", "w", encoding="utf-8") as f:
                f.write(raw + "\n")
        except OSError:
            pass

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return

    if not isinstance(payload, dict):
        return

    segments: List[str] = []
    m_seg = render_model(payload)
    if m_seg:
        segments.append(m_seg)

    ctx_seg = render_context(payload)
    if ctx_seg:
        segments.append(ctx_seg)

    quota_segs = render_quota(payload)
    segments.extend(quota_segs)

    if segments:
        sep = f" {DIM}│{RESET} "
        left = sep.join(segments)

        conv_id = str(payload.get("conversation_id") or payload.get("session_id") or "").strip()
        # Prefer latest annotation title on disk (reflects `agy-hub new --title` and F2 renames immediately)
        title = _read_annotation_title(conv_id) or str(payload.get("conversation_title") or "").strip()
        if title:
            term_w = int(payload.get("terminal_width") or 0)
            left_w = _visible_width(left)
            if term_w > 0:
                avail = term_w - left_w - 4
                if avail >= 6:
                    shown_title = _truncate_display(title, min(36, avail))
                    right = f"{DIM}{shown_title}{RESET}"
                    gap = max(2, term_w - left_w - _visible_width(right) - 2)
                    sys.stdout.write(left + (" " * gap) + right + "\n")
                    return
            # Fallback if terminal_width unknown or narrow
            shown_title = _truncate_display(title, 28)
            sys.stdout.write(left + sep + f"{DIM}{shown_title}{RESET}\n")
            return

        sys.stdout.write(left + "\n")


if __name__ == "__main__":
    main()
