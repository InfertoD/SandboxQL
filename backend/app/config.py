"""Application settings, read once from environment variables (no extra settings library)."""

import os
from collections.abc import Mapping
from typing import Self

from psycopg.conninfo import make_conninfo
from pydantic import BaseModel, ConfigDict, Field, SecretStr


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    db_host: str
    db_port: int = 5432
    db_name: str = "sandbox"
    admin_user: str = "sandbox_admin"
    admin_password: SecretStr
    server_secret: SecretStr = Field(min_length=32)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Self:
        """Build settings from `env` (defaults to `os.environ`). Raises ValueError if invalid."""
        env = os.environ if env is None else env
        fields = {
            "db_host": env.get("DB_HOST"),
            "db_port": env.get("DB_PORT"),
            "db_name": env.get("DB_NAME"),
            "admin_user": env.get("SANDBOX_ADMIN_USER"),
            "admin_password": env.get("SANDBOX_ADMIN_PASSWORD"),
            "server_secret": env.get("SERVER_SECRET"),
        }
        # Unset optional variables fall back to the field defaults.
        return cls.model_validate({k: v for k, v in fields.items() if v is not None})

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
