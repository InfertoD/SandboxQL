"""HTTP routes. Kept thin: each route delegates to a module that does the work."""

from typing import Annotated, cast

from fastapi import APIRouter, Depends, Request

from app.db import AdminPool
from app.models import HealthResponse

router = APIRouter(prefix="/api")


def get_pool(request: Request) -> AdminPool:
    return cast(AdminPool, request.app.state.pool)


Pool = Annotated[AdminPool, Depends(get_pool)]


@router.get("/health")
async def health(pool: Pool) -> HealthResponse:
    async with pool.connection() as conn:
        await conn.execute("SELECT 1")
    return HealthResponse(status="ok")
