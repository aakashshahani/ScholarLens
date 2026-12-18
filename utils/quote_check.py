"""Check that a quote the model returned really appears in the paper.

A claim is the model's paraphrase; the quote is what ties it to the paper.
The model is asked to copy one passage verbatim, and this module decides,
without the model, whether it did. Matching forgives what PDF extraction does
to text and nothing else: whitespace, hyphens and quote marks are dropped on
both sides (so line breaks, words hyphenated across lines, curly quotes and
ligatures do not matter), while letters, digits and symbols such as < = % .
must match exactly. A reworded quote, a changed number or a flipped comparison
fails.

An ellipsis splits a quote into parts; every part must appear, in order.
"""

import re
import unicodedata

MIN_QUOTE_CHARS = 25   # normalized chars; shorter "quotes" match almost anywhere
MIN_PART_CHARS = 12    # each side of an ellipsis must still be specific

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")
_QUOTES = {
    ord("‘"): "'", ord("’"): "'", ord("‚"): "'", ord("′"): "'",
    ord("“"): '"', ord("”"): '"', ord("„"): '"', ord("″"): '"',
}
_ELLIPSIS = re.compile(r"\s*(?:\.\s*\.\s*\.|…|\[\s*\.\.\.\s*\])\s*")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)  # also expands ligatures (fi, fl)
    text = text.translate(_DASHES).translate(_QUOTES).lower()
    return re.sub(r"[\s\-'\"]+", "", text)


def quote_in_text(quote: str | None, source: str) -> bool:
    if not quote:
        return False
    parts = [p for p in (normalize(q) for q in _ELLIPSIS.split(quote)) if p]
    if not parts or sum(len(p) for p in parts) < MIN_QUOTE_CHARS:
        return False
    if len(parts) > 1 and any(len(p) < MIN_PART_CHARS for p in parts):
        return False
    haystack = normalize(source)
    pos = 0
    for part in parts:
        found = haystack.find(part, pos)
        if found < 0:
            return False
        pos = found + len(part)
    return True
