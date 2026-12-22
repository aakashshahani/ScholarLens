# ADR 2: The shared key's budget fails closed

**Status:** accepted, December 2026

## Context

The daily cap is the only limit on the shared Claude key. When the spending ledger could not be read, spend was taken as zero and calls went ahead. The check also ran before each call without holding any budget, so parallel calls could all pass it.

## Decision

- If the ledger cannot be read, calls on the shared key are refused with a 503. Users with their own key are not affected.
- Each call reserves its worst-case cost before it starts and releases it when it ends. Reading the spend and reserving happen under one lock.
- If a finished call cannot be logged, its cost is kept in memory and still counts for that day.

## Alternatives

- **Stay open when the ledger is down.** Better availability, but spending has no limit exactly when nobody can see it.
- **Rely on the provider's own spending limit.** Worth setting as well, but it does not tell users why a call failed.

## Consequences

- A database fault stops AI features for users without their own key. Most of those features need the database anyway.
- Near the cap, a call can be refused although it would have fitted, because the reservation assumes the longest possible answer.
- Reservations are per process, so several workers can together pass the cap by what they have in flight.
