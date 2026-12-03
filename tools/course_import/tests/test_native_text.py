import copy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from course_import.native_text import (
    compare_native_text,
    extract_native_pages,
    repeated_footer_labels,
)


def test_missing_title_is_a_candidate_with_raw_text_and_line_provenance():
    native = "  Important Title  \r\n\r\nThe retained body.\r\n"
    result = compare_native_text(native, [{"id": "body", "text": "The retained body."}])

    assert result["status"] == "available"
    assert result["native_text"] == native
    assert result["nonempty_line_count"] == 2
    assert result["covered_line_count"] == 1
    assert result["unmatched_line_count"] == 1
    (candidate,) = result["missing_lines"]
    assert candidate["text"] == "  Important Title  "
    assert candidate["line_number"] == 1
    assert candidate["provenance"] == "pdfium_get_text_range"
    assert candidate["reason"] == "unmatched_native_text_candidate"
    assert result["lines"][1]["line_number"] == 3
    assert result["scope"] == "text_presence_only_not_semantic_completeness"
    assert "complete" not in result


@pytest.mark.parametrize(
    "native,elements",
    [
        ("A long line\nwraps naturally.", [{"text": "A long line wraps naturally."}]),
        ("A long line wraps naturally.", [{"text": "A long line\r\nwraps naturally."}]),
        ("A long line wraps naturally.", [{"text": "A long line"}, {"text": "wraps naturally."}]),
        ("A\tlong\u00a0line", [{"text": "A long line"}]),
    ],
)
def test_whitespace_and_line_wrapping_are_comparison_only(native, elements):
    original = copy.deepcopy(elements)
    result = compare_native_text(native, elements)

    assert result["missing_lines"] == []
    assert result["unmatched_line_count"] == 0
    assert result["native_text"] == native
    assert elements == original
    assert [s["text"] for s in result["comparison_sources"]] == [e["text"] for e in elements]


def test_table_cells_match_even_when_markdown_text_is_empty_or_has_separators():
    elements = [
        {
            "id": "table-1",
            "kind": "table",
            "text": "| Name | Value |\n|---|---|\n| alpha | 42 |",
            "cells": [
                {"text": "Name"},
                {"text": "Value"},
                {"text": "alpha"},
                {"text": "42"},
            ],
        },
        {"id": "table-2", "kind": "table", "text": "", "cells": [{"text": "Other cell"}]},
    ]
    original = copy.deepcopy(elements)
    result = compare_native_text("Name Value\nalpha 42\nOther cell", elements)

    assert result["covered_line_count"] == 3
    assert result["missing_lines"] == []
    first_match = result["lines"][0]["match"]
    assert [result["comparison_sources"][i]["field"] for i in first_match["source_indices"]] == [
        "cells[0].text",
        "cells[1].text",
    ]
    assert elements == original


@pytest.mark.parametrize(
    "native,parsed",
    [
        ("Foo(value);", "foo(value);"),
        ("if (x == y)", "if (x = y)"),
        ("return result;", "return results;"),
        ("Map", "HashMap"),
        ("co-operate", "cooperate"),
    ],
)
def test_comparison_does_not_correct_code_case_punctuation_or_word_fragments(native, parsed):
    result = compare_native_text(native, [{"kind": "code", "text": parsed}])

    assert result["covered_line_count"] == 0
    assert result["missing_lines"][0]["text"] == native
    assert result["comparison_sources"][0]["text"] == parsed


def test_exact_code_matches_without_rewriting_indentation_or_strings():
    code = 'def Foo(value):\n    return "MiXeD" + value\n'
    result = compare_native_text(code, [{"id": "code", "kind": "code", "text": code}])

    assert result["covered_line_count"] == 2
    assert result["missing_lines"] == []
    assert result["native_text"] == code
    assert result["comparison_sources"][0]["text"] == code


def test_nfkc_ligatures_and_full_width_glyphs_preserve_raw_sources():
    native = "The \ufb01nal o\ufb03ce\n\uff26\uff4f\uff4f"
    parsed = "The final office\nFoo"
    result = compare_native_text(native, [{"text": parsed}])

    assert result["covered_line_count"] == 2
    assert result["missing_lines"] == []
    assert result["native_text"] == native
    assert result["lines"][0]["text"] == "The \ufb01nal o\ufb03ce"
    assert result["comparison_sources"][0]["text"] == parsed


def test_page_numbers_bullets_and_unknown_glyphs_stay_available_without_candidate_noise():
    fragments = [str(number) for number in range(1, 301)] + [
        "•",
        "\uf0b7",
        "�",
        "▪",
        "Page 12",
    ]
    native = "\n".join([*fragments, "A missing title", "x"])
    result = compare_native_text(native, [])

    assert [line["text"] for line in result["missing_lines"]] == ["A missing title", "x"]
    assert [line["text"] for line in result["low_signal_lines"]] == fragments
    assert result["nonempty_line_count"] == len(fragments) + 2
    assert result["unmatched_line_count"] == len(fragments) + 2
    assert result["covered_line_count"] == 0
    assert result["native_text"] == native


@pytest.mark.parametrize("label", ["Lab07", "Lecture06", "00"])
def test_repeated_final_course_labels_are_low_signal_without_claiming_coverage(label):
    pages = [
        {"number": 2, "text": f"Body\r\n  2 {label}  \r\n\t\r\n"},
        {"number": 3, "text": f"Body\n3 {label}\n"},
    ]
    original = copy.deepcopy(pages)
    labels = repeated_footer_labels(pages)
    assert labels == {label}

    result = compare_native_text(
        pages[0]["text"], [{"text": "Body"}], page_number=2, footer_labels=labels
    )

    assert result["missing_lines"] == []
    (footer,) = result["low_signal_lines"]
    assert footer["text"] == f"  2 {label}  "
    assert footer["line_number"] == 2
    assert footer["reason"] == "possible_running_footer"
    assert footer["covered"] is False and footer["match"] is None
    assert result["covered_line_count"] == 1
    assert result["unmatched_line_count"] == 1
    assert result["native_text"] == pages[0]["text"]
    assert pages == original
    # Without document context, existing comparison behavior stays conservative.
    default = compare_native_text(pages[0]["text"], [{"text": "Body"}])
    assert [line["text"] for line in default["missing_lines"]] == [f"  2 {label}  "]


def test_standalone_footer_labels_need_distinct_pages_and_preserve_body_labels():
    pages = [
        {"number": 1, "text": "Lab07\nBody\nLab07"},
        {"number": 2, "text": "Body\nLab07"},
    ]
    labels = repeated_footer_labels(pages)
    assert labels == {"Lab07"}
    assert repeated_footer_labels([pages[0], pages[0]]) == set()

    result = compare_native_text(
        pages[0]["text"], [{"text": "Body"}], page_number=1, footer_labels=labels
    )

    assert [line["line_number"] for line in result["missing_lines"]] == [1]
    assert [line["line_number"] for line in result["low_signal_lines"]] == [3]


def test_mismatched_page_numbers_do_not_establish_or_match_a_running_footer():
    pages = [
        {"number": 1, "text": "Body\n9 Lab07"},
        {"number": 2, "text": "Body\n9 Lab07"},
    ]
    assert repeated_footer_labels(pages) == set()
    result = compare_native_text(
        pages[0]["text"], [{"text": "Body"}], page_number=1, footer_labels={"Lab07"}
    )
    assert [line["text"] for line in result["missing_lines"]] == ["9 Lab07"]
    assert result["low_signal_lines"] == []
    without_page = compare_native_text("1 Lab07", [], footer_labels={"Lab07"})
    assert [line["text"] for line in without_page["missing_lines"]] == ["1 Lab07"]


def test_body_labels_unique_footers_and_unrelated_numbers_remain_candidates():
    pages = [
        {"number": 1, "text": "Lab07\nBody"},
        {"number": 2, "text": "Lab07\nBody\n2 Lecture06"},
        {"number": 3, "text": "Lab07\nBody\n3 Lab08"},
        {"number": 4, "text": "Body\n4 123"},
        {"number": 5, "text": "Body\n5 123"},
    ]
    labels = repeated_footer_labels(pages)
    assert labels == set()
    for page in pages:
        result = compare_native_text(
            page["text"],
            [{"text": "Body"}],
            page_number=page["number"],
            footer_labels=labels,
        )
        assert [line["text"] for line in result["missing_lines"]] == [
            line for line in page["text"].splitlines() if line != "Body"
        ]
        assert result["low_signal_lines"] == []


@pytest.mark.parametrize("native", ["", " \t\r\n\n"])
def test_empty_native_text_is_unavailable_and_not_complete(native):
    result = compare_native_text(native, [{"text": "Parsed content can still exist."}])

    assert result["status"] == "unavailable"
    assert result["unavailable_reason"] == "no_nonempty_native_text"
    assert result["native_text"] == native
    assert result["nonempty_line_count"] == 0
    assert result["covered_line_count"] == 0
    assert result["unmatched_line_count"] == 0
    assert result["missing_lines"] == []
    assert "complete" not in result


def test_pdfium_extraction_preserves_every_page_and_closes_handles(monkeypatch):
    texts = ["  \ufb01rst\r\n\uf0b7\n", "", "\tMixed CASE\x00\n"]
    closed = []
    received = []

    class TextPage:
        def __init__(self, index):
            self.index = index

        def get_text_range(self):
            return texts[self.index]

        def close(self):
            closed.append(("text", self.index))

    class Page:
        def __init__(self, index):
            self.index = index

        def get_textpage(self):
            return TextPage(self.index)

        def close(self):
            closed.append(("page", self.index))

    class Document:
        def __init__(self, path):
            received.append(path)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed.append(("document", None))

        def __len__(self):
            return len(texts)

        def __getitem__(self, index):
            return Page(index)

    monkeypatch.setitem(sys.modules, "pypdfium2", SimpleNamespace(PdfDocument=Document))
    source = Path("exact-native.pdf")
    assert extract_native_pages(source) == [
        {"number": number, "text": text} for number, text in enumerate(texts, 1)
    ]
    assert received == [source]
    assert closed == [
        ("text", 0),
        ("page", 0),
        ("text", 1),
        ("page", 1),
        ("text", 2),
        ("page", 2),
        ("document", None),
    ]


def test_pdfium_extracts_real_blank_pages(tmp_path):
    from pypdf import PdfWriter

    path = tmp_path / "blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.add_blank_page(width=100, height=100)
    writer.write(path)

    assert extract_native_pages(path) == [{"number": 1, "text": ""}, {"number": 2, "text": ""}]
