"""HTTP routes. Kept thin: each route delegates to a module that does the work."""

from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from app import sessions
from app.config import Settings
from app.db import AdminPool
from app.models import ApiError, HealthResponse, SchemaTree, SessionInfo
from app.sessions import Session, SessionLimitReached, SessionNotFound

router = APIRouter(prefix="/api")


def get_pool(request: Request) -> AdminPool:
    return cast(AdminPool, request.app.state.pool)


def get_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


Pool = Annotated[AdminPool, Depends(get_pool)]
AppSettings = Annotated[Settings, Depends(get_settings)]

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"model": ApiError}}


def session_info(session: Session) -> SessionInfo:
    return SessionInfo(
        session_id=session.id, created_at=session.created_at, expires_at=session.expires_at
    )


@router.get("/health")
async def health(pool: Pool) -> HealthResponse:
    async with pool.connection() as conn:
        await conn.execute("SELECT 1")
    return HealthResponse(status="ok")


@router.post("/sessions", status_code=201, responses={503: {"model": ApiError}})
async def create_session(pool: Pool, settings: AppSettings) -> SessionInfo:
    return session_info(await sessions.create_session(pool, settings))


@router.get("/sessions/{session_id}", responses=NOT_FOUND)
async def get_session(session_id: UUID, pool: Pool) -> SessionInfo:
    return session_info(await sessions.get_session(pool, session_id))


@router.delete("/sessions/{session_id}", status_code=204, responses=NOT_FOUND)
async def delete_session(session_id: UUID, pool: Pool) -> None:
    await sessions.drop_session(pool, session_id)


@router.post("/sessions/{session_id}/reset", responses=NOT_FOUND)
async def reset_session(session_id: UUID, pool: Pool, settings: AppSettings) -> SchemaTree:
    await sessions.reset_session(pool, session_id, settings)
    return SchemaTree(tables=[])  # a reset sandbox is always empty


def register_error_handlers(app: FastAPI) -> None:
    def error(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse(ApiError(code=code, message=message).model_dump(), status_code=status)

    @app.exception_handler(SessionNotFound)
    async def session_not_found(_: Request, __: Exception) -> JSONResponse:
        return error(404, "session_not_found", "Session not found or expired.")

    @app.exception_handler(SessionLimitReached)
    async def capacity_reached(_: Request, __: Exception) -> JSONResponse:
        return error(503, "capacity_reached", "Too many active sandboxes. Try again later.")
