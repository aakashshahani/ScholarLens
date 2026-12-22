"""Cleaning an abstract before it is stored."""

import re


def normalize_abstract(text: str | None) -> str:
    """
    Clean abstracts from arXiv / Semantic Scholar before storing.

    External APIs return abstracts with:
    - Embedded newlines mid-sentence (arXiv wraps at ~80 chars)
    - Multiple consecutive spaces
    - Leading/trailing whitespace

    We replace newlines with spaces and collapse runs so the abstract reads
    as a single clean paragraph. This fixes mid-word truncation in the UI
    that occurred when the truncation point landed on a newline.
    """
    if not text:
        return ""
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()
