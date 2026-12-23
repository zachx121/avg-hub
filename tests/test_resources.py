import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from agy_hub import hub


class TestHubResourcesChildren(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._res_dir = pathlib.Path(self._tmp.name)
        self._patcher = mock.patch.object(hub, "HUB_RESOURCES_DIR", self._res_dir)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        self._tmp.cleanup()

    def test_normalize_and_preserve_renamed_children(self):
        conv_id = "test-conv-res-1"
        items = [
            {
                "group": "WebApp",
                "title": "bench-v2-review 审阅页",
                "target": "https://example.com/bench",
                "description": "主审阅台",
                "children": [
                    {
                        "title": "V4.0 对照页",
                        "target": "https://example.com/bench/v40",
                        "description": "三臂对照",
                    },
                    {
                        "title": "对抗验证页",
                        "target": "https://example.com/bench/st9008",
                    },
                ],
            }
        ]
        saved, _ = hub.save_hub_resources(conv_id, items)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["id"], "1")
        self.assertEqual([c["id"] for c in saved[0]["children"]], ["1.1", "1.2"])

        matched, updated, _ = hub.rename_hub_resource(
            conv_id, "V4.0 多帧三臂对照页 (/v40)", res_id="1.1", target="https://example.com/bench/v40"
        )
        self.assertIsNotNone(matched)
        self.assertEqual(updated[0]["children"][0]["title"], "V4.0 多帧三臂对照页 (/v40)")
        self.assertTrue(updated[0]["children"][0].get("user_renamed"))

        # Re-saving with original title should preserve user-renamed child title
        resaved, _ = hub.save_hub_resources(conv_id, items, preserve_user_renamed=True)
        self.assertEqual(resaved[0]["children"][0]["title"], "V4.0 多帧三臂对照页 (/v40)")
        self.assertTrue(resaved[0]["children"][0].get("user_renamed"))

    def test_cli_add_parent_list_and_remove_child(self):
        conv_id = "test-conv-res-2"
        with redirect_stdout(io.StringIO()):
            hub.cmd_resources([
                "add", "bench-v2-review", "https://example.com/bench",
                "--group", "WebApp", "--conv", conv_id,
            ])
            hub.cmd_resources([
                "add", "V4.0 (/v40)", "https://example.com/bench/v40",
                "--parent", "1", "--note", "三臂对照", "--conv", conv_id,
            ])
            hub.cmd_resources([
                "add", "ST9008 (/st9008)", "https://example.com/bench/st9008",
                "--parent", "bench-v2-review", "--conv", conv_id,
            ])

        buf = io.StringIO()
        with redirect_stdout(buf):
            hub.cmd_resources(["list", "--conv", conv_id])
        out = buf.getvalue()
        self.assertIn("1. [WebApp] bench-v2-review", out)
        self.assertIn("1.1. V4.0 (/v40)", out)
        self.assertIn("1.2. ST9008 (/st9008)", out)

        with redirect_stdout(io.StringIO()):
            hub.cmd_resources(["remove", "1.1", "--conv", conv_id])
        loaded, _ = hub.load_hub_resources(conv_id)
        self.assertEqual(len(loaded[0]["children"]), 1)
        self.assertEqual(loaded[0]["children"][0]["id"], "1.1")
        self.assertEqual(loaded[0]["children"][0]["target"], "https://example.com/bench/st9008")


if __name__ == "__main__":
    unittest.main()
