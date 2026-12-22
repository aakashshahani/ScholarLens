"""How often the judge and a person gave the same label, and how sure that number is."""

import math

LABELS = ("contradiction", "nuance", "support", "unrelated")


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% range for a proportion. Unlike the usual formula it still works for small counts
    and for 0% or 100%."""
    if n == 0:
        return None
    p = k / n
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, mid - half), min(1.0, mid + half)


def kappa(rows: list[dict]) -> float | None:
    """Cohen's kappa: agreement beyond what two people labelling at random, with these same
    totals, would reach. None when it is undefined (only one label was ever used)."""
    n = sum(r["n"] for r in rows)
    if n == 0:
        return None
    observed = sum(r["n"] for r in rows if r["judge"] == r["mine"]) / n
    chance = sum(
        sum(r["n"] for r in rows if r["judge"] == label) * sum(r["n"] for r in rows if r["mine"] == label)
        for label in LABELS) / (n * n)
    return None if chance >= 1 else (observed - chance) / (1 - chance)


def summary(rows: list[dict]) -> dict:
    n = sum(r["n"] for r in rows)
    agreed = sum(r["n"] for r in rows if r["judge"] == r["mine"])
    k = kappa(rows)
    by_verdict = []
    for label in LABELS:
        of = sum(r["n"] for r in rows if r["judge"] == label)
        if of:
            by_verdict.append({"verdict": label, "n": of, "agreed": sum(
                r["n"] for r in rows if r["judge"] == label == r["mine"])})
    return {"n": n, "agreed": agreed, "range": wilson(agreed, n), "kappa": None if k is None else round(k, 3),
            "by_verdict": by_verdict}
