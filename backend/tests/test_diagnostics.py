"""Every failure becomes a precise SqlError (SPEC.md §5.2, §5.3), so the UI can point at the broken
rule and at the exact spot in the editor. All errors here are raised by the real PostgreSQL.

Covered elsewhere, because they already worked before this phase: errors found before the database
is reached (`forbidden`, parser errors, statement limit) in test_validation.py; timeouts and our own
storage and table quotas in test_executor.py.
"""

import psycopg
import pytest

from app import diagnostics
from app.db import connect_runner
from app.models import SqlError, TextRange
from tests.conftest import Sandbox

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("clean_sandboxes")]

AUTHORS_AND_BOOKS = """
CREATE TABLE authors (id int PRIMARY KEY);
CREATE TABLE books (author_id int REFERENCES authors);
INSERT INTO authors VALUES (1);
INSERT INTO books VALUES (1);
"""


async def failure(sandbox: Sandbox, sql: str) -> SqlError:
    """Run SQL that must fail and return its error."""
    response = await sandbox.run(sql)
    assert response.error is not None
    assert not response.committed
    return response.error


def in_editor(sql: str, start: int, end: int | None = None) -> str:
    """The text a browser finds at these offsets. JavaScript strings are UTF-16, so this slices
    UTF-16 (two bytes per unit) and does not rely on the app's own conversion."""
    utf16 = sql.encode("utf-16-le")
    return utf16[start * 2 : None if end is None else end * 2].decode("utf-16-le")


# ---------------------------------------------------------------- constraints: every field


async def test_not_null_violation_names_the_column(sandbox: Sandbox) -> None:
    """PostgreSQL 16 has no name for a NOT NULL rule, so the column is all the UI can highlight."""
    await sandbox.ok("CREATE TABLE books (id int, title text NOT NULL)")
    sql = "INSERT INTO books VALUES (1, NULL)"

    assert await failure(sandbox, sql) == SqlError(
        category="constraint",
        constraint_type="not_null",
        sqlstate="23502",
        message='null value in column "title" of relation "books" violates not-null constraint',
        detail="Failing row contains (1, null).",
        table_name="books",
        column_name="title",
        constraint_name=None,
        statement_index=0,
        statement_range=TextRange(start=0, end=len(sql)),
        position=None,
    )


async def test_foreign_key_violation_names_the_constraint_and_missing_key(sandbox: Sandbox) -> None:
    await sandbox.ok(AUTHORS_AND_BOOKS)
    sql = "INSERT INTO books VALUES (99)"

    assert await failure(sandbox, sql) == SqlError(
        category="constraint",
        constraint_type="foreign_key",
        sqlstate="23503",
        message='insert or update on table "books" violates foreign key constraint '
        '"books_author_id_fkey"',
        detail='Key (author_id)=(99) is not present in table "authors".',
        table_name="books",
        constraint_name="books_author_id_fkey",
        statement_index=0,
        statement_range=TextRange(start=0, end=len(sql)),
    )


async def test_unique_violation_names_the_constraint_and_duplicate_key(sandbox: Sandbox) -> None:
    await sandbox.ok("CREATE TABLE users (email text UNIQUE); INSERT INTO users VALUES ('a@b.c')")
    sql = "INSERT INTO users VALUES ('a@b.c')"

    assert await failure(sandbox, sql) == SqlError(
        category="constraint",
        constraint_type="unique",
        sqlstate="23505",
        message='duplicate key value violates unique constraint "users_email_key"',
        detail="Key (email)=(a@b.c) already exists.",
        table_name="users",
        constraint_name="users_email_key",
        statement_index=0,
        statement_range=TextRange(start=0, end=len(sql)),
    )


async def test_check_violation_names_the_constraint(sandbox: Sandbox) -> None:
    await sandbox.ok("CREATE TABLE books (price int CONSTRAINT positive_price CHECK (price > 0))")
    sql = "INSERT INTO books VALUES (-5)"

    assert await failure(sandbox, sql) == SqlError(
        category="constraint",
        constraint_type="check",
        sqlstate="23514",
        message='new row for relation "books" violates check constraint "positive_price"',
        detail="Failing row contains (-5).",
        table_name="books",
        constraint_name="positive_price",
        statement_index=0,
        statement_range=TextRange(start=0, end=len(sql)),
    )


async def test_exclusion_violation_names_the_constraint_and_conflict(sandbox: Sandbox) -> None:
    await sandbox.ok(
        "CREATE TABLE bookings (days int4range, CONSTRAINT no_overlap EXCLUDE USING gist"
        " (days WITH &&)); INSERT INTO bookings VALUES ('[1,5)')"
    )
    sql = "INSERT INTO bookings VALUES ('[2,3)')"

    assert await failure(sandbox, sql) == SqlError(
        category="constraint",
        constraint_type="exclusion",
        sqlstate="23P01",
        message='conflicting key value violates exclusion constraint "no_overlap"',
        detail="Key (days)=([2,3)) conflicts with existing key (days)=([1,5)).",
        table_name="bookings",
        constraint_name="no_overlap",
        statement_index=0,
        statement_range=TextRange(start=0, end=len(sql)),
    )


# ---------------------------------------------------------------- constraints: less obvious ways


@pytest.mark.parametrize(
    ("setup", "sql", "constraint_type", "table", "column", "constraint"),
    [
        pytest.param(
            "CREATE TABLE t (id int PRIMARY KEY)",
            "INSERT INTO t VALUES (NULL)",
            *("not_null", "t", "id", None),
            id="null-in-a-primary-key-is-not-null-not-unique",
        ),
        pytest.param(
            "CREATE TABLE t (id int PRIMARY KEY); INSERT INTO t VALUES (1)",
            "INSERT INTO t VALUES (1)",
            *("unique", "t", None, "t_pkey"),
            id="duplicate-primary-key-is-unique",
        ),
        pytest.param(
            "CREATE TABLE t (a int, b int, UNIQUE (a, b)); INSERT INTO t VALUES (1, 2), (3, 4)",
            "UPDATE t SET a = 1, b = 2",
            *("unique", "t", None, "t_a_b_key"),
            id="composite-unique-broken-by-update",
        ),
        pytest.param(
            "CREATE TABLE t (a text); CREATE UNIQUE INDEX t_lower ON t (lower(a));"
            "INSERT INTO t VALUES ('A')",
            "INSERT INTO t VALUES ('a')",
            *("unique", "t", None, "t_lower"),
            id="unique-index-without-a-constraint-gives-the-index-name",
        ),
        pytest.param(
            AUTHORS_AND_BOOKS,
            "DELETE FROM authors",
            *("foreign_key", "books", None, "books_author_id_fkey"),
            id="deleting-a-referenced-row-points-at-the-table-owning-the-key",
        ),
        pytest.param(
            "CREATE TABLE t (a int); INSERT INTO t VALUES (NULL)",
            "ALTER TABLE t ALTER a SET NOT NULL",
            *("not_null", "t", "a", None),
            id="set-not-null-on-existing-nulls",
        ),
        pytest.param(
            "CREATE TABLE t (a int); INSERT INTO t VALUES (-1)",
            "ALTER TABLE t ADD CONSTRAINT positive CHECK (a > 0)",
            *("check", "t", None, "positive"),
            id="add-check-that-existing-rows-break",
        ),
        pytest.param(
            "CREATE TABLE t (a int); INSERT INTO t VALUES (1), (1)",
            "CREATE UNIQUE INDEX t_a ON t (a)",
            *("unique", "t", None, "t_a"),
            id="unique-index-on-existing-duplicates",
        ),
        pytest.param(
            "CREATE TABLE t (a int) PARTITION BY LIST (a)",
            "INSERT INTO t VALUES (1)",
            *("check", "t", None, None),
            id="row-without-a-partition-is-a-check-without-a-name",
        ),
    ],
)
async def test_constraint_violations_point_at_the_right_object(
    sandbox: Sandbox,
    setup: str,
    sql: str,
    constraint_type: str,
    table: str,
    column: str | None,
    constraint: str | None,
) -> None:
    await sandbox.ok(setup)

    error = await failure(sandbox, sql)

    assert (error.category, error.constraint_type) == ("constraint", constraint_type)
    assert (error.table_name, error.column_name, error.constraint_name) == (
        table,
        column,
        constraint,
    )


async def test_constraint_failing_at_commit_is_explained_without_blaming_a_statement(
    sandbox: Sandbox,
) -> None:
    """A deferred key passes every statement and fails on COMMIT, so there is nothing to mark in
    the editor, but the sidebar can still highlight the constraint."""
    await sandbox.ok(
        "CREATE TABLE a (id int PRIMARY KEY);"
        "CREATE TABLE b (a_id int REFERENCES a DEFERRABLE INITIALLY DEFERRED)"
    )

    error = await failure(sandbox, "INSERT INTO b VALUES (1); SELECT 1")

    assert (error.category, error.constraint_type) == ("constraint", "foreign_key")
    assert (error.table_name, error.constraint_name) == ("b", "b_a_id_fkey")
    assert (error.statement_index, error.statement_range, error.position) == (None, None, None)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param('"Ціна > 0 😀"', id="quoted-unicode"),
        pytest.param('"say ""hi"""', id="escaped-quotes"),
        pytest.param("n" * 70, id="longer-than-63-bytes-is-shortened-by-postgres"),
    ],
)
async def test_constraint_name_equals_the_name_in_the_catalog(sandbox: Sandbox, name: str) -> None:
    """The sidebar finds the constraint by comparing this name with the catalog's."""
    await sandbox.ok(f'CREATE TABLE "My Table" (a int CONSTRAINT {name} CHECK (a > 0))')

    error = await failure(sandbox, 'INSERT INTO "My Table" VALUES (0)')

    assert error.table_name == "My Table"
    assert error.constraint_name == await sandbox.scalar(
        "SELECT conname FROM pg_constraint WHERE conrelid = '\"My Table\"'::regclass"
    )


# ---------------------------------------------------------------- the other categories


@pytest.mark.parametrize(
    ("sql", "category", "sqlstate", "culprit"),
    [
        # The parser accepts these two; only the database can tell that they are wrong.
        pytest.param(
            "SELECT 1 UNION SELECT 2, 3", "syntax", "42601", "2, 3", id="union-column-count"
        ),
        pytest.param(
            "CREATE TABLE t (a int, b int); INSERT INTO t (a, b) VALUES (1)",
            *("syntax", "42601", "b) VALUES (1)"),
            id="insert-with-too-few-values",
        ),
        pytest.param(
            "SELECT * FROM missing", "undefined_object", "42P01", "missing", id="unknown-table"
        ),
        pytest.param(
            "DROP TABLE missing", "undefined_object", "42P01", None, id="unknown-table-unplaced"
        ),
        pytest.param(
            "CREATE TABLE t (a int); UPDATE t SET b = 1",
            *("undefined_object", "42703", "b = 1"),
            id="unknown-column",
        ),
        pytest.param(
            "CREATE TABLE t (a nope)", "undefined_object", "42704", "nope)", id="unknown-type"
        ),
        pytest.param(
            "SELECT nope(1)", "undefined_object", "42883", "nope(1)", id="unknown-function"
        ),
        pytest.param(
            "SELECT 1 + 'a'::text", "undefined_object", "42883", "+ 'a'::text", id="no-operator"
        ),
        pytest.param("SELECT 'abc'::int", "data", "22P02", "'abc'::int", id="not-a-number"),
        pytest.param(
            "SELECT '2026-13-45'::date", "data", "22008", "'2026-13-45'::date", id="bad-date"
        ),
        pytest.param("SELECT 1/0", "data", "22012", None, id="division-by-zero"),
        pytest.param("SELECT 2147483647 + 1", "data", "22003", None, id="integer-overflow"),
        pytest.param(
            "CREATE TABLE t (a varchar(3)); INSERT INTO t VALUES ('four')",
            *("data", "22001", None),
            id="text-too-long",
        ),
        # These two codes are not listed one by one in SPEC §5.3; only their class is.
        pytest.param("SELECT 'a' ~ '('", "data", "2201B", None, id="bad-regex-by-class"),
        pytest.param(
            "CREATE TABLE t (a text); CREATE INDEX ON t (a);"
            "INSERT INTO t SELECT string_agg(md5(i::text), '') FROM generate_series(1, 500) i",
            *("limit", "54000", None),
            id="oversized-index-row-by-class",
        ),
        pytest.param(
            "SELECT * FROM app.sandbox_sessions",
            *("permission", "42501", "app.sandbox_sessions"),
            id="app-schema",
        ),
        pytest.param("SELECT * FROM pg_authid", "permission", "42501", None, id="password-hashes"),
        pytest.param(
            f"CREATE TABLE t ({', '.join(f'c{i} int' for i in range(1601))})",
            *("limit", "54011", None),
            id="too-many-columns",
        ),
        # Shares class 42 with the named codes above, so a lookup by class would get it wrong.
        pytest.param(
            "SELECT a FROM (SELECT 1 AS a) x GROUP BY ()",
            *("other", "42803", "a FROM (SELECT 1 AS a) x GROUP BY ()"),
            id="unlisted-code-is-other",
        ),
    ],
)
async def test_database_errors_are_categorised_and_located(
    sandbox: Sandbox, sql: str, category: str, sqlstate: str, culprit: str | None
) -> None:
    error = await failure(sandbox, sql)

    assert (error.category, error.sqlstate) == (category, sqlstate)
    assert error.constraint_type is None
    assert (None if error.position is None else in_editor(sql, error.position)) == culprit


async def test_running_out_of_temp_space_is_a_limit(sandbox: Sandbox) -> None:
    """Class 53. The sandbox hits `temp_file_limit` (16 MB) while sorting on disk."""
    response = await sandbox.run(
        "SELECT count(*) FROM (SELECT i FROM generate_series(1, 3000000) i ORDER BY i DESC) x",
        statement_timeout_ms=20_000,
        backstop_timeout_ms=20_000,
    )

    assert response.error is not None
    assert (response.error.category, response.error.sqlstate) == ("limit", "53400")


async def test_postgres_hint_is_passed_on(sandbox: Sandbox) -> None:
    await sandbox.ok("CREATE TABLE users (name text)")

    error = await failure(sandbox, "SELECT nmae FROM users")

    assert error.category == "undefined_object"
    assert error.hint == 'Perhaps you meant to reference the column "users.name".'


# ---------------------------------------------------------------- size of the error text


async def test_huge_message_is_cut_and_the_rest_of_the_error_is_kept(sandbox: Sandbox) -> None:
    """PostgreSQL quotes the bad value in full, so a short query could return megabytes."""
    error = await failure(sandbox, "SELECT repeat('x', 5000000)::int")

    start = 'invalid input syntax for type integer: "'
    assert error.message == start + "x" * (1000 - len(start))
    assert (error.category, error.sqlstate) == ("data", "22P02")


async def test_cutting_the_message_does_not_move_the_position(sandbox: Sandbox) -> None:
    sql = f"SELECT '😀', '{'x' * 5000}'::int"

    error = await failure(sandbox, sql)

    assert len(error.message) == 1000
    assert (error.category, error.sqlstate) == ("data", "22P02")
    assert error.position is not None
    assert in_editor(sql, error.position).startswith("'xxx")


async def test_huge_detail_is_cut(sandbox: Sandbox) -> None:
    """The repeated text compresses well enough to fit into the unique index."""
    await sandbox.ok("CREATE TABLE t (a text UNIQUE); INSERT INTO t SELECT repeat('x', 50000)")

    error = await failure(sandbox, "INSERT INTO t SELECT repeat('x', 50000)")

    start = "Key (a)=("
    assert error.detail == start + "x" * (1000 - len(start))
    assert error.constraint_name == "t_a_key"


@pytest.mark.parametrize(("length", "kept"), [(999, 999), (1000, 1000), (1001, 1000)])
async def test_text_limit_is_inclusive_and_never_applies_to_names(
    sandbox: Sandbox, length: int, kept: int
) -> None:
    """No statement a sandbox may run gives a long hint, so RAISE produces one, directly on the
    runner connection because the validator refuses DO. Names must stay whole: the UI compares
    them with the catalog."""
    raise_error = f"""
        DO $$ BEGIN RAISE EXCEPTION USING
            MESSAGE = repeat('м', {length}), DETAIL = repeat('d', {length}),
            HINT = repeat('h', {length}), TABLE = repeat('t', {length}),
            COLUMN = repeat('c', {length}), CONSTRAINT = repeat('n', {length});
        END $$"""
    async with await connect_runner(sandbox.settings, sandbox.id) as conn:
        with pytest.raises(psycopg.Error) as raised:
            await conn.execute(raise_error.encode())

    error = diagnostics.from_psycopg(raised.value, None)

    assert (error.message, error.detail, error.hint) == ("м" * kept, "d" * kept, "h" * kept)
    assert (error.table_name, error.column_name, error.constraint_name) == (
        "t" * length,
        "c" * length,
        "n" * length,
    )


def test_message_of_an_error_not_sent_by_the_server_is_cut_too() -> None:
    """Such an error, e.g. a lost connection, has no diagnostic fields, only its own text."""
    error = diagnostics.from_psycopg(psycopg.OperationalError("x" * 5000), None)

    assert error.message == "x" * 1000
    assert (error.category, error.sqlstate) == ("other", None)
    assert (error.detail, error.hint) == (None, None)


# ---------------------------------------------------------------- exact position


@pytest.mark.parametrize(
    ("sql", "statement"),
    [
        pytest.param("SELECT missing", "SELECT missing", id="plain"),
        pytest.param("SELECT '😀😀', missing", "SELECT '😀😀', missing", id="emoji-before-it"),
        pytest.param("SELECT 'Привіт', missing", "SELECT 'Привіт', missing", id="cyrillic"),
        pytest.param(
            "SELECT '😀';\nSELECT 'ї';\nSELECT '😀', missing",
            "SELECT '😀', missing",
            id="third-statement-with-emoji-everywhere",
        ),
        pytest.param(
            "-- 😀 intro\n\n  SELECT /* 😀 */ missing -- 😀 end",
            "SELECT /* 😀 */ missing",
            id="emoji-in-comments",
        ),
        pytest.param(
            "SELECT 1;\r\n\r\n\tSELECT\r\n\tmissing",
            "SELECT\r\n\tmissing",
            id="windows-line-endings-and-tabs",
        ),
        pytest.param(
            "SELECT '😀'; EXPLAIN SELECT missing", "EXPLAIN SELECT missing", id="inside-explain"
        ),
        pytest.param(
            "SELECT '😀'; CREATE VIEW v AS SELECT '😀', missing",
            "CREATE VIEW v AS SELECT '😀', missing",
            id="statement-that-returns-no-rows",
        ),
    ],
)
async def test_position_is_where_the_editor_shows_the_mistake(
    sandbox: Sandbox, sql: str, statement: str
) -> None:
    """PostgreSQL counts characters from 1 within one statement; the editor counts UTF-16 units
    from 0 in the whole text."""
    error = await failure(sandbox, sql)

    assert error.statement_range is not None
    assert in_editor(sql, error.statement_range.start, error.statement_range.end) == statement
    assert error.position is not None
    assert in_editor(sql, error.position).startswith("missing")
