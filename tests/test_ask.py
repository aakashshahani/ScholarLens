"""Ask: what the model is given to answer from, and what the reader is told when it fails."""

import anthropic
import httpx
import pytest
from test_pipeline import _wait_job

from server import services
from utils.vector_store import SearchResult

FACT = "The effect vanished once the sample passed 412 participants."


@pytest.fixture
def passage(monkeypatch):
    """One retrieved chunk of the usual size (about 2,000 characters), its key fact at the end."""
    text = "Background sentence about the study design. " * 44 + FACT
    result = SearchResult(chunk_id="c1", paper_id="p1", text=text, score=0.2, section="results")
    monkeypatch.setattr(services.agent.vector_store, "search", lambda **_: [result])
    return text


def _ask(client, question="When did the effect vanish?"):
    r = client.post("/api/ask", json={"question": question})
    assert r.status_code == 200, r.text
    return _wait_job(client, r.json()["job_id"])


def test_the_model_reads_the_whole_passage_that_was_retrieved(alice, llm, passage):
    job = _ask(alice)
    assert job["status"] == "done" and job["result"]["answer"] == "An answer from the passages."
    assert passage in llm.last_system["ask"]


def test_the_page_gets_a_short_excerpt_of_each_source(alice, passage):
    source = _ask(alice)["result"]["sources"][0]
    assert passage.startswith(source["text"]) and len(source["text"]) == 600


def test_a_refused_key_says_so_instead_of_asking_to_try_again(alice, llm, passage, monkeypatch):
    def refuse(**_):
        response = httpx.Response(401, request=httpx.Request("POST", "https://api.example.com"))
        raise anthropic.AuthenticationError("invalid x-api-key", response=response, body=None)
    monkeypatch.setattr(llm.messages, "create", refuse)
    job = _ask(alice)
    assert job["status"] == "error" and "rejected the API key" in job["error"]
