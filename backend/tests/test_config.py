from ipaddress import ip_network

import pytest

from app.config import Settings

VALID_ENV = {
    "DB_HOST": "db.example",
    "DB_NAME": "sandbox",
    "SANDBOX_ADMIN_PASSWORD": "admin-pw-value",
    "SERVER_SECRET": "x" * 32,
}


def test_reads_required_values_and_defaults() -> None:
    settings = Settings.from_env(VALID_ENV)

    assert settings.db_host == "db.example"
    assert settings.db_port == 5432
    assert settings.db_name == "sandbox"
    assert settings.admin_user == "sandbox_admin"
    assert settings.server_secret.get_secret_value() == "x" * 32


def test_optional_values_are_parsed() -> None:
    settings = Settings.from_env({**VALID_ENV, "DB_PORT": "6543"})

    assert settings.db_port == 6543


@pytest.mark.parametrize("missing", ["DB_HOST", "SANDBOX_ADMIN_PASSWORD", "SERVER_SECRET"])
def test_missing_required_value_fails_fast(missing: str) -> None:
    env = {k: v for k, v in VALID_ENV.items() if k != missing}

    with pytest.raises(ValueError):
        Settings.from_env(env)


def test_short_server_secret_is_rejected() -> None:
    with pytest.raises(ValueError):
        Settings.from_env({**VALID_ENV, "SERVER_SECRET": "too-short"})


def test_settings_are_immutable() -> None:
    settings = Settings.from_env(VALID_ENV)

    with pytest.raises(ValueError):
        settings.db_host = "elsewhere"


def test_secrets_are_not_leaked_in_repr() -> None:
    settings = Settings.from_env(VALID_ENV)

    assert "x" * 32 not in repr(settings)
    assert "admin-pw-value" not in repr(settings)


def test_admin_conninfo_targets_the_admin_role() -> None:
    conninfo = Settings.from_env(VALID_ENV).admin_conninfo()

    assert "user=sandbox_admin" in conninfo
    assert "host=db.example" in conninfo
    assert "dbname=sandbox" in conninfo


def test_session_and_limit_defaults_match_the_spec() -> None:
    settings = Settings.from_env(VALID_ENV)

    assert settings.session_idle_ttl_seconds == 30 * 60
    assert settings.session_max_lifetime_seconds == 4 * 60 * 60
    assert settings.max_active_sessions == 300
    assert settings.reaper_interval_seconds == 60
    assert settings.statement_timeout_ms == 2000
    assert settings.lock_timeout_ms == 1000
    assert settings.role_connection_limit == 2
    assert settings.idle_in_transaction_timeout_ms == 5000


def test_idle_in_transaction_timeout_is_read_from_env() -> None:
    settings = Settings.from_env({**VALID_ENV, "IDLE_IN_TRANSACTION_TIMEOUT_MS": "7000"})

    assert settings.idle_in_transaction_timeout_ms == 7000


def test_session_settings_can_be_overridden_from_env() -> None:
    env = {**VALID_ENV, "SESSION_IDLE_TTL_SECONDS": "60", "MAX_ACTIVE_SESSIONS": "5"}

    settings = Settings.from_env(env)

    assert settings.session_idle_ttl_seconds == 60
    assert settings.max_active_sessions == 5


def test_idle_ttl_cannot_exceed_max_lifetime() -> None:
    env = {**VALID_ENV, "SESSION_IDLE_TTL_SECONDS": "7200", "SESSION_MAX_LIFETIME_SECONDS": "3600"}

    with pytest.raises(ValueError):
        Settings.from_env(env)


def test_execution_limit_defaults_match_the_spec() -> None:
    settings = Settings.from_env(VALID_ENV)

    assert settings.backstop_timeout_ms == 3000
    assert settings.max_sql_chars == 20_000
    assert settings.max_statements_per_run == 50
    assert settings.max_result_rows == 500
    assert settings.max_cell_chars == 1000
    assert settings.schema_quota_bytes == 10 * 1024 * 1024
    assert settings.max_tables == 50
    assert settings.max_concurrent_runs == 8


@pytest.mark.parametrize("name", ["MAX_CONCURRENT_RUNS", "MAX_RESULT_ROWS", "BACKSTOP_TIMEOUT_MS"])
def test_execution_limits_must_be_positive(name: str) -> None:
    with pytest.raises(ValueError):
        Settings.from_env({**VALID_ENV, name: "0"})


def test_max_concurrent_introspections_defaults_to_three_and_is_read_from_env() -> None:
    assert Settings.from_env(VALID_ENV).max_concurrent_introspections == 3
    settings = Settings.from_env({**VALID_ENV, "MAX_CONCURRENT_INTROSPECTIONS": "5"})
    assert settings.max_concurrent_introspections == 5


def test_max_concurrent_introspections_must_be_at_least_one() -> None:
    """With 0, GET /schema could never succeed and every refresh after DDL would hang."""
    with pytest.raises(ValueError):
        Settings.from_env({**VALID_ENV, "MAX_CONCURRENT_INTROSPECTIONS": "0"})


def test_http_edge_limit_defaults_match_the_spec() -> None:
    """SPEC §7: 10 sessions per hour and 30 runs per minute per IP. The body limit must fit the
    longest allowed SQL even when every character is JSON-escaped (test_api_limits.py)."""
    settings = Settings.from_env(VALID_ENV)

    assert settings.rate_limit_create_per_hour == 10
    assert settings.rate_limit_execute_per_minute == 30
    assert settings.max_body_bytes == 256 * 1024
    assert settings.trusted_proxies == frozenset()


def test_trusted_proxies_are_a_comma_separated_list_of_addresses_and_networks() -> None:
    """Docker gives the proxy container an address that can change, so networks are accepted.
    A single address is a network of one (/32 or /128)."""
    settings = Settings.from_env(
        {**VALID_ENV, "TRUSTED_PROXIES": "10.0.0.1, 172.18.0.0/16, fd00::1"}
    )

    assert settings.trusted_proxies == frozenset(
        {ip_network("10.0.0.1/32"), ip_network("172.18.0.0/16"), ip_network("fd00::1/128")}
    )


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("not-an-ip", id="not-an-address"),
        pytest.param("10.0.0.1/8", id="host-bits-set"),
        pytest.param("10.0.0.0/33", id="bad-prefix"),
        pytest.param("0.0.0.0/0", id="trust-every-ipv4"),
        pytest.param("10.0.0.1, ::/0", id="trust-every-ipv6"),
    ],
)
def test_invalid_trusted_proxies_fail_fast(value: str) -> None:
    """A typo here would silently trust nobody, or the wrong hosts, in production. 10.0.0.1/8 is
    ambiguous (one host or a whole /8?), so it is refused rather than guessed. Trusting every
    address would turn X-Forwarded-For spoofing back on."""
    with pytest.raises(ValueError):
        Settings.from_env({**VALID_ENV, "TRUSTED_PROXIES": value})


@pytest.mark.parametrize(
    "name", ["RATE_LIMIT_CREATE_PER_HOUR", "RATE_LIMIT_EXECUTE_PER_MINUTE", "MAX_BODY_BYTES"]
)
def test_http_edge_limits_must_be_positive(name: str) -> None:
    with pytest.raises(ValueError):
        Settings.from_env({**VALID_ENV, name: "0"})


def test_the_body_limit_must_fit_the_longest_allowed_sql() -> None:
    """The body limit must never refuse SQL that the SQL length limit allows. Worst case, JSON
    escapes every character as a surrogate pair (\\ud83d\\ude00: 12 bytes), and the body also
    holds {"sql": ""}, so MAX_BODY_BYTES >= 12 * MAX_SQL_CHARS + 64. A mismatch fails at startup
    instead of as a mysterious 413 in production."""
    assert Settings.from_env(VALID_ENV)  # the defaults fit: 262144 >= 12 * 20000 + 64

    with pytest.raises(ValueError):
        Settings.from_env({**VALID_ENV, "MAX_SQL_CHARS": "30000"})


def test_the_body_and_sql_limit_coupling_is_inclusive() -> None:
    fits = {**VALID_ENV, "MAX_SQL_CHARS": "1000", "MAX_BODY_BYTES": str(12 * 1000 + 64)}
    assert Settings.from_env(fits).max_body_bytes == 12_064

    with pytest.raises(ValueError):
        Settings.from_env({**fits, "MAX_BODY_BYTES": str(12 * 1000 + 63)})
