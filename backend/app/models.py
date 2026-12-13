"""Pydantic API models: the single source of truth for the frontend's generated TypeScript types."""

from typing import Literal

from pydantic import BaseModel


class ApiError(BaseModel):
    """Error shape for HTTP-level failures (not SQL errors, which are part of a 200 response)."""

    code: str
    message: str


class HealthResponse(BaseModel):
    status: Literal["ok"]
