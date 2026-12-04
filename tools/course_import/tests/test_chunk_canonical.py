import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest

from course_import.chunk_canonical import normalize_document


def _sha(value):
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _document(elements, markdown=None, *, uncertainties=None, tables=None):
    page = {
        "number": 1,
        "title": "Example",
        "elements": elements,
        "native_text": "RAW NATIVE ONLY",
    }
    if markdown is not None:
        page["supplemental_extractions"] = [
            {
                "id": "checked-page",
                "source": "example.pdf",
                "source_sha256": "source-sha",
                "page": 1,
                "route": "vision",
                "status": "uncertain" if uncertainties else "ai_checked",
                "provenance": "codex_visual_review",
                "verified_against_image": True,
                "content_markdown": markdown,
                "uncertainties": uncertainties or [],
                "tables": tables or [],
                "relations": [
                    {
                        "from": "input",
                        "to": "output",
                        "relation": "example",
                        "evidence": "visible",
                    }
                ],
            }
        ]
    return {
        "pages": [page],
        "native_recovery": {"binding": {"source_sha256": "source-sha"}},
    }


def _normalize(document, **kwargs):
    return normalize_document(
        document,
        source="example.pdf",
        source_sha256="source-sha",
        document_revision="revision",
        **kwargs,
    )


def _override(document, scopes):
    page = document["pages"][0]
    supplement = page["supplemental_extractions"][0]
    return {
        "supplements": [
            {
                "id": supplement["id"],
                "source": "example.pdf",
                "source_sha256": "source-sha",
                "page": 1,
                "content_sha256": _sha(supplement["content_markdown"]),
                "elements_sha256": _sha(page["elements"]),
                "uncertainties": supplement["uncertainties"],
                "uncertainty_scopes": scopes,
            }
        ]
    }


def test_typed_image_transcription_keeps_code_output_and_provenance():
    original = {
        "id": "picture",
        "kind": "image",
        "text": "",
        "asset": {"sha256": "image-sha", "path": "image.png"},
    }
    code = "int A = 1;\nSystem.out.println(A);\n"
    entry = {
        "id": "transcript",
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "element_id": "picture",
        "asset_sha256": "image-sha",
        "verified_against_image": True,
        "blocks": [{"kind": "code", "text": code}, {"kind": "output", "text": "1"}],
    }
    document = _document([original])
    result = _normalize(document, coverage_overrides={"element_transcriptions": [entry]})
    assert [(u["kind"], u["text"]) for u in result["units"]] == [
        ("code", code),
        ("output", "1"),
    ]
    assert len({u["dependency_group"] for u in result["units"]}) == 1
    assert all(u["quality"] == "usable" for u in result["units"])
    assert [u["source_refs"][0]["block_index"] for u in result["units"]] == [0, 1]
    assert document["pages"][0]["elements"] == [original]
    entry["asset_sha256"] = "different-image"
    stale = _normalize(document, coverage_overrides={"element_transcriptions": [entry]})
    assert stale["units"][0]["quality"] == "pending"


def test_typed_image_transcription_does_not_override_user_exclusion():
    document = _document(
        [
            {
                "id": "picture",
                "kind": "image",
                "text": "",
                "asset": {"sha256": "image-sha"},
            }
        ]
    )
    entry = {
        "id": "transcript",
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "element_id": "picture",
        "asset_sha256": "image-sha",
        "verified_against_image": True,
        "blocks": [{"kind": "code", "text": "example();"}],
    }
    result = _normalize(
        document,
        review={"1": {"picture": {"action": "exclude"}}},
        coverage_overrides={"element_transcriptions": [entry]},
    )
    assert len(result["units"]) == 1
    assert result["units"][0]["quality"] == "excluded"
    assert result["units"][0]["text"] == ""


def test_image_text_can_use_exact_native_evidence_and_rejects_stale_span():
    document = _document(
        [
            {
                "id": "picture",
                "kind": "image",
                "text": "",
                "asset": {"sha256": "image-sha"},
            }
        ]
    )
    native = "Title\r\nint[] marks = new int[-1];\r\n"
    document["pages"][0]["native_text"] = native
    entry = {
        "id": "transcript",
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "element_id": "picture",
        "asset_sha256": "image-sha",
        "verified_against_image": True,
        "blocks": [
            {
                "kind": "code",
                "text": native[7:],
                "native_span": {
                    "native_text_sha256": _sha(native),
                    "char_start": 7,
                    "char_end": len(native),
                },
            }
        ],
    }
    result = _normalize(document, coverage_overrides={"element_transcriptions": [entry]})
    unit = result["units"][0]
    assert unit["text"] == native[7:]
    assert unit["source_refs"][0]["provenance"] == "native_text_verified_against_image"
    assert unit["source_refs"][0]["char_start"] == 7
    entry["blocks"][0]["native_span"]["char_start"] = 6
    stale = _normalize(document, coverage_overrides={"element_transcriptions": [entry]})
    assert stale["units"][0]["quality"] == "pending"


@pytest.mark.parametrize("invalid", [None, "span", "anchor", "source"])
def test_missing_native_code_is_placed_in_its_bound_section(invalid):
    document = _document(
        [
            {"id": "a", "kind": "title", "text": "Case A"},
            {"id": "b", "kind": "title", "text": "Case B"},
        ]
    )
    native = "Case A\r\na();\r\nCase B\r\nb();\r\n"
    document["pages"][0]["native_text"] = native
    original = deepcopy(document)
    start = native.index("a();")
    entry = {
        "id": "missing-code",
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "kind": "code",
        "text": "a();",
        "native_text_sha256": _sha(native),
        "char_start": start,
        "char_end": start + 4,
        "after_element_id": "a",
        "verified_against_source": True,
        "reason": "Checked code missing from elements",
    }
    if invalid == "span":
        entry["char_end"] += 1
    if invalid == "anchor":
        entry["after_element_id"] = "unknown"
    if invalid == "source":
        entry["source_sha256"] = "changed"
    result = _normalize(document, coverage_overrides={"native_content_additions": [entry]})
    code = [u for u in result["units"] if u["kind"] == "code"]
    assert document == original
    if invalid:
        assert not code
        assert any(i["code"] == "stale_native_content_addition" for i in result["issues"])
    else:
        assert code[0]["text"] == "a();"
        assert code[0]["title_path"] == ["Case A"]
        assert code[0]["source_refs"][0]["addition_id"] == "missing-code"
        assert "element_id" not in code[0]["source_refs"][0]
        excluded = _normalize(
            document,
            review={"1": {"a": {"action": "exclude"}}},
            coverage_overrides={"native_content_additions": [entry]},
        )
        assert next(u for u in excluded["units"] if u["kind"] == "code")["quality"] == "excluded"


def test_verified_empty_pptx_structure_is_excluded_without_hiding_text():
    document = _document(
        [
            {"id": "title", "kind": "title", "text": "Example"},
            {"id": "frame", "kind": "drawing", "text": ""},
        ]
    )
    disposition = {
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "element_id": "frame",
        "action": "decorative",
        "verified_against_rendered_page": True,
        "reason": "Empty rendered theme frame.",
    }
    result = _normalize(document, coverage_overrides={"structure_dispositions": [disposition]})
    assert next(u for u in result["units"] if u["kind"] == "drawing")["quality"] == "excluded"
    assert next(u for u in result["units"] if u["kind"] == "title")["quality"] == "usable"
    disposition["source_sha256"] = "changed"
    stale = _normalize(document, coverage_overrides={"structure_dispositions": [disposition]})
    assert next(u for u in stale["units"] if u["kind"] == "drawing")["quality"] == "pending"
    assert any(issue["code"] == "stale_structure_disposition" for issue in stale["issues"])


def test_base_code_is_exact_native_is_evidence_and_duplicate_refs_are_aggregated():
    code = 'String Ｆoo = "MiXeD";\n    System.out.println(Ｆoo);\n'
    document = _document(
        [
            {"id": "one", "kind": "text", "text": "Same text"},
            {"id": "two", "kind": "text", "text": "Same text"},
            {"id": "code", "kind": "code", "text": code},
            {"id": "image", "kind": "image", "text": "", "bbox": [0, 0, 1, 1]},
        ]
    )
    original = deepcopy(document)

    result = _normalize(document)

    (text_unit,) = [unit for unit in result["units"] if unit["text"] == "Same text"]
    assert {ref["element_id"] for ref in text_unit["source_refs"]} == {"one", "two"}
    assert next(unit for unit in result["units"] if unit["kind"] == "code")["text"] == code
    assert "RAW NATIVE ONLY" not in "".join(unit["text"] for unit in result["units"])
    assert (
        next(row for row in result["coverage"] if row.get("field") == "native_text")["status"]
        == "evidence_only"
    )
    assert (
        next(row for row in result["coverage"] if row.get("element_id") == "image")["status"]
        == "pending"
    )
    assert document == original
    assert _normalize(document) == result


def test_corrected_jtable_code_and_output_replace_broken_code_without_duplicate_tables():
    elements = [
        {"id": "title", "kind": "title", "text": "Using the DefaultTableModel"},
        {"id": "read", "kind": "title", "text": "Retrieving the value in a cell:"},
        {
            "id": "wrong",
            "kind": "code",
            "text": "System.out.println(cellValue); Rowing",
        },
        {"id": "update", "kind": "title", "text": "Updating the value in a cell:"},
        {"id": "empty", "kind": "table", "text": ""},
    ]
    markdown = (
        "# Using the DefaultTableModel\n\n| Name | Sport |\n| --- | --- |\n| Alison | Rowing |\n\n"
        "Retrieving the value in a cell:\n- Returns the value for the specified cell.\n\n"
        "```java\nString cellValue = (String)tableModel.getValueAt(1, 2);\nSystem.out.println(cellValue);\n```\n\n"
        "代码右侧黄色框中的输出是 `Rowing`；它不是Java代码的一部分。\n\n"
        'Updating the value in a cell:\n\n```java\ntableModel.setValueAt("Ruby", 2, 0);\n```\n\n'
        "| Name | Sport |\n| --- | --- |\n| Ruby | Skiing |\n"
    )
    document = _document(
        elements,
        markdown,
        tables=[{"rows": [["Alison", "Rowing"]]}, {"rows": [["Ruby", "Skiing"]]}],
    )
    result = _normalize(document)

    codes = [unit for unit in result["units"] if unit["kind"] == "code"]
    assert len(codes) == 2 and all("Rowing" not in unit["text"] for unit in codes)
    (output,) = [unit for unit in result["units"] if unit["kind"] == "output"]
    assert output["dependency_group"] == codes[0]["dependency_group"]
    assert codes[0]["dependency_group"] != codes[1]["dependency_group"]
    tables = [unit for unit in result["units"] if unit["kind"] == "table"]
    assert len(tables) == 2
    assert tables[0]["dependency_group"] == codes[0]["dependency_group"]
    assert tables[1]["dependency_group"] == codes[1]["dependency_group"]
    old = next(row for row in result["coverage"] if row.get("element_id") == "wrong")
    assert old["status"] == "superseded" and old["raw_text"].endswith("Rowing")
    assert sum(bool(unit.get("relations")) for unit in result["units"]) == 1


def test_jtable_add_and_remove_sections_keep_their_own_result_tables():
    elements = [
        {"id": "add", "kind": "title", "text": "Adding a row to the end of the table:"},
        {"id": "remove", "kind": "title", "text": "Removing a row from the table:"},
    ]
    markdown = (
        "# Using the DefaultTableModel\n\nAdding a row to the end of the table:\n"
        "- Adds the row data to a new row.\n\n```java\ntableModel.addRow(newData);\n```\n\n"
        "| Name |\n| --- |\n| Mary |\n| Alison |\n| Kathy |\n| Lara |\n\n"
        "Removing a row from the table:\n\n```java\ntableModel.removeRow(1);\n```\n\n"
        "| Name |\n| --- |\n| Mary |\n| Kathy |\n"
    )
    result = _normalize(_document(elements, markdown, tables=[{}, {}]))
    tables = [unit for unit in result["units"] if unit["kind"] == "table"]
    assert [len(unit["table"]["rows"]) for unit in tables] == [4, 2]
    assert tables[0]["title_path"][-1] == elements[0]["text"]
    assert tables[1]["title_path"][-1] == elements[1]["text"]
    assert tables[0]["dependency_group"] != tables[1]["dependency_group"]


def test_local_uncertainty_splits_table_rows_and_keeps_other_facts_usable():
    markdown = "# Schedule\n\nKnown introduction.\n\n| Week | Topic |\n| --- | --- |\n| 7 | Unknown - |\n| 8 | Known |\n"
    document = _document(
        [], markdown, uncertainties=["The dash in week 7 is unexplained."], tables=[{}]
    )
    mapping = _override(document, [{"uncertainty_index": 0, "quotes": ["| 7 | Unknown - |"]}])
    result = _normalize(document, coverage_overrides=mapping)

    tables = [unit for unit in result["units"] if unit["kind"] == "table"]
    assert [unit["quality"] for unit in tables] == ["uncertain", "usable"]
    assert [row for unit in tables for row in unit["table"]["rows"]] == [
        ["7", "Unknown -"],
        ["8", "Known"],
    ]
    assert tables[1]["source_refs"][0]["table_row_start"] == 2
    assert any(
        unit["quality"] == "usable" and "Known introduction" in unit["text"]
        for unit in result["units"]
    )
    (note,) = [unit for unit in result["units"] if unit["kind"] == "uncertainty"]
    assert note["text"] == document["pages"][0]["supplemental_extractions"][0]["uncertainties"][0]


def test_stale_scope_mapping_falls_back_to_explicit_whole_transcription_uncertainty():
    document = _document(
        [],
        "# Title\n\nKnown and uncertain details.\n",
        uncertainties=["Uncertain detail"],
    )
    mapping = _override(document, [{"uncertainty_index": 0, "quotes": ["uncertain details"]}])
    mapping["supplements"][0]["content_sha256"] = "stale"
    result = _normalize(document, coverage_overrides=mapping)
    assert all(unit["quality"] == "uncertain" for unit in result["units"])
    assert {issue["code"] for issue in result["issues"]} >= {
        "stale_coverage_override",
        "unlocated_supplement_uncertainty",
    }


def test_exclude_cannot_be_revived_by_full_page_transcription():
    document = _document(
        [
            {"id": "secret", "kind": "text", "text": "Excluded sentence."},
            {"id": "keep", "kind": "text", "text": "Retained sentence."},
        ],
        "# Topic\n\nExcluded sentence. Retained sentence.\n",
    )
    result = _normalize(document, review={"1": {"secret": {"action": "exclude"}}})
    assert not any(
        "Excluded sentence" in unit["text"]
        for unit in result["units"]
        if unit["quality"] == "usable"
    )
    assert any(
        "Retained sentence" in unit["text"]
        for unit in result["units"]
        if unit["quality"] == "usable"
    )
    assert (
        next(row for row in result["coverage"] if row.get("element_id") == "secret")["status"]
        == "excluded"
    )

    document["pages"][0]["elements"].append({"id": "unknown-image", "kind": "image", "text": ""})
    blocked = _normalize(document, review={"1": {"unknown-image": {"action": "exclude"}}})
    assert any(
        issue["code"] == "supplement_blocked_by_unmapped_exclusion" for issue in blocked["issues"]
    )
    assert (
        next(row for row in blocked["coverage"] if row.get("supplement_id"))["status"] == "excluded"
    )


def test_page_exclude_dominates_and_satisfied_ocr_intent_does_not_remain_pending():
    document = _document(
        [{"id": "image", "kind": "image", "text": ""}],
        "# Checked\n\nVisible content.\n",
    )
    excluded = _normalize(
        document,
        review={"1": {"__page__": {"action": "exclude"}, "image": {"action": "use"}}},
    )
    assert all(unit["quality"] == "excluded" for unit in excluded["units"])
    used = _normalize(document, review={"1": {"image": {"action": "ocr"}}})
    assert all(unit["quality"] == "usable" for unit in used["units"])
    assert used["units"][0]["review_actions"]["image"]["action"] == "ocr"


@pytest.mark.parametrize("action", ["unsure", "needs_work"])
def test_manual_table_uncertainty_limits_the_verified_transcription_scope(action):
    table_text = "| Name | Value |\n| --- | --- |\n| A | 1 |"
    document = _document(
        [{"id": "left-table", "kind": "table", "text": ""}],
        f"# Topic\n\nKnown explanation.\n\n{table_text}\n",
        tables=[{}],
    )
    mapping = _override(document, [])
    mapping["supplements"][0]["element_scopes"] = {"left-table": {"quotes": [table_text]}}

    result = _normalize(
        document,
        coverage_overrides=mapping,
        review={"1": {"left-table": {"action": action}}},
    )

    (table,) = [unit for unit in result["units"] if unit["kind"] == "table"]
    assert table["quality"] == "uncertain"
    assert table["source_refs"][0]["review_actions"]["left-table"]["action"] == action
    assert any(
        "Known explanation" in unit["text"] and unit["quality"] == "usable"
        for unit in result["units"]
    )
    assert any(issue["code"] == "manual_review_uncertainty_retained" for issue in result["issues"])


def test_unmapped_manual_uncertainty_holds_the_whole_supplement_for_review():
    document = _document(
        [{"id": "image", "kind": "image", "text": ""}],
        "# AI checked\n\nTranscribed content.\n",
    )
    result = _normalize(document, review={"1": {"image": {"action": "unsure"}}})
    (supplement,) = [unit for unit in result["units"] if unit["kind"] == "supplement"]
    assert supplement["quality"] == "uncertain"
    assert not any(
        "Transcribed content" in unit["text"]
        for unit in result["units"]
        if unit["quality"] == "usable"
    )
    assert any(
        issue["code"] == "supplement_blocked_by_unmapped_review" for issue in result["issues"]
    )


def test_native_candidates_and_source_warnings_are_evidence_not_appended_body():
    document = _document(
        [
            {
                "id": "body",
                "kind": "text",
                "text": "Existing body",
                "warnings": ["white_text_visibility_uncertain"],
            }
        ]
    )
    page = document["pages"][0]
    candidates = [
        {
            "line_number": 5,
            "text": "Possibly omitted title",
            "reason": "unmatched_native_text_candidate",
        }
    ]
    page["native_text_comparison"] = {"missing_lines": candidates}
    page["warnings"] = ["native_text_not_retained_review_page"]

    result = _normalize(document)

    evidence = next(row for row in result["coverage"] if row.get("field") == "native_text")
    assert evidence["unverified_candidates"] == candidates
    assert evidence["page_warnings"] == page["warnings"]
    assert evidence["candidate_policy"] == "preserved_for_review_not_automatically_appended"
    element = next(row for row in result["coverage"] if row.get("element_id") == "body")
    assert element["warnings"] == page["elements"][0]["warnings"]
    assert "Possibly omitted title" not in "".join(unit["text"] for unit in result["units"])
    assert {issue["code"] for issue in result["issues"]} >= {
        "unverified_native_text_candidates",
        "source_page_warnings",
        "source_element_warnings",
    }


def test_wrong_supplement_binding_is_pending_and_original_text_stays_available():
    document = _document(
        [{"id": "base", "kind": "text", "text": "Original"}],
        "# Unbound\n\nOther source\n",
    )
    document["pages"][0]["supplemental_extractions"][0]["source_sha256"] = "different-source"
    result = _normalize(document)
    assert any(
        unit["text"] == "Original" and unit["quality"] == "usable" for unit in result["units"]
    )
    assert (
        next(unit for unit in result["units"] if unit["kind"] == "supplement")["quality"]
        == "pending"
    )


def test_question_stem_and_options_share_an_atomic_child_group():
    document = _document(
        [
            {"id": "title", "kind": "title", "text": "Review Quizzes"},
            {
                "id": "stem",
                "kind": "text",
                "text": "Which of the following prints all values?",
            },
            {
                "id": "option-a",
                "kind": "code",
                "text": "for (int value : values) print(value);",
            },
            {"id": "option-b", "kind": "code", "text": "print(values);"},
        ]
    )
    result = _normalize(document)
    assert len({unit["atomic_child_group"] for unit in result["units"]}) == 1
    assert all(unit["atomic_child_group"] == unit["dependency_group"] for unit in result["units"])
    partial = _normalize(document, review={"1": {"option-b": {"action": "exclude"}}})
    assert len({unit["atomic_child_group"] for unit in partial["units"]}) == 1
    assert (
        next(unit for unit in partial["units"] if unit["text"] == "print(values);")["quality"]
        == "excluded"
    )


def test_isolated_single_character_code_is_preserved_but_not_a_usable_code_candidate():
    elements = [
        {"id": "title", "kind": "title", "text": "Dependencies"},
        {"id": "glyph", "kind": "code", "docling_label": "code", "text": "v"},
    ]
    result = _normalize(_document(elements))
    glyph = next(unit for unit in result["units"] if unit["kind"] == "code")
    assert glyph["text"] == "v" and glyph["quality"] == "uncertain"
    assert "insufficient_code_context" in glyph["issues"]
    java = 'if (x != null && x.size() > 0) {\n    System.out.println("Ｖ\\t");\n}\n'
    contextual = _normalize(_document([*elements, {"id": "java", "kind": "code", "text": java}]))
    assert next(unit for unit in contextual["units"] if unit["text"] == java)["quality"] == "usable"
    assert next(unit for unit in contextual["units"] if unit["text"] == "v")["quality"] == "usable"
    options = _normalize(
        _document(
            [
                {"id": "question", "kind": "title", "text": "Question 1"},
                elements[1],
            ]
        )
    )
    assert next(unit for unit in options["units"] if unit["text"] == "v")["quality"] == "usable"


@pytest.mark.parametrize("title", ["Readings", "References"])
def test_reading_list_misclassified_as_code_keeps_exact_text_with_correction_provenance(
    title,
):
    text = "Distinguishing among different types of class associations (Canvas)"
    document = _document(
        [
            {"id": "title", "kind": "title", "text": title},
            {
                "id": "reading",
                "kind": "code",
                "docling_label": "list_item",
                "text": text,
            },
            {
                "id": "java",
                "kind": "code",
                "docling_label": "code",
                "text": "Class<?> type = value.getClass();",
            },
        ]
    )
    original = deepcopy(document)
    result = _normalize(document)
    reading = next(unit for unit in result["units"] if unit["text"] == text)
    assert reading["kind"] == "text" and reading["quality"] == "usable"
    assert "source_kind_corrected" in reading["issues"]
    assert reading["source_refs"][0]["source_kind"] == "code"
    assert (
        next(unit for unit in result["units"] if unit["text"].startswith("Class<?>"))["kind"]
        == "code"
    )
    assert document == original


def test_real_16_page_overrides_bind_exact_transcriptions_and_local_scopes():
    root = Path(__file__).resolve().parents[3]
    batch = root / "data/course_imports/gap-fill-20261124"
    if not (batch / "pages.json").is_file():
        pytest.skip(
            "Real course corpus is an offline WSL acceptance fixture, not a packaged dependency"
        )
    pages = {page["id"]: page for page in json.loads((batch / "pages.json").read_text())}
    supplements = [
        item
        for name in ("visual-p01-p08.json", "visual-p09-p16.json")
        for item in json.loads((batch / name).read_text())
    ]
    mapping_path = root / "tools/course_import/src/course_import/chunk_coverage_overrides.json"
    mappings = {item["id"]: item for item in json.loads(mapping_path.read_text())["supplements"]}
    assert set(mappings) == set(pages)
    for supplement in supplements:
        mapping = mappings[supplement["id"]]
        assert mapping["source_sha256"] == pages[supplement["id"]]["source_sha256"]
        assert mapping["content_sha256"] == _sha(supplement["content_markdown"])
        assert mapping["elements_sha256"] == _sha(pages[supplement["id"]]["elements"])
        assert mapping["uncertainties"] == supplement["uncertainties"]
        for selector in mapping["uncertainty_scopes"]:
            assert all(
                supplement["content_markdown"].count(quote) == 1
                for quote in selector.get("quotes", [])
            )
            if selector.get("anchor"):
                assert supplement["content_markdown"].count(selector["anchor"]) == 1
    uml = pages["p14"]
    visual = next(item for item in supplements if item["id"] == "p14")
    visual = {
        **visual,
        "source_sha256": uml["source_sha256"],
        "provenance": "codex_visual_review",
        "status": "ai_checked",
    }
    document = {
        "native_recovery": {"binding": {"source_sha256": uml["source_sha256"]}},
        "pages": [
            {
                "number": 9,
                "elements": uml["elements"],
                "supplemental_extractions": [visual],
            }
        ],
    }
    result = normalize_document(
        document,
        source=uml["source"],
        source_sha256=uml["source_sha256"],
        document_revision="fixture",
        review={"9": {"p9-native-image1": {"action": "exclude"}}},
    )
    assert (
        next(row for row in result["coverage"] if row.get("element_id") == "p9-native-image1")[
            "status"
        ]
        == "excluded"
    )
    assert any(
        "Use case diagrams" in unit["text"] and unit["quality"] == "usable"
        for unit in result["units"]
    )
    assert not any(
        issue["code"] == "supplement_blocked_by_unmapped_exclusion" for issue in result["issues"]
    )


def _image_transcription(element_id="screen", asset_sha256="image-sha"):
    return {
        "id": f"checked-{element_id}",
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "element_id": element_id,
        "asset_sha256": asset_sha256,
        "verified_against_image": True,
        "kind": "output",
        "text": "Total: 257\nAverage: 85.67",
    }


def _image_document():
    return _document(
        [
            {
                "id": "code",
                "kind": "code",
                "text": 'int total = 0;\nSystem.out.print("Input: ");',
            },
            {
                "id": "screen",
                "kind": "image",
                "text": "",
                "provenance": "pdf_image_stream",
                "asset": {"sha256": "image-sha", "path": "assets/screen.png"},
            },
        ]
    )


def test_bound_image_transcription_preserves_code_and_joins_its_output_dependency():
    document = _image_document()
    original = deepcopy(document)
    result = _normalize(
        document,
        coverage_overrides={"element_transcriptions": [_image_transcription()]},
    )
    code, output = result["units"]
    assert code["text"] == original["pages"][0]["elements"][0]["text"]
    assert output["kind"] == "output" and output["quality"] == "usable"
    assert output["text"] == _image_transcription()["text"]
    assert code["dependency_group"] == output["dependency_group"] != ""
    ref = output["source_refs"][0]
    assert ref["provenance"] == "assistant_visual_transcription"
    assert ref["element_id"] == "screen" and ref["asset_sha256"] == "image-sha"
    assert ref["source_sha256"] == "source-sha"
    record = next(row for row in result["coverage"] if row.get("element_id") == "screen")
    assert record["raw_text"] == "" and len(record["source_refs"]) == 2
    assert document == original
    assert not any(
        issue["code"] == "unresolved_image_or_empty_structure" for issue in result["issues"]
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_sha256", "new-file"),
        ("page", 2),
        ("element_id", "missing"),
        ("asset_sha256", "new-image"),
        ("verified_against_image", False),
    ],
)
def test_stale_image_transcription_is_reported_and_does_not_fill_pending_image(field, value):
    transcription = _image_transcription()
    transcription[field] = value
    result = _normalize(
        _image_document(),
        coverage_overrides={"element_transcriptions": [transcription]},
    )
    assert not any(unit["kind"] == "output" for unit in result["units"])
    assert any(unit["kind"] == "image" and unit["quality"] == "pending" for unit in result["units"])
    assert any(issue["code"] == "stale_element_transcription" for issue in result["issues"])


@pytest.mark.parametrize("decision_id", ["screen", "__page__"])
def test_human_exclude_cannot_be_revived_by_element_transcription(decision_id):
    result = _normalize(
        _image_document(),
        coverage_overrides={"element_transcriptions": [_image_transcription()]},
        review={"1": {decision_id: {"action": "exclude"}}},
    )
    assert not any(unit["kind"] == "output" for unit in result["units"])
    assert any(
        unit["kind"] == "image" and unit["quality"] == "excluded" for unit in result["units"]
    )


def test_manual_uncertainty_is_retained_after_source_bound_image_transcription():
    result = _normalize(
        _image_document(),
        coverage_overrides={"element_transcriptions": [_image_transcription()]},
        review={"1": {"screen": {"action": "unsure"}}},
    )
    assert (
        next(unit for unit in result["units"] if unit["kind"] == "output")["quality"] == "uncertain"
    )


def test_separately_bound_identical_transcriptions_aggregate_exact_body_and_both_sources():
    document = _image_document()
    other = deepcopy(document["pages"][0]["elements"][1])
    other.update(id="other-image", asset={"sha256": "other-sha", "path": "assets/other.png"})
    document["pages"][0]["elements"].append(other)
    result = _normalize(
        document,
        coverage_overrides={
            "element_transcriptions": [
                _image_transcription(),
                _image_transcription("other-image", "other-sha"),
            ]
        },
    )
    (output,) = [unit for unit in result["units"] if unit["kind"] == "output"]
    assert {ref["element_id"] for ref in output["source_refs"]} == {
        "screen",
        "other-image",
    }
    assert {ref["asset_sha256"] for ref in output["source_refs"]} == {
        "image-sha",
        "other-sha",
    }
    assert not any(unit["quality"] == "pending" for unit in result["units"])


def test_image_transcription_never_replaces_native_code_even_with_matching_asset():
    document = _image_document()
    document["pages"][0]["elements"][1].update(kind="code", text="KeepThisCode();")
    result = _normalize(
        document,
        coverage_overrides={"element_transcriptions": [_image_transcription()]},
    )
    assert any(
        unit["kind"] == "code" and unit["text"] == "KeepThisCode();" for unit in result["units"]
    )
    assert not any(unit["kind"] == "output" for unit in result["units"])
    assert any(issue["code"] == "stale_element_transcription" for issue in result["issues"])


def test_real_lab03_image_transcriptions_bind_actual_elements_and_leave_code_unchanged():
    root = Path(__file__).resolve().parents[3]
    audit = root / "data/course_imports/native-audit-20261123"
    if not (audit / "summary.json").is_file():
        pytest.skip("Real course corpus is an offline WSL acceptance fixture")
    source = "Lab03Slides_Loops_static_methods.pdf"
    summary = json.loads((audit / "summary.json").read_text())
    entry = next(item for item in summary["documents"] if item["source"] == source)
    document = json.loads((audit / entry["document"]).read_text())
    overrides = json.loads(
        (root / "tools/course_import/src/course_import/chunk_coverage_overrides.json").read_text()
    )
    transcriptions = [
        item for item in overrides["element_transcriptions"] if item["source"] == source
    ]
    assert len(transcriptions) == 7
    relevant_pages = {item["page"] for item in transcriptions}
    document["pages"] = [page for page in document["pages"] if page["number"] in relevant_pages]
    original = deepcopy(document)
    result = normalize_document(
        document,
        source=source,
        source_sha256=transcriptions[0]["source_sha256"],
        document_revision="real-image-fixture",
        coverage_overrides={"element_transcriptions": transcriptions},
    )
    assert document == original
    assert not any(issue["code"].endswith("element_transcription") for issue in result["issues"])
    for item in transcriptions:
        (unit,) = [
            unit
            for unit in result["units"]
            if any(ref.get("transcription_id") == item["id"] for ref in unit["source_refs"])
        ]
        assert unit["text"] == item["text"] and unit["quality"] == "usable"
    for page in original["pages"]:
        for element in page["elements"]:
            if element["kind"] == "code" and element.get("text", "").strip():
                assert any(
                    unit["kind"] == "code" and unit["text"] == element["text"]
                    for unit in result["units"]
                )
    assert (
        len(
            [
                unit
                for unit in result["units"]
                if any(
                    ref.get("provenance") == "assistant_visual_transcription"
                    for ref in unit["source_refs"]
                )
            ]
        )
        == 4
    )  # Two independently checked image renderings share each diagram body.


def _native_layout_fixture():
    original = "int n = 1; while (n < 3) { n++; }"
    span = "int n = 1;\r\nwhile (n < 3) {\r\n n++;\r\n}"
    document = _document([{"id": "code", "kind": "code", "text": original}])
    native = "Heading\r\n" + span + "\r\nFooter"
    document["pages"][0]["native_text"] = native
    binding = {
        "id": "native-lines",
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "element_id": "code",
        "element_text_sha256": _sha(original),
        "native_text_sha256": _sha(native),
        "char_start": len("Heading\r\n"),
        "char_end": len("Heading\r\n") + len(span),
    }
    return document, binding, span


@pytest.mark.parametrize("kind", ["text", "code"])
def test_exact_native_text_layout_restoration_preserves_raw_element_and_native_span(
    kind,
):
    document, binding, span = _native_layout_fixture()
    document["pages"][0]["elements"][0]["kind"] = kind
    original = deepcopy(document)
    result = _normalize(document, coverage_overrides={"native_text_restorations": [binding]})
    (unit,) = result["units"]
    assert unit["text"] == span and unit["kind"] == kind
    ref = unit["source_refs"][0]
    assert ref["field"] == "native_text"
    assert ref["char_start"] == binding["char_start"] and ref["char_end"] == binding["char_end"]
    record = next(row for row in result["coverage"] if row.get("element_id") == "code")
    assert record["raw_text"] == original["pages"][0]["elements"][0]["text"]
    assert [ref["field"] for ref in record["source_refs"]] == ["text", "native_text"]
    assert document == original


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_sha256", "changed-version"),
        ("page", 2),
        ("element_id", "changed-id"),
        ("element_text_sha256", "changed-element"),
        ("native_text_sha256", "changed-native"),
        ("char_start", 10),
        ("char_end", 99999),
    ],
)
def test_stale_native_layout_binding_preserves_original_element(field, value):
    document, binding, _ = _native_layout_fixture()
    binding[field] = value
    original = deepcopy(document)
    result = _normalize(document, coverage_overrides={"native_text_restorations": [binding]})
    assert result["units"][0]["text"] == document["pages"][0]["elements"][0]["text"]
    assert any(issue["code"] == "stale_native_text_restoration" for issue in result["issues"])
    assert document == original


def test_empty_images_remain_distinct_source_objects():
    document = _document(
        [
            {"id": "a", "kind": "image", "text": "", "asset": {"sha256": "a"}},
            {"id": "b", "kind": "image", "text": "", "asset": {"sha256": "b"}},
        ]
    )
    result = _normalize(document, coverage_overrides={})
    assert len({u["id"] for u in result["units"]}) == 2
    assert {u["source_refs"][0]["element_id"] for u in result["units"]} == {"a", "b"}


@pytest.mark.parametrize("wrong_hash", [False, True])
def test_verified_image_disposition_requires_exact_asset_and_target(wrong_hash):
    document = _document(
        [
            {"id": "code", "kind": "code", "text": "int x = 1;"},
            {"id": "image", "kind": "image", "text": "", "asset": {"sha256": "pixels"}},
        ]
    )
    disposition = {
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "element_id": "image",
        "asset_sha256": "wrong" if wrong_hash else "pixels",
        "action": "represented",
        "represented_by": ["code"],
        "reason": "Original image checked: same code and no additional labels.",
        "verified_against_image": True,
    }
    before = deepcopy(document)
    result = _normalize(document, coverage_overrides={"image_dispositions": [disposition]})
    image = next(u for u in result["units"] if u["kind"] == "image")
    assert image["quality"] == ("pending" if wrong_hash else "excluded")
    assert document == before
    assert any(i["code"] == "stale_image_disposition" for i in result["issues"]) == wrong_hash


@pytest.mark.parametrize("wrong_hash", [False, True])
def test_missing_native_title_is_added_only_from_bound_exact_span(wrong_hash):
    document = _document([{"id": "body", "kind": "text", "text": "Source body."}])
    document["pages"][0]["native_text"] = "Actual heading\nSource body."
    addition = {
        "id": "recovered-heading",
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "native_text_sha256": "wrong" if wrong_hash else _sha(document["pages"][0]["native_text"]),
        "char_start": 0,
        "char_end": 14,
        "kind": "title",
        "text": "Actual heading",
        "reason": "Source opening heading missing from element structure.",
    }
    result = _normalize(document, coverage_overrides={"native_additions": [addition]})
    assert (
        any(u["kind"] == "title" and u["text"] == "Actual heading" for u in result["units"])
        != wrong_hash
    )
    assert any(u["text"] == "Source body." for u in result["units"])


def test_literal_source_check_preserves_human_review_and_carries_source_caveat():
    document = _document(
        [
            {
                "id": "item",
                "kind": "text",
                "text": "Literal but conflicting source sentence.",
            }
        ]
    )
    review = {"1": {"item": {"action": "unsure"}}}
    entry = {
        "id": "checked",
        "source": "example.pdf",
        "source_sha256": "source-sha",
        "page": 1,
        "kind": "text",
        "text_sha256": _sha(document["pages"][0]["elements"][0]["text"]),
        "locator": {"element_id": "item", "field": "text"},
        "action": "literal_checked",
        "verified_against_source": True,
        "reason": "Literal text verified; source conflict remains.",
        "source_warning": {
            "kind": "source_conflict",
            "message": "Do not silently resolve source contradiction.",
        },
    }
    before = deepcopy((document, review))
    result = _normalize(document, review=review, coverage_overrides={"unit_verifications": [entry]})
    unit = result["units"][0]
    assert unit["quality"] == "usable" and unit["source_warnings"] == [entry["source_warning"]]
    assert unit["source_refs"][0]["review"]["action"] == "unsure"
    assert (document, review) == before
    review["1"]["item"]["action"] = "exclude"
    result = _normalize(document, review=review, coverage_overrides={"unit_verifications": [entry]})
    assert result["units"][0]["quality"] == "excluded"
