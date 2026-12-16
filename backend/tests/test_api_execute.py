"""HTTP contract of POST /api/sessions/{id}/execute (SPEC.md §5.1)."""

import json
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.usefixtures("clean_sandboxes")


@pytest.fixture
def url(client: TestClient) -> str:
    return f"/api/sessions/{client.post('/api/sessions').json()['session_id']}/execute"


def test_successful_run_returns_the_documented_shape(client: TestClient, url: str) -> None:
    response = client.post(url, json={"sql": "SELECT 1 AS one"})

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"results", "error", "committed", "schema", "duration_ms"}
    assert (body["committed"], body["error"], body["schema"]) == (True, None, None)
    (result,) = body["results"]
    assert result.pop("duration_ms") >= 0
    assert result == {
        "index": 0,
        "range": {"start": 0, "end": 15},
        "statement_type": "SELECT",
        "status": "ok",
        "command_tag": "SELECT 1",
        "columns": [{"name": "one", "type_name": "integer"}],
        "rows": [[1]],
        "row_count": 1,
        "truncated": False,
    }


@pytest.mark.parametrize(
    "sql",
    [
        pytest.param("SELEC 1", id="syntax-error"),
        pytest.param("SET ROLE x", id="forbidden"),
        pytest.param("SELECT * FROM missing", id="database-error"),
        pytest.param("SELECT '\x00'", id="nul-character"),
        pytest.param("SELECT '\ud800'", id="lone-surrogate"),
    ],
)
def test_sql_errors_are_200_with_an_error_body(client: TestClient, url: str, sql: str) -> None:
    # json.dumps escapes every non-ASCII character, as a browser does for a lone surrogate.
    response = client.post(
        url, content=json.dumps({"sql": sql}), headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 200
    assert response.json()["error"]["message"]
    assert response.json()["committed"] is False


def test_sql_length_limit_is_inclusive(client: TestClient, url: str) -> None:
    at_limit = "SELECT 1".ljust(20_000)

    assert client.post(url, json={"sql": at_limit}).status_code == 200

    too_long = client.post(url, json={"sql": at_limit + " "})
    assert too_long.status_code == 413
    assert too_long.json()["code"] == "payload_too_large"


@pytest.mark.parametrize("body", [{}, {"sql": None}, {"sql": 1}, {"sql": ["SELECT 1"]}, []])
def test_invalid_body_is_422(client: TestClient, url: str, body: Any) -> None:
    response = client.post(url, json=body)

    assert response.status_code == 422
    assert response.json()["code"] == "invalid_request"


def test_unknown_session_is_404(client: TestClient) -> None:
    response = client.post(f"/api/sessions/{uuid4()}/execute", json={"sql": "SELECT 1"})

    assert response.status_code == 404
    assert response.json()["code"] == "session_not_found"


def test_expired_session_is_404_and_runs_nothing(
    client: TestClient, url: str, admin_conn: psycopg.Connection
) -> None:
    admin_conn.execute("UPDATE app.sandbox_sessions SET expires_at = now() - interval '1 second'")

    response = client.post(url, json={"sql": "CREATE TABLE t (id int)"})

    assert (response.status_code, response.json()["code"]) == (404, "session_not_found")
    tables = admin_conn.execute("SELECT count(*) FROM pg_tables WHERE tablename = 't'").fetchone()
    assert tables == (0,)


@pytest.mark.parametrize("sql", ["SELECT 1", "SELECT 1/0"])
def test_running_sql_extends_the_session(
    client: TestClient, url: str, admin_conn: psycopg.Connection, sql: str
) -> None:
    """Someone debugging a failing query is active too, so errors must also extend it."""
    admin_conn.execute("UPDATE app.sandbox_sessions SET expires_at = now() + interval '1 minute'")

    client.post(url, json={"sql": sql})

    extended = admin_conn.execute(
        "SELECT expires_at > now() + interval '29 minutes' FROM app.sandbox_sessions"
    ).fetchone()
    assert extended == (True,)


def test_reset_clears_what_was_created_through_execute(client: TestClient, url: str) -> None:
    client.post(url, json={"sql": "CREATE TABLE t (id int)"})

    client.post(url.replace("/execute", "/reset"))

    assert client.post(url, json={"sql": "CREATE TABLE t (id int)"}).json()["error"] is None


def test_openapi_documents_execute_for_type_generation(client: TestClient) -> None:
    openapi = client.get("/openapi.json").json()

    responses = openapi["paths"]["/api/sessions/{session_id}/execute"]["post"]["responses"]
    assert {"200", "404", "413", "422"} <= set(responses)
    assert "schema" in openapi["components"]["schemas"]["ExecuteResponse"]["properties"]
