"""Unit tests for agy_hub.cc_state decision table and JSONL turn parser."""

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from agy_hub import cc_state


def _write_jsonl(rows):
    tf = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
    for r in rows:
        tf.write(json.dumps(r, ensure_ascii=False) + "\n")
    tf.close()
    return pathlib.Path(tf.name)


class TestCCStateMachine(unittest.TestCase):
    def test_case_b_bg_subagent_with_closed_turn_is_waiting_bg(self):
        """案例 B: 回合已关闭 (turn_duration), proc=busy, bg=2 -> waiting_bg (busy=False)."""
        p = _write_jsonl([
            {"type": "user", "timestamp": "2026-12-17T05:45:00Z", "message": {"role": "user", "content": "排查方案"}},
            {"type": "assistant", "timestamp": "2026-12-17T05:46:20Z", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "好了"}]}},
            {"type": "system", "subtype": "turn_duration", "timestamp": "2026-12-17T05:46:23Z", "durationMs": 83000},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797486400.0)
            self.assertFalse(turn.open)
            self.assertEqual(turn.end_kind, "turn_duration")
            sig = cc_state.CCSignals(
                alive=True,
                proc_status="busy",
                bg_tasks=2,
                bg_fan=[
                    {"id": "a1", "kind": "agent", "label": "feat2"},
                    {"id": "a2", "kind": "agent", "label": "m_post"},
                ],
                turn=turn,
            )
            v = cc_state.decide(sig, now=1797486400.0)
            self.assertEqual(v.state, "waiting_bg")
            self.assertFalse(v.busy)
            self.assertEqual(v.ui_state, "waiting_bg")
            self.assertIn("2 个子代理", v.ui_summary)
        finally:
            p.unlink(missing_ok=True)

    def test_case_a_interrupted_before_first_token_proc_idle(self):
        """案例 A: 回合 open, 无首 token, proc=idle -> idle + has_draft=True."""
        p = _write_jsonl([
            {"type": "user", "timestamp": "2026-12-17T05:24:27Z", "message": {"role": "user", "content": "什么叫评测用的 OCR"}},
            {"type": "api-request", "timestamp": "2026-12-17T05:24:27.350Z", "querySource": "repl_main_thread"},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797485360.0)
            self.assertTrue(turn.open)
            self.assertFalse(turn.first_token_seen)
            sig = cc_state.CCSignals(alive=True, proc_status="idle", bg_tasks=0, bg_fan=[], turn=turn)
            v = cc_state.decide(sig, now=1797485360.0)
            self.assertEqual(v.state, "idle")
            self.assertFalse(v.busy)
            self.assertTrue(v.has_draft)
        finally:
            p.unlink(missing_ok=True)

    def test_case_a_variant_with_bg_tasks_uses_tui_tiebreak(self):
        """案例 A 变体: 无首 token 但 bg_tasks>0 (proc=busy) -> 由 TUI 裁决."""
        turn = cc_state.TurnInfo(open=True, opened_at=1000.0, last_event_at=1000.0, first_token_seen=False)
        sig_idle = cc_state.CCSignals(
            alive=True, proc_status="busy", bg_tasks=1, bg_fan=[], turn=turn,
            tui=cc_state.TuiInfo(fg_busy=False, fg_explicit_idle=True, draft="未提交草稿"),
        )
        self.assertTrue(cc_state.needs_tui_tiebreak(sig_idle))
        v_idle = cc_state.decide(sig_idle, now=1040.0)
        self.assertEqual(v_idle.state, "waiting_bg")
        self.assertFalse(v_idle.busy)
        self.assertTrue(v_idle.has_draft)

        sig_busy = cc_state.CCSignals(
            alive=True, proc_status="busy", bg_tasks=1, bg_fan=[], turn=turn,
            tui=cc_state.TuiInfo(fg_busy=True, fg_explicit_idle=False),
        )
        v_busy = cc_state.decide(sig_busy, now=1040.0)
        self.assertEqual(v_busy.state, "running")
        self.assertTrue(v_busy.busy)

    def test_pending_bash_tool_is_running(self):
        p = _write_jsonl([
            {"type": "user", "timestamp": "2026-12-17T05:00:00Z", "message": {"role": "user", "content": "跑脚本"}},
            {"type": "assistant", "timestamp": "2026-12-17T05:00:05Z", "message": {
                "role": "assistant", "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "ls"}}],
            }},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797483610.0)
            self.assertTrue(turn.open)
            self.assertEqual(turn.pending_tool, "Bash")
            v = cc_state.decide(cc_state.CCSignals(alive=True, proc_status="busy", bg_tasks=0, bg_fan=[], turn=turn))
            self.assertEqual(v.state, "running")
            self.assertEqual(v.label, "执行命令…")
        finally:
            p.unlink(missing_ok=True)

    def test_sync_agent_vs_async_bg_agent(self):
        p = _write_jsonl([
            {"type": "user", "timestamp": "2026-12-17T05:00:00Z", "message": {"role": "user", "content": "起子代理"}},
            {"type": "assistant", "timestamp": "2026-12-17T05:00:02Z", "message": {
                "role": "assistant", "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "tu_ag", "name": "Agent", "input": {"run_in_background": True}}],
            }},
            {"type": "user", "timestamp": "2026-12-17T05:00:03Z", "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_ag", "content": "Async agent launched"}],
            }},
            {"type": "assistant", "timestamp": "2026-12-17T05:00:06Z", "message": {
                "role": "assistant", "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "已在后台启动"}],
            }},
            {"type": "system", "subtype": "turn_duration", "timestamp": "2026-12-17T05:00:06.5Z"},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797483610.0)
            self.assertFalse(turn.open)
            self.assertEqual(turn.pending_tool, "")
            v = cc_state.decide(cc_state.CCSignals(alive=True, proc_status="busy", bg_tasks=1, bg_fan=[], turn=turn))
            self.assertEqual(v.state, "waiting_bg")
            self.assertFalse(v.busy)
        finally:
            p.unlink(missing_ok=True)

    def test_task_notification_starts_new_foreground_turn(self):
        p = _write_jsonl([
            {"type": "system", "subtype": "turn_duration", "timestamp": "2026-12-17T05:00:00Z"},
            {"type": "user", "timestamp": "2026-12-17T05:01:00Z", "message": {"role": "user", "content": "<task-notification>done</task-notification>"}},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797483665.0)
            self.assertTrue(turn.open)
            self.assertEqual(turn.trigger_kind, "task_notification")
            v = cc_state.decide(cc_state.CCSignals(alive=True, proc_status="busy", bg_tasks=0, bg_fan=[], turn=turn), now=1797483665.0)
            self.assertEqual(v.state, "running")
            self.assertEqual(v.label, "处理后台结果…")
        finally:
            p.unlink(missing_ok=True)

    def test_stream_interrupted_closes_turn(self):
        p = _write_jsonl([
            {"type": "user", "timestamp": "2026-12-17T05:00:00Z", "message": {"role": "user", "content": "分析"}},
            {"type": "assistant", "timestamp": "2026-12-17T05:00:04Z", "message": {"role": "assistant", "stop_reason": None, "content": [{"type": "text", "text": "正在"}]}},
            {"type": "user", "timestamp": "2026-12-17T05:00:06Z", "message": {"role": "user", "content": "[Request interrupted by user]"}},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797483610.0)
            self.assertFalse(turn.open)
            self.assertEqual(turn.end_kind, "interrupted")
            v = cc_state.decide(cc_state.CCSignals(alive=True, proc_status="idle", bg_tasks=0, bg_fan=[], turn=turn))
            self.assertEqual(v.state, "idle")
            self.assertFalse(v.busy)
        finally:
            p.unlink(missing_ok=True)

    def test_end_turn_without_turn_duration_closes_after_grace(self):
        ts_end = 1797483600.0
        p = _write_jsonl([
            {"type": "user", "timestamp": ts_end - 5, "message": {"role": "user", "content": "hi"}},
            {"type": "assistant", "timestamp": ts_end, "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "hello"}]}},
        ])
        try:
            t_early = cc_state.parse_cc_turn(p, now=ts_end + 6.0)
            self.assertTrue(t_early.open)
            t_late = cc_state.parse_cc_turn(p, now=ts_end + 20.0)
            self.assertFalse(t_late.open)
            self.assertEqual(t_late.end_kind, "end_turn_nohook")
        finally:
            p.unlink(missing_ok=True)

    def test_ask_user_question_becomes_prompt(self):
        p = _write_jsonl([
            {"type": "user", "timestamp": "2026-12-17T05:00:00Z", "message": {"role": "user", "content": "帮我选"}},
            {"type": "assistant", "timestamp": "2026-12-17T05:00:05Z", "message": {
                "role": "assistant", "stop_reason": "tool_use",
                "content": [{
                    "type": "tool_use", "id": "tu_q", "name": "AskUserQuestion",
                    "input": {"questions": [{"question": "选择方案?", "options": [{"label": "方案 A"}, {"label": "方案 B"}]}]},
                }],
            }},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797483610.0)
            self.assertIsNotNone(turn.ask)
            v = cc_state.decide(cc_state.CCSignals(alive=True, proc_status="busy", bg_tasks=0, bg_fan=[], turn=turn))
            self.assertEqual(v.state, "prompt")
            self.assertFalse(v.busy)
            self.assertEqual(v.ui_state, "prompt")
            self.assertEqual(v.pending_prompt["title"], "选择方案?")
            self.assertEqual(len(v.pending_prompt["options"]), 3)
        finally:
            p.unlink(missing_ok=True)

    def test_compact_boundary_is_idle(self):
        p = _write_jsonl([
            {"type": "system", "subtype": "local_command", "timestamp": "2026-12-17T05:00:00Z", "content": "<command-name>/compact</command-name>"},
            {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-17T05:00:08Z"},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797483615.0)
            self.assertFalse(turn.open)
            self.assertEqual(turn.end_kind, "compact")
        finally:
            p.unlink(missing_ok=True)

    def test_large_tool_result_escalates_window(self):
        huge = "x" * 120000
        p = _write_jsonl([
            {"type": "user", "timestamp": "2026-12-17T05:00:00Z", "message": {"role": "user", "content": "查日志"}},
            {"type": "assistant", "timestamp": "2026-12-17T05:00:02Z", "message": {
                "role": "assistant", "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "tu_big", "name": "Bash", "input": {}}],
            }},
            {"type": "user", "timestamp": "2026-12-17T05:00:05Z", "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_big", "content": huge}],
            }},
        ])
        try:
            turn = cc_state.parse_cc_turn(p, now=1797483610.0)
            self.assertTrue(turn.open)
            self.assertEqual(turn.pending_tool, "")
        finally:
            p.unlink(missing_ok=True)

    def test_proc_shell_with_closed_turn_is_waiting_bg(self):
        turn = cc_state.TurnInfo(open=False, end_kind="turn_duration")
        v = cc_state.decide(cc_state.CCSignals(alive=True, proc_status="shell", bg_tasks=0, bg_fan=[], turn=turn))
        self.assertEqual(v.state, "waiting_bg")
        self.assertFalse(v.busy)

    def test_offline_process(self):
        v = cc_state.decide(cc_state.CCSignals(alive=False, proc_status="", bg_tasks=0, bg_fan=[], turn=cc_state.TurnInfo()))
        self.assertEqual(v.state, "offline")
        self.assertFalse(v.busy)
        self.assertEqual(v.ui_state, "idle")

    def test_reentrant_session_lock(self):
        with tempfile.TemporaryDirectory() as td:
            locks_dir = pathlib.Path(td)
            with cc_state.cc_session_lock("371cb2f9", locks_dir=locks_dir):
                with cc_state.cc_session_lock("371cb2f9", locks_dir=locks_dir):
                    self.assertTrue((locks_dir / "cc-371cb2f9.lock").is_file())

    def test_verify_jsonl_delivery_user_and_enqueue_and_timeout(self):
        now = 1797488000.0
        p = _write_jsonl([
            {"type": "user", "timestamp": now - 100.0, "message": {"role": "user", "content": "旧消息"}},
            {"type": "queue-operation", "operation": "enqueue", "timestamp": now + 0.5, "content": "这是排队吸收的新消息内容"},
            {"type": "user", "timestamp": now + 1.0, "message": {"role": "user", "content": "第一段\n\n第二段合并消息"}},
        ])
        try:
            self.assertTrue(cc_state.verify_jsonl_delivery(p, "这是排队吸收的新消息内容", now, timeout_s=0.1))
            self.assertTrue(cc_state.verify_jsonl_delivery(p, "第一段\n\n第二段合并消息", now, timeout_s=0.1))
            # Old message before sent_at should not match
            self.assertFalse(cc_state.verify_jsonl_delivery(p, "旧消息", now, timeout_s=0.05, poll_interval=0.02))
            # Missing message should return False
            self.assertFalse(cc_state.verify_jsonl_delivery(p, "从未落盘的消息", now, timeout_s=0.05, poll_interval=0.02))
            # Slash command skips JSONL delivery check
            self.assertTrue(cc_state.verify_jsonl_delivery(p, "/compact", now, timeout_s=0.05))
        finally:
            p.unlink(missing_ok=True)

    def test_attach_waking_detection(self):
        """休眠 CC 会话 attach 处于 Waking / Session is starting 时必须等待 live TUI 接管."""
        awake = b"\x1b[2J\x1b[?2004h\n> \nbypass permissions on (shift+tab to cycle)\n"
        self.assertFalse(cc_state._is_attach_still_waking(awake))

        waking_only = (
            b"Waking session 371cb2f9...\n  Attaching...\n"
            b"  Session is starting, showing its transcript until then - ctrl+z to detach"
        )
        self.assertTrue(cc_state._is_attach_still_waking(waking_only))

        woke_with_bp = waking_only + b"\x1b[?2004h> "
        self.assertFalse(cc_state._is_attach_still_waking(woke_with_bp))

        woke_with_bar = waking_only + b"\nContext 51%\nbypass permissions on (shift+tab to cycle)"
        self.assertFalse(cc_state._is_attach_still_waking(woke_with_bar))


if __name__ == "__main__":
    unittest.main()
