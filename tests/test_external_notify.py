import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_hub import hub, web


class TestExternalNotify(unittest.TestCase):
    def test_format_and_classify_roundtrip(self):
        msg = hub.format_external_notify_message("v3.4 回溯失败", "日期 2026-12-01 inst=123 failed")
        self.assertTrue(msg.startswith("【外部通知 · v3.4 回溯失败】"))
        self.assertIn(hub.EXT_NOTIFY_AGENT_HINT, msg)

        parsed = web._classify_external_notify(msg)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["title"], "v3.4 回溯失败")
        self.assertEqual(parsed["body"], "日期 2026-12-01 inst=123 failed")
        self.assertFalse(parsed["offline"])

    def test_classify_without_title(self):
        msg = hub.format_external_notify_message("", "单行通知内容")
        parsed = web._classify_external_notify(msg)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["title"], "外部通知")
        self.assertEqual(parsed["body"], "单行通知内容")

    def test_is_external_caller_rules(self):
        idle_conv = hub.Conversation(
            conv_id="conv-aaa",
            title="t",
            summary="",
            workspace="/tmp",
            workspace_short="tmp",
            step_count=1,
            status="CASCADE_RUN_STATUS_IDLE",
            last_modified="",
        )
        run_conv = hub.Conversation(
            conv_id="conv-aaa",
            title="t",
            summary="",
            workspace="/tmp",
            workspace_short="tmp",
            step_count=1,
            status="CASCADE_RUN_STATUS_RUNNING",
            last_modified="",
        )

        # 1. Caller conv differs from target -> external
        with mock.patch.object(hub, "_detect_caller_conv_id", return_value="conv-bbb"):
            is_ext, reason = hub._is_external_notify_caller("conv-aaa", run_conv)
            self.assertTrue(is_ext)
            self.assertEqual(reason, "caller_mismatch")

        # 2. Same env conv_id (e.g. setsid -f inherited), but detached from agent process tree -> external
        with mock.patch.object(hub, "_detect_caller_conv_id", return_value="conv-aaa"), \
             mock.patch.object(hub, "_has_agent_ancestor", return_value=False):
            is_ext, reason = hub._is_external_notify_caller("conv-aaa", run_conv)
            self.assertTrue(is_ext)
            self.assertEqual(reason, "detached_process")

        # 3. Same env + agent ancestor, but target conversation is IDLE -> external
        with mock.patch.object(hub, "_detect_caller_conv_id", return_value="conv-aaa"), \
             mock.patch.object(hub, "_has_agent_ancestor", return_value=True):
            is_ext, reason = hub._is_external_notify_caller("conv-aaa", idle_conv)
            self.assertTrue(is_ext)
            self.assertEqual(reason, "target_not_running")

        # 4. Same env + agent ancestor + target RUNNING -> self active turn (do not echo)
        with mock.patch.object(hub, "_detect_caller_conv_id", return_value="conv-aaa"), \
             mock.patch.object(hub, "_has_agent_ancestor", return_value=True), \
             mock.patch.dict("os.environ", {"ANTIGRAVITY_SOURCE_METADATA": ""}, clear=False):
            is_ext, reason = hub._is_external_notify_caller("conv-aaa", run_conv)
            self.assertFalse(is_ext)
            self.assertEqual(reason, "self_active_turn")

    def test_offline_notify_persist_and_merge_in_filter(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(hub, "HUB_DATA_DIR", Path(td)), \
                 mock.patch.object(hub, "get_spawned_by", return_value=""):
                hub.record_offline_external_notify(
                    "conv-test-1",
                    "回溯告警",
                    "2026-12-01 失败",
                    tag="backfill",
                    error="session_offline",
                )
                msgs = [
                    {"role": "user", "text": "帮我跑一下", "ts": "2026-12-28T15:00:00Z"},
                    {"role": "assistant", "text": "好的已挂后台", "ts": "2026-12-28T15:01:00Z"},
                    {
                        "role": "user",
                        "text": hub.format_external_notify_message("在线告警", "正在跑的告警"),
                        "ts": "2026-12-28T16:00:00Z",
                    },
                ]
                annotated, adj_total, hidden = web._apply_agent_message_filter(
                    msgs, total=3, limit=50, conv_id="conv-test-1", include_agent=False
                )
                self.assertEqual(hidden, 0)
                self.assertEqual(adj_total, 4)
                self.assertEqual(len(annotated), 4)
                # Online echoed external notify is annotated & never hidden
                online_ext = [m for m in annotated if (m.get("ext_notify") or {}).get("title") == "在线告警"]
                self.assertEqual(len(online_ext), 1)
                self.assertFalse(online_ext[0]["ext_notify"]["offline"])
                self.assertEqual(online_ext[0]["ext_notify"]["body"], "正在跑的告警")
                # Offline persisted notify is merged into the timeline
                offline_ext = [m for m in annotated if (m.get("ext_notify") or {}).get("title") == "回溯告警"]
                self.assertEqual(len(offline_ext), 1)
                self.assertTrue(offline_ext[0]["ext_notify"]["offline"])
                self.assertEqual(offline_ext[0]["ext_notify"]["body"], "2026-12-01 失败")


if __name__ == "__main__":
    unittest.main()
