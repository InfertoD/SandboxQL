"""A sandbox's tables and views as a SchemaTree, read from pg_catalog (SPEC.md §5.2, PLAN.md P4).

Runs on the admin pool, read-only, and only ever reads catalogs: no user SQL. Four flat queries
(relations, columns, constraints, indexes) are assembled in Python, keyed by relation OID.

- Everything is found by the schema's OID, never by casting a name: a sandbox may create its own
  `pg_class`, so catalog names are qualified with `pg_catalog.` as well.
- PostgreSQL prefixes names it cannot see on the search path with the schema, and index
  definitions always. The internal `sandbox_<key>` name is removed in Python.
- Reading index, CHECK and EXCLUDE definitions waits for another transaction's ACCESS EXCLUSIVE
  lock (e.g. an open ALTER TABLE). The wait is capped at 1 s; then SchemaBusy is raised, never a
  partial tree.
- The deparse functions read the latest catalog state, not the query's snapshot, so a table
  dropped during the read can raise "cache lookup failed". The whole read is retried once.
- At most `max_concurrent_introspections` reads run at once (`permits`, one semaphore per app), so
  reads waiting on locked tables cannot fill the admin pool and stall everyone else.
"""

import asyncio
from collections import defaultdict
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection, errors
from psycopg.rows import TupleRow

from app.config import Settings
from app.db import AdminPool, schema_name
from app.models import (
    ColumnInfo,
    ConstraintInfo,
    ConstraintKind,
    ForeignKeyTarget,
    IndexInfo,
    SchemaTree,
    TableInfo,
    TableKind,
)
from app.sessions import SessionNotFound

# Partitioned tables (p) are tables too.
RELATION_KINDS: dict[str, TableKind] = {"r": "table", "p": "table", "v": "view"}
CONSTRAINT_TYPES: dict[str, ConstraintKind] = {
    "p": "primary_key",
    "u": "unique",
    "f": "foreign_key",
    "c": "check",
    "x": "exclusion",
}

NAMESPACE = "SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = %s"

# Every query below lists only relations of the sandbox schema (`%(ns)s` is its OID).
IN_SANDBOX = "c.relnamespace = %(ns)s AND c.relkind IN ('r', 'p', 'v')"

RELATIONS: LiteralString = f"""
    SELECT c.oid, c.relname, c.relkind
    FROM pg_catalog.pg_class c
    WHERE {IN_SANDBOX}
"""

# A generated column's expression lives where defaults do, but it is not a default.
COLUMNS: LiteralString = f"""
    SELECT a.attrelid, a.attnum, a.attname,
           pg_catalog.format_type(a.atttypid, a.atttypmod),
           a.attnotnull,
           CASE WHEN a.attgenerated = '' THEN pg_catalog.pg_get_expr(d.adbin, d.adrelid) END,
           a.attidentity <> ''
    FROM pg_catalog.pg_attribute a
    JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
    LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE {IN_SANDBOX} AND a.attnum > 0 AND NOT a.attisdropped
"""

# An FK that references a partitioned table gets one hidden copy per partition, on the same
# table and with the same name; only the constraint the user declared is listed. A partition's
# own copy of its parent's primary key sits on another table, so it stays.
CONSTRAINTS: LiteralString = f"""
    SELECT con.conrelid, con.conname, con.contype, con.conkey, con.confrelid, con.confkey,
           pg_catalog.pg_get_constraintdef(con.oid)
    FROM pg_catalog.pg_constraint con
    JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
    WHERE {IN_SANDBOX} AND con.contype IN ('p', 'u', 'f', 'c', 'x')
      AND NOT EXISTS (
          SELECT FROM pg_catalog.pg_constraint parent
          WHERE parent.oid = con.conparentid AND parent.conrelid = con.conrelid
      )
"""

# Only these constraint types own their index: an FK's `conindid` is the referenced key's index.
INDEXES: LiteralString = f"""
    SELECT i.indrelid, ic.relname, pg_catalog.pg_get_indexdef(i.indexrelid),
           i.indisunique, i.indisprimary, con.conname
    FROM pg_catalog.pg_index i
    JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
    JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
    LEFT JOIN pg_catalog.pg_constraint con
           ON con.conindid = i.indexrelid AND con.conrelid = i.indrelid
          AND con.contype IN ('p', 'u', 'x')
    WHERE {IN_SANDBOX}
"""


class SchemaBusy(Exception):
    """The definitions are locked by another transaction (an open run), so they cannot be read
    right now. Retrying shortly is safe."""


async def load_schema(
    pool: AdminPool,
    settings: Settings,
    session_id: UUID,
    permits: asyncio.Semaphore,
    *,
    wait: bool,
) -> SchemaTree:
    """The sandbox's committed tables and views.

    Takes one of the app's `permits` first. With `wait=False`, raises SchemaBusy at once if none is
    free, without touching the pool. Also raises SchemaBusy if a lock held by another transaction
    does not clear within 1 s, and SessionNotFound if the schema does not exist.
    """
    if not wait and permits.locked():
        raise SchemaBusy
    # Nothing awaits between the check and taking the permit, so no other task can take it first.
    async with permits:
        try:
            async with pool.connection() as conn:
                return await _read_with_retry(conn, schema_name(settings, session_id))
        except errors.LockNotAvailable:
            raise SchemaBusy from None


async def _read_with_retry(conn: AsyncConnection[TupleRow], schema: str) -> SchemaTree:
    try:
        return await _read(conn, schema)
    except errors.InternalError_ as exc:
        if "cache lookup failed" not in str(exc):
            raise
    return await _read(conn, schema)  # a table was dropped during the read; once more


async def _read(conn: AsyncConnection[TupleRow], schema: str) -> SchemaTree:
    async with conn.transaction():
        await conn.execute("SET TRANSACTION READ ONLY")
        await conn.execute("SET LOCAL lock_timeout = '1s'")  # then SchemaBusy
        namespace = await (await conn.execute(NAMESPACE, (schema,))).fetchone()
        if namespace is None:
            raise SessionNotFound
        params = {"ns": namespace[0]}
        relations = await (await conn.execute(RELATIONS, params)).fetchall()
        columns = await (await conn.execute(COLUMNS, params)).fetchall()
        constraints = await (await conn.execute(CONSTRAINTS, params)).fetchall()
        indexes = await (await conn.execute(INDEXES, params)).fetchall()
    return _assemble(f"{schema}.", relations, columns, constraints, indexes)


def _assemble(
    prefix: str,
    relations: list[TupleRow],
    columns: list[TupleRow],
    constraints: list[TupleRow],
    indexes: list[TupleRow],
) -> SchemaTree:
    def unqualified(text: str) -> str:
        # The schema name is `sandbox_` plus hex, so PostgreSQL never quotes it.
        return text.replace(prefix, "")

    column_names: dict[tuple[int, int], str] = {}
    columns_of: defaultdict[int, list[ColumnInfo]] = defaultdict(list)
    for relid, attnum, name, data_type, not_null, default, is_identity in columns:
        column_names[relid, attnum] = name
        columns_of[relid].append(
            ColumnInfo(
                name=name,
                position=attnum,
                data_type=unqualified(data_type),
                nullable=not not_null,
                default=None if default is None else unqualified(default),
                is_identity=is_identity,
            )
        )

    def names(relid: int, attnums: list[int] | None) -> list[str]:
        return [column_names[relid, attnum] for attnum in attnums or []]

    table_names = {oid: name for oid, name, _ in relations}
    constraints_of: defaultdict[int, list[ConstraintInfo]] = defaultdict(list)
    for relid, name, contype, conkey, confrelid, confkey, definition in constraints:
        references = None
        if contype == "f":
            references = ForeignKeyTarget(
                table=table_names[confrelid], columns=names(confrelid, confkey)
            )
        constraints_of[relid].append(
            ConstraintInfo(
                name=name,
                type=CONSTRAINT_TYPES[contype],
                columns=names(relid, conkey),
                definition=unqualified(definition),
                references=references,
            )
        )

    indexes_of: defaultdict[int, list[IndexInfo]] = defaultdict(list)
    for relid, name, definition, is_unique, is_primary, constraint_name in indexes:
        indexes_of[relid].append(
            IndexInfo(
                name=name,
                definition=unqualified(definition),
                is_unique=is_unique,
                is_primary=is_primary,
                constraint_name=constraint_name,
            )
        )

    tables = [
        TableInfo(
            name=name,
            kind=RELATION_KINDS[relkind],
            columns=sorted(columns_of[oid], key=lambda c: c.position),
            constraints=sorted(constraints_of[oid], key=lambda c: c.name),
            indexes=sorted(indexes_of[oid], key=lambda i: i.name),
        )
        for oid, name, relkind in relations
    ]
    # Python compares strings by code point: the same order on every server, whatever its locale.
    return SchemaTree(tables=sorted(tables, key=lambda t: t.name))
