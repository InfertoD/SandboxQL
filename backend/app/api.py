"""HTTP routes. Kept thin: each route delegates to a module that does the work."""

import asyncio
import logging
import math
from collections.abc import Callable, Coroutine, Mapping
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from app import executor, introspection, sessions
from app.config import Settings
from app.db import AdminPool
from app.executor import RunLimiter
from app.introspection import SchemaBusy
from app.models import (
    ApiError,
    ExecuteRequest,
    ExecuteResponse,
    HealthResponse,
    SchemaTree,
    SessionInfo,
)
from app.ratelimit import RateLimiter, aggregate_key, client_ip, rate_key
from app.sessions import Session, SessionLimitReached, SessionNotFound

logger = logging.getLogger(__name__)

# Endpoint -> rate-limit bucket (SPEC.md §7), filled by @rate_limited.
_RATE_LIMIT_BUCKETS: dict[Callable[..., Any], str] = {}


def rate_limited[Endpoint: Callable[..., Any]](bucket: str) -> Callable[[Endpoint], Endpoint]:
    """Marks a route's endpoint as limited by `bucket` (a rule name in main.py). The mark sits on
    the function itself, so renaming it cannot silently drop the limit."""

    def mark(endpoint: Endpoint) -> Endpoint:
        _RATE_LIMIT_BUCKETS[endpoint] = bucket
        return endpoint

    return mark


class RateLimitedRoute(APIRoute):
    """Checks the rate limit of a @rate_limited endpoint before FastAPI reads the body or the
    route looks up the session, so malformed requests and made-up session IDs cost a token too.
    A plain dependency would run only after the JSON body is parsed."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def limited_handler(request: Request) -> Response:
            # Looked up per request, so the decorators' order does not matter.
            bucket = _RATE_LIMIT_BUCKETS.get(self.endpoint)
            if bucket is None:
                return await handler(request)
            limiter = cast(RateLimiter, request.app.state.rate_limiter)
            settings = cast(Settings, request.app.state.settings)
            peer = request.client.host if request.client else None
            # Every header line, in order: a client's own line must not hide the proxy's.
            forwarded = ", ".join(request.headers.getlist("x-forwarded-for"))
            ip = client_ip(peer, forwarded, settings.trusted_proxies)
            wait = limiter.hit(rate_key(ip), bucket, aggregate=aggregate_key(ip))
            if wait > 0:
                raise HTTPException(
                    429,
                    "Too many requests. Try again later.",
                    headers={"Retry-After": str(max(1, math.ceil(wait)))},
                )
            return await handler(request)

        return limited_handler


# Every route documents 422 as ApiError (not FastAPI's default HTTPValidationError), since
# register_error_handlers() reshapes validation errors.
router = APIRouter(
    prefix="/api", responses={422: {"model": ApiError}}, route_class=RateLimitedRoute
)


def get_pool(request: Request) -> AdminPool:
    return cast(AdminPool, request.app.state.pool)


def get_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def get_limiter(request: Request) -> RunLimiter:
    return cast(RunLimiter, request.app.state.limiter)


def get_introspection_permits(request: Request) -> asyncio.Semaphore:
    return cast(asyncio.Semaphore, request.app.state.introspection_permits)


Pool = Annotated[AdminPool, Depends(get_pool)]
AppSettings = Annotated[Settings, Depends(get_settings)]
Limiter = Annotated[RunLimiter, Depends(get_limiter)]
IntrospectionPermits = Annotated[asyncio.Semaphore, Depends(get_introspection_permits)]

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ApiError}}
BUSY: dict[int | str, dict[str, Any]] = {503: {"model": ApiError}}
RATE_LIMITED: dict[int | str, dict[str, Any]] = {429: {"model": ApiError}}


def session_info(session: Session) -> SessionInfo:
    return SessionInfo(
        session_id=session.id, created_at=session.created_at, expires_at=session.expires_at
    )


@router.get("/health")
async def health(pool: Pool) -> HealthResponse:
    async with pool.connection() as conn:
        await conn.execute("SELECT 1")
    return HealthResponse(status="ok")


@router.post("/sessions", status_code=201, responses={**BUSY, **RATE_LIMITED})
@rate_limited("create_session")
async def create_session(pool: Pool, settings: AppSettings) -> SessionInfo:
    return session_info(await sessions.create_session(pool, settings))


@router.get("/sessions/{session_id}", responses=NOT_FOUND)
async def get_session(session_id: UUID, pool: Pool) -> SessionInfo:
    return session_info(await sessions.get_session(pool, session_id))


@router.delete("/sessions/{session_id}", status_code=204, responses=NOT_FOUND)
async def delete_session(session_id: UUID, pool: Pool, settings: AppSettings) -> None:
    await sessions.drop_session(pool, session_id, settings)


@router.post("/sessions/{session_id}/reset", responses=NOT_FOUND)
async def reset_session(
    session_id: UUID,
    pool: Pool,
    settings: AppSettings,
    limiter: Limiter,
    permits: IntrospectionPermits,
) -> SchemaTree:
    return await executor.reset_sandbox(pool, settings, limiter, session_id, permits)


@router.get("/sessions/{session_id}/schema", responses={**NOT_FOUND, **BUSY})
async def get_schema(
    session_id: UUID, pool: Pool, settings: AppSettings, permits: IntrospectionPermits
) -> SchemaTree:
    """Read-only: does not extend the session. An expired session's schema exists until the
    reaper's next tick, so the session is checked first. Never waits for a schema-read permit:
    with none free it answers 503 schema_busy at once."""
    await sessions.get_session(pool, session_id)
    return await introspection.load_schema(pool, settings, session_id, permits, wait=False)


@router.post(
    "/sessions/{session_id}/execute",
    responses={**NOT_FOUND, 413: {"model": ApiError}, **RATE_LIMITED},
)
@rate_limited("execute")
async def execute(
    session_id: UUID,
    body: ExecuteRequest,
    pool: Pool,
    settings: AppSettings,
    limiter: Limiter,
    permits: IntrospectionPermits,
) -> ExecuteResponse:
    if len(body.sql) > settings.max_sql_chars:
        raise HTTPException(413, f"SQL is longer than {settings.max_sql_chars} characters.")
    await sessions.touch_session(pool, session_id, settings)
    return await executor.run_sql(pool, settings, limiter, session_id, body.sql, permits)


HTTP_ERROR_CODES = {
    400: "bad_request",
    404: "not_found",
    405: "method_not_allowed",
    413: "payload_too_large",
    429: "rate_limited",
}


def register_error_handlers(app: FastAPI) -> None:
    """Every HTTP-layer error uses the ApiError shape (SPEC.md §5.1)."""

    def error(
        status: int, code: str, message: str, headers: Mapping[str, str] | None = None
    ) -> JSONResponse:
        return JSONResponse(
            ApiError(code=code, message=message).model_dump(),
            status_code=status,
            headers=headers,
        )

    @app.exception_handler(SessionNotFound)
    async def session_not_found(_: Request, __: Exception) -> JSONResponse:
        return error(404, "session_not_found", "Session not found or expired.")

    @app.exception_handler(SessionLimitReached)
    async def capacity_reached(_: Request, __: Exception) -> JSONResponse:
        return error(503, "capacity_reached", "Too many active sandboxes. Try again later.")

    @app.exception_handler(SchemaBusy)
    async def schema_busy(_: Request, __: Exception) -> JSONResponse:
        return error(
            503,
            "schema_busy",
            "The schema is locked by a run in progress. Try again shortly.",
            {"Retry-After": "1"},
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, __: Exception) -> JSONResponse:
        # The raw validation details are not returned: they echo the submitted input.
        return error(422, "invalid_request", "The request is malformed or has invalid values.")

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: Exception) -> JSONResponse:
        exc = cast(HTTPException, exc)
        code = HTTP_ERROR_CODES.get(exc.status_code, f"http_{exc.status_code}")
        return error(exc.status_code, code, str(exc.detail), exc.headers)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        path: str = request.scope["path"]
        if session_id := request.path_params.get("session_id"):
            path = path.replace(session_id, "{session_id}")  # a credential, so never logged
        logger.exception("unhandled error on %s %s", request.method, path)
        return error(500, "internal_error", "Internal server error.")
