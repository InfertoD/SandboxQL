"""Run user SQL in its sandbox: one short-lived connection and one transaction per run
(SPEC.md §4, §6.4, §7)."""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import UUID
from weakref import WeakValueDictionary

import psycopg
from psycopg import AsyncConnection, sql
from psycopg.pq.abc import PGresult
from psycopg.rows import TupleRow

from app import diagnostics, introspection, sessions
from app.config import Settings
from app.db import AdminPool, connect_runner, schema_name
from app.models import (
    CellValue,
    ExecuteResponse,
    ResultColumn,
    SchemaTree,
    SqlError,
    StatementResult,
)
from app.validation import SqlRejected, Statement, prepare

logger = logging.getLogger(__name__)

STREAM_CHUNK_ROWS = 200
MAX_SAFE_INTEGER = 2**53 - 1  # larger integers lose digits in JavaScript


class SandboxRuns:
    """Who may use one sandbox right now."""

    def __init__(self) -> None:
        self.queue = asyncio.Lock()  # lets one run at a time through; the others wait here
        self.in_use = asyncio.Lock()  # held by that run while it is connected, or by a reset
        self.resets = 0  # resets waiting or in progress
        self.no_resets = asyncio.Event()  # set while `resets` is 0
        self.no_resets.set()


class RunLimiter:
    """Caps concurrent runs globally and runs each sandbox's submissions one at a time.
    A reset goes ahead of queued runs."""

    def __init__(self, max_concurrent: int) -> None:
        self._slots = asyncio.Semaphore(max_concurrent)
        # An entry disappears once no run or reset uses it.
        self._sandboxes: WeakValueDictionary[UUID, SandboxRuns] = WeakValueDictionary()

    def _sandbox(self, session_id: UUID) -> SandboxRuns:
        return self._sandboxes.setdefault(session_id, SandboxRuns())

    @asynccontextmanager
    async def slot(self, session_id: UUID) -> AsyncIterator[SandboxRuns]:
        sandbox = self._sandbox(session_id)
        # In this order, so a queued run holds no global slot, and a run that still waits for a
        # slot does not hold up a reset.
        async with sandbox.queue, self._slots:
            await sandbox.no_resets.wait()
            async with sandbox.in_use:
                yield sandbox

    @asynccontextmanager
    async def reset(
        self, session_id: UUID, stop_active_run: Callable[[], Awaitable[None]]
    ) -> AsyncIterator[None]:
        """Stop the active run, then keep new ones out of the sandbox.

        Stopping once is enough: a run that is still connecting, and so cannot be stopped from
        the database yet, sees `resets` as soon as it is connected and gives up.
        """
        sandbox = self._sandbox(session_id)
        sandbox.resets += 1
        sandbox.no_resets.clear()
        try:
            await stop_active_run()
            async with sandbox.in_use:
                yield
        finally:
            sandbox.resets -= 1
            if sandbox.resets == 0:
                sandbox.no_resets.set()


class QuotaExceeded(Exception):
    """The sandbox would be over a limit after this run."""


async def run_sql(
    pool: AdminPool,
    settings: Settings,
    limiter: RunLimiter,
    session_id: UUID,
    sql_text: str,
    introspection_permits: asyncio.Semaphore,
) -> ExecuteResponse:
    """Validate and run `sql_text`. SQL failures are returned in the response, never raised."""
    started = perf_counter()
    results: list[StatementResult] = []
    error: SqlError | None = None
    schema_tree: SchemaTree | None = None
    schema_stale = False
    try:
        statements = prepare(sql_text, settings)
    except SqlRejected as rejected:
        statements, error = [], rejected.error

    if statements:
        async with limiter.slot(session_id) as sandbox:
            conn = await _connect(pool, settings, session_id, sandbox)
            if conn is None:
                error = SqlError(category="other", message="The sandbox was reset during the run.")
            else:
                try:
                    results, error = await _run(conn, pool, settings, session_id, statements)
                finally:
                    await conn.close()
                # Still holding the sandbox, so its next run cannot change or lock the tables
                # before the tree is read.
                if error is None and any(s.changes_schema for s in statements):
                    schema_tree = await _load_schema(
                        pool, settings, session_id, introspection_permits
                    )
                    schema_stale = schema_tree is None

    duration_ms = _elapsed_ms(started)
    # Outcome and duration only: never the SQL, the session ID or anything about the client.
    logger.info(
        "run finished outcome=%s duration_ms=%.0f", _outcome(statements, error), duration_ms
    )
    return ExecuteResponse(
        results=results,
        error=error,
        committed=bool(statements) and error is None,
        schema=schema_tree,
        schema_stale=schema_stale,
        duration_ms=duration_ms,
    )


def _outcome(statements: list[Statement], error: SqlError | None) -> str:
    if not statements:
        return "empty" if error is None else "rejected"  # rejected: refused before the database
    return "committed" if error is None else "rolled_back"


async def reset_sandbox(
    pool: AdminPool,
    settings: Settings,
    limiter: RunLimiter,
    session_id: UUID,
    introspection_permits: asyncio.Semaphore,
) -> SchemaTree:
    """Empty the sandbox and return its tree. Its active run is stopped, since DROP SCHEMA would
    wait for the run's locks; queued runs continue afterwards, in the empty sandbox."""

    async def stop_active_run() -> None:
        await sessions.end_connections(pool, session_id, settings)

    async with limiter.reset(session_id, stop_active_run):
        await sessions.reset_session(pool, session_id, settings)
        # Read before queued runs continue, so the tree is the one the reset left. Waits for a
        # permit: the reset holds the sandbox, and the client needs its tree.
        try:
            return await introspection.load_schema(
                pool, settings, session_id, introspection_permits, wait=True
            )
        except introspection.SchemaBusy:
            # The reset happened, and a reset sandbox is empty: do not report a failure.
            logger.warning("could not read the schema after a reset; returning an empty tree")
            return SchemaTree(tables=[])


async def _load_schema(
    pool: AdminPool, settings: Settings, session_id: UUID, permits: asyncio.Semaphore
) -> SchemaTree | None:
    """The tree after a committed run, or None if it cannot be read. The run itself succeeded, so
    a failure here must not turn into an error the client would answer by running it again.
    Waits for a permit: the run holds the sandbox, and its tree matters. Called through the
    module, so tests can make it fail."""
    try:
        return await introspection.load_schema(pool, settings, session_id, permits, wait=True)
    except Exception:
        logger.exception("could not load the schema tree after a committed run")  # no session ID
        return None


async def _connect(
    pool: AdminPool, settings: Settings, session_id: UUID, sandbox: SandboxRuns
) -> AsyncConnection[TupleRow] | None:
    """Open the runner connection, or return None if a reset is waiting for this run to end."""
    try:
        conn = await connect_runner(settings, session_id)
    except psycopg.OperationalError:
        if sandbox.resets:  # the reset ended the connection while it was being set up
            return None
        # The session may have been dropped while this run was queued.
        await sessions.get_session(pool, session_id)
        raise
    if sandbox.resets:
        await conn.close()
        return None
    return conn


async def _run(
    conn: AsyncConnection[TupleRow],
    pool: AdminPool,
    settings: Settings,
    session_id: UUID,
    statements: list[Statement],
) -> tuple[list[StatementResult], SqlError | None]:
    """Run all statements and commit, or roll everything back and say why."""
    backend_pid = conn.info.backend_pid
    backstop_seconds = settings.backstop_timeout_ms / 1000
    results: list[StatementResult] = []
    current: Statement | None = None
    try:
        for current in statements:
            started = perf_counter()
            try:
                async with asyncio.timeout(backstop_seconds):
                    results.append(await _execute(conn, settings, current))
            except (psycopg.Error, TimeoutError):
                results.append(_result(current, "error", started))
                raise
            # After every statement, whatever its type: writes also hide in `WITH ... SELECT` and
            # EXPLAIN ANALYZE, and disk filled during the run stays used until the rollback.
            async with asyncio.timeout(backstop_seconds):
                await _check_storage(conn, settings, session_id)
        current = None  # from here on, no single statement is to blame
        async with asyncio.timeout(backstop_seconds):
            await _check_quota(conn, settings, session_id)
            await conn.commit()
        return results, None
    except TimeoutError:
        async with pool.connection() as admin:
            await admin.execute("SELECT pg_cancel_backend(%s)", (backend_pid,))
        error = SqlError(category="timeout", message="The statement took too long and was stopped.")
    except QuotaExceeded as exc:
        error = SqlError(category="limit", message=str(exc))
    except psycopg.Error as exc:
        error = diagnostics.from_psycopg(exc, current)

    await _roll_back(conn, settings, session_id)
    for result in results:
        if result.status == "ok":
            result.status = "rolled_back"
    if current:
        error.statement_index = current.index
        error.statement_range = current.range
    return results, error


# ---------------------------------------------------------------- one statement


async def _execute(
    conn: AsyncConnection[TupleRow], settings: Settings, statement: Statement
) -> StatementResult:
    started = perf_counter()
    result = _result(statement, "ok", started)
    cur = conn.cursor()
    query = statement.text.encode()  # no parameters are passed, so `%` is just a character

    if not statement.returns_rows:
        await cur.execute(query)
        result.command_tag = cur.statusmessage
        result.row_count = cur.rowcount if cur.rowcount >= 0 else None
    else:
        # Streaming keeps memory flat: rows over the cap are counted, then thrown away.
        total = 0
        async for row in cur.stream(query, size=STREAM_CHUNK_ROWS):
            total += 1
            if total <= settings.max_result_rows:
                result.rows.append([_cell(value, settings.max_cell_chars) for value in row])
        # psycopg drops the headers of an empty stream; describing does not run the query again.
        header = cur.pgresult if total else _describe(conn, query)
        result.columns = await _columns(conn, header)
        result.truncated = total > settings.max_result_rows
        result.row_count = None if statement.statement_type == "EXPLAIN" else total
        result.command_tag = _command_tag(statement.statement_type, total)

    result.duration_ms = _elapsed_ms(started)
    return result


def _result(statement: Statement, status: str, started: float) -> StatementResult:
    return StatementResult.model_validate(
        {
            "index": statement.index,
            "range": statement.range,
            "statement_type": statement.statement_type,
            "status": status,
            "duration_ms": _elapsed_ms(started),
        }
    )


def _command_tag(statement_type: str, rows: int) -> str:
    """psycopg does not expose the command tag of a streamed result, so rebuild it."""
    match statement_type:
        case "EXPLAIN":
            return "EXPLAIN"
        case "INSERT":
            return f"INSERT 0 {rows}"
        case _:
            return f"{statement_type} {rows}"


def _describe(conn: AsyncConnection[TupleRow], query: bytes) -> PGresult:
    conn.pgconn.prepare(b"", query)
    return conn.pgconn.describe_prepared(b"")


async def _columns(conn: AsyncConnection[TupleRow], header: PGresult | None) -> list[ResultColumn]:
    if header is None or header.nfields == 0:
        return []
    # format_type gives the names the schema tree uses, and knows the sandbox's own types.
    calls = sql.SQL(", ").join(
        sql.SQL("pg_catalog.format_type({}, {})").format(header.ftype(i), header.fmod(i))
        for i in range(header.nfields)
    )
    names = await (await conn.execute(sql.SQL("SELECT {}").format(calls))).fetchone()
    assert names is not None
    return [
        ResultColumn(name=(header.fname(i) or b"").decode(), type_name=name)
        for i, name in enumerate(names)
    ]


def _cell(value: object, max_chars: int) -> CellValue:
    match value:
        case None | bool():
            return value
        case int():
            return value if abs(value) <= MAX_SAFE_INTEGER else str(value)
        case float():
            if math.isfinite(value):
                return value
            return "NaN" if math.isnan(value) else "Infinity" if value > 0 else "-Infinity"
        case _:
            return str(value)[:max_chars]


# ---------------------------------------------------------------- quota and rollback

# These queries share a connection with user SQL, so every catalog name is qualified: a sandbox
# may create its own `pg_class`, and it must never be read instead of the real one.


async def _usage(
    conn: AsyncConnection[TupleRow], settings: Settings, session_id: UUID
) -> tuple[int, int]:
    """Bytes stored (with indexes and TOAST) and number of tables in the sandbox."""
    cur = await conn.execute(
        """
        SELECT coalesce(
                   pg_catalog.sum(pg_catalog.pg_total_relation_size(oid))
                       FILTER (WHERE relkind <> 'p'),
                   0
               )::pg_catalog.int8,
               pg_catalog.count(*) FILTER (WHERE relkind <> 'S')
        FROM pg_catalog.pg_class
        WHERE relnamespace = %s::pg_catalog.regnamespace AND relkind IN ('r', 'p', 'm', 'S')
        """,
        (schema_name(settings, session_id),),
    )
    row = await cur.fetchone()
    assert row is not None
    return row[0], row[1]


async def _check_storage(
    conn: AsyncConnection[TupleRow], settings: Settings, session_id: UUID
) -> int:
    """Raise if the sandbox stores too much. Returns its number of tables."""
    size, tables = await _usage(conn, settings, session_id)
    if size > settings.schema_quota_bytes:
        megabytes = settings.schema_quota_bytes / 1024 / 1024
        raise QuotaExceeded(f"The sandbox can store at most {megabytes:g} MB.")
    return tables


async def _check_quota(
    conn: AsyncConnection[TupleRow], settings: Settings, session_id: UUID
) -> None:
    """The final check. The table limit applies only here, so a run may exceed it for a moment."""
    tables = await _check_storage(conn, settings, session_id)
    if tables > settings.max_tables:
        raise QuotaExceeded(f"The sandbox can have at most {settings.max_tables} tables.")


async def _roll_back(conn: AsyncConnection[TupleRow], settings: Settings, session_id: UUID) -> None:
    """Roll back, then free the space the failed run left behind.

    PostgreSQL does not shrink files on ROLLBACK, so a big failed insert would keep the sandbox
    over its quota and every later run would be refused. Only VACUUM FULL also shrinks indexes.
    """
    try:
        async with asyncio.timeout(settings.backstop_timeout_ms / 1000):
            await conn.rollback()
            await conn.set_autocommit(True)
            size, _ = await _usage(conn, settings, session_id)
            if size <= settings.schema_quota_bytes:
                return
            cur = await conn.execute(
                "SELECT relname FROM pg_catalog.pg_class "
                "WHERE relnamespace = %s::pg_catalog.regnamespace AND relkind IN ('r', 'm')",
                (schema_name(settings, session_id),),
            )
            for (table,) in await cur.fetchall():
                name = sql.Identifier(schema_name(settings, session_id), table)
                await conn.execute(sql.SQL("VACUUM (FULL) {}").format(name))
    except (psycopg.Error, TimeoutError) as exc:
        # E.g. the session was dropped mid-run. Closing the connection rolls back anyway.
        logger.warning("cleanup after a failed run did not finish: %s", type(exc).__name__)


# ---------------------------------------------------------------- helpers


def _elapsed_ms(started: float) -> float:
    return round((perf_counter() - started) * 1000, 2)
