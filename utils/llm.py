"""The one place a Claude call is made: every call is priced and logged.

Each agent used to call `client.messages.create` itself, so nothing knew what
a scan or an upload actually cost. Now every call goes through `create()`,
which:

  * refuses every call on the SERVER key unless SERVER_PAID_APIS=on. It is off
    unless switched on, so a missing setting can't spend money. The same switch
    stops Voyage calls (utils/vector_store.py);
  * refuses a call on the SERVER key once today's server spend, plus the most
    that calls already in flight could cost, reaches SERVER_DAILY_BUDGET_USD
    (BYOK calls are the user's own money: logged, never capped);
  * refuses server-key calls when the ledger can't be read, because the cap is
    the only thing limiting that key;
  * reads `response.usage` and prices it from PRICES_PER_MTOK;
  * appends one row to the `llm_usage` table (purpose, model, key source,
    tokens, dollars, success) and adds it to an in-process tally that the
    eval scripts print.

Logging never breaks a call: if the ledger write fails the response is still
returned, and the cost is remembered in this process so it still counts. A
response with no usage (the test fakes) is logged at $0.

Reservations are per process. With several workers the cap can be passed by at
most what the other workers have in flight.
"""

import logging
import os
import threading
from dataclasses import dataclass
from datetime import UTC, datetime

from anthropic import APITimeoutError

log = logging.getLogger(__name__)

# The SDKs wait 10 minutes by default. The longest call here writes 4,096 tokens.
CLAUDE_TIMEOUT_S = 120.0
VOYAGE_TIMEOUT_S = 30.0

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


class LLMBudgetUnavailable(LLMBudgetExceeded):
    """Today's spend can't be read, so the server key is not used."""


class PaidApisPaused(LLMBudgetExceeded):
    """SERVER_PAID_APIS is not "on", so nothing may be bought with the server's keys."""


def paid_apis_on() -> bool:
    return os.getenv("SERVER_PAID_APIS", "").strip().lower() == "on"


def require_paid_apis() -> None:
    if not paid_apis_on():
        raise PaidApisPaused("SERVER_PAID_APIS is not on")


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


# Server-key money the ledger doesn't show yet: calls in flight, and finished
# calls whose ledger write failed.
_budget_lock = threading.Lock()
_reserved_usd = 0.0
_unlogged_day = None
_unlogged_usd = 0.0


def _worst_case_usd(model: str, kwargs: dict) -> float:
    """An upper estimate for one call: all of max_tokens, and input at 3
    characters a token (English runs nearer 4)."""
    chars = sum(len(str(kwargs.get(part, ""))) for part in ("system", "messages", "tools"))
    return cost_usd(model, Usage(input_tokens=chars // 3, output_tokens=kwargs.get("max_tokens", 0)))


def _unlogged_today() -> float:
    return _unlogged_usd if _unlogged_day == datetime.now(UTC).date() else 0.0


def _reserve(model: str, kwargs: dict) -> float:
    """Hold budget for a server-key call, or raise. Reading the spend and
    reserving are one step, so parallel calls can't all see the same room."""
    global _reserved_usd
    require_paid_apis()
    with _budget_lock:
        try:
            spent = _ledger().llm_spend_today(key_source="server") + _unlogged_today()
        except Exception as e:
            raise LLMBudgetUnavailable(f"can't read today's LLM spend: {e}") from e
        if spent + _reserved_usd >= daily_budget_usd():
            raise LLMBudgetExceeded(
                f"server daily LLM budget reached (${spent:.2f} spent and "
                f"${_reserved_usd:.2f} in flight, of ${daily_budget_usd():.2f})"
            )
        amount = _worst_case_usd(model, kwargs)
        _reserved_usd += amount
        return amount


def _release(amount: float, unlogged: float) -> None:
    global _reserved_usd, _unlogged_day, _unlogged_usd
    with _budget_lock:
        _reserved_usd -= amount
        if unlogged:
            _unlogged_usd = _unlogged_today() + unlogged
            _unlogged_day = datetime.now(UTC).date()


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
    reserved = 0.0 if byok else _reserve(model, kwargs)

    ok = timed_out = False
    usage = Usage()
    try:
        response = client.messages.create(**kwargs)
        ok = True
        usage = usage_of(response)
        return response
    except APITimeoutError:
        timed_out = True  # it may have finished, and been billed, without us
        raise
    finally:
        cost = reserved if timed_out else cost_usd(model, usage)
        _add_to_tally(usage, cost)
        unlogged = 0.0
        try:
            _ledger().record_llm_usage(
                purpose=purpose, model=model, key_source="byok" if byok else "server",
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cost_usd=cost, ok=ok,
            )
        except Exception as e:
            unlogged = 0.0 if byok else cost
            log.warning(f"llm_usage ledger write failed ({purpose}): {e}")
        if not byok:
            _release(reserved, unlogged)
