"""Refuse request bodies over MAX_BODY_BYTES with 413 before anything parses them (SPEC.md §6.5).

A pure ASGI middleware, added last so it runs first: a too-large body is refused even when the
client is also over its rate limit.
"""

from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.models import ApiError

MESSAGE = "The request body is too large."


class BodyLimit:
    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.max_bytes:
            # Answered without reading a byte of the body.
            error = ApiError(code="payload_too_large", message=MESSAGE)
            await JSONResponse(error.model_dump(), status_code=413)(scope, receive, send)
            return

        received = 0

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    # Starlette's HTTPException reaches the API's error handler; FastAPI's body
                    # parser would turn any other exception into a 400.
                    raise HTTPException(413, MESSAGE)
            return message

        await self.app(scope, counting_receive, send)
