"""Pydantic API models: the single source of truth for the frontend's generated TypeScript types.
Field names and shapes follow SPEC.md §5.2."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class ApiError(BaseModel):
    """Error shape for HTTP-level failures (not SQL errors, which are part of a 200 response)."""

    code: str
    message: str


class HealthResponse(BaseModel):
    status: Literal["ok"]


class SessionInfo(BaseModel):
    session_id: UUID
    created_at: datetime
    expires_at: datetime


# ---------------------------------------------------------------- schema tree

# Plain assignments, like Category below: a `type` alias would become an OpenAPI schema of its own.
TableKind = Literal["table", "view"]
ConstraintKind = Literal["primary_key", "unique", "foreign_key", "check", "exclusion"]


class ColumnInfo(BaseModel):
    name: str
    position: int
    data_type: str
    nullable: bool
    default: str | None
    is_identity: bool


class ForeignKeyTarget(BaseModel):
    table: str
    columns: list[str]


class ConstraintInfo(BaseModel):
    name: str
    type: ConstraintKind
    columns: list[str]
    definition: str
    references: ForeignKeyTarget | None


class IndexInfo(BaseModel):
    name: str
    definition: str
    is_unique: bool
    is_primary: bool
    constraint_name: str | None


class TableInfo(BaseModel):
    name: str
    kind: TableKind
    columns: list[ColumnInfo]
    constraints: list[ConstraintInfo]
    indexes: list[IndexInfo]


class SchemaTree(BaseModel):
    tables: list[TableInfo]


# ---------------------------------------------------------------- execution


class ExecuteRequest(BaseModel):
    sql: str


class TextRange(BaseModel):
    """Half-open range in UTF-16 code units, the unit CodeMirror uses."""

    start: int
    end: int


class ResultColumn(BaseModel):
    name: str
    type_name: str


# bool comes first so that `true` is never read as the integer 1.
type CellValue = bool | int | float | str | None


class StatementResult(BaseModel):
    index: int
    range: TextRange
    statement_type: str
    status: Literal["ok", "error", "rolled_back"]
    command_tag: str | None = None
    columns: list[ResultColumn] = []
    rows: list[list[CellValue]] = []
    row_count: int | None = None
    truncated: bool = False
    duration_ms: float


# Plain assignments: a `type` alias would become a schema of its own in OpenAPI.
Category = Literal[
    "constraint",
    "syntax",
    "undefined_object",
    "data",
    "permission",
    "forbidden",
    "timeout",
    "limit",
    "other",
]
ConstraintType = Literal["not_null", "foreign_key", "unique", "check", "exclusion"]


class SqlError(BaseModel):
    """Why a run failed. Part of a 200 response: SQL errors are not HTTP errors."""

    category: Category
    constraint_type: ConstraintType | None = None
    sqlstate: str | None = None
    message: str
    detail: str | None = None
    hint: str | None = None
    table_name: str | None = None
    column_name: str | None = None
    constraint_name: str | None = None
    statement_index: int | None = None
    statement_range: TextRange | None = None
    position: int | None = None


class ExecuteResponse(BaseModel):
    results: list[StatementResult]
    error: SqlError | None
    committed: bool
    # Named `schema` in JSON; that name is taken by a BaseModel method in Python.
    schema_tree: SchemaTree | None = Field(default=None, alias="schema")
    # True when committed statements changed the structure but the tree could not be loaded:
    # `schema` is then null and the client must call GET /schema.
    schema_stale: bool = False
    duration_ms: float
