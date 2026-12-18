"""HTTP side of schema introspection (SPEC.md §4, §5.1, PLAN.md P4 step 3):
GET /api/sessions/{id}/schema, the `schema` field of /execute, and the tree /reset returns.

User decisions (2026-12-18):
- `schema` is returned only when a committed statement can change the tree. CREATE/ALTER SEQUENCE,
  COMMENT and CREATE MATERIALIZED VIEW are DDL, but the tree would be identical: `null`.
- A sandbox whose definitions are locked by an open transaction: GET /schema answers 503
  `schema_busy` with `Retry-After: 1` after a short wait.
- If the tree cannot be loaded after a successful COMMIT, /execute still reports success
  (`committed: true`, `schema: null`) and logs the failure. A 500 would make the client re-run SQL
  that was already committed.
- `schema_stale` tells the two meanings of `schema: null` apart: it is true only when committed
  statements changed the structure but the tree could not be loaded, so the client must call
  GET /schema. In every other case it is false.
- At most MAX_CONCURRENT_INTROSPECTIONS schema reads run at once, so that GET /schema on a locked
  sandbox cannot fill the admin pool. GET /schema answers 503 `schema_busy` at once when none is
  free; the refresh after /execute and /reset wait for one.
- /reset never fails after the reset happened: a reset sandbox is empty, so if its tree cannot be
  read, the empty tree is returned.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, NoReturn, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pglast import ast, parse_sql

from app import validation
from app.introspection import SchemaBusy

pytestmark = pytest.mark.usefixtures("clean_sandboxes")


@pytest.fixture
def session_url(client: TestClient) -> str:
    return f"/api/sessions/{client.post('/api/sessions').json()['session_id']}"


def execute(client: TestClient, session_url: str, sql: str) -> dict[str, Any]:
    response = client.post(f"{session_url}/execute", json={"sql": sql})
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def session_id_of(session_url: str) -> UUID:
    return UUID(session_url.rsplit("/", 1)[1])


@contextmanager
def every_introspection_permit_taken(client: TestClient) -> Iterator[None]:
    """Hold all of the app's schema-read permits, as concurrent reads would. Acquired and released
    on the app's own event loop."""
    permits = cast(asyncio.Semaphore, cast(FastAPI, client.app).state.introspection_permits)
    assert client.portal is not None
    taken = 0
    while not permits.locked():
        client.portal.call(permits.acquire)
        taken += 1
    try:
        yield
    finally:
        for _ in range(taken):
            client.portal.call(permits.release)


def schema(client: TestClient, session_url: str) -> dict[str, Any]:
    response = client.get(f"{session_url}/schema")
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


# ---------------------------------------------------------------- GET /schema


def test_new_session_has_an_empty_schema(client: TestClient, session_url: str) -> None:
    assert schema(client, session_url) == {"tables": []}


def test_schema_returns_the_documented_json_shape(client: TestClient, session_url: str) -> None:
    """Field names as the generated TypeScript types will see them (`default`, `type`,
    `references`), not only as Python sees them."""
    execute(
        client,
        session_url,
        "CREATE TABLE authors (id int PRIMARY KEY);"
        "CREATE TABLE books (author_id int NOT NULL DEFAULT 1 REFERENCES authors)",
    )

    books = schema(client, session_url)["tables"][1]

    assert books == {
        "name": "books",
        "kind": "table",
        "columns": [
            {
                "name": "author_id",
                "position": 1,
                "data_type": "integer",
                "nullable": False,
                "default": "1",
                "is_identity": False,
            }
        ],
        "constraints": [
            {
                "name": "books_author_id_fkey",
                "type": "foreign_key",
                "columns": ["author_id"],
                "definition": "FOREIGN KEY (author_id) REFERENCES authors(id)",
                "references": {"table": "authors", "columns": ["id"]},
            }
        ],
        "indexes": [],
    }


def test_schema_of_unknown_session_is_404(client: TestClient) -> None:
    response = client.get(f"/api/sessions/{uuid4()}/schema")

    assert response.status_code == 404
    assert response.json()["code"] == "session_not_found"


def test_schema_of_expired_session_is_404(
    client: TestClient, session_url: str, admin_conn: psycopg.Connection
) -> None:
    """The schema of an expired session still exists until the reaper's next tick; it must not be
    readable in the meantime."""
    admin_conn.execute(
        "UPDATE app.sandbox_sessions SET expires_at = now() - interval '1 second' WHERE id = %s",
        (session_url.rsplit("/", 1)[1],),
    )

    response = client.get(f"{session_url}/schema")

    assert response.status_code == 404
    assert response.json()["code"] == "session_not_found"


def test_schema_with_malformed_session_id_is_422(client: TestClient) -> None:
    response = client.get("/api/sessions/not-a-uuid/schema")

    assert response.status_code == 422
    assert response.json()["code"] == "invalid_request"


def test_reading_the_schema_does_not_extend_the_session(
    client: TestClient, session_url: str
) -> None:
    """Only /execute counts as activity (like GET /sessions/{id}); a tab left open must not keep a
    sandbox alive by refreshing its sidebar."""
    before = client.get(session_url).json()["expires_at"]

    schema(client, session_url)

    assert client.get(session_url).json()["expires_at"] == before


def test_openapi_documents_the_schema_route(client: TestClient) -> None:
    route = client.get("/openapi.json").json()["paths"]["/api/sessions/{session_id}/schema"]["get"]

    def ref(status: str) -> str:
        reference: str = route["responses"][status]["content"]["application/json"]["schema"]["$ref"]
        return reference

    assert ref("200") == "#/components/schemas/SchemaTree"
    assert ref("404") == "#/components/schemas/ApiError"
    assert ref("422") == "#/components/schemas/ApiError"
    assert ref("503") == "#/components/schemas/ApiError"


def test_schema_of_a_locked_sandbox_is_503_schema_busy(
    client: TestClient,
    session_url: str,
    connect_as_session: Callable[[UUID], psycopg.Connection],
) -> None:
    """An open ALTER TABLE (e.g. the user's run in another tab) locks the definitions of `t`. The
    client gets a clear, retryable answer instead of a hang or a 500."""
    execute(
        client,
        session_url,
        "CREATE TABLE t (a int DEFAULT 7 CHECK (a > 0), b text); CREATE INDEX t_b_idx ON t (b)",
    )
    conn = connect_as_session(session_id_of(session_url))

    with conn.transaction():
        conn.execute("ALTER TABLE t ADD COLUMN pending int")
        response = client.get(f"{session_url}/schema")
        raise psycopg.Rollback  # leave the transaction without committing it

    assert response.status_code == 503
    assert response.json()["code"] == "schema_busy"
    assert response.json()["message"]
    assert response.headers["retry-after"] == "1"


def test_schema_answers_busy_at_once_when_every_permit_is_taken(
    client: TestClient, session_url: str
) -> None:
    """The attack this prevents: many GET /schema on a locked sandbox, each holding an admin pool
    connection for up to 1 s, would stall every other user's /execute, /reset and session
    creation. With no permit free, the request is refused without touching the pool."""
    with every_introspection_permit_taken(client):
        started = time.monotonic()
        response = client.get(f"{session_url}/schema")
        elapsed = time.monotonic() - started

    assert response.status_code == 503
    assert response.json()["code"] == "schema_busy"
    assert response.headers["retry-after"] == "1"
    assert elapsed < 0.5
    assert client.get(f"{session_url}/schema").status_code == 200  # permits released


def test_refresh_after_ddl_waits_for_a_permit(client: TestClient, session_url: str) -> None:
    """The refresh already holds the sandbox's run slot and its tree matters, so it waits instead
    of reporting a stale tree."""
    with ThreadPoolExecutor(max_workers=1) as threads:
        with every_introspection_permit_taken(client):
            run = threads.submit(execute, client, session_url, "CREATE TABLE t (a int)")
            time.sleep(1)
            assert not run.done()
        body = run.result(timeout=10)

    assert (body["committed"], body["schema_stale"]) == (True, False)
    assert [t["name"] for t in body["schema"]["tables"]] == ["t"]


def test_reset_waits_for_a_permit(client: TestClient, session_url: str) -> None:
    execute(client, session_url, "CREATE TABLE t (a int)")

    with ThreadPoolExecutor(max_workers=1) as threads:
        with every_introspection_permit_taken(client):
            reset = threads.submit(client.post, f"{session_url}/reset")
            time.sleep(1)
            assert not reset.done()
        response = reset.result(timeout=10)

    assert response.status_code == 200
    assert response.json() == {"tables": []}


# ---------------------------------------------------------------- `schema` in /execute


DDL_SETUP = (
    "CREATE TABLE t (a int CONSTRAINT t_a_positive CHECK (a > 0));"
    "CREATE INDEX t_a_idx ON t (a);"
    "CREATE TABLE base (a int);"
    "CREATE VIEW v AS SELECT a FROM base;"
    "CREATE TYPE kind AS ENUM ('x')"
)
CHANGES_SCHEMA = [
    pytest.param("CREATE TABLE extra (x int)", id="create-table"),
    pytest.param("CREATE TABLE extra AS SELECT 1 AS x", id="create-table-as"),
    pytest.param("SELECT 1 AS x INTO extra", id="select-into"),
    # In a UNION, INTO sits on the leftmost SELECT, not on the top-level node.
    pytest.param("SELECT 1 AS x INTO extra UNION SELECT 2", id="select-into-union"),
    pytest.param("ALTER TABLE t ADD COLUMN extra int", id="alter-table"),
    pytest.param("ALTER TABLE t ADD CONSTRAINT t_a_small CHECK (a < 100)", id="add-constraint"),
    pytest.param("ALTER TABLE t DROP CONSTRAINT t_a_positive", id="drop-constraint"),
    pytest.param("ALTER TABLE t RENAME COLUMN a TO renamed", id="rename-column"),
    pytest.param("ALTER TABLE t RENAME TO renamed", id="rename-table"),
    pytest.param("ALTER INDEX t_a_idx RENAME TO renamed_idx", id="rename-index"),
    pytest.param("DROP TABLE t", id="drop-table"),
    pytest.param("CREATE INDEX extra ON t (a)", id="create-index"),
    pytest.param("DROP INDEX t_a_idx", id="drop-index"),
    pytest.param("CREATE VIEW extra AS SELECT a FROM t", id="create-view"),
    pytest.param("DROP VIEW v", id="drop-view"),
    pytest.param("CREATE TYPE extra AS ENUM ('x')", id="create-type"),
    pytest.param("DROP TYPE kind", id="drop-type"),
    # ANALYZE really runs the statement, so the table is created.
    pytest.param("EXPLAIN ANALYZE CREATE TABLE extra AS SELECT 1 AS x", id="explain-analyze-ctas"),
]

DATA_SETUP = "CREATE TABLE t (a int); CREATE SEQUENCE s"
DATA_ONLY = [
    pytest.param("INSERT INTO t VALUES (1)", id="insert"),
    pytest.param("INSERT INTO t VALUES (1) RETURNING a", id="insert-returning"),
    pytest.param("UPDATE t SET a = 2", id="update"),
    pytest.param("DELETE FROM t", id="delete"),
    pytest.param("SELECT * FROM t", id="select"),
    pytest.param("WITH ins AS (INSERT INTO t VALUES (1) RETURNING a) SELECT * FROM ins", id="cte"),
    pytest.param("EXPLAIN SELECT * FROM t", id="explain"),
    pytest.param("EXPLAIN ANALYZE INSERT INTO t VALUES (1)", id="explain-analyze-insert"),
    # Without ANALYZE, EXPLAIN only plans the statement: no table is created.
    pytest.param("EXPLAIN CREATE TABLE extra AS SELECT 1 AS x", id="explain-ctas"),
    pytest.param(
        "EXPLAIN (ANALYZE false) CREATE TABLE extra AS SELECT 1 AS x", id="explain-analyze-false"
    ),
    pytest.param("TRUNCATE t", id="truncate"),
    # DDL that cannot change the tree: sequences, comments and materialized views are not in it.
    pytest.param("CREATE SEQUENCE extra", id="create-sequence"),
    pytest.param("ALTER SEQUENCE s RESTART WITH 5", id="alter-sequence"),
    pytest.param("COMMENT ON TABLE t IS 'books'", id="comment"),
    pytest.param("CREATE MATERIALIZED VIEW extra AS SELECT 1 AS x", id="create-materialized-view"),
]


@pytest.mark.parametrize("ddl", CHANGES_SCHEMA)
def test_committed_ddl_returns_the_refreshed_schema(
    client: TestClient, session_url: str, ddl: str
) -> None:
    """SPEC §4: the sidebar refreshes after DDL without another request. The tree must be the
    state after the run, the same one GET /schema returns."""
    execute(client, session_url, DDL_SETUP)

    body = execute(client, session_url, ddl)

    assert body["committed"] is True
    assert body["schema"] is not None
    assert body["schema_stale"] is False
    assert body["schema"] == schema(client, session_url)


@pytest.mark.parametrize("dml", DATA_ONLY)
def test_data_only_runs_return_no_schema(client: TestClient, session_url: str, dml: str) -> None:
    """These never change the tree, so the client keeps the tree it has, and that tree is still
    correct."""
    execute(client, session_url, DATA_SETUP)
    before = schema(client, session_url)

    body = execute(client, session_url, dml)

    assert body["committed"] is True
    assert body["schema"] is None
    assert body["schema_stale"] is False
    assert schema(client, session_url) == before


# How each statement type on the allowlist (SPEC §6.3) affects the tree. "depends": some forms
# change it (CREATE TABLE AS, SELECT INTO, EXPLAIN ANALYZE of those) and some do not.
SCHEMA_EFFECT: dict[type[ast.Node], str] = {
    ast.CreateStmt: "changes",
    ast.AlterTableStmt: "changes",
    ast.RenameStmt: "changes",
    ast.IndexStmt: "changes",
    ast.ViewStmt: "changes",
    ast.CreateEnumStmt: "changes",
    ast.DropStmt: "changes",
    ast.CreateSeqStmt: "data only",
    ast.AlterSeqStmt: "data only",
    ast.CommentStmt: "data only",
    ast.TruncateStmt: "data only",
    ast.InsertStmt: "data only",
    ast.UpdateStmt: "data only",
    ast.DeleteStmt: "data only",
    ast.CreateTableAsStmt: "depends",
    ast.SelectStmt: "depends",
    ast.ExplainStmt: "depends",
}


def statement_type(sql: str) -> type[ast.Node]:
    return type(parse_sql(sql)[0].stmt)


def test_every_allowed_statement_type_is_classified() -> None:
    """Allowing a new statement type must force a decision on whether it refreshes the tree, and a
    test for it. ALLOWED_STATEMENT_TYPES is the gate `_allowed_label` checks first, so nothing can
    be allowed without being in it. Fails when the allowlist and SCHEMA_EFFECT disagree."""
    assert set(SCHEMA_EFFECT) == validation.ALLOWED_STATEMENT_TYPES


def test_every_classified_type_has_examples_on_the_right_side() -> None:
    changing = {statement_type(str(p.values[0])) for p in CHANGES_SCHEMA}
    data_only = {statement_type(str(p.values[0])) for p in DATA_ONLY}

    for node_type, effect in SCHEMA_EFFECT.items():
        expected = {
            "changes": (True, False),
            "data only": (False, True),
            "depends": (True, True),
        }[effect]
        assert (node_type in changing, node_type in data_only) == expected, node_type.__name__


def test_ddl_mixed_with_dml_returns_the_schema(client: TestClient, session_url: str) -> None:
    body = execute(
        client,
        session_url,
        "CREATE TABLE t (a int); INSERT INTO t VALUES (1); SELECT * FROM t",
    )

    assert [t["name"] for t in body["schema"]["tables"]] == ["t"]


def test_table_created_and_dropped_in_one_run_gives_an_empty_tree(
    client: TestClient, session_url: str
) -> None:
    """The structure changed and ended up empty: an empty tree, not `null` (which would mean
    'keep showing the old tree')."""
    execute(client, session_url, "CREATE TABLE old (x int)")

    body = execute(client, session_url, "CREATE TABLE tmp (x int); DROP TABLE tmp, old")

    assert body["schema"] == {"tables": []}


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param(
            "CREATE TABLE t (a int CHECK (a > 0)); INSERT INTO t VALUES (-1)", id="db-error"
        ),
        pytest.param("CREATE TABLE t (a int); SET ROLE x", id="forbidden"),
        pytest.param("CREATE TABLE t (a int); CREAT TABLE u ()", id="syntax-error"),
    ],
)
def test_rolled_back_ddl_returns_no_schema(client: TestClient, session_url: str, sql: str) -> None:
    """Nothing was committed, so the structure did not change."""
    body = execute(client, session_url, sql)

    assert body["committed"] is False
    assert body["schema"] is None
    assert body["schema_stale"] is False
    assert schema(client, session_url) == {"tables": []}


def test_ddl_refused_by_the_table_limit_at_commit_returns_no_schema(
    make_client: Callable[..., TestClient],
) -> None:
    """The final quota check runs after every statement succeeded, just before COMMIT."""
    client = make_client(max_tables=1)
    session_url = f"/api/sessions/{client.post('/api/sessions').json()['session_id']}"

    body = execute(client, session_url, "CREATE TABLE a (x int); CREATE TABLE b (x int)")

    assert (body["committed"], body["error"]["category"]) == (False, "limit")
    assert body["schema"] is None
    assert body["schema_stale"] is False
    assert schema(client, session_url) == {"tables": []}


def test_committed_run_whose_tree_cannot_be_loaded_still_reports_success(
    client: TestClient,
    session_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The COMMIT already happened, so the run succeeded: the client must not see an error and run
    the INSERT again. The failure is logged for us, without the session ID (a credential).

    The only mock in this file: nothing else can make the catalog read fail after a COMMIT on
    demand. An open lock cannot be used, since the run's own storage check would wait for it too.
    The API must call `introspection.load_schema` through the module for this patch to apply."""

    async def failing_load_schema(*_: object, **__: object) -> NoReturn:
        raise RuntimeError("catalog read failed")

    monkeypatch.setattr("app.introspection.load_schema", failing_load_schema)

    body = execute(client, session_url, "CREATE TABLE t (a int); INSERT INTO t VALUES (1)")

    assert (body["committed"], body["error"], body["schema"]) == (True, None, None)
    assert body["schema_stale"] is True  # the client must fetch GET /schema itself
    assert execute(client, session_url, "SELECT count(*) FROM t")["results"][0]["rows"] == [[1]]
    errors = [r for r in caplog.records if r.name.startswith("app") and r.levelno >= logging.ERROR]
    assert errors, "the failure must be logged"
    for record in errors:
        logged = logging.Formatter().format(record)  # message plus traceback
        assert "catalog read failed" in logged
        assert str(session_id_of(session_url)) not in logged


def test_data_only_run_never_loads_the_tree(
    client: TestClient, session_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A data-only run has no tree to refresh: it must not read the catalogs at all, so a failing
    load can never mark its (unchanged) tree as stale. Same mock as above, counting its calls."""
    execute(client, session_url, "CREATE TABLE t (a int)")  # before the patch, on purpose
    calls: list[object] = []

    async def failing_load_schema(*args: object, **__: object) -> NoReturn:
        calls.append(args)
        raise RuntimeError("catalog read failed")

    monkeypatch.setattr("app.introspection.load_schema", failing_load_schema)

    body = execute(client, session_url, "INSERT INTO t VALUES (1)")

    assert (body["committed"], body["schema"], body["schema_stale"]) == (True, None, False)
    assert calls == []


def test_openapi_documents_schema_stale(client: TestClient) -> None:
    """The generated TypeScript type must carry the flag, or the client cannot react to it."""
    components = client.get("/openapi.json").json()["components"]["schemas"]

    assert components["ExecuteResponse"]["properties"]["schema_stale"]["type"] == "boolean"


# ---------------------------------------------------------------- /reset


def test_reset_returns_the_now_empty_schema(client: TestClient, session_url: str) -> None:
    execute(
        client, session_url, "CREATE TABLE t (a int PRIMARY KEY); CREATE VIEW v AS SELECT 1 AS x"
    )

    response = client.post(f"{session_url}/reset")

    assert response.status_code == 200
    assert response.json() == {"tables": []}
    assert schema(client, session_url) == {"tables": []}


def test_reset_returns_an_empty_tree_when_the_schema_cannot_be_read(
    client: TestClient,
    session_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The reset already happened, and a reset sandbox is empty by definition: answering 503 would
    make the client think it failed. Mocked: right after a reset there is nothing in the sandbox
    that could be locked, and the reset itself waits for a permit, so no real lock can do this."""

    async def busy_load_schema(*_: object, **__: object) -> NoReturn:
        raise SchemaBusy

    execute(client, session_url, "CREATE TABLE t (a int)")
    monkeypatch.setattr("app.introspection.load_schema", busy_load_schema)

    response = client.post(f"{session_url}/reset")

    assert response.status_code == 200
    assert response.json() == {"tables": []}
    warnings = [
        r for r in caplog.records if r.name.startswith("app") and r.levelno == logging.WARNING
    ]
    assert warnings, "the fallback must be logged"
    for record in warnings:
        assert str(session_id_of(session_url)) not in logging.Formatter().format(record)
    monkeypatch.undo()
    assert schema(client, session_url) == {"tables": []}  # the reset really happened


def test_openapi_does_not_document_503_for_reset(client: TestClient) -> None:
    """SPEC §5.1: reset answers 200 or 404, never schema_busy."""
    route = client.get("/openapi.json").json()["paths"]["/api/sessions/{session_id}/reset"]["post"]

    assert "503" not in route["responses"]
