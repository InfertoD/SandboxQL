"""Turn a PostgreSQL error into the SqlError shown to the user (SPEC.md §5.2, §5.3)."""

from typing import Literal

import psycopg

from app.models import SqlError
from app.offsets import utf16_offset
from app.validation import Statement

type Category = Literal[
    "constraint", "syntax", "undefined_object", "data", "permission", "timeout", "limit", "other"
]
type ConstraintType = Literal["not_null", "foreign_key", "unique", "check", "exclusion"]

CONSTRAINT_TYPES: dict[str, ConstraintType] = {
    "23502": "not_null",
    "23503": "foreign_key",
    "23505": "unique",
    "23514": "check",
    "23P01": "exclusion",
}
CATEGORIES: dict[str, Category] = {
    **dict.fromkeys(CONSTRAINT_TYPES, "constraint"),
    "42601": "syntax",
    "42P01": "undefined_object",  # table
    "42703": "undefined_object",  # column
    "42704": "undefined_object",  # type, constraint, ...
    "42883": "undefined_object",  # function or operator
    "42501": "permission",
    "57014": "timeout",
}
# The first two characters of an SQLSTATE are its class. Used for codes not listed above.
CLASS_CATEGORIES: dict[str, Category] = {
    "22": "data",
    "53": "limit",  # insufficient resources
    "54": "limit",  # program limit exceeded
}

# PostgreSQL quotes values in full, so error text can be megabytes long. Same as the cell limit.
MAX_ERROR_TEXT_CHARS = 1000


def from_psycopg(exc: psycopg.Error, statement: Statement | None) -> SqlError:
    """Describe `exc`. `statement` is the one that failed, or None if the COMMIT did.
    The executor adds its index and range, as it does for every kind of error."""
    sqlstate = exc.sqlstate or ""  # it is None for errors not sent by the server
    return SqlError(
        category=CATEGORIES.get(sqlstate) or CLASS_CATEGORIES.get(sqlstate[:2], "other"),
        constraint_type=CONSTRAINT_TYPES.get(sqlstate),
        sqlstate=exc.sqlstate,
        message=(exc.diag.message_primary or str(exc))[:MAX_ERROR_TEXT_CHARS],
        detail=_shorten(exc.diag.message_detail),
        hint=_shorten(exc.diag.message_hint),
        # Names are never cut, since the UI looks them up in the schema tree.
        # `diag.schema_name` is left out on purpose: sandbox schema names are internal.
        table_name=exc.diag.table_name,
        column_name=exc.diag.column_name,
        constraint_name=exc.diag.constraint_name,
        position=_position(exc, statement),
    )


def _shorten(text: str | None) -> str | None:
    return text[:MAX_ERROR_TEXT_CHARS] if text else text


def _position(exc: psycopg.Error, statement: Statement | None) -> int | None:
    """Where the mistake is in the whole submitted text, in UTF-16 units. PostgreSQL counts
    characters from 1 and only knows the one statement it was sent."""
    if statement is None or exc.diag.statement_position is None:
        return None
    index = int(exc.diag.statement_position) - 1
    return statement.range.start + utf16_offset(statement.text, index)
