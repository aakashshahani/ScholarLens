"""Splitting prose into sentences without breaking on abbreviations or decimals."""

import re

# Dots that do not end a sentence: "Trucey vs. ACE", "Wei et al. (2022)", "e.g. coaching".
_ABBREVIATION = re.compile(r"(?:\b(?i:vs|al|cf|e\.g|i\.e|etc|fig|eq|approx|dr|prof|st)|\b[A-Z])\.$")
# A label at the start ("Trucey vs. ACE.") is not yet the finding.
_MIN_WORDS = 5


def first_sentence_of(text: str) -> str:
    """The first full sentence, without its closing full stop."""
    text = " ".join((text or "").split())
    for end in re.finditer(r"[.!?](?=\s)", text):
        head = text[: end.end()]
        if _ABBREVIATION.search(head) or len(head.split()) < _MIN_WORDS:
            continue
        return head.rstrip(".")
    return text.rstrip(".")
