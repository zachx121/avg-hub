"""Structured state machine for Claude Code (CC) sessions.

Single source of truth combining:
1. ~/.claude/sessions/<pid>.json  (live process status: busy | idle | shell)
2. ~/.claude/jobs/<short_id>/state.json  (authoritative background tasks: inFlight / fan)
3. ~/.claude/projects/*/<conv_id>.jsonl  (structured foreground turn boundaries & pending tools)
4. Optional TUI fallback ONLY for ambiguous edge cases (turn open before first token with bg tasks,
   or non-bypass interactive permission prompts).

Zero external dependencies (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import fcntl
import json
import os
import pathlib
import pty
import re
import select
import shutil
import struct
import subprocess
import termios
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple


CLAUDE_HOME = pathlib.Path.home() / ".claude"
SESSIONS_DIR = CLAUDE_HOME / "sessions"
JOBS_DIR = CLAUDE_HOME / "jobs"

# Escalating tail-read window sizes to handle >64KB tool_result lines
TAIL_WINDOW_SIZES = (65536, 524288, 2097152, 4194304)

# If an assistant end_turn line is seen without a following turn_duration (e.g. slow Stop hook),
# treat the turn as closed after this many seconds of silence.
END_TURN_GRACE_S = 15.0

# Max time after user prompt before first token without TUI confirmation
PRE_FIRST_TOKEN_FALLBACK_S = 25.0

TOOL_LABELS: Dict[str, str] = {
    "Bash": "执行命令…",
    "Read": "读取文件…",
    "Edit": "编辑文件…",
    "Write": "写入文件…",
    "MultiEdit": "编辑文件…",
    "Grep": "搜索代码…",
    "Glob": "查找文件…",
    "WebFetch": "抓取网页…",
    "WebSearch": "搜索网页…",
    "Agent": "运行子代理…",
    "Task": "运行子代理…",
    "NotebookEdit": "编辑 Notebook…",
    "Skill": "加载技能…",
}

ASK_TOOLS = frozenset({"AskUserQuestion", "ExitPlanMode"})

_PROC_CACHE_LOCK = threading.Lock()
_PROC_CACHE: Tuple[float, Dict[str, Dict[str, Any]]] = (0.0, {})
_PROC_CACHE_TTL_S = 1.0

_TURN_CACHE_LOCK = threading.Lock()
_TURN_CACHE: Dict[str, Tuple[int, int, "TurnInfo"]] = {}
_TURN_CACHE_MAX = 128


@dataclasses.dataclass(frozen=True)
class TurnInfo:
    open: bool = False
    opened_at: float = 0.0
    last_event_at: float = 0.0
    pending_tool: str = ""
    ask: Optional[Dict[str, Any]] = None
    first_token_seen: bool = False
    end_kind: str = ""  # turn_duration | interrupted | compact | end_turn_nohook | api_error | ""
    trigger_kind: str = ""  # user | task_notification | compact | ""


@dataclasses.dataclass(frozen=True)
class TuiInfo:
    fg_busy: bool = False
    fg_explicit_idle: bool = False
    pending_prompt: Optional[Dict[str, Any]] = None
    draft: str = ""


@dataclasses.dataclass(frozen=True)
class CCSignals:
    alive: bool
    proc_status: str  # busy | idle | shell | ""
    bg_tasks: int
    bg_fan: List[Dict[str, Any]]
    turn: TurnInfo
    tui: Optional[TuiInfo] = None


@dataclasses.dataclass(frozen=True)
class CCVerdict:
    state: str  # running | waiting_bg | prompt | idle | offline
    busy: bool
    label: str
    pending_prompt: Optional[Dict[str, Any]]
    ui_state: str  # running | waiting_bg | prompt | idle
    ui_summary: str
    bg_tasks: int = 0
    has_draft: bool = False


def _parse_iso_ts(val: Any) -> float:
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e12 else v
    if not isinstance(val, str) or not val:
        return 0.0
    try:
        return datetime.datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _load_proc_sessions_map(sessions_dir: pathlib.Path = SESSIONS_DIR, *, force: bool = False) -> Dict[str, Dict[str, Any]]:
    """Read ~/.claude/sessions/*.json into {sessionId: record} with 1s TTL cache."""
    global _PROC_CACHE
    use_cache = (sessions_dir == SESSIONS_DIR)
    now = time.time()
    if use_cache and not force:
        with _PROC_CACHE_LOCK:
            if (now - _PROC_CACHE[0]) < _PROC_CACHE_TTL_S:
                return _PROC_CACHE[1]

    by_sid: Dict[str, Dict[str, Any]] = {}
    if sessions_dir.is_dir():
        try:
            for p in sessions_dir.iterdir():
                if p.suffix != ".json":
                    continue
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(raw, dict):
                    continue
                sid = str(raw.get("sessionId") or "").strip()
                pid = int(raw.get("pid") or 0)
                if not sid or not _pid_alive(pid):
                    continue
                prev = by_sid.get(sid)
                if not prev or float(raw.get("statusUpdatedAt") or 0) >= float(prev.get("statusUpdatedAt") or 0):
                    by_sid[sid] = raw
        except OSError:
            pass

    if use_cache:
        with _PROC_CACHE_LOCK:
            _PROC_CACHE = (time.time(), by_sid)
    return by_sid


def read_proc_session(
    conv_id: str,
    *,
    sessions_dir: pathlib.Path = SESSIONS_DIR,
    force: bool = False,
) -> Tuple[bool, str, int]:
    """Return (alive, proc_status, pid) from ~/.claude/sessions/<pid>.json."""
    if not conv_id:
        return False, "", 0
    by_sid = _load_proc_sessions_map(sessions_dir, force=force)
    rec = by_sid.get(conv_id)
    if not rec:
        # Prefix match fallback for 8-char short ids
        for sid, r in by_sid.items():
            if sid.startswith(conv_id):
                rec = r
                break
    if not rec:
        return False, "", 0
    pid = int(rec.get("pid") or 0)
    status = str(rec.get("status") or "").strip().lower()
    return True, status, pid


def read_job_state(
    short_id: str,
    *,
    jobs_dir: pathlib.Path = JOBS_DIR,
) -> Tuple[int, List[Dict[str, Any]], str]:
    """Read ~/.claude/jobs/<short_id>/state.json.

    Returns (bg_tasks, active_fan_items, link_scan_path).
    `active_fan_items` excludes `todo` entries and finished items (`doneAt` present).
    """
    if not short_id:
        return 0, [], ""
    st_path = jobs_dir / short_id / "state.json"
    if not st_path.is_file():
        return 0, [], ""
    try:
        raw = json.loads(st_path.read_text(encoding="utf-8"))
    except Exception:
        return 0, [], ""
    if not isinstance(raw, dict):
        return 0, [], ""

    in_flight = raw.get("inFlight") if isinstance(raw.get("inFlight"), dict) else {}
    raw_tasks = int(in_flight.get("tasks") or 0)
    fan_raw = raw.get("fan") if isinstance(raw.get("fan"), list) else []
    active_fan: List[Dict[str, Any]] = []
    for item in fan_raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").lower()
        if kind not in ("agent", "shell"):
            continue
        if item.get("doneAt"):
            continue
        active_fan.append({
            "id": str(item.get("id") or ""),
            "kind": kind,
            "label": str(item.get("label") or "")[:120],
        })
    bg_tasks = max(raw_tasks, len(active_fan))
    link_path = str(raw.get("linkScanPath") or "")
    return bg_tasks, active_fan, link_path


def _read_tail_jsonl_objects(path: pathlib.Path, max_bytes: int) -> Tuple[List[Dict[str, Any]], bool]:
    """Read tail JSONL lines up to max_bytes. Returns (objs, hit_bof)."""
    try:
        size = path.stat().st_size
    except OSError:
        return [], True
    hit_bof = size <= max_bytes
    try:
        with path.open("rb") as f:
            if not hit_bof:
                f.seek(size - max_bytes)
            raw = f.read()
    except OSError:
        return [], True
    lines = raw.splitlines()
    if not hit_bof and lines:
        # Drop possibly truncated first line
        lines = lines[1:]
    objs: List[Dict[str, Any]] = []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln.decode("utf-8", errors="replace"))
        except Exception:
            continue
        if isinstance(obj, dict):
            objs.append(obj)
    return objs, hit_bof


def _build_ask_prompt(tool_name: str, tool_input: Any) -> Dict[str, Any]:
    """Convert AskUserQuestion / ExitPlanMode tool_use.input into WebApp prompt card schema."""
    if tool_name == "ExitPlanMode":
        # Real TUI ExitPlanMode has 3-4 options (auto-accept / manual / feedback etc.);
        # never hardcode a 2-option mapping that could mis-click auto-accept on option #2.
        return {
            "kind": "choice",
            "title": "Claude Code 计划已就绪，请确认（若未显示选项请切到终端操作）",
            "options": [],
            "raw_tail": "",
            "source": "jsonl",
        }
    inp = tool_input if isinstance(tool_input, dict) else {}
    qs = inp.get("questions") if isinstance(inp.get("questions"), list) else []
    if qs and isinstance(qs[0], dict):
        q0 = qs[0]
        title = str(q0.get("question") or q0.get("header") or "Claude Code 需要你的确认").strip()
        is_multi_q = len(qs) > 1
        is_multi_sel = bool(q0.get("multiSelect"))
        if is_multi_q or is_multi_sel:
            tag = "多题确认" if is_multi_q else "多选确认"
            return {
                "kind": "choice",
                "title": f"{title[:210]}（{tag}，请切到终端确认）",
                "options": [],
                "raw_tail": "",
                "source": "jsonl",
            }
        raw_opts = q0.get("options") if isinstance(q0.get("options"), list) else []
        options: List[Dict[str, Any]] = []
        for idx, o in enumerate(raw_opts, 1):
            if not isinstance(o, dict):
                continue
            lbl = str(o.get("label") or "").strip()
            desc = str(o.get("description") or "").strip()
            full_lbl = f"{lbl} — {desc}" if (lbl and desc) else (lbl or desc)
            low_l = lbl.lower()
            is_other = (
                low_l.startswith("other")
                or low_l.startswith("write-in")
                or low_l.startswith("write in")
                or low_l.startswith("type something")
                or low_l.startswith("type here")
                or "tell claude what to" in low_l
                or "with this feedback" in low_l
                or "自定义" in lbl
                or "其他" in lbl
            )
            if full_lbl:
                options.append({
                    "index": idx,
                    "label": full_lbl[:180],
                    "is_other": is_other,
                })
        if options:
            options.append({
                "index": len(options) + 1,
                "label": "其他（自定义输入）",
                "is_other": True,
            })
            return {
                "kind": "choice",
                "title": title[:240],
                "options": options,
                "raw_tail": "",
                "source": "jsonl",
            }
    return {
        "kind": "choice",
        "title": "Claude Code 正在等待你的回复（请切到终端确认）",
        "options": [],
        "raw_tail": "",
        "source": "jsonl",
    }


def _parse_turn_from_objs(objs: List[Dict[str, Any]], *, now: float) -> Tuple[TurnInfo, bool]:
    """Parse structured TurnInfo from chronological JSONL objects.

    Returns (TurnInfo, found_boundary) where found_boundary indicates whether
    at least one turn start or turn end event was observed in this window.
    """
    turn_open = False
    opened_at = 0.0
    last_event_at = 0.0
    first_token_seen = False
    end_kind = ""
    trigger_kind = ""

    # tool_use_id -> (tool_name, tool_input)
    pending_tools: Dict[str, Tuple[str, Any]] = {}
    last_assistant_stop_reason = ""
    last_assistant_ts = 0.0
    found_boundary = False

    for obj in objs:
        if obj.get("isSidechain") or obj.get("isMeta"):
            continue
        otype = str(obj.get("type") or "")
        subtype = str(obj.get("subtype") or "")
        ts = _parse_iso_ts(obj.get("timestamp"))
        if ts > last_event_at:
            last_event_at = ts

        if otype == "api-request":
            qsrc = str(obj.get("querySource") or "")
            if not qsrc or qsrc == "repl_main_thread":
                if not turn_open:
                    turn_open = True
                    opened_at = ts or opened_at
                    first_token_seen = False
                    end_kind = ""
                    found_boundary = True
            continue

        if otype == "system":
            if subtype == "turn_duration":
                turn_open = False
                pending_tools.clear()
                first_token_seen = False
                end_kind = "turn_duration"
                last_assistant_stop_reason = ""
                found_boundary = True
            elif subtype in ("compact_boundary", "microcompact_boundary"):
                turn_open = False
                pending_tools.clear()
                first_token_seen = False
                end_kind = "compact"
                last_assistant_stop_reason = ""
                found_boundary = True
            elif subtype in ("api_error", "model_refusal_no_fallback"):
                turn_open = False
                pending_tools.clear()
                first_token_seen = False
                end_kind = "api_error"
                found_boundary = True
            elif subtype == "local_command":
                cmd_txt = str(obj.get("content") or "")
                if "/compact" in cmd_txt:
                    turn_open = True
                    opened_at = ts or opened_at
                    trigger_kind = "compact"
                    end_kind = ""
                    found_boundary = True
            continue

        if otype == "attachment":
            att = obj.get("attachment") if isinstance(obj.get("attachment"), dict) else {}
            atype = str(att.get("type") or "")
            if atype == "queued_command":
                cmode = str(att.get("commandMode") or "")
                if cmode in ("prompt", "task-notification"):
                    turn_open = True
                    opened_at = ts or opened_at
                    first_token_seen = False
                    pending_tools.clear()
                    end_kind = ""
                    trigger_kind = "task_notification" if cmode == "task-notification" else "user"
                    found_boundary = True
            continue

        if otype == "user":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = msg.get("content")
            if isinstance(content, str):
                u_txt = content.strip()
                if u_txt.startswith("[Request interrupted by user"):
                    turn_open = False
                    pending_tools.clear()
                    first_token_seen = False
                    end_kind = "interrupted"
                    last_assistant_stop_reason = ""
                    found_boundary = True
                elif u_txt.startswith("<task-notification>"):
                    turn_open = True
                    opened_at = ts or opened_at
                    first_token_seen = False
                    pending_tools.clear()
                    end_kind = ""
                    trigger_kind = "task_notification"
                    found_boundary = True
                elif u_txt:
                    turn_open = True
                    opened_at = ts or opened_at
                    first_token_seen = False
                    pending_tools.clear()
                    end_kind = ""
                    trigger_kind = "user"
                    found_boundary = True
            elif isinstance(content, list):
                has_non_tool_text = False
                is_interrupted = False
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = str(blk.get("type") or "")
                    if btype == "tool_result":
                        tid = str(blk.get("tool_use_id") or "")
                        if tid:
                            pending_tools.pop(tid, None)
                    elif btype == "text":
                        t = str(blk.get("text") or "").strip()
                        if t.startswith("[Request interrupted by user"):
                            is_interrupted = True
                        elif t:
                            has_non_tool_text = True
                if is_interrupted:
                    turn_open = False
                    pending_tools.clear()
                    first_token_seen = False
                    end_kind = "interrupted"
                    last_assistant_stop_reason = ""
                    found_boundary = True
                elif has_non_tool_text:
                    turn_open = True
                    opened_at = ts or opened_at
                    first_token_seen = False
                    pending_tools.clear()
                    end_kind = ""
                    trigger_kind = "user"
                    found_boundary = True
            continue

        if otype == "assistant":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            stop_reason = str(msg.get("stop_reason") or "")
            content = msg.get("content")
            first_token_seen = True
            if ts > last_assistant_ts:
                last_assistant_ts = ts
            if not turn_open:
                turn_open = True
                opened_at = ts or opened_at
                end_kind = ""
                found_boundary = True
            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "tool_use":
                        tid = str(blk.get("id") or "")
                        tname = str(blk.get("name") or "")
                        if tid and tname:
                            pending_tools[tid] = (tname, blk.get("input"))
            if stop_reason:
                last_assistant_stop_reason = stop_reason
            continue

    # If assistant finished with end_turn / stop_sequence / refusal and no pending tools,
    # close the turn after END_TURN_GRACE_S even if Stop hook didn't write turn_duration.
    if (
        turn_open
        and not pending_tools
        and last_assistant_stop_reason in ("end_turn", "stop_sequence", "refusal")
        and last_assistant_ts > 0
        and (now - last_assistant_ts) >= END_TURN_GRACE_S
    ):
        turn_open = False
        end_kind = "end_turn_nohook"

    pending_tool_name = ""
    ask_prompt: Optional[Dict[str, Any]] = None
    if turn_open and pending_tools:
        # Prefer AskUserQuestion / ExitPlanMode if any pending tool is interactive
        for _tid, (tname, tinp) in pending_tools.items():
            if tname in ASK_TOOLS:
                pending_tool_name = tname
                ask_prompt = _build_ask_prompt(tname, tinp)
                break
        if not pending_tool_name:
            # Otherwise take the most recently added pending tool
            last_tid = list(pending_tools.keys())[-1]
            pending_tool_name = pending_tools[last_tid][0]

    info = TurnInfo(
        open=turn_open,
        opened_at=opened_at,
        last_event_at=last_event_at,
        pending_tool=pending_tool_name,
        ask=ask_prompt,
        first_token_seen=first_token_seen,
        end_kind=end_kind,
        trigger_kind=trigger_kind,
    )
    return info, found_boundary


def parse_cc_turn(
    transcript_path: Optional[pathlib.Path],
    *,
    now: Optional[float] = None,
) -> TurnInfo:
    """Parse Claude Code JSONL with escalating tail windows + (mtime_ns, size) cache."""
    if not transcript_path or not transcript_path.is_file():
        return TurnInfo()
    cur_now = time.time() if now is None else now
    try:
        st = transcript_path.stat()
        key = str(transcript_path)
        sig_key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return TurnInfo()

    if now is None:
        with _TURN_CACHE_LOCK:
            cached = _TURN_CACHE.get(key)
            if cached and cached[0] == sig_key[0] and cached[1] == sig_key[1]:
                # Re-check end_turn grace expiry without re-reading file if already closed or still active
                info = cached[2]
                if not info.open or info.pending_tool or (cur_now - info.last_event_at) < END_TURN_GRACE_S:
                    return info

    info = TurnInfo()
    for win_bytes in TAIL_WINDOW_SIZES:
        objs, hit_bof = _read_tail_jsonl_objects(transcript_path, win_bytes)
        info, found = _parse_turn_from_objs(objs, now=cur_now)
        if found or hit_bof:
            break

    if now is None:
        with _TURN_CACHE_LOCK:
            if len(_TURN_CACHE) >= _TURN_CACHE_MAX:
                _TURN_CACHE.clear()
            _TURN_CACHE[key] = (sig_key[0], sig_key[1], info)
    return info


def needs_tui_tiebreak(sig: CCSignals) -> bool:
    """Return True only when JSONL + process/job signals alone are ambiguous (Decision Rule 7)."""
    if not sig.alive:
        return False
    if sig.turn.ask:
        return False
    if sig.proc_status == "idle":
        return False
    return sig.turn.open and sig.bg_tasks > 0 and (not sig.turn.first_token_seen)


def _running_label(turn: TurnInfo) -> str:
    if turn.pending_tool:
        return TOOL_LABELS.get(turn.pending_tool, f"执行 {turn.pending_tool}…")
    if turn.trigger_kind == "task_notification":
        return "处理后台结果…"
    if turn.trigger_kind == "compact":
        return "压缩上下文…"
    if not turn.first_token_seen:
        return "思考中…"
    return "运行中…"


def _bg_summary(bg_tasks: int, bg_fan: List[Dict[str, Any]]) -> str:
    if bg_fan:
        n_agents = sum(1 for x in bg_fan if x.get("kind") == "agent")
        n_shells = sum(1 for x in bg_fan if x.get("kind") == "shell")
        parts = []
        if n_agents:
            parts.append(f"{n_agents} 个子代理")
        if n_shells:
            parts.append(f"{n_shells} 个后台命令")
        if parts:
            return "后台运行: " + " + ".join(parts)
    if bg_tasks > 0:
        return f"{bg_tasks} 个后台任务运行中"
    return "后台任务运行中"


def decide(
    sig: CCSignals,
    *,
    now: Optional[float] = None,
    recent_send_ts: float = 0.0,
) -> CCVerdict:
    """Pure decision table mapping collected CCSignals -> CCVerdict."""
    cur_now = time.time() if now is None else now

    # 1. Process not alive
    if not sig.alive:
        return CCVerdict(
            state="offline",
            busy=False,
            label="",
            pending_prompt=None,
            ui_state="idle",
            ui_summary="",
            bg_tasks=0,
        )

    # 2. Structured interactive tool pending in JSONL (AskUserQuestion / ExitPlanMode)
    #    Prefer live TUI-parsed options when available (crucial for ExitPlanMode whose real
    #    TUI menu has 3-4 options, and for exact label fidelity).
    if sig.turn.ask:
        tui_pp = sig.tui.pending_prompt if (sig.tui and sig.tui.pending_prompt) else None
        chosen_pp = tui_pp if (tui_pp and tui_pp.get("options")) else sig.turn.ask
        return CCVerdict(
            state="prompt",
            busy=False,
            label="",
            pending_prompt=chosen_pp,
            ui_state="prompt",
            ui_summary=str(chosen_pp.get("title") or "等待确认"),
            bg_tasks=sig.bg_tasks,
        )

    # 3. TUI interactive prompt detected (non-bypass permission dialog etc.)
    if sig.tui and sig.tui.pending_prompt:
        return CCVerdict(
            state="prompt",
            busy=False,
            label="",
            pending_prompt=sig.tui.pending_prompt,
            ui_state="prompt",
            ui_summary=str(sig.tui.pending_prompt.get("title") or "等待确认"),
            bg_tasks=sig.bg_tasks,
        )

    # 4. Process explicitly reports idle -> nothing running (neither foreground nor background).
    #    If JSONL turn is still open without first token, user interrupted before first token -> draft left in input.
    if sig.proc_status == "idle":
        has_draft = bool(sig.turn.open and not sig.turn.first_token_seen) or bool(sig.tui and sig.tui.draft)
        return CCVerdict(
            state="idle",
            busy=False,
            label="",
            pending_prompt=None,
            ui_state="idle",
            ui_summary="",
            bg_tasks=0,
            has_draft=has_draft,
        )

    # 5. Foreground turn open and no background tasks -> definitely foreground running
    if sig.turn.open and sig.bg_tasks == 0:
        lbl = _running_label(sig.turn)
        return CCVerdict(
            state="running",
            busy=True,
            label=lbl,
            pending_prompt=None,
            ui_state="running",
            ui_summary=lbl.rstrip("…") or "运行中",
            bg_tasks=0,
        )

    # 6. Foreground turn open, background tasks present, and first assistant token already seen -> running
    if sig.turn.open and sig.bg_tasks > 0 and sig.turn.first_token_seen:
        lbl = _running_label(sig.turn)
        return CCVerdict(
            state="running",
            busy=True,
            label=lbl,
            pending_prompt=None,
            ui_state="running",
            ui_summary=lbl.rstrip("…") or "运行中",
            bg_tasks=sig.bg_tasks,
        )

    # 7. Foreground turn open, background tasks present, no first token yet -> tiebreak via TUI or short window
    if sig.turn.open and sig.bg_tasks > 0 and not sig.turn.first_token_seen:
        tui_busy = bool(sig.tui and sig.tui.fg_busy)
        tui_idle = bool(sig.tui and sig.tui.fg_explicit_idle)
        if tui_busy or (not tui_idle and sig.turn.opened_at > 0 and (cur_now - sig.turn.opened_at) < PRE_FIRST_TOKEN_FALLBACK_S):
            lbl = _running_label(sig.turn)
            return CCVerdict(
                state="running",
                busy=True,
                label=lbl,
                pending_prompt=None,
                ui_state="running",
                ui_summary=lbl.rstrip("…") or "运行中",
                bg_tasks=sig.bg_tasks,
            )
        return CCVerdict(
            state="waiting_bg",
            busy=False,
            label="",
            pending_prompt=None,
            ui_state="waiting_bg",
            ui_summary=_bg_summary(sig.bg_tasks, sig.bg_fan),
            bg_tasks=sig.bg_tasks,
            has_draft=True,
        )

    # 8. Foreground turn closed, but background tasks or background shell remain -> waiting_bg (hollow blue ring, queue unblocked)
    if (not sig.turn.open) and (sig.bg_tasks > 0 or sig.proc_status == "shell"):
        # Short grace window right after sending a message before JSONL flushes
        if recent_send_ts > 0 and (cur_now - recent_send_ts) < 6.0 and sig.turn.last_event_at <= (recent_send_ts + 0.2):
            return CCVerdict(
                state="running",
                busy=True,
                label="思考中…",
                pending_prompt=None,
                ui_state="running",
                ui_summary="思考中",
                bg_tasks=sig.bg_tasks,
            )
        return CCVerdict(
            state="waiting_bg",
            busy=False,
            label="",
            pending_prompt=None,
            ui_state="waiting_bg",
            ui_summary=_bg_summary(sig.bg_tasks, sig.bg_fan),
            bg_tasks=sig.bg_tasks,
        )

    # 9. Otherwise: short post-send grace window before JSONL writes user line, else idle
    if recent_send_ts > 0 and (cur_now - recent_send_ts) < 6.0 and sig.turn.last_event_at <= (recent_send_ts + 0.2):
        return CCVerdict(
            state="running",
            busy=True,
            label="思考中…",
            pending_prompt=None,
            ui_state="running",
            ui_summary="思考中",
            bg_tasks=0,
        )

    return CCVerdict(
        state="idle",
        busy=False,
        label="",
        pending_prompt=None,
        ui_state="idle",
        ui_summary="",
        bg_tasks=0,
    )


def inspect(
    conv_id: str,
    short_id: str,
    transcript_path: Optional[pathlib.Path],
    *,
    is_alive_hint: Optional[bool] = None,
    proc_status_hint: str = "",
    recent_send_ts: float = 0.0,
    tui_probe: Optional[Callable[[], TuiInfo]] = None,
    force_proc: bool = False,
    always_probe_tui: bool = False,
) -> CCVerdict:
    """Collect signals from files + optional TUI probe and return unified CCVerdict."""
    alive, proc_status, _pid = read_proc_session(conv_id, force=force_proc)
    if not alive and is_alive_hint:
        # Fallback if session file wasn't matched (e.g. non-standard id)
        alive = True
        proc_status = proc_status_hint.lower()

    bg_tasks, bg_fan, link_path = read_job_state(short_id or conv_id[:8])
    tpath = transcript_path
    if (not tpath or not tpath.is_file()) and link_path:
        lp = pathlib.Path(link_path)
        if lp.is_file():
            tpath = lp

    turn = parse_cc_turn(tpath) if alive else TurnInfo()
    sig = CCSignals(
        alive=alive,
        proc_status=proc_status,
        bg_tasks=bg_tasks,
        bg_fan=bg_fan,
        turn=turn,
        tui=None,
    )
    if tui_probe is not None and (always_probe_tui or needs_tui_tiebreak(sig)):
        try:
            tui_info = tui_probe()
            sig = dataclasses.replace(sig, tui=tui_info)
        except Exception:
            pass
    return decide(sig, recent_send_ts=recent_send_ts)


# ---------------------------------------------------------------------------
# Cross-process session lock + unified adaptive PTY delivery + JSONL verify
# ---------------------------------------------------------------------------

HUB_LOCKS_DIR = pathlib.Path.home() / ".agy-hub" / "locks"
_LOCAL_LOCK_DEPTH = threading.local()
_ANSI_STRIP_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-B]|[\x00-\x08\x0b-\x1f]")


@contextlib.contextmanager
def cc_session_lock(session_key: str, *, locks_dir: pathlib.Path = HUB_LOCKS_DIR) -> Iterator[None]:
    """Cross-process reentrant (per-thread) flock for serializing CC inspect/send/keys."""
    clean = re.sub(r"[^a-zA-Z0-9._-]", "_", str(session_key or "").strip())[:32]
    if not clean:
        yield
        return
    held: Dict[str, int] = getattr(_LOCAL_LOCK_DEPTH, "held", None)
    if held is None:
        held = {}
        _LOCAL_LOCK_DEPTH.held = held
    if held.get(clean, 0) > 0:
        held[clean] += 1
        try:
            yield
        finally:
            held[clean] -= 1
        return

    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / f"cc-{clean}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held[clean] = 1
        try:
            yield
        finally:
            held[clean] = 0
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _write_all(fd: int, data: bytes) -> None:
    """Write all bytes to a PTY fd, handling partial writes."""
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write to PTY")
        written += n


_ATTACH_WAKING_MARKERS = (b"Session is starting", b"Waking session")
_ATTACH_LIVE_MARKERS = (
    b"\x1b[?2004h",
    b"\x1b[2J",
    b"bypass permissions",
    b"shift+tab",
    b"Context ",
    b"Usage ",
)


def _is_attach_still_waking(seen: bytes) -> bool:
    """Return True if `claude attach` is still showing the pre-boot waking placeholder
    (`Waking session ...` / `Session is starting, showing its transcript until then`)
    and the live Ink TUI has not yet taken over the PTY."""
    wake_pos = max((seen.rfind(m) for m in _ATTACH_WAKING_MARKERS), default=-1)
    if wake_pos < 0:
        return False
    after = seen[wake_pos:]
    return not any(m in after for m in _ATTACH_LIVE_MARKERS)


def attach_send_bytes(
    bg_id: str,
    payload: bytes,
    *,
    trailing_enter: bool = False,
    payload_steps: Optional[List[Tuple[bytes, float]]] = None,
    quiet_s: float = 0.35,
    min_wait_s: float = 0.45,
    max_wait_s: float = 5.0,
    wake_max_wait_s: float = 14.0,
    wait_after: float = 0.5,
    log_dir: Optional[pathlib.Path] = None,
) -> Tuple[bool, str]:
    """Unified adaptive `claude attach` PTY sender with cross-process lock and full-write loop."""
    claude_bin = shutil.which("claude")
    if not claude_bin:
        return False, "claude CLI not found"
    if not bg_id:
        return False, "missing claude_bg_id"

    with cc_session_lock(bg_id[:8]):
        master_fd, slave_fd = pty.openpty()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
        except OSError:
            pass
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        env.pop("TMUX", None)
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            env.setdefault("IS_SANDBOX", "1")
        proc: Optional[subprocess.Popen[bytes]] = None
        seen = bytearray()
        try:
            proc = subprocess.Popen(
                [claude_bin, "attach", bg_id],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave_fd)
            slave_fd = -1

            def _drain(until: float) -> None:
                while time.time() < until:
                    r, _, _ = select.select([master_fd], [], [], 0.08)
                    if r:
                        try:
                            chunk = os.read(master_fd, 65536)
                        except OSError:
                            return
                        if not chunk:
                            return
                        if len(seen) < 131072:
                            seen.extend(chunk)

            t0 = time.time()
            last_out = 0.0
            saw_waking = False
            while True:
                elapsed = time.time() - t0
                still_waking = _is_attach_still_waking(seen)
                if still_waking:
                    saw_waking = True
                limit = max(max_wait_s, wake_max_wait_s) if (saw_waking or still_waking) else max_wait_s
                if elapsed >= limit:
                    break
                if proc.poll() is not None:
                    return False, "claude attach exited early"
                r, _, _ = select.select([master_fd], [], [], 0.08)
                if r:
                    try:
                        chunk = os.read(master_fd, 65536)
                    except OSError:
                        break
                    if chunk:
                        if len(seen) < 262144:
                            seen.extend(chunk)
                        last_out = time.time()
                elif still_waking:
                    # Do NOT send while `Session is starting` is still up; wait for the live TUI to take over
                    continue
                elif last_out and (time.time() - last_out) >= quiet_s and elapsed >= min_wait_s:
                    break
                elif (not last_out) and elapsed >= min_wait_s:
                    break

            t_ready = time.time() - t0
            if payload_steps:
                for step_bytes, pause_s in payload_steps:
                    if step_bytes:
                        _write_all(master_fd, step_bytes)
                    if pause_s > 0:
                        _drain(time.time() + pause_s)
            else:
                _write_all(master_fd, payload)
                if trailing_enter:
                    _drain(time.time() + 0.28)
                    _write_all(master_fd, b"\r")
            _drain(time.time() + wait_after)

            if log_dir is not None:
                try:
                    plain = _ANSI_STRIP_RE.sub("", seen.decode("utf-8", "replace"))
                    log_dir.mkdir(parents=True, exist_ok=True)
                    (log_dir / "attach-last.log").write_text(
                        f"{time.strftime('%F %T')} bg={bg_id} ready_after={t_ready:.2f}s waking={int(saw_waking)} still_waking={int(_is_attach_still_waking(seen))} bytes={len(seen)}\n{plain[-4000:]}\n",
                        encoding="utf-8",
                    )
                except OSError:
                    pass
            return True, ""
        except Exception as e:
            return False, str(e)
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
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass


def _norm_delivery_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _jsonl_contains_delivery(objs: List[Dict[str, Any]], needle: str, min_ts: float) -> bool:
    for obj in reversed(objs):
        ts = _parse_iso_ts(obj.get("timestamp"))
        if ts > 0 and ts < min_ts:
            continue
        otype = str(obj.get("type") or "")
        if otype == "user":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = msg.get("content")
            if isinstance(content, str):
                if needle in _norm_delivery_text(content):
                    return True
            elif isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "text":
                        if needle in _norm_delivery_text(str(blk.get("text") or "")):
                            return True
        elif otype == "queue-operation":
            if str(obj.get("operation") or "") == "enqueue":
                if needle in _norm_delivery_text(str(obj.get("content") or "")):
                    return True
        elif otype == "attachment":
            att = obj.get("attachment") if isinstance(obj.get("attachment"), dict) else {}
            if str(att.get("type") or "") == "queued_command":
                if needle in _norm_delivery_text(str(att.get("prompt") or att.get("content") or "")):
                    return True
    return False


def verify_jsonl_delivery(
    transcript_path: Optional[pathlib.Path],
    text: str,
    sent_at: float,
    *,
    timeout_s: float = 4.5,
    poll_interval: float = 0.25,
) -> bool:
    """Confirm that a plain message appeared in CC JSONL (user / enqueue / queued_command)."""
    norm = _norm_delivery_text(text)
    if not norm or norm.startswith("/") or norm.startswith("!"):
        return True
    if not transcript_path or not transcript_path.is_file():
        return True
    needle = norm[:32]
    min_ts = sent_at - 2.0
    deadline = time.time() + max(0.0, timeout_s)
    while True:
        objs, _ = _read_tail_jsonl_objects(transcript_path, 65536)
        if _jsonl_contains_delivery(objs, needle, min_ts):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(poll_interval)
