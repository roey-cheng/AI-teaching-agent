"""Real Deep Agents graphs and provider serialization with fake models; no network."""

import asyncio
import json
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from deepagents.backends.protocol import ReadResult
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import tracing_context
from pydantic import PrivateAttr
from test_chat_agent_factory import prepared, settings

from app.agent.budget_middleware import AgentToolUseNotAllowedError
from app.agent.consolidation import extract_candidates, memory_worker
from app.agent.conversation_context import SUMMARY_INSTRUCTIONS
from app.agent.deepseek_protocol import ReasoningReplayChatDeepSeek
from app.agent.factory import compile_chat_graph
from app.agent.orchestrator import ChatAttemptState, compact_profile, validate_protocol
from app.agent.profile_memory_tool import contains_sensitive_memory, is_explicit_memory_request
from app.agent.profile_store import PROFILE_FACTS_PATH, render_profile_facts
from app.agent.run_context import build_chat_run_dependencies
from app.agent.teaching_skill import TEACHING_SKILL_PATH, load_teaching_skill
from app.api.errors import APIError
from app.core.config import MemorySettings, TracingSettings
from app.services.agent_input import InputMessage
from app.services.errors import ContextTooLargeError
from app.services.memory_tasks import ClaimedConsolidationJob
from app.services.message_submission import AcceptedMessage
from app.services.profile_memory import MemorySaveResult
from app.services.python_sandbox import Result
from testing_support import make_runtime


def answer(text="answer", *, tool=None, args=None, ident="call-1"):
    return AIMessage(
        content=text,
        additional_kwargs={"reasoning_content": "provider-reasoning"},
        response_metadata={"finish_reason": "tool_calls" if tool else "stop"},
        tool_calls=[{"name": tool, "args": args or {}, "id": ident}] if tool else [],
    )


def read_profile(ident="read", **window):
    return answer(tool="read_file", args={"file_path": PROFILE_FACTS_PATH, **window}, ident=ident)


def edit_profile(facts, old=None, ident="edit"):
    return answer(
        tool="edit_file",
        args={
            "file_path": PROFILE_FACTS_PATH,
            "old_string": render_profile_facts(
                old if old is not None else {"learning.goal": "likes reading"}
            ),
            "new_string": json.dumps(facts, ensure_ascii=False),
        },
        ident=ident,
    )


class MemoryModel(FakeMessagesListChatModel):
    _seen: list = PrivateAttr(default_factory=list)
    _tools: list = PrivateAttr(default_factory=list)
    _summary_seen: list = PrivateAttr(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self._tools.append([t.name for t in tools])
        return self

    def _generate(self, messages, *args, **kwargs):
        if messages[0].text == SUMMARY_INSTRUCTIONS:
            # Native compaction is a distinct model request, not the next tool
            # response from this fixture's scripted conversation cursor.
            self._summary_seen.append(messages)
            return ChatResult(
                generations=[ChatGeneration(message=answer("Summary: teaching discussion."))]
            )
        self._seen.append(messages)
        return super()._generate(messages, *args, **kwargs)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        result = self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        message = result.generations[0].message
        assert isinstance(message, AIMessage)
        chunk = AIMessageChunk(
            content=message.content,
            additional_kwargs=message.additional_kwargs,
            response_metadata=message.response_metadata,
            tool_calls=message.tool_calls,
        )
        if run_manager:
            await run_manager.on_llm_new_token(chunk.text, chunk=ChatGenerationChunk(message=chunk))
        yield ChatGenerationChunk(message=chunk)


class OrchestratorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.trace = tracing_context(enabled=False)
        self.trace.__enter__()
        self.addCleanup(self.trace.__exit__, None, None, None)
        self.network = patch("socket.socket.connect", side_effect=AssertionError("No network"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.set_question("How does a Python list work?")
        self.fact = {
            "memory_key": "learning.goal",
            "summary": "likes reading and learning",
            "source_quote": "I like learning",
        }

    def set_question(self, question):
        snapshot = replace(prepared(), messages=(InputMessage("user", question),))
        accepted = AcceptedMessage("1", "10", str(uuid4()), snapshot)
        self.attempt_state = ChatAttemptState(accepted, MagicMock(), MagicMock(), AsyncMock())
        self.attempt_state.profile_facts = {"learning.goal": "likes reading"}

    async def run_graph(self, responses):
        model = MemoryModel(responses=responses)
        snapshot = replace(
            self.attempt_state.accepted.admission_snapshot,
            profile_memory=compact_profile(self.attempt_state.profile_facts),
        )
        with patch("app.agent.deepseek_protocol.ReasoningReplayChatDeepSeek", return_value=model):
            agent = compile_chat_graph(settings(), snapshot.policy, checkpointer=InMemorySaver())
        events = []
        async for item in agent.astream(
            {"messages": snapshot.to_langchain_messages()},
            {"configurable": {"thread_id": "orchestrator-test"}},
            stream_mode=["messages", "custom"],
            context=build_chat_run_dependencies(snapshot, self.attempt_state),
        ):
            events.append(item)
        return model, events

    async def test_named_language_deletion_uses_database_receipt_without_model_guess(self):
        self.set_question("把对我的语言记忆给删除")
        self.attempt_state.profile_facts = {"preference.language": "中英文", "learning.goal": "Java"}
        from types import SimpleNamespace
        with patch("app.agent.orchestrator.save_profile_facts", create=True,
                   return_value=SimpleNamespace(current_facts={"learning.goal": "Java"}, replayed=False)) as save:
            model, events = await self.run_graph([answer()])
        save.assert_called_once()
        self.assertEqual(save.call_args.kwargs["delete_key"], "preference.language")
        self.assertEqual(len(model._seen), 0)
        self.assertIn("已删除", self.attempt_state.protocol_messages[-1].text)
        self.assertEqual(self.attempt_state.profile_facts, {"learning.goal": "Java"})

    async def test_ordinary_turn_has_one_call_and_full_reasoning(self):
        model, events = await self.run_graph([answer()])
        self.assertEqual(len(model._seen), 1)
        self.assertEqual(len(self.attempt_state.protocol_messages), 1)
        validate_protocol(self.attempt_state.protocol_messages)
        self.assertEqual([v["phase"] for k, v in events if k == "custom"], ["start", "final"])
        self.assertEqual(set(model._tools[0]), {"read_file", "edit_file"})
        self.assertFalse(self.attempt_state.profile_writer.called)

    async def test_assignment_draft_and_visible_result_reach_model_and_sandbox(self):
        draft = "print(input().upper())"
        self.attempt_state.assignment_context = {
            "title": "Uppercase",
            "code": draft,
            "visible_result": {"stdout": "old"},
        }
        runner = AsyncMock(
            return_value=Result(stdout="CAT", stderr="", exit_code=0, timed_out=False)
        )
        self.attempt_state.sandbox_runner = runner
        model, _ = await self.run_graph(
            [answer(tool="run_course_python", args={"stdin": "cat"}), answer("CAT")]
        )
        self.assertIn("run_course_python", model._tools[0])
        self.assertIn(draft, model._seen[0][-1].text)
        self.assertIn('"stdout": "old"', model._seen[0][-1].text)
        runner.assert_awaited_once_with(draft, "cat")
        self.attempt_state.progress.assert_awaited_once_with("python_sandbox_executed")
        self.assertEqual(json.loads(model._seen[1][-1].text)["stdout"], "CAT")

    async def test_java_assignment_uses_java_tool_and_original_draft(self):
        draft = "class Main {}"
        self.attempt_state.assignment_context = {"title": "Java", "language": "java", "code": draft}
        runner = AsyncMock(return_value=Result(stdout="42", stderr="", exit_code=0, timed_out=False))
        self.attempt_state.sandbox_runner = runner
        model, _ = await self.run_graph([answer(tool="run_course_java", args={}), answer("42")])
        self.assertIn("run_course_java", model._tools[0])
        self.assertNotIn("run_course_python", model._tools[0])
        runner.assert_awaited_once_with(draft, "", language="java")
        self.attempt_state.progress.assert_awaited_once_with("java_sandbox_executed")

    async def test_full_multibyte_draft_is_delivered_when_it_fits_actual_budget(self):
        draft = "#" + "练" * 6500 + "\nprint('tail-52')"
        self.attempt_state.assignment_context = {"title": "Unicode", "code": draft}
        model, _ = await self.run_graph([answer("tail-52")])
        prompt = model._seen[0][-1].text
        self.assertIn(json.dumps(draft, ensure_ascii=False), prompt)
        self.assertIn("read_assignment_section", model._tools[0])

    async def test_budgeted_snapshot_can_read_any_offset_of_draft_and_public_tests(self):
        # A valid 12k-character draft and a public sample that together exceed the model budget.
        draft = "🐍" * 6000 + "MIDDLE_52" + "🐍" * 5970 + "END_52"
        tests = [{"stdin": "1" * 2500, "expected": "public42"} for _ in range(4)]
        self.attempt_state.assignment_context = {"code": draft, "public_tests": tests}
        reads = [
            {"field": "code", "offset": 6000, "length": 9},
            {"field": "code", "offset": -6, "length": 6},
            {"field": "public_tests", "offset": -15, "length": 15},
        ]
        calls = [
            answer(tool="read_assignment_section", args=args, ident=str(i))
            for i, args in enumerate(reads)
        ]
        calls[0].tool_calls.extend(calls[1].tool_calls)
        model, _ = await self.run_graph(
            [
                calls[0],
                calls[2],
                answer(tool="read_assignment_section", args=reads[0], ident="over-limit"),
                answer("Explained the middle, tail and public output."),
            ]
        )
        first = model._seen[0][-1].text
        self.assertLess(len(first.encode()), 4096)
        self.assertNotIn("MIDDLE_52", first)
        self.assertIn(str(len(draft)), first)
        results = [json.loads(m.text) for m in model._seen[-1] if isinstance(m, ToolMessage)]
        self.assertEqual([r["text"] for r in results[:2]], ["MIDDLE_52", "END_52"])
        self.assertIn("public42", results[2]["text"])
        self.assertEqual(results[1]["next_offset"], results[1]["total"])
        self.assertEqual(results[3]["error"], "READ_LIMIT_REACHED")
        self.assertEqual(self.attempt_state.model_call_count, 4)

    async def test_ordinary_chat_checked_sandbox_failure_has_no_execution_receipt(self):
        runner = AsyncMock(side_effect=APIError(429, "RATE_LIMITED", "wait"))
        self.attempt_state.sandbox_runner = runner
        model, _ = await self.run_graph(
            [answer(tool="run_course_python", args={"code": "print(42)"}), answer("Busy.")]
        )
        runner.assert_awaited_once_with("print(42)", "")
        self.assertIn("RATE_LIMITED", model._seen[1][-1].text)
        self.attempt_state.progress.assert_not_awaited()
        self.assertNotIn("Current assignment snapshot", model._seen[0][-1].text)
        self.assertNotIn("read_assignment_section", model._tools[0])

    async def test_skill_is_discovered_and_read_on_demand_in_real_graph(self):
        model, _ = await self.run_graph(
            [
                answer(tool="read_file", args={"file_path": TEACHING_SKILL_PATH}),
                answer("Here is a worked example."),
            ]
        )
        first_prompt = model._seen[0][0].text
        self.assertIn(TEACHING_SKILL_PATH, first_prompt)
        self.assertNotIn("## Choose the help", first_prompt)
        tool_messages = [m for m in model._seen[1] if isinstance(m, ToolMessage)]
        self.assertEqual(len(tool_messages), 1)
        self.assertIn("## Choose the help", tool_messages[0].text)
        self.assertIn("直接讲解", tool_messages[0].text)
        self.assertEqual(self.attempt_state.profile_read_count, 0)
        self.assertEqual(self.attempt_state.model_call_count, 2)
        validate_protocol(self.attempt_state.protocol_messages)

    async def test_skill_reader_cannot_access_other_paths(self):
        for path in (
            "/etc/passwd",
            "/memories/profile.md",
            "/skills/adaptive-teaching/../../.env",
        ):
            with self.subTest(path=path), self.assertRaises(AgentToolUseNotAllowedError):
                await self.run_graph([answer(tool="read_file", args={"file_path": path})])
            self.assertFalse(
                any(isinstance(m, ToolMessage) for m in self.attempt_state.protocol_messages)
            )

    async def test_skill_read_memory_read_save_and_answer_fit_four_calls(self):
        self.set_question("Remember that I like learning")
        saved = {"learning.goal": self.fact["summary"]}
        with patch(
            "app.agent.profile_memory_tool.save_profile_facts",
            return_value=MemorySaveResult(MagicMock(), saved, saved),
        ) as persist:
            model, _ = await self.run_graph(
                [
                    answer(
                        tool="read_file", args={"file_path": TEACHING_SKILL_PATH}, ident="skill"
                    ),
                    read_profile(),
                    edit_profile([self.fact]),
                    answer("Remembered. Here is an example."),
                ]
            )
        self.assertEqual(len(model._seen), 4)
        self.assertEqual(set(model._tools[0]), {"read_file", "edit_file"})
        persist.assert_called_once()
        self.assertEqual(self.attempt_state.profile_facts, saved)
        validate_protocol(self.attempt_state.protocol_messages)

    async def test_skill_contents_are_budgeted_before_followup_model_call(self):
        with (
            patch(
                "deepagents.backends.filesystem.FilesystemBackend.aread",
                new=AsyncMock(
                    return_value=ReadResult(
                        file_data={
                            "content": load_teaching_skill() + "\n" + "x" * 70_000,
                            "encoding": "utf-8",
                        }
                    )
                ),
            ),
            self.assertRaises(ContextTooLargeError),
        ):
            await self.run_graph(
                [
                    answer(tool="read_file", args={"file_path": TEACHING_SKILL_PATH}),
                    answer(),
                ]
            )
        # The oversized retained skill result must not reach a follow-up
        # answer model, even when the preceding history was summarized.
        self.assertEqual(len(self.attempt_state.protocol_messages), 2)
        self.assertIsInstance(self.attempt_state.protocol_messages[-1], ToolMessage)

    async def test_parallel_profile_and_skill_reads_then_save_and_teach(self):
        self.set_question("我平时喜欢先看例子，今天解释递归。")
        self.attempt_state.profile_facts = {}
        fact = {
            "memory_key": "preference.example_style",
            "summary": "平时喜欢先看例子",
            "source_quote": "我平时喜欢先看例子",
        }
        reads = read_profile()
        reads.tool_calls.append(
            {"name": "read_file", "args": {"file_path": TEACHING_SKILL_PATH}, "id": "skill"}
        )
        saved = {fact["memory_key"]: fact["summary"]}
        with patch(
            "app.agent.profile_memory_tool.save_profile_facts",
            return_value=MemorySaveResult(MagicMock(), saved, saved),
        ) as persist:
            model, _ = await self.run_graph(
                [reads, edit_profile([fact], old={}), answer("例如，树的遍历可以递归实现。")]
            )
        self.assertEqual(len(model._seen), 3)
        results = {m.tool_call_id: m for m in model._seen[1] if isinstance(m, ToolMessage)}
        self.assertIn("## Choose the help", results["skill"].text)
        self.assertIn("[]", results["read"].text)
        persist.assert_called_once()
        self.assertEqual(self.attempt_state.profile_facts, saved)
        validate_protocol(self.attempt_state.protocol_messages)

    async def test_current_user_facts_can_be_saved_without_a_remember_command(self):
        self.set_question("My goal is to learn Python. I prefer worked examples when studying.")
        self.attempt_state.profile_facts = {}
        facts = [
            {
                "memory_key": "learning.goal",
                "summary": "Learn Python",
                "source_quote": "My goal is to learn Python",
            },
            {
                "memory_key": "preference.example_style",
                "summary": "Prefers worked examples",
                "source_quote": "I prefer worked examples when studying",
            },
        ]
        saved = {fact["memory_key"]: fact["summary"] for fact in facts}
        with patch(
            "app.agent.profile_memory_tool.save_profile_facts",
            return_value=MemorySaveResult(MagicMock(), saved, saved),
        ) as persist:
            model, events = await self.run_graph(
                [read_profile(), edit_profile(facts, old={}), answer("Remembered")]
            )
        self.assertEqual(len(model._seen), 3)
        self.assertEqual(len(self.attempt_state.protocol_messages), 5)
        validate_protocol(self.attempt_state.protocol_messages)
        persist.assert_called_once()
        self.assertEqual({fact.memory_key for fact in persist.call_args.args[1]}, set(saved))
        self.assertEqual(self.attempt_state.profile_facts, saved)
        self.assertEqual(self.attempt_state.protocol_messages[3].status, "success")
        phases = [v["phase"] for k, v in events if k == "custom"]
        self.assertEqual(phases, ["start", "tool", "start", "tool", "start", "final"])

    async def test_native_edit_reads_existing_unicode_line_separators_losslessly(self):
        self.set_question("Remember that I like learning")
        summary = "甲\u0085乙\u2028丙\u2029" * 74 + "终"
        original = {"learning.goal": summary}
        self.attempt_state.profile_facts = original
        saved = {"learning.goal": self.fact["summary"]}
        with patch(
            "app.agent.profile_memory_tool.save_profile_facts",
            return_value=MemorySaveResult(MagicMock(), saved, saved),
        ) as persist:
            await self.run_graph(
                [read_profile(), edit_profile([self.fact], old=original), answer()]
            )
        self.assertTrue(self.attempt_state.profile_file_read)
        read = self.attempt_state.protocol_messages[1]
        self.assertEqual(json.loads(read.text.partition("\n")[2])[0]["summary"], summary)
        self.assertEqual(self.attempt_state.protocol_messages[3].status, "success")
        persist.assert_called_once()

    async def test_unapproved_tool_never_executes(self):
        with self.assertRaises(AgentToolUseNotAllowedError):
            await self.run_graph([answer(tool="execute", args={"command": "do not run"})])

    async def test_fourth_model_call_cannot_call_another_tool(self):
        with self.assertRaises(AgentToolUseNotAllowedError):
            await self.run_graph([read_profile(ident=f"call-{i}") for i in range(4)])
        self.assertEqual(self.attempt_state.model_call_count, 4)
        self.assertEqual(self.attempt_state.profile_read_count, 3)

    async def test_opt_out_and_sensitive_messages_block_even_a_model_proposed_edit(self):
        for question in (
            "不要记住这些。I like learning.",
            "Please remember I like learning. My password is a test value.",
        ):
            with self.subTest(question=question):
                self.set_question(question)
                with patch("app.agent.profile_memory_tool.save_profile_facts") as persist:
                    model, _ = await self.run_graph(
                        [read_profile(), edit_profile([self.fact]), answer()]
                    )
                self.assertNotIn("edit_file", model._tools[0])
                self.assertEqual(self.attempt_state.protocol_messages[3].status, "error")
                persist.assert_not_called()

    async def test_nonpersonal_and_one_off_questions_can_be_answered_without_writes(self):
        for question in (
            "这次请用英文讲循环。",
            "举例说，如果我偏好英文，要怎么向老师表达？",
            "我同桌一直喜欢英文讲解，怎么帮他读懂这个例子？",
        ):
            with self.subTest(question=question):
                self.set_question(question)
                with patch("app.agent.profile_memory_tool.save_profile_facts") as persist:
                    model, _ = await self.run_graph([answer("可以，我来解释这个例子。")])
                self.assertEqual(len(model._seen), 1)
                persist.assert_not_called()

    async def test_edit_after_partial_read_is_rejected(self):
        self.set_question("Remember that I like learning")
        await self.run_graph([read_profile(limit=1), edit_profile([self.fact]), answer()])
        self.assertFalse(self.attempt_state.profile_file_read)
        result = self.attempt_state.protocol_messages[3]
        self.assertEqual(result.status, "error")
        self.assertIn("complete profile file", result.text)
        self.assertFalse(self.attempt_state.profile_writer.called)

    async def test_native_edit_rejects_changed_summary_without_evidence(self):
        self.set_question("Remember that I like learning")
        await self.run_graph(
            [
                read_profile(),
                edit_profile([{"memory_key": "learning.goal", "summary": "new"}]),
                answer(),
            ]
        )
        result = self.attempt_state.protocol_messages[3]
        self.assertEqual(result.status, "error")
        self.assertIn("source_quote", result.text)
        self.assertFalse(self.attempt_state.profile_writer.called)

    async def test_native_edit_returns_actual_replay_receipt_only_once(self):
        self.set_question("Remember that I like learning")
        actual = {"learning.goal": "previous goal"}
        with patch(
            "app.agent.profile_memory_tool.save_profile_facts",
            return_value=MemorySaveResult(MagicMock(), actual, actual, replayed=True),
        ) as persist:
            model, _ = await self.run_graph(
                [
                    read_profile(),
                    edit_profile([self.fact]),
                    edit_profile([self.fact], old=actual, ident="again"),
                    answer(),
                ]
            )
        first, second = (
            self.attempt_state.protocol_messages[3],
            self.attempt_state.protocol_messages[5],
        )
        self.assertEqual(first.status, "success")
        self.assertIn("previous goal", first.text)
        self.assertIn("No new write", first.text)
        self.assertEqual(second.status, "error")
        self.assertNotIn("previous goal", second.text)
        self.assertIn("previous goal", model._seen[-1][0].text)
        self.assertNotIn("likes reading", model._seen[-1][0].text)
        persist.assert_called_once()

    async def test_edit_cannot_change_skill(self):
        edit = edit_profile([self.fact])
        edit.tool_calls[0]["args"]["file_path"] = TEACHING_SKILL_PATH
        with self.assertRaises(AgentToolUseNotAllowedError):
            await self.run_graph([edit])

    async def test_prepare_loads_profile_without_rebuilding_chat_history(self):
        factory = MagicMock()
        session = factory.return_value.__enter__.return_value
        session.scalars.return_value.all.return_value = []
        session.scalars.return_value.__iter__.return_value = iter([])
        session.get.return_value = None
        self.attempt_state.session_factory = factory
        snapshot = await self.attempt_state.load_profile_snapshot()
        self.assertLessEqual(len(snapshot.profile_memory.encode()), 4096)
        self.assertFalse(hasattr(self.attempt_state, "input_messages"))
        self.assertEqual(snapshot.messages, self.attempt_state.accepted.admission_snapshot.messages)

    async def test_background_graph_one_call_and_empty_batch(self):
        model = MemoryModel(responses=[answer(tool="submit_memory_candidates", args={"facts": []})])
        allowed = {"message_id": 1, "session_id": 1, "content": "hello"}
        opted_out = {"message_id": 2, "session_id": 1, "content": "不要保存我喜欢中文这条消息"}
        job = ClaimedConsolidationJob("j", 1, (allowed, opted_out), {}, {})
        with patch("app.agent.consolidation.ChatDeepSeek", return_value=model):
            self.assertEqual(await extract_candidates(job, settings()), [])
        self.assertEqual(len(model._seen), 1)
        self.assertEqual(json.loads(model._seen[0][-1].text)["sources"], [allowed])

    async def test_truncated_tool_request_never_executes(self):
        message = read_profile()
        message.response_metadata["finish_reason"] = "length"
        with self.assertRaisesRegex(ValueError, "Incomplete model response"):
            await self.run_graph([message])
        self.assertEqual(self.attempt_state.profile_read_count, 0)

    async def test_missing_provider_reasoning_never_executes_tool(self):
        message = read_profile()
        message.additional_kwargs = {}
        with self.assertRaisesRegex(TypeError, "reasoning_content"):
            await self.run_graph([message])
        self.assertEqual(self.attempt_state.profile_read_count, 0)

    async def test_background_budget_rejects_before_model(self):
        model = MemoryModel(responses=[answer(tool="submit_memory_candidates", args={"facts": []})])
        job = ClaimedConsolidationJob("j", 1, ({"content": "a" * 70_000},), {}, {})
        with (
            patch("app.agent.consolidation.ChatDeepSeek", return_value=model),
            self.assertRaises(ContextTooLargeError),
        ):
            await extract_candidates(job, settings())
        self.assertEqual(model._seen, [])

    async def test_worker_cancellation_settles_claimed_job(self):
        entered = asyncio.Event()

        async def wait_for_cancel(*_):
            entered.set()
            await asyncio.Future()

        runtime = SimpleNamespace(
            session_factory=object(),
            database_guard=MagicMock(),
            quota=SimpleNamespace(settings=SimpleNamespace(global_concurrency_limit=2)),
        )
        job = ClaimedConsolidationJob("job", 1, (), {}, {})
        with (
            patch("app.agent.consolidation.claim_memory_job", return_value=job),
            patch("app.agent.consolidation.extract_candidates", side_effect=wait_for_cancel),
            patch("app.agent.consolidation.load_model_settings", return_value=settings()),
            patch(
                "app.agent.consolidation.load_tracing_settings",
                return_value=TracingSettings.from_sources(_env_file=None, tracing=False),
            ),
            patch("app.agent.consolidation.fail_memory_job") as fail,
            patch("app.agent.consolidation.finish_memory_job") as finish,
        ):
            task = asyncio.create_task(
                memory_worker(runtime, MemorySettings.from_sources(_env_file=None))
            )
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            fail.assert_called_once_with(runtime.session_factory, "job", "MEMORY_JOB_INTERRUPTED")
            finish.assert_not_called()

    async def test_cancellation_waits_for_claim_commit_before_settlement(self):
        entered, release = threading.Event(), threading.Event()
        job = ClaimedConsolidationJob("job", 1, (), {}, {})

        def claim(*_):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test timeout")
            return job

        runtime = SimpleNamespace(
            session_factory=object(),
            database_guard=MagicMock(),
            quota=SimpleNamespace(settings=SimpleNamespace(global_concurrency_limit=2)),
        )
        with (
            patch("app.agent.consolidation.claim_memory_job", side_effect=claim),
            patch("app.agent.consolidation.extract_candidates") as extract,
            patch("app.agent.consolidation.fail_memory_job") as fail,
        ):
            task = asyncio.create_task(
                memory_worker(runtime, MemorySettings.from_sources(_env_file=None))
            )
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                task.cancel()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            fail.assert_called_once_with(runtime.session_factory, "job", "MEMORY_JOB_INTERRUPTED")
            extract.assert_not_called()

    async def test_lifespan_flag_and_worker_shutdown_before_runtime_release(self):
        from app.core.http_config import HTTPSettings
        from app.main import create_app

        for enabled in (False, True):
            entered, stopped = asyncio.Event(), asyncio.Event()

            async def worker(*_, entered=entered, stopped=stopped):
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()

            @contextmanager
            def runtime(enabled=enabled, stopped=stopped):
                yield make_runtime()
                if enabled:
                    self.assertTrue(stopped.is_set())

            app = create_app(
                runtime_factory=runtime,
                http_settings=HTTPSettings.from_sources(_env_file=None),
                turnstile_verifier=MagicMock(),
                memory_settings=MemorySettings.from_sources(
                    _env_file=None, background_enabled=enabled
                ),
            )
            with patch("app.agent.consolidation.memory_worker", side_effect=worker) as mock_worker:
                async with app.router.lifespan_context(app):
                    if enabled:
                        await asyncio.wait_for(entered.wait(), 2)
                    else:
                        mock_worker.assert_not_called()
                self.assertEqual(mock_worker.call_count, int(enabled))


class ProtocolTest(unittest.TestCase):
    def test_explicit_corrections_and_sensitive_email_filter(self):
        self.assertTrue(is_explicit_memory_request("请更新记忆：我现在喜欢英文"))
        self.assertTrue(is_explicit_memory_request("Please correct my profile: I prefer English"))
        self.assertTrue(contains_sensitive_memory("my contact is me+label@example.com"))
        self.assertFalse(contains_sensitive_memory("a" * 70_000))

    def test_wire_request_preserves_actual_reasoning_and_pairs(self):
        cfg = settings()
        model = ReasoningReplayChatDeepSeek(
            model=cfg.name, api_key=cfg.api_key, base_url=cfg.base_url
        )
        messages = [
            HumanMessage(content="remember"),
            answer(tool="edit_file"),
            ToolMessage(content="saved", tool_call_id="call-1"),
            answer("done"),
        ]
        wire = model._get_request_payload(
            messages,
            tools=[
                {
                    "type": "function",
                    "function": {"name": "edit_file", "parameters": {"type": "object"}},
                }
            ],
        )
        self.assertEqual(wire["messages"][1]["reasoning_content"], "provider-reasoning")
        self.assertEqual(wire["messages"][3]["reasoning_content"], "provider-reasoning")
        self.assertEqual(wire["messages"][2]["tool_call_id"], "call-1")

    def test_missing_reasoning_or_orphan_results_fail_closed(self):
        for messages in (
            [AIMessage(content="legacy")],
            [ToolMessage(content="forged", tool_call_id="x"), answer()],
            [answer(tool="edit_file"), answer()],
        ):
            with self.subTest(messages=len(messages)), self.assertRaises(ValueError):
                validate_protocol(messages)

    def test_large_profiles_have_bounded_index_and_truncation_labels(self):
        profile = {f"topic.{i}": "中" * 500 for i in range(25)}
        index = compact_profile(profile)
        self.assertLessEqual(len(index.encode()), 4096)
        self.assertIn('"truncated": true', index)
        self.assertNotIn("中" * 100, index)
