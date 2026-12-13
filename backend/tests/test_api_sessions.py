"""HTTP contract for /api/sessions (SPEC.md §5.1)."""

import time
from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.sessions import role_name

pytestmark = pytest.mark.usefixtures("clean_sandboxes")


def create(client: TestClient) -> str:
    response = client.post("/api/sessions")
    assert response.status_code == 201
    session_id: str = response.json()["session_id"]
    return session_id


def test_create_session_returns_session_info(client: TestClient) -> None:
    response = client.post("/api/sessions")

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"session_id", "created_at", "expires_at"}
    assert UUID(body["session_id"]).version == 4


def test_get_session_returns_the_same_session(client: TestClient) -> None:
    session_id = create(client)

    response = client.get(f"/api/sessions/{session_id}")

    assert response.status_code == 200
    assert response.json()["session_id"] == session_id


def test_unknown_session_is_404_with_api_error(client: TestClient) -> None:
    response = client.get(f"/api/sessions/{uuid4()}")

    assert response.status_code == 404
    assert response.json()["code"] == "session_not_found"
    assert response.json()["message"]


def test_malformed_session_id_is_422(client: TestClient) -> None:
    assert client.get("/api/sessions/not-a-uuid").status_code == 422


def test_expired_session_is_404(client: TestClient, admin_conn: psycopg.Connection) -> None:
    session_id = create(client)
    admin_conn.execute(
        "UPDATE app.sandbox_sessions SET expires_at = now() - interval '1 second' WHERE id = %s",
        (session_id,),
    )

    assert client.get(f"/api/sessions/{session_id}").status_code == 404


def test_delete_session(client: TestClient) -> None:
    session_id = create(client)

    response = client.delete(f"/api/sessions/{session_id}")

    assert response.status_code == 204
    assert response.content == b""
    assert client.get(f"/api/sessions/{session_id}").status_code == 404
    assert client.delete(f"/api/sessions/{session_id}").status_code == 404


def test_reset_session_returns_empty_schema(client: TestClient) -> None:
    session_id = create(client)

    response = client.post(f"/api/sessions/{session_id}/reset")

    assert response.status_code == 200
    assert response.json() == {"tables": []}


def test_reset_unknown_session_is_404(client: TestClient) -> None:
    assert client.post(f"/api/sessions/{uuid4()}/reset").status_code == 404


def test_capacity_reached_is_503_with_api_error(make_client: Callable[..., TestClient]) -> None:
    client = make_client(max_active_sessions=1)
    create(client)

    response = client.post("/api/sessions")

    assert response.status_code == 503
    assert response.json()["code"] == "capacity_reached"


def test_background_reaper_drops_expired_sessions(
    make_client: Callable[..., TestClient], admin_conn: psycopg.Connection
) -> None:
    client = make_client(reaper_interval_seconds=0.1)
    session_id = UUID(create(client))
    admin_conn.execute(
        "UPDATE app.sandbox_sessions SET expires_at = now() - interval '1 second' WHERE id = %s",
        (session_id,),
    )

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        query = "SELECT 1 FROM pg_roles WHERE rolname = %s"
        if admin_conn.execute(query, (role_name(session_id),)).fetchone() is None:
            break
        time.sleep(0.05)
    else:
        pytest.fail("reaper did not drop the expired session within 5 seconds")


def test_openapi_documents_session_routes_and_error_shape(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()

    assert {
        "/api/sessions",
        "/api/sessions/{session_id}",
        "/api/sessions/{session_id}/reset",
    } <= set(schema["paths"])
    assert "ApiError" in schema["components"]["schemas"]
    assert "SchemaTree" in schema["components"]["schemas"]
