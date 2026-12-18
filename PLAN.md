# SandboxQL — Implementation Plan

> **How we reach the goals in [SPEC.md](SPEC.md).**
> Work in phases. Each phase ends in a working, tested state and its own commit(s).
> The backend comes first, because the frontend depends on the API contract.

## Architecture overview

```
┌──────────────────── Browser (React + Vite + Tailwind) ─────────────────────┐
│  Toolbar (Run · Reset · Examples)                                          │
│  ┌──────────────┬──────────────────────────────────────────────┐           │
│  │ Schema tree  │  CodeMirror editor (statement + error marks) │           │
│  │  / ER view   ├──────────────────────────────────────────────┤           │
│  │              │  Results tabs │ Error panel                  │           │
│  └──────────────┴──────────────────────────────────────────────┘           │
└─────────────────────────────┬──────────────────────────────────────────────┘
                              │ fetch + generated OpenAPI types
┌─────────────────────────────▼────────────── FastAPI (1 worker) ────────────┐
│ api.py ──► sessions.py   create / reset / drop / reaper (lifespan task)    │
│        ──► executor.py   validation.py (pglast) → run → diagnostics.py     │
│        ──► introspection.py   pg_catalog → SchemaTree                      │
│ ratelimit.py (in-memory)        config.py (env → frozen model)             │
│                                                                            │
│  admin pool (sandbox_admin)          runner conn per run (sb_<key>)        │
└──────────────┬───────────────────────────────────┬─────────────────────────┘
               │                                   │
┌──────────────▼────────────── PostgreSQL 16 ──────▼─────────────────────────┐
│ db "sandbox": schema app.sandbox_sessions   sandbox_<key> owned by sb_<key>│
└────────────────────────────────────────────────────────────────────────────┘
```

## Target repository layout

```
SandboxQL/
├── backend/
│   ├── pyproject.toml            # uv-managed; ruff + mypy config
│   ├── Dockerfile
│   ├── app/
│   │   ├── main.py               # app factory, lifespan (pool + reaper), static files in prod
│   │   ├── config.py             # Settings read from os.environ, frozen
│   │   ├── db.py                 # admin pool, runner connection factory, role password (HMAC)
│   │   ├── models.py             # all Pydantic API models (source of truth for TS types)
│   │   ├── api.py                # routes only, thin
│   │   ├── sessions.py           # session lifecycle + reaper + orphan sweep
│   │   ├── validation.py         # pglast split + allowlist + function denylist
│   │   ├── executor.py           # run a validated batch in one transaction
│   │   ├── diagnostics.py        # psycopg error → SqlError
│   │   ├── introspection.py      # pg_catalog queries → SchemaTree
│   │   ├── offsets.py            # code point → UTF-16 offset conversion
│   │   └── ratelimit.py          # token bucket per IP
│   └── tests/
│       ├── conftest.py           # DB fixtures, session factory, app client
│       ├── test_sessions.py
│       ├── test_validation.py
│       ├── test_executor.py
│       ├── test_diagnostics.py
│       ├── test_introspection.py
│       ├── test_limits.py
│       ├── test_security.py      # the escape-attempt suite (SPEC §6.5)
│       └── test_api.py
├── frontend/
│   ├── package.json, vite.config.ts, tsconfig.json, index.html, Dockerfile
│   └── src/
│       ├── main.tsx, App.tsx, index.css
│       ├── api/schema.d.ts       # GENERATED, do not edit
│       ├── api/client.ts         # typed fetch wrapper
│       ├── hooks/useSession.ts   # create/restore/expire handling
│       ├── editor/diagnostics.ts # CodeMirror decorations for ranges + error position
│       ├── components/
│       │   ├── Toolbar.tsx
│       │   ├── SqlEditor.tsx
│       │   ├── ResultsPanel.tsx
│       │   ├── ErrorPanel.tsx
│       │   ├── SchemaSidebar.tsx
│       │   ├── ErDiagram.tsx
│       │   └── ExplainTree.tsx
│       └── examples.ts           # scenario scripts
├── db/init/01-init.sh            # superuser-only one-time hardening
├── docker-compose.yml            # dev: db + backend (reload) + frontend (vite)
├── docker-compose.prod.yml       # demo: db + backend serving built frontend
├── Makefile                      # up, test, lint, types, check-types
├── .github/workflows/ci.yml
├── SPEC.md, PLAN.md, README.md
```

---

## Phase 0: Scaffolding and infrastructure

**Goal:** `docker compose up` starts all three services and `/api/health` returns ok.

1. Add a `.gitignore` covering Python, Node, `.idea/` and `.env`. Add `.env.example` with `SERVER_SECRET` and the DB passwords.
2. `db/init/01-init.sh` (runs as superuser on first start):
   - create database `sandbox`; roles `sandbox_admin` (LOGIN, CREATEROLE) and `sandbox_users` (NOLOGIN);
   - `REVOKE ALL ON DATABASE sandbox FROM PUBLIC`; grant `CONNECT` to both roles; grant `CREATE` on the database to `sandbox_admin`;
   - `REVOKE ALL ON SCHEMA public FROM PUBLIC`;
   - `ALTER DATABASE sandbox SET temp_file_limit = '16MB'` and `idle_in_transaction_session_timeout = '5s'`;
   - `ALTER ROLE sandbox_admin SET createrole_self_grant = 'set, inherit'`. **PG16 gotcha:** without this, the admin cannot run `CREATE SCHEMA … AUTHORIZATION sb_x` for roles it created;
   - create schema `app` owned by `sandbox_admin`, plus table `app.sandbox_sessions(id uuid pk, created_at, last_used_at, expires_at)`. Role and schema names are derived from `id`, so they are not stored.
3. Backend: `uv init`; add fastapi, pydantic, psycopg[binary,pool], pglast and uvicorn; dev tools pytest, httpx, ruff and mypy. Configure strict mypy and ruff in `pyproject.toml`.
4. `config.py`, `db.py` (admin `AsyncConnectionPool` opened and closed in the lifespan), `main.py`, and `/api/health`.
5. Frontend: Vite React-TS template with Tailwind via `@tailwindcss/vite`. Configure a dev proxy so `/api` goes to the backend.
6. `docker-compose.yml`: `db` (postgres:16 with a healthcheck), `backend` (waits for the db to be healthy), `frontend`.
7. `Makefile` targets: `up`, `down`, `test`, `lint`, `types`.

**Done when:** a clean clone, `cp .env.example .env` and `docker compose up` show the Vite page, and `/api/health` returns `{"status":"ok"}`.

## Phase 1: Session lifecycle

**Goal:** sessions can be created, read, reset and deleted, and they expire on their own.

1. `db.role_password(settings, session_id)`: `HMAC-SHA256(SERVER_SECRET, session_id)` in hex. `db.sandbox_key(settings, session_id)`: the `<key>` in role and schema names, derived from the session ID but not revealing it (SPEC §6.1).
2. `sessions.create_session()`, in one admin transaction:
   1. check the active-session cap, and return 503 if it is reached;
   2. `CREATE ROLE sb_<key> LOGIN PASSWORD … CONNECTION LIMIT 2 IN ROLE sandbox_users`;
   3. `ALTER ROLE` settings: `search_path`, `statement_timeout`, `lock_timeout`;
   4. `CREATE SCHEMA sandbox_<key> AUTHORIZATION sb_<key>`;
   5. insert the session row.
   Build identifiers with `psycopg.sql.Identifier` and never with f-strings. The key is 32 hex characters and is checked with a regex before a sandbox is dropped or a runner connects.
3. `sessions.get_session(id)`: returns the session or raises `SessionNotFound`. `sessions.touch_session(id)` slides `expires_at`, capped at the max lifetime.
4. `sessions.reset_session(id)`: `DROP SCHEMA … CASCADE` followed by `CREATE SCHEMA … AUTHORIZATION …`, then restore the role's default settings. The API calls `executor.reset_sandbox`, which first stops the sandbox's active run.
5. `sessions.drop_session(id)`:
   1. block new logins (`NOLOGIN`) and terminate that role's backends;
   2. `DROP SCHEMA … CASCADE`;
   3. `DROP OWNED BY sb_x`;
   4. `DROP ROLE sb_x`;
   5. delete the row.
6. Reaper, an `asyncio` task started in the lifespan: on startup and then every 60 s it drops expired sessions and runs an **orphan sweep**: any `sandbox_%` schema or `sb_%` role without a session row is dropped. The reaper is cancelled cleanly on shutdown.
7. Routes: `POST/GET/DELETE /sessions`, `POST /sessions/{id}/reset`.
8. Tests:
   - create, then the role and schema exist with the expected owner and settings;
   - reset empties the schema;
   - drop removes everything;
   - expiry plus a reaper tick removes the session;
   - an orphan is swept;
   - hitting the cap returns 503.

**Done when:** all Phase 1 tests pass, and no role or schema is left over after the test suite.

## Phase 2: Validation and execution engine

**Goal:** `POST /execute` runs multi-statement SQL correctly and safely.

1. `offsets.py`: pglast and PostgreSQL report offsets in **code points**, while CodeMirror needs **UTF-16** offsets. Write `utf16_offset(text, index)` and test it with Cyrillic and emoji.
2. `validation.py`:
   - `prepare(sql, settings)`: uses `pglast.parse_sql` and returns a list of `Statement(index, text, range, statement_type, returns_rows)`, or raises `SqlRejected`. A parse error becomes `SqlError(category="syntax", position=…)` without touching the DB;
   - it checks each statement: node type allowlist, the `DropStmt` object-type check, recursion into `ExplainStmt`, and an AST walk for function names, including attribute and column notation, against the denylist (§6.3);
   - it also enforces the max statement count. The max length is checked in the route (413).
3. `executor.run_sql(pool, settings, limiter, session_id, sql_text)`:
   1. `RunLimiter`: wait for earlier runs of the same sandbox, then take a global slot;
   2. `db.connect_runner`: log in as `sb_<key>` with `autocommit=False` and the limits pinned through startup options;
   3. for each statement: run it with no params (so `%` in user SQL is safe) inside `asyncio.timeout(backstop)`. If it returns rows, stream them in chunks, keep the first `ROW_CAP` and only count the rest, so memory stays flat. Serialize cells and record the command tag, row count and duration. Then check the storage quota;
   4. on `psycopg.Error`: rollback, then mark earlier results as `rolled_back`, then stop;
   5. on backstop timeout: `pg_cancel_backend(conn.info.backend_pid)` through the admin pool, rollback and close, then report category `timeout`;
   6. before commit, run the final quota checks on the same connection: total `pg_total_relation_size` of the schema's relations is at most 10 MB, and there are at most 50 tables. If a quota check fails, here or after a statement: rollback, then report category `limit`;
   7. commit, then close the connection in a `finally` block.
4. Cell serialization: `None`, `bool`, `int` and finite `float` pass through. Integers beyond 2^53-1 and non-finite floats are sent as text. Every other type is loaded as PostgreSQL's own text form (`db.RESULT_ADAPTERS`). Long text is cut.
5. Route `POST /sessions/{id}/execute`: get the active session, touch it, run, and attach the schema if DDL was committed (Phase 4 provides it; until then, `null`).
6. Tests:
   - multi-statement success;
   - a mid-batch failure rolls back the earlier statements;
   - the row cap and the `truncated` flag;
   - `%` in a string literal;
   - a semicolon inside a string or `$$` body splits correctly;
   - unicode ranges;
   - every forbidden statement and function is rejected before reaching the DB.

**Done when:** the executor tests pass and `curl` can build tables and query them in a session.

## Phase 3: Constraint diagnostics

**Goal:** every failure becomes the precise `SqlError` defined in SPEC §5.3.

1. `diagnostics.from_psycopg(err, stmt)`: reads `err.sqlstate` and `err.diag` (`message_primary`, `message_detail`, `message_hint`, `table_name`, `column_name`, `constraint_name`, `statement_position`), then maps `category` and `constraint_type` with a plain dict lookup plus a fallback on the SQLSTATE class. `message`, `detail` and `hint` are each cut to 1 000 characters.
2. Position: `statement_position` is a **1-based character index within that statement**. Absolute UTF-16 offset = statement start + UTF-16 length of `text[:pos-1]`.
3. Errors from our own checks (`forbidden`, `limit`, with `sqlstate = null`) are built where they are raised, in `validation.py` and `executor.py`.
4. Tests, one per row of the SPEC §5.3 table, asserting all fields. Examples:
   - an FK violation reports `constraint_name` and a detail of the form "Key (x)=(…) is not present…";
   - NOT NULL reports `column_name`;
   - a syntax error in the third statement of a script with emoji has the correct absolute position.

**Done when:** the diagnostics tests pass for every constraint type and for syntax, data, timeout and limit errors.

## Phase 4: Schema introspection

**Goal:** an accurate `SchemaTree` for a session, built from `pg_catalog`.

1. Queries take the schema's namespace OID as a parameter and run on the **admin** pool, read-only:
   - tables and views: `pg_class` where `relkind IN ('r','p','v')`;
   - columns: `pg_attribute` (`attnum > 0 AND NOT attisdropped`), `format_type(atttypid, atttypmod)`, `attnotnull`, `pg_get_expr(adbin, adrelid)` for defaults, `attidentity`;
   - constraints: `pg_constraint` with `contype IN ('p','u','f','c','x')`, `pg_get_constraintdef(oid)`, `conkey` mapped to column names, and `confrelid`/`confkey` mapped to the referenced table and columns;
   - indexes: `pg_index` joined to `pg_class`, `pg_get_indexdef(indexrelid)`, `indisunique`, `indisprimary`, plus the backing constraint from `pg_constraint.conindid`.
2. Make it four flat queries and assemble the result in Python with dicts keyed by table, instead of one huge JSON SQL query. That is easier to read and review.
3. Hook it into `/execute` (when committed DDL was present), `/reset` and `GET /schema`.
4. Tests:
   - a fixture schema with every constraint type, a composite FK, a view, a partial index and an identity column produces the exact expected tree;
   - another session's objects never appear.

**Done when:** the introspection tests pass, including the cross-session isolation check.

## Phase 5: Hardening, limits and the escape suite

**Goal:** it is safe to put on the internet.

1. `ratelimit.py`: a token bucket per `(ip, bucket)` held in a dict, with stale entries pruned now and then. Apply it as a FastAPI dependency on the create and execute routes. Return 429 with `Retry-After`. Take the client IP from `X-Forwarded-For` **only** when the request comes from a configured trusted proxy.
2. Reject request bodies that are too large with 413, before parsing.
3. `test_security.py`: implement **every** scenario in SPEC §6.5. Some of them must bypass the validator (by calling the runner connection directly) to prove that the DB-level privileges hold on their own.
4. `test_limits.py`: one test per row of SPEC §7.
5. Check the logs: no SQL text and no IPs are logged; logs hold the outcome and duration only, never the session ID (it is a credential, PROGRESS §7). The app silences uvicorn's access log.

**Done when:** the escape and limit suites pass, and a manual `pg_stat_activity` check after a run shows no leaked connections.

## Phase 6: Frontend core

**Goal:** the MVP UI works end to end.

1. `make types`: run `openapi-typescript` against `http://backend/openapi.json` (or an exported `openapi.json`) to produce `src/api/schema.d.ts`.
2. `api/client.ts`: a typed `request<T>()` over `fetch`, one function per endpoint, and `ApiError` handling (404 means the session expired, 429 means rate limited).
3. `useSession`: restore the ID from `localStorage`, check it with `GET /sessions/{id}`, and create a new session on 404 with a notice.
4. Components:
   - `SqlEditor`: CodeMirror with the PostgreSQL dialect and a `Ctrl/Cmd+Enter` keymap;
   - `Toolbar`: Run, Reset (with confirmation) and an "all-or-nothing" hint;
   - `ResultsPanel`: tabs per statement and a table with a truncation notice;
   - `ErrorPanel`: category badge, message, detail, hint, and table/column/constraint chips;
   - `SchemaSidebar`: a collapsible tree of tables, columns, constraints and indexes.
5. State lives in `App.tsx` with `useState`/`useReducer`; no extra state library.
6. Layout with Tailwind: resizable-looking fixed panes (CSS grid), dark theme.

**Done when:** in the browser you can create tables, insert, select, see errors, reset, and reload the page and keep your sandbox.

## Phase 7: Linked diagnostics and examples

**Goal:** the visual diagnostics, the key feature of the project.

1. `editor/diagnostics.ts`: a `StateField` + `Decoration` set built from `ExecuteResponse`:
   - a line/mark decoration for the failing `statement_range`;
   - a mark at `position` (with a widened 1-char range) shown with a wavy underline;
   - decorations clear when the document changes.
2. Sidebar highlighting: if `error.constraint_name` matches a constraint, expand its table and highlight it. If only `column_name`/`table_name` is known (NOT NULL), highlight that column. Clicking an error chip scrolls to the item in the sidebar.
3. `examples.ts`: a "Bookstore" schema builder, plus four failure scenarios (CHECK price > 0, UNIQUE email, FK to a missing author, NOT NULL title). Picking one loads it into the editor.

**Done when:** each example, when run, highlights the right statement in the editor and the right constraint in the sidebar.

## Phase 8: ER diagram and EXPLAIN view (should-have)

1. `ErDiagram.tsx`: map `SchemaTree` to React Flow nodes (a table card listing its columns, with PK/FK markers) and edges (one per FK). Lay tables out on a simple grid, without a layout library. A toggle switches between the tree and the diagram.
2. `ExplainTree.tsx`: if a statement is `EXPLAIN (FORMAT JSON …)`, parse the single JSON cell and render nested `Plans` as a collapsible tree showing node type, relation, cost and rows (plus actual time when `ANALYZE` was used).

**Done when:** the diagram updates after DDL, and an EXPLAIN of a join shows a readable tree.

## Phase 9: CI, production build and deployment

1. `.github/workflows/ci.yml` with two jobs:
   - backend: postgres:16 service, `uv sync`, `ruff check`, `ruff format --check`, `mypy --strict`, `pytest`;
   - frontend: `npm ci`, `tsc --noEmit`, `vite build`, and **types freshness**: regenerate the OpenAPI types and `git diff --exit-code`.
2. Production image: a multi-stage build where Node builds the frontend and the Python image serves `dist/` through FastAPI `StaticFiles` (part of Starlette, so no new dependency). One uvicorn worker.
3. `docker-compose.prod.yml`: the db and app services, secrets from env, the DB not exposed publicly.
4. Deploy to a host with TLS termination (choose Fly.io or a small VPS in this phase), and configure the trusted-proxy IP for rate limiting.
5. README: a screenshot or GIF, the architecture diagram, a security model summary, limitations (SPEC §10), local setup, and the demo link.

**Done when:** every item in SPEC §11 is checked.

---

## Risks and pitfalls

| Risk | Mitigation |
|---|---|
| PG16 `CREATEROLE` no longer implies the ability to act as created roles | `createrole_self_grant = 'set, inherit'` on `sandbox_admin` (Phase 0) |
| Code point vs UTF-16 offsets get mixed up | The conversion is in `offsets.py`, with unicode tests (Phases 2 and 3) |
| `set_config()` sidesteps the `SET` ban | Function denylist, plus the backstop timeout through `pg_cancel_backend` |
| `temp_file_limit` does not cap table data | Size quota checked after every statement and before commit, plus timeout, plus session cap (SPEC §10) |
| Pooled connections leak `SET`/role state | Runner connections are never pooled |
| Reaper and request race on the same session | `drop` terminates the role's backends first; requests treat "schema missing" as session not found |
| Dependency creep | SPEC §9 is the allowlist; anything new needs approval first |

## Order and checkpoints

```
P0 ─► P1 ─► P2 ─► P3 ─► P4 ─► P5 ─► P6 ─► P7 ─► P8 ─► P9
                                     └── backend API frozen here: generate types, start frontend
```

At the end of each phase: all tests green, a commit, and a short check against SPEC before moving on.
