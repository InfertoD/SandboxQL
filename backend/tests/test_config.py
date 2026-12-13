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
