"""Create a cached OpenRouter embedding package for strict-ready children only."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from .common import ImportProblem, atomic_json, atomic_text, digest_file, read_json
from .embedding_comparison import (
    BUDGET_USD,
    OpenRouterEmbeddingClient,
    _catalog,
    _jsonl,
    _load_env,
    _read_gzip_json,
    _slug,
    _write_gzip_json,
)

MODEL = "openai/text-embedding-3-large"
BATCH_SIZE = 50
SHARD_SIZE = 50


def _verify_existing(output: Path):
    manifest = read_json(output / "manifest.json")
    for name, expected in manifest["file_hashes"].items():
        path = output / name
        if not path.is_file() or digest_file(path) != expected:
            raise ImportProblem("full_embedding_artifact_hash_mismatch")
    return manifest


def _load_reusable_vectors(comparison: Path, evaluation: Path, children_by_id: dict):
    evaluation_children = _jsonl(evaluation / "children.jsonl")
    vector_dir = comparison / "vectors" / _slug(MODEL)
    vectors = []
    for path in sorted(vector_dir.glob("documents-*.json.gz")):
        cached = _read_gzip_json(path)
        if cached.get("model_requested") != MODEL or cached.get("role") != "document":
            raise ImportProblem("comparison_vector_model_or_role_mismatch")
        vectors.extend(cached["vectors"])
    if len(vectors) != len(evaluation_children):
        raise ImportProblem("comparison_vector_count_mismatch")
    reusable = {}
    for child, vector in zip(evaluation_children, vectors):
        current = children_by_id.get(child["id"])
        if current is None or current.get("text") != child.get("text"):
            raise ImportProblem("comparison_child_not_current")
        reusable[child["id"]] = vector
    return reusable


def run(args):
    output = args.output.absolute()
    if (output / "manifest.json").is_file():
        manifest = _verify_existing(output)
        print(
            json.dumps(
                {
                    "reused": True,
                    "children": manifest["children"],
                    "dimensions": manifest["dimensions"],
                    "actual_cost_usd": manifest["cost"]["new_embedding_cost_usd"],
                }
            )
        )
        return
    output.mkdir(parents=True, exist_ok=True)
    input_manifest = read_json(args.inputs / "manifest.json")
    readiness = read_json(args.inputs / "readiness.json")
    children = _jsonl(args.inputs / "children.jsonl")
    parents = _jsonl(args.inputs / "parents.jsonl")
    if len(children) != readiness["summary"]["ready_children"] or len(children) != 1612:
        raise ImportProblem("strict_ready_child_count_mismatch")
    if len(parents) != readiness["summary"]["ready_parents"] or len(parents) != 605:
        raise ImportProblem("strict_ready_parent_count_mismatch")
    if {row["id"] for row in children} != set(readiness["ready_child_ids"]):
        raise ImportProblem("strict_ready_child_identity_mismatch")
    if any(row.get("quality") != "usable" or not row.get("eligible") for row in children):
        raise ImportProblem("non_usable_child_in_embedding_inputs")
    children_by_id = {row["id"]: row for row in children}
    reusable = _load_reusable_vectors(args.comparison, args.evaluation, children_by_id)
    comparison_ledger = read_json(args.comparison / "ledger.json")
    if not (output / "ledger.json").is_file():
        atomic_json(
            output / "ledger.json",
            {
                "schema_version": 1,
                "budget_usd": BUDGET_USD,
                "prior_single_call_cost_usd": comparison_ledger["actual_spent_usd"],
                "prior_cost_source": str(args.comparison / "ledger.json"),
                "entries": [],
                "actual_spent_usd": comparison_ledger["actual_spent_usd"],
            },
        )
    api_key = _load_env(args.env)
    catalog = _catalog(api_key)
    if MODEL not in catalog:
        raise ImportProblem("selected_embedding_model_unavailable")
    client = OpenRouterEmbeddingClient(api_key, catalog, output)
    vectors_by_id = dict(reusable)
    remaining = [row for row in children if row["id"] not in vectors_by_id]
    cache_root = output / "api-cache"
    for offset in range(0, len(remaining), BATCH_SIZE):
        batch = remaining[offset : offset + BATCH_SIZE]
        cached = client.embed(
            model=MODEL,
            texts=[row["text"] for row in batch],
            role="full_document",
            input_type=None,
            cache_path=cache_root / f"documents-{offset // BATCH_SIZE:03d}.json.gz",
        )
        for child, vector in zip(batch, cached["vectors"]):
            vectors_by_id[child["id"]] = vector
    if set(vectors_by_id) != set(children_by_id):
        raise ImportProblem("full_embedding_vector_coverage_mismatch")
    dimensions = {len(vector) for vector in vectors_by_id.values()}
    if dimensions != {3072}:
        raise ImportProblem("full_embedding_dimension_mismatch")
    metadata_lines = []
    vector_files = []
    for offset in range(0, len(children), SHARD_SIZE):
        batch = children[offset : offset + SHARD_SIZE]
        shard_name = f"vectors-{offset // SHARD_SIZE:03d}.json.gz"
        shard_path = output / "vectors" / shard_name
        records = []
        for index, child in enumerate(batch):
            records.append(
                {
                    "child_id": child["id"],
                    "parent_id": child["parent_id"],
                    "vector": vectors_by_id[child["id"]],
                }
            )
            metadata = {
                **child,
                "embedding_model": MODEL,
                "embedding_dimensions": 3072,
                "vector_shard": "vectors/" + shard_name,
                "vector_index": index,
                "text_sha256": digest_text(child["text"]),
            }
            metadata_lines.append(json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n")
        _write_gzip_json(shard_path, records)
        vector_files.append(shard_path)
    atomic_text(output / "children.jsonl", "".join(metadata_lines))
    shutil.copyfile(args.inputs / "parents.jsonl", output / "parents.jsonl")
    shutil.copyfile(args.inputs / "readiness.json", output / "readiness.json")
    final_ledger = read_json(output / "ledger.json")
    new_cost = sum(float(row.get("cost_usd", 0)) for row in final_ledger["entries"])
    new_prompt_tokens = sum(
        int(row.get("prompt_tokens") or 0)
        for row in final_ledger["entries"]
        if row.get("state") == "ok"
    )
    report = {
        "schema_version": 1,
        "snapshot_id": input_manifest["snapshot_id"],
        "model": MODEL,
        "dimensions": 3072,
        "children": len(children),
        "parents": len(parents),
        "reused_evaluation_vectors": len(reusable),
        "newly_embedded_children": len(remaining),
        "new_prompt_tokens": new_prompt_tokens,
        "new_embedding_cost_usd": new_cost,
        "cumulative_experiment_and_embedding_cost_usd": final_ledger["actual_spent_usd"],
        "budget_usd": final_ledger["budget_usd"],
        "api_calls": len(final_ledger["entries"]),
        "failed_calls": sum(row.get("state") != "ok" for row in final_ledger["entries"]),
        "quarantined_children_embedded": 0,
        "intentional_non_indexable_children_embedded": 0,
    }
    atomic_json(output / "report.json", report)
    manifest = {
        "schema_version": 1,
        "artifact_type": "strict_ready_child_embeddings",
        "snapshot_id": input_manifest["snapshot_id"],
        "source_embedding_inputs_sha256": digest_file(args.inputs / "manifest.json"),
        "model": MODEL,
        "dimensions": 3072,
        "children": len(children),
        "parents": len(parents),
        "vector_shards": len(vector_files),
        "cost": report,
        "publishable": False,
        "file_hashes": {
            path.relative_to(output).as_posix(): digest_file(path)
            for path in sorted(output.rglob("*"))
            if path.is_file() and path.name != "manifest.json"
        },
    }
    atomic_json(output / "manifest.json", manifest)
    _verify_existing(output)
    print(
        json.dumps(
            {
                "reused": False,
                "children": len(children),
                "parents": len(parents),
                "dimensions": 3072,
                "reused_vectors": len(reusable),
                "new_vectors": len(remaining),
                "new_cost_usd": new_cost,
                "cumulative_cost_usd": final_ledger["actual_spent_usd"],
            },
            ensure_ascii=False,
        )
    )


def digest_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--comparison", type=Path, required=True)
    parser.add_argument("--evaluation", type=Path, required=True)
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
        print("Full embedding error: " + str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
