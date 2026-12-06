"""HTTP 来源与输入边界检查、账号单进程限流；不承担密码验证。"""

import math
import time
from collections import deque
from hashlib import sha256
from hmac import compare_digest
from ipaddress import ip_address
from threading import Lock

from fastapi import Request
from fastapi.routing import APIRoute
from pydantic import SecretStr

from app.api.errors import APIError

COOKIE_NAME = "chat_session"
PROXY_SECRET_HEADER = "x-ai-proxy-secret"
CLIENT_IP_HEADER = "x-client-ip"


class AccountRateLimiter:
    def __init__(self, *, clock=time.monotonic, max_keys=10000):
        self.clock = clock
        self.max_keys = max_keys
        self.entries = {}
        self.lock = Lock()

    def consume(self, kind: str, identity: str, window: int):
        # 不在限流表里保留邮箱/地址明文；重启重置，符合单进程第一版约定。
        key = (kind, sha256(identity.encode()).digest())
        with self.lock:
            now = self.clock()
            for old_key, (old_window, times) in list(self.entries.items()):
                while times and times[0] <= now - old_window:
                    times.popleft()
                if not times:
                    del self.entries[old_key]
            if key not in self.entries:
                if len(self.entries) >= self.max_keys:
                    self.reject(60)  # 不通过淘汰仍有效的计数绕过限制。
                self.entries[key] = (window, deque())
            times = self.entries[key][1]
            if len(times) >= 10:
                self.reject(max(1, math.ceil(times[0] + window - now)))
            times.append(now)

    @staticmethod
    def reject(seconds):
        raise APIError(
            429,
            "RATE_LIMITED",
            "Too many requests. Please try again later.",
            headers={"Retry-After": str(seconds)},
        )


def cookie_token(request: Request) -> SecretStr | None:
    raw = request.cookies.get(COOKIE_NAME)
    return SecretStr(raw) if raw else None


def trusted_client_ip(request: Request) -> str:
    """只在共享密钥通过后采用 Pages 提供的原始 IP；本地继续使用连接地址。"""
    settings = request.app.state.http_settings
    if not settings.require_trusted_proxy:
        return request.client.host if request.client else "unknown"
    configured = settings.proxy_shared_secret
    supplied = request.headers.get(PROXY_SECRET_HEADER, "")
    if configured is None or not compare_digest(supplied, configured.get_secret_value()):
        raise APIError(403, "TRUSTED_PROXY_REQUIRED", "This API must be accessed through the site.")
    raw_ip = request.headers.get(CLIENT_IP_HEADER, "")
    try:
        return str(ip_address(raw_ip))
    except ValueError:
        raise APIError(
            403, "TRUSTED_PROXY_REQUIRED", "Trusted client information is invalid."
        ) from None


def check_origin(request: Request) -> None:
    origins = request.headers.getlist("origin")
    if len(origins) != 1 or origins[0] not in request.app.state.http_settings.allowed_origins:
        raise APIError(403, "ORIGIN_NOT_ALLOWED", "Request origin is not allowed.")


def reject_query_parameters(request: Request, allowed: frozenset[str] = frozenset()) -> None:
    params = request.query_params
    if any(name not in allowed for name in params) or len(params.multi_items()) != len(params):
        raise APIError(422, "VALIDATION_ERROR", "Unexpected or repeated query parameter.")


def require_json(request: Request) -> None:
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise APIError(415, "UNSUPPORTED_MEDIA_TYPE", "Use application/json.")


async def read_small_body(request: Request, *, allow_body: bool, max_bytes: int = 16384) -> None:
    # 默认用于账号/会话元信息；聊天路由显式传入更大的正文上限。
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise APIError(
                413, "REQUEST_TOO_LARGE", "Request body exceeds the endpoint size limit."
            )
        chunks.append(chunk)
    body = b"".join(chunks)
    if not allow_body and body:
        raise APIError(422, "VALIDATION_ERROR", "This endpoint does not accept a request body.")
    # 缓存受限的正文，让 FastAPI 后续仍能读取同一份请求。
    request._body = body


class AccountRoute(APIRoute):
    """先检查来源/体积/限流，再交给 FastAPI 解析 JSON 和 Pydantic Schema。"""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def guarded(request: Request):
            request.state.client_ip = trusted_client_ip(request)
            if request.method == "POST":
                check_origin(request)
            reject_query_parameters(request)
            name = request.url.path.rsplit("/", 1)[-1]
            if request.method == "POST" and name in {"login", "register"}:
                ip = request.state.client_ip
                request.app.state.account_limiter.consume(
                    name + "_ip", ip, 60 if name == "login" else 3600
                )
                require_json(request)
            await read_small_body(request, allow_body=name not in {"logout", "me"})
            return await original(request)

        return guarded


class ResourceRoute(APIRoute):
    """会话、历史与记忆接口边界；认证另由共享依赖执行。"""

    max_body_bytes = 16384
    allowed_query_names: frozenset[str] = frozenset()

    def get_route_handler(self):
        original = super().get_route_handler()
        allowed = self.allowed_query_names.intersection(p.alias for p in self.dependant.query_params)

        async def guarded(request: Request):
            request.state.client_ip = trusted_client_ip(request)
            write = request.method in {"POST", "PATCH"}
            if write:
                check_origin(request)
                require_json(request)
            reject_query_parameters(request, allowed)
            await read_small_body(request, allow_body=write, max_bytes=self.max_body_bytes)
            return await original(request)

        return guarded


class ChatStreamRoute(ResourceRoute):
    max_body_bytes = 262144

    def get_route_handler(self):
        # Keep the existing retry limit; only a new message may contain an encoded screenshot.
        if self.path.endswith("/messages"):
            self.max_body_bytes = 262144 + 1398104
        return super().get_route_handler()
