"""Application settings, read once from environment variables (no extra settings library).

Every field maps to the upper-cased environment variable of the same name, except the
admin credentials, which use the SANDBOX_ prefix shared with the database init script.
"""

import os
from collections.abc import Mapping
from typing import Self

from psycopg.conninfo import make_conninfo
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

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
