# SandboxQL — Progress

_Last updated: 2026-12-18_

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
  - Tests cover config, the DB hardening (against the real database) and the health/OpenAPI endpoints.
- **Phase 1: session lifecycle** (`PLAN.md` P1)
  - `backend/app/sessions.py`:
    - `create_session`, in one transaction: `LOCK TABLE` (see review fixes), the active-session cap check, `CREATE ROLE sb_<key> LOGIN … CONNECTION LIMIT 2 IN ROLE sandbox_users`, `ALTER ROLE` settings (`search_path`, `statement_timeout`, `lock_timeout`), `CREATE SCHEMA … AUTHORIZATION` and the session row;
    - `get_session` (active only), `touch_session` (sliding TTL with `LEAST(now() + idle, created_at + max)`) and `reset_session` (drop and recreate the schema);
    - `drop_session`: `ALTER ROLE … NOLOGIN`, then `pg_terminate_backend(pid, 2000)`, then drop the schema, `DROP OWNED`, `DROP ROLE` and the row;
    - `reap_once`: drops expired sessions plus orphans (a `sandbox_<key>` schema or `sb_<key>` role without a session row; `<key>` is `db.sandbox_key()`, see review fixes for Phase 2);
    - `run_reaper`: a background loop, started and cancelled in the lifespan.
  - `db.role_password()`: `HMAC-SHA256(SERVER_SECRET, session_id.bytes)`.
  - `config.py`: session and limit settings with the SPEC §7 defaults. Every field maps to its upper-cased environment variable.
  - API:
    - `POST /api/sessions` returns 201, or 503 `capacity_reached`;
    - `GET` and `DELETE /api/sessions/{id}` (204), and `POST /api/sessions/{id}/reset`, which returns an empty `SchemaTree`;
    - unknown or expired sessions return 404 `session_not_found`; a malformed ID returns 422.
  - `models.py` has the full `SchemaTree` family from SPEC §5.2 (`TableInfo`, `ColumnInfo`, `ConstraintInfo`, `IndexInfo`), ready for Phase 4.
  - Tests cover provisioning, login with the derived password, **cross-session isolation** (no access to another schema, to `app`, or `CREATE` in `public`/`TEMP`), the cap, expiry and sliding TTL, reset, drop (killing live connections), the reaper and orphan sweep, and the HTTP contract.
- **Review fixes for Phases 0–1** (branch `fix/review-findings`, merged into `main`)
  - All HTTP-layer errors use `ApiError {code, message}`: 422 `invalid_request` (raw input is not echoed), 404 `not_found`, 405 `method_not_allowed` (keeps the `Allow` header), any other `HTTPException` keeps its status, and unhandled exceptions return 500 `internal_error` (logged with `logger.exception`, no details leaked). OpenAPI documents 422 as `ApiError` on every route.
  - `db.connect_runner(settings, session_id)`: the runner connection factory for Phase 2. It logs in as `sb_<key>`, `autocommit=False`, with startup options `statement_timeout`, `lock_timeout`, `idle_in_transaction_session_timeout` (new setting `idle_in_transaction_timeout_ms`, env `IDLE_IN_TRANSACTION_TIMEOUT_MS`, default 5000) and `search_path`. `role_name`/`schema_name` now live in `db.py`.
  - `reset_session` also runs `ALTER ROLE … RESET ALL` and `ALTER ROLE … IN DATABASE … RESET ALL`, then re-applies the role defaults (`_apply_role_settings`, shared with `create_session`).
  - Session creation is serialized with `LOCK TABLE app.sandbox_sessions IN SHARE ROW EXCLUSIVE MODE` instead of an advisory lock. Admin pool connections get `lock_timeout=5000` and `statement_timeout=30000`.
  - The init script revokes `EXECUTE` from `PUBLIC` on every overload of `lo_*`, `loread`, `lowrite`, `pg_advisory*` and `pg_try_advisory*`. Later fixes added more revokes (see Phase 2 review fixes: `set_config`, `pg_sleep*`, `pg_notify`, `UPDATE` on `pg_settings`).
- **Phase 2: validation and execution engine** (`PLAN.md` P2)
  - `offsets.py`: `utf16_offset(text, index)`, converts a code-point index to a UTF-16 offset for the frontend.
  - `validation.py`: `prepare(sql, settings)` splits with `pglast`, applies the statement allowlist and function denylist, and enforces the statement cap. It returns `Statement`s or raises `SqlRejected` carrying a `SqlError` (`syntax`, `limit` or `forbidden`).
  - `executor.py`: `run_sql` opens the runner via `db.connect_runner` and runs everything in one transaction. It applies the row cap and cell truncation, runs a backstop timeout with `pg_cancel_backend`, and checks the storage quota after every statement and the table limit before `COMMIT`. `RunLimiter` caps concurrent runs globally, runs each sandbox's submissions one at a time and lets resets go first (see §7).
  - `config.py` new settings (SPEC §7 defaults): `backstop_timeout_ms` 3000, `max_sql_chars` 20000, `max_statements_per_run` 50, `max_result_rows` 500, `max_cell_chars` 1000, `schema_quota_bytes` 10 MiB, `max_tables` 50, `max_concurrent_runs` 8.
  - `models.py`: `ExecuteRequest`, `ExecuteResponse`, `StatementResult`, `ResultColumn`, `TextRange`, `SqlError`.
  - `POST /api/sessions/{id}/execute`: 413 if SQL exceeds `max_sql_chars`, 404 for an unknown session, touches the session (sliding TTL). SQL errors return 200 with `error` set and `committed: false` (SPEC §5.1).
  - `db.py`: `RESULT_ADAPTERS`, used by the runner connection.
  - Tests: 302 in total as of this phase, all passing; run-to-run stable with no leftover roles, schemas or session rows.
- **Phase 2 review fixes** (branch `fix/phase-2-review`, merged into `main`)
  - **Session takeover:** role and schema names no longer contain the session ID. `db.sandbox_key()` is the first 32 hex chars of `HMAC-SHA256(SERVER_SECRET, b"sandbox-name:" + id bytes)`. `reap_once` reads sandbox names from the catalog first, then the session rows, and compares keys in Python. Unhandled-error logs and reaper logs no longer contain the ID.
  - **Limits bypass:** the init script revokes `UPDATE` on `pg_settings` and `EXECUTE` on `set_config` from `PUBLIC`. `_usage`, `_columns` and the cleanup query qualify every catalog name with `pg_catalog.`.
  - **Reset during a run:** `executor.reset_sandbox` stops the active run (`pg_terminate_backend`), waits for it, then resets. The interrupted run returns 200 with `error` and `committed: false`; queued runs wait and continue in the empty sandbox.
  - **Storage quota** is checked after every statement (`_check_storage`); a breach stops the run and is blamed on that statement (`statement_index`). The table limit is still checked only at commit; the final check stays.
  - **Denylist:** `ColumnRef` names after the first field are checked (`x.pg_sleep`), and `pg_notify` is denied. `pg_sleep*` and `pg_notify` are revoked from `PUBLIC`.
  - Tests: 335 in total, all passing.
- **Phase 3: constraint diagnostics** (`PLAN.md` P3, branch `feature/constraint-diagnostics`, merged into `main`)
  - `diagnostics.py`: `from_psycopg(exc, statement)` turns a psycopg error into a `SqlError`. Lookup tables `CONSTRAINT_TYPES` and `CATEGORIES` (exact SQLSTATE), then `CLASS_CATEGORIES` (class 22 -> data, 53/54 -> limit), otherwise `other`. Fills `table`, `column` and `constraint` names. `schema_name` is deliberately not exposed.
  - `_position` converts PostgreSQL's 1-based character index within one statement to a UTF-16 offset in the whole text.
  - Replaced `_database_error` in `executor.py`; `executor._run` still attaches `statement_index`/range for every kind of error.
  - `forbidden` and `limit` errors raised by our own code stay in `validation.py`/`executor.py` (see §7).
  - Tests: 381 in total, all passing (`tests/test_diagnostics.py`: 45 cases, plus 1 in `test_api_execute.py`). `ruff check`, `ruff format --check` and `mypy --strict` clean.
- **Phase 3 review fixes** (branch `fix/phase-3-review`, merged into `main`; commits `993b9a4`, `a77a564`, `1e5af4b`, `3ac2b6f` tests, `b3b2ff8` fix, `9eb1bc0` refactor)
  - **Response size limit:** in `diagnostics.py`, `message` (including the `str(exc)` fallback), `detail` and `hint` are each cut to `MAX_ERROR_TEXT_CHARS = 1000` characters. `table_name`, `column_name` and `constraint_name` are never cut, since the UI matches them with the catalog. Before: `SELECT repeat('x', 5000000)::int` returned a 5 MB response (measured).
  - **Shared types:** `Category` and `ConstraintType` are defined once in `models.py`, used by `SqlError` and imported by `diagnostics.py`. The OpenAPI schema is unchanged.
  - **New tests:** class fallback cases (`2201B`, `54000`); a session dropped mid-run is `other`/`57P01`, never a timeout; a reset during a run always gives an error and leaves no table (the old assertion could never fail). These checks were proven by temporarily breaking a copy of the code. Both timing-dependent tests passed 30 of 30 runs.
  - Tests: 390 in total, all passing; `ruff check`, `ruff format --check` and `mypy --strict` clean.
- **Phase 4: schema introspection** (`PLAN.md` P4, branch `feature/schema-introspection`, **merged into `main`** with `d18e84c` (`--no-ff`) after code review; 480 tests pass on `main`; commits `d468af1`, `3e248c7` tests, `b56a7ae` test, `a4e6333`, `16a2f01` implementation)
  - `introspection.py`: `load_schema(pool, settings, session_id, permits, *, wait) -> SchemaTree` and `SchemaBusy`. Admin pool, read-only transaction, catalog queries only (four flat queries: relations, columns, constraints, indexes; assembled in Python by OID). Tables/constraints/indexes sorted by name in code-point order, columns by `attnum` (gaps kept). `relkind` r/p -> table, v -> view; materialized views, sequences and types are not listed. `SET LOCAL lock_timeout = '1s'`; `LockNotAvailable` -> `SchemaBusy`; XX000 "cache lookup failed" retried once; missing schema -> `SessionNotFound`.
  - `GET /api/sessions/{id}/schema`: `get_session` first (404 `session_not_found`, no TTL touch); 503 `schema_busy` with `Retry-After: 1`. `/reset` returns the loaded tree (empty tree if the read is busy).
  - `validation.py`: public `ALLOWED_STATEMENT_TYPES` (checked first in `_allowed_label`), `DATA_ONLY_STATEMENTS`, `Statement.changes_schema` computed from the AST.
  - `executor.run_sql`: after a committed run with a schema-changing statement it loads the tree; failure -> `schema=None`, `schema_stale=True`, still committed. `reset_sandbox` returns the tree.
  - `models.py`: `TableKind`, `ConstraintKind` (plain Literal aliases, OpenAPI unchanged); `ExecuteResponse.schema_stale: bool = False`.
  - SPEC §5.1/§5.2 (`schema_busy`, `schema_stale`) and §7 (`MAX_CONCURRENT_INTROSPECTIONS`) are synced (user-approved), committed together with this PROGRESS update.
  - **Review fixes** (commits `d7211f5` tests, `c24b83a` refactor, `7b5c31a` fix, `0c8bcba` fix):
    - Concurrency limit on schema reads (security): setting `max_concurrent_introspections` (default 3, >= 1), see §7. Each read holds an admin pool connection (max 10) for up to 1 s on a locked sandbox, so parallel `GET /schema` could stall everyone's `/execute`, `/reset` and session creation.
    - Test for the partitioned-FK filter (`NOT EXISTS ... conparentid` in `CONSTRAINTS`): hidden copies like `c_pid_fkey1` are not listed, a partition's own copy of a parent FK (`q_k_fkey` on `q1`) is. Mutation-checked.
    - `/reset` no longer fails after the reset happened (empty-tree fallback, see §7); the route no longer documents 503 in OpenAPI.
    - Cleanups: `load_schema` retry restructured (`_read_with_retry`, no `AssertionError`); comment on why `bool(...)` in `validation._changes_schema` is needed (mypy no-any-return).
  - Tests: 480 in total, all passing with a plain `pytest` (`test_introspection.py` 30 items, `test_api_schema.py` 58 items, 2 new in `test_config.py`). `ruff check`, `ruff format --check`, `mypy --strict` clean. The 28 lock/reset/semaphore tests passed 20 of 20 consecutive runs.
- **Phase 5 part 1: HTTP hardening** (`PLAN.md` P5 steps 1, 2, 5; **merged into `main` with `5d5bcba`**; 550 tests pass; tests `42801e7` and earlier, then `82e9b94`, `6ec9ceb`, `7deb7f8`, `8b56f7f`, `0fdbad7`; review fixes `21cb95c`, `8651afe` tests, `145fb41`, `8df3bfe`, `ca08450`)
  - `ratelimit.py` (`82e9b94`): `RateLimiter`/`Rule` token bucket per (rate key, bucket); `client_ip`, `rate_key`; `MAX_BUCKETS`, `PRUNE_INTERVAL_SECONDS`.
  - Review fixes: per-/48 aggregate for IPv6 (`145fb41`, tests `21cb95c`/`8651afe`), cap-prune backoff (`8df3bfe`), `@rate_limited` marker on endpoints (`ca08450`, OpenAPI byte-identical).
  - `config.py` (`6ec9ceb`): `RATE_LIMIT_CREATE_PER_HOUR` 10, `RATE_LIMIT_EXECUTE_PER_MINUTE` 30, `MAX_BODY_BYTES` 256 KiB (validator `>= 12 * max_sql_chars + 64`), `TRUSTED_PROXIES` (CIDR networks or addresses, default none, `0.0.0.0/0` and `::/0` refused).
  - `bodylimit.py` (`7deb7f8`): `BodyLimit` ASGI middleware, 413 `payload_too_large` before parsing.
  - `api.py` (`8b56f7f`): `RateLimitedRoute` on the create and execute routes (marked with `@rate_limited`); 429 `rate_limited` with `Retry-After`, documented in OpenAPI.
  - `executor.py`, `main.py` (`0fdbad7`): run log line and `configure_logging()`.
  - SPEC §5.1/§7/§10 and PLAN P5 step 5 synced (user-approved for this task).

## 3. Current Development Status

- **State:** `main` is stable with Phases 0-4 and Phase 5 part 1 (HTTP hardening), merged with `5d5bcba`. Phase 5 parts 2 and 3 are not started.
- **Branch:** `main`. `feature/http-hardening` was deleted locally after the merge.
- **Last completed task:** merged Phase 5 part 1 into `main`.
- **Stability:** on `main` a plain `pytest` gives 550 passed; `ruff check`, `ruff format --check` and `mypy --strict` clean (31 source files).

## 4. Current Task

No active task. The project is waiting for the next one: Phase 5 part 2 (database hardening, see §6).

## 5. Known Issues & Limitations

- **There is no host toolchain on the development machine.** The host has no `uv`, Node or `make`, and its Python is 3.15, which is too new for the pinned dependencies. Everything runs in Docker. If `make` is missing, use the equivalent commands:
  - tests: `docker compose --profile test run --rm --build backend-test pytest`
  - lint: `docker compose --profile test run --rm backend-test sh -c "ruff check . && ruff format --check . && mypy"`
  - frontend: `docker compose run --rm --no-deps --build frontend sh -c "npm run typecheck && npm run build"`
  - lockfiles: generate them with the containers too. `uv lock` runs in `ghcr.io/astral-sh/uv:python3.12-bookworm-slim`, and npm in `node:24-alpine`. Pass `-u $(id -u):$(id -g)` so the files are owned by the user.
- **Rate limiting is per process** (single uvicorn worker, as decided) and in memory: lost on restart.
- **Rate-limit bucket cap (`MAX_BUCKETS` = 50 000, SPEC §10):** the per-/48 aggregate stops one IPv6 /48 from filling it; filling it now needs a botnet of more than 50 000 IPv4 addresses or /48s. New keys are then refused (never evict) and cap pruning backs off 1 s. Measured before the fix: one /48 filled the cap in 0.05 s CPU and an honest visitor was refused 360 s; at the cap every new key scanned all buckets (17.7 ms, ~56 req/s saturated the loop). After, default settings: 60 000 /64s from one /48 gave 40 allowed, `len(rate)` 41, a fresh IPv4 visitor still allowed; with 50 000 IPv4 keys filling the cap, the first new key 11.7 ms (the one cap prune), the other 199 new keys 0.007 ms each on average (0.065 ms mean over all 200).
- **Phase 5 part 1 review nits (not fixed yet):**
  1. One case of the "longer wait" rule is untested: both buckets refuse and the /48 waits longer. A "first non-zero wait" implementation would still pass. Reachable: the /64 empties at t=0 (the /48 keeps 9), at t=18 the /48 is capped at 12 and other /64s drain it, so the /64 has 0.9 tokens (2 s wait) and the /48 0 (5 s wait). Add one assertion to `test_the_wait_is_the_longer_of_the_two`. Commit `8651afe`'s message claims the /64 always waits longer when both refuse; that holds only for the test's earlier history, not in general.
  2. `_Bucket(capacity, now, capacity, capacity / rule.period_seconds)` in `ratelimit.py` uses positional arguments; keywords (`tokens=`, `updated=`, ...) would read better.
  3. A typo in `@rate_limited("...")` makes that route return 500 on every request (no rule with that name). Tests cover the two current routes; a startup check that every marked bucket has a rule would cover future ones.
  4. More than 4 active users behind one IPv6 /48 (an office, some ISPs) share the /48's tokens. A line in SPEC §10 next to the bucket cap would document it; that SPEC edit needs the user's approval.
- **Starlette deprecation warning.** Starlette warns that `httpx` with `TestClient` is deprecated in favour of `httpx2`. That package is not approved (`SPEC.md` §9), so we keep `httpx`. Ask the user before switching.
- **`db-test` keeps running after `docker compose run`.** Stop it with `make test-down` or `docker compose --profile test down`. Its data is in tmpfs, so a restart gives a fresh database.
- **Init script runs only on an empty data directory.** If `db/init/01-init.sh` changes, reset the dev database with `docker compose down -v`, which deletes the dev data.
- **The dev database lacks ALL init changes since 2026-12-14**, including the large-object and advisory-lock revokes and the new revokes. Until the user runs `docker compose down -v` (deletes dev data), a sandbox there can still loosen its limits with `UPDATE pg_settings`. `db-test` is on tmpfs, so `docker compose --profile test down` is enough there.
- **Sessions created in a dev database under the old naming** (`hex` names): the first reaper tick after the backend starts treats their role and schema as orphans and drops them, so their data is lost. Their rows remain until they expire (at most 4 h after creation); until then `execute` and `reset` return 500 for them, while `DELETE` works. `down -v` avoids this. Changing `SERVER_SECRET` has the same effect on all sessions.
- **Disk used by tables dropped within the same run is invisible to the quota until the run ends:** repeated CREATE/INSERT/DROP TABLE in one run can use more disk for a moment than the quota allows (measured: three 8 MB rounds took the database from 7 to 34 MB). A single statement can also write for up to its 2 s timeout. Phase 5.
- **A session role can still change its own password** (`ALTER ROLE CURRENT_USER PASSWORD 'x'`), which would lock that session out of its own role. PostgreSQL gives a non-superuser setup no way to forbid it. The Phase 2 validator covers it: `AlterRoleStmt` is not on the allowlist. Other self-set role settings (e.g. `work_mem`) also persist until the next reset; runner startup options pin only the four limits.
- **Concurrent drops of the same sandbox can race.** This happens if the reaper and `DELETE /api/sessions/{id}` hit the same sandbox at the same moment. The loser can fail on `DROP OWNED BY` for a role that no longer exists: the reaper logs it, while the API would return a 500. It's rare and nothing leaks, since the next reaper tick cleans up. Fix it in Phase 5 hardening, for example by locking the session row (`SELECT … FOR UPDATE`) in `_drop_sandbox`. Not with an advisory lock: the advisory lock functions are revoked from `PUBLIC`, including `sandbox_admin`.
- **Prefix stripping is a plain text replace of `sandbox_<key>.`** in deparsed definitions, so a user literal containing that exact text is shortened too. Harmless: names are public.
- **Memory and response size.** A single huge cell (e.g. `repeat('x', 500000000)`) is loaded into backend memory before being cut to 1000 characters, and there is no cap on total response size (wide rows x 500 rows x 50 statements). Database error text is now cut in the response (1000 characters per field, measured and fixed), but the full text is still received into backend memory before the cut. Validator messages (`validation.py`: pglast syntax errors, and the `forbidden` message, which quotes words or a function name) are not cut to 1000; they are bounded only by the 20,000-character SQL limit. Phase 5.
- **PostgreSQL log growth (MUST be solved before the public demo).** PostgreSQL writes full error messages to its own log (about 6 MB of log for 6 MB of error text, measured in the review), so repeated requests can fill the disk. Phase 5.
- **No whole-run time limit**, only per statement: 50 statements can hold one of the 8 run slots for about 100 s. Phase 5.
- **Refused types:** `ALTER TYPE ... ADD VALUE` (`AlterEnumStmt`) and composite types (`CompositeTypeStmt`) are rejected because SPEC §6.3 does not list them.
- `GET /api/sessions/{id}` deliberately does not extend the TTL; only `/execute` does.
- `.mcp.json` is the user's local file. It is untracked and untouched; the user has not said whether to ignore it.
- Design limitations to be documented in the README are listed in `SPEC.md` §10.
- **Phase 4 review notes (fix in Phase 5):**
  - `test_schema_answers_busy_at_once_when_every_permit_is_taken` would hang instead of failing if the "don't wait" check in `GET /schema` regressed: the sync `client.get` waits for the held permit. The unit test `test_without_waiting_a_read_gives_up_at_once_when_no_permit_is_free` still catches it. Fix: send the request through a thread and use `result(timeout=2)`.
  - `MAX_CONCURRENT_INTROSPECTIONS` has no upper bound relative to the admin pool size (10): a value of 10 or more silently removes the protection. Fix: a validator, or a note in SPEC §7 (SPEC changes need the user's approval).
  - The `/reset` fallback catches only `SchemaBusy`: any other read error after a successful reset still returns 500. Fix: catch `Exception`, as `executor._load_schema` does.
  - The `Sandbox` test fixture (`tests/conftest.py`) uses `asyncio.Semaphore(3)` instead of `settings.max_concurrent_introspections`.

## 6. Next Steps

1. **Phase 5: hardening, limits and the escape suite** (`PLAN.md` P5), split into three independent branches, each from the latest local `main`:
   1. `feature/http-hardening` (**done, merged with `5d5bcba`**): rate limiting (P5 step 1), body size limit before parsing (step 2), log hygiene (step 5).
   2. Database hardening (later branch):
      - limiting PostgreSQL log growth from large error messages (see §5): **this blocks the public demo**;
      - PostgreSQL's own log also holds SQL text: the default `log_min_error_statement = error` writes each failing statement. Turn it off (or raise it) for the sandbox database, together with the log-growth fix;
      - quota during drop/recreate in one run, concurrent drop race, whole-run time limit, memory and response size (all in §5).
   3. Acceptance suites (later branch):
      - `test_security.py`: every SPEC §6.5 scenario, some bypassing the validator;
      - `test_limits.py`: one test per SPEC §7 row;
      - the Phase 4 review notes in §5 (non-hanging busy test, upper bound for `MAX_CONCURRENT_INTROSPECTIONS`, broader `/reset` fallback, fixture semaphore from settings).
2. Then Phases 6 -> 9 (frontend, CI, deployment).

## 7. Important Technical Decisions

- **Session model:** each visitor gets a persistent sandbox with a sliding idle timeout (30 min) and a 4 h maximum lifetime. A "Reset sandbox" button empties it.
- **Isolation:** one schema `sandbox_<key>` plus one LOGIN role `sb_<key>` per session, where `<key>` is `db.sandbox_key(settings, session_id)` (not the session ID). User SQL runs while logged in as that role, never through `SET ROLE`. The role password is `HMAC-SHA256(SERVER_SECRET, session_id)`, so it is never stored.
- **Admin role:** `sandbox_admin` is not a superuser.
  - PG16 requires `createrole_self_grant = 'set, inherit'` so that it can run `CREATE SCHEMA … AUTHORIZATION sb_x`.
  - It holds `ADMIN` on `sandbox_users` so that it can add new roles to that group.
- **Run semantics:** all statements in one run share one transaction, so a run is all-or-nothing. The SQL is split and validated with `pglast` (statement allowlist plus function denylist) before execution.
- **Defense in depth:**
  - role-level `statement_timeout`, plus an `asyncio` backstop that calls `pg_cancel_backend`;
  - a storage quota checked after every statement, and a table-count limit checked before `COMMIT`;
  - runner connections are short-lived and never pooled.
- **HTTP errors:** every HTTP-layer error, including FastAPI validation errors, routing errors and unhandled exceptions, returns `ApiError {code, message}`; OpenAPI documents 422 as `ApiError`. SQL errors are not HTTP errors (SPEC §5.1).
- **Runner connections pin their limits through startup options** (`db.connect_runner`). Startup options override `ALTER ROLE … SET` defaults, so a sandbox that changes its own role settings cannot loosen later runs. The role-level settings remain as defaults for direct logins, and reset restores them.
- **Revoked from `PUBLIC`** in the init script (every `pg_catalog` overload, found through `pg_proc`): large-object functions (`lo_*`, `loread`, `lowrite`; they would bypass the storage quota), advisory locks (shared across sandboxes), `set_config`, `pg_sleep*` and `pg_notify`, plus `UPDATE` on `pg_settings`. Nothing is granted back, since the app doesn't use them.
- **Names are public; the session ID is a secret credential.** Never put the ID in anything stored in PostgreSQL (names, settings) or in logs. Sandbox names derive from `db.sandbox_key()`.
- **Qualify names with `pg_catalog.`** in anything the app runs on the runner connection, since the sandbox controls its own `search_path` and schema.
- **Reaper order matters:** `reap_once` reads sandbox names from the catalog first, then the session rows. Reversed, a session created in between would look like an orphan.
- **Reset/run coordination (`RunLimiter`, with one `SandboxRuns` per sandbox: `queue`, `in_use`, `resets`/`no_resets`):** a run takes `queue`, then a global slot, then `in_use`. A reset takes only `in_use`, so it never waits for a slot and holds no admin pool connection while waiting. `sessions.reset_session` alone does not stop runs; call `executor.reset_sandbox`.
- **Offsets:** pglast AST and `scan` offsets are code points, not bytes. `ParseError` positions are wrong after non-ASCII text, so `_syntax_error` re-parses an ASCII copy.
- **NUL** is rejected before parsing: the C parser stops at it and would leave the rest unchecked.
- **Function denylist is stricter than SPEC §6.3:** it also refuses attribute notation such as `(1::float8).pg_sleep`, and functions that run SQL from a string (`query_to_xml*`, `cursor_to_xml*`, `ts_stat`, `ts_rewrite`).
- **Results are streamed in chunks**, not with `fetchmany`, which would load the whole result into memory. Consequences: the command tag is rebuilt (`_command_tag`) and `_describe` supplies columns for empty results.
- **Result values are PostgreSQL text** (`RESULT_ADAPTERS` in `db.py`) except bool/int/float. Integers beyond 2^53-1 and non-finite floats are sent as text, since JSON/JavaScript cannot hold them.
- **Runs in one sandbox are serialized** (role connection limit is 2). A queued run holds no global `RunLimiter` slot.
- **Quota recovery:** after a failed run over the quota, `VACUUM (FULL)` runs on the runner connection, because ROLLBACK does not shrink files and the sandbox would stay over quota. Plain `VACUUM` does not shrink indexes.
- **Diagnostics (`diagnostics.py`):** `forbidden` and `limit` errors raised by our own code are still built in `validation.py` and `executor.py`, not in `diagnostics.py`: they already worked, and `validation.py` importing `diagnostics.py` would be an import cycle (user approved). A storage-check failure right after a statement is blamed on that statement, since `current` is still set.
- **Error text limit:** `message`, `detail` and `hint` in a `SqlError` are each cut to `MAX_ERROR_TEXT_CHARS = 1000` (a constant, not an environment variable). Identifier fields (`table_name`, `column_name`, `constraint_name`) are never cut.
- **Type aliases in `models.py`** (`Category`, `ConstraintType`) are plain assignments, not `type` statements: Pydantic turns a `type` alias into its own OpenAPI component and would change the schema.
- **PostgreSQL 16 error facts** (the tests rely on them):
  - NOT NULL violations have no constraint name, only the column.
  - Deleting a referenced parent row reports the CHILD table (the FK owner).
  - A row with no matching partition is 23514 with no constraint name.
  - `temp_file_limit` exceeded is 53400 (category `limit`).
  - A violated unique index without a constraint reports the index name as `constraint_name`.
  - A deferred constraint failing at COMMIT has no statement and no position.
  - `diag.statement_position` is a 1-based character index within the statement.
- **Introspection** (`introspection.py`) reads `pg_catalog` directly, not `information_schema`. User decisions (2026-12-18) and facts future agents must respect:
  - **Lock policy:** wait at most 1 s (`lock_timeout`), then `SchemaBusy` -> 503 `schema_busy` with `Retry-After: 1`; never a partial tree. Full definitions without waiting were rejected: CHECK and index expressions can only be deparsed together with the relation (`pg_get_expr(conbin, 0)` fails with "expression contains variables").
  - **Lock-sensitive functions:** `pg_get_indexdef`, `pg_get_expr(adbin, adrelid)` and `pg_get_constraintdef` of CHECK/EXCLUDE wait for ACCESS EXCLUSIVE locks; `format_type`, catalog scans and `pg_get_expr(adbin, 0)` do not. The run's own storage check (`pg_total_relation_size`) also waits, so tests for a failing post-commit load use a monkeypatch, not a lock.
  - **Failed load after COMMIT:** `/execute` still returns 200, `committed: true`, `schema: null`, `schema_stale: true` (logged with `logger.exception`, no session ID). A 500 would make the client re-run committed SQL.
  - **Classification:** `schema` only when a committed statement can change the tree (`Statement.changes_schema`). Sequences, COMMENT, CREATE MATERIALIZED VIEW and TRUNCATE are data-only; CREATE TYPE and every DROP count as changes. EXPLAIN counts only with ANALYZE on (last option wins) and an inner schema change; SELECT INTO is read on the leftmost SELECT; CREATE TABLE AS counts. `ALLOWED_STATEMENT_TYPES` is the gate checked first in `_allowed_label`; the `SCHEMA_EFFECT` guard test in `test_api_schema.py` fails when a statement type is allowed but not classified.
  - **Tree is loaded while the run still holds the sandbox's `in_use` slot** (runner connection already closed), so no other run or reset interleaves.
  - **Output conventions:** matviews not listed; generated column `default` is null; `position` = `attnum` (gaps kept); code-point ordering.
  - **Prefix stripping:** `<schema>.` is removed in Python (`pg_get_indexdef` always qualifies; `SET LOCAL search_path` is not enough).
  - **Constraints and indexes:** index `constraint_name` only from contype p/u/x (an FK's `conindid` is the referenced key's index). FK copies created per partition of a referenced partitioned table are hidden (constraint whose parent is on the same table).
  - **Concurrency limit (`MAX_CONCURRENT_INTROSPECTIONS`, default 3, >= 1):** one `asyncio.Semaphore` per app (`app.state.introspection_permits`, dependency `get_introspection_permits`), no module state. Reason: every read holds an admin pool connection (max 10) for up to 1 s on a locked sandbox; parallel `GET /schema` on a sandbox locked by a ~100 s run could fill the pool and stall `/execute`, `/reset` and session creation. `load_schema` takes the permit itself, so no caller can forget it. `wait=False` (`GET /schema`): raises `SchemaBusy` at once if `permits.locked()`, without touching the pool (race-free: nothing awaits between the check and `async with permits`). `wait=True` (post-commit refresh in `run_sql`, and `reset_sandbox`): they already hold the sandbox's run slot and their result matters. `run_sql` and `reset_sandbox` take an `introspection_permits` argument; the test `Sandbox` helper carries one.
  - **`/reset` fallback:** if `load_schema` raises `SchemaBusy` after the reset, `reset_sandbox` returns `SchemaTree(tables=[])` and logs a warning (no session ID). The sandbox really is empty, and a 503 would suggest the reset failed. The route does not document 503.
  - **Monkeypatching:** the API and executor call `introspection.load_schema` through the module attribute; a `from … import` would break the tests' monkeypatch.
- **HTTP hardening (Phase 5 part 1):**
  - Limiter: token bucket per (rate key, bucket); refused hits take nothing; `PRUNE_INTERVAL_SECONDS = 300` drops full buckets. `MAX_BUCKETS` (50 000) is read at each hit; at the cap it prunes at once, then refuses new keys, never evicts. After a cap prune that leaves the limiter full, `CAP_PRUNE_BACKOFF_SECONDS = 1.0` must pass before the next cap prune; meanwhile new keys are refused in O(1) (the 300 s regular prune is unchanged).
  - API: `RateLimiter.hit(key, bucket, *, aggregate=None)`; `aggregate_key(ip)` gives the /48 for IPv6, None for IPv4 (also mapped) and non-IP keys. The aggregate bucket has `IPV6_48_CAPACITY_FACTOR = 4` times the rule capacity over the same period. All or nothing: allowed only if every bucket has a token, then each loses one; a refusal takes no token and creates no bucket; the wait is the longest. Each bucket keeps its own capacity and refill rate; aggregate buckets count toward `MAX_BUCKETS`. The keyword keeps single-key calls unchanged.
  - `client_ip` trusts `X-Forwarded-For` only from a peer in `TRUSTED_PROXIES`: all header lines joined in order, rightmost untrusted entry, IPv4-mapped compared as IPv4, an unreadable entry stops the walk (falls back to the peer), a non-IP peer is used as is, no peer gives `"unknown"`. `rate_key`: IPv4 per address, IPv6 per /64. The proxy must send bare IPs in `X-Forwarded-For` (no port, no brackets), else the entry is unreadable and every visitor falls back to the proxy's bucket.
  - `RateLimitedRoute` (APIRoute subclass) checks the limit before body parsing and session lookup, only for endpoints marked `@rate_limited("create_session")` / `@rate_limited("execute")`, looked up per request (replaces the name-keyed `RATE_LIMITED_ROUTES`) (a `Depends` would run after body parsing). `Retry-After = max(1, ceil(wait))`.
  - `BodyLimit` is pure ASGI, added last (outermost), so 413 wins over 429. Over `Content-Length`: 413 without reading. Otherwise bytes are counted in a wrapped `receive` and Starlette's `HTTPException(413)` is raised (a custom exception becomes a 400 in FastAPI's body parser).
  - Logging: `configure_logging()` in `create_app` sets the `app` logger to INFO with one stderr handler (propagation kept) and disables `uvicorn.access`. Run line: `run finished outcome=<committed|rolled_back|rejected|empty> duration_ms=<n>` at the end of `executor.run_sql` (rejected = refused by validation before the database). Never SQL, IP or session ID (the ID is a credential). A run that raises (e.g. session not found) logs no run line.
- **Type safety:** TypeScript types are generated from FastAPI's OpenAPI schema with `openapi-typescript` and never written by hand.
- **Sessions in code:**
  - the `Session` dataclass is loaded with psycopg's `class_row`;
  - all identifiers are built with `psycopg.sql.Identifier`, and utility statements (`CREATE ROLE`, `ALTER ROLE`) take values through `sql.Literal`, since they can't use bind parameters;
  - creation is serialized with `LOCK TABLE app.sandbox_sessions IN SHARE ROW EXCLUSIVE MODE` so the cap can't be raced. Not an advisory lock: those are database-wide, so a sandbox could hold the key and stall creation; sandbox roles cannot lock the table;
  - admin pool connections run with `lock_timeout=5s` and `statement_timeout=30s` (startup options in `create_admin_pool`), so the control plane never waits forever;
  - `_drop_sandbox` works on partial leftovers and checks the sandbox key against `[0-9a-f]{32}`.
- **Test fixtures** (`tests/conftest.py`):
  - `clean_sandboxes` drops every sandbox before and after each test, using its own SQL rather than app code;
  - `connect_as_session` logs in exactly as user SQL will;
  - `sandbox` (with its `Sandbox` helper) is shared by `test_executor.py` and `test_diagnostics.py`;
  - `make_client(**overrides)` builds an app with modified settings. Overrides go through `model_copy`, which skips validation, so pass a `SecretStr` for secrets.
- **Testing:** tests run against a real PostgreSQL 16 in a separate `db-test` container on tmpfs, never against the dev database. The test DB uses the same init script as dev. Tests write the test first, then the code.
- **Config:** a frozen Pydantic `Settings.from_env()`; `pydantic-settings` is not used. The admin pool runs in autocommit mode; multi-step operations use `conn.transaction()`.
- **Python environment:** the venv lives in `/opt/venv` inside the image, so bind-mounting `./backend` does not hide it.
- **Frontend:** hand-scaffolded, without the Vite template, which would bring in ESLint. Quality checks are `tsc --noEmit` in strict mode and `vite build`.
- **Public demo:** runs as a single uvicorn worker with in-memory rate limiting. Client IPs are never stored or logged (in-memory buckets only).
- **Dependencies:** only those listed in `SPEC.md` §9. Anything new needs explicit approval.
- **Git:** follow `CLAUDE.md`. Use feature branches, `type(scope): description` commit messages, and `--no-ff` merges into local `main`. **Never push without explicit permission.**
