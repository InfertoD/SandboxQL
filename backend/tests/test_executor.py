"""Running validated SQL in a sandbox (SPEC.md §4, §6.4, §7). Everything here runs against the
real PostgreSQL; nothing is mocked. Limits are lowered through settings to keep tests fast."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql as pgsql

from app import executor, sessions
from app.config import Settings
from app.db import AdminPool, connect_runner, role_name, schema_name
from app.executor import RunLimiter
from app.models import ExecuteResponse, StatementResult

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("clean_sandboxes")]

# Burns CPU without temp files; pg_sleep is not available to sandboxes.
SLOW_QUERY = "SELECT count(*) FROM generate_series(1, 100000) a, generate_series(1, 100000) b"


@dataclass
class Sandbox:
    id: UUID
    pool: AdminPool
    settings: Settings
    limiter: RunLimiter

    async def run(self, sql: str, **overrides: Any) -> ExecuteResponse:
        settings = self.settings.model_copy(update=overrides)
        return await executor.run_sql(self.pool, settings, self.limiter, self.id, sql)

    async def ok(self, sql: str, **overrides: Any) -> list[StatementResult]:
        """Run SQL that must succeed and return its statement results."""
        response = await self.run(sql, **overrides)
        assert response.error is None
        assert response.committed
        return response.results

    async def scalar(self, sql: str) -> object:
        return (await self.ok(sql))[0].rows[0][0]


@pytest.fixture
async def sandbox(pool: AdminPool, settings: Settings) -> Sandbox:
    session = await sessions.create_session(pool, settings)
    return Sandbox(session.id, pool, settings, RunLimiter(settings.max_concurrent_runs))


async def wait_until(condition: Callable[[], bool], message: str) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, message
        await asyncio.sleep(0.02)


def open_connections(admin_conn: psycopg.Connection, sandbox: Sandbox) -> int:
    row = admin_conn.execute(
        "SELECT count(*) FROM pg_stat_activity WHERE usename = %s",
        (role_name(sandbox.settings, sandbox.id),),
    ).fetchone()
    assert row is not None
    return int(row[0])


# ---------------------------------------------------------------- results


async def test_runs_statements_in_order_and_reports_each(sandbox: Sandbox) -> None:
    sql = (
        "CREATE TABLE t (id int, name text);\n"
        "INSERT INTO t VALUES (1, 'a'), (2, 'b');\n"
        "SELECT * FROM t"
    )

    created, inserted, selected = await sandbox.ok(sql)

    assert (created.index, created.statement_type, created.command_tag) == (
        0,
        "CREATE TABLE",
        "CREATE TABLE",
    )
    assert (created.row_count, created.columns, created.rows) == (None, [], [])
    assert (inserted.command_tag, inserted.row_count) == ("INSERT 0 2", 2)
    assert [(c.name, c.type_name) for c in selected.columns] == [
        ("id", "integer"),
        ("name", "text"),
    ]
    assert selected.rows == [[1, "a"], [2, "b"]]
    assert (selected.command_tag, selected.row_count) == ("SELECT 2", 2)
    assert sql[selected.range.start : selected.range.end] == "SELECT * FROM t"
    assert {r.status for r in (created, inserted, selected)} == {"ok"}
    assert all(r.duration_ms >= 0 for r in (created, inserted, selected))


async def test_committed_changes_are_there_in_the_next_run(sandbox: Sandbox) -> None:
    await sandbox.ok("CREATE TABLE t (id int); INSERT INTO t VALUES (7)")

    assert await sandbox.scalar("SELECT id FROM t") == 7


@pytest.mark.parametrize("sql", ["", "-- nothing to run", ";"])
async def test_empty_run_returns_nothing_and_commits_nothing(sandbox: Sandbox, sql: str) -> None:
    response = await sandbox.run(sql)

    assert (response.results, response.error, response.committed) == ([], None, False)


@pytest.mark.parametrize(
    ("sql", "tag"),
    [
        ("INSERT INTO t VALUES (3) RETURNING id", "INSERT 0 1"),
        ("UPDATE t SET id = id RETURNING id", "UPDATE 2"),
        ("DELETE FROM t RETURNING id", "DELETE 2"),
    ],
)
async def test_returning_gives_rows_and_the_write_tag(sandbox: Sandbox, sql: str, tag: str) -> None:
    await sandbox.ok("CREATE TABLE t (id int); INSERT INTO t VALUES (1), (2)")

    (result,) = await sandbox.ok(sql)

    assert result.command_tag == tag
    assert result.row_count == len(result.rows) == int(tag.split()[-1])


async def test_no_matching_rows_is_zero_not_null(sandbox: Sandbox) -> None:
    _, selected, updated = await sandbox.ok(
        "CREATE TABLE t (id int); SELECT * FROM t; UPDATE t SET id = 1"
    )

    assert [c.name for c in selected.columns] == ["id"]  # headers still show for an empty table
    assert (selected.rows, selected.row_count) == ([], 0)
    assert updated.row_count == 0


async def test_finding_headers_of_an_empty_result_does_not_run_it_twice(sandbox: Sandbox) -> None:
    """`nextval` would show a second execution, because sequences never roll back."""
    await sandbox.ok("CREATE SEQUENCE s")

    (result,) = await sandbox.ok("SELECT n FROM (SELECT nextval('s') AS n OFFSET 0) x WHERE n < 0")

    assert [(c.name, c.type_name) for c in result.columns] == [("n", "bigint")]
    assert await sandbox.scalar("SELECT nextval('s')") == 2


async def test_select_into_creates_a_table_and_returns_no_rows(sandbox: Sandbox) -> None:
    into, into_union = await sandbox.ok(
        "SELECT 1 AS a INTO t; SELECT 1 AS a INTO u UNION ALL SELECT 2"
    )

    assert (into.rows, into.command_tag) == ([], "SELECT 1")
    assert (into_union.rows, into_union.command_tag) == ([], "SELECT 2")


async def test_unusual_column_lists_are_kept(sandbox: Sandbox) -> None:
    duplicate, none = await sandbox.ok("SELECT 1 AS a, 2 AS a; SELECT")

    assert [c.name for c in duplicate.columns] == ["a", "a"]
    assert duplicate.rows == [[1, 2]]
    assert (none.columns, none.rows) == ([], [[]])


async def test_explain_analyze_returns_the_plan_and_really_runs(sandbox: Sandbox) -> None:
    _, plan = await sandbox.ok("CREATE TABLE t (id int); EXPLAIN ANALYZE INSERT INTO t VALUES (1)")

    assert "Insert on t" in str(plan.rows[0][0])
    assert await sandbox.scalar("SELECT count(*) FROM t") == 1


async def test_percent_signs_are_not_treated_as_parameters(sandbox: Sandbox) -> None:
    (result,) = await sandbox.ok("SELECT '100%', 'a%s', '%(x)s', 10 % 3")

    assert result.rows == [["100%", "a%s", "%(x)s", 1]]


# ---------------------------------------------------------------- cell values


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("NULL", None),
        ("true", True),
        ("42", 42),
        ("1.5::float8", 1.5),
        ("''", ""),
        ("'Привіт 😀'", "Привіт 😀"),
        pytest.param("9007199254740991::int8", 9007199254740991, id="largest-int-js-can-hold"),
        pytest.param("9007199254740993::int8", "9007199254740993", id="bigger-int-as-text"),
        pytest.param("'-9007199254740993'::int8", "-9007199254740993", id="negative-big-int"),
        pytest.param("'NaN'::float8", "NaN", id="nan-is-not-valid-json"),
        pytest.param("'-Infinity'::float8", "-Infinity", id="infinity-is-not-valid-json"),
        pytest.param("1.50::numeric", "1.50", id="numeric-keeps-its-scale"),
        pytest.param("DATE '2026-01-31'", "2026-01-31", id="date"),
        pytest.param("'infinity'::date", "infinity", id="date-python-cannot-represent"),
        pytest.param("INTERVAL '1 day 2 hours'", "1 day 02:00:00", id="interval"),
        pytest.param("""'{"a":  1}'::json""", '{"a":  1}', id="json-as-written"),
        pytest.param("ARRAY[1, NULL, 2]", "{1,NULL,2}", id="array"),
        pytest.param(r"'\xdead'::bytea", r"\xdead", id="bytea"),
        pytest.param("ROW(1, 'a')", "(1,a)", id="record"),
    ],
)
async def test_cell_values_are_json_safe_and_match_postgres_text(
    sandbox: Sandbox, expression: str, expected: object
) -> None:
    response = await sandbox.run(f"SELECT {expression}")

    value = ExecuteResponse.model_validate_json(response.model_dump_json()).results[0].rows[0][0]
    assert value == expected
    assert type(value) is type(expected)  # True == 1 in Python, but not for the user


async def test_column_types_use_readable_names(sandbox: Sandbox) -> None:
    *_, result = await sandbox.ok(
        "CREATE TYPE mood AS ENUM ('ok'); SELECT 'ok'::mood, 'x'::varchar(50), ARRAY[1]"
    )

    assert [c.type_name for c in result.columns] == ["mood", "character varying(50)", "integer[]"]


async def test_long_text_is_cut_only_above_the_limit(sandbox: Sandbox) -> None:
    (result,) = await sandbox.ok("SELECT repeat('x', 1000), repeat('y', 1001), repeat('я', 5000)")

    assert result.rows == [["x" * 1000, "y" * 1000, "я" * 1000]]


# ---------------------------------------------------------------- row cap


@pytest.mark.parametrize(
    ("available", "returned", "truncated"), [(499, 499, False), (500, 500, False), (501, 500, True)]
)
async def test_row_cap_boundary(
    sandbox: Sandbox, available: int, returned: int, truncated: bool
) -> None:
    (result,) = await sandbox.ok(f"SELECT generate_series(1, {available})")

    assert (len(result.rows), result.truncated) == (returned, truncated)
    assert result.row_count == available  # the real total, so the UI can say "500 of 501"


async def test_huge_result_is_cut_and_the_run_continues(sandbox: Sandbox) -> None:
    """SPEC §6.5 #13. The next statement proves the connection survives the discarded rows."""
    huge, after = await sandbox.ok(
        "SELECT generate_series(1, 1000000); SELECT 'still alive'",
        statement_timeout_ms=20_000,
        backstop_timeout_ms=20_000,
    )

    assert (len(huge.rows), huge.row_count, huge.truncated) == (500, 1_000_000, True)
    assert after.rows == [["still alive"]]


async def test_row_cap_on_returning_does_not_cut_the_write(sandbox: Sandbox) -> None:
    _, inserted = await sandbox.ok(
        "CREATE TABLE t (id int); INSERT INTO t SELECT generate_series(1, 600) RETURNING id"
    )

    assert (len(inserted.rows), inserted.row_count, inserted.truncated) == (500, 600, True)
    assert await sandbox.scalar("SELECT count(*) FROM t") == 600


# ---------------------------------------------------------------- errors and rollback


async def test_failure_rolls_back_everything_and_stops(sandbox: Sandbox) -> None:
    await sandbox.ok("CREATE TABLE kept (id int)")
    sql = "INSERT INTO kept VALUES (1); CREATE TABLE gone (id int); SELECT 1/0; SELECT 'never'"

    response = await sandbox.run(sql)

    assert not response.committed
    assert [r.status for r in response.results] == ["rolled_back", "rolled_back", "error"]
    assert response.error is not None
    assert response.error.sqlstate == "22012"
    assert response.error.message == "division by zero"
    assert response.error.statement_index == 2
    assert response.error.statement_range == response.results[2].range
    assert await sandbox.scalar("SELECT count(*) FROM kept") == 0
    assert await sandbox.scalar("SELECT to_regclass('gone')") is None


async def test_sandbox_works_normally_after_a_failed_run(sandbox: Sandbox) -> None:
    assert (await sandbox.run("SELECT * FROM missing")).error is not None

    assert await sandbox.scalar("SELECT 1") == 1


async def test_rejected_sql_never_touches_the_database(sandbox: Sandbox) -> None:
    response = await sandbox.run("CREATE TABLE t (id int); SET ROLE x")

    assert response.results == []
    assert not response.committed
    assert response.error is not None
    assert response.error.category == "forbidden"
    assert await sandbox.scalar("SELECT to_regclass('t')") is None


async def test_constraint_checked_at_commit_is_reported_not_raised(sandbox: Sandbox) -> None:
    """A deferred FK passes every statement and only fails on COMMIT itself."""
    response = await sandbox.run(
        "CREATE TABLE a (id int PRIMARY KEY);"
        "CREATE TABLE b (a_id int REFERENCES a DEFERRABLE INITIALLY DEFERRED);"
        "INSERT INTO b VALUES (1)"
    )

    assert not response.committed
    assert {r.status for r in response.results} == {"rolled_back"}
    assert response.error is not None
    assert response.error.sqlstate == "23503"
    assert response.error.statement_index is None  # no single statement is at fault


async def test_parameter_placeholder_is_an_error_not_a_crash(sandbox: Sandbox) -> None:
    response = await sandbox.run("SELECT $1")

    assert response.error is not None
    assert response.results[0].status == "error"


async def test_error_with_non_ascii_text_is_reported(sandbox: Sandbox) -> None:
    response = await sandbox.run('SELECT "стовпець"')

    assert response.error is not None
    assert "стовпець" in response.error.message


# ---------------------------------------------------------------- isolation


async def test_user_sql_runs_as_the_session_role(sandbox: Sandbox) -> None:
    (result,) = await sandbox.ok("SELECT current_user, session_user, current_schema()")

    role = role_name(sandbox.settings, sandbox.id)
    assert result.rows == [[role, role, schema_name(sandbox.settings, sandbox.id)]]


async def test_other_sandboxes_and_app_data_are_unreachable(
    sandbox: Sandbox, pool: AdminPool, settings: Settings
) -> None:
    other = await sessions.create_session(pool, settings)
    targets = [
        f"CREATE TABLE {schema_name(sandbox.settings, other.id)}.intruder (id int)",
        "SELECT * FROM app.sandbox_sessions",
        "CREATE TABLE public.x (id int)",
        "CREATE TEMP TABLE x (id int)",
    ]

    for sql in targets:
        response = await sandbox.run(sql)
        assert response.error is not None, sql
        assert response.error.sqlstate == "42501", sql


# ---------------------------------------------------------------- timeouts


async def test_statement_timeout_stops_a_slow_query(sandbox: Sandbox) -> None:
    response = await sandbox.run(f"SELECT 1; {SLOW_QUERY}", statement_timeout_ms=200)

    assert response.error is not None
    assert (response.error.category, response.error.sqlstate) == ("timeout", "57014")
    assert [r.status for r in response.results] == ["rolled_back", "error"]


async def test_backstop_stops_a_query_the_database_timeout_missed(
    sandbox: Sandbox, admin_conn: psycopg.Connection
) -> None:
    """The second line of defence: the database timeout is effectively off here."""
    started = time.monotonic()

    response = await sandbox.run(SLOW_QUERY, statement_timeout_ms=60_000, backstop_timeout_ms=300)

    assert time.monotonic() - started < 5
    assert response.error is not None
    assert response.error.category == "timeout"
    assert response.error.statement_index == 0
    await wait_until(
        lambda: open_connections(admin_conn, sandbox) == 0, "query kept running in PostgreSQL"
    )
    assert await sandbox.scalar("SELECT 1") == 1


# ---------------------------------------------------------------- quotas


async def test_storage_quota_rolls_the_run_back(sandbox: Sandbox) -> None:
    await sandbox.ok("CREATE TABLE t (v text)")

    response = await sandbox.run(
        "INSERT INTO t SELECT repeat('x', 1000) FROM generate_series(1, 20000)"
    )

    assert not response.committed
    assert response.error is not None
    assert (response.error.category, response.error.sqlstate) == ("limit", None)
    assert "10 MB" in response.error.message
    assert [r.status for r in response.results] == ["rolled_back"]
    assert await sandbox.scalar("SELECT count(*) FROM t") == 0


@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{insert}", id="insert"),
        pytest.param("WITH x AS ({insert} RETURNING 1) SELECT count(*) FROM x", id="inside-select"),
        pytest.param("EXPLAIN ANALYZE {insert}", id="explain-analyze"),
    ],
)
async def test_storage_quota_stops_the_run_at_the_first_breach(
    sandbox: Sandbox, template: str
) -> None:
    """Checked only at the end, 50 statements could fill the disk before being rolled back."""
    await sandbox.ok("CREATE TABLE t (v text)")
    insert = "INSERT INTO t SELECT repeat('x', 1000) FROM generate_series(1, 2000)"
    statement = template.format(insert=insert)

    response = await sandbox.run(";".join([statement] * 4), schema_quota_bytes=1_000_000)

    assert [r.status for r in response.results] == ["rolled_back"]
    assert not response.committed
    assert response.error is not None
    assert (response.error.category, response.error.statement_index) == ("limit", 0)
    _, count = await sandbox.ok(
        "INSERT INTO t VALUES ('small'); SELECT count(*) FROM t", schema_quota_bytes=1_000_000
    )
    assert count.rows == [[1]]


async def test_limits_cannot_be_changed_through_pg_settings(sandbox: Sandbox) -> None:
    """Updating this view acts like SET, but looks like an ordinary UPDATE to the validator."""
    response = await sandbox.run(
        "UPDATE pg_settings SET setting = '0' WHERE name = 'statement_timeout'"
    )

    assert not response.committed
    assert response.error is not None
    assert response.error.sqlstate == "42501"
    assert await sandbox.scalar("SELECT count(*) FROM pg_settings WHERE name = 'work_mem'") == 1


FAKE_PG_CLASS = 'CREATE TABLE pg_class (oid oid, relnamespace oid, relkind "char", relname name)'
FILL_BIG = "INSERT INTO big SELECT repeat('x', 1000) FROM generate_series(1, 20000)"


async def test_a_fake_pg_class_does_not_hide_storage_from_the_quota(sandbox: Sandbox) -> None:
    await sandbox.ok(f"{FAKE_PG_CLASS}; CREATE TABLE big (v text)")
    redirect = (
        "UPDATE pg_settings SET setting = current_schema() || ', pg_catalog' "
        "WHERE name = 'search_path'"
    )

    plain = await sandbox.run(FILL_BIG)
    redirected = await sandbox.run(f"{redirect}; {FILL_BIG}")

    assert plain.error is not None
    assert plain.error.category == "limit"
    assert not redirected.committed
    assert await sandbox.scalar("SELECT count(*) FROM big") == 0


@pytest.fixture
async def shadowed_runner(sandbox: Sandbox) -> AsyncIterator[psycopg.AsyncConnection]:
    """A runner whose sandbox shadows the catalog: fakes are found before pg_catalog."""
    async with await connect_runner(sandbox.settings, sandbox.id) as conn:
        await conn.execute(FAKE_PG_CLASS)
        await conn.execute("CREATE TABLE big (v text)")
        for signature, body in [
            ("pg_total_relation_size(oid) RETURNS int8", "SELECT 0::int8"),
            ("pg_total_relation_size(regclass) RETURNS int8", "SELECT 0::int8"),
            ("format_type(int, int) RETURNS text", "SELECT 'fake'"),
        ]:
            await conn.execute(f"CREATE FUNCTION {signature} LANGUAGE sql AS $${body}$$")
        cur = await conn.execute("SELECT current_schema()")
        row = await cur.fetchone()
        assert row is not None
        await conn.execute(f"SET search_path = {row[0]}, pg_catalog")
        await conn.commit()
        yield conn


async def test_usage_ignores_shadowed_catalog_names(
    sandbox: Sandbox, shadowed_runner: psycopg.AsyncConnection
) -> None:
    await shadowed_runner.execute(FILL_BIG)

    size, tables = await executor._usage(shadowed_runner, sandbox.settings, sandbox.id)

    assert size > 20_000_000
    assert tables == 2


async def test_column_types_ignore_shadowed_catalog_names(
    shadowed_runner: psycopg.AsyncConnection,
) -> None:
    header = (await shadowed_runner.execute("SELECT 1 AS a")).pgresult

    (column,) = await executor._columns(shadowed_runner, header)

    assert column.type_name == "integer"


async def test_cleanup_after_a_rollback_ignores_shadowed_catalog_names(
    sandbox: Sandbox, shadowed_runner: psycopg.AsyncConnection
) -> None:
    await shadowed_runner.execute(FILL_BIG)

    await executor._roll_back(shadowed_runner, sandbox.settings, sandbox.id)

    cur = await shadowed_runner.execute("SELECT pg_catalog.pg_table_size('big'::regclass)")
    assert await cur.fetchone() == (8192,)  # an empty table with its TOAST index


async def test_indexes_count_towards_the_storage_quota(sandbox: Sandbox) -> None:
    """The table alone stays under the limit; table plus index does not."""
    await sandbox.ok(
        "CREATE TABLE t (id int); INSERT INTO t SELECT generate_series(1, 20000)",
        schema_quota_bytes=1_000_000,
    )

    response = await sandbox.run("CREATE INDEX ON t (id)", schema_quota_bytes=1_000_000)

    assert response.error is not None
    assert response.error.category == "limit"


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"schema_quota_bytes": 1_000_000}, id="rejected-by-quota"),
        pytest.param(
            {"schema_quota_bytes": 1_000_000, "statement_timeout_ms": 400}, id="stopped-by-timeout"
        ),
    ],
)
async def test_space_left_by_a_rolled_back_insert_does_not_lock_the_sandbox(
    sandbox: Sandbox, overrides: dict[str, int]
) -> None:
    """PostgreSQL keeps the file size after ROLLBACK. Without cleanup the leftover would exceed
    the quota and every later run, even `SELECT 1`, would be refused."""
    rows = 100_000_000 if "statement_timeout_ms" in overrides else 100_000
    await sandbox.ok("CREATE TABLE t (id int PRIMARY KEY); INSERT INTO t VALUES (-1)")
    assert (
        await sandbox.run(f"INSERT INTO t SELECT generate_series(1, {rows})", **overrides)
    ).error is not None

    _, count = await sandbox.ok(
        "INSERT INTO t VALUES (0); SELECT count(*) FROM t", schema_quota_bytes=1_000_000
    )

    assert count.rows == [[2]]


async def test_table_limit_is_inclusive_and_checked_at_the_end(sandbox: Sandbox) -> None:
    await sandbox.ok("CREATE TABLE a (); CREATE TABLE b ()", max_tables=2)

    over = await sandbox.run("CREATE TABLE c ()", max_tables=2)
    swapped = await sandbox.run("CREATE TABLE c (); DROP TABLE a", max_tables=2)

    assert over.error is not None
    assert over.error.category == "limit"
    assert "2 tables" in over.error.message
    assert swapped.committed  # 3 tables for a moment, 2 at commit


async def test_one_sandbox_does_not_use_up_another_ones_quota(
    sandbox: Sandbox, pool: AdminPool, settings: Settings
) -> None:
    other = await sessions.create_session(pool, settings)
    neighbour = Sandbox(other.id, pool, settings, sandbox.limiter)
    await neighbour.ok("CREATE TABLE a (); CREATE TABLE b ()")

    await sandbox.ok("CREATE TABLE a (); CREATE TABLE b ()", max_tables=2)


# ---------------------------------------------------------------- connections and concurrency


@pytest.mark.parametrize("sql", ["SELECT 1", "SELECT 1/0"])
async def test_connection_is_closed_after_every_run(
    sandbox: Sandbox, admin_conn: psycopg.Connection, sql: str
) -> None:
    await sandbox.run(sql)

    await wait_until(lambda: open_connections(admin_conn, sandbox) == 0, "runner connection leaked")


async def test_parallel_runs_in_one_sandbox_all_succeed(sandbox: Sandbox) -> None:
    """More runs than the role's connection limit (2): they must queue, not fail."""
    await sandbox.ok("CREATE TABLE t (id int)")

    responses = await asyncio.gather(
        *(sandbox.run(f"INSERT INTO t VALUES ({i})") for i in range(6))
    )

    assert [r.error for r in responses] == [None] * 6
    assert await sandbox.scalar("SELECT count(*) FROM t") == 6


async def test_dropping_the_session_during_a_run_is_reported_not_raised(
    sandbox: Sandbox, pool: AdminPool, admin_conn: psycopg.Connection
) -> None:
    run = asyncio.create_task(
        sandbox.run(SLOW_QUERY, statement_timeout_ms=10_000, backstop_timeout_ms=10_000)
    )
    await wait_until(lambda: open_connections(admin_conn, sandbox) == 1, "run did not start")

    await sessions.drop_session(pool, sandbox.id, sandbox.settings)

    response = await run
    assert response.error is not None
    assert not response.committed


async def test_dropping_the_session_while_its_run_is_queued_is_session_not_found(
    sandbox: Sandbox, pool: AdminPool
) -> None:
    async with sandbox.limiter.slot(sandbox.id):
        queued = asyncio.create_task(sandbox.run("SELECT 1"))
        await asyncio.sleep(0.05)
        await sessions.drop_session(pool, sandbox.id, sandbox.settings)

    with pytest.raises(sessions.SessionNotFound):
        await queued


async def test_reset_at_any_moment_of_a_run_never_crashes_either(
    sandbox: Sandbox, admin_conn: psycopg.Connection
) -> None:
    """The short delays hit a run that is still connecting. If the reset missed it, the run would
    go on for several seconds and the reset would wait for all of it."""
    slow = "SELECT count(*) FROM generate_series(1, 2500) a, generate_series(1, 2500) b;"
    sql = "CREATE TABLE t (id int);" + slow * 49

    for delay in [0, 0.002, 0.005, 0.01, 0.015, 0.02, 0.03, 0.05, 0.1]:
        run = asyncio.create_task(sandbox.run(sql))
        await asyncio.sleep(delay)

        async with asyncio.timeout(3):
            await executor.reset_sandbox(
                sandbox.pool, sandbox.settings, sandbox.limiter, sandbox.id
            )
            response = await run

        assert response.committed == (response.error is None)


async def test_run_whose_login_is_cut_off_by_a_reset_is_reported_not_raised(
    sandbox: Sandbox, admin_conn: psycopg.Connection
) -> None:
    """A reset can end a connection in the middle of logging in. That moment is too short to hit
    reliably, so refusing the login stands in for it."""
    role = pgsql.Identifier(role_name(sandbox.settings, sandbox.id))

    async def refuse_login() -> None:
        admin_conn.execute(pgsql.SQL("ALTER ROLE {} NOLOGIN").format(role))

    run = asyncio.create_task(sandbox.run("SELECT 1"))
    await asyncio.sleep(0)  # the run starts connecting
    async with sandbox.limiter.reset(sandbox.id, refuse_login):
        response = await run

    assert response.results == []
    assert response.error is not None
    assert "reset" in response.error.message
    assert not response.committed


async def test_reset_does_not_wait_for_a_run_that_has_no_slot_yet(sandbox: Sandbox) -> None:
    sandbox.limiter = RunLimiter(max_concurrent=1)
    async with sandbox.limiter.slot(uuid4()):  # another sandbox uses the only slot
        queued = asyncio.create_task(sandbox.run("SELECT 1"))
        await asyncio.sleep(0.05)

        async with asyncio.timeout(3):
            await executor.reset_sandbox(
                sandbox.pool, sandbox.settings, sandbox.limiter, sandbox.id
            )

    assert (await queued).committed


async def test_resets_at_the_same_time_all_succeed(sandbox: Sandbox) -> None:
    run = asyncio.create_task(sandbox.run(";".join([SLOW_QUERY] * 5)))
    await asyncio.sleep(0.2)

    async with asyncio.timeout(4):
        await asyncio.gather(
            *(
                executor.reset_sandbox(sandbox.pool, sandbox.settings, sandbox.limiter, sandbox.id)
                for _ in range(3)
            )
        )

    assert (await run).error is not None
    assert await sandbox.scalar("SELECT 1") == 1


async def test_resetting_an_unknown_session_is_session_not_found(sandbox: Sandbox) -> None:
    with pytest.raises(sessions.SessionNotFound):
        await executor.reset_sandbox(sandbox.pool, sandbox.settings, sandbox.limiter, uuid4())


async def is_blocked(limiter: RunLimiter, session_id: UUID) -> bool:
    try:
        async with asyncio.timeout(0.1), limiter.slot(session_id):
            return False
    except TimeoutError:
        return True


async def test_limiter_caps_runs_across_sandboxes() -> None:
    limiter = RunLimiter(max_concurrent=2)

    async with limiter.slot(uuid4()):
        assert not await is_blocked(limiter, uuid4())
        async with limiter.slot(uuid4()):
            assert await is_blocked(limiter, uuid4())
        assert not await is_blocked(limiter, uuid4())


async def test_limiter_queues_runs_of_the_same_sandbox_without_using_up_slots() -> None:
    limiter = RunLimiter(max_concurrent=2)
    busy = uuid4()

    async with limiter.slot(busy):
        waiting = asyncio.create_task(is_blocked(limiter, busy))
        await asyncio.sleep(0.02)
        assert not await is_blocked(limiter, uuid4())  # the queued run holds no global slot
        assert await waiting


async def test_limiter_slot_is_released_after_an_exception() -> None:
    limiter = RunLimiter(max_concurrent=1)
    session_id = uuid4()

    with pytest.raises(RuntimeError):
        async with limiter.slot(session_id):
            raise RuntimeError

    assert not await is_blocked(limiter, session_id)
