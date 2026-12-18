"""The in-memory rate limiter and client IP resolution (SPEC.md §7, PLAN.md P5 step 1).

Pure logic, no database. Time is a plain controllable clock, so refills can be tested without
waiting: the limiter takes the clock as an argument (time.monotonic in the app).
"""

from ipaddress import ip_address

import pytest
from app.ratelimit import PRUNE_INTERVAL_SECONDS, RateLimiter, Rule, client_ip


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


def limiter(clock: Clock, capacity: int = 3, period_seconds: float = 60) -> RateLimiter:
    return RateLimiter({"execute": Rule(capacity, period_seconds)}, clock)


# ---------------------------------------------------------------- token bucket


def test_a_full_bucket_allows_its_capacity_at_once_then_refuses(clock: Clock) -> None:
    """A burst up to the limit is fine (a user running a few scripts quickly); one more is not."""
    rate = limiter(clock)

    assert [rate.hit("198.51.100.1", "execute") for _ in range(3)] == [0, 0, 0]
    assert rate.hit("198.51.100.1", "execute") > 0


def test_refusal_says_how_long_until_the_next_token(clock: Clock) -> None:
    """3 per 60 s is one token every 20 s: the client is told exactly that (Retry-After)."""
    rate = limiter(clock)
    for _ in range(3):
        rate.hit("198.51.100.1", "execute")

    assert rate.hit("198.51.100.1", "execute") == pytest.approx(20)
    clock.now = 5
    assert rate.hit("198.51.100.1", "execute") == pytest.approx(15)


def test_refused_requests_do_not_push_the_next_token_further_away(clock: Clock) -> None:
    """Retrying early must not punish the client by consuming tokens it never got."""
    rate = limiter(clock)
    for _ in range(3):
        rate.hit("198.51.100.1", "execute")
    for _ in range(10):
        rate.hit("198.51.100.1", "execute")

    clock.now = 20
    assert rate.hit("198.51.100.1", "execute") == 0


def test_tokens_come_back_gradually(clock: Clock) -> None:
    rate = limiter(clock)
    for _ in range(3):
        rate.hit("198.51.100.1", "execute")

    clock.now = 20
    assert rate.hit("198.51.100.1", "execute") == 0
    assert rate.hit("198.51.100.1", "execute") > 0


def test_a_long_pause_never_saves_up_more_than_the_capacity(clock: Clock) -> None:
    rate = limiter(clock)
    rate.hit("198.51.100.1", "execute")

    clock.now = 10_000
    assert [rate.hit("198.51.100.1", "execute") for _ in range(3)] == [0, 0, 0]
    assert rate.hit("198.51.100.1", "execute") > 0


def test_each_ip_and_each_bucket_has_its_own_tokens(clock: Clock) -> None:
    rate = RateLimiter({"execute": Rule(1, 60), "create_session": Rule(1, 3600)}, clock)

    assert rate.hit("198.51.100.1", "execute") == 0
    assert rate.hit("198.51.100.1", "execute") > 0
    assert rate.hit("198.51.100.2", "execute") == 0  # another IP
    assert rate.hit("198.51.100.1", "create_session") == 0  # another bucket


def test_idle_full_buckets_are_forgotten(clock: Clock) -> None:
    """Memory stays bounded by recent clients: once a bucket would be full again, keeping it
    changes nothing. Pruning runs on a hit, at most every PRUNE_INTERVAL_SECONDS."""
    rate = RateLimiter({"execute": Rule(3, 60), "create_session": Rule(3, 3600)}, clock)
    rate.hit("198.51.100.1", "execute")  # full again after 20 s
    rate.hit("198.51.100.2", "create_session")  # full again after 1200 s
    assert len(rate) == 2

    clock.now = PRUNE_INTERVAL_SECONDS + 1
    rate.hit("198.51.100.3", "execute")

    assert len(rate) == 2  # .1 is forgotten, .2 is still refilling, .3 is new


# ---------------------------------------------------------------- client IP

PROXY = ip_address("10.0.0.1")
SECOND_PROXY = ip_address("10.0.0.2")


def test_without_trusted_proxies_forwarded_for_is_ignored() -> None:
    """Anyone can send X-Forwarded-For. Believing it would give every request a fresh bucket."""
    assert client_ip("198.51.100.1", "203.0.113.7", frozenset()) == "198.51.100.1"


def test_forwarded_for_from_an_untrusted_peer_is_ignored() -> None:
    assert client_ip("198.51.100.1", "203.0.113.7", frozenset({PROXY})) == "198.51.100.1"


def test_a_trusted_proxy_supplies_the_client_ip() -> None:
    assert client_ip("10.0.0.1", "203.0.113.7", frozenset({PROXY})) == "203.0.113.7"


def test_the_rightmost_untrusted_entry_is_the_client() -> None:
    """The client controls everything to the left of what our proxy appended, so a spoofed
    leftmost entry must not be used."""
    forwarded = "1.2.3.4, 203.0.113.7, 10.0.0.2"

    assert client_ip("10.0.0.1", forwarded, frozenset({PROXY, SECOND_PROXY})) == "203.0.113.7"


@pytest.mark.parametrize(
    "forwarded",
    [
        pytest.param(None, id="missing"),
        pytest.param("", id="empty"),
        pytest.param("unknown", id="not-an-ip"),
        pytest.param("10.0.0.2", id="only-proxies"),
    ],
)
def test_unusable_forwarded_for_falls_back_to_the_peer(forwarded: str | None) -> None:
    assert client_ip("10.0.0.1", forwarded, frozenset({PROXY, SECOND_PROXY})) == "10.0.0.1"


def test_ipv6_spellings_of_one_address_share_a_bucket() -> None:
    assert client_ip("2001:DB8::0001", None, frozenset()) == client_ip(
        "2001:db8::1", None, frozenset()
    )


def test_a_request_without_peer_information_still_gets_a_key() -> None:
    assert client_ip(None, None, frozenset()) == "unknown"
