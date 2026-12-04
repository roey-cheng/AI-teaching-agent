"""Validate native edits to the user's profile document at the Store boundary."""

from collections.abc import Mapping
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError

from app.agent.profile_memory_tool import MemoryCandidate
from app.services.profile_memory import ProfileFact


class ProfileEditRejected(Exception):
    """A safe explanation for the model when a profile edit was declined."""


_document = TypeAdapter(Annotated[list[MemoryCandidate | ProfileFact], Field(max_length=12)])


def profile_changes(content: str, current_facts: Mapping[str, str]) -> list[MemoryCandidate]:
    """Return the evidenced updates from a complete profile document."""
    try:
        rows = _document.validate_json(content, strict=True)
    except ValidationError:
        raise ProfileEditRejected(
            "Invalid profile file. Check topics, summaries and quotes."
        ) from None
    keys = {row.memory_key for row in rows}
    if len(keys) != len(rows) or not keys.issuperset(current_facts):
        raise ProfileEditRejected("Keep every existing topic and use each topic only once.")
    changes = []
    for row in rows:
        if isinstance(row, MemoryCandidate):
            changes.append(row)
        elif current_facts.get(row.memory_key) != row.summary:
            raise ProfileEditRejected("Each new or changed fact needs an exact user source_quote.")
    if not changes:
        raise ProfileEditRejected("No evidenced change to save.")
    return changes
