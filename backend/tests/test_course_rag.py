"""RAG ranking, provider contract and actual Agent tool wiring; no paid calls."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import numpy as np
from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage, messages_to_dict
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import tracing_context
from test_chat_agent_factory import prepared, settings
from test_memory_orchestrator import MemoryModel, answer

from app.agent.factory import compile_chat_graph
from app.agent.orchestrator import ChatAttemptState, validate_protocol
from app.agent.run_context import build_chat_run_dependencies
from app.agent.teaching_skill import TEACHING_SKILL_PATH
from app.rag.index import DIMENSIONS, MODEL, CourseIndex, summarize_gaps, verified_manifest
from app.rag.service import CourseRetrieval, open_course_retrieval
from app.services.agent_input import InputMessage
from app.services.message_submission import AcceptedMessage
from scripts import check_course_rag as acceptance


class AcceptanceBudgetTests(unittest.TestCase):
    def test_interrupted_reservation_remains_charged_after_restart(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(acceptance, "OUTPUT", Path(temp)):
            ledger = acceptance.Ledger()
            ledger.reserve("sent-but-interrupted", 0.1)
            resumed = acceptance.Ledger()
            self.assertAlmostEqual(resumed.spent, acceptance.PRIOR_SPEND + 0.1)
            with self.assertRaises(RuntimeError):
                resumed.reserve("would-exceed-cap", 0.4)
            resumed.record("sent-but-interrupted", {"usd": 0.02, "kind": "chat"})
            self.assertAlmostEqual(acceptance.Ledger().spent, acceptance.PRIOR_SPEND + 0.02)

    def test_invalid_cost_cannot_release_reservation(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(acceptance, "OUTPUT", Path(temp)):
            ledger = acceptance.Ledger()
            ledger.reserve("call", 0.1)
            for value in (-1, float("nan"), float("inf")):
                with self.assertRaises(ValueError):
                    ledger.record("call", {"usd": value})
            self.assertAlmostEqual(acceptance.Ledger().spent, acceptance.PRIOR_SPEND + 0.1)

    def test_unexpected_higher_cost_is_recorded_and_stops(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(acceptance, "OUTPUT", Path(temp)):
            ledger = acceptance.Ledger()
            ledger.reserve("call", 0.01)
            with self.assertRaises(RuntimeError):
                ledger.record("call", {"usd": 0.02})
            self.assertAlmostEqual(acceptance.Ledger().spent, acceptance.PRIOR_SPEND + 0.02)


class RealBundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[2]
        cls.path = root / "data/course_imports/rag-index-openai-large-20261124"
        if not cls.path.exists():
            raise unittest.SkipTest("Run the offline index builder first for real-artifact tests")
        cls.index = CourseIndex(cls.path)

    def test_remote_snapshot_failure_cannot_fall_back_to_local_vectors(self):
        with (
            patch("app.rag.milvus.MilvusStore", autospec=True) as store,
            patch.object(np, "load", side_effect=AssertionError("read local vector matrix")),
        ):
            store.return_value.verify.side_effect = ValueError("snapshot unavailable")
            with self.assertRaisesRegex(ValueError, "snapshot unavailable"):
                CourseIndex(self.path, milvus_uri="http://localhost:19530")
            store.return_value.close.assert_called_once()

    def test_every_indexed_child_is_ready_and_resolves_to_its_parent(self):
        for cid in self.index.ids:
            child = self.index.resolver.children[cid]
            self.assertTrue(child["eligible"])
            self.assertEqual(child["quality"], "usable")
            parent = self.index.resolver.parents[child["parent_id"]]
            self.assertIn(cid, parent["child_ids"])

    def test_duplicate_hits_do_not_repeat_parent_and_mixed_snapshot_is_rejected(self):
        cid = self.index.ids[0]
        snapshot = self.index.resolver.snapshot_id
        hit = {"child_id": cid, "snapshot_id": snapshot}
        result = self.index.resolver.resolve_parents([hit, hit], snapshot)
        self.assertEqual(len(result["parents"]), 1)
        self.assertEqual(len(result["parents"][0]["hit_children"]), 2)
        from course_import.common import ImportProblem

        with self.assertRaises(ImportProblem):
            self.index.resolver.resolve_parents([hit], "different-version")

    def test_context_contains_whole_parents_and_counts_metadata_in_budget(self):
        context = self.index.context(self.index.matrix[0])
        self.assertTrue(context["passages"])
        for p in context["passages"]:
            self.assertEqual(p["text"], self.index.resolver.parents[p["parent_id"]]["text"])
        self.assertLessEqual(
            self.index.resolver._count(json.dumps(context, ensure_ascii=False)), 6000
        )
        tiny = self.index.context(self.index.matrix[0], max_tokens=100)
        self.assertEqual(tiny["passages"], [])
        self.assertEqual(tiny["status"], "no_context")


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.index = CourseIndex.__new__(CourseIndex)
        self.index._milvus = None
        self.index.ids = ["a", "b", "c"]
        self.index.matrix = np.zeros((3, DIMENSIONS), dtype=np.float32)
        self.index.matrix[0, 0] = 1
        self.index.matrix[1, 1] = 1
        self.index.matrix[2, 0] = -1
        self.index.resolver = MagicMock(snapshot_id="test")

    def test_cosine_order_and_scale(self):
        hits = self.index.search(self.index.matrix[0] * 7, top_k=3)
        self.assertEqual([h["child_id"] for h in hits], ["a", "b", "c"])
        self.assertEqual([h["score"] for h in hits], [1, 0, -1])
        self.assertTrue(all(h["snapshot_id"] == "test" for h in hits))

    def test_invalid_vectors_and_limits(self):
        for vector in ([1], [0] * DIMENSIONS, [float("nan")] * DIMENSIONS):
            with self.subTest(vector=vector[:1]), self.assertRaises(ValueError):
                self.index.search(vector)
        for k in (0, 41, True):
            with self.subTest(k=k), self.assertRaises(ValueError):
                self.index.search(self.index.matrix[0], top_k=k)

    def test_modified_artifact_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "rows").write_text("modified")
            (root / "manifest.json").write_text(json.dumps({"file_hashes": {"rows": "bad"}}))
            with self.assertRaises(ValueError):
                verified_manifest(root)

    def test_provenance_does_not_crowd_out_course_text(self):
        gap = {
            "quality": "excluded",
            "issues": [],
            "source_refs": [
                {
                    "page": 4,
                    "asset_sha256": "x" * 64,
                    "content_disposition": {"reason": "decorative", "asset_sha256": "x" * 64},
                }
            ],
        }
        summary = summarize_gaps([gap] * 100)
        self.assertEqual(
            summary,
            [{"quality": "excluded", "reasons": ["decorative"], "pages": [4], "units": 100}],
        )
        self.assertLess(len(json.dumps(summary)), 150)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_acceptance_charges_rerank_and_enforces_cap_before_call(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(acceptance, "OUTPUT", Path(temp)),
            patch.object(CourseRetrieval, "request_rerank", new_callable=AsyncMock) as request,
        ):
            ledger = acceptance.Ledger()
            service = acceptance.EvaluationRetrieval(MagicMock(), "unused", {}, ledger)
            self.addAsyncCleanup(service.aclose)
            request.return_value = {"results": [], "usage": {"cost": 0.000001}}
            await service.request_rerank("table", ["addRow", "removeRow"])
            self.assertAlmostEqual(ledger.spent, acceptance.PRIOR_SPEND + 0.000001)
            self.assertFalse(ledger.pending)
            with patch.object(acceptance, "CAP", ledger.spent), self.assertRaises(RuntimeError):
                await service.request_rerank("table", ["addRow", "removeRow"])
            request.assert_awaited_once()

    async def test_milvus_selection_requires_matching_local_course_metadata(self):
        with (
            patch.dict("os.environ", {"RAG_MILVUS_URI": "http://localhost:19530"}, clear=True),
            self.assertRaises(ValueError),
        ):
            await open_course_retrieval()

    async def service(self, payload, status=200, *, rerank_response=None):
        self.requests = []

        def handle(request):
            self.requests.append(request)
            if request.url.path.endswith("/rerank"):
                if isinstance(rerank_response, httpx.RequestError):
                    raise rerank_response
                self.assertIsNotNone(rerank_response, "Unexpected rerank request")
                return rerank_response
            return httpx.Response(status, json=payload)

        client = httpx.AsyncClient(
            base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(handle)
        )
        index = MagicMock()
        index.search.return_value = [{"child_id": "a"}, {"child_id": "b"}]
        index.resolver.children = {"a": {"text": "addRow"}, "b": {"text": "removeRow"}}
        index.context_from_hits.side_effect = lambda hits: {
            "status": "retrieved",
            "passages": [hit["child_id"] for hit in hits],
        }
        service = CourseRetrieval(index, "unused", client=client)
        self.addAsyncCleanup(service.aclose)
        return service

    async def test_actual_provider_short_model_name_and_rerank_before_parent_selection(self):
        service = await self.service(
            {
                "model": "text-embedding-3-large",
                "data": [{"index": 0, "embedding": [1.0] * DIMENSIONS}],
                "usage": {"cost": 0.00001},
            },
            rerank_response=httpx.Response(200, json={"results": [{"index": 1}, {"index": 0}]}),
        )
        result = await service.retrieve("表格の行を削除するには？")
        self.assertEqual(result["status"], "retrieved")
        self.assertEqual(str(self.requests[0].url), "https://openrouter.ai/api/v1/embeddings")
        self.assertEqual(json.loads(self.requests[0].content)["model"], MODEL)
        self.assertEqual(json.loads(self.requests[0].content)["input"], "表格の行を削除するには？")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(str(self.requests[1].url), "https://openrouter.ai/api/v1/rerank")
        self.assertEqual(
            json.loads(self.requests[1].content),
            {
                "model": "mongodb/rerank-3-lite",
                "query": "表格の行を削除するには？",
                "documents": ["addRow", "removeRow"],
                "top_n": 2,
            },
        )
        self.assertEqual(result["passages"], ["b", "a"])

    async def test_rerank_failure_uses_original_order_without_retry(self):
        for response in (
            httpx.ReadTimeout("timeout"),
            httpx.Response(429),
            httpx.Response(200, text="invalid JSON"),
            httpx.Response(200, json={"results": [{"index": 1}, {"index": 1}]}),
            httpx.Response(200, json={"results": [{"index": 1}]}),
            httpx.Response(200, json={"results": [{"index": -1}, {"index": 0}]}),
            httpx.Response(200, json={"results": [{"index": True}, {"index": 0}]}),
        ):
            with self.subTest(response=response):
                service = await self.service({}, rerank_response=response)
                service.embed = AsyncMock(return_value=([1.0] * DIMENSIONS, {}))
                result = await service.retrieve("delete row")
                self.assertEqual(result["passages"], ["a", "b"])
                self.assertEqual(len(self.requests), 1)

    async def test_only_reranks_if_there_is_a_choice(self):
        for ids in ([], ["a"]):
            with self.subTest(ids=ids):
                service = await self.service({})
                service.embed = AsyncMock(return_value=([1.0] * DIMENSIONS, {}))
                service.index.search.return_value = [{"child_id": id_} for id_ in ids]
                self.assertEqual((await service.retrieve("delete row"))["passages"], ids)
                self.assertEqual(self.requests, [])

    async def test_wrong_model_dimension_or_http_failure_never_reaches_index(self):
        for model, vector, status in (
            ("wrong", [1] * DIMENSIONS, 200),
            (MODEL, [1], 200),
            (MODEL, [], 429),
        ):
            service = await self.service(
                {"model": model, "data": [{"index": 0, "embedding": vector}]}, status
            )
            result = await service.retrieve("question")
            self.assertEqual(result["status"], "unavailable")
            service.index.search.assert_not_called()
            self.assertEqual(len(self.requests), 1)  # No hidden paid retry.

    async def test_blank_question_does_not_call_provider(self):
        service = await self.service({})
        self.assertEqual((await service.retrieve(" "))["status"], "unavailable")
        self.assertEqual(self.requests, [])


class AgentRAGTests(unittest.IsolatedAsyncioTestCase):
    async def test_quality_recheck_cannot_make_a_third_paid_attempt(self):
        service = CourseRetrieval(MagicMock(), "unused")
        self.addAsyncCleanup(service.aclose)
        service.embed = AsyncMock()
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(acceptance, "OUTPUT", Path(temp)),
            patch.object(acceptance, "credentials", return_value=(settings(), "unused")),
            patch.object(acceptance, "EvaluationRetrieval", return_value=service),
        ):
            row = {"id": "M11", "status": "answered"}
            (Path(temp) / "answers.jsonl").write_text((json.dumps(row) + "\n") * 2)
            with self.assertRaises(ValueError):
                await acceptance.live(MagicMock(), [{"id": "M11"}], {}, recheck=["M11"])
            service.embed.assert_not_awaited()

    async def test_skill_read_and_course_retrieval_can_share_one_model_step(self):
        service = CourseRetrieval(MagicMock(), "unused")
        self.addAsyncCleanup(service.aclose)
        service.retrieve_for_chat = AsyncMock(return_value={"passages": []})
        response = answer(
            "",
            tool="read_file",
            args={"file_path": TEACHING_SKILL_PATH, "limit": 2000},
            ident="skill",
        )
        response.tool_calls.append(
            {
                "name": "retrieve_course_context",
                "args": {"question": "Java operators"},
                "id": "rag",
                "type": "tool_call",
            }
        )
        model = MemoryModel(responses=[response, answer("Insufficient evidence.")])
        with (
            tracing_context(enabled=False),
            patch("app.agent.deepseek_protocol.ReasoningReplayChatDeepSeek", return_value=model),
            patch("socket.socket.connect", side_effect=AssertionError("No network")),
        ):
            snapshot = prepared("")
            state = ChatAttemptState(
                AcceptedMessage("1", "1", str(uuid4()), snapshot),
                MagicMock(),
                MagicMock(),
                AsyncMock(),
            )
            graph = compile_chat_graph(
                settings(), checkpointer=InMemorySaver(), course_retrieval=service
            )
            await graph.ainvoke(
                {"messages": [HumanMessage(content="Java operators")]},
                {"configurable": {"thread_id": "readonly-pair"}},
                context=build_chat_run_dependencies(snapshot, state),
            )
            self.assertEqual(state.model_call_count, 2)
            self.assertEqual(state.course_retrieval_count, 1)
            self.assertEqual(sum(isinstance(m, ToolMessage) for m in state.protocol_messages), 2)
            validate_protocol(state.protocol_messages)

    async def test_acceptance_resume_restores_followup_context_without_repaying(self):
        service = CourseRetrieval(MagicMock(), "unused")
        self.addAsyncCleanup(service.aclose)
        service.embed = AsyncMock(return_value=([1.0] * DIMENSIONS, {"cost": 0}))
        service.retrieve_for_chat = AsyncMock(
            return_value={
                "passages": [
                    {
                        "text": "Abstract classes and interfaces",
                        "citation": "[course.pdf, p. 4]",
                        "parent_id": "parent",
                    }
                ]
            }
        )
        responses: list[BaseMessage] = [
            answer(
                "", tool="retrieve_course_context", args={"question": "abstract class vs interface"}
            ),
            answer("An abstract class can have instance state. [course.pdf, p. 4]"),
        ]
        for response in responses:
            response.response_metadata["token_usage"] = {"prompt_tokens": 1, "completion_tokens": 1}
        model = MemoryModel(responses=responses)
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(acceptance, "OUTPUT", Path(temp)),
            patch.object(acceptance, "credentials", return_value=(settings(), "unused")),
            patch.object(acceptance, "EvaluationRetrieval", return_value=service),
            patch("app.agent.deepseek_protocol.ReasoningReplayChatDeepSeek", return_value=model),
            patch("socket.socket.connect", side_effect=AssertionError("No network")),
            tracing_context(enabled=False),
        ):
            previous: list[dict[str, object]] = [
                {"id": f"X0{i}", "status": "answered"} for i in range(1, 5)
            ]
            previous[-1]["conversation_delta"] = messages_to_dict(
                [
                    HumanMessage(content="Explain abstract classes."),
                    answer("Abstract classes cannot be instantiated."),
                ]
            )
            (Path(temp) / "answers.jsonl").write_text("\n".join(map(json.dumps, previous)) + "\n")
            await acceptance.live(MagicMock(), [], {})
            rows = [
                json.loads(line) for line in (Path(temp) / "answers.jsonl").read_text().splitlines()
            ]
            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[-1]["id"], "X05")
            self.assertEqual(rows[-1]["status"], "answered")
            self.assertIn("Explain abstract classes.", "\n".join(m.text for m in model._seen[0]))
            self.assertEqual(service.retrieve_for_chat.await_count, 1)

    async def test_real_graph_retrieves_again_on_next_turn_and_keeps_citations(self):
        service = CourseRetrieval(MagicMock(), "unused")
        self.addAsyncCleanup(service.aclose)
        service.retrieve_for_chat = AsyncMock(
            side_effect=[
                {"passages": [{"text": "model.addRow(row)", "citation": "[course.pdf, p. 4]"}]},
                {"passages": [{"text": "model.removeRow(row)", "citation": "[course.pdf, p. 5]"}]},
            ]
        )
        model = MemoryModel(
            responses=[
                answer("", tool="retrieve_course_context", args={"question": "add row"}, ident="a"),
                answer("Use addRow. [course.pdf, p. 4]"),
                answer(
                    "", tool="retrieve_course_context", args={"question": "remove row"}, ident="b"
                ),
                answer("Use removeRow. [course.pdf, p. 5]"),
            ]
        )
        with (
            tracing_context(enabled=False),
            patch("app.agent.deepseek_protocol.ReasoningReplayChatDeepSeek", return_value=model),
            patch("socket.socket.connect", side_effect=AssertionError("No network")),
        ):
            graph = compile_chat_graph(
                settings(), checkpointer=InMemorySaver(), course_retrieval=service
            )
            for question, page in (("add row", 4), ("and remove it?", 5)):
                snapshot = replace(prepared(""), messages=(InputMessage("user", question),))
                state = ChatAttemptState(
                    AcceptedMessage("1", "1", str(uuid4()), snapshot),
                    MagicMock(),
                    MagicMock(),
                    AsyncMock(),
                )
                result = await graph.ainvoke(
                    {"messages": [HumanMessage(content=question)]},
                    {"configurable": {"thread_id": "rag-test"}},
                    context=build_chat_run_dependencies(snapshot, state),
                )
                self.assertEqual(state.course_retrieval_count, 1)
                self.assertIn(f"p. {page}]", result["messages"][-1].text)
                validate_protocol(state.protocol_messages)
            self.assertEqual(service.retrieve_for_chat.await_count, 2)
            self.assertIn("retrieve_course_context", model._tools[0])
            self.assertTrue(any(isinstance(m, ToolMessage) for m in model._seen[-1]))

    async def test_third_retrieval_is_blocked(self):
        service = CourseRetrieval(MagicMock(), "unused")
        self.addAsyncCleanup(service.aclose)
        service.retrieve_for_chat = AsyncMock(return_value={"passages": []})
        model = MemoryModel(
            responses=[
                *[
                    answer(
                        "", tool="retrieve_course_context", args={"question": "q"}, ident=f"t{i}"
                    )
                    for i in range(3)
                ],
                answer("Insufficient evidence."),
            ]
        )
        with (
            tracing_context(enabled=False),
            patch("app.agent.deepseek_protocol.ReasoningReplayChatDeepSeek", return_value=model),
        ):
            snapshot = prepared("")
            state = ChatAttemptState(
                AcceptedMessage("1", "1", str(uuid4()), snapshot),
                MagicMock(),
                MagicMock(),
                AsyncMock(),
            )
            graph = compile_chat_graph(
                settings(), checkpointer=InMemorySaver(), course_retrieval=service
            )
            await graph.ainvoke(
                {"messages": [HumanMessage(content="q")]},
                {"configurable": {"thread_id": "limit"}},
                context=build_chat_run_dependencies(snapshot, state),
            )
            self.assertEqual(service.retrieve_for_chat.await_count, 2)
            self.assertIn("limit_reached", state.protocol_messages[-2].text)
            validate_protocol(state.protocol_messages)
