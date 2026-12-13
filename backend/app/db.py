"""Database connections and credentials.

The admin pool belongs to the control plane (`sandbox_admin`) and never runs user SQL.
User SQL runs on short-lived connections that log in as the session's own role.
"""

import hashlib
import hmac
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from app.config import Settings

type AdminPool = AsyncConnectionPool[AsyncConnection[TupleRow]]

# Control-plane statements are short; these stop an admin connection from waiting forever on
# a lock or a stuck statement. The statement timeout leaves room for pg_terminate_backend's
# 2 s wait in drop_session.
ADMIN_LOCK_TIMEOUT_MS = 5000
ADMIN_STATEMENT_TIMEOUT_MS = 30000


def create_admin_pool(settings: Settings) -> AdminPool:
    """Create (but do not open) the admin pool. Connections are in autocommit mode:
    multi-statement operations use explicit `conn.transaction()` blocks."""
    return AsyncConnectionPool(
        settings.admin_conninfo(),
        min_size=1,
        max_size=10,
        kwargs={
            "autocommit": True,
            "options": (
                f"-c lock_timeout={ADMIN_LOCK_TIMEOUT_MS} "
                f"-c statement_timeout={ADMIN_STATEMENT_TIMEOUT_MS}"
            ),
        },
        open=False,
        name="admin",
    )


def role_password(settings: Settings, session_id: UUID) -> str:
    """Password of a session's role, derived on demand so it never has to be stored."""
    key = settings.server_secret.get_secret_value().encode()
    return hmac.new(key, session_id.bytes, hashlib.sha256).hexdigest()
