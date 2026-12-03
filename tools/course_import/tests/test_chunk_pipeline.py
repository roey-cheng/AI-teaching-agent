import hashlib
import json
import os
from pathlib import Path

import pytest

from course_import.chunk_inputs import effective_review, load_inputs
from course_import.chunk_pipeline import assemble, build_chunks
from course_import.chunk_schema import ChunkConfig
from course_import.chunk_tokenizer import TOKENIZER_SHA256, tokenizer_metadata
from course_import.common import ImportProblem, Limits, atomic_json, digest_file
from course_import.pipeline import cache_key


@pytest.fixture
def inputs(tmp_path):
    roots = {name: tmp_path / name for name in ("source", "parsed", "audit", "repaired")}
    for root in roots.values():
        root.mkdir()
    source = roots["source"] / "lesson.pdf"
    source.write_bytes(b"synthetic PDF fixture, never parsed")
    row = {
        "source": "lesson.pdf",
        "format": "pdf",
        "status": "cached",
        "sha256": digest_file(source),
        "page_count": 1,
    }
    engine = {"fixture": "v1"}
    row["object"] = "objects/" + cache_key(row, engine, Limits())
    original = {
        "pages": [
            {
                "number": 1,
                "title": "Selecting a row",
                "elements": [
                    {"id": "title", "kind": "title", "text": "Selecting a row"},
                    {
                        "id": "code",
                        "kind": "code",
                        "text": "int row = table.getSelectedRow();\n",
                    },
                ],
            }
        ],
        "schema_version": 1,
    }
    folder = roots["parsed"] / row["object"]
    atomic_json(folder / "result.json", original)
    atomic_json(folder / "docling.json", {})
    atomic_json(
        folder / "complete.json",
        {"files": {n: digest_file(folder / n) for n in ("result.json", "docling.json")}},
    )
    atomic_json(
        roots["parsed"] / "manifest.json",
        {
            "schema_version": 1,
            "files": [row],
            "engine": engine,
            "limits": Limits().to_dict(),
        },
    )
    binding = {
        "source_sha256": row["sha256"],
        "base_object": row["object"],
        "base_result_sha256": digest_file(folder / "result.json"),
    }
    native = {
        "source": row["source"],
        "binding": binding,
        "pages": [{"number": 1, "text": "Selecting a row"}],
    }
    derived = {**original, "native_recovery": {"binding": binding}}
    audit_folder = roots["audit"] / "documents" / "lesson"
    atomic_json(audit_folder / "native.json", native)
    atomic_json(audit_folder / "document-with-native-text.json", derived)
    atomic_json(
        audit_folder / "complete.json",
        {
            "binding": binding,
            "files": {
                n: digest_file(audit_folder / n)
                for n in ("native.json", "document-with-native-text.json")
            },
        },
    )
    atomic_json(
        roots["audit"] / "summary.json",
        {
            "schema_version": 1,
            "documents": [
                {
                    "source": row["source"],
                    "status": "recovered",
                    "pages": 1,
                    "document": "documents/lesson/document-with-native-text.json",
                    "native": "documents/lesson/native.json",
                }
            ],
        },
    )
    atomic_json(roots["repaired"] / "summary.json", {"schema_version": 1, "documents": []})
    atomic_json(
        roots["repaired"] / "complete.json",
        {"files": {"summary.json": digest_file(roots["repaired"] / "summary.json")}},
    )
    return roots


def test_read_only_loader_and_per_document_identity(inputs):
    first = load_inputs(**inputs)
    first["snapshot"].verify()
    second = load_inputs(**inputs)
    assert first["documents"] == second["documents"]
    config = ChunkConfig()
    a = assemble(first["documents"], config, len, "fixture-tokenizer")
    b = assemble(second["documents"], config, len, "fixture-tokenizer")
    assert a == b
    unit_ids = {u["id"] for u in a["units"]}
    assert unit_ids == {i for p in a["parents"] for i in p["unit_ids"]}
    assert all(c["parent_id"] in {p["id"] for p in a["parents"]} for c in a["children"])
    first["snapshot"].verify()


def test_changed_original_pdf_is_rejected(inputs):
    (inputs["source"] / "lesson.pdf").write_bytes(b"new edition")
    with pytest.raises(ImportProblem, match="chunk_source_hash_mismatch"):
        load_inputs(**inputs)


def test_changed_native_document_is_rejected(inputs):
    (inputs["audit"] / "documents/lesson/document-with-native-text.json").write_text("{}")
    with pytest.raises(ImportProblem, match="audit_document_binding_mismatch"):
        load_inputs(**inputs)


def test_cached_pptx_is_loaded_without_fabricated_pdf_audit(inputs):
    source = inputs["source"] / "slides.pptx"
    source.write_bytes(b"synthetic PPTX fixture, never parsed")
    manifest_path = inputs["parsed"] / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    row = {
        "source": source.name,
        "format": "pptx",
        "status": "cached",
        "sha256": digest_file(source),
        "page_count": 1,
    }
    row["object"] = "objects/" + cache_key(row, manifest["engine"], Limits(**manifest["limits"]))
    folder = inputs["parsed"] / row["object"]
    original = {
        "format": "pptx",
        "schema_version": 1,
        "pages": [
            {
                "number": 1,
                "title": "Adapter Classes",
                "elements": [
                    {"id": "p1-title", "kind": "title", "text": "Adapter Classes"},
                    {
                        "id": "p1-code",
                        "kind": "code",
                        "text": "class Handler extends MouseAdapter {}",
                    },
                ],
            }
        ],
    }
    atomic_json(folder / "result.json", original)
    atomic_json(folder / "docling.json", {})
    atomic_json(
        folder / "complete.json",
        {"files": {name: digest_file(folder / name) for name in ("result.json", "docling.json")}},
    )
    manifest["files"].append(row)
    atomic_json(manifest_path, manifest)

    loaded = load_inputs(**inputs)

    assert [entry["source"] for entry in loaded["documents"]] == [
        "lesson.pdf",
        "slides.pptx",
    ]
    pptx = loaded["documents"][1]
    assert pptx["document"] == original
    assert pptx["review"] == {}
    assert loaded["deferred_sources"] == []
    source.write_bytes(b"changed presentation")
    with pytest.raises(ImportProblem, match="chunk_source_hash_mismatch"):
        load_inputs(**inputs)


def test_stale_repair_evidence_is_rejected(inputs):
    marker_path = inputs["repaired"] / "complete.json"
    marker = json.loads(marker_path.read_text())
    marker["binding"] = {"input_sha256": {str(inputs["source"] / "lesson.pdf"): "stale-sha"}}
    atomic_json(marker_path, marker)
    with pytest.raises(ImportProblem, match="chunk_repair_input_changed"):
        load_inputs(**inputs)


def test_unbound_review_is_recorded_and_not_applied():
    doc = {"pages": [{"number": 1, "elements": [{"id": "x"}]}]}
    row = {"source": "a.pdf", "sha256": "new", "object": "objects/new"}
    decisions = {"d001/p1/page": {"action": "exclude"}}
    review, issues = effective_review("d001", row, doc, "result", decisions, {}, False)
    assert review == {}
    assert issues[0]["kind"] == "stale_or_unbound_review"
    review, issues = effective_review("d001", row, doc, "result", decisions, {}, True)
    assert review["1"]["__page__"]["action"] == "exclude" and not issues


def test_element_asset_and_page_review_priority():
    doc = {
        "pages": [
            {
                "number": 1,
                "elements": [
                    {"id": "x", "asset": {"sha256": "same"}},
                    {"id": "y", "asset": {"sha256": "same"}},
                ],
            }
        ]
    }
    row = {"source": "a.pdf", "sha256": "sha", "object": "objects/a"}
    decisions = {
        "d001/p1/page": {"action": "vision"},
        "asset/same": {"action": "exclude"},
        "d001/p1/element/x": {"action": "use"},
    }
    review, _ = effective_review("d001", row, doc, "result", decisions, {}, True)
    assert [review["1"][k]["action"] for k in ("__page__", "x", "y")] == [
        "vision",
        "use",
        "exclude",
    ]


def test_wrong_tokenizer_bytes_are_rejected(tmp_path):
    path = tmp_path / "tokenizer.json"
    path.write_text("{}")
    assert hashlib.sha256(path.read_bytes()).hexdigest() != TOKENIZER_SHA256
    with pytest.raises(ImportProblem, match="tokenizer_resource_hash_mismatch"):
        tokenizer_metadata(path)


def test_real_tokenizer_bundle_is_portable_reproducible_and_inputs_unchanged(inputs, tmp_path):
    from course_import.chunk_resolve import ParentResolver

    path = os.environ.get("CHUNK_TEST_TOKENIZER")
    if not path:
        pytest.skip("set CHUNK_TEST_TOKENIZER to pinned WSL tokenizer resource")
    output = tmp_path / "bundle"
    before = {
        str(p): digest_file(p) for root in inputs.values() for p in root.rglob("*") if p.is_file()
    }
    manifest = build_chunks(**inputs, output=output, tokenizer=Path(path))
    rerun = build_chunks(**inputs, output=output, tokenizer=Path(path))
    assert rerun["reused"] and manifest["snapshot_id"] == rerun["snapshot_id"]
    assert before == {name: digest_file(Path(name)) for name in before}
    resolver = ParentResolver(output)
    child = next(c for c in resolver.children.values() if c["eligible"])
    response = resolver.resolve_parents(
        [{"child_id": child["id"], "snapshot_id": manifest["snapshot_id"]}],
        manifest["snapshot_id"],
    )
    assert "getSelectedRow" in response["context"] and response["token_count"] <= 6000
    alternate = tmp_path / "bundle-copy"
    output.rename(alternate)
    assert ParentResolver(alternate).snapshot_id == manifest["snapshot_id"]
    assert json.loads((alternate / "manifest.json").read_text())["publishable"] is False
