"""Apply exact, inspectable source checks without rewriting extraction or review files."""

from __future__ import annotations

import hashlib
from copy import deepcopy

from .chunk_schema import stable_id


def apply_unit_verifications(units, coverage, issues, entries, source, source_sha256):
    """Separate literal-source accuracy from limitations already present in the PDF.

    A source caveat never invents missing content or changes the old human decision.
    Every decision binds a text digest and a concrete original source locator.
    """
    for entry in entries:
        if entry.get("source") != source:
            continue
        locator = entry.get("locator", {})
        matches = [
            u
            for u in units
            if u["page"] == entry.get("page")
            and u["kind"] == entry.get("kind")
            and hashlib.sha256(u["text"].encode()).hexdigest() == entry.get("text_sha256")
            and locator
            and any(all(ref.get(k) == v for k, v in locator.items()) for ref in u["source_refs"])
        ]
        if (
            entry.get("source_sha256") != source_sha256
            or len(matches) != 1
            or entry.get("verified_against_source") is not True
            or entry.get("action") not in {"literal_checked", "source_note", "extraction_artifact"}
            or not isinstance(entry.get("reason"), str)
            or not entry["reason"].strip()
        ):
            issues.append(
                {
                    "code": "stale_unit_verification",
                    "source": source,
                    "page": entry.get("page"),
                    "verification_id": entry.get("id"),
                }
            )
            continue
        unit = matches[0]
        if unit["quality"] == "excluded":
            continue
        previous_id, previous_quality = unit["id"], unit["quality"]
        unit["quality"] = "usable" if entry["action"] == "literal_checked" else "excluded"
        unit["source_verification"] = deepcopy(entry)
        if entry.get("source_warning"):
            unit["source_warnings"] = [deepcopy(entry["source_warning"])]
        if entry["action"] == "extraction_artifact":
            unit["issues"] = [i for i in unit["issues"] if i != "insufficient_code_context"]
        unit["id"] = stable_id(
            "unit",
            unit["document_id"],
            unit["document_revision"],
            unit["page"],
            unit["kind"],
            unit["text"],
            unit["title_path"],
            unit["quality"],
        )
        for record in coverage:
            if previous_id in record.get("unit_ids", []):
                record["unit_ids"] = [
                    unit["id"] if x == previous_id else x for x in record["unit_ids"]
                ]
                record.setdefault("source_verifications", []).append(deepcopy(entry))
        coverage.append(
            {
                "source": source,
                "source_sha256": source_sha256,
                "page": unit["page"],
                "verification_id": entry["id"],
                "unit_ids": [unit["id"]],
                "status": "source_checked",
                "previous_quality": previous_quality,
                "reason": entry["reason"],
                "source_refs": deepcopy(unit["source_refs"]),
                "original_review_preserved": True,
            }
        )


def insert_native_content(elements, entries, source, source_sha256, page, native, issue):
    """Place exact missing native spans at verified original element anchors."""
    import hashlib
    from collections import defaultdict

    anchors = {e["id"] for e in elements}
    before, after = defaultdict(list), defaultdict(list)
    seen = set()
    for entry in entries:
        if entry.get("source") != source or entry.get("page") != page:
            continue
        start, end = entry.get("char_start"), entry.get("char_end")
        preceding, following = (
            entry.get("after_element_id"),
            entry.get("before_element_id"),
        )
        identifier = entry.get("id")
        if not (
            isinstance(identifier, str)
            and identifier
            and identifier not in seen
            and identifier not in anchors
            and entry.get("source_sha256") == source_sha256
            and entry.get("native_text_sha256") == hashlib.sha256(native.encode()).hexdigest()
            and entry.get("verified_against_source") is True
            and entry.get("kind") in {"text", "code", "output", "table"}
            and type(start) is int
            and type(end) is int
            and 0 <= start < end <= len(native)
            and entry.get("text") == native[start:end]
            and bool(entry["text"].strip())
            and bool(preceding) != bool(following)
            and (preceding or following) in anchors
            and isinstance(entry.get("reason"), str)
            and entry["reason"].strip()
        ):
            issue("stale_native_content_addition", page, addition_id=identifier)
            continue
        seen.add(identifier)
        virtual = {
            "id": identifier,
            "kind": entry["kind"],
            "text": entry["text"],
            "native_content_evidence": entry,
        }
        (after if preceding else before)[preceding or following].append(virtual)
    ordered = []
    for element in elements:
        ordered.extend(before[element["id"]])
        ordered.append(element)
        ordered.extend(after[element["id"]])
    return ordered
