"""Database connections and credentials.

The admin pool belongs to the control plane (`sandbox_admin`) and never runs user SQL.
User SQL runs on short-lived connections that log in as the session's own role.
"""

import hashlib
import hmac
import re
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.adapt import AdaptersMap
from psycopg.rows import TupleRow
from psycopg.types.string import TextLoader
from psycopg_pool import AsyncConnectionPool

from app.config import Settings

type AdminPool = AsyncConnectionPool[AsyncConnection[TupleRow]]

SCHEMA_NAME = re.compile(r"sandbox_[0-9a-f]{32}")

# Control-plane statements are short; these stop an admin connection from waiting forever on
# a lock or a stuck statement. The statement timeout leaves room for pg_terminate_backend's
# 2 s wait in drop_session.
ADMIN_LOCK_TIMEOUT_MS = 5000
ADMIN_STATEMENT_TIMEOUT_MS = 30000


# Result types that have a JSON equivalent. Everything else stays PostgreSQL text.
NATIVE_RESULT_TYPES = {"bool", "int2", "int4", "int8", "float4", "float8"}


def _text_result_adapters() -> AdaptersMap:
    """Load results as PostgreSQL prints them. Python objects would lose information
    (`str([1, None])` is not `{1,NULL}`) or fail outright (`'infinity'::date`)."""
    adapters = AdaptersMap(psycopg.adapters)
    for info in psycopg.adapters.types:
        if info.name not in NATIVE_RESULT_TYPES:
            adapters.register_loader(info.oid, TextLoader)
        if info.array_oid:
            adapters.register_loader(info.array_oid, TextLoader)
    return adapters


RESULT_ADAPTERS = _text_result_adapters()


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


def sandbox_key(settings: Settings, session_id: UUID) -> str:
    """The part shared by a sandbox's role and schema name.

    Every sandbox can list all roles and schemas, and the session ID is the API's only
    credential, so names must not reveal it. The label keeps this value unrelated to
    `role_password`, which uses the same secret.
    """
    key = settings.server_secret.get_secret_value().encode()
    return hmac.new(key, b"sandbox-name:" + session_id.bytes, hashlib.sha256).hexdigest()[:32]


def role_name(settings: Settings, session_id: UUID) -> str:
    return f"sb_{sandbox_key(settings, session_id)}"


def schema_name(settings: Settings, session_id: UUID) -> str:
    return f"sandbox_{sandbox_key(settings, session_id)}"


def runner_options(settings: Settings, session_id: UUID) -> str:
    """Startup options pinning the runner's limits and search path.

    Startup options take precedence over `ALTER ROLE ... SET` defaults, so a sandbox that
    changes its own role settings cannot loosen its limits for later runs. The value is built
    only from validated integers and a regex-checked schema name, so it needs no escaping.
    """
    schema = schema_name(settings, session_id)
    if not SCHEMA_NAME.fullmatch(schema):
        raise ValueError(f"invalid sandbox schema name: {schema!r}")
    timeouts = {
        "statement_timeout": settings.statement_timeout_ms,
        "lock_timeout": settings.lock_timeout_ms,
        "idle_in_transaction_session_timeout": settings.idle_in_transaction_timeout_ms,
    }
    options = [f"-c {name}={int(value)}" for name, value in timeouts.items()]
    options.append(f"-c search_path={schema}")
    return " ".join(options)


async def connect_runner(settings: Settings, session_id: UUID) -> AsyncConnection[TupleRow]:
    """Open a short-lived connection that runs user SQL, logged in as the session's own role
    (never the admin role). Not in autocommit mode: one run is one transaction."""
    return await AsyncConnection.connect(
        settings.conninfo(role_name(settings, session_id), role_password(settings, session_id)),
        autocommit=False,
        options=runner_options(settings, session_id),
        context=RESULT_ADAPTERS,
    )
