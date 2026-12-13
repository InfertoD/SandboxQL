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
