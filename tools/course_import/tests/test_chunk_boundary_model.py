import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError

import pytest

from course_import.chunk_boundary_model import BoundaryPlanner
from course_import.chunk_schema import ChunkConfig
from course_import.common import read_json

PRICING = {
    "source": "https://api-docs.deepseek.com/quick_start/pricing/",
    "checked_at": datetime.now(UTC).date().isoformat(),
    "input_miss_per_million": 0.3,
    "output_per_million": 1.2,
}


def unit(identifier="a", page=1, source="one.pdf", text="Exact source text\n  a += 1;"):
    return {
        "id": identifier,
        "document_id": source,
        "document_revision": "r1",
        "source": source,
        "page": page,
        "kind": "text",
        "title_path": ["Review"],
        "text": text,
        "source_refs": [{"page": page, "element_id": identifier}],
        "quality": "usable",
        "issues": [],
        "dependency_group": "",
    }


def response(ids=("a",), usage=None, groups=None):
    if groups is None:
        groups = [{"unit_ids": list(ids), "title_unit_id": ids[0], "shared_unit_ids": []}]
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps({"groups": groups}),
                },
            }
        ],
        "usage": usage if usage is not None else {"prompt_tokens": 100, "completion_tokens": 10},
    }


def client(tmp_path, transport, **kwargs):
    values = {
        "config": ChunkConfig(),
        "api_key": "secret-api-key-never-persist",
        "pricing": PRICING,
        "transport": transport,
    }
    values.update(kwargs)
    return BoundaryPlanner(tmp_path / "state", **values)


def test_cache_is_offline_reusable_and_usage_is_persisted_without_key_or_source_rewrite(
    tmp_path,
):
    calls = []

    def transport(payload, api_key):
        calls.append((payload, api_key))
        return response()

    source = [unit()]
    original = deepcopy(source)
    first = client(tmp_path, transport).plan(source)
    assert first["status"] == "planned"
    assert first["request_count"] == 1
    assert first["spent_usd"] == pytest.approx((100 * 0.3 + 10 * 1.2) / 1_000_000)
    payload, key = calls[0]
    assert key == "secret-api-key-never-persist"
    assert payload["model"] == "deepseek-flash"
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["stream"] is False
    assert payload["messages"][0]["role"] == "system"
    assert json.loads(payload["messages"][1]["content"])[0]["text"] == source[0]["text"]

    def forbidden(*_):
        pytest.fail("a cache hit must not call transport")

    second = client(tmp_path, forbidden, api_key=None, pricing=None).plan(source)
    assert second["status"] == "cached"
    assert second["groups"] == first["groups"]
    assert second["request_count"] == 1 and second["spent_usd"] == first["spent_usd"]
    assert source == original
    for path in (tmp_path / "state").rglob("*"):
        if path.is_file():
            assert "secret-api-key-never-persist" not in path.read_text()
            assert "Authorization" not in path.read_text()
    ledger = read_json(tmp_path / "state" / "ledger.json")
    assert ledger["entries"][0]["usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 10,
    }


def test_cache_key_binds_text_prompt_and_model_parameters(tmp_path, monkeypatch):
    calls = []

    def transport(payload, _):
        calls.append(payload)
        return response()

    planner = client(tmp_path, transport)
    planner.plan([unit()])
    planner.plan([unit(text="different source")])
    changed = client(tmp_path, transport, config=replace(ChunkConfig(), model_max_output=1000))
    changed.plan([unit()])
    monkeypatch.setattr("course_import.chunk_boundary_model.PROMPT", "New boundary policy")
    planner.plan([unit()])
    assert len(calls) == 4
    assert read_json(tmp_path / "state" / "ledger.json")["request_count"] == 4


@pytest.mark.parametrize(
    "pricing",
    [
        None,
        {},
        {k: v for k, v in PRICING.items() if k != "checked_at"},
        {**PRICING, "checked_at": "not-a-date"},
        {**PRICING, "source": ""},
        {**PRICING, "source": "https://example.com/pricing/"},
        {
            **PRICING,
            "checked_at": (datetime.now(UTC) - timedelta(days=31)).date().isoformat(),
        },
        {
            **PRICING,
            "checked_at": (datetime.now(UTC) + timedelta(days=1)).date().isoformat(),
        },
        {**PRICING, "input_miss_per_million": -1},
        {**PRICING, "output_per_million": float("nan")},
    ],
)
def test_unverified_pricing_never_calls_transport(tmp_path, pricing):
    def forbidden(*_):
        pytest.fail("missing or invalid pricing must defer")

    result = client(tmp_path, forbidden, pricing=pricing).plan([unit()])
    assert result["status"] == "deferred"
    assert result["issues"] == ["boundary_verified_pricing_unavailable"]
    assert result["request_count"] == 0


def test_missing_key_never_calls_transport(tmp_path):
    def forbidden(*_):
        pytest.fail("missing key must defer")

    result = client(tmp_path, forbidden, api_key=None).plan([unit()])
    assert result["issues"] == ["boundary_api_key_unavailable"]
    assert result["request_count"] == 0


def test_official_price_checked_thirty_days_ago_is_still_accepted(tmp_path):
    pricing = {
        **PRICING,
        "checked_at": (datetime.now(UTC) - timedelta(days=30)).date().isoformat(),
    }
    result = client(tmp_path, lambda *_: response(), pricing=pricing).plan([unit()])
    assert result["status"] == "planned"
    assert result["request_count"] == 1


def test_utf8_byte_floor_cannot_be_bypassed_by_an_underestimating_counter(tmp_path):
    measured = []

    def counter(text):
        measured.append(text)
        return 0

    def forbidden(*_):
        pytest.fail("UTF-8 byte reserve must exceed tiny budget")

    planner = client(
        tmp_path,
        forbidden,
        counter=counter,
        config=replace(
            ChunkConfig(),
            model_budget_usd=0.00025,
            model_max_output=200,
        ),
    )
    result = planner.plan([unit(text="中文内容" * 100)])
    assert measured and len(measured[0].encode("utf-8")) > len(measured[0])
    assert result["issues"] == ["boundary_budget_insufficient"]
    assert result["request_count"] == 0


def test_retries_share_request_cap_and_unknown_usage_is_not_refunded_across_reruns(
    tmp_path,
):
    calls = []

    def failed(payload, key):
        calls.append(payload)
        raise URLError(f"transport detail contains {key}")

    config = replace(ChunkConfig(), max_model_requests=2)
    result = client(tmp_path, failed, config=config, max_retries=5).plan([unit()])
    assert result["status"] == "deferred"
    assert result["issues"] == ["boundary_request_limit"]
    assert result["request_count"] == 2 and len(calls) == 2
    ledger = read_json(tmp_path / "state" / "ledger.json")
    assert ledger["spent_usd"] == pytest.approx(sum(e["reserved_usd"] for e in ledger["entries"]))
    assert all(e["state"] == "transport_failed_unknown_usage" for e in ledger["entries"])
    second = client(tmp_path, failed, config=config, max_retries=5).plan([unit()])
    assert second["request_count"] == 2 and len(calls) == 2
    assert second["spent_usd"] == ledger["spent_usd"]
    assert "secret-api-key-never-persist" not in json.dumps(ledger)
    assert "secret-api-key-never-persist" not in json.dumps(result)


def test_global_authorized_request_ceiling_counts_every_retry(tmp_path):
    calls = []

    def failed(*_):
        calls.append(1)
        raise TimeoutError("unknown response")

    first = client(tmp_path, failed, max_retries=19).plan([unit()])
    assert len(calls) == first["request_count"] == 20
    second = client(tmp_path, failed, max_retries=19).plan([unit(text="new input")])
    assert second["issues"] == ["boundary_request_limit"]
    assert len(calls) == 20


def test_reserved_failures_exhaust_small_budget_before_request_limit(tmp_path):
    calls = []

    def failed(*_):
        calls.append(1)
        raise TimeoutError("unknown bill")

    config = replace(ChunkConfig(), model_budget_usd=0.004)
    result = client(tmp_path, failed, config=config, max_retries=19).plan([unit()])
    assert result["issues"] == ["boundary_budget_insufficient"]
    assert 0 < len(calls) < 20
    assert 0 < result["spent_usd"] <= config.model_budget_usd
    again = client(tmp_path, failed, config=config, max_retries=19).plan([unit()])
    assert again["request_count"] == result["request_count"]


def test_nonretryable_http_error_is_charged_once_and_error_details_are_not_saved(
    tmp_path,
):
    calls = []

    def failed(*_):
        calls.append(1)
        raise HTTPError("https://api.deepseek.com", 401, "private-key-detail", {}, None)

    result = client(tmp_path, failed, max_retries=5).plan([unit()])
    assert result["status"] == "failed"
    assert result["request_count"] == len(calls) == 1
    assert "private-key-detail" not in json.dumps(result)
    assert "private-key-detail" not in (tmp_path / "state" / "ledger.json").read_text()


@pytest.mark.parametrize(
    "groups",
    [
        [{"unit_ids": ["unknown"], "title_unit_id": "unknown", "shared_unit_ids": []}],
        [{"unit_ids": ["a", "a"], "title_unit_id": "a", "shared_unit_ids": []}],
        [
            {
                "unit_ids": ["a"],
                "title_unit_id": "a",
                "shared_unit_ids": [],
                "text": "replacement",
            }
        ],
    ],
)
def test_invalid_group_responses_are_accounted_but_not_cached(tmp_path, groups):
    result = client(tmp_path, lambda *_: response(groups=groups)).plan([unit()])
    assert result["status"] == "failed"
    assert result["issues"] == ["boundary_invalid_response"]
    assert result["request_count"] == 1 and result["spent_usd"] > 0
    assert not list((tmp_path / "state").glob("cache/*.json"))


def test_missing_usage_keeps_reservation_even_for_successful_response(tmp_path):
    result = client(tmp_path, lambda *_: response(usage={})).plan([unit()])
    assert result["status"] == "planned"
    ledger = read_json(tmp_path / "state" / "ledger.json")
    assert ledger["spent_usd"] == ledger["entries"][0]["reserved_usd"]


def test_corrupted_ledger_is_fail_closed_not_a_fresh_allowance(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "ledger.json").write_text('{"request_count":20}')

    def forbidden(*_):
        pytest.fail("an invalid ledger must not reset spending")

    result = client(tmp_path, forbidden).plan([unit()])
    assert result["status"] == "deferred"
    assert result["issues"] == ["boundary_state_unavailable"]


@pytest.mark.parametrize(
    "units",
    [
        [unit(), unit("b", page=5)],
        [unit(), unit("b", source="two.pdf")],
    ],
)
def test_scope_is_checked_before_any_transport(tmp_path, units):
    def forbidden(*_):
        pytest.fail("out-of-scope window must not be sent")

    result = client(tmp_path, forbidden).plan(units)
    assert result["issues"] == ["boundary_window_out_of_scope"]


def test_response_usage_above_reservation_stops_subsequent_requests(tmp_path):
    calls = []

    def oversized(*_):
        calls.append(1)
        return response(usage={"prompt_tokens": 1_000_000, "completion_tokens": 100})

    first = client(tmp_path, oversized).plan([unit()])
    assert first["spent_usd"] > 0.10
    second = client(tmp_path, oversized).plan([unit(text="different")])
    assert second["issues"] == ["boundary_budget_insufficient"]
    assert len(calls) == 1


def test_required_output_too_large_is_deferred_before_paid_transport(tmp_path):
    def forbidden(*_):
        pytest.fail("IDs cannot fit a complete response")

    result = client(tmp_path, forbidden).plan([unit("a" * 1500)])
    assert result["status"] == "deferred"
    assert result["issues"] == ["boundary_output_capacity_insufficient"]
    assert result["request_count"] == 0
    assert result["spent_usd"] == 0
