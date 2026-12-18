"""HTTP side of schema introspection (SPEC.md §4, §5.1, PLAN.md P4 step 3):
GET /api/sessions/{id}/schema, the `schema` field of /execute, and the tree /reset returns."""

from collections.abc import Callable
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.usefixtures("clean_sandboxes")


@pytest.fixture
def session_url(client: TestClient) -> str:
    return f"/api/sessions/{client.post('/api/sessions').json()['session_id']}"


def execute(client: TestClient, session_url: str, sql: str) -> dict[str, Any]:
    response = client.post(f"{session_url}/execute", json={"sql": sql})
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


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


# ---------------------------------------------------------------- `schema` in /execute


@pytest.mark.parametrize(
    "ddl",
    [
        pytest.param("CREATE TABLE extra (x int)", id="create-table"),
        pytest.param("CREATE TABLE extra AS SELECT 1 AS x", id="create-table-as"),
        pytest.param("SELECT 1 AS x INTO extra", id="select-into"),
        pytest.param("ALTER TABLE t ADD COLUMN extra int", id="alter-table"),
        pytest.param("ALTER TABLE t RENAME COLUMN a TO renamed", id="rename-column"),
        pytest.param("ALTER TABLE t RENAME TO renamed", id="rename-table"),
        pytest.param("DROP TABLE t", id="drop-table"),
        pytest.param("CREATE INDEX extra ON t (a)", id="create-index"),
        pytest.param("DROP INDEX t_a_idx", id="drop-index"),
        pytest.param("CREATE VIEW extra AS SELECT a FROM t", id="create-view"),
        pytest.param("CREATE TYPE extra AS ENUM ('x')", id="create-type"),
        pytest.param(
            "EXPLAIN ANALYZE CREATE TABLE extra AS SELECT 1 AS x", id="explain-analyze-ctas"
        ),
    ],
)
def test_committed_ddl_returns_the_refreshed_schema(
    client: TestClient, session_url: str, ddl: str
) -> None:
    """SPEC §4: the sidebar refreshes after DDL without another request. The tree must be the
    state after the run, the same one GET /schema returns."""
    execute(client, session_url, "CREATE TABLE t (a int); CREATE INDEX t_a_idx ON t (a)")

    body = execute(client, session_url, ddl)

    assert body["committed"] is True
    assert body["schema"] is not None
    assert body["schema"] == schema(client, session_url)


@pytest.mark.parametrize(
    "dml",
    [
        pytest.param("INSERT INTO t VALUES (1)", id="insert"),
        pytest.param("INSERT INTO t VALUES (1) RETURNING a", id="insert-returning"),
        pytest.param("UPDATE t SET a = 2", id="update"),
        pytest.param("DELETE FROM t", id="delete"),
        pytest.param("SELECT * FROM t", id="select"),
        pytest.param(
            "WITH ins AS (INSERT INTO t VALUES (1) RETURNING a) SELECT * FROM ins", id="cte"
        ),
        pytest.param("EXPLAIN SELECT * FROM t", id="explain"),
        pytest.param("EXPLAIN ANALYZE INSERT INTO t VALUES (1)", id="explain-analyze-insert"),
        pytest.param("TRUNCATE t", id="truncate"),
    ],
)
def test_data_only_runs_return_no_schema(client: TestClient, session_url: str, dml: str) -> None:
    """These change rows, never the structure, so the client keeps the tree it has, and that tree
    is still correct."""
    execute(client, session_url, "CREATE TABLE t (a int)")
    before = schema(client, session_url)

    body = execute(client, session_url, dml)

    assert body["committed"] is True
    assert body["schema"] is None
    assert schema(client, session_url) == before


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
    assert schema(client, session_url) == {"tables": []}


# ---------------------------------------------------------------- /reset


def test_reset_returns_the_now_empty_schema(client: TestClient, session_url: str) -> None:
    execute(
        client, session_url, "CREATE TABLE t (a int PRIMARY KEY); CREATE VIEW v AS SELECT 1 AS x"
    )

    response = client.post(f"{session_url}/reset")

    assert response.status_code == 200
    assert response.json() == {"tables": []}
    assert schema(client, session_url) == {"tables": []}
