"""Authenticated ECS sandbox client shared by coursework and teaching tools."""

import asyncio
import os
from collections.abc import Callable
from contextlib import asynccontextmanager

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.api.errors import APIError
from app.core.async_work import complete_before_cancelling


class SandboxQueue:
    """One permit covers a whole submission, or one interactive AI run."""

    def __init__(self):
        self.slots = asyncio.BoundedSemaphore(3)
        self.jobs = {}

    @asynccontextmanager
    async def slot(self, key=None):
        key = object() if key is None else key
        if key in self.jobs:
            raise APIError(409, "SUBMISSION_IN_PROGRESS", "This request is already active.")
        if len(self.jobs) >= 67:  # Three running jobs and up to 64 waiters.
            raise APIError(429, "SANDBOX_QUEUE_FULL", "The grading queue is full. Try again shortly.")
        self.jobs[key] = "queued"
        try:
            async with self.slots:
                self.jobs[key] = "running"
                yield
        finally:
            del self.jobs[key]


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    stdout: str = Field(max_length=32768)
    stderr: str = Field(max_length=32768)
    timed_out: bool
    exit_code: int | None


class JavaResult(Result):
    compile_error: bool


async def execute_python(
    code: str, stdin: str = "", *, check_limit: Callable[[], None] | None = None
) -> Result:
    return await execute_remote(code, stdin, java=False, check_limit=check_limit)


async def execute_java(code: str, stdin: str = "", *, check_limit: Callable[[], None] | None = None) -> Result:
    return await execute_remote(code, stdin, java=True, check_limit=check_limit)


async def execute_remote(code: str, stdin: str, *, java: bool, check_limit: Callable[[], None] | None) -> Result:
    token = os.environ.get("LAB_SANDBOX_TOKEN")
    if not token:
        raise APIError(503, "SANDBOX_UNAVAILABLE", "Course sandbox is not connected.")
    if check_limit is not None:
        check_limit()
    try:
        async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
            response = await complete_before_cancelling(client.post(
                "http://127.0.0.1:18766/execute/java" if java else "http://127.0.0.1:18766/execute",
                headers={"Authorization": "Bearer " + token},
                json={"code": code, "stdin": stdin},
            ))
        if response.status_code == 429:
            raise APIError(429, "SANDBOX_BUSY", "The sandbox is busy. Please try again.")
        if java and response.status_code in {404, 503}:
            raise APIError(503, "JAVA_SANDBOX_UNAVAILABLE", "Java execution is not available on the ECS.")
        response.raise_for_status()
        return (JavaResult if java else Result).model_validate_json(response.content)
    except (httpx.HTTPError, ValidationError):
        raise APIError(503, "SANDBOX_UNAVAILABLE", "Course sandbox is unavailable.") from None
