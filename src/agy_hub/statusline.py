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
import json
import os
import pathlib
import re
import sys
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

_ANSI_STRIP_RE = re.compile(r"\x1b\[[0-9;]*m")
_PBTXT_TITLE_RE = re.compile(r'(?:^|\s)title\s*:\s*"((?:[^"\\]|\\.)*)"')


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
    app_dir = pathlib.Path(
        os.environ.get("ANTIGRAVITY_APP_DATA_DIR", str(pathlib.Path.home() / ".gemini" / "antigravity-cli"))
    )
    ann_file = app_dir / "annotations" / f"{conv_id}.pbtxt"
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


def seconds_until_iso(ts: Optional[str]) -> Optional[float]:
    if not ts or not isinstance(ts, str):
        return None
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    cleaned = re.sub(r"(\.\d{6})\d+", r"\1", cleaned)
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        return max(0.0, (dt - now).total_seconds())
    except ValueError:
        return None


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

    col = color_for_used_pct(pct)
    bar = progress_bar(pct, width=8)
    tok_part = f" ({format_tokens(used_tok)}/{format_tokens(size)})" if size > 0 else ""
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


def bucket_reset_secs(b: Dict[str, Any]) -> Optional[float]:
    rt = b.get("reset_time") or b.get("resets_at")
    if isinstance(rt, str) and rt.startswith("1970-01-01"):
        return None
    iso_secs = seconds_until_iso(rt)
    if iso_secs is not None:
        return iso_secs if iso_secs > 0 else None
    if b.get("reset_in_seconds") is not None:
        try:
            v = float(b["reset_in_seconds"])
            return v if v > 0 else None
        except (TypeError, ValueError):
            pass
    return None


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


def render_quota(payload: Dict[str, Any]) -> List[str]:
    raw_buckets = extract_buckets(payload)
    if not raw_buckets:
        return []

    fam = model_family_hint(payload)

    def score_bucket(name: str, b: Dict[str, Any]) -> int:
        s = 0
        low = name.lower()
        if b.get("disabled"):
            s -= 100
        if fam == "gemini" and "gemini" in low:
            s += 20
        elif fam == "3p" and any(k in low for k in ("3p", "claude", "opus", "sonnet", "anthropic", "gpt")):
            s += 20
        elif fam and fam in low:
            s += 20
        return s

    chosen: Dict[str, Tuple[int, str, float, Optional[float]]] = {}
    fallback: List[Tuple[str, float, Optional[float]]] = []

    for name, b in raw_buckets:
        if b.get("disabled"):
            continue
        used = bucket_used_pct(b)
        if used is None:
            continue
        rsecs = bucket_reset_secs(b)
        kind = classify_window(name, rsecs)
        sc = score_bucket(name, b)
        if kind in ("5h", "1w"):
            prev = chosen.get(kind)
            if prev is None or sc > prev[0]:
                chosen[kind] = (sc, name, used, rsecs)
        else:
            fallback.append((name, used, rsecs))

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
