"""Structural chunk guarantees with a deterministic synthetic token counter."""

from copy import deepcopy

import pytest

from course_import.chunk_schema import ChunkConfig, context_prefix
from course_import.chunk_split import split_topics
from course_import.common import ImportProblem


def _unit(identifier="u1", text="A complete explanation.", **changes):
    value = {
        "id": identifier,
        "document_id": "doc-a",
        "document_revision": "revision-a",
        "source": "a.pdf",
        "page": 1,
        "kind": "prose",
        "title_path": ["Topic"],
        "text": text,
        "source_refs": [
            {
                "source": "a.pdf",
                "source_sha256": "source-sha",
                "page": 1,
                "element_id": identifier,
                "provenance": "native",
            }
        ],
        "quality": "usable",
        "issues": [],
        "dependency_group": "",
    }
    return {**value, **changes}


def _topic(units, identifier="topic-a", **changes):
    return {
        "id": identifier,
        "title_path": ["Topic"],
        "unit_ids": [unit["id"] for unit in units],
        "shared_unit_ids": [],
        "boundary_state": "confirmed",
        "issues": [],
        **changes,
    }


def _config(**changes):
    return ChunkConfig(
        **{
            "parent_target": 240,
            "parent_max": 480,
            "child_target": 80,
            "child_max": 120,
            **changes,
        }
    )


def _split(units, topics=None, config=None, fingerprint="test-character-counter-v1"):
    return split_topics(
        units,
        topics or [_topic(units)],
        config or _config(),
        len,
        tokenizer_fingerprint=fingerprint,
    )


def test_ids_are_repeatable_content_config_tokenizer_sensitive_and_path_independent():
    units = [_unit()]
    baseline = _split(units)
    assert baseline == _split(deepcopy(units))
    with_host_path = [{**units[0], "origin_path": "/different/host/a.pdf"}]
    assert _split(with_host_path) == baseline
    for changed in (
        _split([_unit(text="Different content.")]),
        _split(units, config=_config(child_target=81)),
        _split(units, fingerprint="counter-v2"),
        _split([_unit(document_revision="revision-b")]),
    ):
        assert changed["parents"][0]["id"] != baseline["parents"][0]["id"]
        assert changed["children"][0]["id"] != baseline["children"][0]["id"]


def test_document_scopes_never_collide_or_mix():
    first = _unit("a", "Same words.")
    second = _unit("b", "Same words.", document_id="doc-b", source="b.pdf")
    result = _split([first, second])
    assert len(result["parents"]) == 2
    assert len({p["id"] for p in result["parents"]}) == 2
    assert all(len(p["unit_ids"]) == 1 for p in result["parents"])
    assert any(i["code"] == "topic_crosses_documents" for i in result["issues"])


def test_prose_splits_only_at_sentence_boundaries_with_no_overlap_or_loss():
    text = "One sentence. Another sentence! 最后一句。\n\n" * 35
    result = _split([_unit(text=text)])
    children = result["children"]
    assert len(children) > 2
    assert "".join(child["body_text"] for child in children) == text
    cursor = 0
    for child in children:
        span = child["spans"][0]
        assert span["char_start"] == cursor
        cursor = span["char_end"]
        assert child["eligible"]
        assert child["token_count"] <= 120
        assert child["token_count"] == len(child["text"])
    assert cursor == len(text)
    assert all(p["token_count"] <= 480 for p in result["parents"])


def test_prefix_tokens_are_included_and_can_make_an_atom_oversize():
    title = ["T" * 100]
    unit = _unit(text="A short sentence.")
    result = _split([unit], [_topic([unit], title_path=title)])
    child = result["children"][0]
    assert child["text"] == context_prefix("a.pdf", title) + unit["text"]
    assert child["token_count"] == len(child["text"])
    assert child["oversize"] and not child["eligible"]


@pytest.mark.parametrize("kind", ["code", "question", "diagram", "relation", "output"])
def test_indivisible_teaching_units_are_preserved_without_character_cuts(kind):
    text = 'if (ready) {\n    System.out.println("unchanged");\n}\n' * 4
    result = _split([_unit(text=text, kind=kind)])
    assert len(result["children"]) == 1
    child = result["children"][0]
    assert child["body_text"] == text
    assert child["oversize"] and not child["eligible"]
    assert "oversize_child_atomic_content" in child["issues"]


def test_fenced_code_inside_prose_is_not_split_as_sentences():
    text = "Example:\n```java\n" + 'System.out.println("A. B.");\n' * 12 + "```\n"
    result = _split([_unit(text=text)])
    assert len(result["children"]) == 1
    assert result["children"][0]["body_text"] == text
    assert not result["children"][0]["eligible"]


def test_short_title_and_adjacent_explanations_form_one_useful_child():
    units = [
        _unit("title", "Title", kind="title"),
        _unit("a", "First explanation."),
        _unit("b", "- Another point.", kind="list"),
    ]
    result = _split(units)
    assert len(result["children"]) == 1
    child = result["children"][0]
    assert child["unit_ids"] == ["title", "a", "b"]
    assert len(child["spans"]) == len(child["source_refs"]) == 3
    assert child["eligible"]


def test_a_title_alone_is_not_eligible_retrieval_content():
    result = _split([_unit(kind="title", text="Only a title")])
    assert not result["children"][0]["eligible"]
    assert "title_only_child" in result["children"][0]["issues"]


def test_whole_question_and_options_are_a_single_atomic_child():
    units = [
        _unit("stem", "Which choice is correct? " * 3),
        _unit("a", "A. First answer", kind="list"),
        _unit("b", "B. Second answer", kind="list"),
    ]
    for unit in units:
        unit.update(dependency_group="question", atomic_child_group="question")
    result = _split(units)
    assert len(result["children"]) == 1
    child = result["children"][0]
    assert child["kind"] == "question"
    assert child["unit_ids"] == ["stem", "a", "b"]
    assert child["oversize"] and not child["eligible"]
    assert "A. First answer" in child["body_text"] and "B. Second answer" in child["body_text"]


def test_excluded_question_option_keeps_whole_question_ineligible():
    units = [
        _unit("stem", "Which choice?"),
        _unit("a", "A. First", kind="list"),
        _unit("b", "B. Excluded", kind="list", quality="excluded"),
    ]
    for unit in units:
        unit.update(dependency_group="question", atomic_child_group="question")
    result = _split(units)
    assert len(result["children"]) == 1
    child = result["children"][0]
    assert child["unit_ids"] == ["stem", "a", "b"]
    assert not child["eligible"]
    assert "B. Excluded" in child["body_text"]
    assert "B. Excluded" not in result["parents"][0]["text"]
    assert result["parents"][0]["partial"]


def _verified_excluded_visual(identifier="logo", *, action="decorative", targets=None):
    ref = {
        "source": "a.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "element_id": identifier,
        "asset_sha256": "image-sha",
        "provenance": "native",
    }
    ref["content_disposition"] = {
        **ref,
        "action": action,
        "verified_against_image": True,
        "represented_by": targets or [],
        "reason": "Source-bound visual evidence",
    }
    return _unit(identifier, "", kind="image", quality="excluded", source_refs=[ref])


@pytest.mark.parametrize("position", [0, 1, 3])
def test_verified_decoration_does_not_exclude_the_surrounding_atomic_question(position):
    units = [
        _unit("stem", "Which output?"),
        _unit("code", "print(value);", kind="code"),
        _unit("options", "A. 1\nB. 2", kind="list"),
    ]
    units.insert(position, _verified_excluded_visual())
    for unit in units:
        unit.update(dependency_group="question", atomic_child_group="question")
    before = deepcopy(units)
    result = _split(units)
    (question,) = [c for c in result["children"] if c["kind"] == "question"]
    (visual,) = [c for c in result["children"] if c["kind"] == "image"]
    assert question["eligible"] and question["quality"] == "usable"
    assert question["unit_ids"] == ["stem", "code", "options"]
    assert question["body_text"] == "Which output?\n\nprint(value);\n\nA. 1\nB. 2"
    assert not visual["eligible"] and visual["quality"] == "excluded"
    assert visual["source_refs"] == next(u for u in units if u["id"] == "logo")["source_refs"]
    assert {i for c in result["children"] for i in c["unit_ids"]} == {u["id"] for u in units}
    assert result["parents"][0]["unit_ids"] == [u["id"] for u in units]
    assert units == before


@pytest.mark.parametrize("represented_here", [False, True])
def test_duplicate_image_detaches_only_when_representation_is_inside_the_atomic_group(
    represented_here,
):
    target = "code" if represented_here else "other-page-code"
    units = [
        _unit("stem", "What happens?"),
        _verified_excluded_visual(action="represented", targets=[target]),
        _unit("code", "call();", kind="code"),
    ]
    for unit in units:
        unit.update(dependency_group="question", atomic_child_group="question")
    result = _split(units)
    (question,) = [c for c in result["children"] if c["kind"] == "question"]
    assert question["eligible"] is represented_here
    assert ("logo" not in question["unit_ids"]) is represented_here


def test_represented_header_image_accepts_exact_bound_native_heading_addition():
    heading = _unit(
        "heading-unit",
        "Exercise 4",
        kind="title",
        source_refs=[
            {
                "source": "a.pdf",
                "source_sha256": "source-sha",
                "page": 1,
                "addition_id": "native-heading-4",
                "field": "native_text",
            }
        ],
    )
    image = _verified_excluded_visual(action="represented", targets=["native-heading-4"])
    units = [
        heading,
        image,
        _unit("stem", "Complete the code."),
        _unit("code", "call();", kind="code"),
    ]
    for unit in units:
        unit.update(dependency_group="question", atomic_child_group="question")
    result = _split(units)
    (question,) = [child for child in result["children"] if child["kind"] == "question"]
    assert question["eligible"]
    assert image["id"] not in question["unit_ids"]


def test_native_heading_representation_must_match_source_hash_and_page():
    heading = _unit(
        "heading-unit",
        "Exercise 4",
        kind="title",
        source_refs=[
            {
                "source": "a.pdf",
                "source_sha256": "different-source-sha",
                "page": 1,
                "addition_id": "native-heading-4",
                "field": "native_text",
            }
        ],
    )
    image = _verified_excluded_visual(action="represented", targets=["native-heading-4"])
    units = [heading, image, _unit("stem", "Complete the code.")]
    for unit in units:
        unit.update(dependency_group="question", atomic_child_group="question")
    result = _split(units)
    assert len(result["children"]) == 1
    assert not result["children"][0]["eligible"]


def test_unverified_excluded_image_still_blocks_an_atomic_question():
    visual = _verified_excluded_visual()
    visual["source_refs"][0]["content_disposition"]["verified_against_image"] = False
    units = [_unit("stem", "Which diagram?"), visual]
    for unit in units:
        unit.update(dependency_group="question", atomic_child_group="question")
    result = _split(units)
    assert len(result["children"]) == 1 and not result["children"][0]["eligible"]


def test_unsplittable_long_sentence_is_retained_and_ineligible():
    unit = _unit(text="x" * 600)
    result = _split([unit])
    assert len(result["parents"]) == len(result["children"]) == 1
    assert result["parents"][0]["oversize"]
    assert result["children"][0]["body_text"] == unit["text"]
    assert not result["children"][0]["eligible"]


def test_tables_repeat_headers_keep_whole_rows_and_original_row_numbers():
    rows = [[str(i), "value " + str(i)] for i in range(16)]
    unit = _unit(
        kind="table",
        text="source table",
        table={"title": "Values", "headers": ["Id", "Value"], "rows": rows},
        source_refs=[{"page": 3, "table_row_start": 7, "table_row_end": 22}],
    )
    result = _split([unit])
    row_numbers = []
    for child in result["children"]:
        span = child["spans"][0]
        assert "| Id | Value |" in child["body_text"]
        assert "### Values" in child["body_text"]
        assert span["header_repeated"]
        row_numbers.extend(range(span["table_row_start"], span["table_row_end"] + 1))
        assert child["token_count"] <= 120
    assert row_numbers == list(range(7, 23))


def test_single_long_table_row_is_not_cut_to_fit():
    unit = _unit(kind="table", table={"headers": ["Value"], "rows": [["x" * 600]]})
    result = _split([unit])
    assert len(result["children"]) == 1
    assert "x" * 600 in result["children"][0]["body_text"]
    assert not result["children"][0]["eligible"]


def test_dependency_group_stays_in_one_oversize_parent():
    units = [
        _unit("explain", "Explanation. " * 18, dependency_group="sample"),
        _unit("code", "code" * 90, kind="code", dependency_group="sample"),
        _unit("result", "output", kind="output", dependency_group="sample"),
    ]
    result = _split(units)
    assert len(result["parents"]) == 1
    parent = result["parents"][0]
    assert parent["unit_ids"] == ["explain", "code", "result"]
    assert parent["oversize"]
    assert all(not child["eligible"] for child in result["children"])


def test_dependency_intervals_preserve_intervening_units():
    units = [
        _unit("before", "a" * 150, dependency_group="sample"),
        _unit("middle", "middle"),
        _unit("after", "b" * 150, dependency_group="sample"),
    ]
    result = _split(units)
    assert len(result["parents"]) == 1
    assert result["parents"][0]["unit_ids"] == ["before", "middle", "after"]


def test_bad_planner_cannot_split_a_dependency_across_topics():
    units = [
        _unit("a", "A", dependency_group="sample"),
        _unit("b", "B", dependency_group="sample"),
    ]
    result = _split(units, [_topic(units[:1], "t1"), _topic(units[1:], "t2")])
    assert len(result["parents"]) == 1
    assert result["parents"][0]["topic_id"] == "t1"
    assert result["parents"][0]["merged_topic_ids"] == ["t1", "t2"]
    assert any(i["code"] == "topic_dependency_merge" for i in result["issues"])


def test_explicit_shared_group_does_not_merge_topics():
    units = [
        _unit("a", "A", dependency_group="sample"),
        _unit("b", "B", dependency_group="sample"),
        _unit("c", "C"),
    ]
    topics = [
        _topic(units[:2], "t1"),
        _topic(units[2:], "t2", shared_unit_ids=["a", "b"]),
    ]
    result = _split(units, topics)
    assert {p["topic_id"] for p in result["parents"]} == {"t1", "t2"}
    assert not any(i["code"] == "topic_dependency_merge" for i in result["issues"])


@pytest.mark.parametrize("quality", ["uncertain", "pending", "excluded"])
def test_nonusable_content_is_preserved_but_omitted_from_default_parent(quality):
    units = [
        _unit("good", "Safe teaching text.", dependency_group="section"),
        _unit(
            "bad",
            "DO NOT LEAK INTO CONTEXT",
            quality=quality,
            issues=["needs_visual_review"],
            dependency_group="section",
        ),
    ]
    result = _split(units)
    parent = result["parents"][0]
    assert parent["partial"] and parent["quality"] == "usable"
    assert "DO NOT LEAK" not in parent["text"]
    assert parent["gaps"][0]["unit_id"] == "bad"
    child = next(c for c in result["children"] if c["unit_ids"] == ["bad"])
    assert "DO NOT LEAK" in child["body_text"] and not child["eligible"]


def test_all_nonusable_units_do_not_produce_eligible_children():
    result = _split([_unit(quality="pending", text="Pending OCR")])
    assert result["parents"][0]["quality"] == "pending"
    assert result["parents"][0]["partial"]
    assert all(not c["eligible"] for c in result["children"])


def test_empty_usable_unit_cannot_create_a_nominally_complete_parent():
    result = _split([_unit(text="")])
    assert result["parents"][0]["partial"]
    assert result["parents"][0]["quality"] == "pending"
    assert result["parents"][0]["gaps"][0]["issues"] == ["empty_usable_unit"]
    assert not result["children"][0]["eligible"]


def test_missing_topic_unit_has_concrete_parent_gap_and_unassigned_has_issue():
    units = [_unit("a"), _unit("unassigned")]
    topic = _topic(units[:1], unit_ids=["a", "missing"])
    result = _split(units, [topic])
    assert result["parents"][0]["partial"]
    assert any(g.get("unit_id") == "missing" for g in result["parents"][0]["gaps"])
    assert {"code": "unassigned_unit", "unit_ids": ["unassigned"]} in result["issues"]


def test_provisional_boundary_is_not_claimed_as_complete():
    unit = _unit()
    result = _split([unit], [_topic([unit], boundary_state="provisional")])
    assert result["parents"][0]["partial"]
    assert result["parents"][0]["gaps"][0]["quality"] == "provisional"


def test_previous_next_parent_links_are_local_and_reciprocal():
    unit = _unit(text="A complete sentence. " * 100)
    parents = _split([unit])["parents"]
    assert len(parents) > 2
    for index, parent in enumerate(parents):
        assert parent["previous_parent_id"] == (parents[index - 1]["id"] if index else None)
        assert parent["next_parent_id"] == (
            parents[index + 1]["id"] if index + 1 < len(parents) else None
        )


def test_invalid_counter_and_absolute_sources_fail_closed():
    unit = _unit()
    with pytest.raises(ImportProblem, match="invalid_token_count"):
        split_topics(
            [unit],
            [_topic([unit])],
            _config(),
            lambda _: -1,
            tokenizer_fingerprint="invalid",
        )
    with pytest.raises(ImportProblem, match="absolute_chunk_source"):
        _split([_unit(source="/host/path/a.pdf")])
