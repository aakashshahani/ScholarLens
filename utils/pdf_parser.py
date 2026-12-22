"""
PDF text extraction and intelligent chunking.

Uses PyMuPDF (fitz) for extraction — faster than pdfplumber, gives raw text
block positions so two-column layouts are handled by geometry rather than
heuristics, and handles more PDF variants without crashing.

Column detection works by collecting all text block x-origins on a page,
finding whether they cluster into one band (single column) or two bands
(two-column). If two bands are found, blocks are sorted left-column-first,
top-to-bottom within each column, then joined. Single-column pages are sorted
top-to-bottom by y-position as usual.
"""

import re
from dataclasses import dataclass


@dataclass
class ExtractedPage:
    page_number: int
    text: str


@dataclass
class ExtractedPaper:
    pages: list[ExtractedPage]
    full_text: str
    page_count: int
    metadata: dict


@dataclass
class TextChunk:
    text: str
    chunk_index: int
    section: str | None
    page_number: int | None
    token_count: int


# ── Section Detection ────────────────────────────────────────

# Optional heading number: "4", "4.", "2.1", or IEEE-style roman "IV." (lines are lowercased).
SECTION_PATTERNS = [
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?abstract\b", "abstract"),
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?introduction\b", "introduction"),
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?(?:related\s+work|background|literature\s+review)\b", "related_work"),
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?(?:method(?:s|ology)?|approach|framework)\b", "methods"),
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?(?:experiment(?:s|al)?|evaluation|results)\b", "results"),
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?discussion\b", "discussion"),
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?(?:conclusion(?:s)?|summary)\b", "conclusion"),
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?(?:references|bibliography)\b", "references"),
    (r"^\s*(?:(?:\d+(?:\.\d+)*|[ivx]+)\.?\s+)?(?:appendix|supplementary)\b", "appendix"),
]


# Words allowed in lowercase inside a heading ("Results and Discussion").
_HEADING_CONNECTORS = {"and", "of", "the", "in", "for", "on", "to", "a", "an", "&", "with"}
_HEADING_MAX_CHARS = 80


def detect_section(line: str) -> str | None:
    """Match a line to a known paper section — but only when it looks like a
    heading, not a body sentence that happens to start with the keyword.

    "Results show that…" or "Supplementary materials are available…" must not
    switch sections: references/appendix chunks are dropped from the index, so
    one such sentence used to silently discard everything after it. A heading
    is short and whatever follows the keyword is title-cased ("Related Work",
    "Results and Discussion", "Appendix A: Proofs"), not running lowercase text.
    "Abstract" is the exception: IEEE-style "Abstract—We study…" runs inline.
    """
    stripped = line.strip()
    lowered = stripped.lower()
    for pattern, section_name in SECTION_PATTERNS:
        m = re.match(pattern, lowered)
        if not m:
            continue
        rest = stripped[m.end():].strip(" .:;-–—\t")
        if section_name == "abstract":
            # "Abstract", "Abstract.", "Abstract—We present …" — but not "Abstractive".
            return section_name if not stripped[m.end():m.end() + 1].isalpha() else None
        if len(stripped) > _HEADING_MAX_CHARS:
            return None
        words = re.findall(r"[^\s:]+", rest)
        if all(w[0].isupper() or w[0].isdigit() or w.lower() in _HEADING_CONNECTORS
               or not w[0].isalpha() for w in words):
            return section_name
        return None
    return None


# ── PDF Extraction ───────────────────────────────────────────

def _clean(text: str) -> str:
    """Post-process extracted text to fix common academic PDF artifacts.

    Deliberately conservative: PyMuPDF keeps inter-word spacing, and blanket
    camelCase / letter-digit splitting turned "ResNet50", "GPT4o", "F1" and
    "word2vec" into "Res Net 50", "GPT 4 o", "F 1", "word 2 vec" — corrupting
    exactly the method and metric names that claims and BM25 depend on."""
    text = re.sub(r"(\w)-\n\s*(\w)", r"\1\2", text)                  # hyphenation across line breaks
    text = re.sub(r"([a-z]{2,}[.;:])([A-Z][a-z])", r"\1 \2", text)    # "results.The" -> "results. The"
    text = re.sub(r"([a-z]{2,},)([a-z]{2,})", r"\1 \2", text)          # "faster,and" -> "faster, and"
    text = re.sub(r"[ \t]+", " ", text)                    # collapse spaces/tabs
    text = re.sub(r"\n{3,}", "\n\n", text)                 # collapse blank lines
    return text.strip()


_FULL_WIDTH = 0.6


def _is_full_width(x0: float, x1: float, page_width: float) -> bool:
    return x1 - x0 >= _FULL_WIDTH * page_width


def _two_column_order(blocks: list, split_x: float, page_width: float) -> list:
    """Reading order for a two-column page: full-width blocks crossing the gutter
    cut the page into bands; each band reads left column then right column, and
    each full-width block comes between the bands above and below it."""
    wide = sorted((b for b in blocks if _is_full_width(b[0], b[2], page_width) and b[0] < split_x < b[2]),
                  key=lambda b: b[1])
    wide_ids = {id(b) for b in wide}
    bands: list[list] = [[] for _ in range(len(wide) + 1)]
    for b in blocks:
        if id(b) not in wide_ids:
            bands[sum(1 for w in wide if w[1] <= b[1])].append(b)
    ordered = []
    for i, band in enumerate(bands):
        ordered += sorted((b for b in band if b[0] < split_x), key=lambda b: b[1])
        ordered += sorted((b for b in band if b[0] >= split_x), key=lambda b: b[1])
        if i < len(wide):
            ordered.append(wide[i])
    return ordered


def _find_column_split(spans: list[tuple[float, float]], page_width: float) -> float | None:
    """
    Given the horizontal extent (x0, x1) of every text block on a page, decide
    whether the page has two columns and, if so, return the x-coordinate of the
    gutter between them.

    The gutter is searched for, not assumed to be the page centre: every block
    edge in the middle 30-70% of the page is a candidate, and the candidate
    that the fewest blocks straddle wins (ties go to the more balanced split).
    The page counts as two columns when both sides hold over 20% of the blocks
    and under 10% straddle the gutter (a title or a full-width figure caption).
    The split returned is the middle of the empty band between the columns.

    A fixed centre split misreads layouts whose columns aren't symmetric: with
    columns split at 40% of the width, every right-column block starts left of
    centre and the page reads as one column, interleaving the two.

    Full-width blocks (at least 60% of the page wide: title, authors, abstract,
    wide captions) sit above or below the columns, so they don't vote. Counting
    them as straddlers made a normal page 1 (3-5 of them among 15-30 blocks)
    read as one column. They must still be the minority of the page.
    """
    if not spans:
        return None
    narrow = [(x0, x1) for x0, x1 in spans if not _is_full_width(x0, x1, page_width)]
    if len(narrow) < 4 or len(narrow) < len(spans) / 2:
        return None
    spans = narrow
    total = len(spans)
    lo, hi = page_width * 0.30, page_width * 0.70
    candidates = {page_width / 2}
    candidates.update(x for x0, x1 in spans for x in (x0, x1) if lo <= x <= hi)

    best: tuple[int, int, float] | None = None  # (straddling, imbalance, x)
    for g in candidates:
        left = sum(1 for _, x1 in spans if x1 <= g)
        right = sum(1 for x0, _ in spans if x0 >= g)
        key = (total - left - right, abs(left - right), g)
        if best is None or key < best:
            best = key
    straddling, _, g = best

    left_spans = [(x0, x1) for x0, x1 in spans if x1 <= g]
    right_spans = [(x0, x1) for x0, x1 in spans if x0 >= g]
    if len(left_spans) / total <= 0.20 or len(right_spans) / total <= 0.20 or straddling / total >= 0.10:
        return None
    left_edge = max(x1 for _, x1 in left_spans)
    right_edge = min(x0 for x0, _ in right_spans)
    return (left_edge + right_edge) / 2 if left_edge < right_edge else g


class PDFRejected(ValueError):
    """The file can't or shouldn't be ingested (status code + message for the user)."""
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _open_pdf(source):
    import fitz  # PyMuPDF
    try:
        if isinstance(source, (bytes, bytearray)):
            return fitz.open(stream=bytes(source), filetype="pdf")
        return fitz.open(str(source))
    except Exception as e:  # noqa: BLE001 — any parse failure means "not a usable PDF"
        raise PDFRejected(400, "File is not a readable PDF.") from e


def _check_page_count(doc, max_pages: int) -> None:
    if doc.page_count > max_pages:
        raise PDFRejected(400, f"This PDF has {doc.page_count} pages; the limit is {max_pages}.")


def extract_text(data: bytes, *, max_pages: int, max_chars: int, min_chars: int) -> ExtractedPaper:
    """The text of an uploaded PDF, or PDFRejected: it must open, stay under max_pages and
    max_chars, and have at least min_chars (a scanned image has none). Run it through
    utils/pdf_sandbox.py, never in the server's own process."""
    doc = _open_pdf(data)
    try:
        _check_page_count(doc, max_pages)
        metadata, pages = _extract_pages(doc, max_chars)
    except (PDFRejected, MemoryError):
        raise
    except Exception as e:  # noqa: BLE001 - a page the library can't read
        if "alloc" in str(e):
            raise MemoryError from e  # how the library says it ran out
        raise PDFRejected(400, "File is not a readable PDF.") from e
    finally:
        doc.close()
    if sum(len(p.text) for p in pages) < min_chars:
        raise PDFRejected(422, "No extractable text in this PDF (is it a scanned image?). "
                               "Upload a PDF with a text layer.")
    return ExtractedPaper(pages=pages, full_text="\n\n".join(p.text for p in pages if p.text),
                          page_count=len(pages), metadata=metadata)


def _extract_pages(doc, max_chars: int | None = None) -> tuple[dict, list[ExtractedPage]]:
    """Metadata and per-page text in reading order from an open PyMuPDF document."""
    metadata = {
        "title":   doc.metadata.get("title", ""),
        "author":  doc.metadata.get("author", ""),
        "subject": doc.metadata.get("subject", ""),
    }

    pages = []
    chars = 0
    for page_num, page in enumerate(doc):
        page_width = page.rect.width

        # get_text("blocks") returns (x0, y0, x1, y1, text, block_no, block_type)
        # block_type 0 = text, 1 = image — skip images
        raw_blocks = page.get_text("blocks")
        text_blocks = [b for b in raw_blocks if b[6] == 0 and b[4].strip()]

        if not text_blocks:
            pages.append(ExtractedPage(page_number=page_num + 1, text=""))
            continue

        split_x     = _find_column_split([(b[0], b[2]) for b in text_blocks], page_width)

        if split_x is not None:
            # Two-column: left blocks by y, then right blocks by y, banded
            # around any full-width title/abstract/caption blocks.
            ordered = _two_column_order(text_blocks, split_x, page_width)
        else:
            # Single column: sort by y-origin (top to bottom)
            ordered = sorted(text_blocks, key=lambda b: b[1])

        page_text = "\n".join(b[4].strip() for b in ordered)
        chars += len(page_text)
        if max_chars is not None and chars > max_chars:
            raise PDFRejected(400, "This PDF has more text than one paper; split it and upload the parts.")
        pages.append(ExtractedPage(page_number=page_num + 1, text=_clean(page_text)))

    return metadata, pages


# ── Chunking ─────────────────────────────────────────────────

def estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token for English."""
    return len(text) // 4


# Sections that should never be indexed. Bibliography entries and appendix
# material match on keywords but contain no substantive claims. Excluding
# them at ingestion time means they never appear in search results or
# contradiction detection, even without a post-query filter.
SKIP_SECTIONS = {"references", "appendix"}


def _line_pieces(line: str, chunk_size: int):
    """Yield the line whole when it is short, else word-aligned pieces of at
    most a quarter chunk, so a chunk never overshoots chunk_size by more."""
    max_chars = max(1, chunk_size)  # a quarter chunk: chunk_size tokens * 4 chars / 4
    if len(line) <= max_chars:
        yield line
        return
    piece: list[str] = []
    length = 0
    for word in line.split():
        if piece and length + len(word) + 1 > max_chars:
            yield " ".join(piece)
            piece, length = [], 0
        piece.append(word)
        length += len(word) + 1
    if piece:
        yield " ".join(piece)


def chunk_text(
    pages: list[ExtractedPage],
    chunk_size: int = 500,
    chunk_overlap: int = 100,
) -> list[TextChunk]:
    """
    Chunk paper text with section awareness and page tracking.

    Strategy:
    1. Walk through pages line by line, detect section boundaries via regex.
    2. Accumulate text until chunk_size tokens.
    3. On section change, flush current chunk immediately (even if under size)
       so chunks never span major structural divides.
    4. Overlap: carry the last chunk_overlap words into the next chunk so
       claims that straddle a boundary appear in full in at least one chunk.

    chunk_overlap default raised from 50 to 100 words — academic claims
    frequently run 2-3 sentences, and 50 words was too narrow to prevent
    claim splits at chunk boundaries.
    """
    chunks: list[TextChunk] = []
    current_text = ""
    current_section: str | None = None
    current_page: int | None = None
    chunk_idx = 0
    overlap_text = ""

    def _flush(text: str, section: str | None, page: int | None) -> str:
        """Append a chunk and return the overlap tail for the next chunk.
        Chunks whose section is in SKIP_SECTIONS are silently dropped —
        they are never added to the index."""
        nonlocal chunk_idx
        if not text.strip():
            return ""
        # Drop references/appendix chunks entirely — don't index them.
        if section in SKIP_SECTIONS:
            return ""  # no overlap carried forward from skipped sections
        chunks.append(TextChunk(
            text=text.strip(),
            chunk_index=chunk_idx,
            section=section,
            page_number=page,
            token_count=estimate_tokens(text),
        ))
        chunk_idx += 1
        words = text.split()
        tail = words[-chunk_overlap:] if len(words) > chunk_overlap else words
        return " ".join(tail)

    for page in pages:
        lines = page.text.split("\n") if page.text else []

        for line in lines:
            detected = detect_section(line)

            # Section boundary → flush before switching; the next chunk starts
            # on this page (not the page the previous chunk started on).
            if detected and detected != current_section and current_text.strip():
                overlap_text = _flush(current_text, current_section, current_page)
                current_text = overlap_text + " " if overlap_text else ""
                current_page = page.page_number

            if detected:
                current_section = detected

            if current_page is None:
                current_page = page.page_number

            # A line is normally short, but some PDFs extract a whole paragraph
            # or page as one line. Feed long ones in pieces, or the size check
            # below only runs after the entire line is in and one chunk ends up
            # many times chunk_size.
            for piece in _line_pieces(line, chunk_size):
                current_text += piece + " "

                # Size limit → flush mid-section
                if estimate_tokens(current_text) >= chunk_size:
                    overlap_text = _flush(current_text, current_section, current_page)
                    current_text = overlap_text + " " if overlap_text else ""
                    current_page = page.page_number

    # Flush remaining text
    if current_text.strip():
        _flush(current_text, current_section, current_page)

    return chunks
