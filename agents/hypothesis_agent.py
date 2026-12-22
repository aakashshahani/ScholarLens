"""
Hypothesis Generator Agent

Given a research question or the full library, generates specific testable
hypotheses grounded in existing literature.

How it works:
  1a. REAL PROVENANCE — the agent now reads persisted ContradictionResult
      data (relationships + claims tables) as its primary input instead of
      dumping raw paper text into one prompt. The model is handed pre-identified
      conflict IDs and told to cite them; cited IDs are validated against the
      actual set passed in — confabulated IDs are dropped before returning.
      When no conflicts exist, falls back to research_gaps analyses and labels
      grounding honestly as "single_paper_gaps".

  1b. PERMANENT RUNS — results are stored in the hypothesis_runs table, keyed
      by user + question + paper scope. A 5-minute dedup window prevents back-to-
      back duplicate calls from re-running the LLM. Runs are never deleted — the
      UI shows a browsable history. Pass force_refresh=True to bypass the dedup.

  2.  NOVELTY VIA COSINE DISTANCE — after generation, each hypothesis statement
      is embedded and compared against the nearest library chunk. novelty_score
      is the cosine distance (higher = more novel relative to corpus). A tier
      label (high / medium / low) replaces the LLM self-assessment. The model
      is no longer asked to rate its own novelty.

      IMPACT REMOVED — was LLM-generated with no ground truth. citation_count
      is not persisted in the DB so there is no defensible signal. Removed
      from prompt, dataclass, and API response. Noted in README as future work.
"""

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from anthropic import Anthropic, APIError

from config import settings
from db import Database, HypothesisRun, StoredClaim, StoredRelationship
from utils import VectorStore, llm
from utils.llm_json import parse_llm_json

log = logging.getLogger(__name__)

# ── Novelty thresholds ───────────────────────────────────────
# Cosine distance in [0, 1] where higher = more different from corpus.
# Tuned for voyage-3.5-lite on narrow-domain academic text.
# Voyage embeddings cluster tighter than MiniLM — similar academic content
# lands in the 0.10–0.45 range rather than MiniLM's wider spread.
# Recalibrate after regenerating hypotheses if the distribution shifts.
NOVELTY_HIGH = 0.30    # distance > 0.30 → explores genuinely new territory
NOVELTY_LOW  = 0.12    # distance < 0.12 → very close to existing library coverage
# 0.12–0.30 → medium


@dataclass
class Hypothesis:
    """A generated research hypothesis with supporting context."""
    id: str
    statement: str
    rationale: str
    source_conflicts: list[str]     # validated relationship IDs from the DB
    conflict_details: list[dict]    # [{id, paper_a, paper_b, type}] for readable UI chips
    supporting_papers: list[dict]   # [{paper_id, title, relevant_finding}]
    methodology: str
    challenges: list[str]
    novelty_score: float            # cosine distance from nearest library chunk
    novelty_tier: str               # "high", "medium", "low"
    grounding: str                  # "detected_conflicts" | "single_paper_gaps"
    research_question: str
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "statement": self.statement,
            "rationale": self.rationale,
            "source_conflicts": self.source_conflicts,
            "conflict_details": self.conflict_details,
            "supporting_papers": self.supporting_papers,
            "methodology": self.methodology,
            "challenges": self.challenges,
            "novelty_score": self.novelty_score,
            "novelty_tier": self.novelty_tier,
            "grounding": self.grounding,
            "research_question": self.research_question,
            "created_at": self.created_at,
        }

    @staticmethod
    def from_dict(d: dict) -> "Hypothesis":
        kwargs = {k: d[k] for k in Hypothesis.__dataclass_fields__ if k in d}
        # Tolerate older cached payloads that predate conflict_details.
        kwargs.setdefault("conflict_details", [])
        return Hypothesis(**kwargs)


# ── The steps of a generation that need no database or model ─

def _build_prompt(grounding: str, context: str, research_question: str | None, count: int) -> str:
    if research_question:
        question = (
            f"\nThe researcher's specific question: {research_question}\n"
            f"Focus hypotheses on this question, grounded in the conflicts above.\n"
        )
    else:
        question = (
            "\nNo specific question given. Identify the most promising "
            "research directions from the conflicts and gaps above.\n"
        )
    return (
        "You are a research hypothesis generator.\n\n"
        + (_FROM_CONFLICTS if grounding == "detected_conflicts" else _FROM_GAPS)
        + context
        + question
        + f"\nGenerate exactly {count} hypotheses.\n\n"
        + _OUTPUT_FORMAT
    )


_FROM_CONFLICTS = (
    "You are given DETECTED CONFLICTS between claims in a research library. "
    "Each conflict has a short label like [CONFLICT_1], [CONFLICT_2], etc. "
    "Generate hypotheses that explain, resolve, or exploit these tensions. "
    "For each hypothesis, include a 'source_conflict_ids' field listing the "
    "conflict labels (e.g. ['CONFLICT_1', 'CONFLICT_3']) that the hypothesis "
    "draws from. Only cite labels that appear in the conflict list — do not "
    "invent labels. Do NOT reference conflict labels in your rationale prose — "
    "refer to the papers and claims by their actual titles and content instead.\n\n"
    "DETECTED CONFLICTS:\n\n"
)
_FROM_GAPS = (
    "No cross-paper conflicts have been detected yet (run a contradiction scan "
    "to enable conflict-grounded hypotheses). Using single-paper research gaps "
    "as the grounding input instead.\n\n"
    "RESEARCH GAPS FROM LIBRARY:\n\n"
)
_OUTPUT_FORMAT = (
    "Return ONLY valid JSON: a list of objects with these fields:\n"
    '- "statement": the hypothesis in one clear sentence\n'
    '- "rationale": 2-3 sentences explaining why this hypothesis is '
    "worth testing, referencing specific papers or conflicts\n"
    '- "source_conflict_ids": list of conflict ID strings this '
    "hypothesis draws from (empty list if grounding is single_paper_gaps)\n"
    '- "supporting_papers": list of {"title": "paper title", '
    '"relevant_finding": "what from this paper supports the hypothesis"}\n'
    '- "methodology": 2-3 sentences describing how to test this\n'
    '- "challenges": list of 2-3 predicted obstacles\n\n'
    "No preamble, no markdown fences, no text outside the JSON.\n"
    "Do NOT include novelty or impact fields — those are computed separately."
)


def _usable_items(parsed) -> list[dict]:
    """The model was asked for a JSON list of objects; accept a wrapping object too, and drop
    entries without a statement, so one malformed item can't throw away a paid-for generation."""
    if isinstance(parsed, dict):
        parsed = next((v for v in parsed.values() if isinstance(v, list)), [])
    return [
        it for it in (parsed if isinstance(parsed, list) else [])
        if isinstance(it, dict) and str(it.get("statement") or "").strip()
    ]


def _cited_conflicts(item: dict, label_to_real: dict[str, str]) -> list[str]:
    """The relationship ids behind the labels an item cites. Labels the model invented are dropped."""
    refs = item.get("source_conflict_ids") or []
    cited: list[str] = []
    for ref in refs if isinstance(refs, list) else [refs]:
        # Model may cite as "CONFLICT_1", "[CONFLICT_1]" or just 1 — normalise
        ref = str(ref).strip().strip("[]").strip()
        real_id = label_to_real.get(ref if ref.startswith("CONFLICT_") else f"CONFLICT_{ref}")
        if real_id and real_id not in cited:
            cited.append(real_id)
    return cited


def _supporting_papers(item: dict, paper_map: dict[str, str]) -> list[dict]:
    """The papers an item names, with an id when the title is one of the user's."""
    named = item.get("supporting_papers") or []
    supporting = []
    for paper in named if isinstance(named, list) else []:
        if not isinstance(paper, dict):
            continue
        title = str(paper.get("title") or "")
        supporting.append({
            "paper_id": paper_map.get(title) or paper_map.get(title.lower().strip(), ""),
            "title": title,
            "relevant_finding": str(paper.get("relevant_finding") or ""),
        })
    return supporting


def _challenges(item: dict) -> list[str]:
    listed = item.get("challenges") or []
    return [str(c) for c in (listed if isinstance(listed, list) else [listed]) if c]


def _novelty_from(results) -> tuple[float, str]:
    """Score and tier from the nearest chunk. Nothing to compare against can't be scored."""
    if not results:
        return 0.0, "unknown"
    # VectorStore returns cosine distance (lower = more similar)
    score = round(min(r.score for r in results), 4)
    if score > NOVELTY_HIGH:
        return score, "high"
    return score, "low" if score < NOVELTY_LOW else "medium"


class HypothesisAgent:
    def __init__(self):
        self.client = Anthropic(timeout=llm.CLAUDE_TIMEOUT_S)
        self.db = Database()
        self.vector_store = VectorStore()

    # ── Run identity hashes ──────────────────────────────────

    @staticmethod
    def _paper_ids_hash(paper_ids: list[str] | None) -> str:
        ids = sorted(paper_ids) if paper_ids else []
        return hashlib.sha256(json.dumps(ids).encode()).hexdigest()[:12]

    @staticmethod
    def _question_hash(research_question: str | None) -> str:
        return hashlib.sha256(
            (research_question or "").strip().lower().encode()
        ).hexdigest()[:8]

    # ── Conflict context (primary grounding input) ───────────

    # Conflicts handed to the model per generation. Contradictions first, then
    # nuances, newest first within each — enough grounding for 5-10 hypotheses
    # without letting a large library blow up the prompt (and its cost).
    MAX_CONFLICTS = 40

    def _gather_conflict_context(
        self,
        paper_ids: list[str] | None,
    ) -> tuple[str, str, dict[str, str], dict[str, StoredRelationship]]:
        """
        Build a structured conflict block from persisted relationships.

        Returns:
            context_text   — formatted string fed into the prompt
            grounding      — "detected_conflicts" or "single_paper_gaps"
            label_to_real  — prompt label ("CONFLICT_3") → relationship ID
            rel_by_id      — relationship ID → relationship (for UI labels)

        Only contradiction and nuance relationships are included — these are
        the gaps between papers that good hypotheses come from. Support and
        unrelated relationships are not useful grounding material here.
        """
        # strict: both papers must be in scope, or hypotheses cite papers the
        # user never selected.
        conflicts = self.db.list_relationships(
            paper_ids=paper_ids,
            relationships=["contradiction", "nuance"],
            strict=bool(paper_ids),
            exclude_feedback=["disagree"],  # user marked these as mislabeled
        )

        if conflicts:
            # list_relationships is newest-first; stable sort keeps that order
            # within each type.
            conflicts.sort(key=lambda r: 0 if r.relationship == "contradiction" else 1)
            conflicts = conflicts[: self.MAX_CONFLICTS]

            # Claim texts + titles in two batched queries.
            paper_ids_needed = list({r.paper_a for r in conflicts} | {r.paper_b for r in conflicts})
            claim_cache: dict[str, StoredClaim] = {}
            for claims in self.db.get_claims_for_papers(paper_ids_needed).values():
                for c in claims:
                    claim_cache[c.id] = c
            paper_titles = self.db.get_paper_titles(paper_ids_needed)

            parts = []
            # label_to_real maps the short label the model sees → real DB ID
            # This prevents UUIDs from leaking into model-generated prose.
            label_to_real: dict[str, str] = {}

            for idx, rel in enumerate(conflicts):
                label = f"CONFLICT_{idx + 1}"
                claim_lo = claim_cache.get(rel.claim_lo)
                claim_hi = claim_cache.get(rel.claim_hi)
                title_a = paper_titles.get(rel.paper_a, "Unknown paper")
                title_b = paper_titles.get(rel.paper_b, "Unknown paper")

                block = (
                    f"[{label}]\n"
                    f"  Type: {rel.relationship} ({rel.category or 'unknown'})\n"
                    f"  Paper A: \"{title_a}\"\n"
                    f"  Claim A: \"{claim_lo.text if claim_lo else '(claim text unavailable)'}\"\n"
                    f"  Paper B: \"{title_b}\"\n"
                    f"  Claim B: \"{claim_hi.text if claim_hi else '(claim text unavailable)'}\"\n"
                    f"  Explanation: {rel.explanation or '(none)'}\n"
                    f"  Resolution path: {rel.resolution or '(none)'}\n"
                )
                parts.append(block)
                label_to_real[label] = rel.id

            return ("\n\n".join(parts), "detected_conflicts", label_to_real,
                    {r.id: r for r in conflicts})

        # ── Fallback: use research_gaps from stored analyses ──
        if paper_ids:
            titles = self.db.get_paper_titles(paper_ids)
            ordered = [(pid, titles[pid]) for pid in paper_ids if pid in titles]
        else:
            ordered = [(p.id, p.title) for p in self.db.list_papers(limit=50)]

        analyses_by_paper = self.db.get_analyses_for_papers([pid for pid, _ in ordered])
        gap_parts = []
        for pid, title in ordered:
            for a in analyses_by_paper.get(pid, []):
                if a.analysis_type in ("research_gaps", "findings", "key_claims"):
                    gap_parts.append(
                        f"## {title}\n"
                        f"### {a.analysis_type.replace('_', ' ').title()}\n"
                        f"{a.content}\n"
                    )
                    break  # one section per paper is enough for the fallback

        return "\n\n---\n\n".join(gap_parts), "single_paper_gaps", {}, {}

    # ── Novelty scoring ──────────────────────────────────────

    def _score_novelty(self, statement: str, library_ids: list[str] | None) -> tuple[float, str]:
        """
        Compute novelty as cosine distance between the hypothesis statement
        and the nearest chunk in the library.

        Higher distance = more novel relative to the current corpus.
        Returns (score, tier) where tier is "high" / "medium" / "low".

        This replaces the LLM self-assessment, which had no ground truth.
        The score is corpus-relative and honest: it answers "how different
        is this statement from anything already in your library?"
        """
        try:
            # Nearest neighbour only — the cross-encoder adds nothing here, and
            # the comparison set is the caller's library, never everyone's.
            results = self.vector_store.search(
                statement, n_results=3, paper_ids=library_ids, rerank=False)
            return _novelty_from(results)
        except Exception as e:
            log.warning(f"Novelty scoring failed for statement: {e}")
            return 0.0, "unknown"

    # ── Paper map helper ─────────────────────────────────────

    def _build_paper_map(self, paper_ids: list[str] | None) -> dict[str, str]:
        """Return {title: paper_id} with both exact and lowercase-normalized keys
        so LLM-generated titles that differ in case/whitespace still resolve."""
        if paper_ids:
            id_to_title = self.db.get_paper_titles(paper_ids)
        else:
            id_to_title = self.db.paper_title_map()
        result = {}
        for pid, title in id_to_title.items():
            result[title.lower().strip()] = pid  # normalized (lower priority)
            result[title] = pid                  # exact (wins on collision)
        return result

    # ── Main entry point ─────────────────────────────────────

    def _anthropic(self, api_key: str | None = None):
        """Per-request Anthropic client: the caller's BYOK key when provided,
        else the shared server client. Built per call, never stored on self,
        so it is safe under concurrent (threadpool) use."""
        return Anthropic(api_key=api_key, timeout=llm.CLAUDE_TIMEOUT_S) if api_key else self.client

    def generate(
        self,
        research_question: str | None = None,
        paper_ids: list[str] | None = None,
        num_hypotheses: int = 5,
        force_refresh: bool = False,
        api_key: str | None = None,
        model: str | None = None,
        user_id: str | None = None,
    ) -> list[Hypothesis]:
        """
        Generate testable hypotheses from the library.

        Dedup behaviour:
          - Within a 5-minute window, an identical (user, question, paper scope)
            combination returns the most recent stored run without calling the LLM.
          - Runs are stored permanently in hypothesis_runs and never deleted.
          - Pass force_refresh=True to bypass the dedup and force a new LLM call.

        Grounding:
          - Primary: detected contradictions/nuances from the relationships
            table. The model is given pre-identified conflict IDs and must
            cite them. Cited IDs are validated post-parse — fabricated IDs
            are dropped.
          - Fallback: research_gaps analyses when no conflicts exist yet.
            Output is labelled grounding="single_paper_gaps".

        Novelty:
          - Computed post-generation via cosine distance to nearest library
            chunk. The model is not asked to self-assess novelty.

        Impact: removed — no reliable signal available.
        """
        # No scope means no library to ground in. The helpers below read a missing
        # scope as "every paper" (they predate multi-user), so stop here rather
        # than let a caller without ids pull in other users' conflicts.
        if not paper_ids:
            return []

        ph = self._paper_ids_hash(paper_ids)
        qh = self._question_hash(research_question)

        # ── Recent-run dedup: skip generation if an identical run just ran ──
        if not force_refresh and user_id:
            recent = self.db.get_recent_hypothesis_run(user_id, qh, ph, max_age_minutes=5)
            if recent:
                try:
                    return [Hypothesis.from_dict(h) for h in recent.hypotheses]
                except Exception as e:
                    log.warning(f"Recent run deserialisation failed: {e}")

        # ── Gather grounding inputs ───────────────────────────
        context, grounding, label_to_real, rel_by_id = self._gather_conflict_context(paper_ids)
        if not context:
            return []
        paper_map = self._build_paper_map(paper_ids)

        prompt = _build_prompt(grounding, context, research_question, num_hypotheses)
        items = self._ask_model(prompt, api_key, model)
        if not items:
            return []

        # Titles for readable conflict labels: the UI shows the conflicting
        # paper pair, not a raw UUID.
        try:
            titles = self.db.paper_title_map(user_id=user_id) if user_id else self.db.get_paper_titles(paper_ids)
        except Exception as e:  # noqa: BLE001
            log.warning(f"[hypotheses] title lookup failed: {e}")
            titles = {}
        # Novelty is measured against the user's whole library (not just the
        # selected scope, and never other users' papers).
        library_ids = list(titles) if (user_id and titles) else list(paper_ids)

        def conflict_detail(rel_id: str) -> dict:
            rel = rel_by_id[rel_id]
            return {"id": rel_id, "paper_a": titles.get(rel.paper_a, ""), "paper_b": titles.get(rel.paper_b, ""),
                    "type": rel.relationship}

        statements = [str(item["statement"]).strip() for item in items]
        hypotheses = []
        for item, statement, (score, tier) in zip(items, statements, self._novelty(statements, library_ids),
                                                  strict=True):
            cited = _cited_conflicts(item, label_to_real)
            hypotheses.append(Hypothesis(
                id=str(uuid.uuid4()),
                statement=statement,
                rationale=str(item.get("rationale") or ""),
                source_conflicts=cited,
                conflict_details=[conflict_detail(rel_id) for rel_id in cited],
                supporting_papers=_supporting_papers(item, paper_map),
                methodology=str(item.get("methodology") or ""),
                challenges=_challenges(item),
                novelty_score=score,
                novelty_tier=tier,
                grounding=grounding,
                research_question=research_question or "Generated from library analysis",
            ))

        if user_id:
            self._save_run(user_id, paper_ids, research_question, hypotheses, grounding)
        return hypotheses

    def _ask_model(self, prompt: str, api_key: str | None, model: str | None) -> list[dict]:
        """One model call. An unreadable reply is no hypotheses; an outage or a spent budget is raised."""
        try:
            response = llm.create(
                self._anthropic(api_key), purpose="hypotheses", api_key=api_key,
                model=(model or settings.anthropic_model),
                max_tokens=4096,
                messages=[{"role": "user", "content": prompt}],
            )
            items = _usable_items(parse_llm_json(response.content[0].text))
        except llm.LLMBudgetExceeded:
            raise  # surfaced to the API as a 503, never read as "no result"
        except APIError:
            raise  # an outage, not a library without ideas
        except Exception as e:
            log.warning(f"Hypothesis generation failed: {e}")
            return []
        if not items:
            log.warning("Hypothesis generation returned no usable hypotheses")
        return items

    def _novelty(self, statements: list[str], library_ids: list[str]) -> list[tuple[float, str]]:
        """Embed every statement in one Voyage call, then look up each one's nearest chunk.
        Anything that fails is scored on its own instead."""
        try:
            embeddings = self.vector_store.embed_texts(statements)
        except Exception as e:
            log.warning(f"Batch novelty embedding failed (will fall back per-item): {e}")
            embeddings = []
        scores = []
        for i, statement in enumerate(statements):
            try:
                scores.append(_novelty_from(self.vector_store.search_by_embedding(
                    embeddings[i], n_results=3, paper_ids=library_ids)))
            except Exception:
                scores.append(self._score_novelty(statement, library_ids))
        return scores

    def _save_run(self, user_id: str, paper_ids: list[str], research_question: str | None,
                  hypotheses: list[Hypothesis], grounding: str) -> None:
        try:
            self.db.save_hypothesis_run(HypothesisRun(
                id=HypothesisRun.new_id(),
                user_id=user_id,
                paper_ids=sorted(paper_ids),
                research_question=research_question,
                hypotheses=[h.to_dict() for h in hypotheses],
                grounding=grounding,
            ))
        except Exception as e:
            log.warning(f"Hypothesis run save failed (non-fatal): {e}")
