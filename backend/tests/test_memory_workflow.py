"""Evidence, transactional failures and cancellation through the profile document."""

import asyncio
import json
import threading
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from pydantic import ValidationError
from test_chat_agent_factory import prepared

from app.agent.orchestrator import ChatAttemptState
from app.agent.profile_file import ProfileEditRejected
from app.agent.profile_memory_tool import (
    MemoryCandidate,
    SaveMemoryInput,
    contains_sensitive_memory,
    is_explicit_memory_request,
)
from app.schemas import MemoryListResponse
from app.services.agent_input import InputMessage
from app.services.chat_execution import EventDeliveryError
from app.services.errors import MemoryUnavailableError
from app.services.message_submission import AcceptedMessage
from app.services.profile_memory import MemorySaveResult


class MemoryToolSchemaTest(unittest.TestCase):
    def test_exact_topics_extras_length_and_duplicate_topics(self):
        fact = {
            "memory_key": "preference.language",
            "summary": "喜欢中文",
            "source_quote": "请记住我喜欢中文",
        }
        self.assertEqual(
            SaveMemoryInput.model_validate({"facts": [fact]}).facts[0].summary, "喜欢中文"
        )
        for changed in (
            fact | {"user_id": "2"},
            fact | {"memory_key": "new.topic"},
            fact | {"summary": "x" * 501},
            fact | {"source_quote": " "},
        ):
            with self.assertRaises(ValidationError):
                SaveMemoryInput.model_validate({"facts": [changed]})
        with self.assertRaises(ValidationError):
            SaveMemoryInput.model_validate({"facts": [fact, fact]})
        self.assertNotIn("喜欢中文", repr(MemoryCandidate(**fact)))

    def test_sensitive_examples_are_rejected_but_normal_preferences_are_not(self):
        for text in (
            "我的密码 abc123",
            "my API key is secret",
            "我的邮箱 a@example.com",
            "我有花生过敏",
            "my religion is Christian",
            "我住在中山路12号",
            "my address is 12 Main Street",
            "护照号码",
            "sexual orientation",
            "银行卡号1234567890",
        ):
            with self.subTest(text=text):
                self.assertTrue(contains_sensitive_memory(text))
        for text in ("我喜欢中文解释", "我会用 Git，也在学 Python", "我住在奥克兰"):
            self.assertFalse(contains_sensitive_memory(text))

    def test_explicit_memory_request_detection_does_not_classify_recall_questions(self):
        for text in (
            "请保存我热爱学习",
            "记住我不喜欢咖啡",
            "把它存到我的 profile memory",
            "Please remember that I prefer concise answers",
        ):
            with self.subTest(text=text):
                self.assertTrue(is_explicit_memory_request(text))
        for text in ("你还记得我喜欢什么吗", "我保存了一张照片", "What do you remember?"):
            with self.subTest(text=text):
                self.assertFalse(is_explicit_memory_request(text))


class ProfileFileTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.progress = AsyncMock()
        self.fact = {
            "memory_key": "preference.language",
            "summary": "使用中文",
            "source_quote": "我喜欢中文",
        }
        self.result = MemorySaveResult(
            response=MemoryListResponse(items=[]),
            saved_facts={"preference.language": "使用中文"},
            current_facts={"preference.language": "使用中文"},
        )
        service = patch(
            "app.agent.profile_memory_tool.save_profile_facts", return_value=self.result
        )
        self.save = service.start()
        self.addCleanup(service.stop)

    def turn(self, question="请记住我喜欢中文", previous=None):
        messages = [InputMessage("user", question)]
        if previous is not None:
            messages[:0] = [InputMessage("user", previous), InputMessage("assistant", "明白了")]
        accepted = AcceptedMessage(
            "1", "10", str(uuid4()), replace(prepared(), messages=tuple(messages))
        )
        state = ChatAttemptState(accepted, MagicMock(), MagicMock(), self.progress)
        state.profile_file_read = True
        return state

    async def test_followup_uses_user_evidence_and_commits_all_topics_once(self):
        state = self.turn("把它存到我的 profile memory", "我喜欢中文，我想学 Python")
        previous = {"memory_key": "preference.pacing", "summary": "一次一步"}
        state.profile_facts = {previous["memory_key"]: previous["summary"]}
        second = {
            "memory_key": "learning.goal",
            "summary": "学习 Python",
            "source_quote": "我想学 Python",
        }
        await state.persist_profile_file(json.dumps([previous, self.fact, second]))
        saved = self.save.call_args.args[1]
        self.assertEqual(
            [item.memory_key for item in saved], ["preference.language", "learning.goal"]
        )
        self.assertEqual(state.profile_facts, self.result.current_facts)
        with self.assertRaisesRegex(ProfileEditRejected, "one profile write"):
            await state.persist_profile_file(json.dumps([self.fact]))
        self.save.assert_called_once()

    async def test_invalid_documents_and_unsupported_facts_cannot_write(self):
        for document in (
            "[]",
            "{}",
            "malformed",
            json.dumps([self.fact, self.fact]),
            json.dumps([self.fact | {"memory_key": "unknown"}]),
            json.dumps([{"memory_key": "preference.language", "summary": "missing quote"}]),
            json.dumps([self.fact | {"source_quote": "助手说过的话"}]),
            json.dumps([self.fact | {"summary": "my password is abc"}]),
        ):
            with self.subTest(document=document), self.assertRaises(ProfileEditRejected):
                await self.turn().persist_profile_file(document)
        for state in (
            self.turn("不要记住这条：我喜欢中文"),
            self.turn("我喜欢中文，我的密码是 abc123"),
            self.turn("把它存到我的 profile memory", "我喜欢中文，但是不要保存这句话"),
        ):
            with self.assertRaises(ProfileEditRejected):
                await state.persist_profile_file(json.dumps([self.fact]))
        self.save.assert_not_called()

    async def test_automatic_save_cannot_borrow_evidence_from_an_earlier_turn(self):
        state = self.turn("这道题还有别的解法吗？", "我喜欢中文")
        with self.assertRaises(ProfileEditRejected):
            await state.persist_profile_file(json.dumps([self.fact]))
        self.save.assert_not_called()

    async def test_original_topics_cannot_be_removed(self):
        state = self.turn()
        state.profile_facts = {"learning.goal": "Python"}
        with self.assertRaisesRegex(ProfileEditRejected, "Keep every existing topic"):
            await state.persist_profile_file(json.dumps([self.fact]))
        self.save.assert_not_called()

    async def test_failed_commit_does_not_confirm_an_edit(self):
        state = self.turn()
        self.save.side_effect = MemoryUnavailableError()
        with self.assertRaisesRegex(ProfileEditRejected, "could not be confirmed"):
            await state.persist_profile_file(json.dumps([self.fact]))
        self.progress.assert_awaited_with("memory_unavailable")
        self.assertEqual(state.profile_facts, {})

    async def test_broken_progress_propagates_without_a_write(self):
        self.progress.side_effect = EventDeliveryError()
        with self.assertRaises(EventDeliveryError):
            await self.turn().persist_profile_file(json.dumps([self.fact]))
        self.save.assert_not_called()

    async def test_cancel_during_write_waits_for_transaction(self):
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def write(*args, **kwargs):
            started.set()
            release.wait(timeout=5)
            finished.set()
            return self.result

        self.save.side_effect = write
        task = asyncio.create_task(self.turn().persist_profile_file(json.dumps([self.fact])))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 3))
            task.cancel()
            await asyncio.sleep(0.01)
            self.assertFalse(task.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(finished.is_set())

    async def test_closed_turn_cannot_start_a_write(self):
        state = self.turn()
        state.close()
        with self.assertRaises(asyncio.CancelledError):
            await state.persist_profile_file(json.dumps([self.fact]))
        self.save.assert_not_called()
