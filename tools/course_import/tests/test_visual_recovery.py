import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

import recover_remaining_images as vision


def test_schema_failure_is_retried_only_once():
    calls = []

    def caller(state, pages, stage, proposal, allow_model, ledger, **kwargs):
        calls.append((stage, kwargs["attempt"]))
        return {"status": "failed", "error_code": "proposal_page_coverage"}

    recovery, qa = vision.two_pass_with_one_retry(None, [{}], True, {}, caller)

    assert recovery["status"] == "failed"
    assert qa["status"] == "not_attempted"
    assert calls == [("recover", 0), ("recover", 1)]


def test_failed_qa_gets_one_corrected_proposal_and_one_final_check():
    calls = []

    def caller(state, pages, stage, proposal, allow_model, ledger, **kwargs):
        calls.append((stage, kwargs["attempt"], tuple(kwargs.get("feedback") or ())))
        if stage == "recover":
            return {"status": "ok", "data": {"pages": []}}
        if kwargs["attempt"] == 0:
            return {
                "status": "ok",
                "data": {
                    "checks": [
                        {
                            "page_id": "p1",
                            "group_id": "g1",
                            "pass": False,
                            "problems": ["arrow direction missing"],
                        }
                    ]
                },
            }
        return {
            "status": "ok",
            "data": {
                "checks": [
                    {
                        "page_id": "p1",
                        "group_id": "g1",
                        "pass": True,
                        "problems": [],
                    }
                ]
            },
        }

    recovery, qa = vision.two_pass_with_one_retry(None, [{}], True, {}, caller)

    assert recovery["status"] == qa["status"] == "ok"
    assert calls == [
        ("recover", 0, ()),
        ("qa", 0, ()),
        ("recover", 1, ("arrow direction missing",)),
        ("qa", 1, ("Verify the corrected proposal.",)),
    ]


def test_only_qa_passed_candidate_becomes_evidence():
    common = {
        "source": "slides.pdf",
        "source_sha256": "s" * 64,
        "page": 2,
        "asset_sha256": "a" * 64,
        "canonical_image_id": "image-1",
        "canonical_decision": "transcribed",
        "represented_by": [],
        "reason": "visible relationship",
        "recovery_cache_key": "recover",
        "qa_cache_key": "qa",
    }
    report = {
        "snapshot_id": "snapshot",
        "charged_or_reserved_usd": 0.01,
        "candidates": [
            {
                **common,
                "element_id": "image-1",
                "decision": "transcribed",
                "blocks": [{"kind": "diagram", "text": "A -> B"}],
                "qa_pass": True,
            },
            {
                **common,
                "element_id": "image-2",
                "decision": "transcribed",
                "blocks": [{"kind": "diagram", "text": "unverified"}],
                "qa_pass": False,
            },
        ],
    }

    evidence = vision.evidence_from_candidates(report)

    assert [row["element_id"] for row in evidence["transcriptions"]] == ["image-1"]
    assert evidence["dispositions"] == []
