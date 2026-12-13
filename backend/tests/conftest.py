"""Shared fixtures. Tests run against a real PostgreSQL 16 (the `db-test` compose service)."""

from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
from uuid import UUID

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from app.config import Settings
from app.db import AdminPool, create_admin_pool, role_password
from app.main import create_app
from app.sessions import role_name

SANDBOX_SCHEMA_PATTERN = "^sandbox_[0-9a-f]{32}$"
SANDBOX_ROLE_PATTERN = "^sb_[0-9a-f]{32}$"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def settings() -> Settings:
    return Settings.from_env()


@pytest.fixture
def admin_conn(settings: Settings) -> Iterator[psycopg.Connection]:
    """A plain (sync) connection as the control-plane role, for inspecting database state."""
    with psycopg.connect(settings.admin_conninfo(), autocommit=True) as conn:
        yield conn


@pytest.fixture
async def pool(settings: Settings) -> AsyncIterator[AdminPool]:
    admin_pool = create_admin_pool(settings)
    await admin_pool.open(wait=True, timeout=10)
    try:
        yield admin_pool
    finally:
        await admin_pool.close()


def drop_all_sandboxes(conn: psycopg.Connection) -> None:
    """Remove every session row, sandbox schema and sandbox role. Independent of app code on
    purpose, so a bug in the code under test cannot leave the test database dirty."""
    conn.execute("DELETE FROM app.sandbox_sessions")
    for (schema,) in conn.execute(
        "SELECT nspname FROM pg_namespace WHERE nspname ~ %s", (SANDBOX_SCHEMA_PATTERN,)
    ).fetchall():
        conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
    for (role,) in conn.execute(
        "SELECT rolname FROM pg_roles WHERE rolname ~ %s", (SANDBOX_ROLE_PATTERN,)
    ).fetchall():
        conn.execute(
            "SELECT pg_terminate_backend(pid, 2000) FROM pg_stat_activity WHERE usename = %s",
            (role,),
        )
        conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.fixture
def clean_sandboxes(admin_conn: psycopg.Connection) -> Iterator[None]:
    drop_all_sandboxes(admin_conn)
    yield
    drop_all_sandboxes(admin_conn)


@pytest.fixture
def connect_as_session(settings: Settings) -> Iterator[Callable[[UUID], psycopg.Connection]]:
    """Open connections exactly the way user SQL will run: logged in as the session's role."""
    opened: list[psycopg.Connection] = []

    def connect(session_id: UUID) -> psycopg.Connection:
        conn = psycopg.connect(
            settings.conninfo(role_name(session_id), role_password(settings, session_id)),
            autocommit=True,
        )
        opened.append(conn)
        return conn

    yield connect
    for conn in opened:
        conn.close()


@pytest.fixture
def make_client(settings: Settings) -> Iterator[Callable[..., TestClient]]:
    """Build a started TestClient with optional setting overrides, e.g. max_active_sessions=1."""
    clients: list[TestClient] = []

    def make(**overrides: Any) -> TestClient:
        test_client = TestClient(create_app(settings.model_copy(update=overrides)))
        test_client.__enter__()
        clients.append(test_client)
        return test_client

    yield make
    for test_client in clients:
        test_client.__exit__(None, None, None)


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()
