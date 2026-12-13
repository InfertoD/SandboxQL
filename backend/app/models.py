"""Pydantic API models: the single source of truth for the frontend's generated TypeScript types.
Field names and shapes follow SPEC.md §5.2."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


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
    type: Literal["primary_key", "unique", "foreign_key", "check", "exclusion"]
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
    kind: Literal["table", "view"]
    columns: list[ColumnInfo]
    constraints: list[ConstraintInfo]
    indexes: list[IndexInfo]


class SchemaTree(BaseModel):
    tables: list[TableInfo]
