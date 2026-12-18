"""What the backend logs (PLAN.md P5 step 5, PROGRESS.md §7).

Logs may hold how a run went and how long it took, never what a visitor sent or who they are:
no SQL text, no client IP (SPEC §7: IPs are never stored) and no session ID (the API's only
credential). Each test drives real requests and inspects every log record the app writes.
"""

import logging
from collections.abc import Callable, Iterator
from ipaddress import ip_network

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

pytestmark = pytest.mark.usefixtures("clean_sandboxes")

PROXY = "10.0.0.1"
VISITOR = "203.0.113.77"
IPV6_VISITOR = "2001:db8:abcd:12::77"
IPV6_PREFIX = "2001:db8:abcd:12"  # covers the address and its /64 bucket key
# Distinctive text inside each submitted script, to search the logs for.
SCRIPTS = {
    "committed": "SELECT 'marker-committed-7f3a'",
    "rolled_back": "INSERT INTO marker_missing_table_7f3a VALUES (1)",
    "rejected": "SET ROLE marker_role_7f3a",
    "empty": "-- marker-empty-7f3a",  # no statements: nothing ran, nothing to commit
}
SECRETS = ["7f3a", VISITOR, IPV6_PREFIX, PROXY]

# The test client's own HTTP logging (it prints request URLs) is not the server's.
CLIENT_SIDE_LOGGERS = ("httpx", "httpcore")


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    """Requests arrive from the trusted proxy on behalf of VISITOR, as in production."""
    test_client = make_client(
        peer=PROXY,
        trusted_proxies=frozenset({ip_network(PROXY)}),
        rate_limit_execute_per_minute=len(SCRIPTS),
    )
    test_client.headers["X-Forwarded-For"] = VISITOR
    return test_client


@pytest.fixture
def uvicorn_access_logging() -> Iterator[logging.Logger]:
    """uvicorn.access as uvicorn's default logging config leaves it: enabled at INFO. Without
    uvicorn (TestClient does not run it) the logger would be quiet by accident, proving nothing."""
    access = logging.getLogger("uvicorn.access")
    saved = (access.level, access.disabled)
    access.setLevel(logging.INFO)
    access.disabled = False
    yield access
    access.setLevel(saved[0])
    access.disabled = saved[1]


def server_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if not r.name.startswith(CLIENT_SIDE_LOGGERS)]


def formatted(record: logging.LogRecord) -> str:
    return logging.Formatter("%(name)s %(message)s").format(record)  # with any traceback


def test_runs_are_logged_with_outcome_and_duration_only(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """One line per run says whether it committed, rolled back, was rejected before reaching the
    database or held no statements, and how long it took: enough to operate the demo, nothing
    about the visitor. No caplog.set_level: the app itself must let these lines through, or
    production would drop them."""
    session_id = client.post("/api/sessions").json()["session_id"]

    for script in SCRIPTS.values():
        assert (
            client.post(f"/api/sessions/{session_id}/execute", json={"sql": script}).status_code
            == 200
        )

    runs = [r for r in server_records(caplog) if "outcome=" in r.getMessage()]
    assert [r.getMessage().split("outcome=")[1].split()[0] for r in runs] == list(SCRIPTS)
    assert all("duration_ms=" in r.getMessage() for r in runs)
    assert all(r.levelno == logging.INFO for r in runs)


def test_nothing_identifying_or_submitted_reaches_the_logs(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Covers every path that might log: runs of each outcome, an oversized body, rate limiting,
    an unknown session, a validation error, and an IPv6 visitor."""
    caplog.set_level(logging.DEBUG)
    session_id = client.post("/api/sessions").json()["session_id"]
    url = f"/api/sessions/{session_id}/execute"

    for script in SCRIPTS.values():
        client.post(url, json={"sql": script})
    assert client.post(url, json={"sql": "SELECT 'marker-limited-7f3a'"}).status_code == 429
    assert client.post(url, content=b"marker-7f3a" * 100_000).status_code == 413
    client.get(f"/api/sessions/{session_id}x/schema")  # malformed ID: 422
    client.get("/api/sessions/00000000-0000-4000-8000-000000007f3a")  # unknown: 404
    ipv6 = {"X-Forwarded-For": IPV6_VISITOR}
    ipv6_session = client.post("/api/sessions", headers=ipv6).json()["session_id"]
    ipv6_url = f"/api/sessions/{ipv6_session}/execute"
    for script in SCRIPTS.values():
        client.post(ipv6_url, json={"sql": script}, headers=ipv6)
    assert client.post(ipv6_url, json={"sql": "SELECT 1"}, headers=ipv6).status_code == 429

    records = server_records(caplog)
    assert records, "the runs above must have been logged"
    for record in records:
        text = formatted(record)
        for secret in [*SECRETS, session_id, ipv6_session]:
            assert secret not in text, f"{secret!r} logged by {record.name}: {text}"


def test_the_app_silences_uvicorns_access_log(
    uvicorn_access_logging: logging.Logger, make_client: Callable[..., TestClient]
) -> None:
    """uvicorn's access log writes the client IP and the request path, which holds the session
    ID, for every request. Turning it off in the app works whatever command starts uvicorn."""
    client = make_client()
    assert client.get("/api/health").status_code == 200

    assert not uvicorn_access_logging.isEnabledFor(logging.INFO) or uvicorn_access_logging.disabled


def test_the_app_sends_its_info_lines_to_a_handler_once(
    make_client: Callable[..., TestClient], settings: Settings
) -> None:
    """Without it the run lines would be dropped in production (Python's default is WARNING).
    The tests build many apps; each must not add another handler, or every line is repeated."""
    make_client()
    app_logger = logging.getLogger("app")
    handlers = list(app_logger.handlers)

    create_app(settings)

    assert app_logger.isEnabledFor(logging.INFO)
    assert handlers, "the app logger needs a handler of its own"
    assert app_logger.handlers == handlers
