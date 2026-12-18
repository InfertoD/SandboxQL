"""HTTP contract of POST /api/sessions/{id}/execute (SPEC.md §5.1)."""

import json
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import UUID, uuid4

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
    assert set(body) == {"results", "error", "committed", "schema", "schema_stale", "duration_ms"}
    assert (body["committed"], body["error"], body["schema"]) == (True, None, None)
    assert body["schema_stale"] is False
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


def test_constraint_violation_reaches_the_client_with_every_field(
    client: TestClient, url: str
) -> None:
    client.post(url, json={"sql": "CREATE TABLE books (price int CHECK (price > 0))"})

    response = client.post(url, json={"sql": "SELECT '😀'; INSERT INTO books VALUES (-5)"})

    assert response.status_code == 200
    assert response.json()["error"] == {
        "category": "constraint",
        "constraint_type": "check",
        "sqlstate": "23514",
        "message": 'new row for relation "books" violates check constraint "books_price_check"',
        "detail": "Failing row contains (-5).",
        "hint": None,
        "table_name": "books",
        "column_name": None,
        "constraint_name": "books_price_check",
        "statement_index": 1,
        "statement_range": {"start": 13, "end": 42},  # the emoji counts as two
        "position": None,
    }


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


# ---------------------------------------------------------------- the session ID stays secret


def test_nothing_a_sandbox_can_see_leads_to_another_session(
    client: TestClient, connect_as_session: Callable[[UUID], psycopg.Connection]
) -> None:
    """The ID is the API's only credential. Every sandbox can list all schemas, roles and
    connections, so none of those names may contain an ID or work as one."""
    victim, attacker = (client.post("/api/sessions").json()["session_id"] for _ in range(2))
    connect_as_session(UUID(victim))  # makes the victim show up in pg_stat_activity too

    response = client.post(
        f"/api/sessions/{attacker}/execute",
        json={
            "sql": "SELECT nspname FROM pg_namespace;"
            "SELECT rolname FROM pg_roles;"
            "SELECT s::text FROM pg_stat_activity s;"
            "SELECT s::text FROM pg_db_role_setting s"
        },
    ).json()

    assert response["error"] is None
    schemas, _, activity, _ = response["results"]
    visible = json.dumps(response["results"])
    assert sum(name.startswith("sandbox_") for (name,) in schemas["rows"]) == 2
    assert activity["row_count"] >= 2
    assert victim not in visible
    assert UUID(victim).hex not in visible
    candidates = set(re.findall(r"[0-9a-f]{32}", visible))
    assert candidates
    for candidate in candidates:
        assert client.get(f"/api/sessions/{candidate}").status_code == 404


def test_unhandled_errors_do_not_log_the_session_id(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = str(uuid4())
    client.app.state.pool = None  # type: ignore[attr-defined]  # any route touching the DB fails
    raw = TestClient(client.app, raise_server_exceptions=False)

    assert raw.get(f"/api/sessions/{session_id}").status_code == 500

    assert "unhandled error on GET /api/sessions/" in caplog.text
    assert session_id not in caplog.text


# ---------------------------------------------------------------- reset during a run


def test_reset_during_a_run_stops_it_and_lets_queued_runs_continue(
    client: TestClient, url: str, admin_conn: psycopg.Connection
) -> None:
    """The run holds a lock on `t` for several seconds, which DROP SCHEMA would wait for."""
    client.post(url, json={"sql": "CREATE TABLE t (id int)"})
    slow = "SELECT count(*) FROM generate_series(1, 2500) a, generate_series(1, 2500) b;"

    with ThreadPoolExecutor() as threads:
        active = threads.submit(
            client.post, url, json={"sql": "INSERT INTO t VALUES (1);" + slow * 40}
        )
        deadline = time.monotonic() + 5
        while not admin_conn.execute(
            "SELECT 1 FROM pg_stat_activity WHERE usename ~ '^sb_' AND query ~ 'generate_series'"
        ).fetchone():
            assert time.monotonic() < deadline, "the run did not start"
            time.sleep(0.02)
        queued = threads.submit(client.post, url, json={"sql": "CREATE TABLE later (id int)"})
        time.sleep(0.2)

        started = time.monotonic()
        reset = client.post(url.replace("/execute", "/reset"))
        elapsed = time.monotonic() - started

    assert reset.status_code == 200
    assert elapsed < 3
    assert active.result().status_code == 200
    assert active.result().json()["error"]["message"]
    assert active.result().json()["committed"] is False
    # The queued run waits for the reset and then works on the empty sandbox.
    assert queued.result().status_code == 200
    assert queued.result().json()["committed"] is True
    tables = client.post(
        url,
        json={
            "sql": "SELECT relname FROM pg_class WHERE relkind = 'r' "
            "AND relnamespace = current_schema()::regnamespace"
        },
    ).json()
    assert tables["results"][0]["rows"] == [["later"]]
