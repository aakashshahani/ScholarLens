"""Every Claude call is priced and logged and the server key has a daily cap."""

import pytest
from conftest import column, scalar
from test_pipeline import _upload, _wait_analyzed

import api
from config import settings
from utils import llm as metered

# ── Cost ledger ──────────────────────────────────────────────

def test_prices_match_the_model_family_and_unknown_models_are_priced_high():
    usage = metered.Usage(input_tokens=1_000_000, output_tokens=1_000_000)
    assert metered.cost_usd("claude-haiku-4-5-20251001", usage) == pytest.approx(6.00)
    assert metered.cost_usd("claude-sonnet-4-6", usage) == pytest.approx(18.00)
    assert metered.cost_usd("some-future-model", usage) >= metered.cost_usd("claude-opus-4-8", usage)
    cached = metered.Usage(cache_read_tokens=1_000_000, cache_write_tokens=1_000_000)
    assert metered.cost_usd("claude-haiku-4-5", cached) == pytest.approx(0.10 + 1.25)


def test_every_call_is_logged_with_its_purpose_and_cost(alice):
    paper = _upload(alice, "A paper about graphs", "Graph neural networks on molecules.")
    _wait_analyzed(alice, paper["id"])
    purposes = set(column("SELECT DISTINCT purpose FROM llm_usage"))
    assert {"metadata_extraction", "paper_analysis"} <= purposes
    # The fake reports 1000 input / 200 output tokens per call: $0.002 on Haiku.
    assert scalar("SELECT MIN(cost_usd) FROM llm_usage") == pytest.approx(0.002)
    assert set(column("SELECT DISTINCT key_source FROM llm_usage")) == {"server"}


def test_the_server_key_stops_at_the_daily_budget(monkeypatch, llm):
    fake = llm
    monkeypatch.setenv("SERVER_DAILY_BUDGET_USD", "0.003")
    kwargs = {"model": "claude-haiku-4-5", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    metered.create(fake, purpose="t", **kwargs)   # $0.002, under the cap
    metered.create(fake, purpose="t", **kwargs)   # $0.004 total, now over it
    with pytest.raises(metered.LLMBudgetExceeded):
        metered.create(fake, purpose="t", **kwargs)
    # The server key passed explicitly (what the API does for users without
    # their own key) is still the server's money.
    with pytest.raises(metered.LLMBudgetExceeded):
        metered.create(fake, purpose="t", api_key=settings.anthropic_api_key, **kwargs)
    # A user's own key is their money: logged, never capped.
    metered.create(fake, purpose="t", api_key="sk-ant-users-own-key", **kwargs)
    assert scalar("SELECT COUNT(*) FROM llm_usage WHERE key_source = 'byok'") == 1


def test_a_failed_call_is_still_logged():
    class Broken:
        class messages:
            @staticmethod
            def create(**_):
                raise RuntimeError("upstream down")
    with pytest.raises(RuntimeError):
        metered.create(Broken(), purpose="t", model="claude-haiku-4-5")
    assert scalar("SELECT ok FROM llm_usage") is False


def test_a_budget_stop_reaches_the_user_as_a_503(alice, monkeypatch):
    monkeypatch.setenv("SERVER_DAILY_BUDGET_USD", "0")
    from fakes import make_pdf
    r = alice.post("/api/papers/upload",
                   files={"file": ("x.pdf", make_pdf(None, "Budget test", "Body."), "application/pdf")})
    assert r.status_code == 503
    assert "budget" in r.json()["detail"]


def test_usage_summary_is_admin_only(client, monkeypatch):
    assert client.get("/api/admin/llm-usage").status_code == 403
    monkeypatch.setattr(settings, "admin_token", "t" * 32)
    r = client.get("/api/admin/llm-usage", headers={"x-admin-token": "t" * 32})
    assert r.status_code == 200
    assert r.json()["server_daily_budget_usd"] == metered.daily_budget_usd()


def test_api_module_exposes_the_budget_handler():
    assert metered.LLMBudgetExceeded in api.app.exception_handlers


def test_only_the_metered_module_calls_the_model():
    """A direct messages.create anywhere else would spend money the ledger never sees."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    offenders = [
        str(p.relative_to(root))
        for folder in ("agents", "utils", "jobs", "eval")
        for p in (root / folder).rglob("*.py")
        if p.name != "llm.py" and "messages.create(" in p.read_text(encoding="utf-8")
    ]
    offenders += [f for f in ("api.py", "auth.py") if "messages.create(" in (root / f).read_text(encoding="utf-8")]
    assert offenders == []
