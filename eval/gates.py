"""Release gates for the contradiction judge.

A change to the judge (prompt, model, output parsing) ships only if the
HELD-OUT pairs clear every gate below. Held-out means pairs the prompt was
never tuned on: the original 30 negotiation pairs were used to iterate the
prompt four times, so their score is in-sample and is reported, never gated.

Every threshold says why it is where it is. Gates run on small samples, so a
pass is necessary, not sufficient: run_eval.py also prints a bootstrap
interval on macro-F1 so a reader can see how much one pair moves it.
"""

from dataclasses import asdict, dataclass

# 0.70 sits below the in-sample 0.788 on purpose: a held-out score is expected
# to drop somewhat, and the gate should catch a collapse, not the normal
# optimism of tuning on the same pairs.
MACRO_F1_MIN = 0.70

# Agreement beyond chance. 0.60 is the bottom of "substantial" on the usual
# Landis and Koch scale; below it the labels are not trustworthy enough to
# show unreviewed.
KAPPA_MIN = 0.60

# A missed contradiction is the worst failure: silence reads as "these papers
# agree". So contradiction recall has its own, higher floor than the per-class
# floor below.
CONTRADICTION_RECALL_MIN = 0.66

# The product's headline question is "is there tension here at all"
# (contradiction or nuance vs support or unrelated). Missing real tension
# hides it from the conflict map, so that recall is held high.
TENSION_RECALL_MIN = 0.90

# No class may collapse even if the macro average passes, because an average
# can hide one class near zero while the others compensate.
CLASS_F1_FLOOR = 0.40

# Below this many gold examples a per-class number is one or two pairs of
# noise: report it, do not gate on it.
MIN_SUPPORT_TO_GATE = 3


@dataclass
class Gate:
    name: str
    value: float | None
    threshold: float
    passed: bool | None  # None: not gated (too few examples)
    why: str


def evaluate(metrics: dict, kappa: float, binary: dict) -> list[Gate]:
    per_class = metrics["per_class"]
    gates = [
        Gate("macro_f1", metrics["macro_f1"], MACRO_F1_MIN,
             metrics["macro_f1"] >= MACRO_F1_MIN, "overall quality, all four classes weighted equally"),
        Gate("cohens_kappa", kappa, KAPPA_MIN, kappa >= KAPPA_MIN, "agreement beyond chance"),
        Gate("tension_recall", binary["tension_recall"], TENSION_RECALL_MIN,
             binary["tension_recall"] >= TENSION_RECALL_MIN, "real tension is not hidden"),
    ]
    contra = per_class["contradiction"]
    gates.append(_supported_gate(
        "contradiction_recall", contra["recall"], contra["support"], CONTRADICTION_RECALL_MIN,
        "a missed contradiction reads as agreement"))
    for label, m in per_class.items():
        gates.append(_supported_gate(
            f"f1_floor:{label}", m["f1"], m["support"], CLASS_F1_FLOOR,
            "no single class collapses behind the average"))
    return gates


def _supported_gate(name: str, value: float, support: int, threshold: float, why: str) -> Gate:
    if support < MIN_SUPPORT_TO_GATE:
        return Gate(name, value, threshold, None, f"{why} (only {support} gold examples: reported, not gated)")
    return Gate(name, value, threshold, value >= threshold, why)


def verdict(gates: list[Gate]) -> str:
    gated = [g for g in gates if g.passed is not None]
    return "PASS" if gated and all(g.passed for g in gated) else "FAIL"


def as_dicts(gates: list[Gate]) -> list[dict]:
    return [asdict(g) for g in gates]
