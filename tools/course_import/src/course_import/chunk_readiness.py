"""Strict, source-bound readiness audit and offline embedding input export.

This module neither embeds text nor changes extraction/review records. A safe
subset can be exported while the whole corpus remains explicitly blocked.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import Path

from .chunk_resolve import ParentResolver
from .chunk_schema import context_prefix
from .chunk_split import _child_body, _piece
from .common import (
    ImportProblem,
    atomic_json,
    atomic_text,
    digest_file,
    read_json,
    safe_source,
)

POLICY = "embedding-readiness-v1"
NON_BODY = {"title", "heading", "page_header", "page_footer", "page_number"}
BLOCKING_ISSUES = {
    "insufficient_code_context",
    "unclosed_code_fence",
    "missing_dependency",
    "unresolved_content_conflict",
    "unknown_topic_unit",
}


def _records(bundle, name, manifest):
    if name not in manifest["file_hashes"]:
        raise ImportProblem("readiness_missing_audit_file")
    records = [json.loads(line) for line in safe_source(bundle, name).read_text().splitlines()]
    values = {item["id"]: item for item in records}
    if len(values) != len(records):
        raise ImportProblem("readiness_duplicate_record")
    return values


def _sources(manifest, source_root):
    rows = manifest.get("sources", [])
    sources = {row["source"]: row for row in rows}
    if not sources or len(sources) != len(rows):
        raise ImportProblem("readiness_invalid_sources")
    for name, row in sources.items():
        sha = row.get("source_sha256", "")
        if len(sha) != 64 or not row.get("document_revision"):
            raise ImportProblem("readiness_invalid_sources")
        if source_root is not None and digest_file(safe_source(Path(source_root), name)) != sha:
            raise ImportProblem("readiness_source_hash_mismatch")
    return sources


def _validate_refs(record, sources):
    source = sources.get(record["source"])
    if source is None or record["document_revision"] != source["document_revision"]:
        raise ImportProblem("readiness_source_revision_mismatch")
    refs = record.get("source_refs", [])
    if not refs:
        raise ImportProblem("readiness_missing_provenance")
    for ref in refs:
        if (
            ref.get("source") != record["source"]
            or ref.get("source_sha256") != source["source_sha256"]
            or type(ref.get("page")) is not int
            or ref["page"] < 1
            or not (
                ref.get("element_id")
                or ref.get("supplement_id")
                or ref.get("field") == "native_text"
            )
        ):
            raise ImportProblem("readiness_invalid_provenance")


def _pieces(record, units):
    pieces = []
    ids = record.get("unit_ids", [])
    if not ids or len(ids) != len(set(ids)):
        raise ImportProblem("readiness_invalid_unit_assignment")
    for span in record.get("spans", []):
        uid = span.get("unit_id")
        if uid not in ids or uid not in units:
            raise ImportProblem("readiness_unknown_span_unit")
        unit = units[uid]
        if any(
            unit[field] != record[field] for field in ("source", "document_id", "document_revision")
        ):
            raise ImportProblem("readiness_cross_source_span")
        if span.get("coordinate_space") == "unit.text":
            start, end = span.get("char_start"), span.get("char_end")
            if (
                type(start) is not int
                or type(end) is not int
                or not 0 <= start <= end <= len(unit["text"])
            ):
                raise ImportProblem("readiness_invalid_character_span")
            pieces.append(_piece(unit, start, end))
        elif span.get("coordinate_space") == "source_table_rows":
            table = unit.get("table", {})
            row_base = next(
                (
                    r["table_row_start"]
                    for r in unit["source_refs"]
                    if isinstance(r.get("table_row_start"), int)
                ),
                1,
            )
            start, end = span.get("table_row_start"), span.get("table_row_end")
            if (
                type(start) is not int
                or type(end) is not int
                or not row_base <= start <= end < row_base + len(table.get("rows", []))
                or not span.get("header_repeated")
                or not table.get("headers")
            ):
                raise ImportProblem("readiness_invalid_table_span")
            pieces.append(_piece(unit, start - row_base, end - row_base + 1, table=True))
        else:
            raise ImportProblem("readiness_unknown_coordinate_space")
    if {piece["unit"]["id"] for piece in pieces} != set(ids):
        raise ImportProblem("readiness_missing_unit_span")
    return pieces


def _integrity(resolver, units, topics, sources):
    covered = defaultdict(list)
    primary = Counter(uid for topic in topics.values() for uid in topic["unit_ids"])
    if set(primary) != set(units) or any(count != 1 for count in primary.values()):
        raise ImportProblem("readiness_topic_coverage_invalid")
    for unit in units.values():
        _validate_refs(unit, sources)
    for parent in resolver.parents.values():
        _validate_refs(parent, sources)
        topic_ids = parent.get("merged_topic_ids", [parent["topic_id"]])
        if parent["topic_id"] not in topic_ids or any(t not in topics for t in topic_ids):
            raise ImportProblem("readiness_unknown_parent_topic")
        allowed = {
            u
            for t in topic_ids
            for u in topics[t]["unit_ids"] + topics[t].get("shared_unit_ids", [])
        }
        if not set(parent["unit_ids"]) <= allowed:
            raise ImportProblem("readiness_parent_topic_mismatch")
        parts = _pieces(parent, units)
        body = "\n\n".join(p["body"] for p in parts if p["unit"]["quality"] == "usable")
        if parent["text"] != context_prefix(parent["source"], parent["title_path"]) + body:
            raise ImportProblem("readiness_parent_body_mismatch")
        for part in parts:
            covered[part["unit"]["id"]].append((part["start"], part["end"], part["table"]))
    if set(covered) != set(units):
        raise ImportProblem("readiness_orphan_units")
    for uid, intervals in covered.items():
        unit = units[uid]
        end = 0
        is_table = intervals[0][2]
        for start, stop, table in sorted(intervals):
            if table != is_table or start > end:
                raise ImportProblem("readiness_source_span_gap")
            end = max(end, stop)
        expected = len(unit["table"]["rows"]) if is_table else len(unit["text"])
        if end != expected:
            raise ImportProblem("readiness_source_span_gap")
    for child in resolver.children.values():
        _validate_refs(child, sources)
        parent = resolver.parents[child["parent_id"]]
        if not set(child["unit_ids"]) <= set(parent["unit_ids"]):
            raise ImportProblem("readiness_child_parent_units_mismatch")
        parts = _pieces(child, units)
        body = _child_body(parts)
        if (
            child.get("body_text") != body
            or child["text"] != context_prefix(child["source"], child["title_path"]) + body
        ):
            raise ImportProblem("readiness_child_body_mismatch")
        if child.get("eligible") and any(
            part["unit"]["kind"] in {"code", "output", "diagram", "question"}
            and (part["start"] != 0 or part["end"] != len(part["unit"]["text"]))
            for part in parts
        ):
            raise ImportProblem("readiness_atomic_content_truncated")


def assess_readiness(bundle: Path, source_root: Path | None = None, *, count_tokens=None):
    """Audit the entire corpus; ``embedding_ready`` never means just a safe subset."""
    bundle = Path(bundle)
    resolver = ParentResolver(bundle, count_tokens=count_tokens)
    manifest = resolver.manifest
    sources = _sources(manifest, source_root)
    units = _records(bundle, "units.jsonl", manifest)
    topics = _records(bundle, "topics.jsonl", manifest)
    _integrity(resolver, units, topics, sources)
    dependencies = defaultdict(set)
    for unit in units.values():
        if unit.get("dependency_group") and unit["quality"] != "excluded":
            dependencies[(unit["document_id"], unit["dependency_group"])].add(unit["id"])
    ready_children, ready_parents, quarantine, intentional = [], [], [], []
    for parent in resolver.parents.values():
        members = [units[i] for i in parent["unit_ids"]]
        teaching = [u for u in members if u["quality"] != "excluded" and u["kind"] not in NON_BODY]
        if not teaching:
            intentional.append(
                {
                    "parent_id": parent["id"],
                    "reason": "only_headings_or_explicitly_excluded",
                    "unit_ids": parent["unit_ids"],
                }
            )
            continue
        reasons = set()
        for tid in parent.get("merged_topic_ids", [parent["topic_id"]]):
            if topics[tid].get("boundary_state") != "confirmed":
                reasons.add("provisional_topic_boundary")
        if parent.get("quality") != "usable":
            reasons.add("unusable_parent")
        if parent.get("oversize") or parent["token_count"] > resolver.config.parent_max:
            reasons.add("oversize_parent")
        if parent.get("partial") and not parent.get("gaps"):
            reasons.add("partial_parent_without_gap_evidence")
        for gap in parent.get("gaps", []):
            if gap.get("quality") != "excluded":
                reasons.add("unresolved_parent_gap")
        for unit in members:
            if unit["quality"] in {"pending", "uncertain"}:
                reasons.add("unresolved_" + unit["quality"] + "_unit")
            if unit["quality"] != "excluded":
                reasons.update(BLOCKING_ISSUES.intersection(unit.get("issues", [])))
                if unit.get("dependency_group") and not dependencies[
                    (unit["document_id"], unit["dependency_group"])
                ] <= set(parent["unit_ids"]):
                    reasons.add("incomplete_strong_dependency")
        children = [resolver.children[i] for i in parent["child_ids"]]
        candidates = []
        for child in children:
            body_units = [units[i] for i in child["unit_ids"] if units[i]["kind"] not in NON_BODY]
            if not any(u["quality"] != "excluded" for u in body_units):
                continue
            if (
                not child.get("eligible")
                or child.get("quality") != "usable"
                or not child.get("body_text", "").strip()
                or child.get("oversize")
                or child["token_count"] > resolver.config.child_max
            ):
                reasons.add("unusable_teaching_child")
            else:
                candidates.append(child["id"])
        if not candidates:
            reasons.add("no_indexable_teaching_children")
        if reasons:
            quarantine.append(
                {
                    "parent_id": parent["id"],
                    "source": parent["source"],
                    "pages": sorted({u["page"] for u in members}),
                    "child_ids": parent["child_ids"],
                    "reasons": sorted(reasons),
                }
            )
        else:
            ready_parents.append(parent["id"])
            ready_children.extend(candidates)
    duplicates = defaultdict(list)
    for cid in ready_children:
        child = resolver.children[cid]
        duplicates[(child["source"], child["body_text"])].append(cid)
    global_blockers = [] if source_root is not None else ["source_files_not_reverified"]
    ready = bool(ready_children) and not quarantine and not global_blockers
    summary = {
        "source_documents": len(sources),
        "source_pages": len({(u["source"], u["page"]) for u in units.values()}),
        "total_parents": len(resolver.parents),
        "total_children": len(resolver.children),
        "ready_parents": len(ready_parents),
        "ready_children": len(ready_children),
        "quarantined_parents": len(quarantine),
        "quarantined_pages": len({(p["source"], page) for p in quarantine for page in p["pages"]}),
        "intentional_non_indexable_parents": len(intentional),
        "blocking_reasons": dict(Counter(reason for p in quarantine for reason in p["reasons"])),
    }
    return {
        "policy_version": POLICY,
        "snapshot_id": resolver.snapshot_id,
        "source_manifest_sha256": digest_file(bundle / "manifest.json"),
        "embedding_ready": ready,
        "status": "embedding_ready"
        if ready
        else "ready_subset"
        if ready_children and not global_blockers
        else "blocked",
        "global_blockers": global_blockers,
        "source_files_reverified": source_root is not None,
        "embeddings_generated": False,
        "published": False,
        "summary": summary,
        "ready_parent_ids": ready_parents,
        "ready_child_ids": ready_children,
        "quarantine": quarantine,
        "intentional_non_indexable": intentional,
        "duplicate_body_groups_with_bound_sources": [
            ids for ids in duplicates.values() if len(ids) > 1
        ],
        "checks": {
            "bundle_hashes": True,
            "source_bindings": True,
            "parent_child_mapping": True,
            "body_matches_canonical_spans": True,
            "all_units_accounted_for": True,
            "token_limits_enforced": True,
            "no_atomic_content_truncation": True,
        },
    }


def export_embedding_inputs(
    bundle: Path, output: Path, source_root: Path | None = None, *, count_tokens=None
):
    """Write a separate immutable input package; quarantine never enters children.jsonl."""
    bundle, output = Path(bundle), Path(output).absolute()
    if output.resolve().is_relative_to(bundle.resolve()) or bundle.resolve().is_relative_to(
        output.resolve()
    ):
        raise ImportProblem("readiness_output_must_be_separate")
    if any(path.is_symlink() for path in (output, *output.parents)):
        raise ImportProblem("readiness_symlink_output")
    report = assess_readiness(bundle, source_root, count_tokens=count_tokens)
    if report["global_blockers"]:
        raise ImportProblem("readiness_sources_must_be_reverified_before_export")
    if output.exists():
        existing = ParentResolver(output, count_tokens=count_tokens)
        saved = read_json(output / "readiness.json")
        if saved != report or existing.snapshot_id != report["snapshot_id"]:
            raise ImportProblem("readiness_output_has_different_snapshot")
        return {**report, "reused": True}
    resolver = ParentResolver(bundle, count_tokens=count_tokens)
    selected = set(report["ready_child_ids"])
    parents = []
    for pid in report["ready_parent_ids"]:
        parent = deepcopy(resolver.parents[pid])
        parent["child_ids"] = [cid for cid in parent["child_ids"] if cid in selected]
        parents.append(parent)
    children = [resolver.children[cid] for cid in report["ready_child_ids"]]
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".embedding-inputs-", dir=output.parent))
    try:
        for name, records in (
            ("parents.jsonl", parents),
            ("children.jsonl", children),
            ("quarantine.jsonl", report["quarantine"]),
        ):
            atomic_text(
                stage / name,
                "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records),
            )
        atomic_json(stage / "readiness.json", report)
        tokenizer = resolver.manifest["tokenizer"]
        relative = tokenizer["path"]
        target = safe_source(stage, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(safe_source(bundle, relative), target)
        manifest = {
            "schema_version": 1,
            "artifact_type": "embedding_inputs",
            "snapshot_id": resolver.snapshot_id,
            "source_manifest_sha256": report["source_manifest_sha256"],
            "config": resolver.manifest["config"],
            "sources": resolver.manifest["sources"],
            "tokenizer": tokenizer,
            "embedding_ready": report["embedding_ready"],
            "publishable": False,
            "file_hashes": {
                p.relative_to(stage).as_posix(): digest_file(p)
                for p in sorted(stage.rglob("*"))
                if p.is_file()
            },
        }
        atomic_json(stage / "manifest.json", manifest)
        ParentResolver(stage, count_tokens=count_tokens)
        if digest_file(bundle / "manifest.json") != report["source_manifest_sha256"]:
            raise ImportProblem("readiness_input_changed_during_export")
        stage.rename(output)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return {**report, "reused": False}
