"""Review progress is evidence-bound bookkeeping, never publication approval."""

from __future__ import annotations

import hashlib
import http.client
import json
import shutil
import threading
from copy import deepcopy
from http.server import ThreadingHTTPServer

import pytest

from course_import.common import ImportProblem, atomic_json, digest_file, read_json
from course_import.review import ReviewStore, handler_for

ASSET_BYTES = b"synthetic-image-fixture"
ASSET_HASH = hashlib.sha256(ASSET_BYTES).hexdigest()
ASSET = {"sha256": ASSET_HASH, "path": f"assets/{ASSET_HASH}.png"}


def item(name, kind="text", text="Extracted content", **extra):
    return {
        "id": name,
        "kind": kind,
        "text": text,
        "route": "native_text",
        "reasons": [],
        "warnings": [],
        **extra,
    }


def page(number, elements, **extra):
    return {"number": number, "elements": elements, "suggestions": [], "warnings": [], **extra}


@pytest.fixture
def make_store(tmp_path):
    def create(pages, *, decisions=None):
        source, output = tmp_path / "source", tmp_path / "output"
        source.mkdir(exist_ok=True)
        output.mkdir(exist_ok=True)
        folder = output / "objects" / "synthetic"
        folder.mkdir(parents=True, exist_ok=True)
        asset_path = folder / ASSET["path"]
        asset_path.parent.mkdir(exist_ok=True)
        asset_path.write_bytes(ASSET_BYTES)
        atomic_json(folder / "result.json", {"pages": pages, "publishable": False})
        atomic_json(folder / "docling.json", {})
        atomic_json(
            folder / "complete.json",
            {
                "files": {
                    "result.json": digest_file(folder / "result.json"),
                    "docling.json": digest_file(folder / "docling.json"),
                    ASSET["path"]: ASSET_HASH,
                }
            },
        )
        atomic_json(
            output / "manifest.json",
            {
                "files": [
                    {
                        "source": "synthetic.pptx",
                        "format": "pptx",
                        "sha256": "a" * 64,
                        "object": "objects/synthetic",
                        "page_count": len(pages),
                    }
                ]
            },
        )
        if decisions is not None:
            atomic_json(output / "review-decisions.json", decisions)
        return ReviewStore(source, output)

    return create


def decide(store, target, action="use", *, number=1, kind="element", **extra):
    return store.decide(
        {
            "doc_id": "d001",
            "page": number,
            "target_type": kind,
            "target_id": target,
            "action": action,
            **extra,
        }
    )


def review(store, action="complete", *, number=1, **extra):
    return store.review({"doc_id": "d001", "page": number, "action": action, **extra})


def status(store, number=1):
    return store.page("d001", number)["review"]


def test_mixed_element_decisions_complete_without_a_page_decision(make_store):
    store = make_store([page(1, [item("text"), item("image", asset=ASSET)])])
    decide(store, "text")
    decide(store, ASSET_HASH, "exclude", kind="asset")
    assert status(store) == {
        "complete": True,
        "total_elements": 2,
        "decided_elements": 2,
        "remaining_elements": 0,
        "needs_follow_up": False,
        "completion_source": "elements",
        "note": "",
        "progress_stale": False,
    }
    result = store.index()
    assert result["capabilities"]["review_workflow"] == 2
    document = result["documents"][0]
    assert document["checked_page_count"] == 1
    assert document["follow_up_page_count"] == 0
    assert document["page_decision_count"] == 0
    assert store.documents["d001"]["document"]["publishable"] is False


def test_hidden_undecided_elements_are_in_full_page_counts(make_store):
    store = make_store(
        [
            page(
                1,
                [
                    item("visible"),
                    item("hidden", route="excluded_by_default", warnings=["hidden_shape"]),
                ],
            )
        ]
    )
    decide(store, "visible")
    result = status(store)
    assert result["total_elements"] == 2 and result["remaining_elements"] == 1
    assert not result["complete"] and result["needs_follow_up"]
    with pytest.raises(ImportProblem, match="review_pending_acknowledgement_required"):
        review(store)
    assert not store.progress_path.exists()
    saved = review(store, acknowledge_pending=True, note="Hidden item needs another look")
    assert saved["review"]["complete"] and saved["review"]["needs_follow_up"]
    assert saved["review"]["remaining_elements"] == 1
    assert saved["review"]["completion_source"] == "explicit"


@pytest.mark.parametrize(
    "elements,extra",
    [
        ([], {}),
        ([item("text", text="")], {}),
        ([item("table", "table", "")], {}),
        ([item("text")], {"warnings": ["native_text_not_retained_review_page"]}),
        (
            [
                item(
                    "picture",
                    "image",
                    "",
                    asset=ASSET,
                    reasons=["image_content_not_yet_understood"],
                )
            ],
            {},
        ),
        (
            [
                item(
                    "supplement",
                    "image",
                    "",
                    asset=ASSET,
                    warnings=["native_image_supplement_not_retained_by_docling"],
                )
            ],
            {},
        ),
    ],
)
def test_empty_or_missing_content_cannot_be_waived_by_use(make_store, elements, extra):
    store = make_store([page(1, elements, **extra)])
    for element in elements:
        decide(store, element["id"])
    assert status(store)["needs_follow_up"]
    if not elements:
        assert not status(store)["complete"]
    with pytest.raises(ImportProblem, match="review_pending_acknowledgement_required"):
        review(store)
    assert review(store, acknowledge_pending=True)["review"]["complete"]
    assert store.documents["d001"]["document"]["publishable"] is False


def test_exclude_resolves_element_warning_but_not_whole_page_gap(make_store):
    store = make_store(
        [
            page(1, [item("image", "image", "", reasons=["image_content_not_yet_understood"])]),
            page(
                2,
                [item("image", "image", "", reasons=["image_content_not_yet_understood"])],
                warnings=["native_images_not_retained_as_pictures_review_page"],
            ),
        ]
    )
    decide(store, "image", "exclude")
    decide(store, "image", "exclude", number=2)
    assert not status(store)["needs_follow_up"]
    assert status(store, 2)["needs_follow_up"]


@pytest.mark.parametrize("action", ["needs_work", "unsure", "ocr", "vision", "full_page"])
def test_follow_up_actions_count_as_decided_but_not_ready(make_store, action):
    store = make_store([page(1, [item("text")])])
    decide(store, "text", action)
    assert status(store)["complete"]
    assert status(store)["needs_follow_up"]
    assert store.index()["documents"][0]["follow_up_page_count"] == 1


def test_legacy_decisions_preserved_and_priority_is_element_asset_page(make_store):
    legacy = {
        "schema_version": 1,
        "decisions": {
            "d001/p1/page": {"action": "use", "note": "Original page note", "custom": 7},
            f"asset/{ASSET_HASH}": {"action": "vision", "note": "Original shared note"},
            "d001/p1/element/image": {"action": "exclude", "note": "Original element note"},
            "legacy-unrelated": {"action": "unknown", "note": "Keep untouched"},
        },
        "custom_metadata": {"retain": True},
    }
    store = make_store([page(1, [item("image", asset=ASSET), item("text")])], decisions=legacy)
    original_document = deepcopy(store.documents["d001"]["document"])
    result = store.page("d001", 1)
    image, text_item = result["elements"]
    assert image["effective_source"] == "element"
    assert image["effective_decision"]["action"] == "exclude"
    assert image["asset_decision"]["note"] == "Original shared note"
    assert text_item["effective_source"] == "page"
    assert result["review"]["remaining_elements"] == 1
    assert not result["review"]["complete"]
    result["elements"][0]["text"] = "Client mutation must be isolated"
    result["page_decision"]["note"] = "Client mutation"
    assert store.documents["d001"]["document"] == original_document
    assert store.decision_snapshot() == legacy
    review(store, acknowledge_pending=True)
    assert read_json(store.decision_path) == legacy
    decide(store, "image", "needs_work")
    assert store.page("d001", 1)["elements"][0]["decision"]["note"] == "Original element note"
    decide(store, "image", "reset")
    assert store.page("d001", 1)["elements"][0]["effective_source"] == "asset"
    decide(store, ASSET_HASH, "reset", kind="asset")
    assert store.page("d001", 1)["elements"][0]["effective_source"] == "page"
    assert (
        store.decision_snapshot()["decisions"]["d001/p1/page"]
        == legacy["decisions"]["d001/p1/page"]
    )
    assert (
        store.decision_snapshot()["decisions"]["legacy-unrelated"]
        == legacy["decisions"]["legacy-unrelated"]
    )


def test_legacy_page_alone_needs_confirmation_and_unknown_is_follow_up(make_store):
    store = make_store(
        [page(1, [item("text")])],
        decisions={
            "schema_version": 1,
            "decisions": {
                "d001/p1/page": {"action": "use", "note": "Old page approval"},
                "d001/p1/element/text": {
                    "action": "future_unknown",
                    "note": "Imported old decision",
                },
            },
        },
    )
    assert status(store)["needs_follow_up"]
    decide(store, "text", "reset")
    assert not status(store)["complete"] and status(store)["remaining_elements"] == 1
    review(store, acknowledge_pending=True)
    assert status(store)["complete"] and status(store)["completion_source"] == "explicit"


def test_reopen_and_signature_invalidation_include_overridden_layers(make_store):
    store = make_store(
        [page(1, [item("image", asset=ASSET)]), page(2, [item("image", asset=ASSET)])]
    )
    decide(store, ASSET_HASH, kind="asset")
    decide(store, "image", "exclude")
    assert status(store)["complete"]
    review(store, "reopen", note="Rechecking")
    assert not status(store)["complete"]
    assert status(store)["completion_source"] == "reopened"
    reloaded = ReviewStore(store.source, store.output)
    assert not status(reloaded)["complete"]
    # Even an overridden shared-image layer is part of the evidence signature.
    decide(reloaded, ASSET_HASH, "needs_work", kind="asset", number=2)
    assert status(reloaded)["progress_stale"]
    assert status(reloaded)["complete"]
    assert status(reloaded)["completion_source"] == "elements"
    review(reloaded)
    decide(reloaded, "image", "reset")
    assert status(reloaded)["progress_stale"] and status(reloaded)["needs_follow_up"]


def test_progress_bound_to_source_object_and_parsed_result(make_store):
    store = make_store([page(1, [item("text")])])
    review(store, acknowledge_pending=True, note="Checked pending extraction")
    original = read_json(store.progress_path)["pages"]["d001/p1/page"]
    binding = original["binding"]
    assert binding["source_sha256"] == "a" * 64
    assert binding["object"] == "objects/synthetic"
    assert binding["result_sha256"] == digest_file(
        store.documents["d001"]["folder"] / "result.json"
    )
    for field, changed in (
        ("source_sha256", "b" * 64),
        ("object", "objects/new"),
        ("result_sha256", "c" * 64),
    ):
        altered = deepcopy(store.progress)
        altered["pages"]["d001/p1/page"]["binding"][field] = changed
        atomic_json(store.progress_path, altered)
        reloaded = ReviewStore(store.source, store.output)
        assert status(reloaded)["progress_stale"]
        assert not status(reloaded)["complete"]


@pytest.mark.parametrize("change", ["source", "object", "result"])
def test_changed_content_cannot_autocomplete_from_matching_old_element_ids(make_store, change):
    store = make_store([page(1, [item("text")])])
    decide(store, "text", note="Decision on the original content")
    review(store, note="Original content checked")
    old_decisions = store.decision_path.read_bytes()
    manifest = read_json(store.output / "manifest.json")
    folder = store.documents["d001"]["folder"]
    if change == "source":
        manifest["files"][0]["sha256"] = "b" * 64
        atomic_json(store.output / "manifest.json", manifest)
    elif change == "object":
        shutil.copytree(folder, store.output / "objects" / "replacement")
        manifest["files"][0]["object"] = "objects/replacement"
        atomic_json(store.output / "manifest.json", manifest)
    else:
        document = read_json(folder / "result.json")
        document["pages"][0]["elements"][0]["text"] = "Reparsed content, same element ID"
        atomic_json(folder / "result.json", document)
        marker = read_json(folder / "complete.json")
        marker["files"]["result.json"] = digest_file(folder / "result.json")
        atomic_json(folder / "complete.json", marker)
    reloaded = ReviewStore(store.source, store.output)
    result = status(reloaded)
    assert result["decided_elements"] == 1 and result["remaining_elements"] == 0
    assert result["progress_stale"] and not result["complete"]
    assert result["completion_source"] is None
    assert reloaded.index()["documents"][0]["checked_page_count"] == 0
    assert reloaded.decision_path.read_bytes() == old_decisions
    # New decisions alone do not erase the requirement to recheck changed content.
    decide(reloaded, "text", "exclude")
    assert not status(reloaded)["complete"]
    review(reloaded)
    assert status(reloaded)["complete"] and not status(reloaded)["progress_stale"]
    assert status(reloaded)["completion_source"] == "explicit"
    assert old_decisions != reloaded.decision_path.read_bytes()
    assert reloaded.page("d001", 1)["elements"][0]["decision"]["note"] == (
        "Decision on the original content"
    )


def test_failed_writes_preserve_disk_memory_and_report_no_success(make_store, monkeypatch):
    store = make_store([page(1, [item("text")])])
    decide(store, "text", note="Original note")
    review(store, note="Original progress")
    decisions, progress = store.decision_snapshot(), deepcopy(store.progress)
    decisions_bytes, progress_bytes = (
        store.decision_path.read_bytes(),
        store.progress_path.read_bytes(),
    )

    def fail_write(*args):
        raise OSError("private/path must not be shown")

    monkeypatch.setattr("course_import.review.atomic_json", fail_write)
    with pytest.raises(OSError):
        decide(store, "text", "exclude")
    with pytest.raises(OSError):
        review(store, "reopen")
    assert store.decision_snapshot() == decisions and store.progress == progress
    assert store.decision_path.read_bytes() == decisions_bytes
    assert store.progress_path.read_bytes() == progress_bytes
    assert status(store)["complete"]


def test_concurrent_decisions_do_not_lose_each_others_updates(make_store):
    store = make_store([page(1, [item("first"), item("second")])])
    start = threading.Barrier(3)
    errors = []

    def save(target):
        try:
            start.wait(timeout=5)
            decide(store, target)
        except Exception as error:  # noqa: BLE001 — collect thread failures for the assertion below
            errors.append(error)

    workers = [threading.Thread(target=save, args=(target,)) for target in ("first", "second")]
    for worker in workers:
        worker.start()
    start.wait(timeout=5)
    for worker in workers:
        worker.join(timeout=5)
    assert not errors and not any(worker.is_alive() for worker in workers)
    assert len(read_json(store.decision_path)["decisions"]) == 2
    assert status(store)["complete"]


def test_http_progress_auth_validation_and_sanitized_storage_failure(make_store, monkeypatch):
    store = make_store([page(1, [item("text")])])
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(store, "test-token"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(method, path, body=None, *, authorized=True):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["X-Review-Token"] = "test-token"
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    try:
        payload = {"doc_id": "d001", "page": 1, "action": "complete"}
        assert request("POST", "/api/review", payload, authorized=False)[0] == 403
        code, body = request("POST", "/api/review", payload)
        assert code == 400 and body["error"] == "review_pending_acknowledgement_required"
        code, body = request("POST", "/api/review", {**payload, "acknowledge_pending": True})
        assert code == 200 and body["review"]["complete"] and body["review"]["needs_follow_up"]
        assert request("POST", "/api/review", [payload])[0] == 400
        assert request("POST", "/api/review", {**payload, "page": True})[0] == 400
        assert request("GET", "/api/index")[1]["documents"][0]["checked_page_count"] == 1
        assert request("GET", "/api/document/d001?page=1")[1]["review"]["remaining_elements"] == 1

        def fail_write(*args):
            raise OSError("/private/material/location")

        monkeypatch.setattr("course_import.review.atomic_json", fail_write)
        code, body = request("POST", "/api/review", {**payload, "action": "reopen"})
        assert code == 503 and body == {"error": "review_save_failed"}
        assert status(store)["complete"]
        code, body = request(
            "POST",
            "/api/decision",
            {
                "doc_id": "d001",
                "page": 1,
                "target_type": "element",
                "target_id": "text",
                "action": "use",
            },
        )
        assert code == 503 and body == {"error": "review_save_failed"}
        assert store.decision_snapshot()["decisions"] == {}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
