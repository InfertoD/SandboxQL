"""Split user SQL into statements and refuse what a sandbox may not run (SPEC.md §4, §6.3).

This uses PostgreSQL's own parser and needs no database. It is one layer, not the whole defence:
role privileges, timeouts and quotas must hold even if something slips through.
"""

import re
from dataclasses import dataclass

from pglast import ast, parse_sql
from pglast.enums import ObjectType
from pglast.parser import ParseError, scan
from pglast.visitors import Ancestor, Visitor

from app.config import Settings
from app.models import SqlError, TextRange
from app.offsets import utf16_offset

OBJECT_LABELS = {
    ObjectType.OBJECT_TABLE: "TABLE",
    ObjectType.OBJECT_VIEW: "VIEW",
    ObjectType.OBJECT_MATVIEW: "MATERIALIZED VIEW",
    ObjectType.OBJECT_INDEX: "INDEX",
    ObjectType.OBJECT_SEQUENCE: "SEQUENCE",
    ObjectType.OBJECT_TYPE: "TYPE",
}
TABLE_PARTS = {ObjectType.OBJECT_COLUMN, ObjectType.OBJECT_TABCONSTRAINT}

SIMPLE_STATEMENTS: dict[type[ast.Node], str] = {
    ast.CreateStmt: "CREATE TABLE",
    ast.IndexStmt: "CREATE INDEX",
    ast.ViewStmt: "CREATE VIEW",
    ast.CreateSeqStmt: "CREATE SEQUENCE",
    ast.AlterSeqStmt: "ALTER SEQUENCE",
    ast.CreateEnumStmt: "CREATE TYPE",
    ast.CommentStmt: "COMMENT",
    ast.TruncateStmt: "TRUNCATE TABLE",
    ast.InsertStmt: "INSERT",
    ast.UpdateStmt: "UPDATE",
    ast.DeleteStmt: "DELETE",
    ast.SelectStmt: "SELECT",
}

# Every statement type that may run (SPEC §6.3). The ones not in SIMPLE_STATEMENTS are checked
# further in _allowed_label. A new type must be added here, and classified in SCHEMA_EFFECT in
# tests/test_api_schema.py.
ALLOWED_STATEMENT_TYPES: frozenset[type[ast.Node]] = frozenset(SIMPLE_STATEMENTS) | {
    ast.ExplainStmt,
    ast.CreateTableAsStmt,
    ast.AlterTableStmt,
    ast.DropStmt,
    ast.RenameStmt,
}

# Statements that never change the schema tree. Sequences and comments are DDL, but the tree
# shows neither, so a refresh would return the same tree.
DATA_ONLY_STATEMENTS = (
    ast.InsertStmt,
    ast.UpdateStmt,
    ast.DeleteStmt,
    ast.TruncateStmt,
    ast.CreateSeqStmt,
    ast.AlterSeqStmt,
    ast.CommentStmt,
)

DENIED_FUNCTION = re.compile(
    r"""
    set_config | current_setting          # would loosen or reveal limits
    | pg_sleep.* | pg_(try_)?advisory.*   # hold resources shared by all sandboxes
    | pg_notify                           # NOTIFY is forbidden too
    | pg_terminate_backend | pg_cancel_backend | pg_reload_conf
    | pg_read.* | pg_ls_.* | lo_.* | dblink.*
    | query_to_xml.* | cursor_to_xml.* | ts_stat | ts_rewrite   # run SQL passed as a string
    """,
    re.VERBOSE,
)

# The parser is C code and stops at NUL, so anything after it would go unchecked.
# Lone surrogates cannot be encoded as UTF-8 at all.
INVALID_CHARACTER = re.compile("[\x00\ud800-\udfff]")
NON_ASCII = re.compile(r"[^\x00-\x7f]")
COMMENT_TOKENS = {"SQL_COMMENT", "C_COMMENT"}


class SqlRejected(Exception):
    """The SQL was refused before reaching the database."""

    def __init__(self, error: SqlError) -> None:
        super().__init__(error.message)
        self.error = error


@dataclass(frozen=True, slots=True)
class Statement:
    index: int
    text: str
    range: TextRange
    statement_type: str
    returns_rows: bool
    changes_schema: bool  # whether committing it can change the schema tree


def prepare(sql: str, settings: Settings) -> list[Statement]:
    """Split and validate `sql`. Raises SqlRejected if any part of it may not run."""
    if invalid := INVALID_CHARACTER.search(sql):
        raise SqlRejected(
            SqlError(
                category="syntax",
                message="The SQL contains a character PostgreSQL cannot store.",
                position=utf16_offset(sql, invalid.start()),
            )
        )
    try:
        raw_statements = parse_sql(sql)
    except ParseError as exc:
        raise SqlRejected(_syntax_error(sql, exc)) from None

    tokens = [token for token in scan(sql) if token.name not in COMMENT_TOKENS]
    statements = []
    for index, raw in enumerate(raw_statements):
        # pglast's bounds include surrounding whitespace and comments; tighten to real tokens.
        stop = raw.stmt_location + raw.stmt_len if raw.stmt_len else len(sql)
        inside = [t for t in tokens if raw.stmt_location <= t.start < stop]
        start, end = inside[0].start, inside[-1].end + 1
        text = sql[start:end]
        text_range = TextRange(start=utf16_offset(sql, start), end=utf16_offset(sql, end))

        if index >= settings.max_statements_per_run:
            message = f"A run can have at most {settings.max_statements_per_run} statements."
            raise SqlRejected(
                SqlError(
                    category="limit",
                    message=message,
                    statement_index=index,
                    statement_range=text_range,
                )
            )
        label = _allowed_label(raw.stmt)
        if label is None or (denied := _denied_function(raw.stmt)):
            what = _leading_words(text) if label is None else f"{denied}()"
            raise SqlRejected(
                SqlError(
                    category="forbidden",
                    message=f"{what} is not allowed in the sandbox.",
                    statement_index=index,
                    statement_range=text_range,
                )
            )
        statements.append(
            Statement(
                index,
                text,
                text_range,
                label,
                _returns_rows(raw.stmt),
                _changes_schema(raw.stmt),
            )
        )
    return statements


def _syntax_error(sql: str, exc: ParseError) -> SqlError:
    """pglast misplaces the error after non-ASCII text (it converts an offset twice). Parsing a
    copy where each such character is one ASCII letter gives the same error, rightly placed."""
    position = None
    try:
        parse_sql(NON_ASCII.sub("z", sql))
    except ParseError as ascii_exc:
        index = ascii_exc.args[1] if len(ascii_exc.args) > 1 else None
        if isinstance(index, int) and index >= 0:
            position = utf16_offset(sql, index)
    return SqlError(
        category="syntax", sqlstate="42601", message=str(exc.args[0]), position=position
    )


def _allowed_label(node: ast.Node) -> str | None:
    """The statement's display name if it is on the allowlist, else None."""
    if type(node) not in ALLOWED_STATEMENT_TYPES:
        return None
    if label := SIMPLE_STATEMENTS.get(type(node)):
        return label
    match node:
        case ast.ExplainStmt():
            return "EXPLAIN" if _allowed_label(node.query) else None
        case ast.CreateTableAsStmt():
            kind = OBJECT_LABELS.get(node.objtype)
            return "CREATE TABLE AS" if kind == "TABLE" else f"CREATE {kind}" if kind else None
        case ast.AlterTableStmt():
            return _labelled("ALTER", node.objtype)
        case ast.DropStmt():
            return _labelled("DROP", node.removeType)
        case ast.RenameStmt():
            if node.renameType in TABLE_PARTS:
                return "ALTER TABLE"
            return _labelled("ALTER", node.renameType)
    return None


def _labelled(verb: str, object_type: ObjectType) -> str | None:
    label = OBJECT_LABELS.get(object_type)
    return f"{verb} {label}" if label else None


def _leading_words(text: str) -> str:
    words = re.match(r"\w+(\s+\w+)?", text)
    return words.group() if words else "This statement"


class _FunctionFinder(Visitor):  # type: ignore[misc]
    """Collects every function name used anywhere in a statement."""

    def __init__(self) -> None:
        self.names: list[str] = []

    def visit_FuncCall(self, _: Ancestor, node: ast.FuncCall) -> None:
        self.names.append(node.funcname[-1].sval)

    def visit_A_Indirection(self, _: Ancestor, node: ast.A_Indirection) -> None:
        # Attribute notation is a function call too: (1::float8).pg_sleep
        self.names.extend(i.sval for i in node.indirection if isinstance(i, ast.String))

    def visit_ColumnRef(self, _: Ancestor, node: ast.ColumnRef) -> None:
        # So is column notation: `x.pg_sleep` means pg_sleep(x) if x has no such column. A lone
        # name is never a call, so the first field is skipped. The last may be `*` (A_Star).
        self.names.extend(f.sval for f in node.fields[1:] if isinstance(f, ast.String))


def _denied_function(node: ast.Node) -> str | None:
    finder = _FunctionFinder()
    finder(node)
    return next((name for name in finder.names if DENIED_FUNCTION.fullmatch(name)), None)


def _returns_rows(node: ast.Node) -> bool:
    if isinstance(node, ast.ExplainStmt):
        return True
    if isinstance(node, ast.SelectStmt):
        return not _select_into(node)
    return bool(getattr(node, "returningList", None))


def _changes_schema(node: ast.Node) -> bool:
    match node:
        case ast.ExplainStmt():
            # Without ANALYZE the statement is only planned, never run.
            return _analyzes(node) and _changes_schema(node.query)
        case ast.SelectStmt():
            return _select_into(node)
        case ast.CreateTableAsStmt():
            # Not a materialized view. bool() only for mypy: pglast attributes are untyped (Any).
            return bool(node.objtype == ObjectType.OBJECT_TABLE)
    return not isinstance(node, DATA_ONLY_STATEMENTS)


def _analyzes(node: ast.ExplainStmt) -> bool:
    """Whether EXPLAIN runs the statement. The last ANALYZE option wins, as in PostgreSQL."""
    analyze = False
    for option in node.options or ():
        if option.defname == "analyze":
            match option.arg:
                case None:  # EXPLAIN ANALYZE, or (ANALYZE)
                    analyze = True
                case ast.Integer():
                    analyze = option.arg.ival != 0
                case ast.String():
                    analyze = option.arg.sval.lower() in {"true", "on"}
                case ast.Boolean():
                    analyze = bool(option.arg.boolval)
    return analyze


def _select_into(node: ast.SelectStmt) -> bool:
    # In `SELECT … INTO t UNION …` the INTO sits on the leftmost SELECT.
    while node.larg:
        node = node.larg
    return node.intoClause is not None
