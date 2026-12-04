"""Twenty supplied-hit cases test ID resolution, NOT semantic retrieval accuracy.

The fixtures deliberately supply ranked IDs. No query, embedding, vector index,
or ranking model participates in these tests.
"""

import json
from copy import deepcopy

import pytest

from course_import.chunk_resolve import ParentResolver
from course_import.chunk_schema import ChunkConfig
from course_import.common import ImportProblem, atomic_json, digest_file

SNAPSHOT = "fixture-snapshot-v1"


def _write_jsonl(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def _bundle(tmp_path):
    parents, children = [], []
    # D is an unusable child, E an oversize parent, and F a parent whose quality
    # is not usable. E/F's child flags deliberately exercise resolver defenses.
    definitions = [
        ("A", 10, ["a1", "a2"], "usable", False),
        ("B", 20, ["b1"], "usable", False),
        ("C", 6, ["c1"], "usable", True),
        ("D", 7, ["d1"], "uncertain", True),
        ("E", 45, ["e1"], "usable", False),
        ("F", 8, ["f1"], "pending", True),
    ]
    for identifier, size, child_ids, quality, partial in definitions:
        shared = {
            "document_id": "doc-" + identifier,
            "document_revision": "revision-" + identifier,
            "source": identifier + ".pdf",
            "topic_id": "topic-" + identifier,
            "title_path": [identifier],
            "publishable": False,
        }
        gaps = (
            [
                {
                    "unit_id": identifier + "-missing",
                    "quality": "pending",
                    "issues": ["needs_ocr"],
                    "source_refs": [{"page": 2}],
                }
            ]
            if partial
            else []
        )
        parents.append(
            {
                **shared,
                "id": identifier,
                "text": identifier * size,
                "token_count": size,
                "child_ids": child_ids,
                "unit_ids": [identifier + "-unit"],
                "quality": quality,
                "partial": partial,
                "gaps": gaps,
                "issues": ["partial_parent_content"] if partial else [],
                "source_refs": [{"page": 1, "element_id": identifier + "-element"}],
                "oversize": size > 40,
                "previous_parent_id": None,
                "next_parent_id": None,
            }
        )
        for child_id in child_ids:
            children.append(
                {
                    **shared,
                    "id": child_id,
                    "parent_id": identifier,
                    "text": child_id,
                    "token_count": len(child_id),
                    "unit_ids": [identifier + "-unit"],
                    "quality": "uncertain" if identifier == "D" else "usable",
                    "eligible": identifier != "D",
                    "kind": "text",
                    "issues": [],
                    "spans": [
                        {
                            "unit_id": identifier + "-unit",
                            "char_start": 0,
                            "char_end": 2,
                        }
                    ],
                    "source_refs": [{"page": 1, "element_id": identifier + "-element"}],
                }
            )
    _write_jsonl(tmp_path / "parents.jsonl", parents)
    _write_jsonl(tmp_path / "children.jsonl", children)
    manifest = {
        "snapshot_id": SNAPSHOT,
        "tokenizer": {"fingerprint": "fixture-character-counter", "model": "fixture"},
        "config": ChunkConfig(
            parent_target=30, parent_max=40, child_target=10, child_max=20
        ).to_dict(),
        "file_hashes": {
            name: digest_file(tmp_path / name) for name in ("parents.jsonl", "children.jsonl")
        },
    }
    atomic_json(tmp_path / "manifest.json", manifest)
    return tmp_path


def _hits(ids):
    return [{"child_id": child_id, "snapshot_id": SNAPSHOT} for child_id in ids]


# Exactly 20 explicit given-hit scenarios. Expected parents preserve first-hit
# order, and rejected whole parents never consume the available context budget.
CASES = [
    ("empty", [], 100, 4, [], []),
    ("one", ["a1"], 100, 4, ["A"], []),
    ("other_child", ["a2"], 100, 4, ["A"], []),
    ("same_parent", ["a1", "a2"], 100, 4, ["A"], []),
    ("same_child_repeated", ["a1", "a1"], 100, 4, ["A"], []),
    ("first_hit_order", ["b1", "a1"], 100, 4, ["B", "A"], []),
    ("reversed_order", ["a1", "b1"], 100, 4, ["A", "B"], []),
    ("interleaved_duplicates", ["a1", "b1", "a2"], 100, 4, ["A", "B"], []),
    ("partial_parent", ["c1"], 100, 4, ["C"], []),
    ("partial_then_complete", ["c1", "a1"], 100, 4, ["C", "A"], []),
    ("ineligible_child", ["d1"], 100, 4, [], ["ineligible_child"]),
    ("ineligible_then_valid", ["d1", "a1"], 100, 4, ["A"], ["ineligible_child"]),
    ("oversize_then_valid", ["e1", "a1"], 100, 4, ["A"], ["oversize_parent"]),
    ("nonusable_parent", ["f1", "b1"], 100, 4, ["B"], ["ineligible_parent"]),
    ("exact_budget_including_separator", ["a1", "b1"], 32, 4, ["A", "B"], []),
    ("one_token_under", ["a1", "b1"], 31, 4, ["A"], ["context_budget"]),
    ("skip_large_then_fit", ["b1", "a1"], 10, 4, ["A"], ["context_budget"]),
    ("parent_limit", ["b1", "a1", "c1"], 100, 1, ["B"], ["max_parents", "max_parents"]),
    ("zero_parent_limit", ["a1"], 100, 0, [], ["max_parents"]),
    (
        "zero_context_budget",
        ["a1", "c1"],
        0,
        4,
        [],
        ["context_budget", "context_budget"],
    ),
]


@pytest.mark.parametrize("name,ids,budget,limit,expected,reasons", CASES, ids=[c[0] for c in CASES])
def test_twenty_given_hit_resolution_cases(tmp_path, name, ids, budget, limit, expected, reasons):
    resolver = ParentResolver(_bundle(tmp_path), count_tokens=len)
    hits = _hits(ids)
    untouched = deepcopy(hits)
    result = resolver.resolve_parents(hits, SNAPSHOT, budget, limit)
    assert hits == untouched
    assert [parent["parent_id"] for parent in result["parents"]] == expected
    assert [skip["reason"] for skip in result["skipped"]] == reasons
    assert result["context"] == "\n\n".join(resolver.parents[p]["text"] for p in expected)
    assert result["token_count"] == len(result["context"]) <= budget
    assert len(result["hit_positions"]) == len(ids)
    assert [hit["rank"] for hit in result["hit_positions"]] == list(range(1, len(ids) + 1))
    for selected in result["parents"]:
        parent_id = selected["parent_id"]
        start, end = selected["context_char_start"], selected["context_char_end"]
        assert result["context"][start:end] == resolver.parents[parent_id]["text"]
        assert [hit["child_id"] for hit in selected["hit_children"]] == [
            child_id
            for child_id in ids
            if resolver.children[child_id]["parent_id"] == parent_id
            and resolver.children[child_id]["eligible"]
        ]
        assert selected["hit_children"][0]["spans"]
    assert result["partial"] == ("C" in expected or bool(reasons))


def test_partial_context_exposes_specific_missing_evidence(tmp_path):
    resolver = ParentResolver(_bundle(tmp_path), count_tokens=len)
    result = resolver.resolve_parents(_hits(["c1"]), SNAPSHOT)
    assert result["quality"] == "partial"
    assert result["parents"][0]["gaps"][0]["unit_id"] == "C-missing"
    assert result["parents"][0]["gaps"][0]["issues"] == ["needs_ocr"]
    assert result["source_refs"][0]["parent_id"] == "C"


@pytest.mark.parametrize(
    "case,code",
    [
        ("requested_snapshot", "snapshot_mismatch"),
        ("mixed_hits", "mixed_snapshot_hits"),
        ("missing_hit_snapshot", "mixed_snapshot_hits"),
        ("unknown_child", "unknown_child_id"),
    ],
)
def test_unknown_ids_and_mixed_versions_reject_the_entire_request(tmp_path, case, code):
    resolver = ParentResolver(_bundle(tmp_path), count_tokens=len)
    hits, snapshot = _hits(["a1", "b1"]), SNAPSHOT
    if case == "requested_snapshot":
        snapshot = "other"
    elif case == "mixed_hits":
        hits[1]["snapshot_id"] = "other"
    elif case == "missing_hit_snapshot":
        hits[1].pop("snapshot_id")
    else:
        hits[1]["child_id"] = "unknown"
    with pytest.raises(ImportProblem, match=code):
        resolver.resolve_parents(hits, snapshot)


def test_file_hash_mismatch_rejects_bundle(tmp_path):
    bundle = _bundle(tmp_path)
    with (bundle / "parents.jsonl").open("a") as stream:
        stream.write("\n")
    with pytest.raises(ImportProblem, match="chunk_file_hash_mismatch"):
        ParentResolver(bundle, count_tokens=len)


def _rewrite_records(bundle, name, mutate):
    path = bundle / name
    records = [json.loads(line) for line in path.read_text().splitlines()]
    mutate(records)
    _write_jsonl(path, records)
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["file_hashes"][name] = digest_file(path)
    atomic_json(bundle / "manifest.json", manifest)


@pytest.mark.parametrize(
    "corruption,code",
    [
        ("orphan", "invalid_parent_child_mapping"),
        ("wrong_document", "cross_document_parent_child_mapping"),
        ("wrong_revision", "cross_document_parent_child_mapping"),
        ("duplicate", "duplicate_or_invalid_chunk_id"),
        ("stale_record", "chunk_record_snapshot_mismatch"),
        ("wrong_tokens", "chunk_token_count_mismatch"),
    ],
)
def test_internal_mapping_and_token_integrity(tmp_path, corruption, code):
    bundle = _bundle(tmp_path)

    def mutate(records):
        if corruption == "orphan":
            records[0]["parent_id"] = "absent"
        elif corruption == "wrong_document":
            records[0]["document_id"] = "wrong"
        elif corruption == "wrong_revision":
            records[0]["document_revision"] = "wrong"
        elif corruption == "duplicate":
            records.append(deepcopy(records[0]))
        elif corruption == "stale_record":
            records[0]["snapshot_id"] = "old-snapshot"
        else:
            records[0]["token_count"] = 0

    _rewrite_records(bundle, "children.jsonl", mutate)
    with pytest.raises(ImportProblem, match=code):
        ParentResolver(bundle, count_tokens=len)


def test_default_constructor_uses_manifest_tokenizer_loader(tmp_path, monkeypatch):
    bundle = _bundle(tmp_path)
    calls = []

    def loader(metadata, *, base_dir):
        calls.append((metadata, base_dir))
        return len

    monkeypatch.setattr("course_import.chunk_resolve.load_tokenizer", loader)
    resolver = ParentResolver(bundle)
    assert calls[0][0]["fingerprint"] == "fixture-character-counter"
    assert calls[0][1] == bundle
    assert resolver.resolve_parents(_hits(["a1"]), SNAPSHOT)["context"] == "A" * 10


def test_retrieval_scores_and_original_hit_metadata_are_preserved(tmp_path):
    resolver = ParentResolver(_bundle(tmp_path), count_tokens=len)
    hits = _hits(["a1"])
    hits[0].update(score=0.91, retriever="future-vector-index")
    result = resolver.resolve_parents(hits, SNAPSHOT)
    assert result["parents"][0]["hit_children"][0]["retrieval_hit"] == hits[0]
    assert result["hit_positions"][0]["retrieval_hit"] == hits[0]


@pytest.mark.parametrize("budget,limit", [(-1, 4), (10, -1), (True, 4), (10, False)])
def test_invalid_resolution_limits(tmp_path, budget, limit):
    resolver = ParentResolver(_bundle(tmp_path), count_tokens=len)
    with pytest.raises(ImportProblem, match="invalid_resolution_budget"):
        resolver.resolve_parents([], SNAPSHOT, budget, limit)
