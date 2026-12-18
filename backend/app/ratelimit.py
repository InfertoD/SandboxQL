"""In-memory rate limiting per client (SPEC.md §7). One process, so a dict is enough.

A request becomes a bucket key in two steps: `client_ip` finds the visitor's address, trusting
X-Forwarded-For only from a trusted proxy, and `rate_key` groups the addresses one visitor
controls (an IPv6 /64). Each (key, bucket) pair has a token bucket that refills continuously.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network

# Buckets that are full again hold no information; they are dropped this often.
PRUNE_INTERVAL_SECONDS = 300.0
# Bounds memory. At the cap new clients are refused: evicting a half-empty bucket instead would
# hand its client fresh tokens (SPEC.md §10). Read at each hit, so tests can lower it.
MAX_BUCKETS = 50_000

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


class RateLimiter:
    def __init__(self, rules: Mapping[str, Rule], clock: Callable[[], float]) -> None:
        self._rules = dict(rules)
        self._clock = clock
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._next_prune = clock() + PRUNE_INTERVAL_SECONDS

    def __len__(self) -> int:
        return len(self._buckets)

    def hit(self, key: str, bucket: str) -> float:
        """Take a token for `key`. Returns 0 if allowed, else the seconds until a token is free.
        A refused hit takes nothing."""
        rule = self._rules[bucket]
        now = self._clock()
        if now >= self._next_prune:
            self._prune(now)

        state = self._buckets.get((key, bucket))
        if state is None:
            if len(self._buckets) >= MAX_BUCKETS:
                self._prune(now)
                if len(self._buckets) >= MAX_BUCKETS:
                    return 1 / rule.tokens_per_second
            state = self._buckets[key, bucket] = _Bucket(tokens=rule.capacity, updated=now)
        else:
            state.tokens = self._tokens(state, rule, now)
            state.updated = now

        if state.tokens >= 1:
            state.tokens -= 1
            return 0.0
        return (1 - state.tokens) / rule.tokens_per_second

    @staticmethod
    def _tokens(state: _Bucket, rule: Rule, now: float) -> float:
        refilled = state.tokens + (now - state.updated) * rule.tokens_per_second
        return min(float(rule.capacity), refilled)

    def _prune(self, now: float) -> None:
        self._next_prune = now + PRUNE_INTERVAL_SECONDS
        full = [
            pair
            for pair, state in self._buckets.items()
            if self._tokens(state, self._rules[pair[1]], now) >= self._rules[pair[1]].capacity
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


def rate_key(ip: str) -> str:
    """The bucket key for an address: IPv4 per address, IPv6 per /64 (one connection usually
    owns a whole /64). Anything that is not an IP is used unchanged."""
    address = _parse_ip(ip)
    if address is None:
        return ip
    if isinstance(address, IPv6Address):
        return str(ip_network((address, 64), strict=False))
    return str(address)
