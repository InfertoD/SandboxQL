"""Verifies the one-time hardening done by db/init/01-init.sh (SPEC.md §6.1-6.2)."""

import psycopg


def scalar(conn: psycopg.Connection, query: str) -> object:
    row = conn.execute(query).fetchone()
    assert row is not None
    return row[0]


def test_admin_role_is_not_superuser_but_can_create_roles(admin_conn: psycopg.Connection) -> None:
    row = admin_conn.execute(
        "SELECT rolsuper, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = current_user"
    ).fetchone()

    assert row == (False, True, False)


def test_admin_self_grant_setting_is_active(admin_conn: psycopg.Connection) -> None:
    assert scalar(admin_conn, "SHOW createrole_self_grant") == "set, inherit"


def test_sandbox_users_group_cannot_log_in(admin_conn: psycopg.Connection) -> None:
    assert (
        scalar(admin_conn, "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'sandbox_users'")
        is False
    )


def test_public_has_no_database_privileges(admin_conn: psycopg.Connection) -> None:
    # An ACL entry for PUBLIC is written with an empty grantee: "=Tc/postgres".
    acl = scalar(
        admin_conn,
        "SELECT datacl::text[] FROM pg_database WHERE datname = current_database()",
    )

    assert isinstance(acl, list)
    assert not [entry for entry in acl if entry.startswith("=")]


def test_only_expected_roles_can_connect(admin_conn: psycopg.Connection) -> None:
    acl = scalar(
        admin_conn,
        "SELECT datacl::text[] FROM pg_database WHERE datname = current_database()",
    )

    assert isinstance(acl, list)
    grantees = {entry.split("=")[0] for entry in acl}
    assert grantees == {"postgres", "sandbox_admin", "sandbox_users"}


def test_public_schema_is_closed(admin_conn: psycopg.Connection) -> None:
    assert scalar(admin_conn, "SELECT has_schema_privilege('public', 'CREATE')") is False
    assert scalar(admin_conn, "SELECT has_schema_privilege('public', 'USAGE')") is False


def test_superuser_only_limits_are_set_on_the_database(admin_conn: psycopg.Connection) -> None:
    assert scalar(admin_conn, "SHOW temp_file_limit") == "16MB"
    assert scalar(admin_conn, "SHOW idle_in_transaction_session_timeout") == "5s"


def test_sessions_table_is_owned_by_admin(admin_conn: psycopg.Connection) -> None:
    owner = scalar(
        admin_conn,
        "SELECT tableowner FROM pg_tables "
        "WHERE schemaname = 'app' AND tablename = 'sandbox_sessions'",
    )

    assert owner == "sandbox_admin"


def test_sandbox_users_have_no_access_to_app_schema(admin_conn: psycopg.Connection) -> None:
    assert (
        scalar(admin_conn, "SELECT has_schema_privilege('sandbox_users', 'app', 'USAGE')") is False
    )


def test_public_cannot_execute_large_object_or_advisory_lock_functions(
    admin_conn: psycopg.Connection,
) -> None:
    executable = admin_conn.execute(
        """
        SELECT p.oid::regprocedure::text FROM pg_proc p
        WHERE p.pronamespace = 'pg_catalog'::regnamespace
          AND p.proname ~ '^(lo_|lo(read|write)$|pg_advisory|pg_try_advisory)'
          AND has_function_privilege('sandbox_users', p.oid, 'EXECUTE')
        """
    ).fetchall()

    assert executable == []
