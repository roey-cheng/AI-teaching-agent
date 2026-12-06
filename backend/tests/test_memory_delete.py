import unittest

from app.agent.memory_delete import deletion_topic
from app.agent.output import AnswerStreamGuard


class MemoryDeleteTests(unittest.TestCase):
    def test_user_must_request_one_specific_topic(self):
        for question in ("把对我的语言记忆给删除", "请删除我的语言偏好", "Forget my language preference."):
            self.assertEqual(deletion_topic(question), "preference.language")
        for question in ("不要删除我的语言记忆", "怎么删除语言偏好？", "他说：删除我的语言偏好",
                         "Delete my language preference and goal", "什么意思", "Delete my language preference?"):
            self.assertIsNone(deletion_topic(question))

    def test_split_literal_tool_markup_never_reaches_answer(self):
        guard = AnswerStreamGuard()
        self.assertEqual(guard.feed("说明 <"), "说明 ")
        self.assertEqual(guard.feed("｜｜DS"), "")
        with self.assertRaises(ValueError):
            guard.feed("ML｜｜invoke name=")

    def test_normal_code_comparison_survives_chunk_boundary(self):
        guard = AnswerStreamGuard()
        self.assertEqual(guard.feed("if (a <") + guard.feed(" b) return;", final=True),
                         "if (a < b) return;")
