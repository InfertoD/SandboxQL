"""Session lifecycle: one PostgreSQL role plus one schema per visitor (SPEC.md §6.1).

create  -> role sb_<key> (LOGIN, in sandbox_users) + schema sandbox_<key> + session row
touch   -> slide expires_at (idle TTL), capped by the max lifetime
reset   -> drop and recreate the schema, keep the role
drop    -> block logins, kill connections, drop schema + role + row
reaper  -> drop expired sessions and any role/schema left without a session row

<key> is derived from the session ID but does not reveal it, see db.sandbox_key().
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import LiteralString
from uuid import UUID, uuid4

from psycopg import AsyncConnection, sql
from psycopg.rows import TupleRow, class_row

from app.config import Settings
from app.db import AdminPool, role_name, role_password, sandbox_key, schema_name

logger = logging.getLogger(__name__)

SANDBOX_KEY = re.compile(r"[0-9a-f]{32}")


class SessionNotFound(Exception):
    """The session does not exist or has expired."""


class SessionLimitReached(Exception):
    """The maximum number of active sessions is reached."""


@dataclass(frozen=True, slots=True)
class Session:
    id: UUID
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime


SESSION_COLUMNS = "id, created_at, last_used_at, expires_at"


async def create_session(pool: AdminPool, settings: Settings) -> Session:
    session_id = uuid4()
    role = sql.Identifier(role_name(settings, session_id))
    schema = sql.Identifier(schema_name(settings, session_id))

    async with pool.connection() as conn, conn.transaction():
        # Serializes creation so the cap cannot be raced. A table lock rather than an advisory
        # lock: advisory locks are database-wide, so a sandbox could hold the key and stall
        # creation, while sandbox roles have no privilege to lock this table.
        await conn.execute("LOCK TABLE app.sandbox_sessions IN SHARE ROW EXCLUSIVE MODE")
        cur = await conn.execute(
            "SELECT count(*) FROM app.sandbox_sessions WHERE expires_at > now()"
        )
        row = await cur.fetchone()
        if row is None or row[0] >= settings.max_active_sessions:
            raise SessionLimitReached

        # Utility statements cannot take bind parameters, so values are composed as literals.
        await conn.execute(
            sql.SQL(
                "CREATE ROLE {role} LOGIN PASSWORD {password} "
                "CONNECTION LIMIT {limit} IN ROLE sandbox_users"
            ).format(
                role=role,
                password=sql.Literal(role_password(settings, session_id)),
                limit=sql.Literal(settings.role_connection_limit),
            )
        )
        await _apply_role_settings(conn, session_id, settings)
        await conn.execute(sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(schema, role))

        idle_ttl = min(settings.session_idle_ttl_seconds, settings.session_max_lifetime_seconds)
        return await _fetch_session(
            conn,
            f"INSERT INTO app.sandbox_sessions (id, expires_at) VALUES (%s, now() + %s) "
            f"RETURNING {SESSION_COLUMNS}",
            (session_id, timedelta(seconds=idle_ttl)),
        )


async def get_session(pool: AdminPool, session_id: UUID) -> Session:
    async with pool.connection() as conn:
        return await _fetch_session(
            conn,
            f"SELECT {SESSION_COLUMNS} FROM app.sandbox_sessions "
            f"WHERE id = %s AND expires_at > now()",
            (session_id,),
        )


async def touch_session(pool: AdminPool, session_id: UUID, settings: Settings) -> Session:
    """Mark the session as used: expiry slides to now + idle TTL, capped by the max lifetime."""
    async with pool.connection() as conn:
        return await _touch(conn, session_id, settings)


async def reset_session(pool: AdminPool, session_id: UUID, settings: Settings) -> Session:
    schema = sql.Identifier(schema_name(settings, session_id))
    role = sql.Identifier(role_name(settings, session_id))

    async with pool.connection() as conn, conn.transaction():
        session = await _touch(conn, session_id, settings)
        await conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(schema))
        await conn.execute(sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(schema, role))
        # A role may change its own settings (ALTER ROLE CURRENT_USER SET ...); start clean.
        await conn.execute(sql.SQL("ALTER ROLE {} RESET ALL").format(role))
        await conn.execute(
            sql.SQL("ALTER ROLE {} IN DATABASE {} RESET ALL").format(
                role, sql.Identifier(settings.db_name)
            )
        )
        await _apply_role_settings(conn, session_id, settings)
        return session


async def end_connections(pool: AdminPool, session_id: UUID, settings: Settings) -> None:
    """Stop whatever runs as the session's role; its transactions roll back."""
    async with pool.connection() as conn:
        await _end_connections(conn, role_name(settings, session_id))


async def drop_session(pool: AdminPool, session_id: UUID, settings: Settings) -> None:
    """Drop a session immediately, whether or not it has already expired."""
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT 1 FROM app.sandbox_sessions WHERE id = %s", (session_id,))
        if await cur.fetchone() is None:
            raise SessionNotFound
        await _drop_sandbox(conn, sandbox_key(settings, session_id), session_id)


async def reap_once(pool: AdminPool, settings: Settings) -> int:
    """Drop expired sessions and orphans (a sandbox role or schema with no session row, e.g.
    after a crash). Returns how many sandboxes were dropped."""
    async with pool.connection() as conn:
        # The order matters. A session's role, schema and row are committed together, so every
        # live sandbox found here has its row by the time the rows are read. The other way
        # round, a session created in between would look like an orphan.
        cur = await conn.execute(
            """
            SELECT substring(nspname FROM 9) FROM pg_namespace
            WHERE nspname ~ '^sandbox_[0-9a-f]{32}$'
            UNION
            SELECT substring(rolname FROM 4) FROM pg_roles
            WHERE rolname ~ '^sb_[0-9a-f]{32}$'
            """
        )
        found = {key for (key,) in await cur.fetchall()}
        cur = await conn.execute("SELECT id, expires_at <= now() FROM app.sandbox_sessions")
        rows = [(sandbox_key(settings, id_), id_, expired) for id_, expired in await cur.fetchall()]

        to_drop: list[tuple[str, UUID | None]] = [(key, id_) for key, id_, exp in rows if exp]
        to_drop += [(key, None) for key in found - {key for key, _, _ in rows}]

        dropped = 0
        for key, session_id in to_drop:
            try:
                await _drop_sandbox(conn, key, session_id)
                dropped += 1
            except Exception:
                logger.exception("failed to drop sandbox_%s", key)
        return dropped


async def run_reaper(pool: AdminPool, settings: Settings) -> None:
    """Background task started from the app lifespan; runs until cancelled."""
    while True:
        try:
            dropped = await reap_once(pool, settings)
            if dropped:
                logger.info("reaper dropped %d sandbox(es)", dropped)
        except Exception:
            logger.exception("reaper iteration failed")
        await asyncio.sleep(settings.reaper_interval_seconds)


# ---------------------------------------------------------------- helpers


async def _fetch_session(
    conn: AsyncConnection[TupleRow], query: LiteralString, params: tuple[object, ...]
) -> Session:
    async with conn.cursor(row_factory=class_row(Session)) as cur:
        await cur.execute(query, params)
        session = await cur.fetchone()
    if session is None:
        raise SessionNotFound
    return session


async def _apply_role_settings(
    conn: AsyncConnection[TupleRow], session_id: UUID, settings: Settings
) -> None:
    """Role defaults for direct logins. Runner connections also pin these (and more) through
    startup options, which take precedence, see db.runner_options()."""
    role = sql.Identifier(role_name(settings, session_id))
    for setting, value in (
        ("search_path", sql.Identifier(schema_name(settings, session_id))),
        ("statement_timeout", sql.Literal(f"{settings.statement_timeout_ms}ms")),
        ("lock_timeout", sql.Literal(f"{settings.lock_timeout_ms}ms")),
    ):
        await conn.execute(
            sql.SQL("ALTER ROLE {} SET {} = {}").format(role, sql.Identifier(setting), value)
        )


async def _touch(conn: AsyncConnection[TupleRow], session_id: UUID, settings: Settings) -> Session:
    return await _fetch_session(
        conn,
        f"UPDATE app.sandbox_sessions "
        f"SET last_used_at = now(), expires_at = LEAST(now() + %s, created_at + %s) "
        f"WHERE id = %s AND expires_at > now() "
        f"RETURNING {SESSION_COLUMNS}",
        (
            timedelta(seconds=settings.session_idle_ttl_seconds),
            timedelta(seconds=settings.session_max_lifetime_seconds),
            session_id,
        ),
    )


async def _end_connections(conn: AsyncConnection[TupleRow], role: str) -> None:
    """Waits up to 2 s for each connection to exit, so that its locks are gone."""
    await conn.execute(
        "SELECT pg_terminate_backend(pid, 2000) FROM pg_stat_activity WHERE usename = %s", (role,)
    )


async def _drop_sandbox(conn: AsyncConnection[TupleRow], key: str, session_id: UUID | None) -> None:
    """Remove everything that belongs to one sandbox. Safe to call on partial leftovers.
    Orphans have no session row, so no `session_id` either."""
    if not SANDBOX_KEY.fullmatch(key):
        raise ValueError(f"invalid sandbox key: {key!r}")
    role_str = f"sb_{key}"
    role = sql.Identifier(role_str)

    cur = await conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role_str,))
    role_exists = await cur.fetchone() is not None
    if role_exists:
        # Block new logins first, then end existing connections.
        await conn.execute(sql.SQL("ALTER ROLE {} NOLOGIN").format(role))
        await _end_connections(conn, role_str)

    async with conn.transaction():
        await conn.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(f"sandbox_{key}"))
        )
        if role_exists:
            await conn.execute(sql.SQL("DROP OWNED BY {}").format(role))
            await conn.execute(sql.SQL("DROP ROLE {}").format(role))
        if session_id:
            await conn.execute("DELETE FROM app.sandbox_sessions WHERE id = %s", (session_id,))
