"""Splitting and validating SQL before it reaches the database (SPEC.md §4, §6.3).

No database and no mocks here: `prepare()` is a pure function from SQL text to statements.
"""

import pytest

from app.config import Settings
from app.models import SqlError
from app.validation import SqlRejected, Statement, prepare


def rejection(sql: str, settings: Settings) -> SqlError:
    """The error `prepare` raises for `sql`; fails the test if the SQL is accepted."""
    with pytest.raises(SqlRejected) as caught:
        prepare(sql, settings)
    return caught.value.error


def highlighted(sql: str, statement: Statement) -> str:
    """The text the editor would highlight: slices by UTF-16 units, like CodeMirror does."""
    raw = sql.encode("utf-16-le")
    return raw[statement.range.start * 2 : statement.range.end * 2].decode("utf-16-le")


# ---------------------------------------------------------------- splitting


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        pytest.param("SELECT 1", ["SELECT 1"], id="single-without-semicolon"),
        pytest.param("SELECT 1; SELECT 2;", ["SELECT 1", "SELECT 2"], id="two-statements"),
        pytest.param(";;SELECT 1;;;SELECT 2;", ["SELECT 1", "SELECT 2"], id="stray-semicolons"),
        pytest.param("SELECT 'a;b'; SELECT 2", ["SELECT 'a;b'", "SELECT 2"], id="in-string"),
        pytest.param("SELECT $$a;b$$; SELECT 2", ["SELECT $$a;b$$", "SELECT 2"], id="in-dollars"),
        pytest.param(
            'SELECT 1 AS "a;b"; SELECT 2', ['SELECT 1 AS "a;b"', "SELECT 2"], id="in-name"
        ),
        pytest.param("SELECT 1 /* ; */; SELECT 2", ["SELECT 1", "SELECT 2"], id="in-comment"),
        pytest.param("SELECT 'it''s; ok'", ["SELECT 'it''s; ok'"], id="escaped-quote"),
    ],
)
def test_splits_only_on_real_statement_boundaries(
    sql: str, expected: list[str], settings: Settings
) -> None:
    assert [statement.text for statement in prepare(sql, settings)] == expected


@pytest.mark.parametrize("sql", ["", "  \n\t", ";;;", "-- only a comment", "/* nothing */ ;"])
def test_input_without_statements_is_valid_and_empty(sql: str, settings: Settings) -> None:
    assert prepare(sql, settings) == []


# ---------------------------------------------------------------- ranges


def test_range_skips_surrounding_whitespace_and_comments(settings: Settings) -> None:
    sql = "-- setup\n  SELECT 1 -- one\n ;\n\n /* next */ SELECT 2  "

    statements = prepare(sql, settings)

    assert [highlighted(sql, s) for s in statements] == ["SELECT 1", "SELECT 2"]


def test_comment_inside_a_statement_stays_in_its_range(settings: Settings) -> None:
    sql = "SELECT /* why */ 1; SELECT 2"

    assert highlighted(sql, prepare(sql, settings)[0]) == "SELECT /* why */ 1"


def test_ranges_after_cyrillic_and_emoji_match_the_editor(settings: Settings) -> None:
    sql = "SELECT 'Привіт 😀'; -- коментар 🎉\nSELECT '🐘'; SELECT 3"

    statements = prepare(sql, settings)

    assert [highlighted(sql, s) for s in statements] == [
        "SELECT 'Привіт 😀'",
        "SELECT '🐘'",
        "SELECT 3",
    ]


# ---------------------------------------------------------------- allowlist


@pytest.mark.parametrize(
    ("sql", "statement_type"),
    [
        ("CREATE TABLE t (id int PRIMARY KEY, n text CHECK (n <> ''))", "CREATE TABLE"),
        ("CREATE TABLE t AS SELECT 1 AS a", "CREATE TABLE AS"),
        ("ALTER TABLE t ADD COLUMN x int", "ALTER TABLE"),
        ("ALTER TABLE t RENAME TO u", "ALTER TABLE"),
        ("ALTER TABLE t RENAME COLUMN a TO b", "ALTER TABLE"),
        ("ALTER INDEX i RENAME TO j", "ALTER INDEX"),
        ("CREATE UNIQUE INDEX i ON t (id) WHERE id > 0", "CREATE INDEX"),
        ("CREATE VIEW v AS SELECT 1 AS a", "CREATE VIEW"),
        ("CREATE MATERIALIZED VIEW m AS SELECT 1 AS a", "CREATE MATERIALIZED VIEW"),
        ("DROP MATERIALIZED VIEW m", "DROP MATERIALIZED VIEW"),
        ("CREATE SEQUENCE s", "CREATE SEQUENCE"),
        ("ALTER SEQUENCE s RESTART", "ALTER SEQUENCE"),
        ("CREATE TYPE mood AS ENUM ('ok')", "CREATE TYPE"),
        ("COMMENT ON TABLE t IS 'x'", "COMMENT"),
        ("DROP TABLE IF EXISTS t CASCADE", "DROP TABLE"),
        ("DROP VIEW v", "DROP VIEW"),
        ("DROP INDEX i", "DROP INDEX"),
        ("DROP SEQUENCE s", "DROP SEQUENCE"),
        ("DROP TYPE mood", "DROP TYPE"),
        ("TRUNCATE t", "TRUNCATE TABLE"),
        ("INSERT INTO t VALUES (1) ON CONFLICT DO NOTHING", "INSERT"),
        ("UPDATE t SET id = 2", "UPDATE"),
        ("DELETE FROM t", "DELETE"),
        ("SELECT 1", "SELECT"),
        ("VALUES (1), (2)", "SELECT"),
        ("WITH gone AS (DELETE FROM t RETURNING *) SELECT * FROM gone", "SELECT"),
        ("EXPLAIN SELECT 1", "EXPLAIN"),
        ("EXPLAIN (ANALYZE, FORMAT JSON) DELETE FROM t", "EXPLAIN"),
    ],
)
def test_allowed_statements_are_accepted_and_labelled(
    sql: str, statement_type: str, settings: Settings
) -> None:
    assert [s.statement_type for s in prepare(sql, settings)] == [statement_type]


@pytest.mark.parametrize(
    "sql",
    [
        # leaving the sandbox role or loosening its limits
        "SET statement_timeout = 0",
        "SET LOCAL statement_timeout = 0",
        "SET ROLE sandbox_admin",
        "SET SESSION AUTHORIZATION postgres",
        "RESET ROLE",
        "RESET ALL",
        "ALTER ROLE CURRENT_USER PASSWORD 'x'",
        "ALTER ROLE CURRENT_USER SET work_mem = '1GB'",
        "CREATE ROLE evil",
        "GRANT SELECT ON t TO PUBLIC",
        "REVOKE ALL ON t FROM PUBLIC",
        "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO PUBLIC",
        # breaking the one-transaction-per-run rule
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT s",
        # code and files on the server
        "DO $$ BEGIN END $$",
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'",
        "CREATE PROCEDURE p() LANGUAGE sql AS 'SELECT 1'",
        "CALL p()",
        "CREATE TRIGGER g AFTER INSERT ON t EXECUTE FUNCTION f()",
        "CREATE EXTENSION dblink",
        "COPY t TO PROGRAM 'id'",
        "COPY t FROM '/etc/passwd'",
        "COPY t FROM STDIN",
        # leaving the schema
        "CREATE SCHEMA other",
        "DROP SCHEMA public CASCADE",
        "ALTER SCHEMA mine RENAME TO other",
        "ALTER TABLE t SET SCHEMA public",
        "CREATE DATABASE d",
        "DROP DATABASE sandbox",
        "DROP OWNED BY CURRENT_USER",
        # session state and maintenance
        "LISTEN c",
        "NOTIFY c",
        "PREPARE p AS SELECT 1",
        "EXECUTE p",
        "DECLARE c CURSOR FOR SELECT 1",
        "LOCK TABLE t",
        "VACUUM",
    ],
)
def test_everything_off_the_allowlist_is_forbidden(sql: str, settings: Settings) -> None:
    error = rejection(sql, settings)

    assert error.category == "forbidden"
    assert error.sqlstate is None  # it never reached PostgreSQL
    assert error.statement_index == 0


def test_explain_cannot_smuggle_a_forbidden_statement(settings: Settings) -> None:
    assert rejection("EXPLAIN ANALYZE EXECUTE p", settings).category == "forbidden"


def test_one_forbidden_statement_rejects_the_whole_run_and_is_located(settings: Settings) -> None:
    sql = "SELECT '😀'; SET ROLE x; SELECT 2"

    error = rejection(sql, settings)

    assert error.statement_index == 1
    assert error.statement_range is not None
    assert (error.statement_range.start, error.statement_range.end) == (13, 23)
    assert "SET" in error.message  # tells the user what was refused


# ---------------------------------------------------------------- function denylist


@pytest.mark.parametrize(
    "call",
    [
        "set_config('statement_timeout', '0', false)",
        "current_setting('server_version')",
        "pg_sleep(10)",
        "pg_sleep_for('10 s')",
        "pg_notify('channel', 'x')",
        "pg_advisory_lock(1)",
        "pg_try_advisory_xact_lock(1)",
        "pg_terminate_backend(1)",
        "pg_cancel_backend(1)",
        "pg_reload_conf()",
        "pg_read_file('/etc/passwd')",
        "pg_read_binary_file('/etc/passwd')",
        "pg_ls_dir('.')",
        "lo_create(0)",
        "dblink('host=x', 'SELECT 1')",
        # these run SQL given as a string, which the validator would never see
        "query_to_xml('SELECT pg_sleep(10)', true, true, '')",
        "query_to_xml_and_xmlschema('SELECT 1', true, true, '')",
        "ts_stat('SELECT 1')",
        "ts_rewrite('a'::tsquery, 'SELECT 1')",
    ],
)
def test_denied_functions_are_forbidden(call: str, settings: Settings) -> None:
    error = rejection(f"SELECT {call}", settings)

    assert error.category == "forbidden"
    assert call.split("(")[0] in error.message


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param("SELECT PG_SLEEP(1)", id="upper-case"),
        pytest.param("SELECT pg_catalog.pg_sleep(1)", id="schema-qualified"),
        pytest.param('SELECT "pg_sleep"(1)', id="quoted"),
        pytest.param("SELECT (1::float8).pg_sleep", id="attribute-notation"),
        # `x.f` calls f(x) when x has no column f; the parser only sees a column reference
        pytest.param("SELECT x.pg_sleep FROM abs(1::float8) x", id="column-notation"),
        pytest.param("SELECT x.current_setting FROM lower('a') x", id="column-notation-setting"),
        pytest.param("SELECT s.t.pg_sleep FROM s.t", id="column-notation-with-schema"),
        pytest.param("SELECT * FROM pg_sleep(1)", id="from-clause"),
        pytest.param("SELECT 1 WHERE (SELECT pg_sleep(1)) IS NULL", id="subquery"),
        pytest.param("WITH x AS (SELECT pg_sleep(1)) SELECT * FROM x", id="cte"),
        pytest.param("CREATE TABLE t (a text DEFAULT pg_sleep(1)::text)", id="column-default"),
        pytest.param("CREATE VIEW v AS SELECT pg_sleep(1)", id="view-body"),
        pytest.param("CREATE INDEX i ON t ((pg_sleep(1)::text))", id="index-expression"),
        pytest.param("EXPLAIN ANALYZE SELECT pg_sleep(1)", id="explain"),
        pytest.param("INSERT INTO t SELECT pg_sleep(1)", id="insert-select"),
    ],
)
def test_denied_function_is_found_wherever_it_hides(sql: str, settings: Settings) -> None:
    assert rejection(sql, settings).category == "forbidden"


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param("SELECT 'pg_sleep(1)'", id="inside-a-string"),
        pytest.param("SELECT 1 -- pg_sleep(1)", id="inside-a-comment"),
        pytest.param("CREATE TABLE t (pg_sleep int)", id="as-a-column-name"),
        pytest.param("SELECT pg_sleep FROM t", id="unqualified-column"),  # can never be a call
        pytest.param("SELECT pg_sleep.id FROM t AS pg_sleep", id="as-a-table-alias"),
        pytest.param("SELECT t.id, t.* FROM t", id="qualified-columns-and-star"),
        pytest.param("SELECT lower('A'), log(10), pg_size_pretty(1::bigint)", id="similar-names"),
    ],
)
def test_denylist_has_no_false_positives(sql: str, settings: Settings) -> None:
    assert len(prepare(sql, settings)) == 1


# ---------------------------------------------------------------- syntax errors and bad input


def test_syntax_error_carries_message_sqlstate_and_position(settings: Settings) -> None:
    error = rejection("SELECT 1; SELEC 2", settings)

    assert error.category == "syntax"
    assert error.sqlstate == "42601"
    assert 'at or near "SELEC"' in error.message
    assert error.position == 10


def test_syntax_error_position_is_right_after_non_ascii_text(settings: Settings) -> None:
    sql = "SELECT 'Привіт 😀'; SELEC 1"

    error = rejection(sql, settings)

    # 😀 takes two UTF-16 units, so the editor offset is one more than Python's index.
    assert error.position == sql.index("SELEC 1") + 1


def test_unterminated_string_is_a_syntax_error(settings: Settings) -> None:
    error = rejection("SELECT 'abc", settings)

    assert error.category == "syntax"
    assert error.position == 7


@pytest.mark.parametrize(
    "character", [pytest.param("\x00", id="nul"), pytest.param("\ud800", id="lone-surrogate")]
)
def test_characters_postgres_cannot_store_are_rejected(character: str, settings: Settings) -> None:
    """NUL is the dangerous one: the C parser stops there, so `SET ROLE` would go unchecked."""
    error = rejection(f"SELECT 1{character}; SET ROLE x", settings)

    assert error.category == "syntax"
    assert error.position == 8


# ---------------------------------------------------------------- limits


def test_statement_count_limit_is_inclusive(settings: Settings) -> None:
    limit = settings.max_statements_per_run

    assert len(prepare("SELECT 1;" * limit, settings)) == limit

    error = rejection("SELECT 1;" * (limit + 1), settings)
    assert error.category == "limit"
    assert error.sqlstate is None
    assert str(limit) in error.message


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param("SELECT " + "+".join(["1"] * 9_000), id="long-expression"),
        pytest.param("SELECT " + "(" * 9_000 + "1" + ")" * 9_000, id="nested-parentheses"),
        pytest.param(
            "SELECT * FROM " + "(SELECT * FROM " * 800 + "t" + ") x" * 800, id="subqueries"
        ),
    ],
)
def test_deeply_nested_sql_does_not_crash_the_validator(sql: str, settings: Settings) -> None:
    assert len(prepare(sql, settings)) == 1
