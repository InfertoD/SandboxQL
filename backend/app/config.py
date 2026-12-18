"""Application settings, read once from environment variables (no extra settings library).

Every field maps to the upper-cased environment variable of the same name, except the
admin credentials, which use the SANDBOX_ prefix shared with the database init script.
"""

import os
from collections.abc import Mapping
from ipaddress import IPv4Network, IPv6Network, ip_network
from typing import Annotated, Any, Self

from psycopg.conninfo import make_conninfo
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

# The worst case JSON-escapes every SQL character as a surrogate pair (\ud83d\ude00: 12 bytes),
# plus the surrounding {"sql": ""}.
JSON_BYTES_PER_SQL_CHAR = 12
JSON_BODY_OVERHEAD_BYTES = 64


def _networks(value: Any) -> Any:
    """TRUSTED_PROXIES: comma-separated addresses or networks. Strict parsing: 10.0.0.1/8 is
    refused rather than guessed at."""
    if isinstance(value, str):
        return frozenset(ip_network(part.strip()) for part in value.split(",") if part.strip())
    return value


ENV_ALIASES = {
    "admin_user": "SANDBOX_ADMIN_USER",
    "admin_password": "SANDBOX_ADMIN_PASSWORD",
}


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Database
    db_host: str
    db_port: int = 5432
    db_name: str = "sandbox"
    admin_user: str = "sandbox_admin"
    admin_password: SecretStr
    server_secret: SecretStr = Field(min_length=32)

    # Sessions (SPEC.md §7)
    session_idle_ttl_seconds: int = Field(default=30 * 60, gt=0)
    session_max_lifetime_seconds: int = Field(default=4 * 60 * 60, gt=0)
    max_active_sessions: int = Field(default=300, ge=0)
    reaper_interval_seconds: float = Field(default=60, gt=0)

    # Per-session role limits
    statement_timeout_ms: int = Field(default=2000, gt=0)
    lock_timeout_ms: int = Field(default=1000, gt=0)
    role_connection_limit: int = Field(default=2, gt=0)
    idle_in_transaction_timeout_ms: int = Field(default=5000, gt=0)

    # Execution limits (SPEC.md §7)
    backstop_timeout_ms: int = Field(default=3000, gt=0)
    max_sql_chars: int = Field(default=20_000, gt=0)
    max_statements_per_run: int = Field(default=50, gt=0)
    max_result_rows: int = Field(default=500, gt=0)
    max_cell_chars: int = Field(default=1000, gt=0)
    schema_quota_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    max_tables: int = Field(default=50, gt=0)
    max_concurrent_runs: int = Field(default=8, gt=0)
    # Schema reads at once; each holds an admin pool connection, for up to 1 s if a table is locked.
    max_concurrent_introspections: int = Field(default=3, gt=0)

    # HTTP edge (SPEC.md §7)
    rate_limit_create_per_hour: int = Field(default=10, gt=0)
    rate_limit_execute_per_minute: int = Field(default=30, gt=0)
    max_body_bytes: int = Field(default=256 * 1024, gt=0)
    # Proxies whose X-Forwarded-For is believed. A single address is a /32 or /128 network.
    trusted_proxies: Annotated[frozenset[IPv4Network | IPv6Network], BeforeValidator(_networks)] = (
        frozenset()
    )

    @field_validator("trusted_proxies")
    @classmethod
    def _no_trust_all(
        cls, value: frozenset[IPv4Network | IPv6Network]
    ) -> frozenset[IPv4Network | IPv6Network]:
        if any(network.prefixlen == 0 for network in value):
            raise ValueError("trusted_proxies must not trust every address")
        return value

    @model_validator(mode="after")
    def _body_fits_the_longest_sql(self) -> Self:
        needed = JSON_BYTES_PER_SQL_CHAR * self.max_sql_chars + JSON_BODY_OVERHEAD_BYTES
        if self.max_body_bytes < needed:
            raise ValueError(
                f"max_body_bytes must be at least {needed} to hold max_sql_chars of SQL"
            )
        return self

    @model_validator(mode="after")
    def _idle_ttl_within_lifetime(self) -> Self:
        if self.session_idle_ttl_seconds > self.session_max_lifetime_seconds:
            raise ValueError(
                "session_idle_ttl_seconds must not exceed session_max_lifetime_seconds"
            )
        return self

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Self:
        """Build settings from `env` (defaults to `os.environ`). Raises ValueError if invalid."""
        env = os.environ if env is None else env
        values = {}
        for field in cls.model_fields:
            value = env.get(ENV_ALIASES.get(field, field.upper()))
            if value is not None:  # unset variables fall back to the field defaults
                values[field] = value
        return cls.model_validate(values)

    def conninfo(self, user: str, password: str) -> str:
        return make_conninfo(
            host=self.db_host,
            port=self.db_port,
            dbname=self.db_name,
            user=user,
            password=password,
            application_name="sandboxql",
        )

    def admin_conninfo(self) -> str:
        return self.conninfo(self.admin_user, self.admin_password.get_secret_value())
