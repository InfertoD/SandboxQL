"""Database connections.

The admin pool belongs to the control plane (`sandbox_admin`) and never runs user SQL.
"""

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from app.config import Settings

type AdminPool = AsyncConnectionPool[AsyncConnection[TupleRow]]


def create_admin_pool(settings: Settings) -> AdminPool:
    """Create (but do not open) the admin pool. Connections are in autocommit mode:
    multi-statement operations use explicit `conn.transaction()` blocks."""
    return AsyncConnectionPool(
        settings.admin_conninfo(),
        min_size=1,
        max_size=10,
        kwargs={"autocommit": True},
        open=False,
        name="admin",
    )
