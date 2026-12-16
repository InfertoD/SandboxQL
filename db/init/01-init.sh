#!/bin/bash
# One-time database hardening. Runs as the superuser on the first start of an empty data
# directory (via the postgres image's docker-entrypoint-initdb.d). See SPEC.md §6.1–6.2.
set -euo pipefail

psql -v ON_ERROR_STOP=1 \
    --username "$POSTGRES_USER" \
    --dbname "$POSTGRES_DB" \
    -v db="$POSTGRES_DB" \
    -v admin_password="$SANDBOX_ADMIN_PASSWORD" <<'SQL'

-- Control-plane role: manages sandbox roles and schemas, never runs user SQL.
CREATE ROLE sandbox_admin LOGIN CREATEROLE PASSWORD :'admin_password';
-- PG16: a CREATEROLE role needs SET/INHERIT on the roles it creates to be able to run
-- CREATE SCHEMA ... AUTHORIZATION <role> and drop their objects.
ALTER ROLE sandbox_admin SET createrole_self_grant = 'set, inherit';

-- Group role: its only privilege is CONNECT. Every per-session role joins it.
CREATE ROLE sandbox_users NOLOGIN;
GRANT sandbox_users TO sandbox_admin WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;

-- Nobody gets anything by default (this also removes TEMP from PUBLIC).
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO sandbox_admin, sandbox_users;
GRANT CREATE ON DATABASE :"db" TO sandbox_admin;
REVOKE ALL ON SCHEMA public FROM PUBLIC;

-- Superuser-only settings: sandbox roles cannot override them.
ALTER DATABASE :"db" SET temp_file_limit = '16MB';
ALTER DATABASE :"db" SET idle_in_transaction_session_timeout = '5s';

-- Large objects live outside any schema, so the per-sandbox storage quota cannot see them;
-- advisory locks are shared by the whole database, so one sandbox could block another or
-- the control plane. pg_sleep holds a run slot, and pg_notify reaches every database session.
-- Nobody needs them: revoke every overload from PUBLIC (the app uses none of them either, so
-- nothing is granted back).
DO $$
DECLARE
    fn regprocedure;
BEGIN
    FOR fn IN
        SELECT p.oid::regprocedure FROM pg_proc p
        WHERE p.pronamespace = 'pg_catalog'::regnamespace
          AND p.proname ~ '^(lo_|lo(read|write)$|pg_advisory|pg_try_advisory|pg_sleep|pg_notify$|set_config$)'
    LOOP
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', fn);
    END LOOP;
END
$$;

-- PostgreSQL lets PUBLIC update this view, which acts like SET: a plain UPDATE could switch off
-- the limits. set_config (revoked above) does the same. Reading the view still works.
REVOKE UPDATE ON pg_catalog.pg_settings FROM PUBLIC;

-- Application metadata, owned by the control-plane role.
CREATE SCHEMA app AUTHORIZATION sandbox_admin;
SET ROLE sandbox_admin;
CREATE TABLE app.sandbox_sessions (
    id           uuid        PRIMARY KEY,
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_used_at timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL
);
CREATE INDEX sandbox_sessions_expires_at_idx ON app.sandbox_sessions (expires_at);
RESET ROLE;
SQL
