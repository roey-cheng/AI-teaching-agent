"""Readiness is stricter than an eligible child or a successful generation run."""

import json
from copy import deepcopy

import pytest

from course_import.chunk_readiness import assess_readiness, export_embedding_inputs
from course_import.chunk_resolve import ParentResolver
from course_import.chunk_schema import ChunkConfig, context_prefix
from course_import.chunk_split import split_topics
from course_import.common import ImportProblem, atomic_json, atomic_text, digest_file


def _write(bundle, name, records):
    atomic_text(bundle / name, "".join(json.dumps(r) + "\n" for r in records))


def _refresh(bundle):
    path = bundle / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["file_hashes"] = {
        p.relative_to(bundle).as_posix(): digest_file(p)
        for p in bundle.rglob("*")
        if p.is_file() and p.name != "manifest.json"
    }
    atomic_json(path, manifest)


def _fixture(tmp_path, *, pending=False, provisional=False):
    source = tmp_path / "sources"
    source.mkdir()
    (source / "one.pdf").write_bytes(b"immutable source fixture")
    sha = digest_file(source / "one.pdf")
    units = []
    for uid, page, kind, text, quality in [
        ("heading-a", 1, "title", "Loop algorithm", "usable"),
        ("code-a", 1, "code", "while (ready) {\n  read();\n}", "usable"),
        ("logo", 1, "image", "", "excluded"),
        (
            "body-b",
            2,
            "text",
            "The loop reads the next value before testing again.",
            "usable",
        ),
        ("diagram", 2, "image", "", "pending" if pending else "excluded"),
        ("heading-only", 3, "title", "References", "usable"),
    ]:
        units.append(
            {
                "id": uid,
                "document_id": "doc-one",
                "document_revision": "rev-one",
                "source": "one.pdf",
                "page": page,
                "kind": kind,
                "text": text,
                "quality": quality,
                "title_path": ["Topic " + str(page)],
                "dependency_group": "",
                "issues": [],
                "source_refs": [
                    {
                        "source": "one.pdf",
                        "source_sha256": sha,
                        "page": page,
                        "element_id": uid,
                        "field": "text",
                        "char_start": 0,
                        "char_end": len(text),
                    }
                ],
            }
        )
    topics = [
        {
            "id": f"t{page}",
            "title_path": ["Topic " + str(page)],
            "unit_ids": [u["id"] for u in units if u["page"] == page],
            "shared_unit_ids": [],
            "issues": [],
            "boundary_state": "provisional" if provisional and page == 2 else "confirmed",
        }
        for page in (1, 2, 3)
    ]
    config = ChunkConfig()
    result = split_topics(units, topics, config, len, tokenizer_fingerprint="fixture")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for name, records in [
        ("units", units),
        ("topics", topics),
        ("parents", result["parents"]),
        ("children", result["children"]),
    ]:
        _write(bundle, name + ".jsonl", records)
    atomic_text(bundle / "tokenizer/tokenizer.json", "{}")
    atomic_json(
        bundle / "manifest.json",
        {
            "snapshot_id": "fixture-snapshot",
            "config": config.to_dict(),
            "tokenizer": {"fingerprint": "fixture", "path": "tokenizer/tokenizer.json"},
            "sources": [
                {
                    "source": "one.pdf",
                    "source_sha256": sha,
                    "document_revision": "rev-one",
                }
            ],
            "file_hashes": {},
        },
    )
    _refresh(bundle)
    return bundle, source


def _mutate(bundle, name, mutate):
    records = [json.loads(line) for line in (bundle / name).read_text().splitlines()]
    mutate(records)
    _write(bundle, name, records)
    _refresh(bundle)


def test_excluded_images_are_nonblocking_and_export_is_resolvable_without_input_changes(
    tmp_path,
):
    bundle, source = _fixture(tmp_path)
    before = {p: digest_file(p) for p in bundle.rglob("*") if p.is_file()}
    report = assess_readiness(bundle, source, count_tokens=len)
    assert report["embedding_ready"] and report["status"] == "embedding_ready"
    assert report["summary"]["ready_parents"] == 2
    assert report["summary"]["intentional_non_indexable_parents"] == 1
    output = tmp_path / "embedding-inputs"
    exported = export_embedding_inputs(bundle, output, source, count_tokens=len)
    assert not exported["embeddings_generated"] and not exported["published"]
    resolver = ParentResolver(output, count_tokens=len)
    assert set(resolver.children) == set(report["ready_child_ids"])
    assert all(c["body_text"].strip() and c["eligible"] for c in resolver.children.values())
    cid = report["ready_child_ids"][0]
    hit = {"child_id": cid, "snapshot_id": resolver.snapshot_id}
    resolved = resolver.resolve_parents([hit, deepcopy(hit)], resolver.snapshot_id)
    assert len(resolved["parents"]) == 1
    assert resolved["context"] == resolver.parents[resolver.children[cid]["parent_id"]]["text"]
    assert export_embedding_inputs(bundle, output, source, count_tokens=len)["reused"]
    assert before == {p: digest_file(p) for p in before}


@pytest.mark.parametrize(
    "pending,provisional,reason",
    [
        (True, False, "unresolved_pending_unit"),
        (False, True, "provisional_topic_boundary"),
    ],
)
def test_one_bad_parent_blocks_whole_corpus_and_all_its_children_are_quarantined(
    tmp_path, pending, provisional, reason
):
    bundle, source = _fixture(tmp_path, pending=pending, provisional=provisional)
    report = export_embedding_inputs(bundle, tmp_path / "subset", source, count_tokens=len)
    assert not report["embedding_ready"] and report["status"] == "ready_subset"
    assert report["summary"]["quarantined_parents"] == 1
    assert reason in report["quarantine"][0]["reasons"]
    quarantined = set(report["quarantine"][0]["child_ids"])
    assert not quarantined.intersection(report["ready_child_ids"])
    assert json.loads((tmp_path / "subset/manifest.json").read_text())["embedding_ready"] is False


def test_source_files_must_be_reverified_for_ready_claim_or_export(tmp_path):
    bundle, source = _fixture(tmp_path)
    report = assess_readiness(bundle, count_tokens=len)
    assert report["global_blockers"] == ["source_files_not_reverified"]
    assert not report["embedding_ready"]
    with pytest.raises(ImportProblem, match="sources_must_be_reverified"):
        export_embedding_inputs(bundle, tmp_path / "export", count_tokens=len)
    (source / "one.pdf").write_bytes(b"changed course version")
    with pytest.raises(ImportProblem, match="source_hash_mismatch"):
        assess_readiness(bundle, source, count_tokens=len)


def test_missing_provenance_rejects_even_when_bundle_hash_is_recomputed(tmp_path):
    bundle, source = _fixture(tmp_path)
    _mutate(bundle, "units.jsonl", lambda records: records[1].update(source_refs=[]))
    with pytest.raises(ImportProblem, match="missing_provenance"):
        assess_readiness(bundle, source, count_tokens=len)


def test_invented_body_rejects_even_when_tokens_and_file_hash_are_recomputed(tmp_path):
    bundle, source = _fixture(tmp_path)

    def corrupt(records):
        child = next(c for c in records if c["kind"] == "code")
        child["body_text"] = "invented();"
        child["text"] = context_prefix(child["source"], child["title_path"]) + child["body_text"]
        child["token_count"] = len(child["text"])

    _mutate(bundle, "children.jsonl", corrupt)
    with pytest.raises(ImportProblem, match="child_body_mismatch"):
        assess_readiness(bundle, source, count_tokens=len)


def test_source_bound_but_truncated_code_is_not_an_embedding_candidate(tmp_path):
    bundle, source = _fixture(tmp_path)

    def truncate(records):
        child = next(c for c in records if c["kind"] == "code")
        child["spans"][0]["char_end"] = 5
        child["body_text"] = child["body_text"][:5]
        child["text"] = context_prefix(child["source"], child["title_path"]) + child["body_text"]
        child["token_count"] = len(child["text"])

    _mutate(bundle, "children.jsonl", truncate)
    with pytest.raises(ImportProblem, match="atomic_content_truncated"):
        assess_readiness(bundle, source, count_tokens=len)


def test_strong_dependencies_cannot_be_hidden_across_otherwise_ready_parents(tmp_path):
    bundle, source = _fixture(tmp_path)

    def connect(records):
        for unit in records:
            if unit["id"] in {"code-a", "body-b"}:
                unit["dependency_group"] = "code-and-explanation"

    _mutate(bundle, "units.jsonl", connect)
    report = assess_readiness(bundle, source, count_tokens=len)
    assert not report["embedding_ready"]
    assert report["summary"]["ready_children"] == 0
    assert report["summary"]["blocking_reasons"]["incomplete_strong_dependency"] == 2


def test_export_cannot_write_into_source_bundle(tmp_path):
    bundle, source = _fixture(tmp_path)
    with pytest.raises(ImportProblem, match="output_must_be_separate"):
        export_embedding_inputs(bundle, bundle / "export", source, count_tokens=len)
