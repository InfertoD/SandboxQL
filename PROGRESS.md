# SandboxQL — Progress

_Last updated: 2026-12-13_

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

## 3. Current Development Status

- **State:** under development. Phase 0 is complete and verified; Phase 1 is next.
- **Branch:** `main`. `feature/project-scaffolding` was merged with `--no-ff` and re-verified on `main`. Nothing pushed to `origin` yet.
- **Last completed task:** Phase 0.
- **Stability:** stable. Verification results:
  - `pytest`: 20 passed;
  - `ruff check`, `ruff format --check` and `mypy --strict`: clean;
  - `tsc --noEmit` and `vite build`: pass;
  - `docker compose up`: `/api/health` returns 200, both directly and through the Vite proxy.

## 4. Current Task

No active task. **Waiting for the next task:** Phase 1, session lifecycle (see §6).

## 5. Known Issues & Limitations

- **There is no host toolchain on the development machine.** The host has no `uv`, Node or `make`, and its Python is 3.15, which is too new for the pinned dependencies. Everything runs in Docker. If `make` is missing, use the equivalent commands:
  - tests: `docker compose --profile test run --rm --build backend-test pytest`
  - lint: `docker compose --profile test run --rm backend-test sh -c "ruff check . && ruff format --check . && mypy"`
  - frontend: `docker compose run --rm --no-deps --build frontend sh -c "npm run typecheck && npm run build"`
  - lockfiles: generate them with the containers too. `uv lock` runs in `ghcr.io/astral-sh/uv:python3.12-bookworm-slim`, and npm in `node:24-alpine`. Pass `-u $(id -u):$(id -g)` so the files are owned by the user.
- **Starlette deprecation warning.** Starlette warns that `httpx` with `TestClient` is deprecated in favour of `httpx2`. That package is not approved (`SPEC.md` §9), so we keep `httpx`. Ask the user before switching.
- **`db-test` keeps running after `docker compose run`.** Stop it with `make test-down` or `docker compose --profile test down`. Its data is in tmpfs, so a restart gives a fresh database.
- **Init script runs only on an empty data directory.** If `db/init/01-init.sh` changes, reset the dev database with `docker compose down -v`, which deletes the dev data.
- `.mcp.json` is the user's local file. It is untracked and untouched; the user has not said whether to ignore it.
- Design limitations to be documented in the README are listed in `SPEC.md` §10.

## 6. Next Steps

1. **Phase 1: session lifecycle** (`PLAN.md` P1), on branch `feature/session-lifecycle`:
   - `sessions.py` with create, get, touch, reset and drop;
   - the reaper and orphan sweep, run from the lifespan;
   - the routes `POST/GET/DELETE /api/sessions` and `POST /api/sessions/{id}/reset`;
   - `ApiError` handlers for 404 and 503.
2. Phases 2 → 5 (execution, diagnostics, introspection, hardening), then 6 → 9 (frontend, CI, deployment).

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
- **Introspection** reads `pg_catalog` directly, not `information_schema`.
- **Type safety:** TypeScript types are generated from FastAPI's OpenAPI schema with `openapi-typescript` and never written by hand.
- **Testing:** tests run against a real PostgreSQL 16 in a separate `db-test` container on tmpfs, never against the dev database. The test DB uses the same init script as dev. Tests write the test first, then the code.
- **Config:** a frozen Pydantic `Settings.from_env()`; `pydantic-settings` is not used. The admin pool runs in autocommit mode; multi-step operations use `conn.transaction()`.
- **Python environment:** the venv lives in `/opt/venv` inside the image, so bind-mounting `./backend` does not hide it.
- **Frontend:** hand-scaffolded, without the Vite template, which would bring in ESLint. Quality checks are `tsc --noEmit` in strict mode and `vite build`.
- **Public demo:** runs as a single uvicorn worker with in-memory rate limiting. Client IPs are never stored or logged.
- **Dependencies:** only those listed in `SPEC.md` §9. Anything new needs explicit approval.
- **Git:** follow `CLAUDE.md`. Use feature branches, `type(scope): description` commit messages, and `--no-ff` merges into local `main`. **Never push without explicit permission.**
