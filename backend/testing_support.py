"""离线/临时 MySQL 测试的显式断言与运行环境，不读取 .env 或连接数据库。"""

import json

from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.orm import Session, sessionmaker

from app.agent.factory import SessionChatGraphCache
from app.core.config import GenerationQuotaSettings
from app.core.runtime import BackendRuntime
from app.services.generation_limit import GenerationRateLimiter
from app.services.generation_quota import GenerationQuota
from app.services.generation_registry import GenerationRegistry
from app.services.startup_cleanup import StartupCleanupResult


class TestDatabaseGuard:
    def require_held(self) -> None:
        return None


def profile_edit_args(read_result: str, updates: list[dict]) -> dict[str, str]:
    """Build the fake model's edit using only the preceding native read_file result."""
    header, separator, old_content = read_result.partition("@@\n")
    if not separator or not header.startswith("@@"):
        raise AssertionError(f"Expected complete read_file result, got {read_result!r}")
    records = {entry["memory_key"]: entry for entry in json.loads(old_content)}
    records.update((entry["memory_key"], entry) for entry in updates)
    return {
        "file_path": "/memories/facts.json",
        "old_string": old_content,
        "new_string": json.dumps(list(records.values()), ensure_ascii=False),
    }


def require_value[T](value: T | None) -> T:
    """断言查询/可选结果存在，再供测试检查其字段。"""
    if value is None:
        raise AssertionError("Expected a non-None test result")
    return value


def require_type[T](value: object, expected: type[T]) -> T:
    """运行时检查真实分支，不用 cast 假装它属于预期类型。"""
    if not isinstance(value, expected):
        raise AssertionError(f"Expected {expected.__name__}, got {type(value).__name__}")  # noqa: TRY004 -- 这是测试断言失败，不是业务参数错误。
    return value


def make_runtime(
    *,
    session_factory: sessionmaker[Session] | None = None,
    registry: GenerationRegistry | None = None,
    limiter: GenerationRateLimiter | None = None,
    quota: GenerationQuota | None = None,
    database_guard: TestDatabaseGuard | None = None,
    cleanup: StartupCleanupResult | None = None,
) -> BackendRuntime:
    # 未绑定引擎的 sessionmaker 不会连接开发者的数据库。
    return BackendRuntime(
        session_factory if session_factory is not None else sessionmaker(),
        registry if registry is not None else GenerationRegistry(),
        limiter if limiter is not None else GenerationRateLimiter(),
        quota if quota is not None else GenerationQuota(GenerationQuotaSettings()),
        database_guard if database_guard is not None else TestDatabaseGuard(),
        cleanup if cleanup is not None else StartupCleanupResult(),
        SessionChatGraphCache(InMemorySaver()),
    )
