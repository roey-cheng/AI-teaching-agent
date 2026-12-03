"""Select a small, deterministic, source-grounded embedding evaluation set."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from collections import Counter
from copy import deepcopy
from pathlib import Path

from .chunk_resolve import ParentResolver
from .common import (
    ImportProblem,
    atomic_json,
    atomic_text,
    digest_file,
    read_json,
    safe_source,
)

RARE_KINDS = ("diagram", "table", "code", "output", "question")


def _records(path: Path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _token_bin(value: int) -> str:
    if value <= 64:
        return "1-64"
    if value <= 128:
        return "65-128"
    if value <= 256:
        return "129-256"
    return "257-512"


def _stable_rank(identifier: str) -> str:
    return hashlib.sha256(identifier.encode()).hexdigest()


def build_evaluation_set(pool: Path, full_bundle: Path, output: Path, *, size: int = 200):
    """Choose one real child per parent, balanced across sources, types and sizes."""
    pool, full_bundle, output = Path(pool), Path(full_bundle), Path(output).absolute()
    if not 1 <= size <= 500:
        raise ImportProblem("invalid_embedding_evaluation_size")
    if output.exists():
        saved = read_json(output / "selection.json")
        if saved.get("requested_size") != size:
            raise ImportProblem("evaluation_output_has_different_selection")
        ParentResolver(output)
        return {**saved, "reused": True}
    resolver = ParentResolver(pool)
    full_manifest = read_json(full_bundle / "manifest.json")
    if resolver.snapshot_id != full_manifest.get("snapshot_id"):
        raise ImportProblem("evaluation_snapshot_mismatch")
    if digest_file(full_bundle / "units.jsonl") != full_manifest["file_hashes"]["units.jsonl"]:
        raise ImportProblem("evaluation_units_hash_mismatch")
    units = {row["id"]: row for row in _records(full_bundle / "units.jsonl")}
    eligible = [
        child
        for child in resolver.children.values()
        if child.get("eligible")
        and child.get("quality") == "usable"
        and child.get("body_text", "").strip()
    ]
    if len(eligible) < size:
        raise ImportProblem("insufficient_embedding_evaluation_candidates")

    def profile(child):
        kinds = sorted({units[uid]["kind"] for uid in child["unit_ids"] if uid in units})
        return {
            "source": child["source"],
            "token_bin": _token_bin(child["token_count"]),
            "kinds": kinds,
            "cross_page": len(
                {ref["page"] for ref in resolver.parents[child["parent_id"]]["source_refs"]}
            )
            > 1,
        }

    profiles = {child["id"]: profile(child) for child in eligible}
    by_parent = {}
    for child in eligible:
        by_parent.setdefault(child["parent_id"], []).append(child)
    representatives = []
    for children in by_parent.values():
        children.sort(
            key=lambda child: (
                -sum(kind in RARE_KINDS for kind in profiles[child["id"]]["kinds"]),
                abs(child["token_count"] - 160),
                _stable_rank(child["id"]),
            )
        )
        representatives.append(children[0])
    if len(representatives) < size:
        raise ImportProblem("insufficient_distinct_evaluation_parents")

    selected = {}

    def add(child, reason):
        if len(selected) < size and child["id"] not in selected:
            selected[child["id"]] = reason

    # Every document and every confirmed cross-page parent is represented first.
    for source in sorted({child["source"] for child in representatives}):
        options = [c for c in representatives if c["source"] == source]
        options.sort(key=lambda c: (-c["token_count"], _stable_rank(c["id"])))
        add(options[0], "source_coverage")
    for child in sorted(representatives, key=lambda c: _stable_rank(c["id"])):
        if profiles[child["id"]]["cross_page"]:
            add(child, "cross_page_parent")
    for kind in RARE_KINDS:
        options = [c for c in representatives if kind in profiles[c["id"]]["kinds"]]
        options.sort(key=lambda c: (-c["token_count"], _stable_rank(c["id"])))
        for child in options[: min(12, len(options))]:
            add(child, "content_type:" + kind)

    source_counts = Counter(profiles[cid]["source"] for cid in selected)
    bin_counts = Counter(profiles[cid]["token_bin"] for cid in selected)
    kind_counts = Counter(kind for cid in selected for kind in profiles[cid]["kinds"])
    remaining = [c for c in representatives if c["id"] not in selected]
    while len(selected) < size:
        remaining.sort(
            key=lambda child: (
                source_counts[child["source"]],
                bin_counts[profiles[child["id"]]["token_bin"]],
                sum(kind_counts[kind] for kind in profiles[child["id"]]["kinds"]),
                _stable_rank(child["id"]),
            )
        )
        child = remaining.pop(0)
        add(child, "balanced_fill")
        source_counts[child["source"]] += 1
        bin_counts[profiles[child["id"]]["token_bin"]] += 1
        kind_counts.update(profiles[child["id"]]["kinds"])

    children = [resolver.children[cid] for cid in selected]
    children.sort(key=lambda row: (row["source"], row["parent_id"], row["id"]))
    parents = []
    for child in children:
        parent = deepcopy(resolver.parents[child["parent_id"]])
        parent["child_ids"] = [child["id"]]
        parents.append(parent)
    report = {
        "schema_version": 1,
        "selection_policy": "embedding-evaluation-balanced-v1",
        "snapshot_id": resolver.snapshot_id,
        "candidate_children": len(eligible),
        "candidate_parents": len(by_parent),
        "requested_size": size,
        "selected_children": len(children),
        "selected_parents": len(parents),
        "sources": dict(sorted(Counter(c["source"] for c in children).items())),
        "token_bins": dict(
            sorted(Counter(profiles[c["id"]]["token_bin"] for c in children).items())
        ),
        "content_kinds": dict(
            sorted(Counter(k for c in children for k in profiles[c["id"]]["kinds"]).items())
        ),
        "cross_page_parents": sum(profiles[c["id"]]["cross_page"] for c in children),
        "selection_reasons": dict(sorted(Counter(selected[c["id"]] for c in children).items())),
        "children": [
            {
                "child_id": c["id"],
                "parent_id": c["parent_id"],
                "source": c["source"],
                "token_count": c["token_count"],
                **profiles[c["id"]],
            }
            for c in children
        ],
        "embeddings_generated": False,
        "semantic_retrieval_evaluated": False,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".embedding-eval-", dir=output.parent))
    try:
        for name, rows in (("parents.jsonl", parents), ("children.jsonl", children)):
            atomic_text(
                stage / name,
                "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
            )
        atomic_json(stage / "selection.json", report)
        tokenizer = resolver.manifest["tokenizer"]
        target = safe_source(stage, tokenizer["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(safe_source(pool, tokenizer["path"]), target)
        manifest = {
            "schema_version": 1,
            "artifact_type": "embedding_evaluation_inputs",
            "snapshot_id": resolver.snapshot_id,
            "source_manifest_sha256": digest_file(full_bundle / "manifest.json"),
            "candidate_pool_manifest_sha256": digest_file(pool / "manifest.json"),
            "config": resolver.manifest["config"],
            "sources": resolver.manifest["sources"],
            "tokenizer": tokenizer,
            "publishable": False,
            "embedding_model": {
                "name": "Qwen/Qwen3-Embedding-0.6B",
                "revision": "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3",
            },
            "file_hashes": {
                path.relative_to(stage).as_posix(): digest_file(path)
                for path in sorted(stage.rglob("*"))
                if path.is_file()
            },
        }
        atomic_json(stage / "manifest.json", manifest)
        ParentResolver(stage)
        stage.rename(output)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return {**report, "reused": False}
