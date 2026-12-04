"""Budgeted, cached comparison of embedding retrieval models on fixed labels."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

from .common import ImportProblem, atomic_json, atomic_text, digest_file, read_json

API_URL = "https://openrouter.ai/api/v1/embeddings"
CATALOG_URL = "https://openrouter.ai/api/v1/embeddings/models"
K_VALUES = (1, 5, 10, 20, 40)
BUDGET_USD = 0.50
QUERY_INSTRUCTION = (
    "Instruct: Given a student question in any language, retrieve the programming "
    "course material that fully answers it.\nQuery: "
)

MODEL_CONFIGS = (
    {
        "id": "qwen/qwen3-embedding-4b",
        "label": "Qwen3 4B",
        "query_prefix": QUERY_INSTRUCTION,
    },
    {
        "id": "qwen/qwen3-embedding-8b",
        "label": "Qwen3 8B",
        "query_prefix": QUERY_INSTRUCTION,
    },
    {"id": "openai/text-embedding-3-small", "label": "OpenAI small"},
    {"id": "openai/text-embedding-3-large", "label": "OpenAI large"},
    {"id": "baai/bge-m3", "label": "BGE-M3"},
    {
        "id": "cohere/embed-5-fast",
        "label": "Cohere Embed 5 Fast",
        "document_input_type": "search_document",
        "query_input_type": "search_query",
    },
    {
        "id": "mongodb/voyage-4-lite",
        "label": "Voyage 4 Lite",
        "document_input_type": "document",
        "query_input_type": "query",
    },
    {
        "id": "google/gemini-embedding-001",
        "label": "Gemini Embedding 001",
        "document_input_type": "RETRIEVAL_DOCUMENT",
        "query_input_type": "RETRIEVAL_QUERY",
    },
)


def _jsonl(path: Path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _sha(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _slug(model: str) -> str:
    return model.replace("/", "__").replace(":", "_")


def _load_env(path: Path):
    if (path.stat().st_mode & 0o777) != 0o600:
        raise ImportProblem("openrouter_env_permissions_must_be_600")
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ[key] = value.strip().strip('"').strip("'")
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise ImportProblem("openrouter_api_key_missing")
    return key


def _catalog(api_key: str):
    request = urllib.request.Request(CATALOG_URL, headers={"Authorization": "Bearer " + api_key})
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    return {row["id"]: row for row in payload.get("data", [])}


def audit_labels(corpus_dir: Path, full_bundle: Path, readiness_path: Path):
    questions = read_json(corpus_dir / "multilingual.questions.json")
    corpus_path = corpus_dir / questions["corpus_file"]
    corpus = _jsonl(corpus_path)
    full_children = {row["id"]: row for row in _jsonl(full_bundle / "children.jsonl")}
    readiness = read_json(readiness_path)
    ready_ids = set(readiness["ready_child_ids"])
    corpus_by_id = {row["id"]: row for row in corpus}
    failures = []
    if len(corpus) != 200 or len(corpus_by_id) != 200:
        failures.append("corpus_must_have_200_unique_children")
    if digest_file(corpus_path) != questions["corpus_sha256"]:
        failures.append("corpus_hash_mismatch")
    if len(questions["questions"]) != 30:
        failures.append("question_count_mismatch")
    splits = Counter(row.get("split") for row in questions["questions"])
    if splits != Counter({"dev": 10, "test": 20}):
        failures.append("split_count_mismatch")
    groups = {}
    for question in questions["questions"]:
        groups.setdefault(question["intent_group_id"], set()).add(question["split"])
        if (
            not question.get("question", "").strip()
            or not question.get("expected_answer", "").strip()
        ):
            failures.append("empty_question_or_answer:" + question.get("id", ""))
        labels = question.get("relevant_child_ids", [])
        if not labels:
            failures.append("question_without_relevant_child:" + question["id"])
        evidence_by_child = {row.get("child_id"): row for row in question.get("evidence", [])}
        for child_id in labels:
            child = corpus_by_id.get(child_id)
            current = full_children.get(child_id)
            evidence = evidence_by_child.get(child_id)
            if child is None:
                failures.append("label_not_in_corpus:" + question["id"] + ":" + child_id)
                continue
            if current is None or child_id not in ready_ids:
                failures.append("label_not_currently_ready:" + question["id"] + ":" + child_id)
                continue
            for field in ("parent_id", "source", "text", "body_text"):
                if child.get(field) != current.get(field):
                    failures.append(
                        "current_child_changed:" + question["id"] + ":" + child_id + ":" + field
                    )
            if evidence is None:
                failures.append("missing_evidence:" + question["id"] + ":" + child_id)
            elif (
                evidence.get("parent_id") != child.get("parent_id")
                or evidence.get("source") != child.get("source")
                or evidence.get("body_text") != child.get("body_text")
            ):
                failures.append("evidence_mismatch:" + question["id"] + ":" + child_id)
    for group, group_splits in groups.items():
        if len(group_splits) != 1:
            failures.append("intent_group_crosses_split:" + group)
    return {
        "schema_version": 1,
        "corpus_sha256": digest_file(corpus_path),
        "corpus_children": len(corpus),
        "questions": len(questions["questions"]),
        "split_counts": dict(sorted(splits.items())),
        "snapshot_id": readiness["snapshot_id"],
        "id_and_source_binding_passed": not failures,
        "manual_evidence_review": "passed_no_obvious_ambiguity",
        "native_speaker_review": False,
        "failures": failures,
    }


def _write_gzip_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temp = Path(temporary.name)
    try:
        with gzip.open(temp, "wt", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()


def _read_gzip_json(path: Path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


class OpenRouterEmbeddingClient:
    def __init__(self, api_key: str, catalog: dict, output: Path):
        self.api_key = api_key
        self.catalog = catalog
        self.output = output
        self.ledger_path = output / "ledger.json"
        if self.ledger_path.is_file():
            self.ledger = read_json(self.ledger_path)
        else:
            smoke = output.parent / "embedding-single-smoke-20261124/result.json"
            smoke_cost = read_json(smoke).get("actual_cost_usd", 0) if smoke.is_file() else 0
            self.ledger = {
                "schema_version": 1,
                "budget_usd": BUDGET_USD,
                "prior_single_call_cost_usd": smoke_cost,
                "entries": [],
            }
            self._save_ledger()

    def _spent(self):
        return float(self.ledger["prior_single_call_cost_usd"]) + sum(
            float(row.get("cost_usd", 0)) for row in self.ledger["entries"]
        )

    def _save_ledger(self):
        self.ledger["actual_spent_usd"] = self._spent()
        atomic_json(self.ledger_path, self.ledger)

    def _estimate(self, model: str, texts: list[str]):
        rate = float(self.catalog[model]["pricing"]["prompt"])
        conservative_tokens = sum(max(1, len(text.encode("utf-8")) // 2 + 16) for text in texts)
        return conservative_tokens * rate

    def embed(
        self,
        *,
        model: str,
        texts: list[str],
        role: str,
        input_type: str | None,
        cache_path: Path,
    ):
        input_hash = _sha(texts)
        config_hash = _sha({"model": model, "role": role, "input_type": input_type})
        if cache_path.is_file():
            cached = _read_gzip_json(cache_path)
            if (
                cached.get("input_sha256") != input_hash
                or cached.get("config_sha256") != config_hash
            ):
                raise ImportProblem("embedding_cache_binding_mismatch")
            return cached
        estimate = self._estimate(model, texts)
        if self._spent() + estimate > self.ledger["budget_usd"]:
            raise ImportProblem("embedding_budget_insufficient_before_call")
        body = {"model": model, "input": texts, "encoding_format": "float"}
        if input_type:
            body["input_type"] = input_type
        last_error = None
        for attempt in range(2):
            started = time.monotonic()
            request = urllib.request.Request(
                API_URL,
                data=json.dumps(body).encode(),
                method="POST",
                headers={
                    "Authorization": "Bearer " + self.api_key,
                    "Content-Type": "application/json",
                    "X-Title": "AI-teaching-agent embedding comparison",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    payload = json.load(response)
                vectors = payload.get("data", [])
                vectors.sort(key=lambda row: row.get("index", -1))
                values = [row.get("embedding") for row in vectors]
                if len(values) != len(texts) or not values:
                    raise ValueError("embedding_response_count_mismatch")
                dimensions = len(values[0])
                if dimensions < 1 or any(
                    len(vector) != dimensions
                    or not all(
                        isinstance(value, (int, float)) and math.isfinite(value) for value in vector
                    )
                    for vector in values
                ):
                    raise ValueError("invalid_embedding_vector")
                usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                cost = usage.get("cost")
                if not isinstance(cost, (int, float)):
                    cost = int(usage.get("prompt_tokens", usage.get("total_tokens", 0))) * float(
                        self.catalog[model]["pricing"]["prompt"]
                    )
                entry = {
                    "model": model,
                    "role": role,
                    "input_count": len(texts),
                    "attempt": attempt + 1,
                    "state": "ok",
                    "request_id": payload.get("id"),
                    "prompt_tokens": usage.get("prompt_tokens", usage.get("total_tokens")),
                    "cost_usd": cost,
                    "duration_seconds": round(time.monotonic() - started, 6),
                }
                self.ledger["entries"].append(entry)
                self._save_ledger()
                cached = {
                    "schema_version": 1,
                    "model_requested": model,
                    "model_returned": payload.get("model"),
                    "provider": payload.get("provider"),
                    "role": role,
                    "input_type": input_type,
                    "input_sha256": input_hash,
                    "config_sha256": config_hash,
                    "dimensions": dimensions,
                    "usage": usage,
                    "request_id": payload.get("id"),
                    "vectors": values,
                }
                _write_gzip_json(cache_path, cached)
                return cached
            except (urllib.error.URLError, TimeoutError, ValueError) as error:
                status = error.code if isinstance(error, urllib.error.HTTPError) else None
                error_code = "http_" + str(status) if status is not None else type(error).__name__
                self.ledger["entries"].append(
                    {
                        "model": model,
                        "role": role,
                        "input_count": len(texts),
                        "attempt": attempt + 1,
                        "state": "failed",
                        "error": error_code,
                        "cost_usd": 0,
                        "duration_seconds": round(time.monotonic() - started, 6),
                    }
                )
                self._save_ledger()
                last_error = error_code
        raise ImportProblem("embedding_call_failed_after_retry:" + str(last_error))


def _normalise(vector):
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        raise ImportProblem("zero_embedding_vector")
    return [value / norm for value in vector]


def _rank(documents, query):
    query = _normalise(query)
    scored = []
    for child_id, vector in documents:
        normal = _normalise(vector)
        scored.append((sum(a * b for a, b in zip(normal, query)), child_id))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [child_id for _, child_id in scored]


def calculate_metrics(results: list[dict]):
    count = len(results)
    if not count:
        raise ImportProblem("empty_retrieval_results")
    metrics = {}
    for k in K_VALUES:
        metrics["hit_at_" + str(k)] = sum(row["min_relevant_rank"] <= k for row in results) / count
        metrics["recall_at_" + str(k)] = (
            sum(
                sum(rank <= k for rank in row["relevant_ranks"].values())
                / len(row["relevant_ranks"])
                for row in results
            )
            / count
        )
    metrics["mrr"] = sum(1 / row["min_relevant_rank"] for row in results) / count
    return metrics


def _model_vectors(client, output, model_config, corpus, questions, split, *, batch_size=50):
    model = model_config["id"]
    cache_root = output / "vectors" / _slug(model)
    document_vectors = []
    for offset in range(0, len(corpus), batch_size):
        batch = corpus[offset : offset + batch_size]
        cached = client.embed(
            model=model,
            texts=[row["text"] for row in batch],
            role="document",
            input_type=model_config.get("document_input_type"),
            cache_path=cache_root / f"documents-{offset // batch_size:03d}.json.gz",
        )
        document_vectors.extend(cached["vectors"])
    selected = [row for row in questions if row["split"] == split]
    query_texts = [model_config.get("query_prefix", "") + row["question"] for row in selected]
    query_cache = client.embed(
        model=model,
        texts=query_texts,
        role=split + "_query",
        input_type=model_config.get("query_input_type"),
        cache_path=cache_root / (split + "-queries.json.gz"),
    )
    if len(document_vectors) != len(corpus):
        raise ImportProblem("document_vector_count_mismatch")
    dimensions = len(document_vectors[0])
    if dimensions != query_cache["dimensions"]:
        raise ImportProblem("query_document_dimension_mismatch")
    ranked_results = []
    documents = [(row["id"], vector) for row, vector in zip(corpus, document_vectors)]
    for question, query_vector in zip(selected, query_cache["vectors"]):
        ranking = _rank(documents, query_vector)
        ranks = {
            child_id: ranking.index(child_id) + 1 for child_id in question["relevant_child_ids"]
        }
        ranked_results.append(
            {
                "question_id": question["id"],
                "split": split,
                "languages": question["languages"],
                "category": question["category"],
                "relevant_child_ids": question["relevant_child_ids"],
                "relevant_ranks": ranks,
                "min_relevant_rank": min(ranks.values()),
                "top_40_child_ids": ranking[:40],
            }
        )
    return {
        "model": model,
        "label": model_config["label"],
        "dimensions": dimensions,
        "split": split,
        "configuration": {key: value for key, value in model_config.items() if key != "label"},
        "metrics": calculate_metrics(ranked_results),
        "questions": ranked_results,
    }


def _fmt(value):
    return f"{value * 100:.1f}%"


def _svg_line(results, path):
    width, height = 1040, 620
    left, right, top, bottom = 80, 260, 40, 70
    plot_w, plot_h = width - left - right, height - top - bottom
    colors = (
        "#2563eb",
        "#dc2626",
        "#059669",
        "#7c3aed",
        "#d97706",
        "#0891b2",
        "#be185d",
        "#4d7c0f",
    )
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Formal test Hit at K by embedding model">',
        '<rect width="100%" height="100%" fill="white"/>',
        '<text x="80" y="24" font-family="sans-serif" font-size="18" font-weight="500">Formal test Hit@K</text>',
    ]
    for tick in range(0, 11, 2):
        y = top + plot_h * (1 - tick / 10)
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w}" y2="{y:.1f}" stroke="#e5e7eb"/>'
        )
        parts.append(
            f'<text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" font-family="sans-serif" font-size="12">{tick * 10}%</text>'
        )
    for index, k in enumerate(K_VALUES):
        x = left + plot_w * index / (len(K_VALUES) - 1)
        parts.append(
            f'<text x="{x:.1f}" y="{top + plot_h + 28}" text-anchor="middle" font-family="sans-serif" font-size="12">{k}</text>'
        )
    parts.append(
        f'<text x="{left + plot_w / 2:.1f}" y="{height - 18}" text-anchor="middle" font-family="sans-serif" font-size="13">K (retrieved children)</text>'
    )
    for series_index, result in enumerate(results):
        color = colors[series_index % len(colors)]
        points = []
        for index, k in enumerate(K_VALUES):
            value = result["metrics"]["hit_at_" + str(k)]
            x = left + plot_w * index / (len(K_VALUES) - 1)
            y = top + plot_h * (1 - value)
            points.append((x, y, value))
        coordinates = " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in points)
        parts.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2.5" points="{coordinates}"/>'
        )
        for x, y, value in points:
            parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{color}"><title>{result["label"]}: {value * 100:.1f}%</title></circle>'
            )
        ly = top + 18 + series_index * 29
        parts.append(
            f'<line x1="{left + plot_w + 28}" y1="{ly - 4}" x2="{left + plot_w + 53}" y2="{ly - 4}" stroke="{color}" stroke-width="3"/>'
        )
        parts.append(
            f'<text x="{left + plot_w + 61}" y="{ly}" font-family="sans-serif" font-size="12">{result["label"]}</text>'
        )
    parts.append("</svg>")
    atomic_text(path, "".join(parts))


def _svg_bar(results, path):
    width, height = 1120, 660
    left, right, top, bottom = 80, 30, 50, 160
    plot_w, plot_h = width - left - right, height - top - bottom
    keys = ((5, "#2563eb"), (10, "#059669"), (20, "#d97706"))
    group_w = plot_w / len(results)
    bar_w = group_w / 5
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Formal test Hit at 5, 10 and 20 by embedding model">',
        '<rect width="100%" height="100%" fill="white"/>',
        '<text x="80" y="26" font-family="sans-serif" font-size="18" font-weight="500">Formal test Hit@5 / Hit@10 / Hit@20</text>',
    ]
    for tick in range(0, 11, 2):
        y = top + plot_h * (1 - tick / 10)
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w}" y2="{y:.1f}" stroke="#e5e7eb"/>'
        )
        parts.append(
            f'<text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" font-family="sans-serif" font-size="12">{tick * 10}%</text>'
        )
    for model_index, result in enumerate(results):
        center = left + group_w * (model_index + 0.5)
        for bar_index, (k, color) in enumerate(keys):
            value = result["metrics"]["hit_at_" + str(k)]
            x = center + (bar_index - 1) * bar_w - bar_w * 0.42
            y = top + plot_h * (1 - value)
            h = plot_h * value
            parts.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w * 0.84:.1f}" height="{h:.1f}" fill="{color}"><title>{result["label"]} Hit@{k}: {value * 100:.1f}%</title></rect>'
            )
        parts.append(
            f'<text x="{center:.1f}" y="{top + plot_h + 22}" text-anchor="end" transform="rotate(-35 {center:.1f} {top + plot_h + 22})" font-family="sans-serif" font-size="12">{result["label"]}</text>'
        )
    legend_x = left + 10
    for index, (k, color) in enumerate(keys):
        x = legend_x + index * 110
        parts.append(f'<rect x="{x}" y="{height - 35}" width="14" height="14" fill="{color}"/>')
        parts.append(
            f'<text x="{x + 20}" y="{height - 23}" font-family="sans-serif" font-size="12">Hit@{k}</text>'
        )
    parts.append("</svg>")
    atomic_text(path, "".join(parts))


def _write_report(output: Path, results, ledger, unavailable, full_bundle):
    test_results = [row for row in results if row["split"] == "test"]
    lines = [
        "# Embedding 模型对比测试\n",
        "本报告比较固定 200 个子块与固定 20 道正式多语言问题；不包含翻译、rewrite 或 rerank。\n",
        "![Hit@K](hit-at-k.svg)\n",
        "![Hit comparison](hit-bars.svg)\n",
        "## 正式测试指标\n",
        "| 模型 | 维度 | Hit@1 | Hit@5 | Hit@10 | Hit@20 | Hit@40 | Recall@10 | MRR |\n",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n",
    ]
    for row in test_results:
        metric = row["metrics"]
        lines.append(
            f"| {row['label']} | {row['dimensions']} | {_fmt(metric['hit_at_1'])} | {_fmt(metric['hit_at_5'])} | {_fmt(metric['hit_at_10'])} | {_fmt(metric['hit_at_20'])} | {_fmt(metric['hit_at_40'])} | {_fmt(metric['recall_at_10'])} | {metric['mrr']:.3f} |\n"
        )
    question_by_id = {}
    for result in test_results:
        for question in result["questions"]:
            stored = question_by_id.setdefault(
                question["question_id"],
                {
                    "languages": question["languages"],
                    "category": question["category"],
                    "ranks": {},
                },
            )
            stored["ranks"][result["label"]] = question["min_relevant_rank"]
    lines.extend(
        [
            "\n## 逐题正确子块最佳排名\n",
            "数值是该题任一正确子块首次出现的位置；大于 K 即表示该题在 Hit@K 下失败。\n",
            "| 题目 | 语言 | 类别 | " + " | ".join(row["label"] for row in test_results) + " |\n",
            "| --- | --- | --- | " + " | ".join("---:" for _ in test_results) + " |\n",
        ]
    )
    csv_lines = [
        "question_id,languages,category,"
        + ",".join(json.dumps(row["label"]) for row in test_results)
        + "\n"
    ]
    for question_id in sorted(question_by_id):
        row = question_by_id[question_id]
        ranks = [row["ranks"][result["label"]] for result in test_results]
        lines.append(
            f"| {question_id} | {'/'.join(row['languages'])} | {row['category']} | "
            + " | ".join(str(rank) for rank in ranks)
            + " |\n"
        )
        csv_lines.append(
            ",".join(
                [
                    question_id,
                    json.dumps("/".join(row["languages"]), ensure_ascii=False),
                    json.dumps(row["category"], ensure_ascii=False),
                    *(str(rank) for rank in ranks),
                ]
            )
            + "\n"
        )
    atomic_text(output / "per-question-ranks.csv", "".join(csv_lines))
    costs = Counter()
    durations = Counter()
    retries = Counter()
    for entry in ledger["entries"]:
        costs[entry["model"]] += float(entry.get("cost_usd", 0))
        durations[entry["model"]] += float(entry.get("duration_seconds", 0))
        if entry.get("attempt", 1) > 1:
            retries[entry["model"]] += 1
    full_children = _jsonl(full_bundle / "children.jsonl")
    strict_ready = set(
        read_json(output.parent / "readiness-audit-20261124/final-27.json")["ready_child_ids"]
    )
    ready_tokens = sum(row["token_count"] for row in full_children if row["id"] in strict_ready)
    all_tokens = sum(row["token_count"] for row in full_children)
    lines.extend(
        [
            "\n## 费用与调用\n",
            "| 模型 | 实付费用（美元） | API 耗时（秒） | 重试次数 | 按严格可用 1,612 子块估算 | 按全部 4,970 子块估算 |\n",
            "| --- | ---: | ---: | ---: | ---: | ---: |\n",
        ]
    )
    catalog = read_json(output / "catalog.json")["models"]
    catalog_by_id = {row["id"]: row for row in catalog}
    for row in test_results:
        model = row["model"]
        rate = float(catalog_by_id[model]["pricing"]["prompt"])
        lines.append(
            f"| {row['label']} | ${costs[model]:.8f} | {durations[model]:.2f} | {retries[model]} | ${ready_tokens * rate:.6f} | ${all_tokens * rate:.6f} |\n"
        )
    lines.extend(
        [
            f"\n累计实付（含单块验证）：**${ledger['actual_spent_usd']:.8f} / ${ledger['budget_usd']:.2f}**。\n",
            "全量估算使用现有固定 tokenizer 的 token_count；不同供应商 tokenizer 不同，因此只是量级估算。\n",
            "\n## 当前不可测试的候选\n",
        ]
    )
    for item in unavailable:
        lines.append(f"- `{item['candidate']}`：{item['reason']}\n")
    lines.extend(
        [
            "\n## 限制\n",
            "- 每种语言题量很少且题目主题不同，不能据此宣称某模型更擅长某一种语言。\n",
            "- 这是 200 个候选子块的探索性召回测试，不能直接代表全量检索效果。\n",
            "- 多语言问题由 AI 编写，尚未经过各语言母语者独立复核。\n",
            "- 本轮只比较纯 embedding 召回，没有 rerank。\n",
        ]
    )
    atomic_text(output / "report.md", "".join(lines))


def run(args):
    output = args.output.absolute()
    output.mkdir(parents=True, exist_ok=True)
    audit = audit_labels(args.corpus, args.bundle, args.readiness)
    atomic_json(output / "label-audit.json", audit)
    if audit["failures"]:
        raise ImportProblem("embedding_label_audit_failed")
    if args.phase == "audit":
        print(json.dumps(audit, ensure_ascii=False))
        return
    api_key = _load_env(args.env)
    live_catalog = _catalog(api_key)
    unavailable = []
    for candidate in ("qwen/qwen3-embedding-0.6b", "harrier embedding family"):
        if candidate not in live_catalog:
            unavailable.append(
                {
                    "candidate": candidate,
                    "reason": "OpenRouter 当前 embeddings 模型目录未提供",
                }
            )
    missing = [row["id"] for row in MODEL_CONFIGS if row["id"] not in live_catalog]
    if missing:
        raise ImportProblem("configured_embedding_model_unavailable:" + ",".join(missing))
    catalog_rows = [live_catalog[row["id"]] for row in MODEL_CONFIGS]
    atomic_json(output / "catalog.json", {"schema_version": 1, "models": catalog_rows})
    config_hash = _sha(MODEL_CONFIGS)
    config_path = output / "configuration.json"
    if config_path.is_file() and read_json(config_path)["config_sha256"] != config_hash:
        raise ImportProblem("embedding_configuration_changed_after_freeze")
    atomic_json(
        config_path,
        {
            "schema_version": 1,
            "config_sha256": config_hash,
            "models": MODEL_CONFIGS,
            "k_values": K_VALUES,
            "corpus_children": 200,
            "dev_questions": 10,
            "test_questions": 20,
        },
    )
    client = OpenRouterEmbeddingClient(api_key, live_catalog, output)
    corpus = _jsonl(args.corpus / "children.jsonl")
    questions = read_json(args.corpus / "multilingual.questions.json")["questions"]
    results_path = output / "results.json"
    existing = read_json(results_path).get("results", []) if results_path.is_file() else []
    by_key = {(row["model"], row["split"]): row for row in existing}
    for model_config in MODEL_CONFIGS:
        key = (model_config["id"], args.phase)
        if key not in by_key:
            result = _model_vectors(client, output, model_config, corpus, questions, args.phase)
            by_key[key] = result
            atomic_json(
                results_path,
                {
                    "schema_version": 1,
                    "config_sha256": config_hash,
                    "results": list(by_key.values()),
                },
            )
    if args.phase == "test":
        missing_dev = [row["id"] for row in MODEL_CONFIGS if (row["id"], "dev") not in by_key]
        if missing_dev:
            raise ImportProblem("test_requires_completed_dev_phase")
        test_results = [by_key[(row["id"], "test")] for row in MODEL_CONFIGS]
        _svg_line(test_results, output / "hit-at-k.svg")
        _svg_bar(test_results, output / "hit-bars.svg")
        _write_report(
            output,
            list(by_key.values()),
            client.ledger,
            unavailable,
            args.bundle,
        )
        atomic_json(
            output / "summary.json",
            {
                "schema_version": 1,
                "config_sha256": config_hash,
                "budget": client.ledger,
                "unavailable_candidates": unavailable,
                "formal_test": test_results,
            },
        )
    print(
        json.dumps(
            {
                "phase": args.phase,
                "models": len(MODEL_CONFIGS),
                "actual_spent_usd": client.ledger["actual_spent_usd"],
                "budget_usd": client.ledger["budget_usd"],
            },
            ensure_ascii=False,
        )
    )


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("audit", "dev", "test"))
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--readiness", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--env",
        type=Path,
        default=Path("/home/ruyi/.local/share/ai-teaching-runtime/openrouter.env"),
    )
    args = parser.parse_args(argv)
    try:
        run(args)
        return 0
    except ImportProblem as error:
        print("Embedding comparison error: " + str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
