"""Shared fixtures. Tests run against a real PostgreSQL 16 (the `db-test` compose service)."""

from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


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
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        yield test_client
