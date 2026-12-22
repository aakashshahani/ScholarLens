"""Stand-ins for the paid APIs, so the suite runs offline and costs nothing.

FakeAnthropic answers each agent's prompt with the shape that agent parses,
and counts calls, which lets the tests check the caching guarantees ("a pair
is judged at most once") directly. Embeddings are deterministic bag-of-words
vectors: texts that share words land close together, which is all the
retrieval stage needs to behave sensibly.
"""

import hashlib
import json
import math
import re
from dataclasses import dataclass

import fitz  # PyMuPDF

DIM = 1024


@dataclass
class _Text:
    text: str


@dataclass
class _Usage:
    input_tokens: int = 1000
    output_tokens: int = 200
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0


@dataclass
class _Response:
    content: list
    usage: _Usage


class _Messages:
    def __init__(self, owner: "FakeAnthropic"):
        self._owner = owner

    def create(self, *, system: str = "", messages: list, **_kwargs):
        prompt = messages[-1]["content"] if messages else ""
        kind, text = self._owner.answer(system or "", prompt)
        self._owner.last_system[kind] = system or ""
        self._owner.calls[kind] = self._owner.calls.get(kind, 0) + 1
        return _Response(content=[_Text(text)], usage=_Usage())


class FakeAnthropic:
    def __init__(self, *_args, **_kwargs):
        self.calls: dict[str, int] = {}
        self.last_system: dict[str, str] = {}  # what each kind of call was last told
        self.messages = _Messages(self)
        # What the fake judge says about which side is better supported:
        # "neither", or "paper_a" / "paper_b" relative to the claims as prompted.
        self.stronger_evidence = "neither"

    def total_calls(self) -> int:
        return sum(self.calls.values())

    @staticmethod
    def _document(prompt: str) -> str:
        m = re.search(r"<document>\n?(.*?)</document>", prompt, re.S)
        return m.group(1) if m else ""

    def answer(self, system: str, prompt: str) -> tuple[str, str]:
        if "metadata extractor" in system:
            first = next((ln.strip() for ln in self._document(prompt).splitlines() if ln.strip()), "Untitled")
            return "metadata", json.dumps({
                "title": first[:120], "authors": ["Ada Lovelace"], "year": 2024,
                "abstract": f"An abstract about {first[:60]}.",
            })
        if "extract claims" in system:
            doc = self._document(prompt)
            m = re.search(r"CLAIM: (.*)", doc)
            claim = m.group(1).strip() if m else "Method X improves accuracy on benchmark B."
            # The first claim quotes the paper; the second "quotes" a sentence
            # the paper does not contain, so its quote fails verification.
            return "claims", json.dumps([
                {"text": claim, "section": "results", "confidence": "high", "source_quote": claim},
                {"text": "The effect held in a sample of n=120 participants.", "section": "methods",
                 "confidence": "medium",
                 "source_quote": "The effect held in a sample of n=120 participants."},
            ])
        if '"relationship"' in prompt or "relationship" in system.lower():
            return "judge", json.dumps({
                "relationship": "contradiction", "category": "findings",
                "explanation": "The two claims report opposite effects.",
                "stronger_evidence": self.stronger_evidence, "resolution": "Replicate with a shared benchmark.",
            })
        if "research analysis assistant" in system:
            return "analysis", "A short structured analysis of the paper."
        if "You are a research assistant" in system:
            return "ask", "An answer from the passages."
        return "other", "{}"


def fake_embed(text: str) -> list[float]:
    vec = [0.0] * DIM
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        h = int(hashlib.md5(word.encode()).hexdigest(), 16)
        vec[h % DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def make_pdf(path, title: str, body: str, claim: str | None = None) -> bytes:
    """A small real PDF, parsed by the same PyMuPDF code as production."""
    doc = fitz.open()
    page = doc.new_page()
    lines = [title, "", "Abstract", body, "", "Results", body]
    if claim:
        lines.append(f"CLAIM: {claim}")
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=11)
        y += 16
    data = doc.tobytes()
    doc.close()
    if path is not None:
        path.write_bytes(data)
    return data


@dataclass
class _EmbedResult:
    embeddings: list


@dataclass
class _RerankItem:
    index: int
    relevance_score: float


@dataclass
class _RerankResult:
    results: list


class FakeVoyage:
    """voyageai.Client stand-in: bag-of-words embeddings, word-overlap rerank."""

    def __init__(self, *_args, **_kwargs):
        self.embed_calls = 0

    def embed(self, texts, model=None, input_type=None):
        self.embed_calls += 1
        return _EmbedResult([fake_embed(t) for t in texts])

    def rerank(self, query, documents, model=None, top_k=None):
        q = set(re.findall(r"[a-z0-9]+", query.lower()))
        scored = []
        for i, doc in enumerate(documents):
            d = set(re.findall(r"[a-z0-9]+", doc.lower()))
            scored.append(_RerankItem(i, len(q & d) / (len(q) or 1)))
        scored.sort(key=lambda r: r.relevance_score, reverse=True)
        return _RerankResult(scored[:top_k] if top_k else scored)
