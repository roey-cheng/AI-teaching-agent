"""Resolve already-ranked child hits into verified whole-parent context.

This is deterministic ID resolution, not a search engine or embedding service.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path

from .chunk_schema import ChunkConfig
from .chunk_tokenizer import load_tokenizer
from .common import ImportProblem, digest_file, read_json, safe_source


class ParentResolver:
    def __init__(self, bundle: Path, *, count_tokens: Callable[[str], int] | None = None):
        self.bundle = Path(bundle)
        try:
            self.manifest = read_json(safe_source(self.bundle, "manifest.json"))
            self.snapshot_id = self.manifest["snapshot_id"]
            tokenizer = self.manifest["tokenizer"]
            if not isinstance(self.snapshot_id, str) or not self.snapshot_id:
                raise ImportProblem("invalid_chunk_manifest")
            if not isinstance(tokenizer.get("fingerprint"), str) or not tokenizer["fingerprint"]:
                raise ImportProblem("invalid_chunk_manifest")
            self.config = ChunkConfig(**self.manifest["config"]).validate()
            hashes = self.manifest["file_hashes"]
            if (
                not isinstance(hashes, dict)
                or not {"parents.jsonl", "children.jsonl"} <= hashes.keys()
            ):
                raise ImportProblem("missing_chunk_file_hashes")
            for relative, expected in hashes.items():
                path = safe_source(self.bundle, relative)
                if not isinstance(expected, str) or digest_file(path) != expected:
                    raise ImportProblem("chunk_file_hash_mismatch")
            self._counter = count_tokens or load_tokenizer(tokenizer, base_dir=self.bundle)
            self.parents = self._records("parents.jsonl")
            self.children = self._records("children.jsonl")
            self._validate_records()
        except ImportProblem:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise ImportProblem("invalid_chunk_bundle") from None

    def _count(self, text):
        value = self._counter(text)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ImportProblem("invalid_token_count")
        return value

    def _records(self, name):
        result = {}
        path = safe_source(self.bundle, name)
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            identifier = record["id"]
            if not isinstance(identifier, str) or not identifier or identifier in result:
                raise ImportProblem("duplicate_or_invalid_chunk_id")
            if record.get("snapshot_id", self.snapshot_id) != self.snapshot_id:
                raise ImportProblem("chunk_record_snapshot_mismatch")
            result[identifier] = record
        return result

    def _validate_records(self):
        for record in [*self.parents.values(), *self.children.values()]:
            if not isinstance(record["text"], str):
                raise ImportProblem("invalid_chunk_record")
            if record["token_count"] != self._count(record["text"]):
                raise ImportProblem("chunk_token_count_mismatch")
        for parent in self.parents.values():
            ids = parent["child_ids"]
            if len(ids) != len(set(ids)):
                raise ImportProblem("invalid_parent_child_mapping")
            for child_id in ids:
                child = self.children.get(child_id)
                if child is None or child["parent_id"] != parent["id"]:
                    raise ImportProblem("invalid_parent_child_mapping")
        for child in self.children.values():
            parent = self.parents.get(child["parent_id"])
            if parent is None or child["id"] not in parent["child_ids"]:
                raise ImportProblem("invalid_parent_child_mapping")
            for field in ("document_id", "document_revision", "source", "topic_id"):
                if child[field] != parent[field]:
                    raise ImportProblem("cross_document_parent_child_mapping")

    def resolve_parents(self, hits, snapshot_id, max_context_tokens=6000, max_parents=4):
        """Resolve supplied ranked IDs; keep entire parents or record a skip.

        Hit positions are 1-based input ranks and original-source spans. Context
        offsets refer to the entire selected parent, not an invented substring
        match for children whose table headers are repeated during splitting.
        """
        if snapshot_id != self.snapshot_id:
            raise ImportProblem("snapshot_mismatch")
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value < 0
            for value in (max_context_tokens, max_parents)
        ):
            raise ImportProblem("invalid_resolution_budget")
        if not isinstance(hits, list):
            raise ImportProblem("invalid_child_hits")
        # Validate the complete request before returning anything: unknown IDs
        # and mixed versions must never silently yield a plausible partial answer.
        ranked = []
        for rank, hit in enumerate(hits, start=1):
            if not isinstance(hit, dict) or not isinstance(hit.get("child_id"), str):
                raise ImportProblem("invalid_child_hit")
            if hit.get("snapshot_id") != self.snapshot_id:
                raise ImportProblem("mixed_snapshot_hits")
            child = self.children.get(hit["child_id"])
            if child is None:
                raise ImportProblem("unknown_child_id")
            ranked.append(
                {
                    "rank": rank,
                    "child_id": child["id"],
                    "parent_id": child["parent_id"],
                    "retrieval_hit": deepcopy(hit),
                    "spans": deepcopy(child.get("spans", [])),
                    "source_refs": deepcopy(child.get("source_refs", [])),
                }
            )

        grouped, skipped, positions = {}, [], []
        for hit in ranked:
            child = self.children[hit["child_id"]]
            if not child.get("eligible") or child.get("quality") != "usable":
                skipped.append({**hit, "reason": "ineligible_child"})
                positions.append({**hit, "status": "skipped", "reason": "ineligible_child"})
            else:
                grouped.setdefault(hit["parent_id"], []).append(hit)

        context, selected, source_refs, issues = "", [], [], []
        for parent_id, parent_hits in grouped.items():
            parent = self.parents[parent_id]
            candidate = context + ("\n\n" if selected else "") + parent["text"]
            reason = None
            if parent.get("quality") != "usable":
                reason = "ineligible_parent"
            elif parent.get("oversize") or parent["token_count"] > self.config.parent_max:
                reason = "oversize_parent"
            elif len(selected) >= max_parents:
                reason = "max_parents"
            elif self._count(candidate) > max_context_tokens:
                reason = "context_budget"
            if reason:
                skipped.append(
                    {
                        "parent_id": parent_id,
                        "reason": reason,
                        "child_ids": [hit["child_id"] for hit in parent_hits],
                        "ranks": [hit["rank"] for hit in parent_hits],
                        "token_count": parent["token_count"],
                    }
                )
                positions.extend(
                    {**hit, "status": "skipped", "reason": reason} for hit in parent_hits
                )
                continue
            start = len(context) + (2 if selected else 0)
            context = candidate
            item = {
                "parent_id": parent_id,
                "topic_id": parent["topic_id"],
                "source": parent["source"],
                "title_path": parent["title_path"],
                "quality": parent["quality"],
                "partial": bool(parent.get("partial")),
                "gaps": deepcopy(parent.get("gaps", [])),
                "source_warnings": deepcopy(parent.get("source_warnings", [])),
                "issues": deepcopy(parent.get("issues", [])),
                "token_count": parent["token_count"],
                "context_char_start": start,
                "context_char_end": len(context),
                "hit_children": deepcopy(parent_hits),
            }
            selected.append(item)
            for ref in parent.get("source_refs", []):
                source_refs.append({**deepcopy(ref), "parent_id": parent_id})
            for issue in parent.get("issues", []):
                issues.append({"parent_id": parent_id, "code": issue})
            if parent.get("partial") and not parent.get("gaps"):
                issues.append(
                    {
                        "parent_id": parent_id,
                        "code": "partial_parent_missing_gap_detail",
                    }
                )
            for index, hit in enumerate(parent_hits):
                positions.append(
                    {
                        **hit,
                        "status": "selected" if index == 0 else "same_parent",
                        "context_char_start": start,
                        "context_char_end": len(context),
                    }
                )
        partial = any(parent["partial"] for parent in selected) or bool(skipped)
        return {
            "snapshot_id": self.snapshot_id,
            "context": context,
            "token_count": self._count(context),
            "parents": selected,
            "source_refs": source_refs,
            "quality": "partial" if partial else ("usable" if selected else "empty"),
            "partial": partial,
            "issues": issues,
            "skipped": skipped,
            "hit_positions": sorted(positions, key=lambda hit: hit["rank"]),
        }
