import json
from copy import deepcopy
from pathlib import Path

import pytest

from course_import.chunk_boundary_model import estimate_boundary_output_tokens
from course_import.chunk_schema import ChunkConfig
from course_import.chunk_topics import plan_topics
from course_import.common import ImportProblem


def unit(identifier, page=1, title="Concrete topic", group="", source="one.pdf", text=None):
    return {
        "id": identifier,
        "document_id": source,
        "document_revision": "revision-1",
        "source": source,
        "page": page,
        "kind": "text",
        "title_path": [title] if title else [],
        "text": text if text is not None else f"Exact source: {identifier}\n  a += 1;",
        "source_refs": [{"page": page, "element_id": identifier}],
        "quality": "usable",
        "issues": [],
        "dependency_group": group,
    }


def group(ids, title=None, shared=None):
    return {
        "unit_ids": ids,
        "title_unit_id": title or ids[0],
        "shared_unit_ids": shared or [],
    }


def summary(result):
    return next(i for i in result["issues"] if i["kind"] == "boundary_planning_summary")


def covered(result):
    return [i for t in result["topics"] for i in t["unit_ids"]]


def slide(page, chapter, leaf, bodies):
    values = []
    for index, title in enumerate([chapter, leaf] if leaf else [chapter]):
        item = unit(f"p{page}-h{index}", page=page, title=title, text=title)
        item["kind"] = "title"
        item["source_refs"][0]["bbox"] = [
            0.1,
            0.04 + index * 0.065,
            0.7,
            0.09 + index * 0.065,
        ]
        values.append(item)
    for index, (kind, text) in enumerate(bodies):
        item = unit(f"p{page}-b{index}", page=page, title=leaf or chapter, text=text)
        item["kind"] = kind
        values.append(item)
    return values


@pytest.mark.parametrize(
    "leaf",
    [
        "Sentinel-Controlled Repetition",
        "Counter-Controlled Repetition: for",
        "Program Modules in Java",
    ],
)
def test_matching_real_slide_heading_structure_merges_without_a_model(leaf):
    source = slide(6, "1.Repetition Structure", leaf, [("text", "Definition and basic rules.")])
    source += slide(
        7,
        "1.Repetition Structure",
        leaf,
        [("text", "Further details and worked application.")],
    )
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    merged = next(
        t
        for t in result["topics"]
        if len({next(u["page"] for u in source if u["id"] == i) for i in t["unit_ids"]}) == 2
    )
    assert merged["title_path"] == ["1.Repetition Structure", leaf]
    assert merged["boundary_state"] == "confirmed"
    assert merged["continuation_links"][0]["method"] == "repeated_heading_structure"
    assert summary(result)["candidate_windows"] == 0
    assert sorted(covered(result)) == sorted(u["id"] for u in source)
    assert source == before


def test_verbatim_long_task_connects_generic_example_code_to_specific_topic():
    task = "Develop a class-averaging program that processes grades for an arbitrary number of students each time it's run."
    source = slide(
        6,
        "1.Repetition Structure",
        "Sentinel-Controlled Repetition",
        [("text", "A sentinel marks the end of input.")],
    )
    source += slide(
        7,
        "1.Repetition Structure",
        "Sentinel-Controlled Repetition",
        [
            ("text", "\uf07d Example: " + task),
            ("text", "Initialize total and count, then repeat input."),
        ],
    )
    source += slide(
        8,
        "1.Repetition Structure Example",
        None,
        [
            ("text", "\uf07d " + task),
            ("code", "while (grade != -1) { total += grade; }"),
        ],
    )
    source += slide(
        9,
        "1.Repetition Structure",
        "Counter-Controlled Repetition",
        [("text", "A counter fixes the number of iterations.")],
    )
    result = plan_topics(source, ChunkConfig())
    parent = next(t for t in result["topics"] if "p8-b1" in t["unit_ids"])
    assert {next(u["page"] for u in source if u["id"] == i) for i in parent["unit_ids"]} == {
        6,
        7,
        8,
    }
    assert parent["title_path"][-1] == "Sentinel-Controlled Repetition"
    assert parent["boundary_state"] == "confirmed"
    assert [link["method"] for link in parent["continuation_links"]] == [
        "repeated_heading_structure",
        "repeated_example_statement",
    ]
    assert parent["continuation_links"][-1]["evidence"]["statement_unit_ids"] == [
        "p7-b0",
        "p8-b0",
    ]
    assert "p9-b0" not in parent["unit_ids"]


@pytest.mark.parametrize("change", ["chapter", "leaf", "layout", "generic"])
def test_structural_continuation_rejects_conflicting_or_generic_evidence(change):
    leaf = "Examples" if change == "generic" else "Sentinel-Controlled Repetition"
    source = slide(6, "1.Repetition Structure", leaf, [("text", "First explanation.")])
    source += slide(
        7,
        "2.Methods" if change == "chapter" else "1.Repetition Structure",
        "Counter-Controlled Repetition" if change == "leaf" else leaf,
        [("text", "Different continuation.")],
    )
    if change == "layout":
        next(u for u in source if u["id"] == "p7-h1")["source_refs"][0]["bbox"][1] = 0.2
    result = plan_topics(source, ChunkConfig())
    assert not any("p6-b0" in t["unit_ids"] and "p7-b0" in t["unit_ids"] for t in result["topics"])


def test_identically_named_numbered_chapters_remain_distinct():
    source = slide(
        6,
        "1.Introduction",
        "Program Modules in Java",
        [("text", "First chapter explanation.")],
    )
    source += slide(
        7,
        "2.Introduction",
        "Program Modules in Java",
        [("text", "Second chapter explanation.")],
    )
    result = plan_topics(source, ChunkConfig())
    assert not any("p6-b0" in t["unit_ids"] and "p7-b0" in t["unit_ids"] for t in result["topics"])
    assert sorted(covered(result)) == sorted(u["id"] for u in source)


@pytest.mark.parametrize("leaf", ["\uf07d Example 2", "• 2. Review", "3) Quiz 4", "- Exercise (2)"])
def test_bulleted_or_numbered_generic_leaf_titles_do_not_justify_continuation(leaf):
    source = slide(6, "1.Repetition Structure", leaf, [("text", "First unrelated task.")])
    source += slide(7, "1.Repetition Structure", leaf, [("text", "Second unrelated task.")])
    result = plan_topics(source, ChunkConfig())
    assert not any("p6-b0" in t["unit_ids"] and "p7-b0" in t["unit_ids"] for t in result["topics"])
    assert sorted(covered(result)) == sorted(u["id"] for u in source)


def test_intervening_specific_diagram_heading_blocks_structural_continuation():
    leaf = "Sentinel-Controlled Repetition"
    source = slide(6, "1.Repetition Structure", leaf, [("text", "First explanation.")])
    heading = unit("diagram-heading", page=6, title="Counter flowchart", text="Counter flowchart")
    heading["kind"] = "title"
    heading["source_refs"][0]["bbox"] = [0.1, 0.5, 0.7, 0.55]
    pending = unit("diagram-pending", page=6, title="Counter flowchart", text="")
    pending["kind"] = "image"
    pending["quality"] = "pending"
    source += [heading, pending]
    source += slide(7, "1.Repetition Structure", leaf, [("text", "Further explanation.")])
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    assert not any("p6-b0" in t["unit_ids"] and "p7-b0" in t["unit_ids"] for t in result["topics"])
    diagram = next(t for t in result["topics"] if "diagram-pending" in t["unit_ids"])
    assert diagram["unit_ids"] == ["diagram-heading", "diagram-pending"]
    assert sorted(covered(result)) == sorted(u["id"] for u in source)
    assert source == before


@pytest.mark.parametrize(
    "right_text,chapter",
    [
        ("A short task.", "1.Repetition Structure Example"),
        (
            "A different sufficiently long task that does not repeat the precise source requirement from the preceding page.",
            "1.Repetition Structure Example",
        ),
        (
            "Develop a class-averaging program that processes grades for an arbitrary number of students each time it's run.",
            "2.Methods Example",
        ),
        (
            "Develop a class-averaging program that processes grades for an arbitrary number of students each time it's run.",
            "2.Repetition Structure Example",
        ),
    ],
)
def test_example_heading_alone_or_a_different_task_cannot_inherit_previous_topic(
    right_text, chapter
):
    task = "Develop a class-averaging program that processes grades for an arbitrary number of students each time it's run."
    source = slide(
        7,
        "1.Repetition Structure",
        "Sentinel-Controlled Repetition",
        [("text", "Example: " + task)],
    )
    source += slide(
        8,
        chapter,
        None,
        [("text", right_text), ("code", "while (condition) { work(); }")],
    )
    result = plan_topics(source, ChunkConfig())
    assert not any("p7-b0" in t["unit_ids"] and "p8-b1" in t["unit_ids"] for t in result["topics"])


def test_real_lab03_source_joins_three_topics_and_keeps_the_next_topics_out():
    path = (
        Path(__file__).resolve().parents[3]
        / "data/course_imports/chunks-draft-20261124-final/units.jsonl"
    )
    if not path.exists():
        pytest.skip("real extracted course fixture is not installed")
    source = [
        item
        for item in (json.loads(line) for line in path.read_text().splitlines())
        if item["source"] == "Lab03Slides_Loops_static_methods.pdf"
        and item["page"] in {6, 7, 8, 9, 10, 11, 12, 35, 36, 37}
    ]
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    by_id = {u["id"]: u for u in source}
    for leaf, expected in [
        ("Sentinel-Controlled Repetition", {6, 7, 8}),
        ("Counter-Controlled Repetition: for", {10, 11}),
        ("Program Modules in Java", {35, 36}),
    ]:
        candidates = [
            t
            for t in result["topics"]
            if t["title_path"][-1:] == [leaf]
            and any(by_id[i]["kind"] not in {"title", "image"} for i in t["unit_ids"])
        ]
        assert len(candidates) == 1
        assert {by_id[i]["page"] for i in candidates[0]["unit_ids"]} == expected
        assert candidates[0]["boundary_state"] == "confirmed"
    assert source == before
    assert sorted(covered(result)) == sorted(by_id)


def test_specific_subheadings_on_same_page_stay_separate_without_a_model():
    source = [unit("a", title="Reading cells"), unit("b", title="Updating cells")]
    result = plan_topics(source, ChunkConfig())
    assert [t["unit_ids"] for t in result["topics"]] == [["a"], ["b"]]
    assert all(t["boundary_state"] == "confirmed" for t in result["topics"])
    assert summary(result)["candidate_windows"] == 0


def test_strong_dependency_wins_over_different_subheadings_without_losing_units():
    source = [
        unit("code", title="Code", group="pair"),
        unit("answer", title="Output", group="pair"),
    ]
    result = plan_topics(source, ChunkConfig())
    assert covered(result) == ["code", "answer"]
    assert len(result["topics"]) == 1
    assert result["topics"][0]["boundary_state"] == "provisional"


@pytest.mark.parametrize("continuation", ["Concrete topic (continued)", "Concrete topic（续）"])
def test_adjacent_specific_title_with_explicit_continuation_merges(continuation):
    source = [unit("a"), unit("b", page=2, title=continuation)]
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    assert [t["unit_ids"] for t in result["topics"]] == [["a", "b"]]
    assert result["topics"][0]["title_path"] == ["Concrete topic"]
    assert source == before


def test_same_title_without_marker_is_provisional_and_not_merged():
    result = plan_topics([unit("a"), unit("b", page=2)], ChunkConfig())
    assert [t["unit_ids"] for t in result["topics"]] == [["a"], ["b"]]
    assert all(t["boundary_state"] == "provisional" for t in result["topics"])
    assert summary(result)["deferred_windows"] == 1


def test_incidental_continued_word_in_body_is_not_a_continuation_marker():
    source = [unit("a"), unit("b", page=2, text="We continued a different discussion.")]
    assert len(plan_topics(source, ChunkConfig())["topics"]) == 2


@pytest.mark.parametrize("title", ["Review", "Examples", "Examples (continued)", "复习"])
def test_generic_headings_do_not_merge_across_pages(title):
    result = plan_topics([unit("a", title=title), unit("b", page=2, title=title)], ChunkConfig())
    assert [t["unit_ids"] for t in result["topics"]] == [["a"], ["b"]]


def test_model_windows_are_bounded_to_four_pages_and_one_document():
    calls = []

    def planner(units):
        calls.append(deepcopy(units))
        return {"status": "planned", "groups": [group([u["id"]]) for u in units]}

    source = [unit(f"a{p}", page=p, title="Examples") for p in range(1, 10)]
    source.append(unit("other", source="two.pdf", title="Review"))
    result = plan_topics(source, ChunkConfig(), planner)
    assert len(calls) == 4
    assert [len(c) for c in calls] == [4, 4, 1, 1]
    assert all(len({u["source"] for u in call}) == 1 for call in calls)
    assert all(max(u["page"] for u in c) - min(u["page"] for u in c) < 4 for c in calls)
    assert set(covered(result)) == {u["id"] for u in source}
    assert summary(result)["model_resolved_windows"] == 4


@pytest.mark.parametrize(
    "groups",
    [
        [group(["a"])],
        [group(["a", "unknown"])],
        [group(["a", "a", "b"])],
        [group(["a", "b"], title="unknown")],
        [{**group(["a", "b"]), "text": "Model replacement body"}],
    ],
)
def test_invalid_model_grouping_falls_back_with_complete_source_coverage(groups):
    source = [unit("a", title="Examples"), unit("b", title="Examples")]
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig(), lambda _: {"status": "planned", "groups": groups})
    assert sorted(covered(result)) == ["a", "b"]
    assert all(t["boundary_state"] == "provisional" for t in result["topics"])
    assert any(i["kind"] == "boundary_plan_rejected" for i in result["issues"])
    assert source == before


def test_model_cannot_split_strong_dependency_group():
    source = [
        unit("a", title="Examples", group="g"),
        unit("b", title="Examples", group="g"),
    ]
    result = plan_topics(
        source,
        ChunkConfig(),
        lambda _: {
            "status": "planned",
            "groups": [group(["a"]), group(["b"])],
        },
    )
    assert [t["unit_ids"] for t in result["topics"]] == [["a", "b"]]
    assert any(i.get("reason") == "boundary_dependency_group_split" for i in result["issues"])


def test_model_cannot_merge_generic_cross_page_topics():
    cases = [
        [unit("a", title="Examples"), unit("b", page=2, title="Examples")],
    ]
    for source in cases:
        result = plan_topics(
            source,
            ChunkConfig(),
            lambda units: {
                "status": "planned",
                "groups": [group([u["id"] for u in units])],
            },
        )
        assert len(result["topics"]) > 1
        assert set(covered(result)) == {u["id"] for u in source}
        assert summary(result)["failed_windows"] == 1


def test_shared_context_is_explicit_and_whole_dependency_group_is_required():
    source = [
        unit("a", title="Examples", group="g"),
        unit("b", title="Examples", group="g"),
        unit("c", title="Review"),
    ]
    groups = [group(["a", "b"]), group(["c"], shared=["a", "b"])]
    result = plan_topics(source, ChunkConfig(), lambda _: {"status": "planned", "groups": groups})
    assert covered(result) == ["a", "b", "c"]
    assert result["topics"][1]["shared_unit_ids"] == ["a", "b"]
    groups[1]["shared_unit_ids"] = ["a"]
    rejected = plan_topics(source, ChunkConfig(), lambda _: {"status": "planned", "groups": groups})
    assert any(
        i.get("reason") == "boundary_shared_dependency_group_split" for i in rejected["issues"]
    )


def test_dependency_larger_than_window_is_not_split_or_sent_to_model():
    source = [
        unit("a", page=1, group="g", title="Examples"),
        unit("b", page=5, group="g", title="Examples"),
    ]

    def forbidden(_):
        pytest.fail("oversized dependency group must not be sent")

    result = plan_topics(source, ChunkConfig(), forbidden)
    assert [t["unit_ids"] for t in result["topics"]] == [["a", "b"]]
    assert result["topics"][0]["boundary_state"] == "provisional"
    assert summary(result)["deferred_windows"] == 1


def test_optional_planner_cannot_mutate_source_and_deferred_is_recorded():
    source = [unit("a", title="Review")]
    before = deepcopy(source)

    def planner(units):
        units[0]["text"] = "rewritten"
        return {"status": "deferred", "issues": ["boundary_budget_insufficient"]}

    result = plan_topics(source, ChunkConfig(), planner)
    assert source == before
    assert covered(result) == ["a"]
    assert summary(result)["deferred_windows"] == 1


def test_duplicate_input_ids_are_rejected_instead_of_silently_dropped():
    with pytest.raises(ImportProblem, match="duplicate_chunk_unit_id"):
        plan_topics([unit("same"), unit("same")], ChunkConfig())


def test_five_page_explicit_continuation_is_one_rule_topic_without_model_windows():
    source = [unit("p1")]
    source.extend(unit(f"p{p}", page=p, title="Concrete topic (continued)") for p in range(2, 6))

    def forbidden(_):
        pytest.fail("confirmed rule topic must not be sent to model")

    result = plan_topics(source, ChunkConfig(), forbidden)
    assert [t["unit_ids"] for t in result["topics"]] == [[f"p{p}" for p in range(1, 6)]]
    assert result["topics"][0]["boundary_state"] == "confirmed"
    assert summary(result)["candidate_windows"] == 0


def test_model_can_confirm_same_specific_title_continuation_without_explicit_marker():
    source = [unit("a"), unit("b", page=2)]
    before = deepcopy(source)
    rules = plan_topics(source, ChunkConfig())
    assert [t["unit_ids"] for t in rules["topics"]] == [["a"], ["b"]]
    assert all(t["boundary_state"] == "provisional" for t in rules["topics"])

    planned = plan_topics(
        source,
        ChunkConfig(),
        lambda _: {
            "status": "planned",
            "groups": [group(["a", "b"])],
        },
    )
    assert len(planned["topics"]) == 1
    topic = planned["topics"][0]
    assert topic["unit_ids"] == ["a", "b"]
    assert topic["boundary_state"] == "confirmed"
    assert topic["title_path"] == ["Concrete topic"]
    assert topic["continuation_links"] == [
        {
            "from_unit_id": "a",
            "to_unit_id": "b",
            "from_page": 1,
            "to_page": 2,
            "method": "model",
        }
    ]
    assert source == before


def test_model_cannot_bridge_nonadjacent_pages_with_matching_titles():
    source = [unit(f"p{page}", page=page) for page in (1, 2, 4, 5)]
    result = plan_topics(
        source,
        ChunkConfig(),
        lambda units: {
            "status": "planned",
            "groups": [group([u["id"] for u in units])],
        },
    )
    assert set(covered(result)) == {u["id"] for u in source}
    assert any(i.get("reason") == "boundary_pages_not_adjacent" for i in result["issues"])
    assert all(not ({"p2", "p4"} <= set(t["unit_ids"])) for t in result["topics"])


def test_model_only_receives_ambiguous_neighborhood_not_confirmed_neighbors():
    source = [
        unit("known-before", title="Reading cells"),
        unit("ambiguous", title="Examples"),
        unit("known-after", title="Updating cells"),
    ]
    calls = []

    def planner(units):
        calls.append([u["id"] for u in units])
        return {"status": "failed", "issues": ["boundary_invalid_response"]}

    result = plan_topics(source, ChunkConfig(), planner)
    assert calls == [["ambiguous"]]
    assert [(t["unit_ids"], t["boundary_state"]) for t in result["topics"]] == [
        (["known-before"], "confirmed"),
        (["ambiguous"], "provisional"),
        (["known-after"], "confirmed"),
    ]


def test_long_ids_shrink_model_windows_before_requesting_boundaries():
    source = [unit(f"{n}-" + "a" * 160, title="Examples") for n in range(10)]
    calls = []

    def planner(units):
        calls.append(deepcopy(units))
        return {"status": "planned", "groups": [group([u["id"]]) for u in units]}

    result = plan_topics(source, ChunkConfig(), planner)
    assert len(calls) > 1
    assert all(estimate_boundary_output_tokens(c) <= 1200 for c in calls)
    assert set(covered(result)) == {u["id"] for u in source}
    assert len(covered(result)) == len(source)


def test_oversized_atomic_response_is_deferred_without_calling_planner():
    source = [
        unit("a" * 1500, title="Examples", group="g"),
        unit("b" * 1500, title="Examples", group="g"),
    ]

    def forbidden(_):
        pytest.fail("atomic group cannot fit output allowance")

    result = plan_topics(source, ChunkConfig(), forbidden)
    assert covered(result) == [u["id"] for u in source]
    assert len(result["topics"]) == 1
    assert summary(result)["deferred_windows"] == 1
    assert any(i["kind"] == "boundary_output_capacity_insufficient" for i in result["issues"])


def test_repeated_main_headers_do_not_hide_real_p6_p7_subheading_ambiguity():
    # Mirrors Lab03 p6/p7: a repeated main heading precedes the same specific
    # Sentinel-Controlled Repetition heading and distinct explanatory bodies.
    source = []
    for page, body in [
        (6, "A sentinel value indicates end of data entry."),
        (7, "Example: a class-averaging program for arbitrary students."),
    ]:
        main = unit(f"main-{page}", page=page, title="1.Repetition Structure")
        main.update(kind="title", text="1.Repetition Structure")
        subtitle = unit(f"sub-{page}", page=page, title="Sentinel-Controlled Repetition")
        subtitle.update(kind="title", text="Sentinel-Controlled Repetition")
        source.extend(
            [
                main,
                subtitle,
                unit(
                    f"body-{page}",
                    page=page,
                    title="Sentinel-Controlled Repetition",
                    text=body,
                ),
            ]
        )
    before = deepcopy(source)
    calls = []

    def exhausted(units):
        calls.append([u["id"] for u in units])
        return {"status": "deferred", "issues": ["boundary_request_limit"]}

    result = plan_topics(source, ChunkConfig(), exhausted)
    assert calls == [["sub-6", "body-6", "sub-7", "body-7"]]
    assert [t["unit_ids"] for t in result["topics"]] == [
        ["main-6"],
        ["sub-6", "body-6"],
        ["main-7"],
        ["sub-7", "body-7"],
    ]
    for topic in result["topics"]:
        if any(i.startswith("body-") for i in topic["unit_ids"]):
            assert topic["boundary_state"] == "provisional"
            assert "continuation_not_explicit" in topic["issues"]
        else:
            assert topic["boundary_state"] == "confirmed"
    assert summary(result)["candidate_windows"] == 1
    assert summary(result)["deferred_windows"] == 1
    assert source == before


def test_repeated_header_only_course_title_is_not_a_continuation_candidate():
    source = [
        unit("h6", page=6, title="Object Oriented Software Development"),
        unit("h7", page=7, title="Object Oriented Software Development"),
    ]
    for item in source:
        item["kind"] = "title"
        item["text"] = item["title_path"][0]

    def forbidden(_):
        pytest.fail("repeated heading without body must not trigger model work")

    result = plan_topics(source, ChunkConfig(), forbidden)
    assert covered(result) == ["h6", "h7"]
    assert all(t["boundary_state"] == "confirmed" for t in result["topics"])
    assert summary(result)["candidate_windows"] == 0


@pytest.mark.parametrize("status", ["deferred", "failed", "invalid"])
def test_output_windows_do_not_fragment_original_rule_topic_when_all_plans_fail(status):
    source = [unit(f"{n}-" + "a" * 80, title="Examples") for n in range(8)]
    before = deepcopy(source)
    calls = []

    def planner(units):
        calls.append([u["id"] for u in units])
        if status == "invalid":
            return {"status": "planned", "groups": [group(["unknown"])]}
        return {"status": status, "issues": ["boundary_request_limit"]}

    result = plan_topics(source, ChunkConfig(model_max_output=500), planner)
    assert len(calls) > 1
    assert len(result["topics"]) == 1
    topic = result["topics"][0]
    assert topic["unit_ids"] == [u["id"] for u in source]
    assert topic["boundary_state"] == "provisional"
    assert "ambiguous_topic_boundary" in topic["issues"]
    reason = "boundary_plan_rejected" if status == "invalid" else "boundary_plan_unresolved"
    assert reason in topic["issues"]
    assert source == before


def test_valid_model_window_is_not_overwritten_when_other_windows_defer():
    source = [unit(f"{n}-" + "a" * 80, title="Examples") for n in range(8)]
    calls = []

    def planner(units):
        calls.append([u["id"] for u in units])
        if len(calls) == 1:
            return {"status": "planned", "groups": [group(calls[0])]}
        return {"status": "deferred", "issues": ["boundary_request_limit"]}

    result = plan_topics(source, ChunkConfig(model_max_output=500), planner)
    assert len(calls) > 1
    assert result["topics"][0]["unit_ids"] == calls[0]
    assert result["topics"][0]["boundary_state"] == "confirmed"
    assert len(result["topics"]) > 1
    assert sorted(covered(result)) == sorted(u["id"] for u in source)


def test_unrelated_valid_plan_does_not_prevent_restoring_a_failed_topic():
    first = unit("valid-" + "a" * 80, page=1, title="Review")
    rest = [unit(f"{n}-" + "b" * 80, page=6, title="Examples") for n in range(8)]

    def planner(units):
        if units[0]["id"] == first["id"]:
            return {"status": "planned", "groups": [group([u["id"] for u in units])]}
        return {"status": "deferred", "issues": ["boundary_request_limit"]}

    result = plan_topics([first, *rest], ChunkConfig(model_max_output=500), planner)
    assert len(result["topics"]) == 2
    assert result["topics"][0]["unit_ids"] == [first["id"]]
    assert result["topics"][0]["boundary_state"] == "confirmed"
    assert result["topics"][1]["unit_ids"] == [u["id"] for u in rest]
    assert result["topics"][1]["boundary_state"] == "provisional"


def test_same_page_example_keeps_the_explanation_and_solution_in_one_topic():
    source = slide(4, "Long Method", None, [("text", "Smell: A method does too many things.")])
    example = unit("example-title", page=4, title="Example:", text="Example:")
    example["kind"] = "title"
    code = unit(
        "example-code",
        page=4,
        title="Example:",
        text="void invoice() { validate(); total(); print(); }",
    )
    code["kind"] = "code"
    solution = unit(
        "solution",
        page=4,
        title="Example:",
        text="Solution: Break into smaller methods.",
    )
    source += [example, code, solution]
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    (topic,) = result["topics"]
    assert topic["title_path"] == ["Long Method"]
    assert topic["boundary_state"] == "confirmed"
    assert set(topic["unit_ids"]) == {u["id"] for u in source}
    assert source == before


def test_notes_are_attached_to_the_local_example_and_never_cross_merged():
    source = []
    for page, title in [(29, "1.Exceptions try-catch"), (30, "1.Exceptions Example 4")]:
        source += slide(
            page,
            title,
            None,
            [("code", f"try {{ run{page}(); }} catch (Exception e) {{}}")],
        )
        heading = unit(f"note-{page}", page=page, title="\uf07d Note:", text="\uf07d Note:")
        heading["kind"] = "title"
        source += [
            heading,
            unit(
                f"note-body-{page}",
                page=page,
                title="\uf07d Note:",
                text="This explains the catch block on this slide.",
            ),
        ]
    result = plan_topics(source, ChunkConfig())
    assert len(result["topics"]) == 2
    assert all(t["boundary_state"] == "confirmed" for t in result["topics"])
    assert all(
        len({next(u["page"] for u in source if u["id"] == i) for i in t["unit_ids"]}) == 1
        for t in result["topics"]
    )


def test_complete_numbered_exercises_have_independent_confirmed_boundaries():
    source = slide(
        12,
        "Exercise 3",
        None,
        [
            ("text", "Define an abstract class named MyBase."),
            ("code", "abstract int method1(int a, int b);"),
        ],
    )
    source += slide(
        13,
        "Exercise 4",
        None,
        [
            ("text", "Define an abstract class named Animal."),
            ("code", "abstract void makeSound();"),
        ],
    )
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    assert len(result["topics"]) == 2
    assert all(t["boundary_state"] == "confirmed" for t in result["topics"])
    assert all(
        any(e["method"] == "self_contained_question" for e in t["boundary_evidence"])
        for t in result["topics"]
    )
    assert source == before


def test_explicit_previous_question_chain_keeps_class_definition_and_followups_together():
    source = slide(
        14,
        "Exercise 5",
        None,
        [
            ("text", "Define an abstract class named Person."),
            ("code", "abstract void eat();"),
        ],
    )
    source += slide(
        15,
        "Exercise 6-9",
        None,
        [
            (
                "text",
                "Continuing on from the previous question, define Student and Employee subclasses.",
            ),
            ("text", "Student eats fried rice. Employee eats buffet."),
        ],
    )
    source += slide(
        16,
        "Exercise 10",
        None,
        [
            (
                "text",
                "Continuing on from the previous question, define printEatMessages(Person[] array).",
            ),
            ("code", "printEatMessages(people);"),
        ],
    )
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    (topic,) = result["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert {next(u["page"] for u in source if u["id"] == i) for i in topic["unit_ids"]} == {
        14,
        15,
        16,
    }
    assert len(topic["continuation_links"]) == 2
    assert all(
        link["method"] == "explicit_previous_question" for link in topic["continuation_links"]
    )
    assert source == before


def test_reference_to_earlier_definition_is_not_silently_declared_self_contained():
    source = slide(
        59,
        "Exercise 4",
        None,
        [
            ("text", "Consider the Person and HouseWorker classes defined previously."),
            ("text", "How can you invoke cleanKitchen()?"),
        ],
    )
    result = plan_topics(source, ChunkConfig())
    assert result["topics"][0]["boundary_state"] == "provisional"
    assert "unresolved_previous_question_reference" in result["topics"][0]["issues"]


def test_single_specific_page_heading_can_prove_structural_continuation():
    source = slide(1, "Design vs. Code", None, [("text", "Coding implements design decisions.")])
    source += slide(
        2,
        "Design vs. Code",
        None,
        [("text", "Design objectives guide decisions and reduce dependencies.")],
    )
    result = plan_topics(source, ChunkConfig())
    (topic,) = result["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert topic["continuation_links"][0]["method"] == "repeated_heading_structure"


def test_compound_review_quizzes_heading_is_not_a_cross_page_topic():
    source = slide(
        2,
        "Review Quizzes",
        None,
        [
            ("text", "What is the correct insertion statement?"),
            ("code", 'vehicles.add("boat");'),
        ],
    )
    source += slide(
        3,
        "Review Quizzes",
        None,
        [
            ("text", "Which assignment changes the third element?"),
            ("code", "values.set(2, 10);"),
        ],
    )
    result = plan_topics(source, ChunkConfig())
    assert len(result["topics"]) == 2
    assert all(t["boundary_state"] == "confirmed" for t in result["topics"])


def recovered_heading(identifier, page, text, start=0):
    item = unit(identifier, page=page, title=text, text=text)
    item["kind"] = "title"
    item["source_refs"] = [
        {
            "page": page,
            "provenance": "native_heading_recovery",
            "field": "native_text",
            "native_text_sha256": "a" * 64,
            "char_start": start,
            "char_end": start + len(text),
        }
    ]
    return item


def test_validated_native_page_prefix_can_prove_same_topic_without_a_fake_bbox():
    source = [
        recovered_heading("h13", 13, "Java GUI Library Hierarchies"),
        unit(
            "b13",
            page=13,
            title="Java GUI Library Hierarchies",
            text="Swing containers extend AWT containers.",
        ),
        recovered_heading("h14", 14, "Java GUI Library Hierarchies"),
        unit(
            "b14",
            page=14,
            title="Java GUI Library Hierarchies",
            text="The component hierarchy continues with buttons and labels.",
        ),
    ]
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    (topic,) = result["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert topic["continuation_links"][0]["evidence"]["heading_unit_ids"] == [
        "h13",
        "h14",
    ]
    assert source == before


def test_native_text_away_from_the_page_prefix_is_not_position_evidence():
    source = [
        recovered_heading("h1", 1, "Concrete topic", start=1000),
        unit("b1", page=1),
        recovered_heading("h2", 2, "Concrete topic", start=1000),
        unit("b2", page=2),
    ]
    result = plan_topics(source, ChunkConfig())
    assert len(result["topics"]) == 2
    assert all(t["boundary_state"] == "provisional" for t in result["topics"])


def test_numbered_question_with_statement_mislabelled_as_heading_keeps_code_in_scope():
    source = [recovered_heading("exercise", 55, "Exercise 5")]
    statement = unit(
        "statement",
        page=55,
        title="Define two static methods:",
        text="Define two static methods:",
    )
    statement["kind"] = "title"
    code = unit(
        "code",
        page=55,
        title="Define two static methods:",
        text="static int maximum(int a, int b) { return a > b ? a : b; }",
    )
    code["kind"] = "code"
    source += [statement, code]
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["title_path"] == ["Exercise 5"]
    assert topic["boundary_state"] == "confirmed"
    assert set(topic["unit_ids"]) == {"exercise", "statement", "code"}


def test_previous_reference_mislabelled_as_heading_is_still_blocking():
    source = [recovered_heading("exercise", 60, "Exercise 5")]
    statement = unit(
        "statement",
        page=60,
        title="Consider the classes defined previously:",
        text="Consider the classes defined previously:",
    )
    statement["kind"] = "title"
    source += [
        statement,
        unit(
            "code",
            page=60,
            title="Consider the classes defined previously:",
            text="instance.cleanKitchen();",
        ),
    ]
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["boundary_state"] == "provisional"
    assert "unresolved_previous_question_reference" in topic["issues"]


@pytest.mark.parametrize(
    "label,role",
    [
        ("Agenda", "course_outline"),
        ("References", "reference_list"),
        ("Summary", "topic_summary"),
    ],
)
def test_explicit_document_structure_page_has_known_scope_without_teaching_topic_guess(label, role):
    source = [
        recovered_heading("header", 2, label),
        unit("list1", page=2, title=label, text="Course topic or reference list item."),
        unit("list2", page=2, title=label, text="A second list item on this page."),
    ]
    before = deepcopy(source)
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert topic["topic_role"] == role
    assert topic["boundary_evidence"][0]["method"] == "explicit_document_structure_page"
    assert source == before


def test_review_heading_alone_cannot_be_reclassified_as_a_summary():
    source = slide(
        2,
        "Review",
        None,
        [
            ("text", "Person Student Employee"),
            ("text", "Wider reference type and actual object"),
        ],
    )
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["boundary_state"] == "provisional"
    assert "topic_role" not in topic


def test_repeated_output_question_label_does_not_merge_distinct_programs():
    label = "What is printed by the following code?"
    source = slide(
        4,
        label,
        None,
        [
            ("code", "class Super { void action() { print(0); } }"),
            ("code", "new Super().action();"),
        ],
    )
    source += slide(
        5,
        label,
        None,
        [
            ("code", "class Super { void action() { hook(); } }"),
            ("code", "new Sub().action();"),
        ],
    )
    result = plan_topics(source, ChunkConfig())
    assert len(result["topics"]) == 2
    assert all(t["boundary_state"] == "confirmed" for t in result["topics"])
    assert all("continuation_not_explicit" not in t["issues"] for t in result["topics"])


def test_explicit_named_previous_classes_repeated_locally_resolve_the_reference():
    source = slide(
        11,
        "Exercise 1-2",
        None,
        [
            (
                "text",
                "Consider the Shape, Rectangle and Circle classes defined previously:",
            ),
            (
                "code",
                "abstract class Shape {} class Rectangle extends Shape {} class Circle extends Shape {}",
            ),
        ],
    )
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert not topic["shared_unit_ids"]
    assert any(e["method"] == "explicit_named_class_reference" for e in topic["boundary_evidence"])


def test_unique_previous_class_definition_is_explicit_shared_context():
    source = slide(
        8,
        "Worker definition",
        None,
        [("code", "class Worker { void cleanKitchen() {} }")],
    )
    source += slide(
        59,
        "Exercise 4",
        None,
        [
            ("text", "Consider the Worker class defined previously:"),
            ("code", "Worker w = new Worker(); w.cleanKitchen();"),
        ],
    )
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    topic = next(t for t in result["topics"] if "p59-b0" in t["unit_ids"])
    assert topic["boundary_state"] == "confirmed"
    assert topic["shared_unit_ids"] == ["p8-b0"]
    assert "p8-b0" not in topic["unit_ids"]
    assert source == before
    assert sorted(covered(result)) == sorted(u["id"] for u in source)


def test_conflicting_previous_class_definitions_are_not_resolved_by_nearest_guess():
    source = slide(8, "First Worker", None, [("code", "class Worker { void first() {} }")])
    source += slide(20, "Other Worker", None, [("code", "class Worker { void second() {} }")])
    source += slide(
        59,
        "Exercise 4",
        None,
        [
            ("text", "Consider the Worker class defined previously:"),
            ("code", "Worker w = new Worker();"),
        ],
    )
    result = plan_topics(source, ChunkConfig())
    topic = next(t for t in result["topics"] if "p59-b0" in t["unit_ids"])
    assert topic["boundary_state"] == "provisional"
    assert not topic["shared_unit_ids"]


def test_pattern_context_problem_forces_and_citation_stay_with_pattern_topic():
    source = slide(3, "Observer Pattern", None, [])
    for label, text in [
        ("Context:", "Classes are associated."),
        ("Problem:", "How can the objects be decoupled?"),
        ("Forces:", "Preserve flexibility."),
        ("References:", "Design Patterns, Gamma et al."),
    ]:
        head = unit(label, page=3, title=label, text=label)
        head["kind"] = "title"
        source += [head, unit(label + "body", page=3, title=label, text=text)]
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["title_path"] == ["Observer Pattern"]
    assert topic["boundary_state"] == "confirmed"
    assert set(topic["unit_ids"]) == {u["id"] for u in source}


def test_diagram_reading_order_does_not_hide_positioned_page_heading():
    source = slide(
        38,
        "Access Modifiers",
        None,
        [("text", "Private, public and protected define accessibility.")],
    )
    right = slide(39, "Access Modifiers", None, [("text", "Superclass access rules continue.")])
    label = unit("diagram-label", page=39, title="Access Modifiers", text="Superclass A")
    label["source_refs"][0]["bbox"] = [0.6, 0.5, 0.8, 0.55]
    source += [label, *right]
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert "diagram-label" in topic["unit_ids"]


def adjudicated_source():
    source = slide(
        1,
        "Review",
        None,
        [
            ("text", "An explicit reusable lesson statement."),
            ("code", "class Example {}"),
        ],
    )
    source += slide(
        2,
        "Review",
        None,
        [("text", "The explicit lesson continues here."), ("code", "new Example();")],
    )
    for item in source:
        for ref in item["source_refs"]:
            ref["source_sha256"] = "source-sha"
    entry = {
        "id": "checked-source-lesson",
        "source": "one.pdf",
        "source_sha256": "source-sha",
        "scope": "pages",
        "pages": [1, 2],
        "title": {"page": 1, "text": "Review"},
        "evidence": [
            {"page": 1, "quote": "An explicit reusable lesson statement."},
            {"page": 2, "quote": "The explicit lesson continues here."},
        ],
        "reason": "Inspected continuation of the same source lesson.",
    }
    return source, entry


def test_source_bound_adjudication_includes_newly_recovered_units_without_losing_ids():
    source, entry = adjudicated_source()
    added = unit(
        "newly-recovered",
        page=2,
        title="Review",
        text="Existing picture transcription recovered after the plan was saved.",
    )
    added["source_refs"][0]["source_sha256"] = "source-sha"
    source.append(added)
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig(), adjudications=[entry])
    (topic,) = result["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert sorted(topic["unit_ids"]) == sorted(u["id"] for u in source)
    assert topic["continuation_links"][0]["method"] == "source_bound_content_adjudication"
    assert source == before


@pytest.mark.parametrize("change", ["source_sha", "anchor", "title", "page"])
def test_stale_adjudication_keeps_conservative_grouping(change):
    source, entry = adjudicated_source()
    if change == "source_sha":
        entry["source_sha256"] = "changed-source"
    elif change == "anchor":
        entry["evidence"][0]["quote"] = "A statement absent from this document."
    elif change == "title":
        entry["title"]["text"] = "An invented replacement title"
    else:
        entry["pages"] = [1, 2, 3]
    result = plan_topics(source, ChunkConfig(), adjudications=[entry])
    assert len(result["topics"]) == 2
    assert all(t["boundary_state"] == "provisional" for t in result["topics"])
    assert any(i["kind"] == "stale_topic_adjudication" for i in result["issues"])
    assert sorted(covered(result)) == sorted(u["id"] for u in source)


def test_named_subtopic_adjudication_does_not_absorb_the_neighbouring_topic():
    source = []
    for page in (1, 2):
        for label in ("Restaurant:", "MenuItem:"):
            item = unit(f"{page}-{label}", page=page, title=label, text=label)
            item["kind"] = "title"
            body = unit(
                f"{page}-{label}-body",
                page=page,
                title=label,
                text=f"{label} details on page {page}.",
            )
            for u in (item, body):
                u["source_refs"][0]["source_sha256"] = "source-sha"
            source += [item, body]
    entry = {
        "id": "class-audit",
        "source": "one.pdf",
        "source_sha256": "source-sha",
        "scope": "topics",
        "pages": [1, 2],
        "match_titles": ["Restaurant:"],
        "title": {"page": 1, "text": "Restaurant:"},
        "evidence": [
            {"page": 1, "quote": "Restaurant: details on page 1."},
            {"page": 2, "quote": "Restaurant: details on page 2."},
        ],
        "reason": "Attributes and methods of the same named class.",
    }
    result = plan_topics(source, ChunkConfig(), adjudications=[entry])
    restaurant = next(t for t in result["topics"] if "1-Restaurant:" in t["unit_ids"])
    assert restaurant["boundary_state"] == "confirmed"
    assert set(restaurant["unit_ids"]) == {
        "1-Restaurant:",
        "1-Restaurant:-body",
        "2-Restaurant:",
        "2-Restaurant:-body",
    }
    assert sorted(covered(result)) == sorted(u["id"] for u in source)


def test_native_line_wrap_in_previous_class_reference_remains_a_blocking_dependency():
    # The actual course uses this wording on Lab08 p60; native layout recovery
    # can retain the PDF line break between "defined" and "previously".
    source = slide(
        60,
        "Exercise 5",
        None,
        [
            ("text", "Consider the ClassA & ClassB defined\r\npreviously:"),
            ("code", "class ClassA { public int method1(double a) { return 0; } }"),
        ],
    )
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["boundary_state"] == "provisional"
    assert "unresolved_previous_question_reference" in topic["issues"]
    assert not topic["shared_unit_ids"]  # ClassB is still missing, not guessed.


def test_native_line_wrap_does_not_break_an_explicit_adjacent_question_continuation():
    source = slide(
        14,
        "Exercise 5",
        None,
        [
            ("text", "Define an abstract class named Person."),
            ("code", "abstract void eat();"),
        ],
    )
    source += slide(
        15,
        "Exercise 6-9",
        None,
        [
            (
                "text",
                "Continuing on from the previous\r\nquestion, define the following subclasses:",
            ),
            ("text", "Student: eating fried rice!"),
        ],
    )
    (topic,) = plan_topics(source, ChunkConfig())["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert topic["continuation_links"][0]["method"] == "explicit_previous_question"


@pytest.mark.parametrize(
    "source_name,pages",
    [
        ("Lab08Slides_PolymorphismBinding.pdf", {56, 57}),
        ("TemplateMethodDesignPattern.pdf", {6, 7}),
    ],
)
def test_final_real_content_adjudications_keep_the_complete_two_page_theme(source_name, pages):
    path = (
        Path(__file__).resolve().parents[3]
        / "data/course_imports/chunks-readiness-pass3-20261124/units.jsonl"
    )
    if not path.exists():
        pytest.skip("Offline WSL course acceptance fixture is not installed")
    source = [
        u
        for u in map(json.loads, path.read_text().splitlines())
        if u["source"] == source_name and u["page"] in pages
    ]
    before = deepcopy(source)
    result = plan_topics(source, ChunkConfig())
    (topic,) = result["topics"]
    assert topic["boundary_state"] == "confirmed"
    assert {u["page"] for u in source if u["id"] in topic["unit_ids"]} == pages
    assert set(topic["unit_ids"]) == {u["id"] for u in source}
    assert any(
        e["method"] == "source_bound_content_adjudication" for e in topic["boundary_evidence"]
    )
    assert not any(i["kind"] == "stale_topic_adjudication" for i in result["issues"])
    assert source == before
