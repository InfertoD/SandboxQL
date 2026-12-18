"""The in-memory rate limiter and client IP resolution (SPEC.md §7, PLAN.md P5 step 1).

Pure logic, no database. Time is a plain controllable clock, so refills can be tested without
waiting: the limiter takes the clock as an argument (time.monotonic in the app).

Two steps turn a request into a bucket key: `client_ip` finds the visitor's address (trusting
X-Forwarded-For only from a trusted proxy), and `rate_key` groups addresses one visitor
controls, so an IPv6 /64 counts as a single client.
"""

from ipaddress import ip_network

import pytest

from app import ratelimit
from app.ratelimit import (
    CAP_PRUNE_BACKOFF_SECONDS,
    IPV6_48_CAPACITY_FACTOR,
    PRUNE_INTERVAL_SECONDS,
    RateLimiter,
    Rule,
    aggregate_key,
    client_ip,
    rate_key,
)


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


# ---------------------------------------------------------------- bucket cap


@pytest.fixture
def three_buckets_max(monkeypatch: pytest.MonkeyPatch) -> None:
    """MAX_BUCKETS is read at each hit, so a test can lower it."""
    monkeypatch.setattr(ratelimit, "MAX_BUCKETS", 3)


@pytest.mark.usefixtures("three_buckets_max")
def test_when_the_bucket_cap_is_reached_new_clients_are_refused(clock: Clock) -> None:
    """Refusing the newcomer is the only safe choice: evicting another client's half-empty bucket
    would hand that client fresh tokens, which is exactly what an attacker with many addresses
    wants. Clients that already have a bucket are not affected."""
    rate = limiter(clock)
    for n in range(3):
        rate.hit(f"198.51.100.{n}", "execute")

    assert rate.hit("198.51.100.99", "execute") > 0
    assert len(rate) == 3
    assert rate.hit("198.51.100.0", "execute") == 0  # an existing client still has tokens


@pytest.mark.usefixtures("three_buckets_max")
def test_a_full_cap_prunes_at_once_instead_of_waiting_for_the_interval(clock: Clock) -> None:
    """Buckets that are full again hold no information; at the cap they are dropped right away,
    even though the regular prune is not due yet."""
    rate = limiter(clock)
    for n in range(3):
        rate.hit(f"198.51.100.{n}", "execute")

    clock.now = 20  # one token refilled: every bucket is full again
    assert clock.now < PRUNE_INTERVAL_SECONDS
    assert rate.hit("198.51.100.99", "execute") == 0
    assert len(rate) == 1


@pytest.mark.usefixtures("three_buckets_max")
def test_many_new_addresses_never_grow_the_limiter_past_the_cap(clock: Clock) -> None:
    rate = limiter(clock)

    for n in range(200):
        clock.now = n * 0.1
        rate.hit(f"client-{n}", "execute")  # a new key every time
        assert len(rate) <= 3


@pytest.mark.usefixtures("three_buckets_max")
def test_a_full_limiter_scans_its_buckets_at_most_once_per_backoff(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cap prune is a pass over every bucket (50 000 in production). Repeating it for every
    new key while nothing can be freed would let a flood of new keys stall the event loop."""
    rate = limiter(clock)
    for n in range(3):
        rate.hit(f"198.51.100.{n}", "execute")
    prunes = 0
    real_prune = RateLimiter._prune

    def counting_prune(self: RateLimiter, now: float) -> None:
        nonlocal prunes
        prunes += 1
        real_prune(self, now)

    monkeypatch.setattr(RateLimiter, "_prune", counting_prune)

    assert all(rate.hit(f"203.0.113.{n}", "execute") > 0 for n in range(100))
    assert prunes <= 1


@pytest.mark.usefixtures("three_buckets_max")
def test_after_the_backoff_a_full_limiter_prunes_again(clock: Clock) -> None:
    """3 tokens per second: a used bucket is full again after a third of a second, but within
    the backoff the limiter does not look; after it, the space is freed."""
    assert CAP_PRUNE_BACKOFF_SECONDS == 1.0
    rate = limiter(clock, capacity=3, period_seconds=1)
    for n in range(3):
        rate.hit(f"198.51.100.{n}", "execute")
    assert rate.hit("203.0.113.1", "execute") > 0  # cap prune: nothing to free yet

    clock.now = 0.5  # every bucket is full again, but the backoff is still running
    assert rate.hit("203.0.113.2", "execute") > 0

    clock.now = CAP_PRUNE_BACKOFF_SECONDS
    assert rate.hit("203.0.113.3", "execute") == 0
    assert len(rate) == 1


def test_the_bucket_cap_is_a_module_constant() -> None:
    """Not an environment setting: it only bounds memory, it is not a product limit."""
    assert isinstance(ratelimit.MAX_BUCKETS, int)
    assert ratelimit.MAX_BUCKETS >= 10_000


# ---------------------------------------------------------------- IPv6 /48 aggregate
# A /48 holds 65 536 /64s and is easy to get for free, so per-/64 limits alone let one person
# create buckets until the cap is full. Each IPv6 hit therefore also takes a token from its /48,
# which has IPV6_48_CAPACITY_FACTOR times the capacity over the same period.

SAME_48 = "2001:db8:abcd"


def hit_ipv6(rate: RateLimiter, ip: str) -> float:
    return rate.hit(rate_key(ip), "execute", aggregate=aggregate_key(ip))


def test_a_48_shares_a_limit_of_factor_times_the_capacity(clock: Clock) -> None:
    assert IPV6_48_CAPACITY_FACTOR == 4
    rate = limiter(clock)  # 3 per minute: the /48 gets 12

    waits = [hit_ipv6(rate, f"{SAME_48}:{n:x}::1") for n in range(100)]

    assert waits[:12] == [0] * 12
    assert all(wait > 0 for wait in waits[12:])
    assert len(rate) <= 13  # 12 /64 buckets and the /48: refused /64s get no bucket


def test_a_full_48_does_not_affect_another_48(clock: Clock) -> None:
    rate = limiter(clock)
    for n in range(20):
        hit_ipv6(rate, f"{SAME_48}:{n:x}::1")

    assert hit_ipv6(rate, "2001:db8:beef::1") == 0


def test_a_hit_refused_by_the_48_takes_nothing_from_the_64(clock: Clock) -> None:
    rate = limiter(clock)
    assert hit_ipv6(rate, f"{SAME_48}:1::1") == 0  # its /64 has 2 tokens left, the /48 11
    for n in range(2, 13):
        hit_ipv6(rate, f"{SAME_48}:{n:x}::1")  # the /48 is empty
    assert hit_ipv6(rate, f"{SAME_48}:1::1") > 0

    # 10 s later the /48 has 2 tokens and the /64 2.5. Had the refused hit taken a /64 token,
    # only one of these would pass.
    clock.now = 10
    assert [hit_ipv6(rate, f"{SAME_48}:1::1") for _ in range(2)] == [0, 0]


def test_a_hit_refused_by_the_64_takes_nothing_from_the_48(clock: Clock) -> None:
    rate = limiter(clock)
    for _ in range(3):
        hit_ipv6(rate, f"{SAME_48}:1::1")  # the /64 is empty, the /48 has 9 left
    assert hit_ipv6(rate, f"{SAME_48}:1::1") > 0

    waits = [hit_ipv6(rate, f"{SAME_48}:{n:x}::1") for n in range(2, 12)]

    assert waits[:9] == [0] * 9  # all 9 /48 tokens were still there
    assert waits[9] > 0


def test_the_wait_is_the_longer_of_the_two(clock: Clock) -> None:
    """The /64 refills one token per 20 s, the /48 one per 5 s. When both refuse, the /64 waits
    longer; when only the /48 refuses, its wait is the answer, not the /64's zero."""
    rate = limiter(clock)
    for _ in range(3):
        hit_ipv6(rate, f"{SAME_48}:1::1")
    for n in range(2, 11):
        hit_ipv6(rate, f"{SAME_48}:{n:x}::1")  # both are empty now
    assert hit_ipv6(rate, f"{SAME_48}:1::1") == pytest.approx(20)  # the /64's wait

    clock.now = 20  # the /64 has 1 token again, the /48 has 4
    for n in range(20, 24):
        hit_ipv6(rate, f"{SAME_48}:{n:x}::1")  # the /48 is empty again
    assert hit_ipv6(rate, f"{SAME_48}:1::1") == pytest.approx(5)  # only the /48 refuses


def test_aggregate_keys() -> None:
    """IPv4 and non-IP keys have no aggregate: they keep exactly one bucket each."""
    assert aggregate_key("2001:db8:abcd:12::1") == "2001:db8:abcd::/48"
    assert aggregate_key("2001:DB8:ABCD:FFFF::1") == "2001:db8:abcd::/48"
    assert aggregate_key("198.51.100.1") is None
    assert aggregate_key("::ffff:198.51.100.1") is None
    assert aggregate_key("testclient") is None


def test_ipv4_clients_still_use_one_bucket_each(clock: Clock) -> None:
    rate = limiter(clock)

    for n in range(100):
        ip = f"198.51.{n}.1"
        assert rate.hit(rate_key(ip), "execute", aggregate=aggregate_key(ip)) == 0

    assert len(rate) == 100


# ---------------------------------------------------------------- client IP

PROXY = ip_network("10.0.0.1")
SECOND_PROXY = ip_network("10.0.0.2")
PROXY_NETWORK = ip_network("172.18.0.0/16")


def test_without_trusted_proxies_forwarded_for_is_ignored() -> None:
    """Anyone can send X-Forwarded-For. Believing it would give every request a fresh bucket."""
    assert client_ip("198.51.100.1", "203.0.113.7", frozenset()) == "198.51.100.1"


def test_forwarded_for_from_an_untrusted_peer_is_ignored() -> None:
    assert client_ip("198.51.100.1", "203.0.113.7", frozenset({PROXY})) == "198.51.100.1"


def test_a_trusted_proxy_supplies_the_client_ip() -> None:
    assert client_ip("10.0.0.1", "203.0.113.7", frozenset({PROXY})) == "203.0.113.7"


def test_a_proxy_inside_a_trusted_network_is_trusted() -> None:
    """Docker gives the proxy container an address that can change, so a network is configured;
    proxies inside it are skipped in X-Forwarded-For too."""
    forwarded = "203.0.113.7, 172.18.0.9"

    assert client_ip("172.18.0.5", forwarded, frozenset({PROXY_NETWORK})) == "203.0.113.7"
    assert client_ip("172.19.0.5", forwarded, frozenset({PROXY_NETWORK})) == "172.19.0.5"


def test_an_ipv4_mapped_proxy_address_is_still_the_trusted_proxy() -> None:
    """If uvicorn listens on "::", an IPv4 proxy connects as ::ffff:10.0.0.1, which Python does
    not consider part of 10.0.0.1/32. Treating it as untrusted would put every visitor in the
    proxy's one bucket: 10 sessions per hour for the whole site."""
    assert client_ip("::ffff:10.0.0.1", "203.0.113.7", frozenset({PROXY})) == "203.0.113.7"


def test_ipv4_mapped_proxies_in_forwarded_for_are_skipped() -> None:
    forwarded = "203.0.113.7, ::ffff:10.0.0.2"

    assert client_ip("10.0.0.1", forwarded, frozenset({PROXY, SECOND_PROXY})) == "203.0.113.7"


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


def test_a_request_without_peer_information_still_gets_a_key() -> None:
    assert rate_key(client_ip(None, None, frozenset())) == "unknown"


def test_a_peer_that_is_not_an_ip_is_used_as_is() -> None:
    """TestClient's default peer is "testclient"; such a peer must not crash the request."""
    assert rate_key(client_ip("testclient", None, frozenset({PROXY_NETWORK}))) == "testclient"


# ---------------------------------------------------------------- bucket keys


def test_ipv4_clients_are_limited_per_address() -> None:
    assert rate_key("198.51.100.1") == "198.51.100.1"
    assert rate_key("198.51.100.2") != rate_key("198.51.100.1")


def test_ipv6_clients_are_limited_per_64_prefix() -> None:
    """A home or VPS IPv6 connection usually owns a whole /64 (2^64 addresses). One bucket per
    address would give a visitor a fresh limit, and a new bucket, with every request."""
    assert rate_key("2001:db8::1") == "2001:db8::/64"
    assert rate_key("2001:db8::ffff:1") == rate_key("2001:db8::1")
    assert rate_key("2001:db8:0:1::1") == "2001:db8:0:1::/64"


def test_ipv6_spellings_of_one_address_share_a_bucket() -> None:
    assert rate_key("2001:DB8::0001") == rate_key("2001:db8::1")


def test_an_ipv4_mapped_address_counts_as_the_ipv4_address() -> None:
    """A dual-stack socket reports IPv4 clients as ::ffff:a.b.c.d; it is still one IPv4 client."""
    assert rate_key("::ffff:198.51.100.1") == "198.51.100.1"


def test_an_ipv6_client_behind_the_proxy_is_also_grouped_by_64() -> None:
    first = client_ip("10.0.0.1", "2001:db8:abcd:12::1", frozenset({PROXY}))
    second = client_ip("10.0.0.1", "2001:db8:abcd:12:ffff::2", frozenset({PROXY}))

    assert rate_key(first) == rate_key(second) == "2001:db8:abcd:12::/64"
