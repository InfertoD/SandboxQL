"""HTTP edge limits (SPEC.md §5.1, §6.5 item 14, §7; PLAN.md P5 steps 1-2): rate limiting of
session creation and runs, and the request body size limit.

Each test builds its own app, so rate-limit state never leaks between tests. The test client's
peer address is set explicitly, the way a real connection would arrive.
"""

import json
from collections.abc import Callable, Iterator
from ipaddress import ip_network
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from httpx import Response

from app.config import Settings

pytestmark = pytest.mark.usefixtures("clean_sandboxes")

PEER = "198.51.100.23"
PROXY = "10.0.0.1"


@pytest.fixture
def make_edge_client(make_client: Callable[..., TestClient]) -> Callable[..., TestClient]:
    """conftest's make_client, with requests coming from PEER unless told otherwise."""

    def make(peer: str = PEER, **overrides: Any) -> TestClient:
        return make_client(peer=peer, **overrides)

    return make


def new_session_url(client: TestClient) -> str:
    response = client.post("/api/sessions")
    assert response.status_code == 201
    return f"/api/sessions/{response.json()['session_id']}"


def assert_rate_limited(response: Response, max_wait_seconds: int) -> None:
    assert response.status_code == 429
    assert response.json()["code"] == "rate_limited"
    assert response.json()["message"]
    assert 1 <= int(response.headers["retry-after"]) <= max_wait_seconds


# ---------------------------------------------------------------- rate limits


def test_session_creation_is_rate_limited_per_ip(
    make_edge_client: Callable[..., TestClient],
) -> None:
    """SPEC §7: 10 per hour per IP. With 2 per hour, a token comes back every 30 minutes."""
    client = make_edge_client(rate_limit_create_per_hour=2)

    assert [client.post("/api/sessions").status_code for _ in range(2)] == [201, 201]
    assert_rate_limited(client.post("/api/sessions"), max_wait_seconds=1800)


def test_a_refused_creation_creates_nothing(
    make_edge_client: Callable[..., TestClient], admin_conn: psycopg.Connection
) -> None:
    """The limit protects the database: a refused request must not reach it."""
    client = make_edge_client(rate_limit_create_per_hour=1)
    client.post("/api/sessions")

    client.post("/api/sessions")

    assert admin_conn.execute("SELECT count(*) FROM app.sandbox_sessions").fetchone() == (1,)


def test_runs_are_rate_limited_per_ip(make_edge_client: Callable[..., TestClient]) -> None:
    """SPEC §7: 30 per minute per IP. With 2 per minute, a token comes back every 30 s."""
    client = make_edge_client(rate_limit_execute_per_minute=2)
    url = f"{new_session_url(client)}/execute"

    assert [client.post(url, json={"sql": "SELECT 1"}).status_code for _ in range(2)] == [200, 200]
    assert_rate_limited(client.post(url, json={"sql": "SELECT 1"}), max_wait_seconds=30)


def test_the_limit_applies_before_the_body_or_the_session_is_checked(
    make_edge_client: Callable[..., TestClient],
) -> None:
    """Otherwise malformed requests and made-up session IDs would be a free way to load the
    server: they cost a token like any other run."""
    client = make_edge_client(rate_limit_execute_per_minute=2)
    unknown = "/api/sessions/00000000-0000-4000-8000-000000000000/execute"

    assert client.post(unknown, json={"sql": "SELECT 1"}).status_code == 404
    # Sent as JSON, so it fails while the body is parsed, which happens before plain dependencies.
    malformed = client.post(
        unknown, content=b"not json", headers={"Content-Type": "application/json"}
    )
    assert malformed.status_code == 422
    assert_rate_limited(client.post(unknown, json={"sql": "SELECT 1"}), max_wait_seconds=30)


def test_creation_and_runs_have_separate_limits(
    make_edge_client: Callable[..., TestClient],
) -> None:
    client = make_edge_client(rate_limit_create_per_hour=1, rate_limit_execute_per_minute=1)
    url = f"{new_session_url(client)}/execute"

    assert client.post(url, json={"sql": "SELECT 1"}).status_code == 200  # not used up by create
    assert client.post("/api/sessions").status_code == 429
    assert client.post(url, json={"sql": "SELECT 1"}).status_code == 429


def test_other_routes_are_not_rate_limited(make_edge_client: Callable[..., TestClient]) -> None:
    """SPEC §5.1 limits only creation and runs. Reading, resetting and deleting are cheap and must
    keep working for a user who has hit the run limit."""
    client = make_edge_client(rate_limit_create_per_hour=1, rate_limit_execute_per_minute=1)
    session_url = new_session_url(client)
    client.post(f"{session_url}/execute", json={"sql": "SELECT 1"})
    # Both limits are used up, so the routes below are really tested while limited.
    assert client.post(f"{session_url}/execute", json={"sql": "SELECT 1"}).status_code == 429
    assert client.post("/api/sessions").status_code == 429

    for _ in range(3):
        assert client.get("/api/health").status_code == 200
        assert client.get(session_url).status_code == 200
        assert client.get(f"{session_url}/schema").status_code == 200
        assert client.post(f"{session_url}/reset").status_code == 200
    assert client.delete(session_url).status_code == 204


def test_spoofed_forwarded_for_does_not_give_a_fresh_limit(
    make_edge_client: Callable[..., TestClient],
) -> None:
    """Without a trusted proxy, X-Forwarded-For comes from the client and is ignored."""
    client = make_edge_client(rate_limit_create_per_hour=1)
    client.post("/api/sessions", headers={"X-Forwarded-For": "203.0.113.1"})

    response = client.post("/api/sessions", headers={"X-Forwarded-For": "203.0.113.2"})

    assert response.status_code == 429


def test_behind_a_trusted_proxy_each_client_has_its_own_limit(
    make_edge_client: Callable[..., TestClient],
) -> None:
    """In production every request arrives from the TLS proxy; without X-Forwarded-For all
    visitors would share one limit."""
    client = make_edge_client(
        peer=PROXY,
        rate_limit_create_per_hour=1,
        trusted_proxies=frozenset({ip_network(PROXY)}),
    )

    def create(client_ip: str) -> int:
        response: Response = client.post("/api/sessions", headers={"X-Forwarded-For": client_ip})
        return response.status_code

    assert create("203.0.113.1") == 201
    assert create("203.0.113.2") == 201
    assert create("203.0.113.1") == 429


def test_every_forwarded_for_line_is_read_in_order(
    make_edge_client: Callable[..., TestClient],
) -> None:
    """A client can send its own X-Forwarded-For; the proxy then adds a second header line.
    Reading only the first line would let the spoofed value pick the bucket. The lines are joined
    in order, so the proxy's entry is still the rightmost one."""
    client = make_edge_client(
        peer=PROXY,
        rate_limit_create_per_hour=1,
        trusted_proxies=frozenset({ip_network(PROXY)}),
    )
    spoofed_then_real = [("X-Forwarded-For", "1.2.3.4"), ("X-Forwarded-For", "203.0.113.7")]

    def create(headers: list[tuple[str, str]]) -> int:
        response: Response = client.post("/api/sessions", headers=headers)
        return response.status_code

    assert create(spoofed_then_real) == 201  # uses up 203.0.113.7's only token
    assert create(spoofed_then_real) == 429
    assert create([("X-Forwarded-For", "1.2.3.4")]) == 201  # 1.2.3.4's bucket was never used


def test_ipv6_clients_share_a_limit_per_48(make_edge_client: Callable[..., TestClient]) -> None:
    """A /48 holds 65 536 /64s and can be had for free; without a shared /48 limit one person
    gets a fresh limit per /64. The /48 allows 4 times the per-client limit."""
    client = make_edge_client(
        peer=PROXY,
        rate_limit_create_per_hour=1,
        trusted_proxies=frozenset({ip_network(PROXY)}),
    )

    def create(client_ip: str) -> int:
        response: Response = client.post("/api/sessions", headers={"X-Forwarded-For": client_ip})
        return response.status_code

    statuses = [create(f"2001:db8:abcd:{n:x}::1") for n in range(1, 8)]

    assert statuses == [201] * 4 + [429] * 3
    assert create("2001:db8:beef::1") == 201  # another /48


def test_rate_limited_is_documented_in_openapi(make_edge_client: Callable[..., TestClient]) -> None:
    paths = make_edge_client().get("/openapi.json").json()["paths"]

    for path in ("/api/sessions", "/api/sessions/{session_id}/execute"):
        response = paths[path]["post"]["responses"]["429"]
        assert response["content"]["application/json"]["schema"]["$ref"] == (
            "#/components/schemas/ApiError"
        )


# ---------------------------------------------------------------- body size


@pytest.mark.parametrize(
    "path",
    ["/api/sessions", "/api/sessions/00000000-0000-4000-8000-000000000000/execute"],
)
def test_a_1_mb_body_is_413_before_it_is_parsed(
    make_edge_client: Callable[..., TestClient], path: str
) -> None:
    """SPEC §6.5 item 14. The body is not even JSON: a 422 would mean it was read and parsed."""
    response = make_edge_client().post(
        path, content=b"x" * 1024 * 1024, headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 413
    assert response.json()["code"] == "payload_too_large"
    assert response.json()["message"]


def test_a_body_without_content_length_is_limited_while_it_streams(
    make_edge_client: Callable[..., TestClient],
) -> None:
    """A chunked upload announces no size, so the limit must also count the bytes as they come."""

    def chunks() -> Iterator[bytes]:
        for _ in range(64):
            yield b"x" * 16 * 1024  # 1 MiB in total

    response = make_edge_client().post(
        "/api/sessions/00000000-0000-4000-8000-000000000000/execute",
        content=chunks(),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["code"] == "payload_too_large"


def test_body_limit_is_inclusive(make_edge_client: Callable[..., TestClient]) -> None:
    client = make_edge_client(max_body_bytes=1000)
    url = f"{new_session_url(client)}/execute"
    body = json.dumps({"sql": "SELECT 1"}).encode()

    at_limit = client.post(
        url, content=body.ljust(1000), headers={"Content-Type": "application/json"}
    )
    over = client.post(url, content=body.ljust(1001), headers={"Content-Type": "application/json"})

    assert at_limit.status_code == 200
    assert over.status_code == 413


def test_the_longest_allowed_sql_fits_in_the_default_body_limit(
    make_edge_client: Callable[..., TestClient], settings: Settings
) -> None:
    """The body limit must never refuse SQL the SQL length limit allows. Worst case: every
    character JSON-escaped as a surrogate pair (\\ud83d\\ude00, 12 bytes)."""
    client = make_edge_client()
    url = f"{new_session_url(client)}/execute"
    sql = "SELECT '" + "😀" * (settings.max_sql_chars - 9) + "'"
    assert len(sql) == settings.max_sql_chars
    body = json.dumps({"sql": sql}).encode()  # ensure_ascii: 12 bytes per emoji
    assert len(body) > 200_000
    # The default limit is in force: one byte more than it is refused.
    over = client.post(
        url,
        content=body.ljust(settings.max_body_bytes + 1),
        headers={"Content-Type": "application/json"},
    )
    assert over.status_code == 413

    response = client.post(url, content=body, headers={"Content-Type": "application/json"})

    assert response.status_code == 200
    assert response.json()["error"] is None
