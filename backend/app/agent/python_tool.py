"""Run public Python examples through the authenticated, rate-limited course sandbox."""

from typing import Annotated

from langchain_core.tools import tool
from pydantic import Field

from app.agent.run_context import require_chat_run_dependencies
from app.api.errors import APIError


@tool
async def run_course_python(
    code: Annotated[str | None, Field(min_length=1, max_length=12000)] = None,
    stdin: Annotated[str, Field(max_length=4000)] = "",
) -> dict:
    """Execute Python once in the course sandbox. Omit code to run the current assignment draft.
    Supply stdin for input(). Returns bounded stdout, stderr, exit code and timeout status.
    """
    return await run_example("python", code, stdin)


@tool
async def run_course_java(
    code: Annotated[str | None, Field(min_length=1, max_length=12000)] = None,
    stdin: Annotated[str, Field(max_length=4000)] = "",
    example: Annotated[int | None, Field(ge=1, le=10)] = None,
) -> dict:
    """Run Java in the course sandbox. Omit code to run the current draft. Method and class
    answers use the question's public test harness. example selects a one-based public example.
    A complete program uses stdin when example is omitted.
    """
    return await run_example("java", code, stdin, example)


async def run_example(language, code, stdin, example=None):
    attempt = require_chat_run_dependencies().attempt_state
    if attempt is None or attempt.sandbox_runner is None:
        return {"error": "SANDBOX_UNAVAILABLE"}
    context = attempt.assignment_context or {}
    if context and context.get("language", "python") != language:
        return {"error": "WRONG_ASSIGNMENT_LANGUAGE"}
    if code is None:
        code = (attempt.assignment_context or {}).get("code")
    if not code:
        return {"error": "NO_CODE", "instruction": "Supply code or open a saved draft."}
    try:
        if language == "java" and context.get("answer_kind", "program") in {"method", "class"} and example is None:
            example = next((i for i, case in enumerate(context.get("public_tests", []), 1)
                            if case.get("precheck", True) and case.get("show_result", True)), None)
            if example is None:
                return {"error": "PUBLIC_EXAMPLE_UNAVAILABLE"}
        if language == "java" and example is not None:
            result = await attempt.sandbox_runner(code, "", language="java", example=example)
        elif language == "java":
            result = await attempt.sandbox_runner(code, stdin, language="java")
        else:
            result = await attempt.sandbox_runner(code, stdin)
    except APIError as exc:
        return {"error": exc.code}
    await attempt.progress(f"{language}_sandbox_executed")
    output = result.copy() if isinstance(result, dict) else result.model_dump()
    for key, value in list(output.items()):
        if not isinstance(value, str):
            continue
        raw = value.encode("utf-8")
        if len(raw) > 1536:
            output[key] = raw[:1536].decode("utf-8", "ignore")
            output[key + "_truncated"] = True
    return output
