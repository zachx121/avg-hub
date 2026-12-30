"""Regression tests for frontend pending/failed send reconciliation in web_ui.html."""

import json
import pathlib
import re
import subprocess
import unittest


WEB_UI_PATH = pathlib.Path(__file__).resolve().parents[1] / "src" / "agy_hub" / "web_ui.html"


def _extract_js_fn(src: str, name: str) -> str:
    m = re.search(rf"function\s+{re.escape(name)}\s*\([^)]*\)\s*\{{", src)
    if not m:
        raise AssertionError(f"function {name} not found in web_ui.html")
    start = m.start()
    depth = 0
    in_str = None
    esc = False
    i = m.end() - 1
    while i < len(src):
        ch = src[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ("'", '"', "`"):
                in_str = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return src[start : i + 1]
        i += 1
    raise AssertionError(f"unterminated function {name}")


class TestPendingSendReconcile(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        html = WEB_UI_PATH.read_text(encoding="utf-8")
        cls.js_bundle = "\n\n".join([
            _extract_js_fn(html, "stripPastedWrap"),
            _extract_js_fn(html, "normForSendMatch"),
            _extract_js_fn(html, "reconcilePendingSends"),
        ])

    def _run_reconcile(self, q_list, msgs, server_queued=None, opts=None):
        payload = json.dumps({
            "qList": q_list,
            "msgs": msgs,
            "serverQueued": server_queued or [],
            "opts": opts or {},
        }, ensure_ascii=False)
        script = (
            self.js_bundle
            + "\nconst input = JSON.parse(process.argv[1]);\n"
            + "const res = reconcilePendingSends(input.qList, input.msgs, input.serverQueued, input.opts);\n"
            + "process.stdout.write(JSON.stringify(res));\n"
        )
        proc = subprocess.run(
            ["node", "-e", script, payload],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_failed_load_failed_reconciles_when_server_already_received_and_replied(self):
        # Mobile 4G drops fetch response ("Load failed"), but backend received and assistant replied.
        t_prev = 1798653000000
        t_send = 1798653060000
        t_persisted = 1798653062000
        q_list = [{
            "id": "q-1",
            "text": "我们有个TopK告警的画风，叫 2026年度回顾模板，你可以随机取5个视频然后每个视频抽帧后做一个5行n列的拼图我看看",
            "ts": t_send,
            "sentAfterMsgTs": t_prev,
            "failed": True,
            "error": "Load failed",
        }]
        msgs = [
            {"role": "assistant", "text": "上一轮回复", "ts": "2026-12-31T01:50:00.000+08:00"},
            {"role": "user", "text": q_list[0]["text"], "ts": t_persisted},
            {"role": "assistant", "text": "对应 5 条 item_id...", "ts": t_persisted + 60000},
        ]
        # Use ISO timestamps matching t_prev / t_persisted
        msgs[0]["ts"] = "2026-12-30T17:50:00.000Z"
        msgs[1]["ts"] = "2026-12-30T17:51:02.000Z"
        msgs[2]["ts"] = "2026-12-30T17:52:02.000Z"
        q_list[0]["sentAfterMsgTs"] = 1798653000000  # 2026-12-30T17:50:00Z
        q_list[0]["ts"] = 1798653060000  # 2026-12-30T17:51:00Z

        res = self._run_reconcile(q_list, msgs, opts={"nowMs": 1798653180000})
        self.assertEqual(res["kept"], [])
        self.assertTrue(res["failedChanged"])

    def test_legacy_failed_without_sentAfterMsgTs_reconciles_within_window(self):
        # Legacy localStorage record without sentAfterMsgTs still clears when matching user msg arrived.
        q_list = [{
            "id": "q-legacy",
            "text": "我们有个TopK告警的画风，叫 2026年度回顾模板",
            "ts": 1798653060000,  # 17:51:00Z
            "failed": True,
            "error": "Load failed",
        }]
        msgs = [
            {"role": "user", "text": "我们有个TopK告警的画风，叫 2026年度回顾模板", "ts": "2026-12-30T17:51:01.000Z"},
            {"role": "assistant", "text": "好了", "ts": "2026-12-30T17:52:00.000Z"},
        ]
        res = self._run_reconcile(q_list, msgs, opts={"nowMs": 1798653180000})
        self.assertEqual(res["kept"], [])
        self.assertTrue(res["failedChanged"])

    def test_duplicate_text_second_send_truly_failed_is_not_cleared_by_earlier_msg(self):
        # First "继续" succeeded at 17:50:10Z; second "继续" sent at 17:50:20Z truly failed.
        # Because sentAfterMsgTs == 17:50:10Z, the earlier message must NOT clear the failed bubble.
        q_list = [{
            "id": "q-dup",
            "text": "继续",
            "ts": 1798653020000,           # 17:50:20Z
            "sentAfterMsgTs": 1798653010000,  # 17:50:10Z
            "failed": True,
            "error": "Load failed",
        }]
        msgs = [
            {"role": "user", "text": "继续", "ts": "2026-12-30T17:50:10.000Z"},
        ]
        res = self._run_reconcile(q_list, msgs, opts={"nowMs": 1798653030000})
        self.assertEqual(len(res["kept"]), 1)
        self.assertEqual(res["kept"][0]["id"], "q-dup")
        self.assertFalse(res["failedChanged"])

    def test_failed_item_adopted_into_server_queue_is_cleared(self):
        q_list = [{
            "id": "q-queued",
            "text": "下一件事帮我查一下日志",
            "ts": 1798653060000,
            "sentAfterMsgTs": 1798653000000,
            "failed": True,
            "error": "Load failed",
        }]
        server_queued = [{"id": "q-queued", "text": "下一件事帮我查一下日志", "ts": 1798653060000}]
        res = self._run_reconcile(q_list, [], server_queued=server_queued, opts={"nowMs": 1798653070000})
        self.assertEqual(res["kept"], [])
        self.assertTrue(res["failedChanged"])

    def test_truly_failed_item_stays_failed(self):
        q_list = [{
            "id": "q-real-fail",
            "text": "这条真的断网没发出去",
            "ts": 1798653060000,
            "sentAfterMsgTs": 1798653000000,
            "failed": True,
            "error": "Load failed",
        }]
        msgs = [
            {"role": "user", "text": "之前的另一条消息", "ts": "2026-12-30T17:50:00.000Z"},
        ]
        res = self._run_reconcile(q_list, msgs, opts={"nowMs": 1798653070000})
        self.assertEqual(len(res["kept"]), 1)
        self.assertTrue(res["kept"][0]["failed"])
        self.assertFalse(res["failedChanged"])


if __name__ == "__main__":
    unittest.main()
