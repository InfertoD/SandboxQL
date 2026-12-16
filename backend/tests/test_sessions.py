"""Session lifecycle: provisioning, isolation, expiry, reset, drop and the reaper (PLAN.md P1)."""

import asyncio
import contextlib
import re
from collections.abc import Callable
from datetime import timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import errors, sql
from pydantic import SecretStr

from app import sessions
from app.config import Settings
from app.db import AdminPool, connect_runner, role_name, role_password, schema_name
from app.sessions import SessionLimitReached, SessionNotFound

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("clean_sandboxes")]

ConnectAs = Callable[[UUID], psycopg.Connection]


def expire(admin_conn: psycopg.Connection, session_id: UUID) -> None:
    admin_conn.execute(
        "UPDATE app.sandbox_sessions SET expires_at = now() - interval '1 second' WHERE id = %s",
        (session_id,),
    )


def role_exists(admin_conn: psycopg.Connection, role: str) -> bool:
    return (
        admin_conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        is not None
    )


def schema_exists(admin_conn: psycopg.Connection, schema: str) -> bool:
    query = "SELECT 1 FROM pg_namespace WHERE nspname = %s"
    return admin_conn.execute(query, (schema,)).fetchone() is not None


def session_row_exists(admin_conn: psycopg.Connection, session_id: UUID) -> bool:
    query = "SELECT 1 FROM app.sandbox_sessions WHERE id = %s"
    return admin_conn.execute(query, (session_id,)).fetchone() is not None


# ---------------------------------------------------------------- naming


def test_names_are_deterministic_and_depend_on_the_id_and_the_secret(settings: Settings) -> None:
    session_id = uuid4()
    other_secret = settings.model_copy(update={"server_secret": SecretStr("y" * 32)})

    assert re.fullmatch("sb_[0-9a-f]{32}", role_name(settings, session_id))
    assert re.fullmatch("sandbox_[0-9a-f]{32}", schema_name(settings, session_id))
    for name in (role_name, schema_name):
        assert name(settings, session_id) == name(settings, session_id)
        assert name(settings, session_id) != name(settings, uuid4())
        assert name(settings, session_id) != name(other_secret, session_id)


def test_role_password_is_deterministic_and_secret_dependent(settings: Settings) -> None:
    session_id = uuid4()
    other_secret = settings.model_copy(update={"server_secret": SecretStr("y" * 32)})

    assert role_password(settings, session_id) == role_password(settings, session_id)
    assert role_password(settings, session_id) != role_password(settings, uuid4())
    assert role_password(settings, session_id) != role_password(other_secret, session_id)


def test_names_reveal_neither_the_session_id_nor_the_password(settings: Settings) -> None:
    session_id = UUID("12345678-1234-5678-1234-567812345678")
    password = role_password(settings, session_id)

    name = role_name(settings, session_id).removeprefix("sb_")

    assert session_id.hex not in name
    # Any shared run of 8 hex digits would mean the two values have material in common.
    assert not any(name[i : i + 8] in password for i in range(len(name) - 7))


# ---------------------------------------------------------------- create


async def test_create_returns_session_with_idle_expiry(pool: AdminPool, settings: Settings) -> None:
    session = await sessions.create_session(pool, settings)

    assert session.expires_at - session.created_at == timedelta(
        seconds=settings.session_idle_ttl_seconds
    )


async def test_create_provisions_a_restricted_login_role(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    session = await sessions.create_session(pool, settings)

    row = admin_conn.execute(
        "SELECT rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolconnlimit "
        "FROM pg_roles WHERE rolname = %s",
        (role_name(settings, session.id),),
    ).fetchone()
    assert row == (True, False, False, False, False, settings.role_connection_limit)

    memberships = admin_conn.execute(
        "SELECT g.rolname FROM pg_auth_members m "
        "JOIN pg_roles g ON g.oid = m.roleid JOIN pg_roles r ON r.oid = m.member "
        "WHERE r.rolname = %s",
        (role_name(settings, session.id),),
    ).fetchall()
    assert memberships == [("sandbox_users",)]


async def test_create_provisions_a_schema_owned_by_the_session_role(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    session = await sessions.create_session(pool, settings)

    owner = admin_conn.execute(
        "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = %s",
        (schema_name(settings, session.id),),
    ).fetchone()
    assert owner == (role_name(settings, session.id),)


async def test_session_role_logs_in_with_its_derived_password_and_settings(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)

    conn = connect_as_session(session.id)

    assert conn.execute("SHOW search_path").fetchone() == (schema_name(settings, session.id),)
    # pg_settings reports these in their base unit (ms); SHOW would round "2000ms" to "2s".
    timeouts: dict[str, str] = dict(
        conn.execute(
            "SELECT name, setting FROM pg_settings "
            "WHERE name IN ('statement_timeout', 'lock_timeout')"
        ).fetchall()
    )
    assert timeouts == {
        "statement_timeout": str(settings.statement_timeout_ms),
        "lock_timeout": str(settings.lock_timeout_ms),
    }


async def test_session_role_creates_objects_in_its_own_schema(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)
    conn = connect_as_session(session.id)

    conn.execute("CREATE TABLE books (id int PRIMARY KEY)")

    assert conn.execute(
        "SELECT schemaname FROM pg_tables WHERE tablename = 'books'"
    ).fetchone() == (schema_name(settings, session.id),)


async def test_wrong_password_is_rejected(pool: AdminPool, settings: Settings) -> None:
    session = await sessions.create_session(pool, settings)
    wrong = settings.model_copy(update={"server_secret": SecretStr("z" * 32)})

    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(
            settings.conninfo(role_name(settings, session.id), role_password(wrong, session.id))
        )


async def test_create_fails_when_active_session_cap_is_reached(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    capped = settings.model_copy(update={"max_active_sessions": 2})
    first = await sessions.create_session(pool, capped)
    await sessions.create_session(pool, capped)

    with pytest.raises(SessionLimitReached):
        await sessions.create_session(pool, capped)

    expire(admin_conn, first.id)  # expired sessions no longer count
    await sessions.create_session(pool, capped)


async def test_concurrent_creates_never_exceed_the_cap(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    capped = settings.model_copy(update={"max_active_sessions": 3})

    results = await asyncio.gather(
        *(sessions.create_session(pool, capped) for _ in range(6)), return_exceptions=True
    )

    created = [r for r in results if isinstance(r, sessions.Session)]
    refused = [r for r in results if isinstance(r, SessionLimitReached)]
    assert (len(created), len(refused)) == (3, 3)
    assert admin_conn.execute("SELECT count(*) FROM app.sandbox_sessions").fetchone() == (3,)


async def test_a_sandbox_holding_advisory_locks_does_not_block_creation(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)
    conn = connect_as_session(session.id)
    # The key the creation lock used to be, plus an arbitrary one. Since the init script
    # revokes the advisory lock functions, taking them may also fail outright: either way,
    # a sandbox must not be able to stall session creation.
    for key in (0x5A4D_B0C5, 1):
        with contextlib.suppress(errors.InsufficientPrivilege):
            conn.execute("SELECT pg_advisory_lock(%s)", (key,))

    await asyncio.wait_for(sessions.create_session(pool, settings), timeout=5)


async def test_a_sandbox_cannot_lock_the_sessions_table(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)
    conn = connect_as_session(session.id)

    with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
        conn.execute("LOCK TABLE app.sandbox_sessions IN SHARE ROW EXCLUSIVE MODE")


async def test_admin_pool_connections_have_timeouts(pool: AdminPool) -> None:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT name, setting FROM pg_settings "
            "WHERE name IN ('statement_timeout', 'lock_timeout')"
        )
        timeouts: dict[str, str] = dict(await cur.fetchall())

    assert int(timeouts["lock_timeout"]) > 0
    assert int(timeouts["statement_timeout"]) > 0


async def test_failed_create_leaves_nothing_behind(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    capped = settings.model_copy(update={"max_active_sessions": 0})

    with pytest.raises(SessionLimitReached):
        await sessions.create_session(pool, capped)

    assert admin_conn.execute("SELECT count(*) FROM app.sandbox_sessions").fetchone() == (0,)
    assert admin_conn.execute(
        "SELECT count(*) FROM pg_roles WHERE rolname LIKE 'sb\\_%'"
    ).fetchone() == (0,)


# ---------------------------------------------------------------- isolation


async def test_sessions_cannot_read_or_write_each_other(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    alice = await sessions.create_session(pool, settings)
    bob = await sessions.create_session(pool, settings)
    connect_as_session(alice.id).execute("CREATE TABLE secrets (v text)")
    bob_conn = connect_as_session(bob.id)
    alice_table = sql.Identifier(schema_name(settings, alice.id), "secrets")

    with pytest.raises(errors.InsufficientPrivilege):
        bob_conn.execute(sql.SQL("SELECT * FROM {}").format(alice_table))
    with pytest.raises(errors.InsufficientPrivilege):
        bob_conn.execute(
            sql.SQL("CREATE TABLE {} (v text)").format(
                sql.Identifier(schema_name(settings, alice.id), "intruder")
            )
        )


async def test_session_cannot_read_the_sessions_table(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)

    with pytest.raises(errors.InsufficientPrivilege):
        connect_as_session(session.id).execute("SELECT * FROM app.sandbox_sessions")


async def test_session_cannot_create_in_public_or_temp(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)
    conn = connect_as_session(session.id)

    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("CREATE TABLE public.x (id int)")
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("CREATE TEMP TABLE x (id int)")


@pytest.mark.parametrize(
    "query",
    [
        "SELECT lo_from_bytea(0, 'x')",  # large objects live outside the schema quota
        "SELECT lo_create(0)",
        "SELECT lo_creat(-1)",
        "SELECT pg_advisory_lock(1)",  # advisory locks are shared by the whole database
        "SELECT pg_advisory_xact_lock(1)",
        "SELECT pg_try_advisory_lock(1)",
        "SELECT pg_advisory_lock_shared(1, 2)",
        # these three change limits, hold a run slot, or message other sandboxes
        "SELECT set_config('statement_timeout', '0', false)",
        "UPDATE pg_settings SET setting = '0' WHERE name = 'statement_timeout'",
        "SELECT pg_sleep(0)",
        "SELECT pg_sleep_for('0 s')",
        "SELECT pg_sleep_until(now())",
        "SELECT x.pg_sleep FROM abs(0::float8) x",
        "SELECT pg_notify('channel', 'x')",
    ],
)
async def test_session_role_cannot_use_revoked_features_even_without_the_validator(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs, query: str
) -> None:
    session = await sessions.create_session(pool, settings)

    with pytest.raises(errors.InsufficientPrivilege):
        connect_as_session(session.id).execute(query)


# ---------------------------------------------------------------- runner connections


async def runner_settings(conn: psycopg.AsyncConnection) -> dict[str, str]:
    cur = await conn.execute(
        "SELECT name, setting FROM pg_settings WHERE name IN "
        "('statement_timeout', 'lock_timeout', 'idle_in_transaction_session_timeout', "
        "'search_path')"
    )
    return dict(await cur.fetchall())


async def test_runner_connection_logs_in_as_the_session_role_with_pinned_settings(
    pool: AdminPool, settings: Settings
) -> None:
    session = await sessions.create_session(pool, settings)

    async with await connect_runner(settings, session.id) as conn:
        cur = await conn.execute("SELECT current_user, session_user")
        assert await cur.fetchone() == (role_name(settings, session.id),) * 2
        assert conn.autocommit is False
        assert await runner_settings(conn) == {
            "statement_timeout": str(settings.statement_timeout_ms),
            "lock_timeout": str(settings.lock_timeout_ms),
            "idle_in_transaction_session_timeout": str(settings.idle_in_transaction_timeout_ms),
            "search_path": schema_name(settings, session.id),
        }


async def test_runner_settings_ignore_role_settings_changed_by_the_sandbox(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)
    conn = connect_as_session(session.id)
    conn.execute("ALTER ROLE CURRENT_USER SET statement_timeout = 0")
    conn.execute("ALTER ROLE CURRENT_USER SET lock_timeout = 0")
    conn.execute("ALTER ROLE CURRENT_USER SET idle_in_transaction_session_timeout = 0")
    conn.execute("ALTER ROLE CURRENT_USER SET search_path = public")
    conn.execute("ALTER ROLE CURRENT_USER IN DATABASE sandbox SET statement_timeout = 0")

    async with await connect_runner(settings, session.id) as runner:
        assert await runner_settings(runner) == {
            "statement_timeout": str(settings.statement_timeout_ms),
            "lock_timeout": str(settings.lock_timeout_ms),
            "idle_in_transaction_session_timeout": str(settings.idle_in_transaction_timeout_ms),
            "search_path": schema_name(settings, session.id),
        }


# ---------------------------------------------------------------- get / touch


async def test_get_returns_an_active_session(pool: AdminPool, settings: Settings) -> None:
    created = await sessions.create_session(pool, settings)

    assert await sessions.get_session(pool, created.id) == created


async def test_get_unknown_session_raises(pool: AdminPool) -> None:
    with pytest.raises(SessionNotFound):
        await sessions.get_session(pool, uuid4())


async def test_get_expired_session_raises(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    session = await sessions.create_session(pool, settings)
    expire(admin_conn, session.id)

    with pytest.raises(SessionNotFound):
        await sessions.get_session(pool, session.id)


async def test_touch_slides_the_expiry_forward(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    session = await sessions.create_session(pool, settings)
    admin_conn.execute(
        "UPDATE app.sandbox_sessions SET created_at = created_at - interval '10 minutes', "
        "expires_at = expires_at - interval '10 minutes' WHERE id = %s",
        (session.id,),
    )

    touched = await sessions.touch_session(pool, session.id, settings)

    assert touched.expires_at > session.expires_at - timedelta(minutes=10)
    assert touched.expires_at - touched.last_used_at == timedelta(
        seconds=settings.session_idle_ttl_seconds
    )


async def test_touch_never_extends_past_the_max_lifetime(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    session = await sessions.create_session(pool, settings)
    admin_conn.execute(
        "UPDATE app.sandbox_sessions SET created_at = now() - %s WHERE id = %s",
        (timedelta(seconds=settings.session_max_lifetime_seconds - 60), session.id),
    )

    touched = await sessions.touch_session(pool, session.id, settings)

    assert touched.expires_at - touched.created_at == timedelta(
        seconds=settings.session_max_lifetime_seconds
    )


async def test_touch_expired_session_raises(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    session = await sessions.create_session(pool, settings)
    expire(admin_conn, session.id)

    with pytest.raises(SessionNotFound):
        await sessions.touch_session(pool, session.id, settings)


# ---------------------------------------------------------------- reset


async def test_reset_removes_all_objects_and_keeps_the_session_usable(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)
    with connect_as_session(session.id) as conn:
        conn.execute("CREATE TABLE a (id int PRIMARY KEY)")
        conn.execute("CREATE TABLE b (a_id int REFERENCES a)")
        conn.execute("CREATE VIEW v AS SELECT * FROM a")

    await sessions.reset_session(pool, session.id, settings)

    conn = connect_as_session(session.id)
    assert conn.execute(
        "SELECT count(*) FROM pg_class WHERE relnamespace = %s::regnamespace",
        (schema_name(settings, session.id),),
    ).fetchone() == (0,)
    conn.execute("CREATE TABLE a (id int)")  # still owns its schema


async def test_reset_restores_the_role_settings(
    pool: AdminPool,
    settings: Settings,
    connect_as_session: ConnectAs,
    admin_conn: psycopg.Connection,
) -> None:
    session = await sessions.create_session(pool, settings)
    with connect_as_session(session.id) as conn:
        conn.execute("ALTER ROLE CURRENT_USER SET statement_timeout = 0")
        conn.execute("ALTER ROLE CURRENT_USER SET work_mem = '1GB'")
        conn.execute("ALTER ROLE CURRENT_USER IN DATABASE sandbox SET lock_timeout = 0")

    await sessions.reset_session(pool, session.id, settings)

    rows = admin_conn.execute(
        "SELECT setdatabase, setconfig FROM pg_db_role_setting WHERE setrole = %s::regrole",
        (role_name(settings, session.id),),
    ).fetchall()
    assert len(rows) == 1
    database, config = rows[0]
    assert database == 0  # no per-database overrides survive
    assert set(config) == {
        f"search_path={schema_name(settings, session.id)}",
        f"statement_timeout={settings.statement_timeout_ms}ms",
        f"lock_timeout={settings.lock_timeout_ms}ms",
    }


async def test_reset_unknown_session_raises(pool: AdminPool, settings: Settings) -> None:
    with pytest.raises(SessionNotFound):
        await sessions.reset_session(pool, uuid4(), settings)


# ---------------------------------------------------------------- drop


async def test_drop_removes_role_schema_and_row(
    pool: AdminPool,
    settings: Settings,
    admin_conn: psycopg.Connection,
    connect_as_session: ConnectAs,
) -> None:
    session = await sessions.create_session(pool, settings)
    with connect_as_session(session.id) as conn:
        conn.execute("CREATE TABLE t (id int)")

    await sessions.drop_session(pool, session.id, settings)

    assert not role_exists(admin_conn, role_name(settings, session.id))
    assert not schema_exists(admin_conn, schema_name(settings, session.id))
    assert not session_row_exists(admin_conn, session.id)


async def test_drop_terminates_open_connections_of_the_session(
    pool: AdminPool, settings: Settings, connect_as_session: ConnectAs
) -> None:
    session = await sessions.create_session(pool, settings)
    conn = connect_as_session(session.id)

    await sessions.drop_session(pool, session.id, settings)

    with pytest.raises(psycopg.OperationalError):
        conn.execute("SELECT 1")


async def test_drop_unknown_session_raises(pool: AdminPool, settings: Settings) -> None:
    with pytest.raises(SessionNotFound):
        await sessions.drop_session(pool, uuid4(), settings)


# ---------------------------------------------------------------- reaper


async def test_reap_drops_expired_sessions_only(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    expired = await sessions.create_session(pool, settings)
    active = await sessions.create_session(pool, settings)
    expire(admin_conn, expired.id)

    dropped = await sessions.reap_once(pool, settings)

    assert dropped == 1
    assert not role_exists(admin_conn, role_name(settings, expired.id))
    assert not schema_exists(admin_conn, schema_name(settings, expired.id))
    assert not session_row_exists(admin_conn, expired.id)
    assert role_exists(admin_conn, role_name(settings, active.id))
    assert session_row_exists(admin_conn, active.id)


async def test_reap_sweeps_orphaned_roles_and_schemas(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    active = await sessions.create_session(pool, settings)
    orphan_role, orphan_schema = uuid4(), uuid4()
    admin_conn.execute(
        sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role_name(settings, orphan_role)))
    )
    admin_conn.execute(
        sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name(settings, orphan_schema)))
    )
    admin_conn.execute("CREATE SCHEMA unrelated_schema")
    try:
        dropped = await sessions.reap_once(pool, settings)

        assert dropped == 2
        assert not role_exists(admin_conn, role_name(settings, orphan_role))
        assert not schema_exists(admin_conn, schema_name(settings, orphan_schema))
        assert schema_exists(admin_conn, "unrelated_schema")
        assert role_exists(admin_conn, role_name(settings, active.id))
        assert schema_exists(admin_conn, schema_name(settings, active.id))
    finally:
        admin_conn.execute("DROP SCHEMA IF EXISTS unrelated_schema")


async def test_reap_drops_an_expired_row_whose_role_and_schema_are_gone(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    session = await sessions.create_session(pool, settings)
    admin_conn.execute(
        sql.SQL("DROP SCHEMA {}").format(sql.Identifier(schema_name(settings, session.id)))
    )
    role = sql.Identifier(role_name(settings, session.id))
    admin_conn.execute(sql.SQL("DROP OWNED BY {}").format(role))
    admin_conn.execute(sql.SQL("DROP ROLE {}").format(role))
    expire(admin_conn, session.id)

    assert await sessions.reap_once(pool, settings) == 1

    assert not session_row_exists(admin_conn, session.id)


async def test_reap_never_mistakes_a_session_being_created_for_an_orphan(
    pool: AdminPool, settings: Settings, admin_conn: psycopg.Connection
) -> None:
    created, dropped = await asyncio.gather(
        asyncio.gather(*(sessions.create_session(pool, settings) for _ in range(10))),
        asyncio.gather(*(sessions.reap_once(pool, settings) for _ in range(10))),
    )

    assert dropped == [0] * 10
    for session in created:
        assert role_exists(admin_conn, role_name(settings, session.id))
        assert schema_exists(admin_conn, schema_name(settings, session.id))
