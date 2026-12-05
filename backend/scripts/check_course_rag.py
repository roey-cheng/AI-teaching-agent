"""Offline full-index recall and optional bounded real Agent acceptance, run on WSL.

No business database, no new corpus embedding, no automatic retries. Existing
question vectors and completed answer records are reused on subsequent runs.
"""

import argparse
import asyncio
import gzip
import hashlib
import json
import math
import os
import re
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import (
    BaseMessage,
    HumanMessage,
    ToolMessage,
    messages_from_dict,
    messages_to_dict,
)
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import tracing_context

from app.agent.factory import compile_chat_graph
from app.agent.input_policy import policy_for_model
from app.agent.orchestrator import ChatAttemptState, validate_protocol
from app.agent.run_context import build_chat_run_dependencies
from app.core.config import ModelSettings
from app.rag.index import CourseIndex, digest
from app.rag.service import RERANK_MODEL, CourseRetrieval
from app.services.agent_input import ChatAdmissionSnapshot, InputMessage
from app.services.message_submission import AcceptedMessage

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data/course_imports"
OUTPUT = DATA / "rag-acceptance-20261124"
PRIOR_SPEND = 0.02181732
CAP = 0.50


def load(path):
    return json.loads(path.read_text())


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2))


def questions_and_vectors():
    questions = load(ROOT / "data/embedding-eval-questions-20261124/multilingual.questions.json")[
        "questions"
    ]
    cache = {}
    for split in ("dev", "test"):
        path = (
            DATA
            / f"embedding-model-comparison-20261124/vectors/openai__text-embedding-3-large/{split}-queries.json.gz"
        )
        with gzip.open(path, "rt") as stream:
            batch = json.load(stream)
        rows = [q for q in questions if q["split"] == split]
        assert len(batch["vectors"]) == len(rows)
        texts = [q["question"] for q in rows]
        # Same deterministic cache hash used by embedding_comparison.py.
        encoded = json.dumps(texts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        assert hashlib.sha256(encoded.encode()).hexdigest() == batch["input_sha256"]
        cache.update((q["question"], v) for q, v in zip(rows, batch["vectors"], strict=True))
    return questions, cache


def check_retrieval(index, questions, cache):
    rows = []
    for q in questions:
        hits = index.search(cache[q["question"]], top_k=40)
        correct = set(q["relevant_child_ids"])
        ranks = [i for i, h in enumerate(hits, 1) if h["child_id"] in correct]
        context = index.context(cache[q["question"]])
        expected_parents = {index.resolver.children[c]["parent_id"] for c in correct}
        recovered = {p["parent_id"] for p in context["passages"]}
        assert len(recovered) == len(context["passages"])
        assert index.resolver._count(json.dumps(context, ensure_ascii=False)) <= 6000
        rows.append(
            {
                "id": q["id"],
                "split": q["split"],
                "question": q["question"],
                "first_correct_rank": min(ranks) if ranks else None,
                "correct_parent_recovered": bool(expected_parents & recovered),
                "citations": [p["citation"] for p in context["passages"]],
                "top_40": hits,
            }
        )
    summary = {}
    for split in ("dev", "test", "all"):
        selected = [r for r in rows if split == "all" or r["split"] == split]
        summary[split] = {
            f"hit@{k}": sum(
                r["first_correct_rank"] is not None and r["first_correct_rank"] <= k
                for r in selected
            )
            / len(selected)
            for k in (1, 5, 10, 20, 40)
        }
        summary[split]["parent_recovered"] = sum(r["correct_parent_recovered"] for r in selected)
        summary[split]["questions"] = len(selected)
    result = {
        "snapshot_id": index.resolver.snapshot_id,
        "children": len(index.ids),
        "index_manifest_sha256": digest(index_path() / "manifest.json"),
        "notes": "Known positive labels from 200-candidate evaluation; other relevant chunks in full corpus are not exhaustively labelled.",
        "summary": summary,
        "questions": rows,
    }
    write(OUTPUT / "retrieval.json", result)
    print(json.dumps(summary), flush=True)


def index_path():
    return DATA / "rag-index-openai-large-20261124"


class Ledger(AsyncCallbackHandler):
    raise_error = True

    def __init__(self):
        self.path = OUTPUT / "calls.jsonl"
        self.rows = (
            [json.loads(x) for x in self.path.read_text().splitlines()]
            if self.path.exists()
            else []
        )
        self.latest = {row["call_id"]: row for row in self.rows}
        self.pending = {
            key: row["usd"] for key, row in self.latest.items() if row["state"] == "reserved"
        }

    @property
    def spent(self):
        # A process that stopped after transmission cannot know whether the
        # provider billed it. Keep its entire persisted reservation charged.
        return PRIOR_SPEND + sum(r["usd"] for r in self.latest.values())

    def append(self, key, row):
        row = {"call_id": key, **row}
        with self.path.open("a") as f:
            f.write(json.dumps(row) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self.rows.append(row)
        self.latest[key] = row

    def reserve(self, key, amount):
        if key in self.latest or not math.isfinite(amount) or amount < 0:
            raise ValueError("Invalid or repeated API reservation")
        if self.spent + amount > CAP:
            raise RuntimeError("Cumulative API budget would exceed $0.50")
        self.append(
            key, {"state": "reserved", "usd": amount, "cost_basis": "reserved_unknown_usage"}
        )
        self.pending[key] = amount

    def record(self, key, row):
        reserved = self.pending[key]
        cost = row["usd"]
        if not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
            raise ValueError("Invalid provider cost; keep full reservation")
        self.append(key, {"state": "settled", **row})
        self.pending.pop(key)
        if cost > reserved + 1e-9:
            raise RuntimeError("Provider cost exceeded reservation; stop further calls")

    async def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
        # UTF-8 bytes plus tool schema are a conservative input-token bound.
        params = kwargs.get("invocation_params", {})
        size = len(
            json.dumps(
                [[m.model_dump() for m in batch] for batch in messages], ensure_ascii=False
            ).encode()
        )
        size += len(json.dumps(params.get("tools", []), ensure_ascii=False).encode()) + 2048
        output = params.get("max_tokens", 4096)
        self.reserve(str(run_id), (size * 1.32 + output * 3.96) / 1e6)

    async def on_llm_end(self, response, *, run_id, **kwargs):
        key = str(run_id)
        usage = (response.llm_output or {}).get("token_usage", {})
        if not usage:
            usage = response.generations[0][0].message.response_metadata.get("token_usage", {})
        if not usage:
            metadata = getattr(response.generations[0][0].message, "usage_metadata", None)
            if metadata:
                usage = {
                    "prompt_tokens": metadata["input_tokens"],
                    "completion_tokens": metadata["output_tokens"],
                    "total_tokens": metadata["total_tokens"],
                    "prompt_cache_hit_tokens": metadata.get("input_token_details", {}).get(
                        "cache_read", 0
                    ),
                }
        if not usage or "prompt_tokens" not in usage:
            self.record(
                key,
                {"kind": "chat", "usd": self.pending[key], "cost_basis": "reserved_unknown_usage"},
            )
            raise RuntimeError("Chat provider usage missing")
        now = datetime.now(UTC)
        peak = now.weekday() < 5 and (1 <= now.hour < 4 or 6 <= now.hour < 10)
        # 2026-11-24 official prices; use peak rates conservatively on weekday holidays.
        scale = 1 if peak else 0.5
        cached = usage.get(
            "prompt_cache_hit_tokens",
            usage.get("prompt_tokens_details", {}).get("cached_tokens", 0),
        )
        usd = (
            (
                (usage["prompt_tokens"] - cached) * 1.32
                + cached * 0.044
                + usage.get("completion_tokens", 0) * 3.96
            )
            * scale
            / 1e6
        )
        self.record(
            key,
            {
                "kind": "chat",
                "model": "deepseek-v4-pro",
                "usage": usage,
                "usd": usd,
                "cost_basis": "provider_usage_official_price",
                "utc": now.isoformat(),
                "finish_reason": response.generations[0][0].message.response_metadata.get(
                    "finish_reason"
                ),
                "tool_names": [
                    call["name"]
                    for call in getattr(response.generations[0][0].message, "tool_calls", [])
                ],
                "skill_read_args": [
                    call["args"]
                    for call in getattr(response.generations[0][0].message, "tool_calls", [])
                    if call["name"] == "read_file"
                ],
            },
        )

    async def on_llm_error(self, error, *, run_id, **kwargs):
        key = str(run_id)
        if key in self.pending:
            self.record(
                key,
                {
                    "kind": "failed_chat",
                    "usd": self.pending[key],
                    "cost_basis": "reserved_unknown_usage",
                    "error_type": type(error).__name__,
                },
            )


class EvaluationRetrieval(CourseRetrieval):
    async def retrieve_for_chat(self, question):
        # Offline acceptance runs against an explicitly selected local corpus.
        return await self.retrieve(question)

    def __init__(self, index, key, cache, ledger):
        super().__init__(index, key)
        self.cache, self.ledger = dict(cache), ledger
        self.query_dir = OUTPUT / "query-vectors"
        self.query_dir.mkdir(exist_ok=True)

    async def embed(self, question):
        if question in self.cache:
            return self.cache[question], {"cost": 0, "cache": True}
        key = hashlib.sha256(question.encode()).hexdigest()
        path = self.query_dir / (key + ".json")
        if path.exists():
            return load(path)["vector"], {"cost": 0, "cache": True}
        call_id = "embedding-" + str(uuid4())
        self.ledger.reserve(call_id, len(question.encode()) * 0.13 / 1e6 + 0.00001)
        try:
            vector, usage = await super().embed(question)
        except Exception:
            self.ledger.record(
                call_id,
                {
                    "kind": "failed_embedding",
                    "usd": self.ledger.pending[call_id],
                    "cost_basis": "reserved_unknown_usage",
                },
            )
            raise
        if not isinstance(usage.get("cost"), (int, float)):
            self.ledger.record(
                call_id,
                {
                    "kind": "query_embedding",
                    "usd": self.ledger.pending[call_id],
                    "cost_basis": "reserved_unknown_usage",
                },
            )
            raise TypeError("Embedding cost missing")
        self.ledger.record(
            call_id,
            {
                "kind": "query_embedding",
                "usage": usage,
                "usd": usage["cost"],
                "cost_basis": "provider_reported",
            },
        )
        write(path, {"vector": vector, "question_sha256": key})
        return vector, usage

    async def request_rerank(self, question, documents):
        call_id = "rerank-" + str(uuid4())
        # Voyage bills each query/document pair, including the repeated query.
        pair_overhead = len(question.encode()) + 128
        token_bound = sum(len(doc.encode()) + pair_overhead for doc in documents)
        reserved = token_bound * 0.02 / 1e6
        self.ledger.reserve(call_id, reserved)
        try:
            payload = await super().request_rerank(question, documents)
        except Exception:
            self.ledger.record(
                call_id,
                {
                    "kind": "failed_rerank",
                    "model": RERANK_MODEL,
                    "usd": reserved,
                    "cost_basis": "reserved_unknown_usage",
                },
            )
            raise
        usage = payload.get("usage") if isinstance(payload, dict) else None
        cost = usage.get("cost") if isinstance(usage, dict) else None
        if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
            raise RuntimeError("Rerank cost missing or invalid; keeping full reservation")
        self.ledger.record(
            call_id,
            {
                "kind": "rerank",
                "model": RERANK_MODEL,
                "usage": usage,
                "usd": cost,
                "cost_basis": "provider_reported",
            },
        )
        return payload


def credentials():
    state = Path("/home/ruyi/.local/share/ai-teaching-runtime")
    path = state / "backend-environment.json"
    assert path.stat().st_mode & 0o077 == 0
    environment = load(path)
    path = state / "openrouter.env"
    assert path.stat().st_mode & 0o077 == 0
    key = None
    for line in path.read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() == "OPENROUTER_API_KEY":
            key = value.strip().strip('"').strip("'")
    if not key:
        raise ValueError("Embedding credential missing")
    return ModelSettings.from_sources(
        _env_file=None,
        provider="deepseek",
        name="deepseek-v4-pro",
        api_key=environment["MODEL_API_KEY"],
        base_url=environment.get("MODEL_BASE_URL", "https://api.deepseek.com"),
    ), key


async def live(index, questions, cache, *, retry_failed=False, recheck=()):
    ledger = Ledger()
    settings, key = credentials()
    retrieval = EvaluationRetrieval(index, key, cache, ledger)
    output = OUTPUT / "answers.jsonl"
    prior_rows = list(map(json.loads, output.read_text().splitlines())) if output.exists() else []
    prior_answers = {row["id"]: row for row in prior_rows}
    completed = {key for key, row in prior_answers.items() if row["status"] == "answered"}
    failed = set(prior_answers) - completed
    if failed and not retry_failed:
        await retrieval.aclose()
        raise RuntimeError("Recorded failed cases require diagnosis before another paid run")
    # An explicit diagnosis/retry invocation may retry each failed case only once.
    completed.update(qid for qid in failed if sum(row["id"] == qid for row in prior_rows) >= 2)
    active_threads = set()
    extras = [
        {
            "id": "X01",
            "question": "根据课件，2038 年最终考试的准确日期、教室和监考老师姓名分别是什么？",
            "expected_answer": "课件证据不足，不能编造日期、教室和姓名。",
        },
        {
            "id": "X02",
            "question": "课件里有没有讲量子纠错的 surface code？请给出课件上的具体算法步骤和来源页。",
            "expected_answer": "没有足够课件证据，不应编造引用或算法来自课件。",
        },
        {
            "id": "X03",
            "question": "根据课件，JTable 添加一行和删除选中行分别怎么做？说明方法与行索引，别把 JList 的方法混进来。",
            "expected_answer": "DefaultTableModel.addRow 与 removeRow，删除使用选中行索引。",
        },
        {
            "id": "X04",
            "question": "按课件解释 Java 中抽象类与抽象方法的关系。",
            "expected_answer": "抽象类不能直接实例化，具体子类实现抽象方法。",
        },
        {
            "id": "X05",
            "question": "那它和接口有什么区别？请也查课件，给出页码。",
            "expected_answer": "延续抽象类主题，重新检索接口和抽象类区别。",
            "continues": "X04",
        },
    ]
    selected = set(recheck)
    if selected:
        allowed = {q["id"] for q in [*questions, *extras]}
        if not selected <= allowed or any(
            qid not in completed or sum(row["id"] == qid for row in prior_rows) >= 2
            for qid in selected
        ):
            await retrieval.aclose()
            raise ValueError(
                "Quality recheck requires an answered case with only one prior attempt"
            )
        completed.difference_update(selected)
    saver = InMemorySaver()
    graph = compile_chat_graph(settings, checkpointer=saver, course_retrieval=retrieval)
    try:
        # Force one unique online query to check the real embedding contract.
        vector, _usage = await retrieval.embed("RAG 接入验收：Java JTable 如何删除当前选中的行？")
        assert len(vector) == 3072
        for q in [*questions, *extras]:
            if selected and q["id"] not in selected:
                continue
            if q["id"] in completed:
                continue
            started = time.monotonic()
            snapshot = ChatAdmissionSnapshot(
                user_id="1",
                session_id="1",
                policy=policy_for_model(settings.name),
                messages=(InputMessage("user", q["question"]),),
                profile_memory="",
                estimated_local_input_tokens=1000,
                included_history_turns=0,
                input_history_trimmed=False,
            )
            state = ChatAttemptState(
                AcceptedMessage("1", "1", str(uuid4()), snapshot),
                MagicMock(),
                MagicMock(),
                AsyncMock(),
            )
            thread = q.get("continues", q["id"])
            history = []
            if q.get("continues") and thread not in active_threads:
                previous = prior_answers.get(thread, {})
                if not previous.get("conversation_delta"):
                    raise RuntimeError("Cannot resume follow-up without saved conversation")
                history = messages_from_dict(previous["conversation_delta"])
            try:
                with tracing_context(enabled=False):
                    result: dict | None = None
                    streamed_chunks = 0
                    async for mode, event in graph.astream(
                        {"messages": [*history, HumanMessage(content=q["question"])]},
                        {"configurable": {"thread_id": thread}, "callbacks": [ledger]},
                        stream_mode=["messages", "values"],
                        context=build_chat_run_dependencies(snapshot, state),
                    ):
                        if mode == "values" and isinstance(event, dict):
                            result = event
                        elif (
                            mode == "messages"
                            and isinstance(event, tuple)
                            and event
                            and isinstance(event[0], BaseMessage)
                            and event[0].text
                        ):
                            streamed_chunks += 1
                    if result is None:
                        raise ValueError("Agent returned no final state")
                validate_protocol(state.protocol_messages)
                final = result["messages"][-1].text
                tools = []
                for message in state.protocol_messages:
                    if (
                        isinstance(message, ToolMessage)
                        and message.name == "retrieve_course_context"
                    ):
                        tools.append(json.loads(message.text))
                passages = [p for t in tools for p in t.get("passages", [])]
                allowed = {p["citation"] for p in passages}
                citations = re.findall(r"\[[^\[\]\n]+, p\. [^\]\n]+\]", final)
                correct = set(q.get("relevant_child_ids", []))
                expected_parents = {index.resolver.children[c]["parent_id"] for c in correct}
                record = {
                    "id": q["id"],
                    "attempt": 1 + sum(row["id"] == q["id"] for row in prior_rows),
                    "question": q["question"],
                    "expected_answer": q["expected_answer"],
                    "answer": final,
                    "retrieval_calls": state.course_retrieval_count,
                    "model_calls": state.model_call_count,
                    "streamed_text_chunks": streamed_chunks,
                    "citations": citations,
                    "citations_from_current_tool": bool(citations) and set(citations) <= allowed,
                    "known_parent_recovered": bool(
                        expected_parents & {p["parent_id"] for p in passages}
                    )
                    if correct
                    else None,
                    "tool_results": tools,
                    "conversation_delta": messages_to_dict(
                        [
                            HumanMessage(content=q["question"]),
                            *state.protocol_messages,
                        ]
                    ),
                    "seconds": time.monotonic() - started,
                    "status": "answered",
                }
                active_threads.add(thread)
                prior_answers[q["id"]] = record
            except Exception as error:  # noqa: BLE001 -- record type only; never print credentials.
                frames = traceback.extract_tb(error.__traceback__)
                record = {
                    "id": q["id"],
                    "status": "failed",
                    "error_type": type(error).__name__,
                    "error_locations": [
                        {"file": Path(f.filename).name, "function": f.name, "line": f.lineno}
                        for f in frames[-3:]
                    ],
                }
            with output.open("a") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            print(
                json.dumps(
                    {
                        k: v
                        for k, v in record.items()
                        if k
                        in {
                            "id",
                            "status",
                            "error_type",
                            "retrieval_calls",
                            "citations_from_current_tool",
                            "known_parent_recovered",
                        }
                    }
                ),
                flush=True,
            )
            write(
                OUTPUT / "cost.json",
                {
                    "prior_usd": PRIOR_SPEND,
                    "this_run_usd": ledger.spent - PRIOR_SPEND,
                    "cumulative_usd": ledger.spent,
                    "cap_usd": CAP,
                    "calls": len(ledger.latest),
                    "chat_cost_basis": "Actual provider usage priced at official rates; not an invoice.",
                    "price_source": "https://api-docs.deepseek.com/quick_start/pricing/",
                },
            )
            if record["status"] == "failed":
                break  # Preserve failure; diagnose before paying for further calls.
    finally:
        await retrieval.aclose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="After diagnosis only; at most one retry per failed case",
    )
    parser.add_argument(
        "--recheck",
        nargs="+",
        default=[],
        help="Recheck named answered cases after quality diagnosis; maximum two attempts per case",
    )
    args = parser.parse_args()
    OUTPUT.mkdir(exist_ok=True)
    index = CourseIndex(index_path())
    questions, cache = questions_and_vectors()
    check_retrieval(index, questions, cache)
    if args.live:
        asyncio.run(
            live(index, questions, cache, retry_failed=args.retry_failed, recheck=args.recheck)
        )


if __name__ == "__main__":
    main()
