# ScholarLens: notes for AI coding agents

FastAPI backend (`api.py`, `routes/`, `server/`, `agents/`, `db/`, `utils/`) and a Next.js 16 frontend (`frontend/`) over Postgres with pgvector. Read `README.md` for the architecture and `CASE_STUDY.md` for what is measured and what is not.

## Rules the code and tests enforce (do not weaken them)

- **Every query is scoped to the caller.** A paper, claim, relationship or job belonging to another user is a 404, never a 403 and never data (`tests/test_isolation.py`). A scan with no paper ids scans nothing; it never widens to all papers.
- **One place calls the model.** Only `utils/llm.py` may call `messages.create`; agents call `llm.create(client, purpose=..., api_key=...)` (`test_only_the_metered_module_calls_the_model`). Every call is priced and logged to `llm_usage`. Calls on the server key stop at `SERVER_DAILY_BUDGET_USD`; `LLMBudgetExceeded` must propagate to the API (a 503), so re-raise it before any broad `except Exception`.
- **BYOK is decided by key identity.** The API passes the server's key explicitly when a user has none, so a passed key is not proof it is the user's own (`llm.is_byok`).
- **Code checks the model's quotes.** Extracted claims carry `source_quote`; `utils/quote_check.py` decides `quote_verified`. Claims with `quote_verified = False` never reach the judge (`scannable()`). Never let the model's own output mark a quote verified.
- **A judged pair is never judged twice.** Relationships are keyed by the sorted claim-id pair (`claim_lo`, `claim_hi`) and a rescan loads known pairs in one query (`test_rescanning_judges_no_pair_twice`). Reading results makes zero model calls (`test_reading_results_costs_no_llm_calls`).
- **Uploads never use the client's filename as a path.** Files are written under a generated name inside `UPLOAD_DIR`.
- **Relevance is a tier, not a percentage.** Do not show `(1 - distance) * 100`.
- **Schema changes** go in `Database._init_db` as `CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS`, add new tables to the RLS list and to `TABLES` in `tests/conftest.py`.

## Evals cost money

`eval/run_eval.py` and `eval/rerank_eval.py` call paid APIs. Never run them without the owner asking; `--dry-run` is free. The 30 original judge pairs are in-sample (`tuned_on`); quote held-out numbers, and gate changes with `eval/gates.py`.

## Commands

```bash
# test database (once)
docker run -d --name scholarlens-test-db -p 55432:5432 -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=scholarlens_test pgvector/pgvector:pg16
pytest tests -q                 # real Postgres, fake Anthropic/Voyage: free and offline
ruff check .
python eval/run_eval.py --split heldout --dry-run   # list held-out pairs, no calls
cd frontend && npm run lint && npx tsc --noEmit && npm run build
```

Tests must not need network or real keys: `tests/fakes.py` answers every agent prompt. When a prompt's expected shape changes, update the fake in the same change.
