"""Offline PDF text recovery and conservative, inspectable presence comparison."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection
from pathlib import Path


def extract_native_pages(path: Path) -> list[dict]:
    """Return PDFium's exact text for every page, including pages with no text."""
    import pypdfium2 as pdfium

    pages = []
    with pdfium.PdfDocument(path) as document:
        for index in range(len(document)):
            page = document[index]
            try:
                text_page = page.get_textpage()
                try:
                    text = text_page.get_text_range()
                finally:
                    text_page.close()
            finally:
                page.close()
            pages.append({"number": index + 1, "text": text})
    return pages


def _normalize(text: str) -> str:
    # Keep case and punctuation: this is not spelling repair or code correction.
    return " ".join(unicodedata.normalize("NFKC", text).split())


def _footer_label(text: str, page_number: int | None) -> str | None:
    match = re.fullmatch(r"(?:(\d{1,4}) )?((?:Lab|Lecture)\d{2}|\d{2})", text)
    if not match:
        return None
    if match[1] is not None and (page_number is None or int(match[1]) != page_number):
        return None
    return match[2]


def repeated_footer_labels(native_pages: list[dict]) -> set[str]:
    """Find possible course labels on the final nonempty line of distinct pages."""
    occurrences: dict[str, set[int]] = {}
    for page in native_pages:
        for raw in reversed(page["text"].splitlines()):
            normalized = _normalize(raw)
            if not normalized:
                continue
            label = _footer_label(normalized, page["number"])
            if label is not None:
                occurrences.setdefault(label, set()).add(page["number"])
            break
    return {label for label, pages in occurrences.items() if len(pages) >= 2}


def _low_signal_reason(text: str) -> str | None:
    if re.fullmatch(r"(?:[Pp]age )?\d{1,4}(?:\s*(?:/|of)\s*\d{1,4})?", text):
        return "possible_page_number"
    if len(text) <= 3 and not any(character.isalnum() for character in text):
        return "isolated_symbol_fragment"
    return None


def _comparison_sources(elements: list[dict]) -> tuple[list[dict], list[list[int]]]:
    sources, groups, element_texts = [], [], []

    def add(text, element_index, element_id, field):
        if not isinstance(text, str):
            return None
        index = len(sources)
        sources.append(
            {
                "element_index": element_index,
                "element_id": element_id,
                "field": field,
                "text": text,
                "normalized_text": _normalize(text),
            }
        )
        return index

    for element_index, element in enumerate(elements):
        element_id = element.get("id")
        index = add(element.get("text"), element_index, element_id, "text")
        if index is not None:
            element_texts.append(index)
        cells = []
        for cell_index, cell in enumerate(element.get("cells") or []):
            if not isinstance(cell, dict):
                continue
            index = add(cell.get("text"), element_index, element_id, f"cells[{cell_index}].text")
            if index is not None:
                cells.append(index)
        if cells:
            groups.append(cells)
    # Joining neighboring text elements/cells allows harmless line wrapping.
    # Keep tables separate so Markdown delimiters cannot interrupt cell matches.
    return sources, [element_texts, *groups]


def _streams(sources: list[dict], groups: list[list[int]]) -> list[tuple[str, list[tuple]]]:
    streams = []
    for group in groups:
        parts, spans, offset = [], [], 0
        for index in group:
            text = sources[index]["normalized_text"]
            if not text:
                continue
            if parts:
                offset += 1
            parts.append(text)
            spans.append((offset, offset + len(text), index))
            offset += len(text)
        if parts:
            streams.append((" ".join(parts), spans))
    return streams


def _match(text: str, streams: list[tuple[str, list[tuple]]]) -> dict | None:
    # Word boundaries avoid counting "Map" as covered by "HashMap".
    pattern = re.compile(r"(?<!\w)" + re.escape(text) + r"(?!\w)")
    for stream, spans in streams:
        match = pattern.search(stream)
        if match:
            return {
                "method": "case_sensitive_nfkc_whitespace_presence",
                "source_indices": [
                    index
                    for start, end, index in spans
                    if start < match.end() and end > match.start()
                ],
            }
    return None


def compare_native_text(
    native_text: str,
    elements: list[dict],
    *,
    page_number: int | None = None,
    footer_labels: Collection[str] = (),
) -> dict:
    """Find native lines without normalized presence evidence in parsed elements.

    ``missing_lines`` are candidates for review, not confirmed omissions. Matches
    establish textual presence only, not visibility, reading order, occurrence
    counts, code equivalence, or semantic completeness. Original strings are kept
    in ``native_text``, ``lines``, and ``comparison_sources``; inputs are not edited.
    Optional document-level footer evidence only changes the signal category;
    it never establishes coverage of an unmatched line.
    """
    sources, groups = _comparison_sources(elements)
    streams = _streams(sources, groups)
    lines, missing, low_signal = [], [], []
    raw_lines = native_text.splitlines()
    final_line = max(
        (number for number, raw in enumerate(raw_lines, 1) if _normalize(raw)), default=0
    )
    for number, raw in enumerate(raw_lines, 1):
        normalized = _normalize(raw)
        if not normalized:
            continue
        evidence = _match(normalized, streams)
        signal_reason = _low_signal_reason(normalized)
        if number == final_line and _footer_label(normalized, page_number) in footer_labels:
            signal_reason = "possible_running_footer"
        line = {
            "line_number": number,
            "text": raw,
            "normalized_text": normalized,
            "provenance": "pdfium_get_text_range",
            "covered": evidence is not None,
            "match": evidence,
            "low_signal_reason": signal_reason,
        }
        lines.append(line)
        if signal_reason:
            low_signal.append({**line, "reason": signal_reason})
        elif evidence is None:
            missing.append({**line, "reason": "unmatched_native_text_candidate"})
    covered = sum(line["covered"] for line in lines)
    return {
        "status": "available" if lines else "unavailable",
        "unavailable_reason": None if lines else "no_nonempty_native_text",
        "scope": "text_presence_only_not_semantic_completeness",
        "normalization": "Unicode NFKC; collapse whitespace; preserve case and punctuation",
        "native_text": native_text,
        "comparison_sources": sources,
        "nonempty_line_count": len(lines),
        "covered_line_count": covered,
        "unmatched_line_count": len(lines) - covered,
        "missing_lines": missing,
        "low_signal_lines": low_signal,
        "lines": lines,
    }
