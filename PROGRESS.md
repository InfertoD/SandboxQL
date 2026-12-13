# SandboxQL — Progress

_Last updated: 2026-12-14_

## 1. Project Overview

SandboxQL is a browser-based PostgreSQL playground for a software-engineering portfolio. Users write SQL (DDL and DML) in a web editor and run it against a real PostgreSQL 16 database. Each user gets an isolated sandbox: one schema plus one dedicated role per session. Users can inspect the live schema, and when a constraint (`CHECK`, `UNIQUE`, `FOREIGN KEY`, `NOT NULL`) fails they get visual diagnostics: the failing statement is highlighted in the editor and the broken rule in the schema sidebar. A public demo is planned.

**Stack:**
- Backend: Python 3.12, FastAPI, psycopg 3 (async) with psycopg-pool, Pydantic v2, pglast 6, uvicorn, Pytest
- Database: PostgreSQL 16
- Frontend: React 19, TypeScript 7, Vite 8, Tailwind CSS 4. CodeMirror 6 and React Flow come in later phases.
- Infrastructure: Docker Compose; `uv` for Python dependencies

**Key documents:**
- `SPEC.md`: requirements, API contract, security model, limits, approved dependencies
- `PLAN.md`: phases P0–P9, each with tasks and a definition of done
- `CLAUDE.md`: mandatory agent and Git workflow rules

## 2. Completed Features

- **Planning docs:** `SPEC.md`, `PLAN.md`, `CLAUDE.md`, and this file.
- **Phase 0: scaffolding and infrastructure** (`PLAN.md` P0)
  - `db/init/01-init.sh`: one-time hardening, run as superuser:
    - roles `sandbox_admin` (`CREATEROLE`, not superuser, `createrole_self_grant='set, inherit'`) and `sandbox_users` (`NOLOGIN`, only `CONNECT`);
    - `PUBLIC` loses all database privileges and access to the `public` schema;
    - database-level `temp_file_limit=16MB` and `idle_in_transaction_session_timeout=5s`;
    - the `app.sandbox_sessions` table.
  - `backend/app/`:
    - `config.py`: `Settings`, a frozen Pydantic model built from environment variables, with `SecretStr` for secrets;
    - `db.py`: the admin `AsyncConnectionPool` in autocommit mode;
    - `models.py`: `ApiError` and `HealthResponse`;
    - `api.py`: `GET /api/health`, which pings the DB;
    - `main.py`: the `create_app()` factory and the lifespan that opens and closes the pool.
  - `frontend/`: hand-written Vite + React + TypeScript (strict) + Tailwind scaffold, with a dev proxy from `/api` to `backend:8000`. The page is a placeholder.
  - `docker-compose.yml` with services `db`, `backend` (reload) and `frontend` (Vite), plus a `test` profile with `db-test` (tmpfs, throwaway) and `backend-test`.
  - `Makefile` with targets `up`, `down`, `test`, `lint`, `front-check`, `check` and `test-down`.
  - Tests: 20 backend tests, all passing. They cover config parsing and validation, the DB hardening (checked against the real database), and the health and OpenAPI endpoints.
- **Phase 1: session lifecycle** (`PLAN.md` P1)
  - `backend/app/sessions.py`:
    - `create_session`, in one transaction: an advisory lock, the active-session cap check, `CREATE ROLE sb_<hex> LOGIN … CONNECTION LIMIT 2 IN ROLE sandbox_users`, `ALTER ROLE` settings (`search_path`, `statement_timeout`, `lock_timeout`), `CREATE SCHEMA … AUTHORIZATION` and the session row;
    - `get_session` (active only), `touch_session` (sliding TTL with `LEAST(now() + idle, created_at + max)`) and `reset_session` (drop and recreate the schema);
    - `drop_session`: `ALTER ROLE … NOLOGIN`, then `pg_terminate_backend(pid, 2000)`, then drop the schema, `DROP OWNED`, `DROP ROLE` and the row;
    - `reap_once`: drops expired sessions plus orphans (a `sandbox_<hex>` schema or `sb_<hex>` role without a session row);
    - `run_reaper`: a background loop, started and cancelled in the lifespan.
  - `db.role_password()`: `HMAC-SHA256(SERVER_SECRET, session_id.bytes)`.
  - `config.py`: session and limit settings with the SPEC §7 defaults. Every field maps to its upper-cased environment variable.
  - API:
    - `POST /api/sessions` returns 201, or 503 `capacity_reached`;
    - `GET` and `DELETE /api/sessions/{id}` (204), and `POST /api/sessions/{id}/reset`, which returns an empty `SchemaTree`;
    - unknown or expired sessions return 404 `session_not_found`; a malformed ID returns 422.
  - `models.py` has the full `SchemaTree` family from SPEC §5.2 (`TableInfo`, `ColumnInfo`, `ConstraintInfo`, `IndexInfo`), ready for Phase 4.
  - Tests: 60 in total, all passing, and stable over repeated runs. They cover:
    - provisioning (role attributes, membership, schema owner, settings seen from the session role);
    - login with the derived password, and rejection of a wrong one;
    - **cross-session isolation**: no reading or writing of another schema, no access to `app`, no `CREATE` in `public` or `TEMP`;
    - the cap, expiry, sliding TTL and its cap, reset, drop (including killing live connections), the reaper, the orphan sweep, the background reaper wiring, and the HTTP contract.
- **Review fixes for Phases 0–1** (branch `fix/review-findings`, merged into `main`)
  - All HTTP-layer errors use `ApiError {code, message}`: 422 `invalid_request` (raw input is not echoed), 404 `not_found`, 405 `method_not_allowed` (keeps the `Allow` header), any other `HTTPException` keeps its status, and unhandled exceptions return 500 `internal_error` (logged with `logger.exception`, no details leaked). OpenAPI documents 422 as `ApiError` on every route.
  - `db.connect_runner(settings, session_id)`: the runner connection factory for Phase 2. It logs in as `sb_<hex>`, `autocommit=False`, with startup options `statement_timeout`, `lock_timeout`, `idle_in_transaction_session_timeout` (new setting `idle_in_transaction_timeout_ms`, env `IDLE_IN_TRANSACTION_TIMEOUT_MS`, default 5000) and `search_path`. `role_name`/`schema_name` now live in `db.py`.
  - `reset_session` also runs `ALTER ROLE … RESET ALL` and `ALTER ROLE … IN DATABASE … RESET ALL`, then re-applies the role defaults (`_apply_role_settings`, shared with `create_session`).
  - Session creation is serialized with `LOCK TABLE app.sandbox_sessions IN SHARE ROW EXCLUSIVE MODE` instead of an advisory lock. Admin pool connections get `lock_timeout=5000` and `statement_timeout=30000`.
  - The init script revokes `EXECUTE` from `PUBLIC` on every overload of `lo_*`, `loread`, `lowrite`, `pg_advisory*` and `pg_try_advisory*`.
  - Tests: 80 in total, all passing.

## 3. Current Development Status

- **State:** under development. Phases 0 and 1 and the review fixes are complete and verified; Phase 2 is next.
- **Branch:** `main`. `fix/review-findings` was merged with `--no-ff` and re-verified on `main`. Nothing pushed to `origin` yet.
- **Last completed task:** fixes for the Phase 0–1 code review.
- **Stability:** stable. Verification results:
  - `pytest`: 80 passed (consecutive runs), with no leftover roles, schemas or rows;
  - `ruff check`, `ruff format --check` and `mypy --strict`: clean;
  - `tsc --noEmit` and `vite build`: pass;
  - `docker compose up`: `/api/health` returns 200, both directly and through the Vite proxy;
  - a manual `curl` run of create, get, reset, delete, get (404) and a bad ID (422) on the dev stack behaves as specified.

## 4. Current Task

No active task. **Waiting for the next task:** Phase 2, the validation and execution engine (see §6).

## 5. Known Issues & Limitations

- **There is no host toolchain on the development machine.** The host has no `uv`, Node or `make`, and its Python is 3.15, which is too new for the pinned dependencies. Everything runs in Docker. If `make` is missing, use the equivalent commands:
  - tests: `docker compose --profile test run --rm --build backend-test pytest`
  - lint: `docker compose --profile test run --rm backend-test sh -c "ruff check . && ruff format --check . && mypy"`
  - frontend: `docker compose run --rm --no-deps --build frontend sh -c "npm run typecheck && npm run build"`
  - lockfiles: generate them with the containers too. `uv lock` runs in `ghcr.io/astral-sh/uv:python3.12-bookworm-slim`, and npm in `node:24-alpine`. Pass `-u $(id -u):$(id -g)` so the files are owned by the user.
- **Starlette deprecation warning.** Starlette warns that `httpx` with `TestClient` is deprecated in favour of `httpx2`. That package is not approved (`SPEC.md` §9), so we keep `httpx`. Ask the user before switching.
- **`db-test` keeps running after `docker compose run`.** Stop it with `make test-down` or `docker compose --profile test down`. Its data is in tmpfs, so a restart gives a fresh database.
- **Init script runs only on an empty data directory.** If `db/init/01-init.sh` changes, reset the dev database with `docker compose down -v`, which deletes the dev data.
- **The dev database still has the old init.** The 2026-12-14 init change (revoking the large-object and advisory-lock functions) has not been applied to the existing dev volume. The user needs to run `docker compose down -v` (deletes dev data) to pick it up. `db-test` is on tmpfs, so `docker compose --profile test down` is enough there.
- **A session role can still change its own password** (`ALTER ROLE CURRENT_USER PASSWORD 'x'`), which would lock that session out of its own role. PostgreSQL gives a non-superuser setup no way to forbid it. The Phase 2 validator covers it: `AlterRoleStmt` is not on the allowlist. Other self-set role settings (e.g. `work_mem`) also persist until the next reset; runner startup options pin only the four limits.
- **Concurrent drops of the same sandbox can race.** This happens if the reaper and `DELETE /api/sessions/{id}` hit the same sandbox at the same moment. The loser can fail on `DROP OWNED BY` for a role that no longer exists: the reaper logs it, while the API would return a 500. It's rare and nothing leaks, since the next reaper tick cleans up. Fix it in Phase 5 hardening, for example by locking the session row (`SELECT … FOR UPDATE`) in `_drop_sandbox`. Not with an advisory lock: the advisory lock functions are revoked from `PUBLIC`, including `sandbox_admin`.
- **The API does not touch sessions yet.** `GET /api/sessions/{id}` deliberately does not extend the TTL; `/execute` will touch the session in Phase 2.
- `.mcp.json` is the user's local file. It is untracked and untouched; the user has not said whether to ignore it.
- Design limitations to be documented in the README are listed in `SPEC.md` §10.

## 6. Next Steps

1. **Phase 2: validation and execution engine** (`PLAN.md` P2), on branch `feature/execution-engine`:
   - `offsets.py`: UTF-8 byte offsets ↔ UTF-16 offsets;
   - `validation.py`: `pglast` split, statement allowlist and function denylist;
   - `executor.py`: open the runner with `db.connect_runner` (never the admin pool); one transaction per run, row cap, cell serialization, backstop timeout with `pg_cancel_backend`, and the quota check before `COMMIT`;
   - `POST /api/sessions/{id}/execute`, which touches the session.
   Write the tests first: multi-statement runs, rollback on failure, the row cap, `%` in literals, `;` inside strings and `$$`, and unicode ranges.
2. Phases 3 → 5 (diagnostics, introspection, hardening), then 6 → 9 (frontend, CI, deployment).

## 7. Important Technical Decisions

- **Session model:** each visitor gets a persistent sandbox with a sliding idle timeout (30 min) and a 4 h maximum lifetime. A "Reset sandbox" button empties it.
- **Isolation:** one schema `sandbox_<hex>` plus one LOGIN role `sb_<hex>` per session, where `hex = uuid4().hex`. User SQL runs while logged in as that role, never through `SET ROLE`. The role password is `HMAC-SHA256(SERVER_SECRET, session_id)`, so it is never stored.
- **Admin role:** `sandbox_admin` is not a superuser.
  - PG16 requires `createrole_self_grant = 'set, inherit'` so that it can run `CREATE SCHEMA … AUTHORIZATION sb_x`.
  - It holds `ADMIN` on `sandbox_users` so that it can add new roles to that group.
- **Run semantics:** all statements in one run share one transaction, so a run is all-or-nothing. The SQL is split and validated with `pglast` (statement allowlist plus function denylist) before execution.
- **Defense in depth:**
  - role-level `statement_timeout`, plus an `asyncio` backstop that calls `pg_cancel_backend`;
  - a storage and table-count quota checked before `COMMIT`;
  - runner connections are short-lived and never pooled.
- **HTTP errors:** every HTTP-layer error, including FastAPI validation errors, routing errors and unhandled exceptions, returns `ApiError {code, message}`; OpenAPI documents 422 as `ApiError`. SQL errors are not HTTP errors (SPEC §5.1).
- **Runner connections pin their limits through startup options** (`db.connect_runner`). Startup options override `ALTER ROLE … SET` defaults, so a sandbox that changes its own role settings cannot loosen later runs. The role-level settings remain as defaults for direct logins, and reset restores them.
- **Large objects and advisory locks are revoked from `PUBLIC`** in the init script (every `pg_catalog` overload, found through `pg_proc`). Large objects would bypass the schema storage quota, and advisory locks are shared across sandboxes. Nothing is granted back, since the app doesn't use them.
- **Introspection** reads `pg_catalog` directly, not `information_schema`.
- **Type safety:** TypeScript types are generated from FastAPI's OpenAPI schema with `openapi-typescript` and never written by hand.
- **Sessions in code:**
  - the `Session` dataclass is loaded with psycopg's `class_row`;
  - all identifiers are built with `psycopg.sql.Identifier`, and utility statements (`CREATE ROLE`, `ALTER ROLE`) take values through `sql.Literal`, since they can't use bind parameters;
  - creation is serialized with `LOCK TABLE app.sandbox_sessions IN SHARE ROW EXCLUSIVE MODE` so the cap can't be raced. Not an advisory lock: those are database-wide, so a sandbox could hold the key and stall creation; sandbox roles cannot lock the table;
  - admin pool connections run with `lock_timeout=5s` and `statement_timeout=30s` (startup options in `create_admin_pool`), so the control plane never waits forever;
  - `_drop_sandbox` works on partial leftovers and checks the hex ID against `[0-9a-f]{32}`.
- **Test fixtures** (`tests/conftest.py`):
  - `clean_sandboxes` drops every sandbox before and after each test, using its own SQL rather than app code;
  - `connect_as_session` logs in exactly as user SQL will;
  - `make_client(**overrides)` builds an app with modified settings. Overrides go through `model_copy`, which skips validation, so pass a `SecretStr` for secrets.
- **Testing:** tests run against a real PostgreSQL 16 in a separate `db-test` container on tmpfs, never against the dev database. The test DB uses the same init script as dev. Tests write the test first, then the code.
- **Config:** a frozen Pydantic `Settings.from_env()`; `pydantic-settings` is not used. The admin pool runs in autocommit mode; multi-step operations use `conn.transaction()`.
- **Python environment:** the venv lives in `/opt/venv` inside the image, so bind-mounting `./backend` does not hide it.
- **Frontend:** hand-scaffolded, without the Vite template, which would bring in ESLint. Quality checks are `tsc --noEmit` in strict mode and `vite build`.
- **Public demo:** runs as a single uvicorn worker with in-memory rate limiting. Client IPs are never stored or logged.
- **Dependencies:** only those listed in `SPEC.md` §9. Anything new needs explicit approval.
- **Git:** follow `CLAUDE.md`. Use feature branches, `type(scope): description` commit messages, and `--no-ff` merges into local `main`. **Never push without explicit permission.**
