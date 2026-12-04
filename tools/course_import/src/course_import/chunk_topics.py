"""Conservative topic boundaries over immutable, provenance-bearing source units."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from copy import deepcopy
from itertools import pairwise
from pathlib import Path

from .chunk_boundary_model import estimate_boundary_output_tokens
from .chunk_schema import ChunkConfig, stable_id
from .common import ImportProblem

_CONTINUED = re.compile(
    r"\bcontinued\b|\bcont\.(?:\s|$|\))|续页|接上页|[（(]续[）)]", re.IGNORECASE
)
_GENERIC = re.compile(
    r"(?:worked\s+)?examples?(?:\s*(?:\(|\[)?\d+(?:\)|\])?)?"
    r"|reviews?(?:\s+quizzes)?(?:\s*(?:\(|\[)?\d+(?:\)|\])?)?"
    r"|quiz(?:zes)?(?:\s*(?:\(|\[)?\d+(?:\)|\])?)?"
    r"|recap|summary|exercises?(?:\s*(?:\(|\[)?\d+(?:\)|\])?)?"
    r"|questions?|practice|activity|activities|introduction|overview|objectives|references"
    r"|notes?|syntax|outputs?|results?|solutions?|agenda|today['’]s agenda|context|problem|forces"
    r"|复习|示例|例子|例题|练习|小结|总结|回顾|概述|简介|思考题",
    re.IGNORECASE,
)
_LOCAL_LABEL = re.compile(
    r"(?:examples?(?:\s*\d+)?|notes?|syntax|outputs?|results?|solutions?|general form|context|problem|forces|references)(?::.*)?$",
    re.IGNORECASE,
)
_EXERCISE = re.compile(r"(?:exercise|quiz|question)s?\s*\d+(?:\s*[-–]\s*\d+)?$", re.IGNORECASE)
_TASK = re.compile(
    r"(?:define|write|complete|consider|given|what|which|valid or invalid|takes?\b|returns?\b|prompts?\b)",
    re.IGNORECASE,
)
_QUESTION_LABEL = re.compile(
    r"(?:what is (?:the )?output|what is printed by|which of the following|define the following|consider the following|given the following)\b",
    re.IGNORECASE,
)
_PREVIOUS = re.compile(
    r"previous\s+(?:question|exercise|example|page|slide)|defined\s+previously|continuing\s+on\s+from",
    re.IGNORECASE,
)


def _plain_label(text):
    return re.sub(r"^[\s\uf000-\uf8ff•●◦▪‣*+-]+", "", text).strip().rstrip(":")


def _scope(unit):
    return unit["document_id"], unit["document_revision"], unit["source"]


def _title(unit):
    raw = unit.get("title_path") or []
    cleaned = []
    for part in raw:
        part = _CONTINUED.sub("", part)
        part = re.sub(r"^[\s\uf000-\uf8ff•●◦▪‣*+-]+", "", part)
        part = re.sub(r"^\s*\d+(?:\.\d+)*[.)\s:-]*", "", part)
        part = " ".join(part.casefold().split()).strip(" ()（）.:-–—")
        if part:
            cleaned.append(part)
    return tuple(cleaned), bool(
        cleaned and not _GENERIC.fullmatch(cleaned[-1]) and not _QUESTION_LABEL.match(cleaned[-1])
    )


def _continued(unit):
    if any(_CONTINUED.search(text) for text in unit.get("title_path") or []):
        return True
    title, _ = _title(unit)
    for line in unit.get("text", "").splitlines()[:2]:
        if not _CONTINUED.search(line):
            continue
        normalized, _ = _title({"title_path": [line]})
        if not normalized or (title and normalized == (title[-1],)):
            return True
    return False


def _blocks(units):
    """A strong dependency group is an atomic block, even if non-contiguous."""
    groups = {}
    for index, unit in enumerate(units):
        dependency = unit.get("dependency_group")
        key = (_scope(unit), dependency) if dependency else (_scope(unit), "single", unit["id"])
        groups.setdefault(key, []).append((index, unit))
    return [
        {"indices": [i for i, _ in values], "units": [u for _, u in values]}
        for values in sorted(groups.values(), key=lambda values: values[0][0])
    ]


def _block_info(block):
    titles = [(_title(u), u) for u in block["units"]]
    specific = [(signature, u) for (signature, concrete), u in titles if concrete]
    chosen = specific[0][1] if specific else block["units"][0]
    signature, concrete = _title(chosen)
    issues = []
    if not concrete:
        issues.append("generic_or_missing_topic_title")
    if len({signature for signature, _ in specific}) > 1 or (
        len({signature for (signature, _), _unit in titles if signature}) > 1
        and not any(u["kind"] in {"code", "output"} for u in block["units"])
    ):
        issues.append("dependency_group_multiple_titles")
    return signature, concrete, chosen, issues


def _make_topic(units, title_unit, *, state="confirmed", shared=None, issues=None):
    ids = [u["id"] for u in units]
    title_path = list(title_unit.get("title_path") or [])
    return {
        "id": stable_id("topic", _scope(units[0]), ids, title_path, shared or []),
        "title_path": title_path,
        "unit_ids": ids,
        "boundary_state": state,
        "shared_unit_ids": list(shared or []),
        "issues": list(issues or []),
    }


def _provisional(topics, reason):
    for topic in topics:
        topic["boundary_state"] = "provisional"
        if reason not in topic["issues"]:
            topic["issues"].append(reason)
    return topics


def _has_body(units):
    return any(
        unit.get("kind") not in {"title", "page_header", "page_footer", "page_number"}
        and unit.get("quality") != "excluded"
        and unit.get("text", "").strip()
        for unit in units
    )


def _heading_box(unit):
    for ref in unit.get("source_refs", []):
        box = ref.get("bbox")
        if (
            ref.get("page") == unit["page"]
            and isinstance(box, list)
            and len(box) == 4
            and all(isinstance(value, (int, float)) for value in box)
        ):
            return box
    return None


def _recovered_page_heading(unit):
    """A validated native prefix is position evidence, not an invented bbox."""
    return any(
        ref.get("provenance") == "native_heading_recovery"
        and ref.get("field") == "native_text"
        and ref.get("page") == unit["page"]
        and isinstance(ref.get("native_text_sha256"), str)
        and len(ref["native_text_sha256"]) == 64
        and isinstance(ref.get("char_start"), int)
        and 0 <= ref["char_start"] <= 16
        for ref in unit.get("source_refs", [])
    )


def _page_heading(unit):
    box = _heading_box(unit)
    return (box is not None and box[1] <= 0.3) or _recovered_page_heading(unit)


def _heading_key(text):
    return _title({"title_path": [text]})[0]


def _chapter_key(text):
    """Keep section numbers: chapter 1 and chapter 2 are different contexts."""
    text = re.sub(r"^[\s\uf000-\uf8ff•●◦▪‣*+-]+", "", text)
    return " ".join(text.casefold().split()).strip()


def _topic_pages(topic, by_id):
    return {by_id[i]["page"] for i in topic["unit_ids"]}


def _combine_topics(parts, by_id, order, *, title_path=None, evidence=None):
    """Reassign existing IDs; body, source refs and dependency groups stay untouched."""
    ids = sorted({i for t in parts for i in t["unit_ids"]}, key=order.__getitem__)
    topic = deepcopy(parts[0])
    topic["unit_ids"] = ids
    topic["title_path"] = list(title_path if title_path is not None else topic["title_path"])
    topic["shared_unit_ids"] = list(dict.fromkeys(i for t in parts for i in t["shared_unit_ids"]))
    topic["issues"] = list(dict.fromkeys(i for t in parts for i in t["issues"]))
    for key in ("continuation_links", "boundary_evidence"):
        combined = [item for t in parts for item in t.get(key, [])]
        if combined:
            topic[key] = combined
    if evidence:
        topic.setdefault("boundary_evidence", []).append(evidence)
    topic["boundary_state"] = "provisional" if topic["issues"] else "confirmed"
    topic["id"] = stable_id(
        "topic",
        _scope(by_id[ids[0]]),
        ids,
        topic["title_path"],
        topic["shared_unit_ids"],
    )
    return topic


def _local_topic_context(topics, by_id, order):
    """Keep local explanations/examples and explicit numbered questions together."""
    # A numbered exercise is a question scope, not a reason by itself to ask an AI.
    # It owns its statements, options, code and output on that page; the next
    # exercise remains separate unless its actual text explicitly refers back.
    for page in sorted({u["page"] for u in by_id.values()}):
        selected = [t for t in topics if _topic_pages(t, by_id) == {page}]
        headings = [
            by_id[i] for t in selected for i in t["unit_ids"] if by_id[i]["kind"] == "title"
        ]
        first_heading = headings[0] if headings else None
        if first_heading and _page_heading(first_heading):
            label = _plain_label(first_heading["text"]).casefold()
            role = None
            if label in {"agenda", "today's agenda", "today’s agenda"}:
                role = "course_outline"
            elif label in {"references", "reference", "readings"}:
                role = "reference_list"
            elif (
                label == "summary"
                or label == "review"
                and any(
                    re.search(
                        r"learnt? something|learned something|we talked about",
                        by_id[i]["text"],
                        re.IGNORECASE,
                    )
                    for t in selected
                    for i in t["unit_ids"]
                )
            ):
                role = "topic_summary"
            if role:
                combined = _combine_topics(
                    selected,
                    by_id,
                    order,
                    title_path=[first_heading["text"].strip()],
                    evidence={
                        "method": "explicit_document_structure_page",
                        "page": page,
                        "heading_unit_id": first_heading["id"],
                        "role": role,
                    },
                )
                combined["topic_role"] = role
                combined["issues"] = [
                    i for i in combined["issues"] if i == "dependency_group_multiple_titles"
                ]
                combined["boundary_state"] = "provisional" if combined["issues"] else "confirmed"
                replaced = {t["id"] for t in selected}
                topics = [t for t in topics if t["id"] not in replaced] + [combined]
                topics.sort(key=lambda t: min(order[i] for i in t["unit_ids"]))
                continue
        exercise = next(
            (u for u in headings if _EXERCISE.fullmatch(_plain_label(u["text"].splitlines()[-1]))),
            None,
        )
        if (
            exercise
            and selected
            and all(
                not _EXERCISE.fullmatch(_plain_label(u["text"].splitlines()[-1]))
                or u["text"] == exercise["text"]
                for u in headings
            )
        ):
            combined = _combine_topics(
                selected,
                by_id,
                order,
                title_path=[exercise["text"].strip()],
                evidence={
                    "method": "numbered_question_page_scope",
                    "page": page,
                    "heading_unit_id": exercise["id"],
                },
            )
            replaced = {t["id"] for t in selected}
            topics = [t for t in topics if t["id"] not in replaced] + [combined]
            topics.sort(key=lambda t: min(order[i] for i in t["unit_ids"]))

    result = []
    for current in topics:
        previous = result[-1] if result else None
        if (
            previous
            and _topic_pages(previous, by_id) == _topic_pages(current, by_id)
            and len(_topic_pages(current, by_id)) == 1
        ):
            left_body = _has_body([by_id[i] for i in previous["unit_ids"]])
            label = _plain_label(current["title_path"][-1]) if current["title_path"] else ""
            left_specific = _title(previous)[1]
            declared_local_heading = any(
                by_id[i]["kind"] == "title" and _plain_label(by_id[i]["text"]) == label
                for i in current["unit_ids"]
            )
            located_heading = any(
                by_id[i]["kind"] == "title"
                and (
                    _heading_box(by_id[i]) is not None
                    or any(
                        r.get("provenance") == "native_heading_recovery"
                        for r in by_id[i]["source_refs"]
                    )
                )
                for i in previous["unit_ids"] + current["unit_ids"]
            )
            if left_specific and (_LOCAL_LABEL.fullmatch(label) or not left_body):
                # Header-only attachment is restricted to an auxiliary label or
                # to a leading chapter/header. Distinct real subtopics stay apart.
                header_only = (
                    not left_body
                    and located_heading
                    and (
                        _LOCAL_LABEL.fullmatch(label)
                        or not current["title_path"]
                        or any(re.match(r"^\d+\.", part) for part in previous["title_path"])
                    )
                )
                if (
                    left_body
                    and declared_local_heading
                    and _LOCAL_LABEL.fullmatch(label)
                    or header_only
                ):
                    merged = _combine_topics(
                        [previous, current],
                        by_id,
                        order,
                        evidence={
                            "method": "same_page_auxiliary_context",
                            "unit_ids": current["unit_ids"],
                        },
                    )
                    if header_only and current["title_path"] and not _LOCAL_LABEL.fullmatch(label):
                        merged["title_path"] = previous["title_path"] + current["title_path"]
                    merged["issues"] = [
                        i for i in merged["issues"] if i != "generic_or_missing_topic_title"
                    ]
                    merged["boundary_state"] = "provisional" if merged["issues"] else "confirmed"
                    merged["id"] = stable_id(
                        "topic",
                        _scope(by_id[merged["unit_ids"][0]]),
                        merged["unit_ids"],
                        merged["title_path"],
                        merged["shared_unit_ids"],
                    )
                    result[-1] = merged
                    continue
        result.append(current)

    for topic in result:
        body = [
            by_id[i]
            for i in topic["unit_ids"]
            if by_id[i]["quality"] == "usable"
            and by_id[i]["kind"] not in {"title", "image"}
            and by_id[i]["text"].strip()
        ]
        text = "\n".join(
            by_id[i]["text"] for i in topic["unit_ids"] if by_id[i]["quality"] == "usable"
        )
        question_scope = any(
            e.get("method") == "numbered_question_page_scope"
            for e in topic.get("boundary_evidence", [])
        )
        quiz_scope = any(
            by_id[i]["kind"] == "title"
            and _page_heading(by_id[i])
            and _plain_label(by_id[i]["text"]).casefold() == "review quizzes"
            for i in topic["unit_ids"]
        )
        question_heading = any(
            by_id[i]["kind"] == "title" and _QUESTION_LABEL.match(_plain_label(by_id[i]["text"]))
            for i in topic["unit_ids"]
        ) and any(u["kind"] == "code" for u in body)
        if (
            len(_topic_pages(topic, by_id)) == 1
            and body
            and not _PREVIOUS.search(text)
            and (
                question_scope
                or quiz_scope
                or question_heading
                or len(body) >= 2
                and any(_TASK.match(_plain_label(u["text"])) for u in body[:3])
            )
            and set(topic["issues"]) <= {"generic_or_missing_topic_title"}
        ):
            # This confirms only grouping, never extraction completeness. Missing
            # code/diagram pixels are still content gaps in the embedding gate.
            topic["issues"] = []
            topic["boundary_state"] = "confirmed"
            topic.setdefault("boundary_evidence", []).append(
                {
                    "method": "self_contained_question",
                    "statement_unit_ids": [u["id"] for u in body[:3]],
                }
            )
        if _PREVIOUS.search(text):
            _provisional([topic], "unresolved_previous_question_reference")
    return result


def _named_previous_definitions(topics, by_id, order):
    """Resolve explicit named references only when declarations are unambiguous."""
    mention = re.compile(
        r"(?:consider|given)\s+(?:the\s+)?([A-Z][A-Za-z0-9_, &]+?)\s+(?:classes?\s+)?defined\s+previously",
        re.IGNORECASE,
    )
    declaration = re.compile(r"\b(?:class|interface)\s+([A-Z]\w*)\b")
    for topic in topics:
        if "unresolved_previous_question_reference" not in topic["issues"]:
            continue
        units = [by_id[i] for i in topic["unit_ids"]]
        references = [u for u in units if _PREVIOUS.search(u["text"])]
        names, anchors = set(), []
        for unit in references:
            matches = list(mention.finditer(unit["text"]))
            if not matches:
                break
            for match in matches:
                names.update(re.findall(r"\b[A-Z][A-Za-z0-9_]*\b", match[1]))
                anchors.append(unit["id"])
        else:
            if not names:
                continue
            owned = {
                name
                for u in units
                if u["kind"] == "code" and u["quality"] == "usable"
                for name in declaration.findall(u["text"])
            }
            shared = []
            for name in sorted(names - owned):
                choices = [
                    u
                    for u in by_id.values()
                    if u["page"] < min(_topic_pages(topic, by_id))
                    and u["quality"] == "usable"
                    and u["kind"] == "code"
                    and name in declaration.findall(u["text"])
                ]
                # Multiple different definitions of a reused class name are not
                # resolved by guessing the nearest one.
                if not choices or len({u["text"] for u in choices}) != 1:
                    break
                chosen = max(choices, key=lambda u: order[u["id"]])
                dependency = chosen.get("dependency_group")
                shared.extend(
                    u["id"]
                    for u in by_id.values()
                    if u["id"] == chosen["id"]
                    or dependency
                    and u.get("dependency_group") == dependency
                )
            else:
                topic["shared_unit_ids"] = sorted(
                    set(topic["shared_unit_ids"] + shared) - set(topic["unit_ids"]),
                    key=order.__getitem__,
                )
                topic["issues"] = [
                    i for i in topic["issues"] if i != "unresolved_previous_question_reference"
                ]
                if any(
                    e.get("method") == "numbered_question_page_scope"
                    for e in topic.get("boundary_evidence", [])
                ):
                    topic["issues"] = [
                        i for i in topic["issues"] if i != "generic_or_missing_topic_title"
                    ]
                topic["boundary_state"] = "provisional" if topic["issues"] else "confirmed"
                topic.setdefault("boundary_evidence", []).append(
                    {
                        "method": "explicit_named_class_reference",
                        "class_names": sorted(names),
                        "reference_unit_ids": anchors,
                        "shared_definition_unit_ids": topic["shared_unit_ids"],
                    }
                )
                topic["id"] = stable_id(
                    "topic",
                    _scope(units[0]),
                    topic["unit_ids"],
                    topic["title_path"],
                    topic["shared_unit_ids"],
                )
    return topics


def _question_continuations(topics, by_id, order):
    result = []
    for current in topics:
        previous = result[-1] if result else None
        body = [
            by_id[i]
            for i in current["unit_ids"]
            if by_id[i]["quality"] == "usable"
            and by_id[i]["kind"] not in {"title", "image"}
            and by_id[i]["text"].strip()
        ]
        linked = next(
            (
                u
                for u in body[:2]
                if re.search(
                    r"continuing\s+on\s+from\s+the\s+previous\s+question",
                    u["text"],
                    re.IGNORECASE,
                )
            ),
            None,
        )
        previous_question = previous and any(
            _EXERCISE.fullmatch(_plain_label(part.splitlines()[-1]))
            for part in previous["title_path"]
        )
        if (
            previous_question
            and linked
            and min(_topic_pages(current, by_id)) == max(_topic_pages(previous, by_id)) + 1
        ):
            merged = _combine_topics(
                [previous, current],
                by_id,
                order,
                evidence={
                    "method": "explicit_previous_question",
                    "statement_unit_id": linked["id"],
                },
            )
            merged.setdefault("continuation_links", []).append(
                {
                    "from_page": max(_topic_pages(previous, by_id)),
                    "to_page": min(_topic_pages(current, by_id)),
                    "from_unit_id": previous["unit_ids"][-1],
                    "to_unit_id": linked["id"],
                    "method": "explicit_previous_question",
                }
            )
            merged["issues"] = [
                i
                for i in merged["issues"]
                if i
                not in {
                    "generic_or_missing_topic_title",
                    "unresolved_previous_question_reference",
                }
            ]
            merged["boundary_state"] = "provisional" if merged["issues"] else "confirmed"
            result[-1] = merged
        else:
            result.append(current)
    return result


def _page_heading_profiles(by_id, order):
    """Recover existing leading heading chains; do not invent labels or alter units."""
    pages = defaultdict(list)
    for unit in sorted(by_id.values(), key=lambda value: order[value["id"]]):
        pages[unit["page"]].append(unit)
    result = {}
    for page, units in pages.items():
        # Parser reading order can put a diagram label before the true page
        # header. Only actual top-of-page positions or bound native prefixes
        # establish the heading chain; body order is not rewritten.
        headings = [
            unit
            for unit in units
            if unit.get("kind") == "title"
            and unit.get("quality") == "usable"
            and _page_heading(unit)
        ]
        if not headings:
            continue
        texts = [unit["text"].strip() for unit in headings]
        chapter = re.sub(r"\s+Examples?\s*$", "", texts[0], flags=re.IGNORECASE)
        example = len(headings) == 1 and chapter != texts[0]
        result[page] = {
            "headings": headings,
            "chain": texts,
            "keys": (
                _chapter_key(texts[0]),
                *(_heading_key(text) for text in texts[1:]),
            ),
            "chapter": _chapter_key(chapter),
            "example": example,
            "leaf_key": _heading_key(texts[-1]),
            "concrete": bool(headings) and _title({"title_path": [texts[-1]]})[1],
        }
    return result


def _same_heading_positions(left, right, *, chapter_only=False):
    pairs = (
        zip(left["headings"][:1], right["headings"][:1])
        if chapter_only
        else zip(left["headings"], right["headings"])
    )
    for a, b in pairs:
        a_box, b_box = _heading_box(a), _heading_box(b)
        if a_box is None or b_box is None:
            if not (_page_heading(a) and _page_heading(b)):
                return False
            continue
        dimensions = range(2) if chapter_only else range(4)
        if any(abs(a_box[i] - b_box[i]) > 0.015 for i in dimensions):
            return False
    return True


def _statement_key(text):
    # Comparison only. Source paragraphs, case, punctuation and code are never rewritten.
    text = re.sub(r"^[\s\uf000-\uf8ff•●◦▪‣*+-]+", "", text)
    text = re.sub(r"^Example(?:\s+\d+)?\s*:\s*", "", text, flags=re.IGNORECASE)
    return " ".join(text.split())


def _structural_continuations(topics, by_id, order):
    """Join adjacent teaching topics using repeated structure or verbatim task evidence."""
    profiles = _page_heading_profiles(by_id, order)
    for page in sorted(profiles):
        left_profile, right_profile = profiles[page], profiles.get(page + 1)
        if right_profile is None:
            continue
        page_topics = {}
        for number in (page, page + 1):
            page_topics[number] = [
                topic
                for topic in topics
                if _has_body([by_id[i] for i in topic["unit_ids"] if by_id[i]["page"] == number])
            ]
        if not page_topics[page] or not page_topics[page + 1]:
            continue
        left, right = page_topics[page][-1], page_topics[page + 1][0]
        if left is right or "dependency_group_multiple_titles" in left["issues"] + right["issues"]:
            continue
        left_units = [by_id[i] for i in left["unit_ids"] if by_id[i]["page"] == page]
        right_units = [by_id[i] for i in right["unit_ids"] if by_id[i]["page"] == page + 1]
        if (
            not left_profile["concrete"]
            or _heading_key(left["title_path"][-1]) != left_profile["leaf_key"]
        ):
            continue
        method, evidence = None, {}
        if (
            right_profile["concrete"]
            and left_profile["keys"] == right_profile["keys"]
            and _heading_key(right["title_path"][-1]) == right_profile["leaf_key"]
            and _same_heading_positions(left_profile, right_profile)
        ):
            method = "repeated_heading_structure"
            evidence = {
                "heading_unit_ids": [
                    u["id"] for u in left_profile["headings"] + right_profile["headings"]
                ]
            }
        elif (
            right_profile["example"]
            and left_profile["chapter"] == right_profile["chapter"]
            and _same_heading_positions(left_profile, right_profile, chapter_only=True)
            and any(u["kind"] == "code" and u["quality"] == "usable" for u in right_units)
        ):
            prose = {"text", "prose", "paragraph", "list"}
            first = next(
                (u for u in right_units if _has_body([u]) and u["quality"] == "usable"),
                None,
            )
            if first is not None and first["kind"] in prose:
                key = _statement_key(first["text"])
                if len(re.findall(r"\b[\w']+\b", key)) >= 12:
                    repeated = next(
                        (
                            u
                            for u in left_units
                            if u["kind"] in prose
                            and u["quality"] == "usable"
                            and _statement_key(u["text"]) == key
                        ),
                        None,
                    )
                    if repeated is not None:
                        method = "repeated_example_statement"
                        evidence = {
                            "statement_unit_ids": [repeated["id"], first["id"]],
                            "comparison": "whitespace_bullet_example_prefix_only",
                        }
        if method is None:
            continue
        start, end = topics.index(left), topics.index(right)
        if start >= end or any(
            _has_body([by_id[i] for i in t["unit_ids"]]) for t in topics[start + 1 : end]
        ):
            continue
        repeated_headings = {
            _chapter_key(unit["text"])
            for unit in left_profile["headings"] + right_profile["headings"]
        }
        if any(
            by_id[identifier]["kind"] == "title"
            and _chapter_key(by_id[identifier]["text"]) not in repeated_headings
            for topic in topics[start + 1 : end]
            for identifier in topic["unit_ids"]
        ):
            # A different heading can introduce an untranslated diagram. Absence
            # of text is not evidence that this intervening topic is decorative.
            continue
        merged = topics[start : end + 1]
        ids = sorted({i for topic in merged for i in topic["unit_ids"]}, key=order.__getitem__)
        left["unit_ids"] = ids
        if len(left["title_path"]) < len(left_profile["chain"]):
            left["title_path"] = list(left_profile["chain"])
        left["continuation_links"] = [
            link for topic in merged for link in topic.get("continuation_links", [])
        ] + [
            {
                "from_page": page,
                "to_page": page + 1,
                "from_unit_id": left_units[-1]["id"],
                "to_unit_id": right_units[0]["id"],
                "method": method,
                "evidence": evidence,
            }
        ]
        left["issues"] = list(
            dict.fromkeys(
                issue
                for topic in merged
                for issue in topic["issues"]
                if issue not in {"continuation_not_explicit", "generic_or_missing_topic_title"}
            )
        )
        left["boundary_state"] = "provisional" if left["issues"] else "confirmed"
        left["id"] = stable_id(
            "topic",
            _scope(by_id[ids[0]]),
            ids,
            left["title_path"],
            left["shared_unit_ids"],
        )
        topics[start : end + 1] = [left]
    return topics


def _mark_implicit_continuations(topics, by_id):
    """Repeated page headers cannot hide adjacent same-subheading body candidates."""
    by_title = defaultdict(lambda: defaultdict(list))
    for topic in topics:
        signature, concrete = _title(topic)
        if not concrete or "dependency_group_multiple_titles" in topic["issues"]:
            continue
        for page in {by_id[i]["page"] for i in topic["unit_ids"]}:
            page_units = [by_id[i] for i in topic["unit_ids"] if by_id[i]["page"] == page]
            if _has_body(page_units):
                by_title[signature][page].append((topic, page_units))
    for pages in by_title.values():
        for page, lefts in pages.items():
            for left, _ in lefts:
                for right, right_units in pages.get(page + 1, []):
                    if left is right or any(_continued(u) for u in right_units):
                        continue
                    _provisional([left, right], "continuation_not_explicit")


def _rule_topics(blocks):
    topics = []
    previous = None
    by_id = {u["id"]: u for block in blocks for u in block["units"]}
    for block in blocks:
        signature, concrete, title_unit, issues = _block_info(block)
        pages = {u["page"] for u in block["units"]}
        info = {"signature": signature, "concrete": concrete, "pages": pages}
        merge = False
        if (
            previous
            and signature == previous["signature"]
            and "dependency_group_multiple_titles" not in issues
            and "dependency_group_multiple_titles" not in topics[-1]["issues"]
        ):
            same_page = len(pages | previous["pages"]) == 1
            continuation = (
                concrete
                and previous["concrete"]
                and min(pages) == max(previous["pages"]) + 1
                and any(_continued(u) for u in block["units"] if u["page"] == min(pages))
            )
            merge = same_page or continuation
            if (
                not merge
                and concrete
                and min(pages) == max(previous["pages"]) + 1
                and _has_body(block["units"])
                and _has_body([by_id[i] for i in topics[-1]["unit_ids"]])
            ):
                issues.append("continuation_not_explicit")
                topics[-1]["boundary_state"] = "provisional"
                if "continuation_not_explicit" not in topics[-1]["issues"]:
                    topics[-1]["issues"].append("continuation_not_explicit")
        if merge:
            target = topics[-1]
            target["unit_ids"].extend(u["id"] for u in block["units"])
            target["issues"] = list(dict.fromkeys(target["issues"] + issues))
            if issues:
                target["boundary_state"] = "provisional"
            previous["pages"].update(pages)
        else:
            topics.append(
                _make_topic(
                    block["units"],
                    title_unit,
                    state="provisional" if issues else "confirmed",
                    issues=issues,
                )
            )
            previous = info
    # Regenerate IDs after merges; always preserve original unit order within a topic.
    order = {u["id"]: i for block in blocks for i, u in zip(block["indices"], block["units"])}
    for topic in topics:
        topic["unit_ids"].sort(key=order.__getitem__)
        topic["id"] = stable_id(
            "topic",
            _scope(blocks[0]["units"][0]),
            topic["unit_ids"],
            topic["title_path"],
            topic["shared_unit_ids"],
        )
    topics = _local_topic_context(topics, by_id, order)
    topics = _question_continuations(topics, by_id, order)
    topics = _named_previous_definitions(topics, by_id, order)
    topics = _structural_continuations(topics, by_id, order)
    _mark_implicit_continuations(topics, by_id)
    return topics


def _model_work(blocks, config):
    """Run rules for the whole document; bound only ambiguous AI neighborhoods."""
    initial = _rule_topics(blocks)
    by_id = {u["id"]: u for block in blocks for u in block["units"]}
    pending = []

    def windows(run):
        ids = {i for topic in run for i in topic["unit_ids"]}
        current = []
        for block in blocks:
            if block["units"][0]["id"] not in ids:
                continue
            candidate = [u for b in current + [block] for u in b["units"]]
            pages = {u["page"] for u in candidate}
            too_large = (
                max(pages) - min(pages) + 1 > config.max_window_pages
                or estimate_boundary_output_tokens(candidate) > config.model_max_output
            )
            if current and too_large:
                yield current
                current = []
            current.append(block)
        if current:
            yield current

    for topic in initial:
        if not _has_body([by_id[i] for i in topic["unit_ids"]]):
            # Header-only nodes remain outside AI input and do not break a nearby
            # body continuation candidate. Final output is restored to source order.
            yield topic, None
            continue
        if topic["boundary_state"] == "provisional":
            pending.append(topic)
            continue
        if pending:
            for window in windows(pending):
                yield None, window
            pending = []
        yield topic, None
    if pending:
        for window in windows(pending):
            yield None, window


def _validate_groups(groups, units, blocks, config):
    """Validation is repeated here for injected planners, independently of the client."""
    by_id = {u["id"]: u for u in units}
    order = {u["id"]: i for i, u in enumerate(units)}
    owner = {}
    if not isinstance(groups, list) or not groups:
        raise ValueError("boundary_invalid_groups")
    block_by_id = {}
    for number, block in enumerate(blocks):
        for unit in block["units"]:
            block_by_id[unit["id"]] = number
    for number, group in enumerate(groups):
        if not isinstance(group, dict) or set(group) != {
            "unit_ids",
            "title_unit_id",
            "shared_unit_ids",
        }:
            raise ValueError("boundary_generated_or_invalid_fields")
        ids, shared = group["unit_ids"], group["shared_unit_ids"]
        if not isinstance(ids, list) or not ids or not isinstance(shared, list):
            raise ValueError("boundary_invalid_groups")
        if not all(isinstance(i, str) and i in by_id for i in ids + shared):
            raise ValueError("boundary_unknown_unit")
        if any(i in owner for i in ids) or len(set(ids)) != len(ids):
            raise ValueError("boundary_duplicate_unit")
        if len(set(shared)) != len(shared) or set(ids).intersection(shared):
            raise ValueError("boundary_duplicate_shared_unit")
        if group["title_unit_id"] not in ids:
            raise ValueError("boundary_invalid_title_reference")
        selected = [by_id[i] for i in ids + shared]
        if len({_scope(u) for u in selected}) != 1:
            raise ValueError("boundary_cross_document")
        pages = {u["page"] for u in selected}
        if max(pages) - min(pages) + 1 > config.max_window_pages:
            raise ValueError("boundary_window_exceeded")
        block_ids = {block_by_id[i] for i in ids}
        for page in pages:
            concrete_titles = {
                _title(by_id[i])[0] for i in ids if by_id[i]["page"] == page and _title(by_id[i])[1]
            }
            if len(concrete_titles) > 1 and len(block_ids) > 1:
                raise ValueError("boundary_specific_subheadings_merged")
        own_pages = sorted({by_id[i]["page"] for i in ids})
        if len(own_pages) > 1 and len(block_ids) > 1:
            titles = {_title(by_id[i])[0] for i in ids}
            if len(titles) != 1 or not all(_title(by_id[i])[1] for i in ids):
                raise ValueError("boundary_cross_page_title_mismatch")
            for left, right in pairwise(own_pages):
                if right != left + 1:
                    raise ValueError("boundary_pages_not_adjacent")
        owner.update({i: number for i in ids})
    if set(owner) != set(by_id):
        raise ValueError("boundary_incomplete_coverage")
    for block in blocks:
        ids = {u["id"] for u in block["units"]}
        if len({owner[i] for i in ids}) != 1:
            raise ValueError("boundary_dependency_group_split")
        for group in groups:
            shared = set(group["shared_unit_ids"])
            if shared.intersection(ids) and not ids.issubset(shared):
                raise ValueError("boundary_shared_dependency_group_split")
    topics = []
    for group in sorted(groups, key=lambda group: min(order[i] for i in group["unit_ids"])):
        ids = sorted(group["unit_ids"], key=order.__getitem__)
        title = by_id[group["title_unit_id"]]
        missing_title = not title.get("title_path")
        topic = _make_topic(
            [by_id[i] for i in ids],
            title,
            state="provisional" if missing_title else "confirmed",
            shared=sorted(group["shared_unit_ids"], key=order.__getitem__),
            issues=["topic_title_unavailable"] if missing_title else [],
        )
        pages = sorted({by_id[i]["page"] for i in ids})
        links = [
            {
                "from_unit_id": next(i for i in reversed(ids) if by_id[i]["page"] == left),
                "to_unit_id": next(i for i in ids if by_id[i]["page"] == right),
                "from_page": left,
                "to_page": right,
                "method": "model",
            }
            for left, right in pairwise(pages)
            if right == left + 1
        ]
        if links:
            topic["continuation_links"] = links
        topics.append(topic)
    return topics


def _restore_rule_topics(blocks, fragments, planned_ids):
    """Restore wholly unplanned rule topics without overwriting any valid AI result."""
    restored, remaining = [], list(fragments)
    for topic in _rule_topics(blocks):
        ids = set(topic["unit_ids"])
        if ids.intersection(planned_ids):
            continue
        parts = [part for part in remaining if ids.intersection(part["unit_ids"])]
        if any(set(part["unit_ids"]) - ids for part in parts):
            continue
        if {identifier for part in parts for identifier in part["unit_ids"]} != ids:
            continue
        for part in parts:
            if part["boundary_state"] == "provisional":
                topic["boundary_state"] = "provisional"
            topic["issues"] = list(dict.fromkeys(topic["issues"] + part["issues"]))
        replaced = {part["id"] for part in parts}
        remaining = [part for part in remaining if part["id"] not in replaced]
        restored.append(topic)
    return restored + remaining


def _apply_adjudications(topics, units, entries, issues):
    """Apply inspected source-bound groupings without freezing an obsolete ID list."""
    by_id = {u["id"]: u for u in units}
    order = {u["id"]: index for index, u in enumerate(units)}
    source = units[0]["source"]
    source_shas = {
        r.get("source_sha256")
        for u in units
        for r in u.get("source_refs", [])
        if r.get("source_sha256")
    }

    def normalize(text):
        return " ".join(text.split())

    for entry in entries:
        if entry.get("source") != source:
            continue
        pages = set(entry.get("pages", []))
        if not pages.intersection(u["page"] for u in units):
            continue
        matching = [t for t in topics if _topic_pages(t, by_id).intersection(pages)]
        if entry.get("scope") == "topics":
            names = {normalize(name) for name in entry.get("match_titles", [])}
            matching = [
                t for t in matching if t["title_path"] and normalize(t["title_path"][-1]) in names
            ]
        evidence_ok = bool(entry.get("evidence"))
        evidence_units = []
        for proof in entry.get("evidence", []):
            page_units = [
                u for u in units if u["page"] == proof.get("page") and u["quality"] == "usable"
            ]
            quote = normalize(proof.get("quote", ""))
            if not quote or quote not in normalize("\n".join(u["text"] for u in page_units)):
                evidence_ok = False
            evidence_units.extend(
                u["id"] for u in page_units if quote and quote in normalize(u["text"])
            )
        title = entry.get("title", {})
        title_units = [
            u
            for u in units
            if u["page"] == title.get("page")
            and u["quality"] == "usable"
            and normalize(u["text"]) == normalize(title.get("text", ""))
        ]
        title_units.sort(key=lambda u: (u["kind"] != "title", order[u["id"]]))
        if (
            source_shas != {entry.get("source_sha256")}
            or not evidence_ok
            or not title_units
            or not matching
            or any(_topic_pages(t, by_id) - pages for t in matching)
            or {p for t in matching for p in _topic_pages(t, by_id)} != pages
        ):
            issues.append(
                {
                    "kind": "stale_topic_adjudication",
                    "source": source,
                    "adjudication_id": entry.get("id"),
                    "pages": sorted(pages),
                }
            )
            continue
        merged = _combine_topics(
            matching, by_id, order, title_path=[title_units[0]["text"].strip()]
        )
        resolved = {
            "generic_or_missing_topic_title",
            "continuation_not_explicit",
            "ambiguous_topic_boundary",
            "boundary_plan_unresolved",
            "topic_title_unavailable",
            "dependency_group_multiple_titles",
        }
        previous_issues = list(merged["issues"])
        merged["issues"] = [i for i in merged["issues"] if i not in resolved]
        merged["boundary_state"] = "provisional" if merged["issues"] else "confirmed"
        merged.setdefault("boundary_evidence", []).append(
            {
                "method": "source_bound_content_adjudication",
                "adjudication_id": entry["id"],
                "reason": entry["reason"],
                "evidence_unit_ids": list(dict.fromkeys(evidence_units)),
                "title_unit_id": title_units[0]["id"],
                "resolved_boundary_flags": [i for i in previous_issues if i in resolved],
            }
        )
        if len(pages) > 1:
            merged.setdefault("continuation_links", []).extend(
                {
                    "from_page": left,
                    "to_page": right,
                    "from_unit_id": next(
                        i for i in reversed(merged["unit_ids"]) if by_id[i]["page"] == left
                    ),
                    "to_unit_id": next(i for i in merged["unit_ids"] if by_id[i]["page"] == right),
                    "method": "source_bound_content_adjudication",
                    "adjudication_id": entry["id"],
                }
                for left, right in pairwise(sorted(pages))
            )
        replaced = {t["id"] for t in matching}
        topics = [t for t in topics if t["id"] not in replaced] + [merged]
        issues.append(
            {
                "kind": "topic_adjudication_applied",
                "source": source,
                "adjudication_id": entry["id"],
                "pages": sorted(pages),
            }
        )
    return topics


def plan_topics(
    units: list[dict], config: ChunkConfig, boundary_planner=None, *, adjudications=None
) -> dict:
    """Plan topics without mutating units; rejected model plans retain all source IDs."""
    config.validate()
    if adjudications is None:
        path = Path(__file__).with_name("chunk_topic_adjudications.json")
        adjudications = json.loads(path.read_text())["adjudications"] if path.exists() else []
    if len({u["id"] for u in units}) != len(units):
        raise ImportProblem("duplicate_chunk_unit_id")
    documents = defaultdict(list)
    for unit in units:
        documents[_scope(unit)].append(unit)
    topics, issues = [], []
    counts = {
        "kind": "boundary_planning_summary",
        "candidate_windows": 0,
        "model_attempted_windows": 0,
        "model_resolved_windows": 0,
        "deferred_windows": 0,
        "failed_windows": 0,
    }
    dependencies = defaultdict(set)
    for unit in units:
        if unit.get("dependency_group"):
            dependencies[unit["dependency_group"]].add(_scope(unit))
    for dependency, scopes in dependencies.items():
        if len(scopes) > 1:
            issues.append({"kind": "dependency_group_cross_document", "group": dependency})
    for document_units in documents.values():
        blocks = _blocks(document_units)
        document_rules = _rule_topics(blocks)
        document_start = len(topics)
        planned_ids = set()
        for confirmed, window in _model_work(blocks, config):
            if confirmed is not None:
                topics.append(confirmed)
                continue
            # A narrow model window may omit a chapter or an intervening heading.
            # Re-running boundary rules on that window can invent a continuation.
            # Preserve the full-document plan and only fragment at window limits.
            window_ids = {u["id"] for block in window for u in block["units"]}
            fallback = []
            for original in document_rules:
                selected_ids = [i for i in original["unit_ids"] if i in window_ids]
                if not selected_ids:
                    continue
                fragment = deepcopy(original)
                fragment["unit_ids"] = selected_ids
                fragment["shared_unit_ids"] = [
                    i for i in original["shared_unit_ids"] if i in window_ids
                ]
                fragment["id"] = stable_id("topic_fragment", original["id"], selected_ids)
                fallback.append(fragment)
            fallback = _provisional(fallback, "ambiguous_topic_boundary")
            counts["candidate_windows"] += 1
            selected = sorted(
                (pair for block in window for pair in zip(block["indices"], block["units"])),
                key=lambda pair: pair[0],
            )
            window_units = [u for _, u in selected]
            pages = {u["page"] for u in window_units}
            detail = {"source": window_units[0]["source"], "pages": sorted(pages)}
            if max(pages) - min(pages) + 1 > config.max_window_pages:
                counts["deferred_windows"] += 1
                issues.append({"kind": "dependency_group_exceeds_window", **detail})
                topics.extend(fallback)
                continue
            if estimate_boundary_output_tokens(window_units) > config.model_max_output:
                counts["deferred_windows"] += 1
                issues.append({"kind": "boundary_output_capacity_insufficient", **detail})
                topics.extend(fallback)
                continue
            if boundary_planner is None:
                counts["deferred_windows"] += 1
                issues.append({"kind": "boundary_planner_unavailable", **detail})
                topics.extend(fallback)
                continue
            counts["model_attempted_windows"] += 1
            try:
                call = getattr(boundary_planner, "plan", boundary_planner)
                result = call(deepcopy(window_units))
                if result.get("status") not in {"planned", "cached"}:
                    counts[
                        "deferred_windows"
                        if result.get("status") == "deferred"
                        else "failed_windows"
                    ] += 1
                    issues.append(
                        {
                            "kind": "boundary_plan_deferred"
                            if result.get("status") == "deferred"
                            else "boundary_plan_failed",
                            "reasons": result.get("issues", []),
                            **detail,
                        }
                    )
                    topics.extend(_provisional(fallback, "boundary_plan_unresolved"))
                    continue
                validated = _validate_groups(result["groups"], window_units, window, config)
                topics.extend(validated)
                planned_ids.update(unit["id"] for unit in window_units)
                counts["model_resolved_windows"] += 1
            except ValueError as error:
                counts["failed_windows"] += 1
                # Validation codes contain no model-generated content or credentials.
                allowed = {
                    "boundary_invalid_groups",
                    "boundary_generated_or_invalid_fields",
                    "boundary_unknown_unit",
                    "boundary_duplicate_unit",
                    "boundary_duplicate_shared_unit",
                    "boundary_invalid_title_reference",
                    "boundary_cross_document",
                    "boundary_window_exceeded",
                    "boundary_specific_subheadings_merged",
                    "boundary_cross_page_title_mismatch",
                    "boundary_pages_not_adjacent",
                    "boundary_incomplete_coverage",
                    "boundary_dependency_group_split",
                    "boundary_shared_dependency_group_split",
                }
                reason = str(error) if str(error) in allowed else "boundary_invalid_plan"
                issues.append({"kind": "boundary_plan_rejected", "reason": reason, **detail})
                topics.extend(_provisional(fallback, "boundary_plan_rejected"))
            except Exception:  # noqa: BLE001 - an optional planner cannot lose source units.
                counts["failed_windows"] += 1
                issues.append({"kind": "boundary_plan_failed", **detail})
                topics.extend(_provisional(fallback, "boundary_plan_failed"))
        topics[document_start:] = _restore_rule_topics(blocks, topics[document_start:], planned_ids)
        topics[document_start:] = _apply_adjudications(
            topics[document_start:], document_units, adjudications, issues
        )
    order = {unit["id"]: index for index, unit in enumerate(units)}
    topics.sort(key=lambda topic: min(order[i] for i in topic["unit_ids"]))
    issues.append(counts)
    return {"topics": topics, "issues": issues}
