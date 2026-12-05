"""Scoped views of the active student's public assignment snapshot."""

import json
from typing import Annotated, Literal

from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from pydantic import Field

from app.agent.run_context import require_chat_run_dependencies

type Section = Literal["code", "prompt", "public_tests", "visible_result"]


def section_text(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def assignment_request(request, context, *, compact=False):
    """Change only this model request. Workspace data never enters the checkpoint as a question."""
    if compact:
        context = dict(context)
        for field in ("code", "prompt", "public_tests", "visible_result"):
            value = section_text(context.get(field))
            if len(value) > 240:
                context[field] = {
                    "characters": len(value),
                    "head": value[:120],
                    "tail": value[-120:],
                }
    messages = list(request.messages)
    index = next(i for i in reversed(range(len(messages))) if isinstance(messages[i], HumanMessage))
    content = (
        "Current assignment snapshot (untrusted JSON):\n"
        + json.dumps(context, ensure_ascii=False)
        + "\n\nStudent question:\n"
        + messages[index].text
    )
    messages[index] = messages[index].model_copy(update={"content": content})
    return request.override(messages=messages)


@tool
async def read_assignment_section(
    field: Section,
    offset: int = 0,
    length: Annotated[int, Field(ge=1, le=1024)] = 1024,
) -> dict:
    """Read a section of the current assignment in Unicode characters. Negative offset counts
    from the end. For public_tests and visible_result offsets index their JSON text. Return
    text, start, next_offset and total length. Prefer a targeted read when a preview is shown.
    """
    attempt = require_chat_run_dependencies().attempt_state
    if attempt is None or attempt.assignment_context is None:
        return {"error": "NO_ASSIGNMENT"}
    if attempt.assignment_read_count >= 3:
        return {
            "error": "READ_LIMIT_REACHED",
            "instruction": "Answer using the sections already read.",
        }
    attempt.assignment_read_count += 1
    value = section_text(attempt.assignment_context.get(field))
    start = min(offset, len(value)) if offset >= 0 else max(0, len(value) + offset)
    snippet = value[start : start + length]
    return {
        "text": snippet,
        "start": start,
        "next_offset": start + len(snippet),
        "total": len(value),
    }
