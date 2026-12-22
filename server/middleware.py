"""Request size limits and clean 500s, as plain ASGI middleware."""

import logging

from fastapi.responses import JSONResponse

from config import settings
from utils.log import request_id

log = logging.getLogger(__name__)


class _BodyTooLarge(Exception):
    """Raised into the app when a body passes the cap, to stop it reading."""


class ServerErrors:
    """A crash answers 500 with a clean message and the request's id, and logs the traceback.

    Innermost on purpose. An `exception_handler(Exception)` runs outside CORS, so the browser
    hides its answer and the person sees "failed to fetch" instead of the message."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        started = False

        async def watched_send(message):
            nonlocal started
            started = True
            await send(message)

        try:
            await self.app(scope, receive, watched_send)
        except _BodyTooLarge:
            raise
        except Exception:
            if scope["type"] != "http" or started:
                raise
            log.exception("unhandled error in %s %s", scope["method"], route_of(scope))
            await JSONResponse(status_code=500, content={
                "detail": "Something went wrong on the server. If it keeps happening, report it "
                          f"with this code: {request_id.get()}"})(scope, receive, send)


def route_of(scope) -> str:
    """The route's pattern, not the address: an address can hold a shared report's secret."""
    return getattr(scope.get("route"), "path", None) or "(no such route)"


# Request body caps, checked on Content-Length before Starlette spools a
# multipart body to disk, and counted as the bytes arrive (a chunked request
# declares no length). Uploads get their file cap (25 MB by default, 20 of
# them for a batch) plus room for multipart framing; everything else is JSON.
MAX_BATCH_FILES = 20
_MULTIPART_OVERHEAD = 1024 * 1024
MAX_JSON_BODY = 5 * 1024 * 1024


def body_limit(path: str) -> int:
    if path == "/api/papers/upload":
        return settings.max_upload_bytes + _MULTIPART_OVERHEAD
    if path == "/api/papers/upload-batch":
        return MAX_BATCH_FILES * settings.max_upload_bytes + _MULTIPART_OVERHEAD
    return MAX_JSON_BODY


class BodySizeLimit:
    """413 for a body over the path's cap, by its declared Content-Length or, if
    that is missing or wrong, by the bytes received. Pure ASGI, added inside
    CORS so the browser can read the 413."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # No id or search contains a NUL character, and the database refuses one.
        if "\x00" in scope.get("path", "") or b"%00" in scope.get("query_string", b""):
            await JSONResponse(status_code=400, content={"detail": "Invalid character in the address."})(
                scope, receive, send)
            return
        limit = body_limit(scope.get("path", ""))
        refusal = JSONResponse(status_code=413, content={
            "detail": f"Request body too large (limit {limit // (1024 * 1024)} MB)."})
        declared = dict(scope.get("headers") or []).get(b"content-length")
        try:
            too_big = declared is not None and int(declared) > limit
        except ValueError:
            too_big = True
        if too_big:
            await refusal(scope, receive, send)
            return

        received = 0
        exceeded = started = False

        async def counted_receive():
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message):
            nonlocal started
            # The framework turns our exception into its own 400; hold that back.
            if exceeded and not started:
                return
            started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded and not started:
            await refusal(scope, receive, send)
