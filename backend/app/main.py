"""Application factory. Run with: uvicorn app.main:create_app --factory"""

import asyncio
import contextlib
import logging
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TextIO

from fastapi import FastAPI

from app import api, sessions
from app.bodylimit import BodyLimit
from app.config import Settings
from app.db import create_admin_pool
from app.executor import RunLimiter
from app.ratelimit import RateLimiter, Rule


class _StderrHandler(logging.StreamHandler[TextIO]):
    """Writes to whatever sys.stderr is at the time, so a replaced stream is never stale."""

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def configure_logging() -> None:
    """The app's INFO lines (one per run) reach stderr; Python's default would drop them.
    uvicorn's access log is turned off: it writes client IPs and request paths, which hold
    session IDs. Safe to call more than once."""
    app_logger = logging.getLogger("app")
    app_logger.setLevel(logging.INFO)
    if not any(isinstance(handler, _StderrHandler) for handler in app_logger.handlers):
        handler = _StderrHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        app_logger.addHandler(handler)

    access = logging.getLogger("uvicorn.access")
    access.setLevel(logging.WARNING)
    access.disabled = True


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = create_admin_pool(settings)
        await pool.open(wait=True, timeout=10)
        app.state.settings = settings
        app.state.pool = pool
        app.state.limiter = RunLimiter(settings.max_concurrent_runs)
        app.state.introspection_permits = asyncio.Semaphore(settings.max_concurrent_introspections)
        app.state.rate_limiter = RateLimiter(
            {
                "create_session": Rule(settings.rate_limit_create_per_hour, 3600),
                "execute": Rule(settings.rate_limit_execute_per_minute, 60),
            },
            time.monotonic,
        )
        reaper = asyncio.create_task(sessions.run_reaper(pool, settings))
        try:
            yield
        finally:
            reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reaper
            await pool.close()

    app = FastAPI(title="SandboxQL API", version="0.1.0", lifespan=lifespan)
    app.include_router(api.router)
    api.register_error_handlers(app)
    # Added last, so it runs first: a too-large body is refused before anything else.
    app.add_middleware(BodyLimit, max_bytes=settings.max_body_bytes)
    return app
