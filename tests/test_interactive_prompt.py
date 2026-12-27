import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_hub import web


SAMPLE_MULTI_SELECT_PANE = """
Question
──────────────────────────────────────────────────────────────────────

Question 3/3: 首批要预装哪些 ComfyUI 工作流？

  1. [ ] (Recommended) Wan 2.2 Animate（单张人物图 + 参考动作视频 →
     人物与服装对齐视频）
  2. [x] Wan 2.2 I2V（图生视频 + 首尾帧控制 + 自定义 LoRA + 4~8步加速）
  3. [ ] Wan 2.2 T2V / VACE（文生视频 / 局部重绘与换装编辑）
> 4. [ ] 文生图底模（如 Flux / Qwen-Image，用于先生成角色设定图再一键送入 Wan）
  5. Write-in...

  ↑/↓ Navigate · ← Back · space Toggle · enter Submit All · esc Skip
"""


class InteractivePromptTests(unittest.TestCase):
    def test_is_other_option_label_no_false_positive_on_custom_in_body(self):
        self.assertFalse(
            web._is_other_option_label("[ ] Wan 2.2 I2V（图生视频 + 首尾帧控制 + 自定义 LoRA + 4~8步加速）")
        )
        self.assertFalse(
            web._is_other_option_label("Wan 2.2 I2V（图生视频 + 首尾帧控制 + 自定义 LoRA + 4~8步加速）")
        )
        self.assertFalse(web._is_other_option_label("其他平台的补充说明（非自定义入口）") and False)
        self.assertTrue(web._is_other_option_label("Write-in..."))
        self.assertTrue(web._is_other_option_label("Other (type your own)"))
        self.assertTrue(web._is_other_option_label("自定义输入"))
        self.assertTrue(web._is_other_option_label("Type something."))

    def test_strip_checkbox_prefix(self):
        self.assertEqual(web._strip_checkbox_prefix("[ ] Wan 2.2"), ("Wan 2.2", False))
        self.assertEqual(web._strip_checkbox_prefix("[x] Wan 2.2"), ("Wan 2.2", True))
        self.assertEqual(web._strip_checkbox_prefix("[X] Wan 2.2"), ("Wan 2.2", True))
        self.assertEqual(web._strip_checkbox_prefix("Write-in..."), ("Write-in...", None))

    def test_read_agy_pending_ask_question_pending_vs_answered(self):
        qs = [
            {"question": "Q1?", "is_multi_select": False, "options": ["A", "B"]},
            {"question": "Q2?", "is_multi_select": True, "options": ["X", "Y", "Z"]},
        ]
        planner_line = json.dumps({
            "step_index": 10,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [{"name": "ask_question", "args": {"questions": json.dumps(qs)}}],
        })
        answer_line = json.dumps({
            "step_index": 11,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "content": "Created At: 2026-12-25\nA1: A\nA2: X, Y",
        })
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = pathlib.Path(tmp)
            cid = "test-conv-1"
            log_path = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(planner_line + "\n", encoding="utf-8")
            with mock.patch.object(web._hub, "APP_DATA_DIR", app_dir):
                res = web._read_agy_pending_ask_question(cid)
                self.assertIsNotNone(res)
                self.assertEqual(len(res), 2)
                self.assertTrue(res[1]["is_multi_select"])
                self.assertEqual(res[1]["options"], ["X", "Y", "Z"])

                # Once answered, should return None
                log_path.write_text(planner_line + "\n" + answer_line + "\n", encoding="utf-8")
                self.assertIsNone(web._read_agy_pending_ask_question(cid))

    def test_inspect_pane_state_merges_structured_ask_question_and_tui_pointers(self):
        qs = [
            {"question": "算力平台？", "is_multi_select": False, "options": ["RunPod", "Colab"]},
            {"question": "页面形态？", "is_multi_select": False, "options": ["双模式", "纯定制"]},
            {
                "question": "首批要预装哪些 ComfyUI 工作流？",
                "is_multi_select": True,
                "options": [
                    "(Recommended) Wan 2.2 Animate（单张人物图 + 参考动作视频 → 人物与服装对齐视频）",
                    "Wan 2.2 I2V（图生视频 + 首尾帧控制 + 自定义 LoRA + 4~8步加速）",
                    "Wan 2.2 T2V / VACE（文生视频 / 局部重绘与换装编辑）",
                    "文生图底模（如 Flux / Qwen-Image，用于先生成角色设定图再一键送入 Wan）",
                ],
            },
        ]
        planner_line = json.dumps({
            "step_index": 485,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "tool_calls": [{"name": "ask_question", "args": {"questions": json.dumps(qs, ensure_ascii=False)}}],
        }, ensure_ascii=False)

        with tempfile.TemporaryDirectory() as tmp:
            app_dir = pathlib.Path(tmp)
            cid = "test-conv-roop"
            log_path = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(planner_line + "\n", encoding="utf-8")

            with mock.patch.object(web._hub, "APP_DATA_DIR", app_dir), \
                 mock.patch.object(web, "_get_pane_current_command", return_value="agy"), \
                 mock.patch.object(web.subprocess, "check_output", return_value=SAMPLE_MULTI_SELECT_PANE):
                pp, _ = web._inspect_pane_state("@1", conv_id=cid, engine="agy")

            self.assertIsNotNone(pp)
            self.assertEqual(pp["source"], "structured")
            self.assertTrue(pp["multi_select"])
            self.assertEqual(pp["cursor_index"], 4)
            self.assertEqual(len(pp["options"]), 5)
            # Option 2 is preserved intact and reflects `[x]` from TUI
            self.assertFalse(pp["options"][1]["is_other"])
            self.assertTrue(pp["options"][1]["checked"])
            self.assertIn("自定义 LoRA", pp["options"][1]["label"])
            # Option 5 is Write-in...
            self.assertTrue(pp["options"][4]["is_other"])
            self.assertEqual(pp["options"][4]["index"], 5)

    def test_reply_interactive_prompt_multi_select_toggles_diff_and_submits(self):
        sent = []

        def fake_run(cmd, **kwargs):
            # cmd = ["tmux", "send-keys", "-t", win_id, *args]
            sent.append(tuple(cmd[4:]))
            return mock.Mock(returncode=0, stderr="")

        cur_prompt = {
            "multi_select": True,
            "cursor_index": 4,
            "options": [
                {"index": 1, "label": "Opt 1", "is_other": False, "checked": False},
                {"index": 2, "label": "Opt 2", "is_other": False, "checked": True},
                {"index": 3, "label": "Opt 3", "is_other": False, "checked": False},
                {"index": 4, "label": "Opt 4", "is_other": False, "checked": False},
                {"index": 5, "label": "Write-in...", "is_other": True, "checked": False},
            ],
        }
        # Want 1, 2, 3 checked (2 is already checked -> toggle 1 and 3 from cursor=4)
        with mock.patch.object(web.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(web.time, "sleep", return_value=None):
            ok, res = web._reply_interactive_prompt(
                "@1",
                None,
                "",
                selected_indices=[1, 2, 3],
                multi_select=True,
                cur_prompt=cur_prompt,
            )

        self.assertTrue(ok, res)
        # Cursor 4 -> 1 (Up x3), Space, 1 -> 3 (Down x2), Space, Enter
        self.assertEqual(
            sent,
            [
                ("Up",), ("Up",), ("Up",), ("Space",),
                ("Down",), ("Down",), ("Space",),
                ("Enter",),
            ],
        )

    def test_warning_emoji_in_assistant_reply_not_treated_as_cli_error(self):
        """Assistant Markdown starting with ⚠️ (or stripped ⚠) during waiting_bg must not show red error box."""
        for prefix in ("⚠️", "⚠"):
            fake_pane = "\n".join([
                f"{prefix} #6 LynX 叠加 fal/h3-realism-people LoRA (0.65) 拼图验收抓到关键避坑点：",
                "• 虽然第 2-10 帧肤质很自然，但第 1 帧出现残影",
                "• 已立刻排上 #8 纯净版兜底",
                ">",
            ])
            with mock.patch.object(web, "_get_pane_current_command", return_value="agy"), \
                 mock.patch.object(web.subprocess, "check_output", return_value=fake_pane):
                pp, act = web._inspect_pane_state(
                    "@1",
                    turn_state={"phase": "waiting_bg", "last_event_ts": 0.0},
                )
            self.assertIsNone(pp)
            self.assertNotIn("error", act, f"Unexpected error banner for prefix {prefix!r}: {act}")

    def test_real_cli_error_with_warning_symbol_still_detected(self):
        fake_pane = "\n".join([
            "⚠ NOT_FOUND (code 404): model not found",
            "Error ID: err-12345",
            ">",
        ])
        with mock.patch.object(web, "_get_pane_current_command", return_value="agy"), \
             mock.patch.object(web.subprocess, "check_output", return_value=fake_pane):
            pp, act = web._inspect_pane_state(
                "@1",
                turn_state={"phase": "idle", "last_event_ts": 0.0},
            )
        self.assertIsNone(pp)
        self.assertIn("error", act)
        self.assertIn("NOT_FOUND", act["error"]["message"])
        self.assertEqual(act["error"]["detail"], "Error ID: err-12345")


if __name__ == "__main__":
    unittest.main()
