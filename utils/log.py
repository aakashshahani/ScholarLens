"""Server logs: one line per event, each carrying the id of the request it came from.

    2026-12-22 14:03:07 WARNING [3f9c1a72b0de] agents.paper_import: arXiv search failed: ...

The id goes back to the browser in X-Request-ID, and into the message of a 500, so a report
from a user leads to the exact lines. Never log an email address, a key, a password, paper
text or a prompt: name a user by id.
"""

import logging
import sys
from contextvars import ContextVar

request_id: ContextVar[str] = ContextVar("request_id", default="-")


class _AddRequestId(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get()
        return True


def configure() -> None:
    """Send every logger to stdout in the format above. Safe to call twice."""
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_AddRequestId())
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # These log every outgoing call at INFO, with the full address.
    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "urllib3", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # api.py logs requests by route instead: uvicorn's own line would write a shared report's
    # secret link, and every health check, into the logs.
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
