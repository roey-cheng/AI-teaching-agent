"""Merge source-scoped chunk patches without rebuilding unaffected documents."""

from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from .chunk_pipeline import _code_version, _distribution, _jsonl
from .chunk_resolve import ParentResolver
from .chunk_schema import stable_id
from .common import ImportProblem, atomic_json, atomic_text, digest_file, read_json, safe_source


def _records(bundle, name, manifest):
    path = safe_source(bundle, name + ".jsonl")
    if digest_file(path) != manifest["file_hashes"][name + ".jsonl"]:
        raise ImportProblem("incremental_chunk_file_hash_mismatch")
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _group(bundle, manifest):
    values = {
        name: _records(bundle, name, manifest)
        for name in ("units", "topics", "parents", "children", "issues", "coverage")
    }
    unit_sources = {row["id"]: row["source"] for row in values["units"]}
    grouped = {name: {} for name in values}
    for name, rows in values.items():
        for row in rows:
            if name == "topics":
                identifiers = row.get("unit_ids", []) + row.get("shared_unit_ids", [])
                sources = {unit_sources[i] for i in identifiers if i in unit_sources}
                if len(sources) != 1:
                    raise ImportProblem("incremental_topic_source_ambiguous")
                source = sources.pop()
            else:
                source = row.get("source")
            if not isinstance(source, str) or not source:
                raise ImportProblem("incremental_record_source_missing")
            grouped[name].setdefault(source, []).append(row)
    return grouped


def _summary(records, source_rows):
    units, topics = records["units"], records["topics"]
    parents, children = records["parents"], records["children"]
    unit_by_id = {unit["id"]: unit for unit in units}
    all_pages = {
        (row["source"], page) for row in source_rows for page in range(1, row["page_count"] + 1)
    }
    gaps = {(u["source"], u["page"]) for u in units if u["quality"] in {"pending", "uncertain"}}
    uncertain = {(u["source"], u["page"]) for u in units if u["quality"] == "uncertain"}
    pending = {(u["source"], u["page"]) for u in units if u["quality"] == "pending"}
    provisional = {
        (unit_by_id[i]["source"], unit_by_id[i]["page"])
        for topic in topics
        if topic["boundary_state"] != "confirmed"
        for i in topic["unit_ids"]
    }
    generated = {
        (u["source"], u["page"]) for u in units if u["quality"] == "usable" and u["text"].strip()
    }
    formats = Counter(row["format"] for row in source_rows)
    return {
        "documents": len(source_rows),
        "pdf_documents": formats["pdf"],
        "pptx_documents": formats["pptx"],
        "pages": len(all_pages),
        "supplemented_pages": len(
            {
                (u["source"], u["page"])
                for u in units
                if any(ref.get("supplement_id") for ref in u["source_refs"])
            }
        ),
        "element_transcription_pages": len(
            {
                (u["source"], u["page"])
                for u in units
                if any(ref.get("field") == "element_transcription" for ref in u["source_refs"])
            }
        ),
        "pages_with_usable_content": len(generated),
        "pages_with_content_gaps": len(gaps),
        "pages_with_uncertain_text": len(uncertain),
        "pages_with_pending_structure": len(pending),
        "pages_with_provisional_grouping": len(provisional),
        "pages_without_usable_content": len(all_pages - generated),
        "units_by_quality": dict(Counter(u["quality"] for u in units)),
        "topics": len(topics),
        "cross_page_topics": sum(
            len({unit_by_id[i]["page"] for i in topic["unit_ids"]}) > 1 for topic in topics
        ),
        "provisional_topics": sum(t["boundary_state"] != "confirmed" for t in topics),
        "parents": len(parents),
        "cross_page_parents": sum(
            len({ref["page"] for ref in parent["source_refs"]}) > 1 for parent in parents
        ),
        "partial_parents": sum(parent["partial"] for parent in parents),
        "children": len(children),
        "eligible_children": sum(child["eligible"] for child in children),
        "oversize_children": sum(child["oversize"] for child in children),
        "parent_tokens": _distribution([p["token_count"] for p in parents]),
        "child_tokens": _distribution([c["token_count"] for c in children if c["eligible"]]),
        "issues_by_kind": dict(
            Counter(i.get("kind", i.get("code", "unspecified")) for i in records["issues"])
        ),
    }


def merge_chunk_patches(*, base: Path, patches: list[Path], phase1: Path, output: Path):
    """Replace only sources present in patch bundles and preserve all other records."""
    base, phase1, output = Path(base), Path(phase1), Path(output).absolute()
    if output.exists():
        return {**ParentResolver(output).manifest, "reused": True}
    base_resolver = ParentResolver(base)
    base_manifest = base_resolver.manifest
    grouped = _group(base, base_manifest)
    source_meta = {row["source"]: row for row in base_manifest["sources"]}
    input_sha = dict(base_manifest["input_sha256"])
    replaced, bindings = set(), []
    for patch in map(Path, patches):
        resolver = ParentResolver(patch)
        manifest = resolver.manifest
        if (
            manifest["config"] != base_manifest["config"]
            or manifest["tokenizer"]["fingerprint"] != base_manifest["tokenizer"]["fingerprint"]
        ):
            raise ImportProblem("incremental_patch_policy_mismatch")
        sources = {row["source"] for row in manifest["sources"]}
        if not sources or replaced & sources:
            raise ImportProblem("incremental_patch_sources_overlap")
        patch_grouped = _group(patch, manifest)
        for name in grouped:
            for source in sources:
                grouped[name][source] = patch_grouped[name].get(source, [])
        source_meta.update({row["source"]: row for row in manifest["sources"]})
        for label, sha in manifest["input_sha256"].items():
            if label in input_sha and input_sha[label] != sha:
                raise ImportProblem("incremental_patch_input_conflict")
            input_sha[label] = sha
        replaced.update(sources)
        bindings.append(
            {
                "snapshot_id": resolver.snapshot_id,
                "manifest_sha256": digest_file(patch / "manifest.json"),
                "sources": sorted(sources),
            }
        )
    records = {
        name: [row for source in sorted(rows) for row in rows[source]]
        for name, rows in grouped.items()
    }
    parsed = read_json(phase1 / "manifest.json")
    source_rows = [row for row in parsed["files"] if row["source"] in source_meta]
    if {row["source"] for row in source_rows} != set(source_meta):
        raise ImportProblem("incremental_source_manifest_incomplete")
    code = _code_version()
    plan_version = stable_id("plan", records["topics"])
    snapshot_id = stable_id(
        "snapshot-incremental",
        base_resolver.snapshot_id,
        bindings,
        plan_version,
        code,
    )
    for name in ("parents", "children"):
        for record in records[name]:
            record["snapshot_id"] = snapshot_id
    summary = _summary(records, source_rows)
    manifest = {
        **{
            key: base_manifest[key]
            for key in ("schema_version", "policy_version", "config", "tokenizer")
        },
        "snapshot_id": snapshot_id,
        "code_sha256": code,
        "plan_version": plan_version,
        "input_sha256": input_sha,
        "sources": [source_meta[name] for name in sorted(source_meta)],
        "deferred_sources": [],
        "summary": summary,
        "publishable": False,
        "review_state_changed": False,
        "inputs_unchanged": True,
        "incremental_update": {
            "base_snapshot_id": base_resolver.snapshot_id,
            "replaced_sources": sorted(replaced),
            "patches": bindings,
        },
        "boundary_usage": base_manifest["boundary_usage"],
        "boundary_pricing": base_manifest.get("boundary_pricing"),
        "file_hashes": {},
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".chunk-incremental-", dir=output.parent))
    try:
        tokenizer = base_manifest["tokenizer"]["path"]
        target = safe_source(stage, tokenizer)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(safe_source(base, tokenizer), target)
        for name, rows in records.items():
            _jsonl(stage / (name + ".jsonl"), rows)
        atomic_text(
            stage / "report.md",
            "# 增量父子切片报告\n\n"
            + json.dumps(
                {
                    "snapshot_id": snapshot_id,
                    "summary": summary,
                    "replaced_sources": sorted(replaced),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        manifest["file_hashes"] = {
            path.relative_to(stage).as_posix(): digest_file(path)
            for path in sorted(stage.rglob("*"))
            if path.is_file()
        }
        atomic_json(stage / "manifest.json", manifest)
        ParentResolver(stage)
        stage.rename(output)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return manifest
