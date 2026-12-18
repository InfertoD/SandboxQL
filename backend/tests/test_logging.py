"""What the backend logs (PLAN.md P5 step 5, PROGRESS.md §7).

Logs may hold how a run went and how long it took, never what a visitor sent or who they are:
no SQL text, no client IP (SPEC §7: IPs are never stored) and no session ID (the API's only
credential). Each test drives real requests and inspects every log record the app writes.
"""

import logging
from collections.abc import Iterator
from ipaddress import ip_address

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

pytestmark = pytest.mark.usefixtures("clean_sandboxes")

PROXY = "10.0.0.1"
VISITOR = "203.0.113.77"
# Distinctive text inside each submitted script, to search the logs for.
SCRIPTS = {
    "committed": "SELECT 'marker-committed-7f3a'",
    "rolled_back": "INSERT INTO marker_missing_table_7f3a VALUES (1)",
    "rejected": "SET ROLE marker_role_7f3a",
    "empty": "-- marker-empty-7f3a",  # no statements: nothing ran, nothing to commit
}
SECRETS = ["7f3a", VISITOR, PROXY]

# The test client's own HTTP logging (it prints request URLs) is not the server's.
CLIENT_SIDE_LOGGERS = ("httpx", "httpcore")


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    app = create_app(
        settings.model_copy(
            update={
                "trusted_proxies": frozenset({ip_address(PROXY)}),
                "rate_limit_execute_per_minute": len(SCRIPTS),
            }
        )
    )
    with TestClient(
        app, client=(PROXY, 50000), headers={"X-Forwarded-For": VISITOR}
    ) as test_client:
        yield test_client


def server_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if not r.name.startswith(CLIENT_SIDE_LOGGERS)]


def formatted(record: logging.LogRecord) -> str:
    return logging.Formatter("%(name)s %(message)s").format(record)  # with any traceback


def test_runs_are_logged_with_outcome_and_duration_only(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """One line per run says whether it committed, rolled back, was rejected before reaching the
    database or held no statements, and how long it took: enough to operate the demo, nothing
    about the visitor."""
    caplog.set_level(logging.DEBUG)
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
    an unknown session and a validation error."""
    caplog.set_level(logging.DEBUG)
    session_id = client.post("/api/sessions").json()["session_id"]
    url = f"/api/sessions/{session_id}/execute"

    for script in SCRIPTS.values():
        client.post(url, json={"sql": script})
    assert client.post(url, json={"sql": "SELECT 'marker-limited-7f3a'"}).status_code == 429
    assert client.post(url, content=b"marker-7f3a" * 100_000).status_code == 413
    client.get(f"/api/sessions/{session_id}x/schema")  # malformed ID: 422
    client.get("/api/sessions/00000000-0000-4000-8000-000000007f3a")  # unknown: 404

    records = server_records(caplog)
    assert records, "the runs above must have been logged"
    for record in records:
        text = formatted(record)
        for secret in [*SECRETS, session_id]:
            assert secret not in text, f"{secret!r} logged by {record.name}: {text}"
