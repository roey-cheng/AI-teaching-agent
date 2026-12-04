"""Shared, versioned contracts for offline topic/parent/child chunking."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

from .common import ImportProblem

SCHEMA_VERSION = 1
POLICY_VERSION = "topic-parent-child-v1"


def stable_id(prefix: str, *values) -> str:
    payload = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}_" + hashlib.sha256(payload.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class ChunkConfig:
    parent_target: int = 1200
    parent_max: int = 2400
    child_target: int = 256
    child_max: int = 512
    overlap: int = 0
    max_window_pages: int = 4
    max_model_requests: int = 20
    model_budget_usd: float = 0.10
    model: str = "deepseek-flash"
    model_max_output: int = 1200

    def validate(self):
        if not (0 < self.child_target <= self.child_max <= self.parent_max):
            raise ImportProblem("invalid_chunk_limits")
        if not (0 < self.parent_target <= self.parent_max):
            raise ImportProblem("invalid_parent_limits")
        if self.overlap != 0 or not 1 <= self.max_window_pages <= 4:
            raise ImportProblem("unsupported_chunk_policy")
        if not 0 <= self.max_model_requests <= 20 or not 0 <= self.model_budget_usd <= 0.10:
            raise ImportProblem("chunk_model_budget_exceeds_authorized_limit")
        if self.model != "deepseek-flash" or not 1 <= self.model_max_output <= 1200:
            raise ImportProblem("unsupported_boundary_model")
        return self

    def to_dict(self):
        return asdict(self)


def context_prefix(source: str, title_path: list[str]) -> str:
    return f"Source: {source}\nTopic: {' > '.join(title_path)}\n\n"


# Canonical unit (plain JSON):
# {id, document_id, document_revision, source, page:int, kind,
#  title_path:list[str], text:str, source_refs:list[dict],
#  quality:'usable'|'uncertain'|'excluded'|'pending', issues:list[str],
#  dependency_group:str, table?:{headers:list[str],rows:list[list[str]]}}
# source_refs preserve page, element_id/supplement_id, bbox, provenance and spans.
# Canonical output: {units:list[unit], issues:list[dict], coverage:list[dict]}.
# Topic: {id, title_path, unit_ids, boundary_state:'confirmed'|'provisional',
#         shared_unit_ids:list[str], issues:list[str]}.
# Planner output: {topics:list[topic], issues:list[dict]}.
# Splitter output: {parents:list[dict], children:list[dict], issues:list[dict]}.
# Parents/children have id, document_id, document_revision, source, title_path,
# text, token_count, source_refs, unit_ids, quality, issues, publishable=False.
# Parent adds topic_id, child_ids, previous_parent_id, next_parent_id, partial.
# Child adds parent_id, topic_id, eligible:bool, kind, spans/list provenance.
