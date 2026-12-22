"""Background jobs, kept in Postgres so they outlive the process that runs them.

A job is a row: started by one request, polled by others, settled once. The database, not
a lock in this process, decides that a user has at most one running job per feature: a
partial unique index on (user_id, endpoint) WHERE status = 'running'.

The worker running a job refreshes its heartbeat. A running job without a recent one has
lost its worker (a deploy, a crash), and is reported as failed the next time anyone looks.
It is not run again by itself: the work costs money, so asking again is the user's choice.
"""

import json
import logging
import threading
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager

from fastapi.encoders import jsonable_encoder

log = logging.getLogger(__name__)

HEARTBEAT_S = 20
LOST_AFTER_S = 90            # several missed heartbeats, so a slow database isn't a lost worker
RUNNING_LIMIT_S = 2 * 3600   # a hung job stops being kept alive after this
RESULT_TTL_S = 3600          # finished jobs: long enough for any poller

LOST = "The server restarted while this was running. Please try again."

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS background_jobs (
           id            TEXT PRIMARY KEY,
           user_id       TEXT NOT NULL,
           endpoint      TEXT NOT NULL,
           fingerprint   TEXT,
           status        TEXT NOT NULL CHECK (status IN ('running', 'done', 'error')),
           result        TEXT,  -- JSON as text: jsonb refuses the NUL characters some PDFs contain
           error         TEXT,
           created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
           heartbeat_at  TIMESTAMPTZ NOT NULL DEFAULT now()
       )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_background_jobs_one_running
           ON background_jobs (user_id, endpoint) WHERE status = 'running'""",
    "CREATE INDEX IF NOT EXISTS idx_background_jobs_created ON background_jobs (created_at)",
]

_STALE = f"status = 'running' AND heartbeat_at < now() - interval '{LOST_AFTER_S} seconds'"


class DifferentRequestRunning(Exception):
    """The user already has a job of this kind running, for another request."""


class JobStore:
    def __init__(self, cursor: Callable[[], AbstractContextManager]):
        """`cursor` opens one transaction and yields a dict cursor (Database._cursor)."""
        self._cursor = cursor
        self._mine: set[str] = set()   # running jobs this process has to keep alive
        self._lock = threading.Lock()
        self._beating = False

    def start(self, user_id: str, endpoint: str, fingerprint: str | None = None) -> tuple[str, bool]:
        """Attach to the user's running job for this request, or register a new one.
        Returns (job_id, created). Only the caller that created it may do the work."""
        for _ in range(5):
            with self._cursor() as cur:
                cur.execute(f"UPDATE background_jobs SET status = 'error', error = %s "
                            f"WHERE user_id = %s AND endpoint = %s AND {_STALE}", (LOST, user_id, endpoint))
                cur.execute("INSERT INTO background_jobs (id, user_id, endpoint, fingerprint, status) "
                            "VALUES (%s, %s, %s, %s, 'running') "
                            "ON CONFLICT (user_id, endpoint) WHERE status = 'running' DO NOTHING RETURNING id",
                            (str(uuid.uuid4()), user_id, endpoint, fingerprint))
                created = cur.fetchone()
                if not created:
                    cur.execute("SELECT id, fingerprint FROM background_jobs "
                                "WHERE user_id = %s AND endpoint = %s AND status = 'running'", (user_id, endpoint))
                    running = cur.fetchone()
            if created:
                self._keep_alive(created["id"])
                return created["id"], True
            if running:
                if running["fingerprint"] != fingerprint:
                    raise DifferentRequestRunning
                return running["id"], False
            # it finished between the two statements: try again
        raise RuntimeError(f"could not start a {endpoint} job")

    def add_finished(self, user_id: str, endpoint: str, result) -> str:
        """A job that is done already (a cached answer), so callers can always poll."""
        job_id = str(uuid.uuid4())
        with self._cursor() as cur:
            cur.execute("INSERT INTO background_jobs (id, user_id, endpoint, status, result) "
                        "VALUES (%s, %s, %s, 'done', %s)", (job_id, user_id, endpoint, _dump(result)))
        return job_id

    def settle(self, job_id: str, status: str, *, result=None, error: str | None = None) -> None:
        """Record how a job ended. If the write fails the heartbeat has stopped all the
        same, so pollers see a failure rather than waiting forever."""
        with self._lock:
            self._mine.discard(job_id)
        try:
            payload = _dump(result) if status == "done" else None
            with self._cursor() as cur:
                cur.execute("UPDATE background_jobs SET status = %s, result = %s, error = %s WHERE id = %s",
                            (status, payload, error, job_id))
        except Exception as e:
            log.warning(f"[job {job_id}] could not record '{status}': {type(e).__name__}: {e}")

    def get(self, job_id: str, user_id: str) -> dict | None:
        """The user's own job, or None."""
        with self._cursor() as cur:
            cur.execute(f"UPDATE background_jobs SET status = 'error', error = %s WHERE id = %s AND {_STALE}",
                        (LOST, job_id))
            cur.execute("SELECT id, endpoint, status, result, error FROM background_jobs "
                        "WHERE id = %s AND user_id = %s", (job_id, user_id))
            row = cur.fetchone()
        if row is None:
            return None
        return {**row, "result": json.loads(row["result"]) if row["result"] else None}

    def any_running(self, user_id: str) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM background_jobs WHERE user_id = %s AND status = 'running' "
                        f"AND NOT ({_STALE}) LIMIT 1", (user_id,))
            return cur.fetchone() is not None

    def purge(self) -> int:
        """Delete jobs nobody can still be waiting for."""
        with self._cursor() as cur:
            cur.execute(f"DELETE FROM background_jobs WHERE created_at < now() - interval '{RESULT_TTL_S} seconds' "
                        f"AND (status <> 'running' OR heartbeat_at < now() - interval '{RESULT_TTL_S} seconds')")
            return cur.rowcount

    # ── Heartbeat ────────────────────────────────────────────

    def beat(self) -> None:
        """Mark this process's running jobs as alive, except any that has run too long."""
        with self._lock:
            mine = list(self._mine)
        if not mine:
            return
        with self._cursor() as cur:
            cur.execute("UPDATE background_jobs SET heartbeat_at = now() WHERE id = ANY(%s) AND status = 'running' "
                        f"AND created_at > now() - interval '{RUNNING_LIMIT_S} seconds'", (mine,))

    def _keep_alive(self, job_id: str) -> None:
        with self._lock:
            self._mine.add(job_id)
            if self._beating:
                return
            self._beating = True
        threading.Thread(target=self._beat_forever, name="job-heartbeat", daemon=True).start()

    def _beat_forever(self) -> None:
        pause = threading.Event()
        while not pause.wait(HEARTBEAT_S):
            try:
                self.beat()
            except Exception as e:
                log.warning(f"[jobs] heartbeat failed: {type(e).__name__}: {e}")


def _dump(result) -> str:
    return json.dumps(jsonable_encoder(result))
