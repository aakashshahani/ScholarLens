"""Every Claude call is priced and logged, the server key has a daily cap,
quotes are checked by code, and the eval gates judge held-out pairs only."""

import pytest
from conftest import column, scalar
from test_pipeline import _upload, _wait_analyzed, _wait_job

import api
from agents.contradiction_agent import Claim, scannable
from config import settings
from eval import gates
from eval.run_eval import DEFAULT_GOLD, gate_report, load_gold
from utils import llm as metered
from utils.quote_check import quote_in_text

# ── Quote check ──────────────────────────────────────────────

PAGE = (
    "We report state-of-the-\nart results: accuracy rose to 91.2% (p < 0.001) on the held\n"
    "out set, a “large” gain over the ﬁne-tuned baseline."
)


def test_a_quote_survives_line_breaks_hyphenation_and_curly_quotes():
    assert quote_in_text("accuracy rose to 91.2% (p < 0.001) on the held out set", PAGE)
    assert quote_in_text("state-of-the-art results: accuracy rose", PAGE)
    assert quote_in_text('a "large" gain over the fine-tuned baseline', PAGE)


@pytest.mark.parametrize("quote", [
    "accuracy rose to 93.2% (p < 0.001) on the held out set",   # a number changed
    "accuracy rose to 91.2% (p = 0.001) on the held out set",   # a comparison changed
    "accuracy improved to 91.2% (p < 0.001) on the held out set",  # reworded
    "accuracy rose",                                            # too short to mean anything
    "",
    None,
])
def test_a_quote_that_is_not_in_the_paper_fails(quote):
    assert not quote_in_text(quote, PAGE)


def test_an_elided_quote_needs_every_part_in_order():
    assert quote_in_text("We report state-of-the-art results ... a large gain over the", PAGE)
    assert not quote_in_text("a large gain over the ... We report state-of-the-art results", PAGE)


def test_unverified_claims_never_reach_the_judge(monkeypatch):
    def claim(cid, verified):
        return Claim(id=cid, paper_id="p", paper_title="t", text=cid, section="results",
                     confidence="high", quote_verified=verified)
    claims = [claim("ok", True), claim("bad", False), claim("legacy", None)]
    assert [c.id for c in scannable(claims)] == ["ok", "legacy"]
    monkeypatch.setattr(settings, "require_verified_quotes", False)
    assert len(scannable(claims)) == 3


def test_extraction_stores_the_quote_and_whether_code_found_it(alice):
    paper = _upload(alice, "Sparse attention for long documents",
                    "We evaluate sparse attention on long document question answering.",
                    "Sparse attention improves accuracy on long documents by 4 points.")
    _wait_analyzed(alice, paper["id"])
    other = _upload(alice, "Dense attention still wins",
                    "We revisit attention for long document question answering.",
                    "Sparse attention reduces accuracy on long documents by 3 points.")
    _wait_analyzed(alice, other["id"])
    _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])

    verified = column("SELECT quote_verified FROM claims WHERE paper_id = %s ORDER BY text", (paper["id"],))
    assert sorted(verified) == [False, True]  # the fake's invented quote fails, the real one passes
    # Only verified claims were compared, so every stored relationship links two of them.
    assert scalar("""SELECT COUNT(*) FROM relationships r
                     JOIN claims a ON a.id = r.claim_lo JOIN claims b ON b.id = r.claim_hi
                     WHERE a.quote_verified IS FALSE OR b.quote_verified IS FALSE""") == 0
    assert scalar("SELECT COUNT(*) FROM relationships") >= 1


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


# ── Release gates ────────────────────────────────────────────

def test_the_original_thirty_pairs_are_marked_tuned():
    gold = load_gold(DEFAULT_GOLD)
    assert sum(g["tuned_on"] for g in gold) == 30
    assert all(g["domain"] != "negotiation_ai" for g in gold if not g["tuned_on"])


def _preds(pairs, tuned=False):
    return [{"gold_label": g, "pred_label": p, "tuned_on": tuned} for g, p in pairs]


def test_gates_ignore_tuned_pairs():
    perfect_tuned = _preds([("support", "support")] * 10, tuned=True)
    assert gate_report(perfect_tuned) is None


def test_a_missed_contradiction_fails_even_when_the_average_looks_fine():
    labels = ["contradiction", "support", "nuance", "unrelated"]
    good = [(lbl, lbl) for lbl in labels for _ in range(3)]
    # Two of three contradictions called "support": tension missed twice.
    bad = [("contradiction", "support")] * 2 + [("contradiction", "contradiction")] + good[3:]
    report = gate_report(_preds(bad))
    failed = {g["name"] for g in report["gates"] if g["passed"] is False}
    assert report["verdict"] == "FAIL"
    assert {"contradiction_recall", "tension_recall"} <= failed


def test_a_class_with_too_few_examples_is_reported_not_gated():
    m = {"per_class": {"contradiction": {"recall": 0.0, "f1": 0.0, "support": 2},
                       "support": {"recall": 1, "f1": 1, "support": 5},
                       "nuance": {"recall": 1, "f1": 1, "support": 5},
                       "unrelated": {"recall": 1, "f1": 1, "support": 5}},
         "macro_f1": 0.75}
    result = gates.evaluate(m, kappa=0.7, binary={"tension_recall": 1.0})
    contra = next(g for g in result if g.name == "contradiction_recall")
    assert contra.passed is None
    assert gates.verdict(result) == "PASS"


def test_api_module_exposes_the_budget_handler():
    assert metered.LLMBudgetExceeded in api.app.exception_handlers


def test_only_the_metered_module_calls_the_model():
    """A direct messages.create anywhere else would spend money the ledger never sees."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    offenders = [
        str(p.relative_to(root))
        for folder in ("agents", "utils", "jobs", "eval", "routes", "server", "db")
        for p in (root / folder).rglob("*.py")
        if p.name != "llm.py" and "messages.create(" in p.read_text(encoding="utf-8")
    ]
    offenders += [f for f in ("api.py", "auth.py") if "messages.create(" in (root / f).read_text(encoding="utf-8")]
    assert offenders == []


# ── The switch for everything the server's keys pay for ──────

def test_nothing_is_bought_unless_paid_apis_are_switched_on(alice, monkeypatch, llm):
    from conftest import VOYAGE
    from fakes import make_pdf
    pdf = make_pdf(None, "Pause test", "Body.")
    other = make_pdf(None, "Another", "Text.")
    paper = alice.post("/api/papers/upload", files={"file": ("x.pdf", pdf, "application/pdf")}).json()
    _wait_analyzed(alice, paper["id"])
    claims_before = scalar("SELECT COUNT(*) FROM claims")
    used_before = scalar("SELECT free_actions_used FROM users")

    def bought(*_a, **_k):
        raise AssertionError("a paid API was called while paused")
    monkeypatch.setattr(VOYAGE, "embed", bought)
    monkeypatch.setattr(VOYAGE, "rerank", bought)
    llm.calls.clear()

    for value in (None, "", "off", "true"):  # only "on" is on
        if value is None:
            monkeypatch.delenv("SERVER_PAID_APIS")
        else:
            monkeypatch.setenv("SERVER_PAID_APIS", value)
        for r in (
            alice.post("/api/papers/upload", files={"file": ("y.pdf", other, "application/pdf")}),
            alice.post(f"/api/papers/{paper['id']}/reanalyze"),
            alice.post("/api/search", json={"query": "anything"}),
            alice.post("/api/ask", json={"question": "anything at all?"}),
        ):
            assert r.status_code == 503, r.text
            assert "paused" in r.json()["detail"]

    assert not llm.calls
    assert alice.get("/api/health").json()["ai_paused"] is True
    assert scalar("SELECT COUNT(*) FROM claims") == claims_before   # re-analyse wiped nothing
    assert scalar("SELECT free_actions_used FROM users") == used_before
    assert alice.get(f"/api/papers/{paper['id']}").status_code == 200
    assert alice.post("/api/graph", json={}).status_code == 200


def test_the_pause_holds_below_the_api_too(monkeypatch, llm):
    """The scheduled monitor and the scripts don't go through the API's own check."""
    from utils.vector_store import VectorStore
    monkeypatch.delenv("SERVER_PAID_APIS")
    llm.calls.clear()
    kwargs = {"model": "claude-haiku-4-5", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(metered.PaidApisPaused):
        metered.create(llm, purpose="t", **kwargs)
    with pytest.raises(metered.PaidApisPaused):
        VectorStore().embed_query("hi")
    assert not llm.calls
    metered.create(llm, purpose="t", api_key="sk-ant-users-own-key", **kwargs)  # not the server's money
