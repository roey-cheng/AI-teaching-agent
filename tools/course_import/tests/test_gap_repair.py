from copy import deepcopy

import pytest

from course_import import gap_repair
from course_import.common import ImportProblem, atomic_json, digest_file, read_json


def _batch(tmp_path):
    source, audit, batch = (tmp_path / name for name in ("source", "audit", "batch"))
    source.mkdir()
    (source / "one.pdf").write_bytes(b"synthetic source bytes; no PDF parsing in this stage")
    binding = {"source_sha256": digest_file(source / "one.pdf"), "base_object": "objects/original"}
    document = {
        "publishable": False,
        "review_status": "unreviewed",
        "native_recovery": {"binding": binding},
        "pages": [
            {
                "number": number,
                "native_text": f"Original native text {number}\r\n",
                "native_stats": {"text_chars": 23},
                "review_status": "approved" if number == 1 else "unreviewed",
                "native_images": [{"id": f"image-{number}", "asset": {"path": "assets/pic.png"}}],
                "elements": [{"id": f"text-{number}", "kind": "text", "text": f"Body {number}"}],
            }
            for number in (1, 2)
        ],
    }
    folder = audit / "documents" / "original"
    native = {
        "source": "one.pdf",
        "binding": binding,
        "pages": [
            {"number": page["number"], "text": page["native_text"]} for page in document["pages"]
        ],
    }
    atomic_json(folder / "document-with-native-text.json", document)
    atomic_json(folder / "native.json", native)
    atomic_json(
        folder / "complete.json",
        {
            "binding": binding,
            "files": {
                name: digest_file(folder / name)
                for name in ("native.json", "document-with-native-text.json")
            },
        },
    )
    base_document = "documents/original/document-with-native-text.json"
    atomic_json(
        audit / "summary.json",
        {
            "schema_version": 1,
            "documents": [
                {
                    "source": "one.pdf",
                    "status": "recovered",
                    "pages": 2,
                    "document": base_document,
                    "native": "documents/original/native.json",
                }
            ],
        },
    )
    pages, reviews = [], []
    for page in document["pages"]:
        identifier = f"p0{page['number']}"
        preview = batch / "previews" / f"{identifier}.png"
        preview.parent.mkdir(parents=True, exist_ok=True)
        preview.write_bytes(b"synthetic preview " + identifier.encode())
        pages.append(
            {
                "id": identifier,
                "source": "one.pdf",
                "source_sha256": binding["source_sha256"],
                "page": page["number"],
                "preview": f"previews/{identifier}.png",
                "base_document": base_document,
                "native_text": page["native_text"],
                "elements": page["elements"],
                "native_stats": page["native_stats"],
                "gaps": [{"kind": "image_dominant"}],
            }
        )
        reviews.append(
            {
                "id": identifier,
                "source": "one.pdf",
                "page": page["number"],
                "route": "vision",
                "reason": "检查图像中的关系",
                "content_markdown": f"实际补充正文 {identifier}",
                "tables": [{"title": "Values", "headers": ["Name"], "rows": [["value"]]}],
                "relations": [
                    {"from": "A", "to": "B", "relation": "calls", "evidence": "箭头从 A 指向 B"}
                ],
                "uncertainties": [],
                "verified_against_image": True,
            }
        )
    atomic_json(batch / "pages.json", pages)
    atomic_json(batch / "visual-p01-p08.json", reviews[:1])
    atomic_json(batch / "visual-p09-p16.json", reviews[1:])
    return source, audit, batch, batch / "repaired"


def test_repair_preserves_originals_and_review_decisions_and_is_idempotent(tmp_path):
    source, audit, batch, output = _batch(tmp_path)
    inputs = {
        path: path.read_bytes()
        for root in (source, audit, batch)
        for path in root.rglob("*")
        if path.is_file()
    }
    original = read_json(audit / "documents/original/document-with-native-text.json")

    summary = gap_repair.repair(source, audit, batch, output)

    derived = read_json(output / summary["documents"][0]["document"])
    for before, after in zip(original["pages"], derived["pages"], strict=True):
        supplemental = after.pop("supplemental_extractions")
        assert len(supplemental) == 1
        assert supplemental[0]["provenance"] == "codex_visual_review"
        assert supplemental[0]["status"] == "ai_checked"
        assert after == before
    assert derived["review_status"] == original["review_status"]
    assert derived["publishable"] is False
    assert summary["external_api_calls"] == 0
    assert summary["current_assistant_usage_not_metered"] is True
    assert summary["review_state_changed"] is False
    report = (output / "report.md").read_text()
    assert "实际补充正文 p01" in report and "实际补充正文 p02" in report
    assert "../previews/p01.png" in report
    saved = {path: path.read_bytes() for path in output.rglob("*") if path.is_file()}

    assert gap_repair.repair(source, audit, batch, output) == summary

    assert all(path.read_bytes() == content for path, content in saved.items())
    assert all(path.read_bytes() == content for path, content in inputs.items())


def test_uncertainties_and_pending_ocr_are_preserved_without_claiming_completion(tmp_path):
    source, audit, batch, output = _batch(tmp_path)
    first = read_json(batch / "visual-p01-p08.json")
    first[0]["uncertainties"] = ["箭头方向不清楚"]
    atomic_json(batch / "visual-p01-p08.json", first)
    second = read_json(batch / "visual-p09-p16.json")
    second[0]["route"] = "ocr"
    atomic_json(batch / "visual-p09-p16.json", second)

    summary = gap_repair.repair(source, audit, batch, output)

    assert summary["ai_checked_pages"] == 0
    assert summary["uncertain_pages"] == 1
    assert summary["pending_ocr_pages"] == 1
    assert summary["ocr_executed"] is False
    derived = read_json(output / summary["documents"][0]["document"])
    uncertain = derived["pages"][0]["supplemental_extractions"][0]
    pending = derived["pages"][1]["supplemental_extractions"][0]
    assert uncertain["status"] == "uncertain"
    assert uncertain["uncertainties"] == first[0]["uncertainties"]
    assert uncertain["tables"] == first[0]["tables"]
    assert uncertain["relations"] == first[0]["relations"]
    assert pending["status"] == "pending_ocr" and pending["ocr_executed"] is False
    assert "箭头方向不清楚" in (output / "report.md").read_text()


@pytest.mark.parametrize(
    "problem,expected",
    [
        ("missing", "gap_review_coverage_mismatch"),
        ("duplicate", "duplicate_review_id"),
        ("page", "gap_review_page_mismatch"),
        ("source_hash", "gap_source_binding_mismatch"),
        ("base_document", "gap_base_document_mismatch"),
        ("snapshot", "gap_page_snapshot_mismatch"),
        ("audit_hash", "audit_document_binding_mismatch"),
        ("preview_escape", "unsafe_relative_path"),
    ],
)
def test_inconsistent_inputs_fail_before_publishing_any_output(tmp_path, problem, expected):
    source, audit, batch, output = _batch(tmp_path)
    pages = read_json(batch / "pages.json")
    first = read_json(batch / "visual-p01-p08.json")
    second = read_json(batch / "visual-p09-p16.json")
    if problem == "missing":
        second = []
    elif problem == "duplicate":
        second = deepcopy(first)
    elif problem == "page":
        second[0]["page"] = 1
    elif problem == "source_hash":
        (source / "one.pdf").write_bytes(b"source changed after audit")
    elif problem == "base_document":
        pages[1]["base_document"] = "documents/original/native.json"
    elif problem == "snapshot":
        pages[1]["native_text"] = "wrong page snapshot"
    elif problem == "audit_hash":
        atomic_json(audit / "documents/original/native.json", {"source": "modified"})
    elif problem == "preview_escape":
        pages[1]["preview"] = "../outside.png"
    atomic_json(batch / "pages.json", pages)
    atomic_json(batch / "visual-p01-p08.json", first)
    atomic_json(batch / "visual-p09-p16.json", second)

    with pytest.raises(ImportProblem, match=expected):
        gap_repair.repair(source, audit, batch, output)

    assert not output.exists()


def test_write_failure_does_not_publish_a_partial_summary(tmp_path, monkeypatch):
    source, audit, batch, output = _batch(tmp_path)
    write = gap_repair.atomic_json

    def failing_write(path, value):
        if path.name == "summary.json":
            raise OSError("simulated output failure")
        write(path, value)

    monkeypatch.setattr(gap_repair, "atomic_json", failing_write)
    with pytest.raises(OSError, match="simulated output failure"):
        gap_repair.repair(source, audit, batch, output)
    assert not output.exists()
    assert not list(output.parent.glob(".repaired-*"))


def test_changed_review_does_not_overwrite_a_previous_output(tmp_path):
    source, audit, batch, output = _batch(tmp_path)
    gap_repair.repair(source, audit, batch, output)
    saved = {path: path.read_bytes() for path in output.rglob("*") if path.is_file()}
    first = read_json(batch / "visual-p01-p08.json")
    first[0]["content_markdown"] = "Changed review requires a new output"
    atomic_json(batch / "visual-p01-p08.json", first)

    with pytest.raises(ImportProblem, match="repair_output_not_reusable"):
        gap_repair.repair(source, audit, batch, output)

    assert all(path.read_bytes() == content for path, content in saved.items())
