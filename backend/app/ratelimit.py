"""In-memory rate limiting per client (SPEC.md §7). One process, so a dict is enough.

A request becomes a bucket key in two steps: `client_ip` finds the visitor's address, trusting
X-Forwarded-For only from a trusted proxy, and `rate_key` groups the addresses one visitor
controls (an IPv6 /64). Each (key, bucket) pair has a token bucket that refills continuously.
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network

# Buckets that are full again hold no information; they are dropped this often.
PRUNE_INTERVAL_SECONDS = 300.0
# Bounds memory. At the cap new clients are refused: evicting a half-empty bucket instead would
# hand its client fresh tokens (SPEC.md §10). Read at each hit, so tests can lower it.
MAX_BUCKETS = 50_000
# After a cap prune that frees nothing, the next one waits this long: a pass over every bucket
# for each new key would let a flood of new keys stall the event loop. Meanwhile new keys are
# refused in O(1).
CAP_PRUNE_BACKOFF_SECONDS = 1.0
# An IPv6 /48 (65 536 /64s, free to get) shares one bucket with this many times the capacity of
# a single client, so one person cannot open a fresh /64 bucket per request.
IPV6_48_CAPACITY_FACTOR = 4

IPNetwork = IPv4Network | IPv6Network


@dataclass(frozen=True)
class Rule:
    capacity: int
    period_seconds: float

    @property
    def tokens_per_second(self) -> float:
        return self.capacity / self.period_seconds


@dataclass
class _Bucket:
    tokens: float
    updated: float
    capacity: float
    tokens_per_second: float

    def available(self, now: float) -> float:
        return min(self.capacity, self.tokens + (now - self.updated) * self.tokens_per_second)

    def wait(self, now: float) -> float:
        """0 if a token is free, else the seconds until one is."""
        tokens = self.available(now)
        return 0.0 if tokens >= 1 else (1 - tokens) / self.tokens_per_second


class RateLimiter:
    def __init__(self, rules: Mapping[str, Rule], clock: Callable[[], float]) -> None:
        self._rules = dict(rules)
        self._clock = clock
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._next_prune = clock() + PRUNE_INTERVAL_SECONDS
        self._next_cap_prune = float("-inf")

    def __len__(self) -> int:
        return len(self._buckets)

    def hit(self, key: str, bucket: str, *, aggregate: str | None = None) -> float:
        """Take a token for `key`, and for `aggregate` (an IPv6 /48) if given, which has
        IPV6_48_CAPACITY_FACTOR times the capacity. All or nothing: a refused hit takes no token
        and creates no bucket. Returns 0 if allowed, else the seconds until it would be."""
        rule = self._rules[bucket]
        now = self._clock()
        if now >= self._next_prune:
            self._prune(now)

        capacities = {(key, bucket): rule.capacity}
        if aggregate is not None:
            capacities[aggregate, bucket] = rule.capacity * IPV6_48_CAPACITY_FACTOR
        if not self._has_room(capacities.keys(), now):
            return 1 / rule.tokens_per_second

        states = {
            pair: self._buckets.get(pair)
            or _Bucket(capacity, now, capacity, capacity / rule.period_seconds)
            for pair, capacity in capacities.items()
        }
        wait = max(state.wait(now) for state in states.values())
        if wait > 0:
            return wait
        for pair, state in states.items():
            state.tokens = state.available(now) - 1
            state.updated = now
            self._buckets[pair] = state
        return 0.0

    def _has_room(self, pairs: Collection[tuple[str, str]], now: float) -> bool:
        """Whether the buckets this hit needs fit under MAX_BUCKETS. If not, prune at once,
        unless a cap prune just found nothing to free."""

        def fits() -> bool:
            missing = sum(pair not in self._buckets for pair in pairs)
            return len(self._buckets) + missing <= MAX_BUCKETS

        if fits():
            return True
        if now < self._next_cap_prune:
            return False
        self._prune(now)
        if fits():
            return True
        self._next_cap_prune = now + CAP_PRUNE_BACKOFF_SECONDS
        return False

    def _prune(self, now: float) -> None:
        self._next_prune = now + PRUNE_INTERVAL_SECONDS
        full = [
            pair for pair, state in self._buckets.items() if state.available(now) >= state.capacity
        ]
        for pair in full:
            del self._buckets[pair]


def _parse_ip(text: str) -> IPv4Address | IPv6Address | None:
    """The address in `text`, with IPv4-mapped IPv6 (::ffff:a.b.c.d) turned into IPv4."""
    try:
        address = ip_address(text.strip())
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _is_trusted(address: IPv4Address | IPv6Address, proxies: frozenset[IPNetwork]) -> bool:
    return any(address in network for network in proxies)


def client_ip(
    peer: str | None, forwarded_for: str | None, trusted_proxies: frozenset[IPNetwork]
) -> str:
    """The visitor's address. X-Forwarded-For is used only when the peer is a trusted proxy:
    its rightmost entry that is not a trusted proxy is the client, since everything to the left
    of it came from the client and may be forged."""
    if peer is None:
        return "unknown"
    peer_address = _parse_ip(peer)
    if peer_address is None:
        return peer  # not an IP (e.g. TestClient's "testclient"): still a usable key
    if forwarded_for and _is_trusted(peer_address, trusted_proxies):
        for entry in reversed(forwarded_for.split(",")):
            address = _parse_ip(entry)
            if address is None:
                break  # unreadable: nothing further left can be trusted either
            if not _is_trusted(address, trusted_proxies):
                return str(address)
    return str(peer_address)


def aggregate_key(ip: str) -> str | None:
    """The shared bucket key for an IPv6 client: its /48. None for IPv4 and non-IP keys."""
    address = _parse_ip(ip)
    if isinstance(address, IPv6Address):
        return str(ip_network((address, 48), strict=False))
    return None


def rate_key(ip: str) -> str:
    """The bucket key for an address: IPv4 per address, IPv6 per /64 (one connection usually
    owns a whole /64). Anything that is not an IP is used unchanged."""
    address = _parse_ip(ip)
    if address is None:
        return ip
    if isinstance(address, IPv6Address):
        return str(ip_network((address, 64), strict=False))
    return str(address)
