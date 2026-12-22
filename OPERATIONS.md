# Running ScholarLens

| Part | Host | Deploys |
|---|---|---|
| Site (`frontend/`) | Vercel, Hobby | on push to `main` |
| API (`api.py`, `routes/`, `server/`) | Render, free web service | on push to `main` |
| Database | Supabase, free Postgres with pgvector | the API adds missing tables and columns when it starts |

## Settings

`.env.example` lists every variable. Production needs `DATABASE_URL`, `ANTHROPIC_API_KEY`,
`VOYAGE_API_KEY`, `FERNET_KEY`, `FRONTEND_ORIGIN`, `COOKIE_SECURE=true` and
`COOKIE_SAMESITE=none` on Render, and `NEXT_PUBLIC_API_URL` on Vercel. `render.yaml` records the
rest. Use the Supabase **session** pooler address (port 5432). The API keeps at most 10 connections.

`FERNET_KEY` can't be replaced: people's own API keys are stored encrypted with it. Keep a copy
outside Render.

## Local development

```bash
docker compose -f docker-compose.dev.yml up -d   # a local database
cp .env.example .env                             # already points at it
```

Don't put the production address in `.env`. The server warns at start if you do.

## Deploy

1. Push to `main`. Render and Vercel both build it.
2. Check what is running, and that it works:

```bash
python -m jobs.smoke https://scholarlens-dbih.onrender.com --site https://scholarlens-research.vercel.app --commit $(git rev-parse HEAD)
```

`--account` also signs up, writes, reads, exports and deletes a throwaway account. Nothing in this
check can cost money.

Schema changes only ever add. The previous version keeps working with the new columns, so a
rollback needs no database step.

## Roll back

- **API:** Render > the service > Deploys > Rollback. This turns automatic deploys off, so turn them
  back on after the fix.
- **Site:** Vercel > Deployments > Instant Rollback. Hobby can only go back one deployment.
- **Or** `git revert` and push, which moves both.

## Back up

Supabase's free plan keeps no backups. `pg_dump` runs in Docker and only reads:

```bash
python -m jobs.backup dump                     # backups/scholarlens-<time>.dump, ignored by git
python -m jobs.backup restore FILE --into URL  # into an empty database only
```

The dump holds emails, password hashes and papers, so keep it private. Use `--to` if this folder syncs to a
cloud drive. To recover: create a new
Supabase project, restore into it, then change `DATABASE_URL` on Render.

## Is it up?

| Address | Meaning |
|---|---|
| `/health` | The process runs. Render's probe: a failure restarts the service. |
| `/api/ready` | The database answers too. 503 if not. Shows the running commit and whether AI is paused. |

Every answer has an `X-Request-ID`, and a 500 shows it to the person. Search Render's logs for that
code to find the request and its traceback. Logs name people by id, never by email.

## When something is wrong

| Symptom | Likely cause |
|---|---|
| First load takes about a minute | The free server was asleep. |
| `/api/ready` is 503 | Supabase pauses a free project after a week without activity: open its dashboard and restore it. |
| "New AI analysis is paused" | `SERVER_PAID_APIS` isn't `on`. That is deliberate. |
| "The shared AI budget for today is used up" | `SERVER_DAILY_BUDGET_USD` was reached. It resets at 00:00 UTC. |
| No digest emails | Render's free plan blocks port 587. The Settings page says so. A paid Render plan, or running `python -m jobs.run_monitor` on a host that allows mail, fixes it. |
| The site loads but nobody can sign in or save | `FRONTEND_ORIGIN` doesn't match the site's address. |

## Limits

One API instance: rate limits and caches live in its memory. More than one needs
`RATE_LIMIT_STORAGE_URI` (Redis). 512 MB of memory, 500 MB of database.
