"""The one place a Claude call is made: every call is priced and logged.

Each agent used to call `client.messages.create` itself, so nothing knew what
a scan or an upload actually cost. Now every call goes through `create()`,
which:

  * refuses a call on the SERVER key once today's server spend reaches
    SERVER_DAILY_BUDGET_USD (BYOK calls are the user's own money: logged,
    never capped);
  * reads `response.usage` and prices it from PRICES_PER_MTOK;
  * appends one row to the `llm_usage` table (purpose, model, key source,
    tokens, dollars, success) and adds it to an in-process tally that the
    eval scripts print.

Logging never breaks a call: if the ledger write fails the response is still
returned. A response with no usage (the test fakes) is logged at $0.
"""

import os
import threading
from dataclasses import dataclass

# USD per million tokens: (input, output). Checked against Anthropic's
# published API prices on 2026-12-17. Matched by prefix, so dated ids such
# as claude-haiku-4-5-20251001 resolve to their family.
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-5-5": (4.00, 20.00),
}
# Prompt-cache multipliers on the input price (5-minute cache writes).
CACHE_WRITE_MULT = 1.25
CACHE_READ_MULT = 0.10

# An unknown model is priced at the most expensive entry rather than $0, so a
# new model can only make the ledger over-report, never hide spend.
_FALLBACK_PRICE = max(PRICES_PER_MTOK.values())


class LLMBudgetExceeded(RuntimeError):
    """Today's server-key spend has reached SERVER_DAILY_BUDGET_USD."""


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0


def price_for(model: str) -> tuple[float, float]:
    for prefix, price in PRICES_PER_MTOK.items():
        if model.startswith(prefix):
            return price
    return _FALLBACK_PRICE


def cost_usd(model: str, usage: Usage) -> float:
    inp, out = price_for(model)
    total = (
        usage.input_tokens * inp
        + usage.cache_write_tokens * inp * CACHE_WRITE_MULT
        + usage.cache_read_tokens * inp * CACHE_READ_MULT
        + usage.output_tokens * out
    )
    return total / 1_000_000


def usage_of(response) -> Usage:
    u = getattr(response, "usage", None)
    if u is None:
        return Usage()
    return Usage(
        input_tokens=getattr(u, "input_tokens", 0) or 0,
        output_tokens=getattr(u, "output_tokens", 0) or 0,
        cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
        cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
    )


def daily_budget_usd() -> float:
    try:
        return float(os.getenv("SERVER_DAILY_BUDGET_USD", "0.50"))
    except ValueError:
        return 0.50


# ── In-process tally (what this process has spent; read by the eval scripts) ──

_tally_lock = threading.Lock()
_tally = {"calls": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0}


def session_tally() -> dict:
    with _tally_lock:
        return dict(_tally)


def reset_session_tally() -> None:
    with _tally_lock:
        _tally.update(calls=0, cost_usd=0.0, input_tokens=0, output_tokens=0)


def _add_to_tally(usage: Usage, cost: float) -> None:
    with _tally_lock:
        _tally["calls"] += 1
        _tally["cost_usd"] += cost
        _tally["input_tokens"] += usage.input_tokens
        _tally["output_tokens"] += usage.output_tokens


# ── Ledger ───────────────────────────────────────────────────

_db = None


def _ledger():
    """The Database, built lazily: importing this module must not open a pool."""
    global _db
    if _db is None:
        from db import Database
        _db = Database()
    return _db


def is_byok(api_key: str | None) -> bool:
    """True only for a user's own key. The API passes the server's key
    explicitly when a user has none, so "a key was passed" is not enough."""
    from config import settings
    return bool(api_key) and api_key != settings.anthropic_api_key


def create(client, *, purpose: str, api_key: str | None = None, **kwargs):
    """`client.messages.create(**kwargs)`, metered.

    `purpose` names the feature (claim_extraction, judge, ...) so cost can be
    reported per action. `api_key` is the key `client` was built with (None
    for the shared server client); only server-key calls count against the
    daily budget.
    """
    byok = is_byok(api_key)
    model = kwargs.get("model", "")
    if not byok:
        try:
            spent = _ledger().llm_spend_today(key_source="server")
        except Exception:
            spent = 0.0  # an unreadable ledger must not take the product down
        if spent >= daily_budget_usd():
            raise LLMBudgetExceeded(
                f"server daily LLM budget reached (${spent:.2f} of ${daily_budget_usd():.2f})"
            )

    ok = False
    usage = Usage()
    try:
        response = client.messages.create(**kwargs)
        ok = True
        usage = usage_of(response)
        return response
    finally:
        cost = cost_usd(model, usage)
        _add_to_tally(usage, cost)
        try:
            _ledger().record_llm_usage(
                purpose=purpose, model=model, key_source="byok" if byok else "server",
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cost_usd=cost, ok=ok,
            )
        except Exception as e:
            print(f"llm_usage ledger write failed ({purpose}): {e}")
