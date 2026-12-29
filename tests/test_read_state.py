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
        unread_old, manual_old, _ = web._compute_session_unread(
            {"conv_id": "old-1", "updated_at": baseline - 60.0}, rs
        )
        self.assertFalse(unread_old)
        self.assertFalse(manual_old)

        # New activity after baseline becomes unread
        unread_new, manual_new, _ = web._compute_session_unread(
            {"conv_id": "new-1", "updated_at": baseline + 5.0}, rs
        )
        self.assertTrue(unread_new)
        self.assertFalse(manual_new)

        # Marking read clears unread and advances watermark
        web._set_session_read_state("new-1", unread=False, read_at=baseline + 10.0)
        rs2 = web._load_read_state()
        unread_after, _, _ = web._compute_session_unread(
            {"conv_id": "new-1", "updated_at": baseline + 5.0}, rs2
        )
        self.assertFalse(unread_after)

        # Further newer message makes it unread again
        unread_again, _, _ = web._compute_session_unread(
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
        unread, manual, _ = web._compute_session_unread(
            {"conv_id": "mbp:abc123", "updated_at": baseline - 100.0}, rs2
        )
        self.assertTrue(unread)
        self.assertTrue(manual)

        # Reading clears manual_unread
        res2 = web._set_session_read_state("mbp:abc123", unread=False)
        self.assertFalse(res2["unread"])
        self.assertFalse(res2["manual_unread"])

        # Pending placeholder sessions are never marked unread
        u_pend, _, _ = web._compute_session_unread(
            {"conv_id": "pending-@9", "updated_at": time.time() + 99.0}, rs2
        )
        self.assertFalse(u_pend)

    def test_running_session_suppresses_auto_unread_but_keeps_manual(self) -> None:
        rs = web._load_read_state()
        baseline = rs["baseline_ts"]

        # While actively working, updated_at ticks must not trigger automatic unread
        u_run, _, _ = web._compute_session_unread(
            {"conv_id": "work-1", "updated_at": baseline + 30.0, "ui_state": "running"}, rs
        )
        self.assertFalse(u_run)

        # Once finished (idle) or needing attention (prompt), unread appears
        u_done, _, _ = web._compute_session_unread(
            {"conv_id": "work-1", "updated_at": baseline + 30.0, "ui_state": "idle"}, rs
        )
        self.assertTrue(u_done)
        u_prompt, _, _ = web._compute_session_unread(
            {"conv_id": "work-1", "updated_at": baseline + 30.0, "ui_state": "prompt"}, rs
        )
        self.assertTrue(u_prompt)

        # Explicit manual unread still shows even if session is running
        web._set_session_read_state("work-1", unread=True)
        rs2 = web._load_read_state()
        u_man, m_man, _ = web._compute_session_unread(
            {"conv_id": "work-1", "updated_at": baseline + 30.0, "ui_state": "running"}, rs2
        )
        self.assertTrue(u_man)
        self.assertTrue(m_man)


if __name__ == "__main__":
    unittest.main()
