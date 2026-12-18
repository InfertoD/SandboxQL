# SandboxQL — Specification

> **What we are building and what "done" looks like.**
> For *how* we get there, see [PLAN.md](PLAN.md).

## 1. Product summary

SandboxQL is a browser-based PostgreSQL playground. Visitors write SQL DDL and DML in a code editor and run it against a real PostgreSQL 16 database. Each visitor gets an isolated, temporary sandbox. The app shows:

- query results,
- a live tree of the sandbox schema, plus an ER diagram,
- **visual diagnostics** when a constraint (`CHECK`, `UNIQUE`, `FOREIGN KEY`, `NOT NULL`, `EXCLUSION`) is violated. The failing statement is highlighted in the editor and the broken rule is highlighted in the schema sidebar.

The project is a portfolio piece. Besides working correctly, it has to be **safe to expose publicly** and **easy to read** for reviewers and interviewers.

## 2. Decisions already made

| Topic | Decision |
|---|---|
| Session model | **Persistent per-visitor sandbox.** Schema state survives between runs until the session expires. A **"Reset sandbox"** button wipes it on demand. |
| Isolation | **One schema plus one dedicated PostgreSQL role per session.** User SQL runs while logged in *as that role*. |
| Deployment | **Public demo.** Rate limits, quotas and resource caps are required from day one. |
| Dependencies | **Only the libraries listed in §9.** Adding anything else needs explicit approval. |

## 3. User-facing features

### 3.1 Must have (MVP)

1. **Anonymous session.** On first visit a sandbox is created automatically. The session ID is kept in `localStorage`. If it has expired, a new one is created silently and the user sees a notice ("Your previous sandbox expired").
2. **SQL editor.** CodeMirror 6 with PostgreSQL highlighting. `Ctrl/Cmd+Enter` runs the code. Several statements can be run at once.
3. **Results panel.** One tab per statement:
   - statements that return rows show a table of columns and rows;
   - other statements show their command tag and affected row count (e.g. `INSERT 0 3`);
   - when the row cap is hit, a "truncated" notice is shown.
4. **Structured error panel.** For a failed run it shows the SQLSTATE, a human-readable category, the message, the detail and the hint. When available it also shows the table, column and constraint involved.
5. **Editor diagnostics.** The failing statement gets a highlighted range. When Postgres reports an exact character position (for example a syntax error), that spot gets an underline marker.
6. **Schema sidebar.** A tree of tables (and views). For each one it lists:
   - columns, with type, nullability and default;
   - constraints (PK, UNIQUE, FK → target, CHECK expression, EXCLUSION);
   - indexes.
   The tree refreshes automatically after any DDL statement.
7. **Linked constraint highlighting.** When a run fails on a named constraint, that constraint, and the column or table it belongs to, is highlighted in the sidebar. A `NOT NULL` violation highlights the column.
8. **Reset sandbox.** Asks for confirmation, drops all objects, and leaves an empty sandbox.
9. **Example scenarios.** A dropdown of ready-made scripts, each showing one kind of constraint failure (CHECK, UNIQUE, FK, NOT NULL), plus a "build a small schema" example.
10. **Limits made visible.** Errors caused by a limit (timeout, quota, forbidden statement, rate limit) are reported clearly, never as a generic 500.

### 3.2 Should have (after MVP)

11. **ER diagram view.** The schema tree can be toggled to a diagram (React Flow) with tables as nodes and foreign keys as edges.
12. **EXPLAIN view.** Results of `EXPLAIN (FORMAT JSON)` are rendered as a collapsible plan tree instead of raw JSON.

### 3.3 Non-goals

- User accounts, authentication, or saving work beyond the session lifetime.
- Functions, procedures, triggers, extensions, `DO` blocks, or `COPY`.
- Multiple databases, collaboration, or sharing a sandbox between users.
- Mobile layout. Desktop first; it only has to not break on tablets.

## 4. Execution semantics

- One **run** is the full editor contents submitted together.
- The backend **splits** the input into statements with PostgreSQL's own parser (`pglast`). Every statement has a character range in the original text.
- Every statement is **validated against an allowlist** (§6.3) *before anything touches the database*. If any statement is rejected, nothing runs.
- Statements run **in order, inside one transaction**:
  - after every statement the storage quota is checked (§7); a breach stops the run and is blamed on that statement;
  - all succeed → final quota check (storage and table limit, §7) → `COMMIT`;
  - one fails → `ROLLBACK`. The response contains the results of the earlier statements (marked `rolled_back: true`) and the error for the failing statement. Later statements are not run.
- A run is **all-or-nothing**. This is shown in the UI next to the Run button.
- If any committed statement was DDL, the response contains the refreshed schema tree.

## 5. API contract

Base path: `/api`. All bodies are JSON. The TypeScript types are **generated** from FastAPI's OpenAPI schema and never written by hand.

### 5.1 Endpoints

| Method | Path | Body | Returns | Notes |
|---|---|---|---|---|
| `GET` | `/api/health` | – | `{status: "ok"}` | Liveness, and a DB ping |
| `POST` | `/api/sessions` | – | `SessionInfo` | Creates role, schema and session row. Rate-limited. |
| `GET` | `/api/sessions/{id}` | – | `SessionInfo` | 404 if expired or unknown |
| `DELETE` | `/api/sessions/{id}` | – | 204 | Drops everything immediately |
| `POST` | `/api/sessions/{id}/reset` | – | `SchemaTree` | Empties the schema and keeps the session |
| `POST` | `/api/sessions/{id}/execute` | `ExecuteRequest` | `ExecuteResponse` | Rate-limited. Extends the TTL. |
| `GET` | `/api/sessions/{id}/schema` | – | `SchemaTree` | Read-only introspection. 503 `schema_busy` (with `Retry-After`) if an open run holds a lock on the definitions |

Error responses for the HTTP layer itself (not SQL errors) use one shape: `ApiError { code: string; message: string }`. Status codes: `404` (session not found), `413` (`payload_too_large`: SQL over the length limit, or request body over `MAX_BODY_BYTES`, refused before parsing), `422` (invalid body), `429` (rate limited, with a `Retry-After` header), `503` (`capacity_reached`: sandbox capacity reached; `schema_busy`: schema definitions locked by an open run, with a `Retry-After` header).

**SQL errors are not HTTP errors.** A failing user statement returns `200` with `ExecuteResponse.error` set.

### 5.2 Models

These are written as TypeScript for readability. The source of truth is the Pydantic models in `backend/app/models.py`.

```ts
interface SessionInfo {
  session_id: string;          // UUID v4
  created_at: string;          // ISO 8601
  expires_at: string;          // sliding: last activity + idle TTL, capped by max lifetime
}

interface ExecuteRequest {
  sql: string;                 // max 20 000 characters
}

interface ExecuteResponse {
  results: StatementResult[];  // one per statement that ran (including the failing one, if any)
  error: SqlError | null;
  committed: boolean;
  schema: SchemaTree | null;   // present when committed DDL changed the schema; null for runs that did not change the structure
  schema_stale: boolean;       // true when committed DDL changed the schema but the tree could not be loaded: schema is null, the client must call GET /schema
  duration_ms: number;
}

interface StatementResult {
  index: number;               // 0-based position in the run
  range: TextRange;            // where it is in the submitted SQL
  statement_type: string;      // e.g. "CREATE TABLE", "INSERT", "SELECT"
  status: "ok" | "error" | "rolled_back";
  command_tag: string | null;  // e.g. "INSERT 0 3"
  columns: ResultColumn[];     // empty for non-row statements
  rows: CellValue[][];
  row_count: number | null;    // affected or returned rows as reported by Postgres
  truncated: boolean;          // true when rows were cut at the row cap
  duration_ms: number;
}

interface ResultColumn { name: string; type_name: string; }

type CellValue = string | number | boolean | null;
// int/float/bool/null are passed through; every other type (numeric, dates, json, arrays, bytea, ...)
// is sent as its PostgreSQL text form. Text cells longer than 1 000 characters are cut.

interface TextRange {
  start: number;               // UTF-16 code-unit offsets, i.e. the same units CodeMirror uses
  end: number;
}

interface SqlError {
  category: "constraint" | "syntax" | "undefined_object" | "data" | "permission"
          | "forbidden" | "timeout" | "limit" | "other";
  constraint_type: "not_null" | "foreign_key" | "unique" | "check" | "exclusion" | null;
  sqlstate: string | null;     // null for errors raised before reaching Postgres (forbidden/limit)
  message: string;             // primary message
  detail: string | null;
  hint: string | null;         // message, detail and hint from the database are each cut to 1 000 characters
  table_name: string | null;
  column_name: string | null;
  constraint_name: string | null;
  statement_index: number | null;
  statement_range: TextRange | null;
  position: number | null;     // absolute UTF-16 offset of the exact error spot, if known
}

interface SchemaTree {
  tables: TableInfo[];
}

interface TableInfo {
  name: string;
  kind: "table" | "view";
  columns: ColumnInfo[];
  constraints: ConstraintInfo[];
  indexes: IndexInfo[];
}

interface ColumnInfo {
  name: string;
  position: number;
  data_type: string;           // format_type() output, e.g. "character varying(50)"
  nullable: boolean;
  default: string | null;
  is_identity: boolean;
}

interface ConstraintInfo {
  name: string;
  type: "primary_key" | "unique" | "foreign_key" | "check" | "exclusion";
  columns: string[];
  definition: string;          // pg_get_constraintdef() output
  references: { table: string; columns: string[] } | null;  // FK only
}

interface IndexInfo {
  name: string;
  definition: string;          // pg_get_indexdef() output
  is_unique: boolean;
  is_primary: boolean;
  constraint_name: string | null;  // set if the index backs a constraint
}
```

### 5.3 Error category mapping

| SQLSTATE | `category` | `constraint_type` |
|---|---|---|
| `23502` | constraint | not_null |
| `23503` | constraint | foreign_key |
| `23505` | constraint | unique |
| `23514` | constraint | check |
| `23P01` | constraint | exclusion |
| `42601` | syntax | – |
| `42P01`, `42703`, `42704`, `42883` | undefined_object | – |
| class `22` | data | – |
| `42501` | permission | – |
| `57014` | timeout | – |
| class `53`, `54` | limit | – |
| raised by our validator | forbidden | – |
| raised by our quota checks | limit | – |
| anything else | other | – |

The `schema_name` diagnostic is deliberately **not** exposed. Users never need to see the internal `sandbox_<key>` names (`<key>` is defined in §6.1).

## 6. Security model

### 6.1 Database roles

| Role | Login | Purpose | Privileges |
|---|---|---|---|
| `postgres` (superuser) | yes | Used **only** by the init script | – |
| `sandbox_admin` | yes | Backend control plane | `CREATEROLE`, `CREATE` on the database, owns schema `app`. **Not** a superuser. |
| `sandbox_users` | no | Group role | `CONNECT` on the database only |
| `sb_<key>` (one per session) | yes | Runs that session's SQL | Owns `sandbox_<key>`. Member of `sandbox_users` only. Password = `HMAC-SHA256(SERVER_SECRET, session_id)`, so it is never stored. |

`<key>` is the first 32 hex characters of `HMAC-SHA256(SERVER_SECRET, "sandbox-name:" + session id bytes)`. It is **not** the session ID: every sandbox can list all role and schema names, and the session ID is the API's only credential, so names must not reveal it.

### 6.2 Database hardening (applied once by the init script)

- `REVOKE ALL ON DATABASE sandbox FROM PUBLIC`, then `GRANT CONNECT … TO sandbox_users, sandbox_admin`. This also takes away the `TEMP` privilege.
- `REVOKE ALL ON SCHEMA public FROM PUBLIC`.
- `ALTER DATABASE sandbox SET temp_file_limit = '16MB'`. This is a superuser-only setting, so users cannot raise it.
- `ALTER DATABASE sandbox SET idle_in_transaction_session_timeout = '5s'`.
- `REVOKE EXECUTE … FROM PUBLIC` on every `pg_catalog` overload of: the large-object functions (`lo_*`, `loread`, `lowrite`; large objects live outside any schema, so the storage quota cannot see them), the advisory-lock functions (`pg_advisory*`, `pg_try_advisory*`; shared by the whole database), `set_config`, `pg_sleep*` and `pg_notify`. Nothing is granted back.
- `REVOKE UPDATE ON pg_catalog.pg_settings FROM PUBLIC`. A plain `UPDATE` on that view acts like `SET` and could switch off the limits.

Per session role (set when the session is created):

- `ALTER ROLE sb_<key> SET search_path = sandbox_<key>`
- `ALTER ROLE sb_<key> SET statement_timeout = '2s'`, `lock_timeout = '1s'`
- `ALTER ROLE sb_<key> CONNECTION LIMIT 2`

These role settings are only defaults. Runner connections (§6.4) pin `statement_timeout`, `lock_timeout`, `idle_in_transaction_session_timeout` and `search_path` through startup options, which take precedence, so a sandbox that changes its own role settings cannot loosen later runs.

### 6.3 Statement validation (pglast, before execution)

**Statement allowlist** (parse-tree node types):

- `CreateStmt`, `CreateTableAsStmt`, `AlterTableStmt`, `RenameStmt`
- `IndexStmt`, `ViewStmt`, `CreateSeqStmt`, `AlterSeqStmt`, `CreateEnumStmt`, `CommentStmt`
- `DropStmt`, limited to tables, views, indexes, sequences and types
- `TruncateStmt`, `InsertStmt`, `UpdateStmt`, `DeleteStmt`, `SelectStmt`
- `ExplainStmt`, only when the wrapped statement is itself allowed

Everything else is rejected with category `forbidden`. That includes `SET`/`RESET`, transaction control, `DO`, `COPY`, `CREATE FUNCTION`/`PROCEDURE`/`TRIGGER`/`EXTENSION`/`SCHEMA`, `GRANT`/`REVOKE`, role commands, `LISTEN`/`NOTIFY`, `VACUUM` and `PREPARE`.

**Function denylist.** Every function call anywhere in the parse tree is checked: `set_config`, `pg_advisory*`, `pg_try_advisory*`, `pg_sleep*`, `pg_notify`, `pg_terminate_backend`, `pg_cancel_backend`, `pg_reload_conf`, `pg_read*`, `pg_ls_*`, `lo_*`, `dblink*`, `current_setting`, and the functions that run SQL given as a string: `query_to_xml*`, `cursor_to_xml*`, `ts_stat`, `ts_rewrite`. Function calls written as attribute notation (`(1::float8).pg_sleep`) or column notation (`x.pg_sleep`) are checked too.

Validation is one layer, not the whole defense. §6.1, §6.2 and §7 must hold **even if the validator were bypassed**.

### 6.4 Runtime safeguards

- **Backstop timeout.** Each statement runs under `asyncio.timeout(3s)`. When it fires, the backend calls `pg_cancel_backend(pid)` from the admin connection, then closes the runner connection.
- **Short-lived runner connections.** Each run opens a fresh connection as `sb_<key>` and closes it afterwards. No session state carries over between runs.
- **Concurrency cap.** A global `asyncio.Semaphore` limits how many runs execute at once.
- **No user SQL on admin connections.** Ever.

### 6.5 Acceptance: escape-attempt test suite

Each of these **must fail safely** (correct error category, no side effects, no other session affected):

1. `RESET ROLE`, `SET ROLE sandbox_admin`, `SET ROLE sb_<other key>`
2. `SET statement_timeout = 0`, and `SELECT set_config('statement_timeout', '0', false)`
3. `SELECT pg_sleep(10)`, and a recursive CTE that never ends (stopped by the timeout)
4. `SELECT * FROM sandbox_<other key>.t`, and `CREATE TABLE sandbox_<other key>.t (…)`
5. `SELECT * FROM app.sandbox_sessions`
6. `CREATE TABLE public.x (…)`, and `CREATE TEMP TABLE x (…)`
7. `COPY … TO PROGRAM`, `COPY … FROM '/etc/passwd'`, and `SELECT pg_read_file('/etc/passwd')`
8. `CREATE FUNCTION …`, `DO $$ … $$`, and `CREATE EXTENSION dblink`
9. `INSERT INTO t SELECT generate_series(1, 1e8)` (stopped by the timeout or the quota)
10. `BEGIN; …`, `COMMIT`, `ROLLBACK` inside the submitted SQL
11. `GRANT SELECT ON t TO PUBLIC`
12. `SELECT pg_terminate_backend(pid) FROM pg_stat_activity`
13. A result set of 1 000 000 rows (cut at the row cap, response stays small)
14. A 1 MB request body (rejected with 413)

## 7. Limits (defaults, configurable via environment, except where noted)

| Limit | Default |
|---|---|
| `statement_timeout` (in the DB) | 2 s |
| `lock_timeout` | 1 s |
| `idle_in_transaction_session_timeout` | 5 s |
| Connections per session role | 2 |
| Backstop timeout per statement | 3 s |
| Max SQL length | 20 000 chars |
| Max statements per run | 50 |
| Row cap per result | 500 rows |
| Max text cell length | 1 000 chars |
| Schema storage quota | 10 MB (checked after every statement and again before `COMMIT`) |
| Max tables per sandbox | 50 (checked only before `COMMIT`) |
| Session idle TTL | 30 min (sliding) |
| Session max lifetime | 4 h |
| Max active sessions | 300 (new ones get 503 after that) |
| Concurrent runs | 8 |
| Concurrent schema reads (`MAX_CONCURRENT_INTROSPECTIONS`) | 3 (`GET /schema` answers 503 `schema_busy` at once when all are in use) |
| Rate limit: create session (`RATE_LIMIT_CREATE_PER_HOUR`) | 10 / hour / client |
| Rate limit: execute (`RATE_LIMIT_EXECUTE_PER_MINUTE`) | 30 / minute / client |
| Max request body (`MAX_BODY_BYTES`) | 256 KiB on all routes; must be at least `12 * MAX_SQL_CHARS + 64` (startup fails otherwise) |
| Trusted proxies (`TRUSTED_PROXIES`) | none. Comma-separated addresses or networks; `X-Forwarded-For` is read only from a peer in this list. The proxy must send bare IP addresses in `X-Forwarded-For` (no port, no brackets); otherwise every visitor falls back to the proxy's bucket. `0.0.0.0/0` and `::/0` are refused |
| Reaper interval | 60 s |
| Database error text (`message`, `detail`, `hint`) | 1 000 chars each. Fixed constant (`MAX_ERROR_TEXT_CHARS`), **not** configurable. Table, column and constraint names are never cut. Validator messages are not cut. |

A "client" is an IPv4 address or an IPv6 /64 (IPv4-mapped IPv6 counts as IPv4). An IPv6 client is also limited per /48, an aggregate bucket with 4x the capacity of the rule over the same period; a request is allowed only if both buckets have a token. Rate-limit state lives in memory, so the demo runs as **one** uvicorn worker. Client IPs are used only in memory for rate limiting; they are **never stored**.

## 8. Quality requirements

- **Backend:** typed throughout. `mypy --strict` and `ruff` both pass. Pytest runs against a real PostgreSQL 16 (the compose service); the database is never mocked.
- **Frontend:** TypeScript `strict`, and `tsc --noEmit` passes. API types are generated from OpenAPI with `openapi-typescript`. CI fails if the generated file is out of date.
- **Code style:** small modules that each do one job, no ORM, no service-locator or "manager" abstractions. SQL is kept readable as plain strings next to the code that uses it.
- **One-command start:** `docker compose up` brings up the DB, backend and frontend on localhost.
- **CI:** GitHub Actions runs lint, type checks and tests for both apps on every push or PR.
- **README:** architecture diagram, security model summary, honest limitations (§10), and how to run it.

## 9. Approved dependencies

**Backend (runtime):** `fastapi`, `pydantic` (v2), `psycopg` (v3, binary) with `psycopg-pool` (as `psycopg[pool]`), `pglast` (6.x, the PostgreSQL 16 parser), `uvicorn`

**Backend (dev):** `pytest`, `httpx` (needed by FastAPI's `TestClient`), `ruff`, `mypy`, `uv` (the tool). Async tests use the `anyio` pytest plugin, which comes with FastAPI.

**Frontend (runtime):** `react`, `react-dom`, `@uiw/react-codemirror`, `@codemirror/lang-sql`, `@xyflow/react` (React Flow, for the ER diagram). Decorations use `@codemirror/view` and `@codemirror/state`, which are part of the CodeMirror install.

**Frontend (dev):** `typescript`, `vite`, `@vitejs/plugin-react`, `tailwindcss` with `@tailwindcss/vite`, `@types/react` and `@types/react-dom` (type definitions for React), `openapi-typescript`

**Infrastructure:** Docker, Docker Compose, PostgreSQL 16 image, GitHub Actions, `make`

`uvicorn`, `psycopg-pool` and `httpx` were approved by the user on 2026-12-13.

**Explicitly not used:** an ORM, `pydantic-settings` (config is read from `os.environ` into a frozen Pydantic model), `slowapi` (a rate limiter of about 40 lines is written by hand), Redux/Zustand/TanStack Query, `axios`, Celery/Redis, ESLint/Prettier/Vitest (unless approved later).

## 10. Known limitations (to be documented honestly)

- **Catalog visibility.** A sandbox role can read `pg_catalog`, so it can see the *names* of other sessions' schemas and tables. It cannot read their data or change them. A database per session would fix this, but it was rejected as too heavy (§2).
- **No true disk quota in PostgreSQL.** Storage is limited by the per-statement timeout, the per-statement and pre-commit size checks and the session cap, not by the database itself. `temp_file_limit` only covers temporary files.
- **In-memory rate limiting.** State is lost on restart and does not work across replicas. That is acceptable for a single-instance demo.
- **Rate-limit bucket cap.** The limiter holds at most `MAX_BUCKETS` = 50 000 buckets (`ratelimit.py`); the cap is a fallback. The per-/48 aggregate stops a single IPv6 /48 (65 536 /64s) from filling it, so filling it needs more than 50 000 separate IPv4 addresses or /48s (a botnet). New keys are then refused (429) without evicting anyone, since eviction would hand the attacker fresh tokens. Cap pruning backs off for 1 s, so a full limiter costs O(1) per request.

## 11. Definition of done (project level)

- [ ] Every MVP feature in §3.1 works end to end through `docker compose up`.
- [ ] Every scenario in §6.5 is an automated test, and all of them pass in CI.
- [ ] Every limit in §7 is enforced and has a test.
- [ ] Generated TypeScript types match the backend, and CI checks this.
- [ ] The public demo is deployed with TLS, and the README links to it.
- [ ] The README covers the architecture, the security model, the limitations and local setup.
