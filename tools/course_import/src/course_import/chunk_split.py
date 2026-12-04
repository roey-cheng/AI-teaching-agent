"""Deterministic, structure-preserving offline parent/child construction.

This module does no retrieval and makes no model calls. Token counts include the
source/topic prefix. Unsafe boundaries are retained as ineligible oversize data.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from copy import deepcopy
from pathlib import PurePosixPath, PureWindowsPath

from .chunk_schema import POLICY_VERSION, ChunkConfig, context_prefix, stable_id
from .common import ImportProblem

_PROSE = {"prose", "text", "paragraph", "heading", "title"}
_QUALITIES = {"usable", "uncertain", "pending", "excluded"}


def _unique(values):
    return list(dict.fromkeys(values))


def _refs(pieces):
    result, seen = [], set()
    for piece in pieces:
        for ref in piece["unit"].get("source_refs", []):
            key = json.dumps(ref, sort_keys=True, ensure_ascii=False)
            if key not in seen:
                result.append(deepcopy(ref))
                seen.add(key)
    return result


def _table_text(table, start, end):
    def cell(value):
        return str(value).replace("|", "\\|").replace("\r\n", "\n").replace("\n", "<br>")

    headers = table["headers"]
    lines = ["| " + " | ".join(map(cell, headers)) + " |"]
    lines.append("| " + " | ".join("---" for _ in headers) + " |")
    lines.extend("| " + " | ".join(map(cell, row)) + " |" for row in table["rows"][start:end])
    if table.get("title"):
        lines.insert(0, "### " + str(table["title"]) + "\n")
    return "\n".join(lines)


def _piece(unit, start=0, end=None, *, table=False):
    if table:
        data = unit["table"]
        end = len(data["rows"]) if end is None else end
        row_base = next(
            (
                ref["table_row_start"]
                for ref in unit.get("source_refs", [])
                if isinstance(ref.get("table_row_start"), int)
            ),
            1,
        )
        body = _table_text(data, start, end)
        span = {
            "unit_id": unit["id"],
            "table_row_start": row_base + start,
            "table_row_end": row_base + end - 1,
            "header_repeated": True,
            "coordinate_space": "source_table_rows",
        }
    else:
        end = len(unit["text"]) if end is None else end
        body = unit["text"][start:end]
        span = {
            "unit_id": unit["id"],
            "char_start": start,
            "char_end": end,
            "coordinate_space": "unit.text",
        }
    return {
        "unit": unit,
        "body": body,
        "span": span,
        "start": start,
        "end": end,
        "table": table,
    }


def _valid_table(unit):
    table = unit.get("table")
    return (
        isinstance(table, dict)
        and isinstance(table.get("headers"), list)
        and bool(table["headers"])
        and isinstance(table.get("rows"), list)
        and bool(table["rows"])
        and all(
            isinstance(row, list) and len(row) == len(table["headers"]) for row in table["rows"]
        )
    )


def _whole(unit):
    return _piece(unit, table=_valid_table(unit))


def _prose_boundaries(text, start, end):
    """Only paragraph/sentence endings, never token or arbitrary character cuts."""
    section = text[start:end]
    ends = {start, end}
    for match in re.finditer(r"\n[ \t]*\n+|(?<=[.!?])[ \t\r\n]+|(?<=[。！？])[ \t\r\n]*", section):
        ends.add(start + match.end())
    return sorted(ends)


def _split_piece(piece, prefix, target, maximum, count):
    unit, start, end = piece["unit"], piece["start"], piece["end"]
    if unit.get("atomic_child_group"):
        return [piece]
    if count(prefix + piece["body"]) <= target:
        return [piece]
    if piece["table"]:
        boundaries = list(range(start, end + 1))
    elif unit["kind"] in _PROSE and "```" not in unit["text"] and "~~~" not in unit["text"]:
        boundaries = _prose_boundaries(unit["text"], start, end)
    else:
        # Code, output, questions and relation diagrams have no reliable internal
        # boundary here. In particular, braces/lines are not a Java method parser.
        return [piece]
    if len(boundaries) < 2:
        return [piece]
    result, segment_start, segment_end = [], boundaries[0], boundaries[0]
    for atom_end in boundaries[1:]:
        current = _piece(unit, segment_start, segment_end, table=piece["table"])
        candidate = _piece(unit, segment_start, atom_end, table=piece["table"])
        if segment_end > segment_start and (
            count(prefix + current["body"]) >= target or count(prefix + candidate["body"]) > maximum
        ):
            result.append(current)
            segment_start = segment_end
        segment_end = atom_end
    result.append(_piece(unit, segment_start, segment_end, table=piece["table"]))
    return result


def _body(pieces, usable_only=True):
    return "\n\n".join(
        p["body"] for p in pieces if not usable_only or p["unit"]["quality"] == "usable"
    )


def _quality(pieces):
    values = {p["unit"]["quality"] for p in pieces}
    return next(
        value for value in ("usable", "pending", "uncertain", "excluded") if value in values
    )


def _scope(unit):
    return unit["document_id"], unit["document_revision"], unit["source"]


def _allocations(units, topics, issues):
    by_id, positions = {}, {}
    duplicates = set()
    for position, unit in enumerate(units):
        uid = unit["id"]
        if uid in by_id:
            duplicates.add(uid)
        else:
            by_id[uid], positions[uid] = unit, position
    for uid in sorted(duplicates):
        by_id.pop(uid)
        issues.append({"code": "duplicate_unit_id", "unit_ids": [uid]})
    allocations, primary_owner, topic_ids = [], {}, set()
    for topic in topics:
        if topic["id"] in topic_ids:
            issues.append(
                {
                    "code": "duplicate_topic_id",
                    "topic_id": topic["id"],
                    "unit_ids": topic.get("unit_ids", []),
                }
            )
            continue
        topic_ids.add(topic["id"])
        ids = _unique(topic.get("unit_ids", []) + topic.get("shared_unit_ids", []))
        missing = [uid for uid in ids if uid not in by_id]
        if missing:
            issues.append(
                {
                    "code": "unknown_topic_units",
                    "topic_id": topic["id"],
                    "unit_ids": missing,
                }
            )
        scopes = _unique(_scope(by_id[uid]) for uid in ids if uid in by_id)
        if len(scopes) > 1:
            issues.append(
                {
                    "code": "topic_crosses_documents",
                    "topic_id": topic["id"],
                    "unit_ids": ids,
                }
            )
        for scope in scopes:
            members = [uid for uid in ids if uid in by_id and _scope(by_id[uid]) == scope]
            primary = []
            for uid in topic.get("unit_ids", []):
                if uid not in members:
                    continue
                if uid in primary_owner:
                    issues.append(
                        {
                            "code": "duplicate_primary_assignment",
                            "unit_ids": [uid],
                            "topic_id": topic["id"],
                        }
                    )
                else:
                    primary.append(uid)
                    primary_owner[uid] = len(allocations)
            allocations.append(
                {
                    "topic": topic,
                    "ids": members,
                    "primary": primary,
                    "missing": missing,
                    "merged_topic_ids": [topic["id"]],
                }
            )

    # A malformed planner must not cause a dependency group to be torn apart.
    # Only primary ownership is merged; deliberate shared context may repeat a
    # complete group in another topic without merging those topics.
    owners = list(range(len(allocations)))

    def root(i):
        while owners[i] != i:
            owners[i] = owners[owners[i]]
            i = owners[i]
        return i

    groups = {}
    for uid, owner in primary_owner.items():
        unit = by_id[uid]
        if unit.get("dependency_group"):
            key = (*_scope(unit), unit["dependency_group"])
            groups.setdefault(key, []).append(owner)
    for group_owners in groups.values():
        roots = sorted({root(i) for i in group_owners})
        for other in roots[1:]:
            owners[other] = roots[0]
    merged = {}
    for i, allocation in enumerate(allocations):
        key = root(i)
        if key not in merged:
            merged[key] = deepcopy(allocation)
        else:
            for field in ("ids", "primary", "missing", "merged_topic_ids"):
                merged[key][field] = _unique(merged[key][field] + allocation[field])
    for allocation in merged.values():
        dependencies = {
            (*_scope(by_id[uid]), by_id[uid]["dependency_group"])
            for uid in allocation["ids"]
            if by_id[uid].get("dependency_group")
        }
        extra = [
            uid
            for uid, unit in by_id.items()
            if unit.get("dependency_group")
            and (*_scope(unit), unit["dependency_group"]) in dependencies
            and uid not in allocation["ids"]
        ]
        if extra:
            allocation["ids"].extend(extra)
            issues.append(
                {
                    "code": "dependency_context_completed",
                    "unit_ids": extra,
                    "topic_id": allocation["topic"]["id"],
                }
            )
        if len(allocation["merged_topic_ids"]) > 1:
            issues.append(
                {
                    "code": "topic_dependency_merge",
                    "topic_ids": allocation["merged_topic_ids"],
                    "unit_ids": allocation["ids"],
                }
            )
        allocation["units"] = sorted(
            (by_id[uid] for uid in allocation["ids"]), key=lambda u: positions[u["id"]]
        )
    assigned = {uid for allocation in merged.values() for uid in allocation["ids"]}
    for uid in sorted(by_id.keys() - assigned, key=positions.get):
        issues.append({"code": "unassigned_unit", "unit_ids": [uid]})
    return list(merged.values())


def _blocks(units, prefix, config, count):
    # Merge overlapping dependency intervals, including intervening units, to
    # preserve source order as well as group completeness.
    endpoints = {}
    for i, unit in enumerate(units):
        if unit.get("dependency_group"):
            endpoints.setdefault(unit["dependency_group"], []).append(i)
    intervals = {min(v): max(v) for v in endpoints.values() if len(v) > 1}
    result, i = [], 0
    while i < len(units):
        end, cursor = intervals.get(i, i), i
        while cursor <= end:
            end = max(end, intervals.get(cursor, cursor))
            cursor += 1
        if end > i:
            result.append([_whole(unit) for unit in units[i : end + 1]])
        else:
            result.extend(
                [
                    [piece]
                    for piece in _split_piece(
                        _whole(units[i]),
                        prefix,
                        config.parent_target,
                        config.parent_max,
                        count,
                    )
                ]
            )
        i = end + 1
    return result


def _child_body(parts):
    result, previous = "", None
    for part in parts:
        contiguous = (
            previous
            and previous["unit"]["id"] == part["unit"]["id"]
            and previous["end"] == part["start"]
        )
        result += ("" if previous is None or contiguous else "\n\n") + part["body"]
        previous = part
    return result


def _mergeable(part):
    unit = part["unit"]
    return (
        unit["quality"] == "usable"
        and unit["kind"] in _PROSE | {"list"}
        and not any(marker in part["body"] for marker in ("```", "~~~", "→", "↔", "->"))
    )


def _nonblocking_visual(part, group):
    """Separate verified decoration/duplicates, never excluded question content."""
    unit = part["unit"]
    if unit["quality"] != "excluded" or unit["kind"] != "image" or unit["text"].strip():
        return False
    represented_here = {
        (
            ref.get("source", member["unit"]["source"]),
            ref.get("source_sha256"),
            ref.get("page", member["unit"]["page"]),
            ref.get("element_id") or ref.get("addition_id"),
        )
        for member in group
        if member["unit"]["quality"] == "usable" and member["unit"]["text"].strip()
        for ref in member["unit"].get("source_refs", [])
        if ref.get("element_id") or ref.get("addition_id")
    }
    refs = unit.get("source_refs", [])
    for ref in refs:
        decision = ref.get("content_disposition", {})
        if (
            decision.get("verified_against_image") is not True
            or decision.get("action") not in {"decorative", "represented"}
            or not ref.get("asset_sha256")
            or any(
                decision.get(key) != ref.get(key)
                for key in (
                    "source",
                    "source_sha256",
                    "page",
                    "element_id",
                    "asset_sha256",
                )
            )
        ):
            return False
        if decision["action"] == "represented":
            targets = {
                (
                    decision["source"],
                    decision["source_sha256"],
                    decision["page"],
                    target,
                )
                for target in decision.get("represented_by", [])
            }
            if not targets or not targets <= represented_here:
                return False
    return bool(refs)


def _child_groups(pieces, prefix, config, count):
    """Pack adjacent explanations; keep code, tables and full questions intact."""
    atoms, index = [], 0
    while index < len(pieces):
        group = pieces[index]["unit"].get("atomic_child_group")
        if group:
            end = max(
                i
                for i in range(index, len(pieces))
                if pieces[i]["unit"].get("atomic_child_group") == group
            )
            members = pieces[index : end + 1]
            detached = [_nonblocking_visual(part, members) for part in members]
            teaching = [part for part, excluded in zip(members, detached) if not excluded]
            emitted = False
            for part, excluded in zip(members, detached):
                if excluded:
                    # Preserve each excluded visual and its original source span
                    # separately; it must not turn the whole question ineligible.
                    atoms.append(([part], False))
                elif not emitted:
                    atoms.append((teaching, True))
                    emitted = True
            index = end + 1
        else:
            atoms.extend(
                ([part], False)
                for part in _split_piece(
                    pieces[index], prefix, config.child_target, config.child_max, count
                )
            )
            index += 1
    groups, pending = [], []
    for parts, question in atoms:
        mergeable = not question and len(parts) == 1 and _mergeable(parts[0])
        if pending and (
            not mergeable
            or count(prefix + _child_body(pending)) >= config.child_target
            or count(prefix + _child_body(pending + parts)) > config.child_max
        ):
            groups.append((pending, False))
            pending = []
        if mergeable:
            pending.extend(parts)
        else:
            groups.append((parts, question))
    if pending:
        groups.append((pending, False))
    return groups


def split_topics(
    units,
    topics,
    config: ChunkConfig,
    count_tokens: Callable[[str], int],
    *,
    tokenizer_fingerprint: str,
):
    """Build stable, unpublished chunks with explicit gaps and total coverage."""
    config.validate()
    if not isinstance(tokenizer_fingerprint, str) or not tokenizer_fingerprint:
        raise ImportProblem("missing_tokenizer_fingerprint")

    def count(text):
        value = count_tokens(text)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ImportProblem("invalid_token_count")
        return value

    normalized, issues = [], []
    for original in units:
        unit = deepcopy(original)
        required = ("id", "document_id", "document_revision", "source", "kind", "text")
        if any(not isinstance(unit.get(field), str) for field in required):
            raise ImportProblem("invalid_chunk_unit")
        if (
            PurePosixPath(unit["source"]).is_absolute()
            or PureWindowsPath(unit["source"]).is_absolute()
        ):
            raise ImportProblem("absolute_chunk_source")
        if unit.get("quality") not in _QUALITIES:
            raise ImportProblem("invalid_unit_quality")
        if unit["quality"] == "usable" and not unit["text"].strip() and not _valid_table(unit):
            unit["quality"] = "pending"
            unit["issues"] = list(unit.get("issues", [])) + ["empty_usable_unit"]
            issues.append({"code": "empty_usable_unit", "unit_ids": [unit["id"]]})
        normalized.append(unit)
    parents, children = [], []
    allocations = _allocations(normalized, topics, issues)
    identity = {
        "policy": POLICY_VERSION,
        "config": config.to_dict(),
        "tokenizer_fingerprint": tokenizer_fingerprint,
    }
    for allocation in allocations:
        topic, members = allocation["topic"], allocation["units"]
        first = members[0]
        title_path = list(topic.get("title_path") or first.get("title_path", []))
        prefix = context_prefix(first["source"], title_path)
        batches, pending = [], []
        for block in _blocks(members, prefix, config, count):
            if pending and (
                count(prefix + _body(pending)) >= config.parent_target
                or count(prefix + _body(pending + block)) > config.parent_max
            ):
                batches.append(pending)
                pending = []
            pending.extend(block)
        if pending:
            batches.append(pending)
        previous = None
        for pieces in batches:
            parent_text = prefix + _body(pieces)
            gaps = [
                {
                    "unit_id": p["unit"]["id"],
                    "quality": p["unit"]["quality"],
                    "issues": p["unit"].get("issues", []),
                    "source_refs": p["unit"].get("source_refs", []),
                }
                for p in pieces
                if p["unit"]["quality"] != "usable"
            ]
            gaps += [
                {"unit_id": uid, "quality": "missing", "issues": ["unknown_topic_unit"]}
                for uid in allocation["missing"]
            ]
            if topic.get("boundary_state") != "confirmed":
                gaps.append({"quality": "provisional", "issues": ["provisional_topic_boundary"]})
            parent_issues = _unique(
                [issue for p in pieces for issue in p["unit"].get("issues", [])]
                + list(topic.get("issues", []))
            )
            oversize = count(parent_text) > config.parent_max
            if oversize:
                parent_issues.append("oversize_parent_atomic_content")
            if gaps:
                parent_issues.append("partial_parent_content")
            content_identity = [
                {
                    "unit_id": p["unit"]["id"],
                    "kind": p["unit"]["kind"],
                    "quality": p["unit"]["quality"],
                    "body": p["body"],
                    "span": p["span"],
                }
                for p in pieces
            ]
            parent_id = stable_id(
                "parent",
                identity,
                _scope(first),
                topic["id"],
                title_path,
                content_identity,
                allocation["missing"],
            )
            parent = {
                "id": parent_id,
                "document_id": first["document_id"],
                "document_revision": first["document_revision"],
                "source": first["source"],
                "title_path": title_path,
                "topic_id": topic["id"],
                "merged_topic_ids": allocation["merged_topic_ids"],
                "text": parent_text,
                "token_count": count(parent_text),
                "source_refs": _refs(pieces),
                "unit_ids": _unique(p["unit"]["id"] for p in pieces),
                "quality": _quality(pieces),
                "issues": _unique(parent_issues),
                "publishable": False,
                "child_ids": [],
                "previous_parent_id": previous,
                "next_parent_id": None,
                "partial": bool(gaps),
                "gaps": gaps,
                "source_warnings": [
                    warning for p in pieces for warning in p["unit"].get("source_warnings", [])
                ],
                "oversize": oversize,
                "spans": [p["span"] for p in pieces],
            }
            for parts, question in _child_groups(pieces, prefix, config, count):
                body = _child_body(parts)
                child_text = prefix + body
                child_oversize = count(child_text) > config.child_max
                child_issues = [issue for part in parts for issue in part["unit"].get("issues", [])]
                title_only = all(part["unit"]["kind"] in {"title", "heading"} for part in parts)
                qualities = {part["unit"]["quality"] for part in parts}
                quality = next(
                    (q for q in ("pending", "uncertain", "excluded") if q in qualities),
                    "usable",
                )
                if child_oversize:
                    child_issues.append("oversize_child_atomic_content")
                if oversize:
                    child_issues.append("oversize_parent_atomic_content")
                if title_only:
                    child_issues.append("title_only_child")
                spans = [part["span"] for part in parts]
                unit_ids = _unique(part["unit"]["id"] for part in parts)
                child_id = stable_id(
                    "child", identity, parent_id, unit_ids, quality, child_text, spans
                )
                child = {
                    "id": child_id,
                    "parent_id": parent_id,
                    "topic_id": topic["id"],
                    "document_id": first["document_id"],
                    "document_revision": first["document_revision"],
                    "source": first["source"],
                    "title_path": title_path,
                    "text": child_text,
                    "body_text": body,
                    "token_count": count(child_text),
                    "source_refs": _refs(parts),
                    "unit_ids": unit_ids,
                    "quality": quality,
                    "issues": _unique(child_issues),
                    "publishable": False,
                    "eligible": quality == "usable"
                    and bool(body.strip())
                    and not title_only
                    and not child_oversize
                    and not oversize,
                    "kind": "question"
                    if question
                    else (parts[0]["unit"]["kind"] if len(parts) == 1 else "prose"),
                    "oversize": child_oversize,
                    "spans": spans,
                }
                children.append(child)
                parent["child_ids"].append(child_id)
            if previous is not None:
                parents[-1]["next_parent_id"] = parent_id
            parents.append(parent)
            previous = parent_id
            if oversize:
                issues.append(
                    {
                        "code": "oversize_parent_atomic_content",
                        "parent_id": parent_id,
                        "unit_ids": parent["unit_ids"],
                    }
                )
    return {"parents": parents, "children": children, "issues": issues}
