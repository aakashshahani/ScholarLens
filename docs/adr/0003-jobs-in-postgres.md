# ADR 3: Keep background jobs in Postgres

**Status:** accepted, December 2026. Replaces [ADR 1](0001-start-jobs-atomically.md).

## Context

Jobs lived in the API process's memory. A deploy or a restart lost every running job and every finished result not yet collected, and the browser polled an id that no longer existed. It was also correct for one process only.

## Decision

A `background_jobs` table. A partial unique index allows one running job per user and endpoint, so the database decides which of several identical requests starts the job, whichever process they reach. The process running a job writes a heartbeat every 20 seconds. A job without one for 90 seconds is marked failed with a message saying the server restarted, and the user can start again. A job running for two hours is failed too. Results are kept for an hour.

## Alternatives

- **A queue with separate workers (Celery, RQ).** It could also resume a job, but needs a broker and a second service on a small host. The work here is a few jobs at a time.
- **Restarting a lost job automatically.** It would spend money again without the user asking. Finished verdicts are cached, so a scan started again pays only for what is missing.

## Consequences

- A restart still ends a running job, but the user is told within 90 seconds.
- A free action used on a job that is then lost is not given back.
- Rate limits and the answer cache are still in memory, per process.
