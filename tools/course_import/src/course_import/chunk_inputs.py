"""Read-only, hash-bound adapters for the existing extraction and review files."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

from .chunk_schema import stable_id
from .common import ImportProblem, Limits, digest_file, read_json, safe_source
from .gap_repair import _load_document
from .pipeline import cache_key, valid_cache


class InputSnapshot:
    def __init__(self):
        self.files: dict[Path, str] = {}
        self.labels: dict[str, str] = {}

    def track(self, path: Path, label: str) -> str:
        sha = digest_file(path)
        if path in self.files and self.files[path] != sha:
            raise ImportProblem("chunk_input_changed")
        self.files[path] = sha
        self.labels[label] = sha
        return sha

    def read(self, path: Path, label: str):
        self.track(path, label)
        value = read_json(path)
        if digest_file(path) != self.files[path]:
            raise ImportProblem("chunk_input_changed")
        return value

    def verify(self):
        if any(digest_file(path) != sha for path, sha in self.files.items()):
            raise ImportProblem("chunk_input_changed")


def effective_review(doc_id, row, document, result_sha, decisions, progress, legacy_bound):
    """Element > same-asset > page; never apply an unbound legacy decision."""
    mapped, issues = {}, []
    for page in document["pages"]:
        page_key = f"{doc_id}/p{page['number']}/page"
        layers = {page_key: decisions.get(page_key)}
        for element in page["elements"]:
            key = f"{doc_id}/p{page['number']}/element/{element['id']}"
            layers[key] = decisions.get(key)
            if asset := element.get("asset"):
                key = f"asset/{asset['sha256']}"
                layers[key] = decisions.get(key)
        if not any(value is not None for value in layers.values()):
            continue
        signature = hashlib.sha256(
            json.dumps(layers, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        binding = {
            "source_sha256": row["sha256"],
            "object": row["object"],
            "result_sha256": result_sha,
            "decision_signature": signature,
        }
        bound = progress.get(page_key, {}).get("binding") == binding
        if not (bound or legacy_bound):
            issues.append(
                {
                    "kind": "stale_or_unbound_review",
                    "source": row["source"],
                    "page": page["number"],
                    "decision_keys": [k for k, v in layers.items() if v],
                }
            )
            continue
        selected = {}
        proof = "page_binding" if bound else "preserved_input_snapshot"
        if decision := decisions.get(page_key):
            selected["__page__"] = {**decision, "binding_proof": proof}
        for element in page["elements"]:
            keys = [f"{doc_id}/p{page['number']}/element/{element['id']}"]
            if asset := element.get("asset"):
                keys.append(f"asset/{asset['sha256']}")
            # Do not copy page decisions to every element: keep their scope explicit.
            for key in keys:
                if decision := decisions.get(key):
                    selected[element["id"]] = {**decision, "binding_proof": proof}
                    break
        mapped[str(page["number"])] = selected
    return mapped, issues


def load_inputs(
    source: Path,
    parsed: Path,
    audit: Path,
    repaired: Path,
    *,
    include: list[str] | None = None,
    preservation: Path | None = None,
):
    snapshot = InputSnapshot()
    manifest = snapshot.read(safe_source(parsed, "manifest.json"), "parsed/manifest.json")
    audit_summary = snapshot.read(safe_source(audit, "summary.json"), "audit/summary.json")
    repair_summary = snapshot.read(safe_source(repaired, "summary.json"), "repair/summary.json")
    marker = snapshot.read(safe_source(repaired, "complete.json"), "repair/complete.json")
    if any(obj.get("schema_version") != 1 for obj in (manifest, audit_summary, repair_summary)):
        raise ImportProblem("unsupported_chunk_input_version")
    for relative, sha in marker["files"].items():
        if snapshot.track(safe_source(repaired, relative), f"repair/{relative}") != sha:
            raise ImportProblem("repair_file_hash_mismatch")
    # A completed repair can itself be stale if its input visual review or native
    # evidence changed. Rebind its recorded absolute paths only inside these roots
    # so a copied Mac/WSL snapshot remains portable without arbitrary file reads.
    repair_bindings = marker.get("binding", {}).get("input_sha256", {})
    if repair_summary["documents"] and not repair_bindings:
        raise ImportProblem("chunk_repair_input_binding_missing")
    for recorded, expected in repair_bindings.items():
        matches = []
        for label, root in (
            ("source", source),
            ("audit", audit),
            ("repair-evidence", repaired.parent),
        ):
            prefix = f"/{root.name}/"
            if prefix in recorded:
                relative = recorded.split(prefix, 1)[1]
                matches.append((recorded.index(prefix) + len(prefix), label, root, relative))
        if matches:
            depth = max(item[0] for item in matches)
            matches = [item for item in matches if item[0] == depth]
        if len(matches) != 1:
            raise ImportProblem("chunk_repair_input_path_unbound")
        _, label, root, relative = matches[0]
        if snapshot.track(safe_source(root, relative), f"{label}/{relative}") != expected:
            raise ImportProblem("chunk_repair_input_changed")
    audit_rows = {row["source"]: row for row in audit_summary["documents"]}
    repaired_rows = {row["source"]: row for row in repair_summary["documents"]}
    if len(audit_rows) != len(audit_summary["documents"]) or len(repaired_rows) != len(
        repair_summary["documents"]
    ):
        raise ImportProblem("duplicate_chunk_source")
    decisions, progress = {}, {}
    for name, key in (
        ("review-decisions.json", "decisions"),
        ("review-progress.json", "pages"),
    ):
        path = safe_source(parsed, name)
        if path.exists():
            state = snapshot.read(path, f"parsed/{name}")
            if state.get("schema_version") != 1 or not isinstance(state.get(key), dict):
                raise ImportProblem("invalid_chunk_review_state")
            if key == "decisions":
                decisions = state[key]
            else:
                progress = state[key]
    preserved = {}
    if preservation is not None and preservation.is_file():
        proof = snapshot.read(preservation, "review/preservation-check.json")
        if proof.get("unchanged") is True and proof.get("before") == proof.get("after"):
            preserved = proof["after"]
    legacy_snapshot = all(
        snapshot.labels.get(f"parsed/{name}") == preserved.get(name) and name in preserved
        for name in ("manifest.json", "review-decisions.json", "review-progress.json")
    )
    requested = set(include or [])
    supported_rows = [row for row in manifest["files"] if row["format"] in {"pdf", "pptx"}]
    if requested - {row["source"] for row in supported_rows}:
        raise ImportProblem("chunk_include_source_not_found")
    documents, issues = [], []
    for index, row in enumerate(manifest["files"], 1):
        name = row["source"]
        if row["format"] not in {"pdf", "pptx"} or (requested and name not in requested):
            continue
        if row.get("status") not in {"cached", "parsed"}:
            raise ImportProblem("chunk_original_parse_unavailable")
        original = safe_source(source, name)
        if snapshot.track(original, f"source/{name}") != row["sha256"]:
            raise ImportProblem("chunk_source_hash_mismatch")
        expected_object = "objects/" + cache_key(
            row, manifest["engine"], Limits(**manifest["limits"])
        )
        if row["object"] != expected_object:
            raise ImportProblem("chunk_original_cache_binding_mismatch")
        folder = safe_source(parsed, row["object"])
        if not valid_cache(folder):
            raise ImportProblem("chunk_original_cache_invalid")
        result_relative = row["object"] + "/result.json"
        result_sha = snapshot.track(folder / "result.json", f"parsed/{result_relative}")
        if row["format"] == "pdf":
            audit_row = audit_rows.get(name)
            if not audit_row or audit_row["status"] not in {"recovered", "cached"}:
                raise ImportProblem("chunk_native_audit_missing")
            tracked = {}
            document, native = _load_document(audit, audit_row, tracked)
            for path, sha in tracked.items():
                if snapshot.track(path, "audit/" + path.relative_to(audit).as_posix()) != sha:
                    raise ImportProblem("chunk_input_changed")
            binding = native["binding"]
            if (
                binding["source_sha256"] != row["sha256"]
                or binding["base_object"] != row["object"]
                or binding["base_result_sha256"] != result_sha
            ):
                raise ImportProblem("chunk_native_binding_mismatch")
        else:
            # PPTX parsing already preserves native shapes, text and slide positions.
            # Read the immutable cache directly; PDF-only audit/repair inputs do not
            # apply and must not be fabricated for Office documents.
            document = snapshot.read(folder / "result.json", f"parsed/{result_relative}")
            audit_row = None
        if len(document["pages"]) != row["page_count"]:
            raise ImportProblem("chunk_page_count_mismatch")
        if row["format"] == "pdf" and name in repaired_rows:
            repaired_path = safe_source(repaired, repaired_rows[name]["document"])
            derived = snapshot.read(repaired_path, "repair/" + repaired_rows[name]["document"])
            unmodified = deepcopy(derived)
            for page in unmodified["pages"]:
                supplements = page.pop("supplemental_extractions", [])
                for supplement in supplements:
                    if (
                        supplement["source"] != name
                        or supplement["page"] != page["number"]
                        or supplement["source_sha256"] != row["sha256"]
                        or supplement["base_document"] != audit_row["document"]
                    ):
                        raise ImportProblem("chunk_supplement_binding_mismatch")
                    preview = safe_source(repaired.parent, supplement["preview"])
                    if (
                        snapshot.track(preview, "repair-evidence/" + supplement["preview"])
                        != supplement["preview_sha256"]
                    ):
                        raise ImportProblem("chunk_supplement_preview_mismatch")
            baseline = deepcopy(document)
            unmodified.pop("publishable", None)
            baseline.pop("publishable", None)
            if unmodified != baseline:
                raise ImportProblem("chunk_repair_changed_original_structure")
            document = derived
        review, review_issues = effective_review(
            f"d{index:03}",
            row,
            document,
            result_sha,
            decisions,
            progress,
            row["format"] == "pdf"
            and legacy_snapshot
            and preserved.get(result_relative) == result_sha,
        )
        issues.extend(review_issues)
        # Per-document material only: another file's edits cannot invalidate these IDs.
        revision = stable_id("docrev", row["sha256"], document, review, review_issues)
        documents.append(
            {
                "source": name,
                "source_sha256": row["sha256"],
                "document_revision": revision,
                "document": document,
                "review": review,
            }
        )
    snapshot.verify()
    return {
        "documents": documents,
        "issues": issues,
        "snapshot": snapshot,
        "deferred_sources": [
            row["source"] for row in manifest["files"] if row["format"] not in {"pdf", "pptx"}
        ],
        "review_decisions": len(decisions),
    }
