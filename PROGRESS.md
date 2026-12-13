# SandboxQL — Progress

_Last updated: 2026-12-13_

## 1. Project Overview

SandboxQL is a browser-based PostgreSQL playground for a software-engineering portfolio. Users write SQL (DDL and DML) in a web editor and run it against a real PostgreSQL 16 database. Each user gets an isolated sandbox: one schema plus one dedicated role per session. Users can inspect the live schema, and when a constraint (`CHECK`, `UNIQUE`, `FOREIGN KEY`, `NOT NULL`) fails they get visual diagnostics: the failing statement is highlighted in the editor and the broken rule in the schema sidebar. A public demo is planned.

**Stack:**
- Backend: Python 3.12+, FastAPI, psycopg 3 (async), Pydantic v2, pglast, Pytest
- Database: PostgreSQL 16
- Frontend: React, TypeScript, Vite, Tailwind CSS, CodeMirror 6, React Flow
- Infrastructure: Docker Compose

**Key documents:**
- `SPEC.md`: requirements, API contract, security model, limits, approved dependencies
- `PLAN.md`: phases P0–P9, each with tasks and a definition of done
- `CLAUDE.md`: mandatory agent and Git workflow rules

## 2. Completed Features

No application code exists yet. Completed so far:

- **Project specification** (`SPEC.md`) and **implementation plan** (`PLAN.md`).
- **Agent workflow rules** (`CLAUDE.md`) and this progress document.

## 3. Current Development Status

- **State:** planning complete; development not started.
- **Branch:** `docs/project-planning`, to be merged into `main`.
- **Last completed task:** writing the project specification and plan.
- **Stability:** stable (documentation only).

## 4. Current Task

**Adding the project documentation and workflow rules.**

- Done: `SPEC.md` and `PLAN.md` committed; `CLAUDE.md` and `PROGRESS.md` created.
- Remaining: merge `docs/project-planning` into `main` with `--no-ff`, then update this section.

## 5. Known Issues & Limitations

- **Waiting on user approval (blocks Phase 0):** three dependencies are needed by the stack but were not yet approved (`SPEC.md` §9):
  - `uvicorn`: ASGI server to run FastAPI;
  - `psycopg-pool`: connection pool for the admin connections;
  - `httpx`: needed by FastAPI's `TestClient`.
- Not in Git and left untouched on purpose: `.idea/` and `.mcp.json`, which are the user's local files. A `.gitignore` is planned for Phase 0.
- Design limitations to be documented in the README are listed in `SPEC.md` §10. Briefly: catalog names are visible across sessions, there is no native disk quota, and rate limiting is in memory.

## 6. Next Steps

1. Get the user's approval for `uvicorn`, `psycopg-pool` and `httpx`.
2. **Phase 0:** scaffolding and infrastructure (`PLAN.md`), on branch `feature/project-scaffolding`. It covers:
   - `.gitignore` and `.env.example`;
   - `db/init/01-roles.sql`;
   - `uv` backend with `/api/health`;
   - Vite + Tailwind frontend;
   - `docker-compose.yml` and a `Makefile`.
3. Then Phases 1 → 5 (backend), followed by Phases 6 → 9 (frontend, CI, deployment).

## 7. Important Technical Decisions

- **Session model:** each visitor gets a persistent sandbox with a sliding idle timeout (30 min) and a 4 h maximum lifetime. A "Reset sandbox" button empties it.
- **Isolation:** one schema `sandbox_<hex>` plus one LOGIN role `sb_<hex>` per session. User SQL runs while logged in as that role, never through `SET ROLE`. The role password is `HMAC-SHA256(SERVER_SECRET, session_id)`, so it is never stored.
- **Admin role** `sandbox_admin` is not a superuser. PG16 requires `createrole_self_grant = 'set, inherit'` on it.
- **Run semantics:** all statements in one run share one transaction, so a run is all-or-nothing. The SQL is split and validated with `pglast` (statement allowlist plus function denylist) before execution.
- **Defense in depth:**
  - role-level `statement_timeout`, plus an `asyncio` backstop that calls `pg_cancel_backend`;
  - a storage and table-count quota checked before `COMMIT`;
  - runner connections are short-lived and never pooled.
- **Introspection** reads `pg_catalog` directly, not `information_schema`.
- **Type safety:** TypeScript types are generated from FastAPI's OpenAPI schema with `openapi-typescript` and never written by hand.
- **Public demo:** runs as a single uvicorn worker with in-memory rate limiting. Client IPs are never stored or logged.
- **Dependencies:** only those listed in `SPEC.md` §9. Anything new needs explicit approval.
- **Git:** follow `CLAUDE.md`. Use feature branches, `type(scope): description` commit messages, and `--no-ff` merges into local `main`. **Never push without explicit permission.**
