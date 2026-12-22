"""Pure functions: no database, no network."""

import pytest

from config import settings
from utils import citations
from utils.bm25_index import BM25Index
from utils.evidence_strength import evidence_gap, score_claim
from utils.llm_json import parse_llm_json
from utils.pdf_parser import chunk_text, detect_section, estimate_tokens
from utils.sentences import first_sentence_of

# Evidence strength

def test_rct_with_statistics_outscores_a_hedged_case_study():
    strong = score_claim("A randomized controlled trial (n=600) found an effect size d=0.45, "
                         "p<0.001, 95% CI [0.3, 0.6].")
    weak = score_claim("A preliminary case study suggests the method may help.")
    assert strong.score > weak.score
    assert strong.label == "strong" and weak.label == "weak"
    assert "randomized controlled trial" in strong.signals


def test_every_point_is_explained_by_a_named_signal():
    s = score_claim("In a cohort of 1,200 patients the hazard ratio was 0.7 (p = 0.02).")
    assert s.signals and 0.0 <= s.score <= 1.0


def test_evidence_gap_names_the_better_supported_side():
    a = score_claim("Meta-analysis of 40 RCTs, n=12000, effect size 0.3, 95% CI.")
    b = score_claim("An anecdotal pilot suggests the opposite.")
    gap = evidence_gap(a, b)
    assert gap["stronger"] in ("a", "claim_a", "A") or gap.get("favours") in ("a", "A")


# BM25

def test_bm25_ranks_the_lexical_match_first():
    idx = BM25Index(["transformers fail on long sequences",
                     "convolutional networks for images",
                     "gradient descent convergence rates"])
    best = idx.query("long sequence transformers", n=1)[0]
    assert best.doc_index == 0


def test_bm25_handles_an_empty_query():
    idx = BM25Index(["a document"])
    assert idx.query("", n=3) == [] or all(m.score == 0 for m in idx.query("", n=3))


# PDF parsing helpers

@pytest.mark.parametrize("line,section", [
    ("Abstract", "abstract"),
    ("1 Introduction", "introduction"),
    ("Methods", "methods"),
    ("4. Results", "results"),
    ("References", "references"),
])
def test_headings_are_detected(line, section):
    assert (detect_section(line) or "").lower().startswith(section[:5])


def test_body_sentences_never_switch_sections():
    assert detect_section("Results show that the model generalises well to new data.") is None


def test_chunks_respect_size_and_overlap():
    from utils.pdf_parser import ExtractedPage
    words = [f"word{i}" for i in range(3000)]
    pages = [ExtractedPage(page_number=1, text=" ".join(words))]  # one long line, as some PDFs extract
    chunks = chunk_text(pages, chunk_size=settings.chunk_size, chunk_overlap=settings.chunk_overlap)
    assert len(chunks) > 1
    for c in chunks:
        assert estimate_tokens(c.text) <= settings.chunk_size * 1.3, estimate_tokens(c.text)
    # consecutive chunks share their boundary words
    first_tail = chunks[0].text.split()[-5:]
    assert all(w in chunks[1].text.split() for w in first_tail)


# LLM output parsing

@pytest.mark.parametrize("raw", [
    '{"a": 1}',
    '```json\n{"a": 1}\n```',
    'Here you go:\n{"a": 1}\nThanks',
])
def test_llm_json_survives_wrapping(raw):
    assert parse_llm_json(raw) == {"a": 1}


@pytest.mark.parametrize("raw", [
    '[{"text":"A long claim","section":"results","confidence":"high"},{"text":"C","section":"me',
    '```json\n[{"text":"A long claim","section":"results","confidence":"high"},{"text":"C}x',
])
def test_llm_json_keeps_the_complete_items_of_a_truncated_list(raw):
    assert parse_llm_json(raw) == [{"text": "A long claim", "section": "results", "confidence": "high"}]


def test_llm_json_clean_lists_and_garbage_are_unchanged():
    assert parse_llm_json('[{"a": 1}, {"a": 2}]') == [{"a": 1}, {"a": 2}]
    assert parse_llm_json('```json\n[{"a": 1}]\n```') == [{"a": 1}]
    assert parse_llm_json('[Note] {"a": 1}') == {"a": 1}
    for bad in ("no json here", '[{"text": "cut off before any object closed'):
        with pytest.raises(ValueError):
            parse_llm_json(bad)


# Relevance tiers

@pytest.mark.parametrize("distance,tier", [(0.1, "highly_relevant"), (0.4, "related"), (0.9, "tangential")])
def test_relevance_tiers(distance, tier):
    assert settings.relevance_tier(distance) == tier


# Column detection

def _two_columns(split_at: float, width: float = 612.0, rows: int = 12):
    """Block spans for a two-column page whose gutter sits at split_at."""
    left = [(54.0, split_at - 12) for _ in range(rows)]
    right = [(split_at + 12, width - 54) for _ in range(rows)]
    return left + right


@pytest.mark.parametrize("split_at", [306.0, 245.0, 360.0])
def test_column_gutter_is_found_wherever_it_is(split_at):
    from utils.pdf_parser import _find_column_split
    found = _find_column_split(_two_columns(split_at), 612.0)
    assert found is not None and abs(found - split_at) < 1.0


def test_single_column_page_is_not_split():
    from utils.pdf_parser import _find_column_split
    assert _find_column_split([(72.0, 540.0)] * 20, 612.0) is None


def test_a_full_width_title_does_not_break_detection():
    from utils.pdf_parser import _find_column_split
    spans = [(72.0, 540.0)] + _two_columns(300.0)
    assert abs(_find_column_split(spans, 612.0) - 300.0) < 1.0


def test_several_full_width_blocks_on_page_one_do_not_break_detection():
    """Title, authors, abstract and a wide caption among 16 column blocks: these
    used to count as straddlers (4/20 >= 10%) and the page read as one column."""
    from utils.pdf_parser import _find_column_split
    spans = [(72.0, 540.0)] * 4 + _two_columns(306.0, rows=8)
    found = _find_column_split(spans, 612.0)
    assert found is not None and 0.4 * 612 < found < 0.6 * 612


def test_single_column_page_with_short_headings_is_not_split():
    from utils.pdf_parser import _find_column_split
    spans = [(72.0, 540.0)] * 20 + [(72.0, 200.0)] * 3 + [(250.0, 360.0)]
    assert _find_column_split(spans, 612.0) is None


def test_page_one_reads_title_and_abstract_then_left_then_right_column(tmp_path):
    import fitz

    from utils.pdf_parser import extract_text
    doc = fitz.open()
    page = doc.new_page()  # 612 x 792
    wide = "full width line " * 6
    for y, label in ((40, "TITLE"), (70, "AUTHORS"), (100, "ABSTRACT"), (130, "KEYWORDS")):
        page.insert_textbox(fitz.Rect(72, y, 540, y + 25), f"{label} {wide}", fontsize=9)
    for i in range(8):  # one block per paragraph, as in a real paper
        y = 180 + i * 60
        page.insert_textbox(fitz.Rect(54, y, 296, y + 50), f"LEFT{i} words in the left column " * 3, fontsize=8)
        page.insert_textbox(fitz.Rect(316, y, 558, y + 50), f"RIGHT{i} words in the right column " * 3, fontsize=8)
    path = tmp_path / "page1.pdf"
    doc.save(str(path))
    text = extract_text(path.read_bytes(), max_pages=9, max_chars=99_999, min_chars=1).pages[0].text
    keys = ("TITLE", "AUTHORS", "ABSTRACT", "KEYWORDS", "LEFT0", "LEFT7", "RIGHT0", "RIGHT7")
    order = [text.index(k) for k in keys]
    assert order == sorted(order)


def test_off_centre_two_column_pdf_reads_left_column_first(tmp_path):
    """Columns split at about a third of the page: the old fixed-centre split
    saw every block as left of centre and interleaved the two columns."""
    import fitz

    from utils.pdf_parser import extract_text
    doc = fitz.open()
    page = doc.new_page()  # 612 x 792
    for top in (72, 300, 528):
        left = "\n".join(f"LEFT{top}-{i} words in the narrow left column" for i in range(8))
        right = "\n".join(f"RIGHT{top}-{i} words in the wide right column of this page" for i in range(8))
        page.insert_textbox(fitz.Rect(54, top, 196, top + 200), left, fontsize=8)
        page.insert_textbox(fitz.Rect(220, top, 560, top + 200), right, fontsize=8)
    path = tmp_path / "cols.pdf"
    doc.save(str(path))
    text = extract_text(path.read_bytes(), max_pages=9, max_chars=99_999, min_chars=1).pages[0].text
    assert text.index("LEFT528-7") < text.index("RIGHT72-0")  # whole left column before the right


# Relationship orientation

def _rel(lo, hi, stronger):
    from db import StoredRelationship
    return StoredRelationship(id="r", claim_lo=lo, claim_hi=hi, paper_a="PA", paper_b="PB",
                              relationship="contradiction", stronger_evidence=stronger)


def test_canonical_relationship_swaps_papers_and_stronger_side_with_the_claims():
    rel = _rel("z", "a", "paper_a").canonical()
    assert (rel.claim_lo, rel.claim_hi) == ("a", "z")
    assert (rel.paper_a, rel.paper_b) == ("PB", "PA")
    assert rel.stronger_evidence == "paper_b"   # still names claim "z"'s paper


def test_canonical_relationship_keeps_neither_and_sorted_input():
    assert _rel("z", "a", "neither").canonical().stronger_evidence == "neither"
    already = _rel("a", "z", "paper_a")
    assert already.canonical() == already


# Monitor cadence

def _topic(cadence, last):
    from types import SimpleNamespace
    return SimpleNamespace(cadence=cadence, last_scanned_at=last.isoformat() if last else None)


def test_weekly_topic_is_due_a_week_after_a_stamp_written_mid_run():
    from datetime import UTC, datetime, timedelta

    from jobs.run_monitor import _is_due
    now = datetime.now(UTC)
    assert _is_due(_topic("weekly", now - timedelta(days=7) + timedelta(minutes=3)))
    assert not _is_due(_topic("weekly", now - timedelta(days=3)))
    assert _is_due(_topic("weekly", None))
    assert not _is_due(_topic("paused", None))


# Paper search cache

def test_paper_search_cache_expires(monkeypatch):
    from types import SimpleNamespace

    from agents import paper_import

    class Source:
        calls = 0

        def search(self, query, n):
            Source.calls += 1
            return [SimpleNamespace(title=f"Paper {Source.calls}")]

    clock = [1000.0]
    monkeypatch.setattr(paper_import.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(paper_import, "_cache", {})
    importer = paper_import.PaperImporter()
    importer.s2 = Source()
    importer.search_with_status("cache ttl query", ["semantic_scholar"])
    importer.search_with_status("cache ttl query", ["semantic_scholar"])
    assert Source.calls == 1                       # served from the cache
    clock[0] += paper_import._CACHE_TTL_SECONDS + 1
    results, _ = importer.search_with_status("cache ttl query", ["semantic_scholar"])
    assert Source.calls == 2 and results[0].title == "Paper 2"


# BibTeX export

def test_bibtex_survives_blank_author_and_title():
    from types import SimpleNamespace

    paper = SimpleNamespace(authors=["  "], year=2024, title="   ", doi=None, arxiv_id=None, abstract="",
                            source="upload", filename="x.pdf", id="p1")
    assert "@" in citations.format_bibtex(paper)


# Headlines cut from the judge's explanation

@pytest.mark.parametrize("text, first", [
    # The dashboard used to show "Trucey vs" and "The effect was 0".
    ("Trucey vs. ACE. Trucey: AI coaching helps psychology not tactics. ACE improves prices.",
     "Trucey vs. ACE. Trucey: AI coaching helps psychology not tactics"),
    ("The effect was 0.45 in both trials. The second was larger.", "The effect was 0.45 in both trials"),
    ("Wei et al. (2022) report a sharp jump at scale. Others do not.",
     "Wei et al. (2022) report a sharp jump at scale"),
    ("The first study found no effect at all. J. Smith disagrees.", "The first study found no effect at all"),
    ("One sentence without an end", "One sentence without an end"),
    ("", ""),
])
def test_the_first_sentence_is_a_whole_sentence(text, first):
    assert first_sentence_of(text) == first
