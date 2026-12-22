# ADR 1: Look for a running job and start one under one lock

**Status:** replaced by [ADR 3](0003-jobs-in-postgres.md), December 2026

## Context

Scans, answers and hypotheses run as background jobs that cost money. A repeated request should attach to the job already running. The check and the creation each took the job lock, but separately, with two database calls between them. Eight identical requests sent together started eight jobs.

## Decision

`_start_job` does both under one lock and tells the caller whether it created the job. Only the creator resolves the API key, is charged a free action and schedules work. That preparation runs outside the lock, because it uses the database. If it fails, the job is settled as failed.

## Alternatives

- **Hold the lock during preparation.** Simpler, but one slow database call would block every user's job requests.
- **A jobs table with a unique key per running request.** Better: it would also survive restarts and work with several workers. It is a larger change and the likely next step.

## Consequences

- Correct for one process only. Two workers could still start one job each.
- A second request that attaches while preparation fails sees the failure when it polls.
