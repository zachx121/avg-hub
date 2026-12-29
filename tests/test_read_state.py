import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agy_hub import web


class TestSessionReadState(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._path = Path(self._tmp.name) / "session-read-state.json"
        self._patch = mock.patch.object(web, "_READ_STATE_PATH", self._path)
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_cold_start_baseline_and_organic_unread(self) -> None:
        rs = web._load_read_state()
        baseline = rs["baseline_ts"]
        self.assertTrue(self._path.is_file())

        # Historical sessions before baseline are NOT unread
        unread_old, manual_old, _, muted_old = web._compute_session_unread(
            {"conv_id": "old-1", "updated_at": baseline - 60.0}, rs
        )
        self.assertFalse(unread_old)
        self.assertFalse(manual_old)
        self.assertFalse(muted_old)

        # New activity after baseline becomes unread
        unread_new, manual_new, _, _ = web._compute_session_unread(
            {"conv_id": "new-1", "updated_at": baseline + 5.0}, rs
        )
        self.assertTrue(unread_new)
        self.assertFalse(manual_new)

        # Marking read clears unread and advances watermark
        web._set_session_read_state("new-1", unread=False, read_at=baseline + 10.0)
        rs2 = web._load_read_state()
        unread_after, _, _, _ = web._compute_session_unread(
            {"conv_id": "new-1", "updated_at": baseline + 5.0}, rs2
        )
        self.assertFalse(unread_after)

        # Further newer message makes it unread again
        unread_again, _, _, _ = web._compute_session_unread(
            {"conv_id": "new-1", "updated_at": time.time() + 15.0}, rs2
        )
        self.assertTrue(unread_again)

    def test_manual_unread_and_remote_session_id(self) -> None:
        rs = web._load_read_state()
        baseline = rs["baseline_ts"]

        # Manual unread works for both local and remote node-prefixed session IDs
        res = web._set_session_read_state("mbp:abc123", unread=True)
        self.assertTrue(res["unread"])
        self.assertTrue(res["manual_unread"])

        rs2 = web._load_read_state()
        unread, manual, _, _ = web._compute_session_unread(
            {"conv_id": "mbp:abc123", "updated_at": baseline - 100.0}, rs2
        )
        self.assertTrue(unread)
        self.assertTrue(manual)

        # Reading clears manual_unread
        res2 = web._set_session_read_state("mbp:abc123", unread=False)
        self.assertFalse(res2["unread"])
        self.assertFalse(res2["manual_unread"])

        # Pending placeholder sessions are never marked unread
        u_pend, _, _, _ = web._compute_session_unread(
            {"conv_id": "pending-@9", "updated_at": time.time() + 99.0}, rs2
        )
        self.assertFalse(u_pend)

    def test_running_session_suppresses_auto_unread_but_keeps_manual(self) -> None:
        rs = web._load_read_state()
        baseline = rs["baseline_ts"]

        # While actively working, updated_at ticks must not trigger automatic unread
        u_run, _, _, _ = web._compute_session_unread(
            {"conv_id": "work-1", "updated_at": baseline + 30.0, "ui_state": "running"}, rs
        )
        self.assertFalse(u_run)

        # Once finished (idle) or needing attention (prompt), unread appears
        u_done, _, _, _ = web._compute_session_unread(
            {"conv_id": "work-1", "updated_at": baseline + 30.0, "ui_state": "idle"}, rs
        )
        self.assertTrue(u_done)
        u_prompt, _, _, _ = web._compute_session_unread(
            {"conv_id": "work-1", "updated_at": baseline + 30.0, "ui_state": "prompt"}, rs
        )
        self.assertTrue(u_prompt)

        # Explicit manual unread still shows even if session is running
        web._set_session_read_state("work-1", unread=True)
        rs2 = web._load_read_state()
        u_man, m_man, _, _ = web._compute_session_unread(
            {"conv_id": "work-1", "updated_at": baseline + 30.0, "ui_state": "running"}, rs2
        )
        self.assertTrue(u_man)
        self.assertTrue(m_man)

    def test_resident_default_mute_and_mute_overrides_unread(self) -> None:
        rs = web._load_read_state()
        baseline = rs["baseline_ts"]

        # Resident messenger bots are muted by default -> never show unread
        u_bot, m_bot, _, muted_bot = web._compute_session_unread(
            {"conv_id": "bot-1", "is_resident": True, "updated_at": baseline + 60.0, "ui_state": "idle"}, rs
        )
        self.assertFalse(u_bot)
        self.assertFalse(m_bot)
        self.assertTrue(muted_bot)

        # Even attempting manual unread on a default-muted resident bot is suppressed by mute priority
        res_bot = web._set_session_read_state("bot-1", unread=True, is_resident=True)
        self.assertFalse(res_bot["unread"])
        self.assertTrue(res_bot["muted"])

        # Explicitly unmuting a resident bot allows unread on subsequent new messages
        web._set_session_read_state("bot-1", muted=False, is_resident=True)
        rs_un = web._load_read_state()
        u_bot_after, _, _, muted_bot_after = web._compute_session_unread(
            {"conv_id": "bot-1", "is_resident": True, "updated_at": time.time() + 30.0, "ui_state": "idle"}, rs_un
        )
        self.assertTrue(u_bot_after)
        self.assertFalse(muted_bot_after)

        # Normal session: manual unread -> mute overrides & clears unread
        web._set_session_read_state("norm-1", unread=True)
        rs_u = web._load_read_state()
        u1, m1, _, mu1 = web._compute_session_unread(
            {"conv_id": "norm-1", "updated_at": baseline + 50.0}, rs_u
        )
        self.assertTrue(u1)
        self.assertTrue(m1)
        self.assertFalse(mu1)

        res_m = web._set_session_read_state("norm-1", muted=True)
        self.assertTrue(res_m["muted"])
        self.assertFalse(res_m["unread"])
        rs_m = web._load_read_state()
        u2, m2, _, mu2 = web._compute_session_unread(
            {"conv_id": "norm-1", "updated_at": time.time() + 100.0}, rs_m
        )
        self.assertFalse(u2)
        self.assertFalse(m2)
        self.assertTrue(mu2)
        # Trying to mark unread while muted stays suppressed
        res_try = web._set_session_read_state("norm-1", unread=True)
        self.assertFalse(res_try["unread"])
        self.assertTrue(res_try["muted"])

    def test_compact_events_ignored_for_unread_across_engines(self) -> None:
        import json
        from types import SimpleNamespace

        rs = web._load_read_state()
        baseline = rs["baseline_ts"]

        # content_updated_at takes precedence over updated_at so compact mtime bumps do not create unread
        u_compact, _, _, _ = web._compute_session_unread(
            {
                "conv_id": "cmp-1",
                "updated_at": baseline + 120.0,
                "content_updated_at": baseline - 60.0,
                "ui_state": "idle",
            },
            rs,
        )
        self.assertFalse(u_compact)

        # Existing real unread is preserved even after a compact bump
        u_real, _, _, _ = web._compute_session_unread(
            {
                "conv_id": "cmp-2",
                "updated_at": baseline + 120.0,
                "content_updated_at": baseline + 10.0,
                "ui_state": "idle",
            },
            rs,
        )
        self.assertTrue(u_real)

        # 1. AGY transcript: USER_INPUT(/compact) + CHECKPOINT must not advance content_ts past PLANNER_RESPONSE
        agy_path = Path(self._tmp.name) / "agy.jsonl"
        agy_lines = [
            json.dumps({"type": "USER_INPUT", "created_at": "2026-12-29T04:00:00Z", "content": "你好"}),
            json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-29T04:00:10Z", "model": "gemini", "input_tokens": 50000}),
            json.dumps({"type": "USER_INPUT", "created_at": "2026-12-29T05:10:00Z", "content": "<USER_REQUEST> /compact </USER_REQUEST>"}),
            json.dumps({"type": "CHECKPOINT", "created_at": "2026-12-29T05:10:05Z", "output_tokens": 3000}),
        ]
        agy_path.write_text("\n".join(agy_lines) + "\n", encoding="utf-8")
        conv_agy = SimpleNamespace(conv_id="agy-cmp", engine="agy", resident_info=None)
        with mock.patch.object(web, "_conv_transcript_path", return_value=agy_path):
            snip, _, _, content_ts = web._tail_latest_snippet_and_mtime(conv_agy)
        self.assertEqual(snip, "你好")
        self.assertAlmostEqual(content_ts, web._statusline.parse_iso_timestamp("2026-12-29T04:00:10Z"), places=1)

        # 2. Claude transcript: compact_boundary + attachments + isCompactSummary + /compact user cmd ignored
        cc_path = Path(self._tmp.name) / "cc.jsonl"
        cc_lines = [
            json.dumps({"type": "user", "timestamp": "2026-12-29T04:00:00Z", "message": {"role": "user", "content": "修一下 bug"}}),
            json.dumps({"type": "assistant", "timestamp": "2026-12-29T04:00:15Z", "message": {"role": "assistant", "model": "claude-sonnet", "usage": {"input_tokens": 40000}}}),
            json.dumps({"type": "user", "timestamp": "2026-12-29T05:10:00Z", "message": {"role": "user", "content": "<command-name>/compact</command-name>"}}),
            json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-29T05:10:05Z", "compactMetadata": {"postTokens": 12000}}),
            json.dumps({"type": "user", "isCompactSummary": True, "timestamp": "2026-12-29T05:10:06Z", "message": {"role": "user", "content": "summary"}}),
            json.dumps({"type": "attachment", "timestamp": "2026-12-29T05:10:07Z", "attachment": {"type": "session_context"}}),
        ]
        cc_path.write_text("\n".join(cc_lines) + "\n", encoding="utf-8")
        _, eff_mtime, _, cc_content_ts = web._tail_claude_snippet_and_mtime(cc_path)
        self.assertAlmostEqual(eff_mtime, web._statusline.parse_iso_timestamp("2026-12-29T05:10:07Z"), places=1)
        self.assertAlmostEqual(cc_content_ts, web._statusline.parse_iso_timestamp("2026-12-29T04:00:15Z"), places=1)

        # 3. Codex transcript: /compact + context_compacted + compacted + token_count ignored
        cdx_path = Path(self._tmp.name) / "cdx.jsonl"
        cdx_lines = [
            json.dumps({"type": "response_item", "timestamp": "2026-12-29T04:00:00Z", "payload": {"type": "message", "role": "user", "content": [{"text": "跑一下单测"}]}}),
            json.dumps({"type": "response_item", "timestamp": "2026-12-29T04:00:20Z", "payload": {"type": "message", "role": "assistant", "content": [{"text": "全部通过"}]}}),
            json.dumps({"type": "response_item", "timestamp": "2026-12-29T05:10:00Z", "payload": {"type": "message", "role": "user", "content": [{"text": "/compact"}]}}),
            json.dumps({"type": "compacted", "timestamp": "2026-12-29T05:10:03Z", "payload": {"message": "summary"}}),
            json.dumps({"type": "event_msg", "timestamp": "2026-12-29T05:10:04Z", "payload": {"type": "context_compacted"}}),
            json.dumps({"type": "event_msg", "timestamp": "2026-12-29T05:10:05Z", "payload": {"type": "token_count", "info": {"model_context_window": 200000, "last_token_usage": {"input_tokens": 18000}}}}),
        ]
        cdx_path.write_text("\n".join(cdx_lines) + "\n", encoding="utf-8")
        conv_cdx = SimpleNamespace(conv_id="cdx-cmp", engine="codex", resident_info=None)
        with mock.patch.object(web, "_conv_transcript_path", return_value=cdx_path):
            cdx_snip, _, _, cdx_content_ts = web._tail_latest_snippet_and_mtime(conv_cdx)
        self.assertEqual(cdx_snip, "跑一下单测")
        self.assertAlmostEqual(cdx_content_ts, web._statusline.parse_iso_timestamp("2026-12-29T04:00:20Z"), places=1)


if __name__ == "__main__":
    unittest.main()
