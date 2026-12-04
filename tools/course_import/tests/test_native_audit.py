from copy import deepcopy

import pytest

from course_import.common import Limits, atomic_json, digest_file, read_json
from course_import.native_audit import audit, page_gaps, recover_document
from course_import.pipeline import cache_key, valid_cache


def _document(elements=None, **page_fields):
    return {
        "publishable": True,
        "pages": [{"number": 1, "elements": elements or [], **page_fields}],
    }


def _cache_documents(tmp_path, documents):
    source, parsed, output = (tmp_path / name for name in ("source", "parsed", "audit"))
    source.mkdir()
    parsed.mkdir()
    engine = {"importer": "synthetic-test-engine", "packages": {}}
    limits = Limits()
    rows = []
    for name, document in documents:
        original = source / name
        # Parsing is injected: source bytes still exercise the real hash binding.
        original.write_bytes(b"%PDF-1.7\nsynthetic source " + name.encode() + b"\n%%EOF\n")
        row = {
            "source": name,
            "format": "pdf",
            "status": "parsed",
            "sha256": digest_file(original),
            "page_count": len(document["pages"]),
        }
        folder = parsed / "objects" / cache_key(row, engine, limits)
        atomic_json(folder / "result.json", document)
        atomic_json(folder / "docling.json", {})
        atomic_json(
            folder / "complete.json",
            {
                "files": {
                    name: digest_file(folder / name) for name in ("result.json", "docling.json")
                }
            },
        )
        assert valid_cache(folder)
        row["object"] = folder.relative_to(parsed).as_posix()
        rows.append(row)
    atomic_json(
        parsed / "manifest.json",
        {"schema_version": 1, "engine": engine, "limits": limits.to_dict(), "files": rows},
    )
    return source, parsed, output


def test_recover_empty_text_page_preserves_original_and_exact_native_text():
    document = _document(
        [{"id": "picture", "kind": "image", "text": "", "asset": {"path": "image.png"}}],
        warnings=["native_text_not_retained_review_page", "other_warning"],
    )
    original = deepcopy(document)
    native = "  Missing title\r\nBody text\r\n•\r\n12\r\n"

    derived, evidence = recover_document(document, [{"number": 1, "text": native}], "one.pdf")

    assert document == original
    assert derived["publishable"] is False
    assert evidence["recovered_pages"] == [1]
    assert derived["pages"][0]["native_text"] == native
    assert derived["pages"][0]["elements"][0] == original["pages"][0]["elements"][0]
    fallback = derived["pages"][0]["elements"][1]
    assert fallback["text"] == native
    assert fallback["provenance"] == "pdf_native_text_layer"
    assert fallback["bbox"] is None
    assert "reading_order_and_visibility_not_verified" in fallback["warnings"]
    assert derived["pages"][0]["warnings"] == ["other_warning"]


@pytest.mark.parametrize(
    "elements",
    [
        [{"id": "body", "kind": "text", "text": "Retained body"}],
        [{"id": "table", "kind": "table", "text": "", "cells": [{"text": "Retained body"}]}],
    ],
)
def test_partial_text_candidates_are_preserved_separately_without_splicing(elements):
    document = _document(elements)
    original = deepcopy(document)
    native = "Missing title\nRetained body"

    derived, evidence = recover_document(document, [{"number": 1, "text": native}], "one.pdf")

    assert document == original
    assert derived["pages"][0]["elements"] == original["pages"][0]["elements"]
    assert derived["pages"][0]["native_text"] == native
    assert evidence["recovered_pages"] == []
    candidates = evidence["comparisons"][0]["missing_lines"]
    assert [candidate["text"] for candidate in candidates] == ["Missing title"]
    assert candidates[0]["reason"] == "unmatched_native_text_candidate"


def test_gap_detection_uses_cell_contents_and_image_dominance_boundaries():
    page = _document(
        [
            {"id": "cells", "kind": "table", "text": "", "cells": [{"text": "Table body"}]},
            {"id": "empty", "kind": "table", "text": " \n", "cells": [{"text": "\t"}]},
        ],
        native_stats={"text_chars": 79, "largest_image_coverage": 0.55},
    )["pages"][0]

    gaps = page_gaps("one.pdf", page)

    table_gap, image_gap = gaps
    assert table_gap["kind"] == "empty_table"
    assert table_gap["element_ids"] == ["empty"]
    assert image_gap["kind"] == "image_dominant"
    assert image_gap["source"] == "one.pdf" and image_gap["page"] == 1
    assert image_gap["next_step"] == "distinguish_image_text_from_diagram"
    for stats in (
        {"text_chars": 80, "largest_image_coverage": 0.55},
        {"text_chars": 79, "largest_image_coverage": 0.54},
        {},
    ):
        page["native_stats"] = stats
        assert [gap["kind"] for gap in page_gaps("one.pdf", page)] == ["empty_table"]


def test_audit_saves_bound_outputs_and_reuses_cache_without_reextracting(tmp_path):
    source, parsed, output = _cache_documents(tmp_path, [("one.pdf", _document())])
    original_bytes = (source / "one.pdf").read_bytes()
    original_cache = {
        p.relative_to(parsed): p.read_bytes() for p in parsed.rglob("*") if p.is_file()
    }
    calls = []
    native_pages = [{"number": 1, "text": "Recovered title\r\nRecovered body"}]

    def extract(path):
        calls.append(path)
        return deepcopy(native_pages)

    first = audit(source, parsed, output, extractor=extract)
    entry = first["documents"][0]
    native_path = output / entry["native"]
    native_bytes = native_path.read_bytes()
    saved_evidence = read_json(native_path)
    saved_document = read_json(output / entry["document"])
    assert entry["status"] == "recovered"
    assert first["successful_documents"] == 1
    assert first["pages"] == 1 and first["recovered_pages"] == 1
    assert first["external_api_calls"] == 0 and first["publishable"] is False
    assert saved_evidence["pages"] == native_pages
    assert saved_document["pages"][0]["elements"][0]["text"] == native_pages[0]["text"]
    assert saved_evidence["binding"]["source_sha256"] == digest_file(source / "one.pdf")
    assert read_json(output / "summary.json") == first
    assert (output / "report.txt").is_file()

    second = audit(source, parsed, output, extractor=extract)

    assert second["documents"][0]["status"] == "cached"
    assert second["documents"][0]["document"] == entry["document"]
    assert calls == [source / "one.pdf"]
    assert native_path.read_bytes() == native_bytes
    assert (source / "one.pdf").read_bytes() == original_bytes
    assert {
        p.relative_to(parsed): p.read_bytes() for p in parsed.rglob("*") if p.is_file()
    } == original_cache


@pytest.mark.parametrize(
    "timing,expected_error",
    [
        ("before", "source_changed_rescan_required"),
        ("during", "source_changed_during_audit"),
    ],
)
def test_audit_rejects_source_hash_changes_before_or_during_extraction(
    tmp_path,
    timing,
    expected_error,
):
    source, parsed, output = _cache_documents(tmp_path, [("one.pdf", _document())])
    original = source / "one.pdf"
    calls = []
    if timing == "before":
        original.write_bytes(b"changed before extraction")

    def extract(path):
        calls.append(path)
        path.write_bytes(b"changed during extraction")
        return [{"number": 1, "text": "Do not save stale evidence"}]

    summary = audit(source, parsed, output, extractor=extract)

    assert summary["documents"] == [
        {
            "source": "one.pdf",
            "status": "failed",
            "error": expected_error,
        }
    ]
    assert summary["successful_documents"] == 0
    assert summary["pages"] == 0
    assert len(calls) == (1 if timing == "during" else 0)
    assert not (output / "documents").exists()


def test_audit_isolates_one_extraction_failure_and_finishes_remaining_document(tmp_path):
    source, parsed, output = _cache_documents(
        tmp_path,
        [
            ("bad.pdf", _document()),
            ("good.pdf", _document()),
        ],
    )
    calls = []

    def extract(path):
        calls.append(path.name)
        if path.name == "bad.pdf":
            raise RuntimeError("private extraction details")
        return [{"number": 1, "text": "Good recovered text"}]

    summary = audit(source, parsed, output, extractor=extract)

    assert calls == ["bad.pdf", "good.pdf"]
    bad, good = summary["documents"]
    assert bad == {"source": "bad.pdf", "status": "failed", "error": "native_read_or_output_failed"}
    assert good["status"] == "recovered"
    assert (output / good["document"]).is_file()
    assert summary["pdf_documents"] == 2
    assert summary["successful_documents"] == 1
    assert summary["pages"] == 1 and summary["recovered_pages"] == 1
    assert read_json(output / "summary.json") == summary


def test_audit_rejects_another_valid_cache_with_the_same_page_count(tmp_path):
    source, parsed, output = _cache_documents(
        tmp_path,
        [
            ("one.pdf", _document()),
            ("other.pdf", _document([{"id": "other", "kind": "text", "text": "Other source"}])),
        ],
    )
    manifest = read_json(parsed / "manifest.json")
    first, other = manifest["files"]
    assert first["page_count"] == other["page_count"]
    assert first["object"] != other["object"]
    assert valid_cache(parsed / other["object"])
    first["object"] = other["object"]
    atomic_json(parsed / "manifest.json", manifest)
    calls = []

    def extract(path):
        calls.append(path.name)
        return [{"number": 1, "text": "Other source"}]

    summary = audit(source, parsed, output, extractor=extract)

    assert summary["documents"][0] == {
        "source": "one.pdf",
        "status": "failed",
        "error": "parsed_source_binding_mismatch",
    }
    assert summary["documents"][1]["status"] == "recovered"
    assert calls == ["other.pdf"]
    assert summary["successful_documents"] == 1
