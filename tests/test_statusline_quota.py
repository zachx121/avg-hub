import json
import unittest

from agy_hub import statusline as sl


class TestStatuslineQuota(unittest.TestCase):
    def test_parse_agy_usage_json(self):
        sample = json.dumps(
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "name": "Weekly Limit Remaining",
                                        "window": "weekly",
                                        "remaining_fraction": 0.8069846630096436,
                                        "reset_time": "2026-12-30T17:06:14Z",
                                    },
                                    {
                                        "id": "gemini-5h",
                                        "name": "Five Hour Limit Remaining",
                                        "window": "5h",
                                        "remaining_fraction": 0.831070065498352,
                                        "reset_time": "2026-12-27T00:36:49Z",
                                    },
                                ],
                            },
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {
                                        "id": "3p-weekly",
                                        "name": "Weekly Limit Remaining",
                                        "window": "weekly",
                                        "remaining_fraction": 1,
                                    },
                                    {
                                        "id": "3p-5h",
                                        "name": "Five Hour Limit Remaining",
                                        "window": "5h",
                                        "remaining_fraction": 1,
                                    },
                                ],
                            },
                        ]
                    },
                },
            }
        )
        now = 1798323335.0
        parsed = sl.parse_agy_usage_json(sample, now)
        self.assertEqual(set(parsed.keys()), {"gemini-weekly", "gemini-5h", "3p-weekly", "3p-5h"})
        self.assertAlmostEqual(parsed["gemini-weekly"]["used_pct"], 19.3015, places=3)
        self.assertIsNotNone(parsed["gemini-weekly"]["reset_ts"])
        self.assertAlmostEqual(parsed["gemini-5h"]["used_pct"], 16.8930, places=3)
        self.assertIsNotNone(parsed["gemini-5h"]["reset_ts"])
        self.assertEqual(parsed["3p-weekly"]["used_pct"], 0.0)
        self.assertIsNone(parsed["3p-weekly"]["reset_ts"])

    def test_parse_agy_usage_output_iso_and_tty(self):
        raw = (
            "Gemini Models\tWeekly Limit Remaining\t81%\t2026-12-30T17:06:14Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t83%\t2026-12-27 08:36 +08\n"
            "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
        )
        parsed = sl.parse_agy_usage_output(raw, 1798323335.0)
        self.assertEqual(parsed["gemini-weekly"]["used_pct"], 19.0)
        self.assertIsNotNone(parsed["gemini-weekly"]["reset_ts"])
        self.assertEqual(parsed["gemini-5h"]["used_pct"], 17.0)
        self.assertIsNotNone(parsed["gemini-5h"]["reset_ts"])
        self.assertEqual(parsed["3p-weekly"]["used_pct"], 0.0)
        self.assertIsNone(parsed["3p-weekly"]["reset_ts"])

    def test_mid_cycle_free_reset_and_stale_payload_protection(self):
        now = 1798323335.0
        rts = now + 86400.0 * 3
        old_high = {
            "used_pct": 82.0,
            "reset_time": "2026-12-30T17:06:14Z",
            "reset_ts": rts,
            "updated_at": now - 10.0,
            "source": "payload",
        }
        server_reset = {
            "used_pct": 0.0,
            "reset_time": "2026-12-30T17:06:14Z",
            "reset_ts": rts,
            "updated_at": now,
            "source": "agy_usage",
        }
        # Authoritative refresh must accept lower usage (mid-cycle free reset)
        chosen, changed = sl._merge_bucket_entry(old_high, server_reset, now, authoritative=True)
        self.assertTrue(changed)
        self.assertEqual(chosen["used_pct"], 0.0)
        self.assertEqual(chosen["source"], "agy_usage")

        # Subsequent stale payload from an old session in the same cycle must NOT overwrite it
        chosen2, changed2 = sl._merge_bucket_entry(chosen, old_high, now + 5.0, authoritative=False)
        self.assertFalse(changed2)
        self.assertEqual(chosen2["used_pct"], 0.0)
        self.assertEqual(chosen2["source"], "agy_usage")

        # Newer cycle payload should still advance
        newer_cycle = {
            "used_pct": 5.0,
            "reset_time": "2027-01-06T17:06:14Z",
            "reset_ts": rts + 86400.0 * 7,
            "updated_at": now + 10.0,
            "source": "payload",
        }
        chosen3, changed3 = sl._merge_bucket_entry(chosen2, newer_cycle, now + 10.0, authoritative=False)
        self.assertTrue(changed3)
        self.assertEqual(chosen3["used_pct"], 5.0)


if __name__ == "__main__":
    unittest.main()
