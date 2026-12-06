"""Build the read-only demo library.

Imports a small set of open-access arXiv papers into the demo account, runs
the same pipeline a user would (analysis, claims, contradiction scan, debate
clusters, hypotheses) on the server key, and leaves the account with an
unusable password so the only way in is POST /api/auth/demo.

The papers are chosen to disagree. The literature on whether language models
can correct their own reasoning, and on when chain-of-thought helps, has
papers that report opposite findings, which is the thing ScholarLens is
for. Re-running is safe: papers already in the library are skipped and
judged pairs come from the cache.

    python -m jobs.seed_demo            # build or top up the demo library
    python -m jobs.seed_demo --dry-run  # show what would be imported
"""

import argparse
import secrets
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auth  # noqa: E402
from agents import ContradictionAgent, HypothesisAgent, PaperImporter, PDFAnalysisAgent  # noqa: E402
from config import settings  # noqa: E402
from db import Database  # noqa: E402

PAPERS = [
    ("2201.11903", "Chain-of-thought prompting elicits reasoning"),
    ("2205.11916", "Zero-shot chain-of-thought (\"let's think step by step\")"),
    ("2203.11171", "Self-consistency over sampled reasoning paths"),
    ("2409.12183", "Chain-of-thought helps mainly on math and symbolic tasks"),
    ("2305.04388", "Chain-of-thought explanations can be unfaithful"),
    ("2307.13702", "Measuring faithfulness in chain-of-thought"),
    ("2303.17651", "Self-Refine: models improving their own outputs"),
    ("2303.11366", "Reflexion: verbal self-reflection for agents"),
    ("2310.01798", "LLMs cannot self-correct reasoning yet"),
]

RESEARCH_QUESTION = "When does asking a language model to reason or to check its own work actually help?"
LIBRARY_NAME = "LLM reasoning and self-correction"


def _demo_user(db: Database):
    user = db.get_user_by_email(settings.demo_email)
    if user:
        return user
    # Nobody knows this password, by design: visitors come in through
    # POST /api/auth/demo, and the account can't be signed into otherwise.
    user = db.create_user(settings.demo_email, auth.hash_password(secrets.token_urlsafe(48)))
    db.update_user_settings(user.id, library_name=LIBRARY_NAME)
    return user


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.dry_run:
        for arxiv_id, note in PAPERS:
            print(f"  arXiv:{arxiv_id}  {note}")
        return 0

    db = Database()
    importer = PaperImporter()
    analyst = PDFAnalysisAgent()
    judge = ContradictionAgent()
    hypotheses = HypothesisAgent()
    user = _demo_user(db)
    model = settings.anthropic_model
    print(f"demo account {settings.demo_email} ({user.id}), model {model}")

    for arxiv_id, _note in PAPERS:
        found = importer.lookup(arxiv_id)
        if not found:
            print(f"  ! arXiv:{arxiv_id} not found, skipping")
            continue
        if db.find_duplicate(found.title, doi=found.doi, arxiv_id=arxiv_id, user_id=user.id):
            print(f"  = {found.title[:70]} (already there)")
            continue
        pdf = importer.download_pdf(found)
        if not pdf:
            print(f"  ! no PDF for arXiv:{arxiv_id}, skipping")
            continue
        started = time.time()
        paper = analyst.ingest_pdf(pdf, filename=pdf.name, model=model, user_id=user.id)
        db.update_imported_paper(
            paper.id, title=found.title, authors=found.authors, abstract=found.abstract or "",
            year=found.year, source="arxiv", doi=found.doi, arxiv_id=arxiv_id, user_id=user.id,
        )
        analyst.analyze_paper(paper.id, model=model)
        print(f"  + {found.title[:70]} ({time.time() - started:.0f} s)")

    scope = db.list_paper_ids_for_user(user.id)
    print(f"contradiction scan over {len(scope)} papers...")
    results = judge.run_contradiction_scan(paper_ids=scope, similarity_threshold=0.5, max_pairs=120, model=model)
    tally: dict[str, int] = {}
    for r in results:
        tally[r.relationship] = tally.get(r.relationship, 0) + 1
    print(f"  {tally}")
    judge.detect_clusters(paper_ids=scope, user_id=user.id, model=model)
    made = hypotheses.generate(research_question=RESEARCH_QUESTION, paper_ids=scope,
                               num_hypotheses=5, force_refresh=True, model=model, user_id=user.id)
    print(f"{len(made)} hypotheses")
    print("done. Visitors sign in with POST /api/auth/demo.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
