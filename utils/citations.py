"""A paper as BibTeX, RIS, APA, Chicago or MLA."""

import re


def _bib(text: str) -> str:
    """Plain text for a BibTeX field: LaTeX's special characters escaped, and braces dropped,
    since one without its partner breaks every entry after it."""
    text = " ".join(text.replace("\\", " ").replace("{", "").replace("}", "").split())
    return re.sub(r"([&%$#_])", r"\\\1", text)


def format_bibtex(paper) -> str:
    # split() of a blank author or title is [], so fall back instead of indexing it.
    surname = (paper.authors[0].split() or ["Unknown"])[-1] if paper.authors else "Unknown"
    key = re.sub(r"[^a-zA-Z0-9]", "", surname)
    key += str(paper.year or "")
    key += re.sub(r"[^a-zA-Z0-9]", "", ((paper.title or "").split() or [""])[0])
    authors_str = " and ".join(_bib(a) for a in paper.authors) if paper.authors else "Unknown"
    lines = [
        f"@article{{{key},",
        f'  title = {{{_bib(paper.title or "")}}},',
        f'  author = {{{authors_str}}},',
    ]
    if paper.year:
        lines.append(f'  year = {{{paper.year}}},')
    if paper.doi:
        lines.append(f'  doi = {{{paper.doi}}},')
    if paper.arxiv_id:
        lines.append(f'  eprint = {{{paper.arxiv_id}}},')
        lines.append('  archivePrefix = {arXiv},')
    if paper.abstract:
        lines.append(f'  abstract = {{{_bib(paper.abstract[:400])}}},')
    lines.append("}")
    return "\n".join(lines)


def format_ris(paper) -> str:
    lines = ["TY  - JOUR"]
    lines.append(f"TI  - {paper.title or ''}")
    for a in (paper.authors or []):
        lines.append(f"AU  - {a}")
    if paper.year:
        lines.append(f"PY  - {paper.year}")
    if paper.doi:
        lines.append(f"DO  - {paper.doi}")
    if paper.arxiv_id:
        lines.append(f"AN  - {paper.arxiv_id}")
    if paper.abstract:
        lines.append(f"AB  - {paper.abstract[:400]}")
    lines.append("ER  - ")
    return "\n".join(lines)


def _author_last_first(name: str) -> str:
    parts = name.strip().split()
    if len(parts) <= 1:
        return name
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


def format_apa(paper) -> str:
    authors = paper.authors or []
    if not authors:
        author_str = "Unknown Author"
    elif len(authors) == 1:
        author_str = _author_last_first(authors[0])
    elif len(authors) <= 6:
        parts = [_author_last_first(a) for a in authors]
        author_str = ", ".join(parts[:-1]) + ", & " + parts[-1]
    else:
        parts = [_author_last_first(a) for a in authors[:6]]
        author_str = ", ".join(parts) + ", ... " + _author_last_first(authors[-1])

    year = f"({paper.year})" if paper.year else "(n.d.)"
    title = paper.title or "Untitled"
    doi_part = f" https://doi.org/{paper.doi}" if paper.doi else (
        f" https://arxiv.org/abs/{paper.arxiv_id}" if paper.arxiv_id else ""
    )
    return f"{author_str}. {year}. {title}.{doi_part}"


def format_chicago(paper) -> str:
    authors = paper.authors or []
    if not authors:
        author_str = "Unknown Author"
    elif len(authors) == 1:
        author_str = _author_last_first(authors[0])
    elif len(authors) <= 3:
        first = _author_last_first(authors[0])
        rest = ", ".join(authors[1:])
        author_str = f"{first}, {rest}"
    else:
        author_str = _author_last_first(authors[0]) + " et al."

    year = paper.year or "n.d."
    title = paper.title or "Untitled"
    doi_part = f" https://doi.org/{paper.doi}." if paper.doi else (
        f" https://arxiv.org/abs/{paper.arxiv_id}." if paper.arxiv_id else "."
    )
    return f'{author_str}. "{title}." {year}.{doi_part}'


def format_mla(paper) -> str:
    authors = paper.authors or []
    if not authors:
        author_str = "Unknown Author"
    elif len(authors) == 1:
        author_str = _author_last_first(authors[0])
    elif len(authors) == 2:
        author_str = f"{_author_last_first(authors[0])}, and {authors[1]}"
    else:
        author_str = _author_last_first(authors[0]) + ", et al."

    title = paper.title or "Untitled"
    year = paper.year or "n.d."
    doi_part = f" {paper.doi}." if paper.doi else (
        f" arxiv.org/abs/{paper.arxiv_id}." if paper.arxiv_id else "."
    )
    return f'{author_str}. "{title}." {year}.{doi_part}'
