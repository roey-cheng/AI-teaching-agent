"""Canonical, source-bound teaching units; never execute or repair source code."""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from itertools import pairwise
from pathlib import Path

from .chunk_schema import stable_id
from .common import read_json

_QUESTION = re.compile(r"\b(?:Exercises?|Quiz(?:zes)?|Questions?)\b|[Ww]hich of the following")


def _isolated_code(elements, index, page_title):
    value = elements[index].get("text", "").strip()
    if len(value) != 1 or not (value.isalnum() or value == "_"):
        return False
    left = next((i for i in range(index, -1, -1) if elements[i]["kind"] == "title"), 0)
    right = next(
        (i for i in range(index + 1, len(elements)) if elements[i]["kind"] == "title"),
        len(elements),
    )
    section = elements[left:right]
    if _QUESTION.search(page_title) or any(
        _QUESTION.search(item.get("text", "")) for item in section
    ):
        return False
    return not any(
        item["kind"] == "code" and len(item.get("text", "").strip()) > 1 for item in section
    )


def _sha(value):
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    )
    return hashlib.sha256(text.encode()).hexdigest()


def _transcription_blocks(item):
    """Keep typed visual evidence separate; never flatten code into prose."""
    blocks = item.get("blocks", [{"kind": item.get("kind"), "text": item.get("text")}])
    if not isinstance(blocks, list) or not blocks:
        return []
    if not all(
        isinstance(block, dict)
        and block.get("kind") in {"text", "code", "table", "output", "diagram"}
        and isinstance(block.get("text"), str)
        and bool(block["text"].strip())
        for block in blocks
    ):
        return []
    return blocks


def _cells(line):
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _markdown(text, titles=()):
    """Parse only block boundaries; every text span refers to unchanged input."""
    lines = text.splitlines(keepends=True)
    offsets, offset = [], 0
    for line in lines:
        offsets.append(offset)
        offset += len(line)
    offsets.append(offset)
    blocks, path, index = [], [], 0
    while index < len(lines):
        raw, start = lines[index], offsets[index]
        if not raw.strip():
            index += 1
            continue
        heading = re.match(r"^(#{1,6})[ \t]+(.+?)[\r\n]*$", raw)
        if heading or raw.rstrip("\r\n") in titles:
            level = len(heading[1]) if heading else 2
            title = heading[2] if heading else raw.rstrip("\r\n")
            path = path[: level - 1] + [title]
            blocks.append(
                {
                    "kind": "title",
                    "text": title,
                    "start": start,
                    "end": offsets[index + 1],
                    "title_path": list(path),
                }
            )
            index += 1
            continue
        fence = re.match(r"^(`{3,}|~{3,})([^\r\n]*)", raw)
        if fence:
            opening = index
            index += 1
            code_start = offsets[index]
            while index < len(lines) and not lines[index].startswith(fence[1]):
                index += 1
            blocks.append(
                {
                    "kind": "code",
                    "text": text[code_start : offsets[index]],
                    "start": code_start,
                    "end": offsets[index],
                    "title_path": list(path),
                    "language": fence[2].strip(),
                    "unclosed_fence": index == len(lines),
                    "fence_start": offsets[opening],
                }
            )
            if index < len(lines):
                index += 1
            continue
        if (
            index + 1 < len(lines)
            and "|" in raw
            and re.fullmatch(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*", lines[index + 1])
        ):
            first = index
            index += 2
            row_start = index
            while index < len(lines) and lines[index].strip().startswith("|"):
                index += 1
            blocks.append(
                {
                    "kind": "table",
                    "text": text[start : offsets[index]],
                    "start": start,
                    "end": offsets[index],
                    "title_path": list(path),
                    "table": {
                        "headers": _cells(raw),
                        "rows": [_cells(row) for row in lines[row_start:index]],
                    },
                    "header_span": [start, offsets[first + 2]],
                    "row_spans": [
                        [offsets[row], offsets[row + 1]] for row in range(row_start, index)
                    ],
                }
            )
            continue
        is_list = bool(re.match(r"^\s*(?:[-*+]\s|\d+[.)]\s)", raw))
        index += 1
        while index < len(lines) and lines[index].strip():
            following = lines[index]
            if re.match(r"^(?:#{1,6}\s|```|~~~|\s*[-*+]\s|\s*\d+[.)]\s|\|)", following):
                break
            if following.rstrip("\r\n") in titles:
                break
            index += 1
        value = text[start : offsets[index]]
        kind = "list" if is_list else "text"
        if not is_list and ("输出是" in value or re.match(r"^(?:Output|Result):", value)):
            kind = "output"
        blocks.append(
            {
                "kind": kind,
                "text": value,
                "start": start,
                "end": offsets[index],
                "title_path": list(path),
            }
        )
    return blocks


def _quote_spans(text, quotes):
    spans = []
    for quote in quotes:
        if not quote or text.count(quote) != 1:
            return None
        start = text.index(quote)
        spans.append((start, start + len(quote)))
    return spans


def _quality(start, end, excluded, uncertain, default):
    if any(start < right and end > left for left, right in excluded):
        return "excluded"
    if any(start < right and end > left for left, right in uncertain):
        return "uncertain"
    return default


def _fragments(block, text, excluded, uncertain, default):
    """Localize quality without splitting code or duplicating table data rows."""
    if block["kind"] == "table" and block["row_spans"]:
        groups = []
        for index, (start, end) in enumerate(block["row_spans"]):
            quality = _quality(start, end, excluded, uncertain, default)
            header_start, header_end = block["header_span"]
            header_quality = _quality(header_start, header_end, excluded, uncertain, default)
            if header_quality in {"excluded", "uncertain"}:
                quality = header_quality
            if groups and groups[-1][0] == quality:
                groups[-1][2] = index + 1
            else:
                groups.append([quality, index, index + 1])
        for quality, first, stop in groups:
            start, end = block["row_spans"][first][0], block["row_spans"][stop - 1][1]
            fragment = {
                **block,
                "start": start,
                "end": end,
                "quality": quality,
                "text": text[header_start:header_end] + text[start:end],
                "table": {
                    "headers": block["table"]["headers"],
                    "rows": block["table"]["rows"][first:stop],
                },
                "table_row_start": first + 1,
                "table_row_end": stop,
            }
            yield fragment
        return
    boundaries = {block["start"], block["end"]}
    if block["kind"] not in {"code", "title", "table"}:
        for left, right in excluded + uncertain:
            if block["start"] < left < block["end"]:
                boundaries.add(left)
            if block["start"] < right < block["end"]:
                boundaries.add(right)
    ordered = sorted(boundaries)
    for start, end in pairwise(ordered):
        value = block["text"] if len(ordered) == 2 else text[start:end]
        if value.strip():
            yield {
                **block,
                "start": start,
                "end": end,
                "text": value,
                "quality": _quality(start, end, excluded, uncertain, default),
            }


def normalize_document(
    document,
    *,
    source,
    source_sha256,
    document_revision,
    review=None,
    coverage_overrides=None,
):
    """Return canonical units, explicit issues and one disposition per input item.

    Overrides bind exact uncertainty/exclusion ranges and checked image
    transcriptions and exact native-text layout recovery. Page exclusion and
    element decisions continue to take priority over supplemental content.
    """
    review = review or {}
    if coverage_overrides is None:
        coverage_overrides = read_json(Path(__file__).with_name("chunk_coverage_overrides.json"))
        for filename, key, field in (
            ("chunk_image_dispositions.json", "image_dispositions", "dispositions"),
            ("chunk_native_additions.json", "native_additions", "additions"),
            (
                "chunk_native_content_additions.json",
                "native_content_additions",
                "additions",
            ),
            ("chunk_content_verifications.json", "unit_verifications", "verifications"),
            ("chunk_ocr_image_dispositions.json", "image_dispositions", "dispositions"),
            (
                "chunk_additional_image_evidence.json",
                "image_dispositions",
                "dispositions",
            ),
            (
                "chunk_additional_image_evidence.json",
                "element_transcriptions",
                "transcriptions",
            ),
            (
                "chunk_pptx_evidence.json",
                "element_transcriptions",
                "transcriptions",
            ),
            (
                "chunk_pptx_evidence.json",
                "image_dispositions",
                "image_dispositions",
            ),
            (
                "chunk_pptx_evidence.json",
                "structure_dispositions",
                "structure_dispositions",
            ),
            (
                "chunk_visual_recovery_evidence.json",
                "element_transcriptions",
                "transcriptions",
            ),
            (
                "chunk_visual_recovery_evidence.json",
                "image_dispositions",
                "dispositions",
            ),
            (
                "chunk_local_visual_failure_evidence.json",
                "element_transcriptions",
                "transcriptions",
            ),
            (
                "chunk_local_visual_failure_evidence.json",
                "image_dispositions",
                "dispositions",
            ),
            (
                "chunk_semantic_image_transcriptions.json",
                "element_transcriptions",
                "transcriptions",
            ),
        ):
            path = Path(__file__).with_name(filename)
            if path.is_file():
                coverage_overrides.setdefault(key, []).extend(read_json(path)[field])
    mappings = coverage_overrides.get("supplements", [])
    document_id = stable_id("doc", source, source_sha256)
    units, issues, coverage, deduplicated = [], [], [], {}

    def issue(code, page, **details):
        issues.append({"code": code, "source": source, "page": page, **details})

    # Transcriptions are a separate evidence layer, not edits to extraction files.
    # Bind every entry to the file version, page, element and exact image bytes.
    transcriptions = {}
    original_elements = {
        (page["number"], element["id"]): element
        for page in document["pages"]
        for element in page.get("elements", [])
    }
    native_additions = {
        item.get("id"): item
        for item in coverage_overrides.get("native_additions", [])
        if item.get("source") == source and item.get("source_sha256") == source_sha256
    }
    pages_by_number = {page["number"]: page for page in document["pages"]}

    def valid_transcription_content(item, page_number):
        blocks = _transcription_blocks(item)
        if not blocks:
            return False
        native_text = pages_by_number.get(page_number, {}).get("native_text", "")
        for block in blocks:
            if "native_span" not in block:
                continue
            span = block["native_span"]
            if not isinstance(span, dict):
                return False
            start, end = span.get("char_start"), span.get("char_end")
            if not (
                span.get("native_text_sha256") == _sha(native_text)
                and type(start) is int
                and type(end) is int
                and 0 <= start < end <= len(native_text)
                and native_text[start:end] == block["text"]
            ):
                return False
        return True

    def represented_target(page_number, target):
        if original_elements.get((page_number, target), {}).get("text", "").strip():
            return True
        transcribed = [
            item
            for item in coverage_overrides.get("element_transcriptions", [])
            if item.get("source") == source
            and item.get("page") == page_number
            and item.get("element_id") == target
        ]
        if len(transcribed) == 1:
            item = transcribed[0]
            original = original_elements.get((page_number, target), {})
            if (
                item.get("source_sha256") == source_sha256
                and item.get("asset_sha256") == original.get("asset", {}).get("sha256")
                and item.get("verified_against_image") is True
                and valid_transcription_content(item, page_number)
            ):
                return True
        addition = native_additions.get(target, {})
        native_text = pages_by_number.get(page_number, {}).get("native_text", "")
        start, end = addition.get("char_start"), addition.get("char_end")
        return (
            addition.get("page") == page_number
            and addition.get("kind") == "title"
            and addition.get("native_text_sha256") == _sha(native_text)
            and type(start) is int
            and type(end) is int
            and 0 <= start < end <= len(native_text)
            and addition.get("text") == native_text[start:end]
        )

    image_dispositions = {}
    for item in coverage_overrides.get("image_dispositions", []):
        if item.get("source") != source:
            continue
        locator = (item.get("page"), item.get("element_id"))
        element = original_elements.get(locator)
        targets = item.get("represented_by", [])
        valid = (
            item.get("source_sha256") == source_sha256
            and element is not None
            and element.get("kind") == "image"
            and item.get("asset_sha256") == element.get("asset", {}).get("sha256")
            and bool(item.get("asset_sha256"))
            and item.get("verified_against_image") is True
            and item.get("action") in {"decorative", "represented"}
            and isinstance(item.get("reason"), str)
            and bool(item["reason"].strip())
            and (
                item["action"] == "decorative"
                or (
                    isinstance(targets, list)
                    and bool(targets)
                    and all(represented_target(locator[0], target) for target in targets)
                )
            )
        )
        if valid:
            image_dispositions[locator] = item
        else:
            issue("stale_image_disposition", locator[0], element_id=locator[1])
    structure_dispositions = {}
    for item in coverage_overrides.get("structure_dispositions", []):
        if item.get("source") != source:
            continue
        locator = (item.get("page"), item.get("element_id"))
        element = original_elements.get(locator)
        targets = item.get("represented_by", [])
        valid = (
            item.get("source_sha256") == source_sha256
            and element is not None
            and element.get("kind") in {"drawing", "group"}
            and not element.get("text", "").strip()
            and item.get("verified_against_rendered_page") is True
            and item.get("action") in {"decorative", "represented"}
            and isinstance(item.get("reason"), str)
            and bool(item["reason"].strip())
            and (
                item["action"] == "decorative"
                or (
                    isinstance(targets, list)
                    and bool(targets)
                    and all(represented_target(locator[0], target) for target in targets)
                )
            )
        )
        if valid:
            structure_dispositions[locator] = item
        else:
            issue("stale_structure_disposition", locator[0], element_id=locator[1])
    candidates = {}
    for item in coverage_overrides.get("element_transcriptions", []):
        if item.get("source") == source:
            candidates.setdefault((item.get("page"), item.get("element_id")), []).append(item)
    for locator, entries in candidates.items():
        item = entries[0]
        element = original_elements.get(locator)
        valid = (
            len(entries) == 1
            and item.get("source_sha256") == source_sha256
            and element is not None
            and element.get("kind") == "image"
            and not element.get("text", "").strip()
            and bool(item.get("asset_sha256"))
            and item["asset_sha256"] == element.get("asset", {}).get("sha256")
            and item.get("verified_against_image") is True
            and isinstance(item.get("id"), str)
            and bool(item["id"])
            and valid_transcription_content(item, locator[0])
        )
        if valid:
            transcriptions[locator] = item
        else:
            issue(
                "invalid_element_transcription"
                if len(entries) > 1
                else "stale_element_transcription",
                locator[0],
                element_id=locator[1],
                transcription_ids=[entry.get("id") for entry in entries],
                reason="Exact source/page/element/image binding and valid transcription are required.",
            )

    native_restorations = {}
    original_pages = {page["number"]: page for page in document["pages"]}
    for item in coverage_overrides.get("native_text_restorations", []):
        if item.get("source") != source:
            continue
        locator = (item.get("page"), item.get("element_id"))
        element = original_elements.get(locator)
        native = original_pages.get(locator[0], {}).get("native_text", "")
        start, end = item.get("char_start"), item.get("char_end")
        valid = (
            item.get("source_sha256") == source_sha256
            and element is not None
            and element.get("kind") in {"text", "code"}
            and item.get("element_text_sha256") == _sha(element.get("text", ""))
            and item.get("native_text_sha256") == _sha(native)
            and type(start) is int
            and type(end) is int
            and 0 <= start < end <= len(native)
            and bool(element.get("text", "").strip())
            and re.sub(r"\s+", " ", native[start:end]) == re.sub(r"\s+", " ", element["text"])
        )
        if valid:
            native_restorations[locator] = item
        else:
            issue(
                "stale_native_text_restoration",
                locator[0],
                element_id=locator[1],
                restoration_id=item.get("id"),
                reason="Exact source, element text, native text and whitespace-only span are required.",
            )

    def emit(page, kind, text, path, refs, quality="usable", **extra):
        # Empty image placeholders are different evidence objects, not duplicate prose.
        evidence = (
            tuple(ref.get("element_id", "") for ref in refs) if kind == "image" and not text else ()
        )
        key = (page, kind, text, tuple(path), quality, evidence)
        existing = deduplicated.get(key)
        if existing:
            existing["source_refs"].extend(
                ref for ref in refs if ref not in existing["source_refs"]
            )
            return existing
        unit = {
            "id": stable_id(
                "unit",
                document_id,
                document_revision,
                page,
                kind,
                text,
                path,
                quality,
                evidence,
            )
            if evidence
            else stable_id("unit", document_id, document_revision, page, kind, text, path, quality),
            "document_id": document_id,
            "document_revision": document_revision,
            "source": source,
            "page": page,
            "kind": kind,
            "title_path": list(path),
            "text": text,
            "source_refs": refs,
            "quality": quality,
            "issues": [],
            "dependency_group": "",
            **extra,
        }
        units.append(unit)
        deduplicated[key] = unit
        return unit

    for page in document["pages"]:
        number = page["number"]
        decisions = review.get(str(number), {})
        page_excluded = decisions.get("__page__", {}).get("action") == "exclude"
        elements = page.get("elements", [])
        titles = {
            element.get("text", "").strip() for element in elements if element["kind"] == "title"
        }
        title_path = [page["title"]] if page.get("title") else []
        page_start = len(units)
        base_ref = {"source": source, "source_sha256": source_sha256, "page": number}
        native = page.get("native_text", "")
        coverage.append(
            {
                **base_ref,
                "field": "native_text",
                "status": "evidence_only",
                "text_sha256": _sha(native),
                "characters": len(native),
                "unit_ids": [],
                "reason": "native_full_text_is_evidence_not_an_additional_body",
            }
        )
        comparison = page.get("native_text_comparison", {})
        candidates = comparison.get("missing_lines", [])
        coverage[-1]["unverified_candidates"] = deepcopy(candidates)
        coverage[-1]["candidate_policy"] = "preserved_for_review_not_automatically_appended"
        coverage[-1]["page_warnings"] = deepcopy(page.get("warnings", []))
        if candidates:
            issue(
                "unverified_native_text_candidates",
                number,
                candidate_count=len(candidates),
                reason="Text differences are review evidence, not confirmed omissions; no automatic append.",
            )
        if page.get("warnings"):
            issue("source_page_warnings", number, warnings=deepcopy(page["warnings"]))
        supplements = page.get("supplemental_extractions", [])
        valid = [
            s
            for s in supplements
            if s.get("verified_against_image") is True
            and s.get("source") == source
            and s.get("source_sha256") == source_sha256
            and s.get("page") == number
            and s.get("provenance") == "codex_visual_review"
            and s.get("status") in {"ai_checked", "uncertain"}
            and s.get("route") in {"vision", "native"}
            and document.get("native_recovery", {}).get("binding", {}).get("source_sha256")
            == source_sha256
        ]
        chosen = valid[0] if len(valid) == 1 else None
        if len(valid) > 1:
            issue("multiple_verified_page_transcriptions", number)
        mapped = None
        excluded_spans, uncertain_spans, scoped_notes = [], [], {}
        blocked = False
        blocked_quality = "uncertain"
        if chosen:
            text = chosen["content_markdown"]
            candidate = next(
                (m for m in mappings if m["id"] == chosen["id"] and m["source"] == source),
                None,
            )
            if (
                candidate
                and candidate["page"] == number
                and candidate["source_sha256"] == source_sha256
                and candidate["content_sha256"] == _sha(text)
                and candidate["elements_sha256"] == _sha(elements)
                and candidate["uncertainties"] == chosen.get("uncertainties", [])
            ):
                mapped = candidate
            elif candidate:
                issue("stale_coverage_override", number, supplement_id=chosen["id"])
            for element in elements:
                decision = decisions.get(element["id"], {})
                action = decision.get("action")
                if action not in {"exclude", "unsure", "needs_work"} or page_excluded:
                    continue
                selector = (mapped or {}).get("element_scopes", {}).get(element["id"], {})
                if selector.get("not_transcribed") and action == "exclude":
                    continue
                quotes = selector.get("quotes") or (
                    [element["text"]] if element.get("text", "").strip() else []
                )
                spans = _quote_spans(text, quotes) if quotes else None
                if spans is None:
                    blocked = True
                    if action == "exclude":
                        blocked_quality = "excluded"
                    code = (
                        "supplement_blocked_by_unmapped_exclusion"
                        if action == "exclude"
                        else "supplement_blocked_by_unmapped_review"
                    )
                    issue(
                        code,
                        number,
                        element_id=element["id"],
                        supplement_id=chosen["id"],
                        action=action,
                    )
                elif action == "exclude":
                    excluded_spans.extend(spans)
                else:
                    uncertain_spans.extend(spans)
                    issue(
                        "manual_review_uncertainty_retained",
                        number,
                        element_id=element["id"],
                        supplement_id=chosen["id"],
                        action=action,
                        spans=spans,
                    )
            for selector in (mapped or {}).get("uncertainty_scopes", []):
                index = selector["uncertainty_index"]
                spans = _quote_spans(text, selector.get("quotes", []))
                anchor = selector.get("anchor")
                if spans is None or (anchor and text.count(anchor) != 1):
                    continue
                if spans or selector.get("standalone"):
                    uncertain_spans.extend(spans)
                    scoped_notes[index] = (
                        spans[0][0] if spans else text.index(anchor) if anchor else 0
                    )
        replace = chosen is not None and not blocked and not page_excluded
        replacement_units = []
        for addition in coverage_overrides.get("native_additions", []):
            if addition.get("source") != source or addition.get("page") != number:
                continue
            start, end = addition.get("char_start"), addition.get("char_end")
            if not (
                addition.get("source_sha256") == source_sha256
                and addition.get("native_text_sha256") == _sha(native)
                and type(start) is int
                and type(end) is int
                and 0 <= start < end <= len(native)
                and addition.get("kind") == "title"
                and addition.get("text") == native[start:end]
                and bool(addition["text"].strip())
            ):
                issue("stale_native_addition", number, addition_id=addition.get("id"))
                continue
            if replace or page_excluded:
                continue
            text = native[start:end]
            if any(" ".join(e.get("text", "").split()) == " ".join(text.split()) for e in elements):
                continue
            title_path = [" ".join(text.split())]
            ref = {
                **base_ref,
                "field": "native_text",
                "char_start": start,
                "char_end": end,
                "provenance": "native_heading_recovery",
                "addition_id": addition["id"],
                "native_text_sha256": addition["native_text_sha256"],
            }
            unit = emit(number, "title", text, title_path, [ref])
            coverage.append(
                {
                    **base_ref,
                    "addition_id": addition["id"],
                    "status": "emitted",
                    "source_refs": [ref],
                    "unit_ids": [unit["id"]],
                    "reason": addition["reason"],
                }
            )
        if replace:
            text = chosen["content_markdown"]
            unlocated = set(range(len(chosen.get("uncertainties", [])))) - set(scoped_notes)
            unexplained = chosen.get("status") == "uncertain" and not chosen.get("uncertainties")
            default = "uncertain" if unlocated or unexplained else "usable"
            if unlocated:
                issue(
                    "unlocated_supplement_uncertainty",
                    number,
                    supplement_id=chosen["id"],
                    uncertainty_indices=sorted(unlocated),
                )
            if unexplained:
                issue(
                    "supplement_uncertain_without_details",
                    number,
                    supplement_id=chosen["id"],
                )
            blocks = _markdown(text, titles)
            for block in blocks:
                for fragment in _fragments(block, text, excluded_spans, uncertain_spans, default):
                    ref = {
                        **base_ref,
                        "supplement_id": chosen["id"],
                        "provenance": chosen["provenance"],
                        "field": "content_markdown",
                        "char_start": fragment["start"],
                        "char_end": fragment["end"],
                        "review_actions": deepcopy(decisions),
                    }
                    refs = [ref]
                    extra = {}
                    if fragment["kind"] == "table":
                        extra["table"] = fragment["table"]
                        ref.update(
                            table_row_start=fragment.get("table_row_start", 1),
                            table_row_end=fragment.get(
                                "table_row_end", len(fragment["table"]["rows"])
                            ),
                        )
                        refs.append(
                            {
                                **ref,
                                "char_start": fragment["header_span"][0],
                                "char_end": fragment["header_span"][1],
                                "role": "table_header",
                            }
                        )
                    if fragment["kind"] == "code":
                        extra["language"] = fragment.get("language", "")
                    unit = emit(
                        number,
                        fragment["kind"],
                        fragment["text"],
                        fragment["title_path"],
                        refs,
                        fragment["quality"],
                        **extra,
                    )
                    if block.get("unclosed_fence"):
                        unit["quality"] = "uncertain"
                        unit["issues"].append("unclosed_code_fence")
                    replacement_units.append(unit)
            for index, note in enumerate(chosen.get("uncertainties", [])):
                anchor = scoped_notes.get(index, 0)
                note_path = next(
                    (b["title_path"] for b in reversed(blocks) if b["start"] <= anchor),
                    title_path,
                )
                unit = emit(
                    number,
                    "uncertainty",
                    note,
                    note_path,
                    [
                        {
                            **base_ref,
                            "supplement_id": chosen["id"],
                            "provenance": chosen["provenance"],
                            "field": "uncertainties",
                            "index": index,
                        }
                    ],
                    "uncertain",
                )
                replacement_units.append(unit)
            if replacement_units:
                replacement_units[0]["relations"] = deepcopy(chosen.get("relations", []))
                replacement_units[0]["review_actions"] = deepcopy(decisions)
            # Structured tables are parallel evidence, not an extra rendering.
            markdown_tables = [b for b in blocks if b["kind"] == "table"]
            if len(markdown_tables) != len(chosen.get("tables", [])):
                issue(
                    "supplement_table_representation_mismatch",
                    number,
                    supplement_id=chosen["id"],
                )

        from .chunk_evidence import insert_native_content

        elements = insert_native_content(
            elements,
            coverage_overrides.get("native_content_additions", []),
            source,
            source_sha256,
            number,
            native,
            issue,
        )
        for element_index, element in enumerate(elements):
            text = element.get("text", "")
            kind = element["kind"]
            decision = decisions.get(element["id"], {})
            native_entry = element.get("native_content_evidence")
            anchor = (
                (native_entry.get("after_element_id") or native_entry.get("before_element_id"))
                if native_entry
                else None
            )
            anchor_review = decisions.get(anchor, {}) if anchor else {}
            disposition = image_dispositions.get(
                (number, element["id"])
            ) or structure_dispositions.get((number, element["id"]))
            excluded = (
                page_excluded
                or decision.get("action") == "exclude"
                or (native_entry is not None and anchor_review.get("action") == "exclude")
                or disposition is not None
                or (
                    element.get("route") == "excluded_by_default"
                    and decision.get("action") != "use"
                )
            )
            ref = {
                **base_ref,
                "element_id": element["id"],
                "bbox": element.get("bbox"),
                "provenance": element.get("provenance", "native"),
                "field": "text",
                "char_start": 0,
                "char_end": len(text),
                "review": deepcopy(decision),
            }
            if element.get("asset"):
                ref["asset_sha256"] = element["asset"].get("sha256")
            if native_entry:
                ref.pop("element_id")
                ref.update(
                    addition_id=native_entry["id"],
                    provenance="native_content_recovery",
                    field="native_text",
                    char_start=native_entry["char_start"],
                    char_end=native_entry["char_end"],
                    native_text_sha256=native_entry["native_text_sha256"],
                    anchor_element_id=anchor,
                    anchor_review=deepcopy(anchor_review),
                )
            if disposition:
                ref["content_disposition"] = deepcopy(disposition)
            record = {
                **base_ref,
                "element_id": element["id"],
                "source_refs": [ref],
                "raw_text": text,
                "unit_ids": [],
                "warnings": deepcopy(element.get("warnings", [])),
                "status": "excluded" if excluded else "superseded" if replace else "emitted",
            }
            if native_entry:
                record.pop("element_id")
                record.update(addition_id=native_entry["id"], reason=native_entry["reason"])
            if disposition:
                record["reason"] = disposition["reason"]
                record["content_disposition"] = deepcopy(disposition)
            if element.get("warnings"):
                issue(
                    "source_element_warnings",
                    number,
                    element_id=element["id"],
                    warnings=deepcopy(element["warnings"]),
                )
            if replace and not excluded:
                exact = [unit for unit in replacement_units if text and unit["text"] == text]
                for unit in exact:
                    if ref not in unit["source_refs"]:
                        unit["source_refs"].append(ref)
                record["unit_ids"] = list(
                    dict.fromkeys(unit["id"] for unit in exact or replacement_units)
                )
                record["reason"] = "verified_full_page_transcription_preserves_original_as_evidence"
                coverage.append(record)
                continue
            if kind == "title" and text.strip():
                title_path = [text.strip()]
            quality = "excluded" if excluded else "usable"
            extra = {}
            restoration = native_restorations.get((number, element["id"]))
            if restoration and not excluded:
                start, end = restoration["char_start"], restoration["char_end"]
                text = native[start:end]
                ref = {
                    **ref,
                    "provenance": "native_text_layout_restoration",
                    "field": "native_text",
                    "restoration_id": restoration["id"],
                    "element_text_sha256": restoration["element_text_sha256"],
                    "native_text_sha256": restoration["native_text_sha256"],
                    "char_start": start,
                    "char_end": end,
                }
                record["source_refs"].append(ref)
                record["reason"] = "exact_native_span_restores_layout_preserving_original_element"
            transcription = transcriptions.get((number, element["id"]))
            if transcription and not excluded:
                blocks = _transcription_blocks(transcription)
                if "blocks" in transcription:
                    quality = (
                        "uncertain"
                        if decision.get("action") in {"unsure", "needs_work"}
                        else "usable"
                    )
                    for block_index, block in enumerate(blocks):
                        block_ref = {
                            **ref,
                            "provenance": "assistant_visual_transcription",
                            "original_provenance": ref["provenance"],
                            "field": "element_transcription",
                            "transcription_id": transcription["id"],
                            "block_index": block_index,
                            "asset_path": element.get("asset", {}).get("path"),
                            "char_start": 0,
                            "char_end": len(block["text"]),
                        }
                        if span := block.get("native_span"):
                            block_ref.update(
                                provenance="native_text_verified_against_image",
                                field="native_text",
                                char_start=span["char_start"],
                                char_end=span["char_end"],
                                native_text_sha256=span["native_text_sha256"],
                            )
                        block_extra = {}
                        if transcription.get("source_caveats"):
                            block_extra["source_warnings"] = [
                                {"code": "source_visual_ambiguity", "message": caveat}
                                for caveat in transcription["source_caveats"]
                            ]
                        if block["kind"] == "table":
                            tables = [b for b in _markdown(block["text"]) if b["kind"] == "table"]
                            if len(tables) == 1:
                                block_extra["table"] = tables[0]["table"]
                        unit = emit(
                            number,
                            block["kind"],
                            block["text"],
                            title_path,
                            [block_ref],
                            quality,
                            **block_extra,
                        )
                        record["unit_ids"].append(unit["id"])
                        record["source_refs"].append(block_ref)
                    record["reason"] = (
                        "source_bound_typed_visual_transcription_preserves_original_as_evidence"
                    )
                    coverage.append(record)
                    continue
                text, kind = blocks[0]["text"], blocks[0]["kind"]
                ref = {
                    **ref,
                    "provenance": "assistant_visual_transcription",
                    "original_provenance": ref["provenance"],
                    "field": "element_transcription",
                    "transcription_id": transcription["id"],
                    "asset_sha256": transcription["asset_sha256"],
                    "asset_path": element.get("asset", {}).get("path"),
                    "char_start": 0,
                    "char_end": len(text),
                }
                record["source_refs"].append(ref)
                record["reason"] = (
                    "source_bound_visual_transcription_preserves_original_as_evidence"
                )
                record["canonical_kind"] = kind
            if (
                kind == "code"
                and element.get("docling_label") == "list_item"
                and any(
                    re.search(r"\b(?:Readings|References)\b", title, re.IGNORECASE)
                    for title in title_path
                )
            ):
                kind = "text"
                extra["issues"] = ["source_kind_corrected"]
                ref["source_kind"] = record["source_kind"] = "code"
                record["canonical_kind"] = "text"
                issue(
                    "source_kind_corrected",
                    number,
                    element_id=element["id"],
                    element_kind="code",
                    canonical_kind="text",
                    reason="reading_list_item",
                )
            if kind == "table" and text.strip():
                parsed_tables = [block for block in _markdown(text) if block["kind"] == "table"]
                if len(parsed_tables) == 1:
                    extra["table"] = parsed_tables[0]["table"]
            if kind == "table" and not text.strip():
                rows = element.get("rows", [])
                if rows:
                    text = "\n".join("\t".join(str(cell) for cell in row) for row in rows)
                    extra["table"] = {"headers": [], "rows": rows}
                    ref["field"] = "rows"
                elif any(cell.get("text", "").strip() for cell in element.get("cells", [])):
                    text = "\n".join(cell.get("text", "") for cell in element["cells"])
                    ref["field"] = "cells"
            if not text.strip() and kind in {"image", "table", "drawing", "group"} and not excluded:
                quality = "pending"
                record["status"] = "pending"
                issue(
                    "unresolved_image_or_empty_structure",
                    number,
                    element_id=element["id"],
                    element_kind=kind,
                )
            elif decision.get("action") in {"unsure", "needs_work"} and not excluded:
                quality = "uncertain"
            if (
                kind == "code"
                and not excluded
                and _isolated_code(elements, element_index, page.get("title", ""))
            ):
                quality = "uncertain"
                extra.setdefault("issues", []).append("insufficient_code_context")
                issue(
                    "insufficient_code_context",
                    number,
                    element_id=element["id"],
                    reason="Isolated single-character code is preserved as uncertain evidence.",
                )
            if text.strip() or quality in {"excluded", "pending"}:
                unit = emit(number, kind, text, title_path, [ref], quality, **extra)
                record["unit_ids"] = [unit["id"]]
            else:
                record["status"] = "evidence_only"
                record["reason"] = "empty_nonsemantic_element"
            coverage.append(record)

        for supplement in supplements:
            record = {
                **base_ref,
                "supplement_id": supplement["id"],
                "unit_ids": [],
                "relations": deepcopy(supplement.get("relations", [])),
                "tables": deepcopy(supplement.get("tables", [])),
                "uncertainties": deepcopy(supplement.get("uncertainties", [])),
            }
            if replace and supplement is chosen:
                record.update(
                    status="emitted",
                    unit_ids=list(dict.fromkeys(unit["id"] for unit in replacement_units)),
                )
            elif supplement.get("route") == "exclude_false_table" and not page_excluded:
                record.update(
                    status="evidence_only",
                    reason="false_table_review_does_not_delete_original_elements",
                )
            else:
                quality = (
                    "excluded"
                    if page_excluded
                    else blocked_quality
                    if blocked
                    else "pending"
                    if supplement.get("route") == "ocr" or supplement not in valid
                    else "uncertain"
                )
                unit = emit(
                    number,
                    "supplement",
                    supplement.get("content_markdown", ""),
                    title_path,
                    [
                        {
                            **base_ref,
                            "supplement_id": supplement["id"],
                            "provenance": supplement.get("provenance"),
                            "field": "content_markdown",
                        }
                    ],
                    quality,
                )
                record.update(status=quality, unit_ids=[unit["id"]])
                if not page_excluded:
                    issue(
                        "supplement_not_used_as_verified_body",
                        number,
                        supplement_id=supplement["id"],
                        quality=quality,
                    )
            coverage.append(record)

        # Bind only strong dependencies: code/output and exercise sections.
        section_units = {}
        for unit in units[page_start:]:
            if unit["kind"] not in {"uncertainty", "supplement"}:
                section_units.setdefault(tuple(unit["title_path"]), []).append(unit)
        for path, section in section_units.items():
            question = any(_QUESTION.search(unit["text"]) for unit in section)
            dependent = question or any(unit["kind"] in {"code", "output"} for unit in section)
            if dependent:
                group = stable_id("dependency", document_id, document_revision, number, path)
                for unit in section:
                    if unit["quality"] == "excluded" and not question:
                        continue
                    unit["dependency_group"] = group
                    if question:
                        unit["atomic_child_group"] = group
        # An input table before the first code subsection supplies its example values.
        first_code = next(
            (u for u in units[page_start:] if u["kind"] == "code" and u["dependency_group"]),
            None,
        )
        if first_code:
            for unit in units[page_start:]:
                if unit is first_code:
                    break
                if (
                    unit["kind"] == "table"
                    and not unit["dependency_group"]
                    and unit["quality"] != "excluded"
                ):
                    unit["dependency_group"] = first_code["dependency_group"]
    from .chunk_evidence import apply_unit_verifications

    apply_unit_verifications(
        units,
        coverage,
        issues,
        coverage_overrides.get("unit_verifications", []),
        source,
        source_sha256,
    )
    return {"units": units, "issues": issues, "coverage": coverage}
