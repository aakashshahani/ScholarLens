"""
Contradiction Engine Eval Harness

Loads hand-labeled claim pairs from gold_claims.json, runs each through
the production judge_pair with use_cache=False, and reports:
  - Confusion matrix (4x4)
  - Per-class precision, recall, F1
  - Overall accuracy and macro-F1
  - Category accuracy
  - Disagreement dump (the rows where the engine got it wrong)

Pairs carry `tuned_on`: the original 30 negotiation pairs were used to
iterate the prompt, so their score is in-sample. Every run reports the tuned
and held-out pairs separately, and the release gates in gates.py are judged on
held-out pairs only (written to gate_report.json).

Usage:
    python run_eval.py                  # full eval (calls LLM)
    python run_eval.py --split heldout  # only the pairs the prompt never saw
    python run_eval.py --dry-run        # print pairs, no LLM calls
    python run_eval.py --gold other.json  # use a different gold file
"""

import argparse
import hashlib
import json
import random
import sys
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

# ── Resolve imports ──────────────────────────────────────────
# The eval lives in eval/ but needs to import from the project root.
# Adjust this path to match your local layout.

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agents.contradiction_agent import Claim, ClaimPair, ContradictionAgent
from eval import gates as release_gates
from utils import llm

# ── Constants ────────────────────────────────────────────────

RELATIONSHIP_LABELS = ["contradiction", "support", "nuance", "unrelated"]
EVAL_DIR = Path(__file__).resolve().parent
DEFAULT_GOLD = EVAL_DIR / "gold_claims.json"
GATE_REPORT = EVAL_DIR / "gate_report.json"


# ── Load gold data ───────────────────────────────────────────

def _hash_split(entry_id: str, test_frac: float = 0.3) -> str:
    """Deterministic train/test assignment from the id. A given pair always
    lands in the same split without storing it, so legacy entries that predate
    the explicit `split` field stay reproducible. ~test_frac of ids -> 'test'."""
    h = int(hashlib.md5(entry_id.encode()).hexdigest(), 16)
    return "test" if (h % 100) < int(test_frac * 100) else "train"


def load_gold(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig") as f:
        data = json.load(f)
    # Validate + backfill cross-domain/split metadata. The original 30 pairs are
    # all one domain and carry no split; default them to 'negotiation_ai' and a
    # deterministic hash split so newer cross-domain pairs (which DO carry these
    # fields) can be filtered alongside them.
    for i, entry in enumerate(data):
        assert "claim_a" in entry and "claim_b" in entry, f"Entry {i} missing claim_a or claim_b"
        assert "label" in entry, f"Entry {i} missing label"
        assert entry["label"] in RELATIONSHIP_LABELS, (
            f"Entry {i} has invalid label '{entry['label']}'. "
            f"Must be one of {RELATIONSHIP_LABELS}"
        )
        # The original pairs (no domain field) are the ones the prompt was
        # tuned on; every pair added after carries its own domain.
        entry.setdefault("tuned_on", "domain" not in entry)
        entry.setdefault("domain", "negotiation_ai")
        entry.setdefault("split", _hash_split(entry["id"]))
    return data


def entry_to_pair(entry: dict) -> ClaimPair:
    """Convert a gold JSON entry into Claim and ClaimPair objects."""
    ca = entry["claim_a"]
    cb = entry["claim_b"]

    claim_a = Claim(
        id=str(uuid.uuid4()),
        paper_id=f"eval_paper_a_{entry['id']}",
        paper_title=ca["paper_title"],
        text=ca["text"],
        section=ca.get("section", "findings"),
        confidence=ca.get("confidence", "high"),
    )
    claim_b = Claim(
        id=str(uuid.uuid4()),
        paper_id=f"eval_paper_b_{entry['id']}",
        paper_title=cb["paper_title"],
        text=cb["text"],
        section=cb.get("section", "findings"),
        confidence=cb.get("confidence", "high"),
    )

    return ClaimPair(claim_a=claim_a, claim_b=claim_b, similarity=1.0)


# ── Metrics ──────────────────────────────────────────────────

def compute_metrics(
    gold_labels: list[str],
    pred_labels: list[str],
) -> dict:
    """Compute confusion matrix, per-class P/R/F1, accuracy, macro-F1."""

    # Confusion matrix: matrix[gold][pred] = count
    matrix = {g: {p: 0 for p in RELATIONSHIP_LABELS} for g in RELATIONSHIP_LABELS}
    for g, p in zip(gold_labels, pred_labels, strict=True):
        if g in matrix and p in matrix[g]:
            matrix[g][p] += 1

    # Per-class metrics
    per_class = {}
    for label in RELATIONSHIP_LABELS:
        tp = matrix[label][label]
        fp = sum(matrix[other][label] for other in RELATIONSHIP_LABELS if other != label)
        fn = sum(matrix[label][other] for other in RELATIONSHIP_LABELS if other != label)

        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

        per_class[label] = {
            "precision": round(precision, 3),
            "recall": round(recall, 3),
            "f1": round(f1, 3),
            "support": tp + fn,  # total gold instances of this class
        }

    # Overall
    correct = sum(1 for g, p in zip(gold_labels, pred_labels, strict=True) if g == p)
    accuracy = correct / len(gold_labels) if gold_labels else 0.0
    macro_f1 = sum(pc["f1"] for pc in per_class.values()) / len(per_class)

    return {
        "confusion_matrix": matrix,
        "per_class": per_class,
        "accuracy": round(accuracy, 3),
        "macro_f1": round(macro_f1, 3),
        "total": len(gold_labels),
        "correct": correct,
    }


def per_domain_breakdown(predictions: list[dict]) -> dict:
    """Macro-F1 and accuracy per domain, so cross-domain generalization is
    visible rather than hidden inside one pooled number. A model that aces the
    negotiation set but collapses on retrieval pairs should show it here."""
    by_domain: dict[str, dict] = defaultdict(lambda: {"gold": [], "pred": []})
    for p in predictions:
        by_domain[p.get("domain", "unknown")]["gold"].append(p["gold_label"])
        by_domain[p.get("domain", "unknown")]["pred"].append(p["pred_label"])
    out = {}
    for dom, d in by_domain.items():
        m = compute_metrics(d["gold"], d["pred"])
        out[dom] = {"accuracy": m["accuracy"], "macro_f1": m["macro_f1"], "n": m["total"]}
    return out


def compute_category_accuracy(
    gold_categories: list[str],
    pred_categories: list[str],
) -> dict:
    """How often the engine gets the category right, broken down by category."""
    counts = defaultdict(lambda: {"correct": 0, "total": 0})
    for g, p in zip(gold_categories, pred_categories, strict=True):
        counts[g]["total"] += 1
        if g == p:
            counts[g]["correct"] += 1

    result = {}
    for cat, vals in counts.items():
        result[cat] = {
            "accuracy": round(vals["correct"] / vals["total"], 3) if vals["total"] > 0 else 0.0,
            "correct": vals["correct"],
            "total": vals["total"],
        }
    return result


def summarize(predictions: list[dict]) -> dict:
    """Metrics, kappa and the binary tension view for a set of predictions."""
    gold = [p["gold_label"] for p in predictions]
    pred = [p["pred_label"] for p in predictions]
    return {
        "metrics": compute_metrics(gold, pred),
        "cohens_kappa": compute_cohens_kappa(gold, pred),
        "binary_tension": compute_binary_tension(gold, pred),
    }


def bootstrap_macro_f1(predictions: list[dict], n: int = 2000, seed: int = 7) -> tuple[float, float]:
    """95% percentile interval for macro-F1 by resampling pairs. On a dozen
    pairs it is wide, and that width is the honest size of the claim."""
    if not predictions:
        return (0.0, 0.0)
    rng = random.Random(seed)
    scores = []
    for _ in range(n):
        sample = [rng.choice(predictions) for _ in predictions]
        scores.append(compute_metrics([p["gold_label"] for p in sample],
                                      [p["pred_label"] for p in sample])["macro_f1"])
    scores.sort()
    return (round(scores[int(0.025 * n)], 3), round(scores[int(0.975 * n) - 1], 3))


def gate_report(predictions: list[dict]) -> dict | None:
    """Gates on the held-out pairs of this run; None when the run had none."""
    held = [p for p in predictions if not p.get("tuned_on")]
    if not held:
        return None
    summary = summarize(held)
    gs = release_gates.evaluate(summary["metrics"], summary["cohens_kappa"], summary["binary_tension"])
    return {
        "verdict": release_gates.verdict(gs),
        "n_pairs": len(held),
        "macro_f1": summary["metrics"]["macro_f1"],
        "macro_f1_95ci": bootstrap_macro_f1(held),
        "cohens_kappa": summary["cohens_kappa"],
        "gates": release_gates.as_dicts(gs),
    }


# ── Display ──────────────────────────────────────────────────

def print_confusion_matrix(matrix: dict):
    labels = RELATIONSHIP_LABELS
    # Header
    header = f"{'':>15}" + "".join(f"{label:>15}" for label in labels)
    print(header)
    print("-" * len(header))
    for gold_label in labels:
        row = f"{gold_label:>15}"
        for pred_label in labels:
            count = matrix[gold_label][pred_label]
            marker = f"[{count}]" if gold_label == pred_label else str(count)
            row += f"{marker:>15}"
        print(row)
    print()


def print_per_class(per_class: dict):
    print(f"{'class':>15}  {'prec':>7}  {'recall':>7}  {'f1':>7}  {'support':>7}")
    print("-" * 55)
    for label in RELATIONSHIP_LABELS:
        m = per_class[label]
        print(f"{label:>15}  {m['precision']:>7.3f}  {m['recall']:>7.3f}  {m['f1']:>7.3f}  {m['support']:>7}")
    print()


def print_category_accuracy(cat_acc: dict):
    print("Category accuracy:")
    for cat, vals in sorted(cat_acc.items()):
        print(f"  {cat:>20}: {vals['accuracy']:.1%}  ({vals['correct']}/{vals['total']})")
    print()


# ── Dry run ──────────────────────────────────────────────────

def dry_run(gold: list[dict]):
    print(f"=== DRY RUN: {len(gold)} pairs loaded ===\n")
    label_counts = defaultdict(int)
    for entry in gold:
        label_counts[entry["label"]] += 1
        print(f"[{entry['id']}] label={entry['label']}  category={entry.get('category', '?')}")
        print(f"  A: \"{entry['claim_a']['text'][:90]}...\"")
        print(f"     ({entry['claim_a']['paper_title']})")
        print(f"  B: \"{entry['claim_b']['text'][:90]}...\"")
        print(f"     ({entry['claim_b']['paper_title']})")
        if entry.get("notes"):
            print(f"  notes: {entry['notes']}")
        print()

    print("Label distribution:")
    for label in RELATIONSHIP_LABELS:
        print(f"  {label:>15}: {label_counts.get(label, 0)}")
    print(f"\nTotal: {len(gold)} pairs")


# ── Main eval loop ───────────────────────────────────────────

def run_eval(gold: list[dict]) -> dict:
    """
    Run each gold pair through judge_pair(use_cache=False).
    Returns full results dict with metrics and disagreements.
    """
    # The agent is instantiated but we never call extract_claims or
    # find_claim_pairs — we bypass Stage 1 entirely.
    agent = ContradictionAgent()
    llm.reset_session_tally()

    gold_labels = []
    pred_labels = []
    gold_categories = []
    pred_categories = []
    disagreements = []
    all_predictions = []

    print(f"Running eval on {len(gold)} pairs...\n")

    for entry in gold:
        pair = entry_to_pair(entry)
        gold_label = entry["label"]
        gold_cat = entry.get("category", "unknown")

        print(f"  [{entry['id']}] {gold_label:>15} ... ", end="", flush=True)

        result = agent.judge_pair(pair, use_cache=False)

        pred_label = result.relationship
        pred_cat = result.category

        gold_labels.append(gold_label)
        pred_labels.append(pred_label)
        gold_categories.append(gold_cat)
        pred_categories.append(pred_cat)

        match = "✓" if pred_label == gold_label else "✗"
        print(f"predicted={pred_label:>15}  {match}")

        prediction_record = {
            "id": entry["id"],
            "domain": entry.get("domain", "unknown"),
            "split": entry.get("split", "unknown"),
            "tuned_on": entry.get("tuned_on", False),
            "gold_label": gold_label,
            "pred_label": pred_label,
            "gold_category": gold_cat,
            "pred_category": pred_cat,
            "correct": pred_label == gold_label,
            "explanation": result.explanation,
            "claim_a_text": entry["claim_a"]["text"],
            "claim_b_text": entry["claim_b"]["text"],
            "claim_a_paper": entry["claim_a"]["paper_title"],
            "claim_b_paper": entry["claim_b"]["paper_title"],
        }
        all_predictions.append(prediction_record)

        if pred_label != gold_label:
            disagreement = {
                **prediction_record,
                "gold_notes": entry.get("notes", ""),
                "engine_resolution": result.resolution,
                "engine_stronger_evidence": result.stronger_evidence,
            }
            disagreements.append(disagreement)

    # Compute metrics
    metrics = compute_metrics(gold_labels, pred_labels)
    cat_accuracy = compute_category_accuracy(gold_categories, pred_categories)
    kappa = compute_cohens_kappa(gold_labels, pred_labels)
    binary = compute_binary_tension(gold_labels, pred_labels)
    per_domain = per_domain_breakdown(all_predictions)
    by_set = {
        name: summarize(subset) | {"n": len(subset)}
        for name, subset in (
            ("tuned (in-sample)", [p for p in all_predictions if p["tuned_on"]]),
            ("held-out", [p for p in all_predictions if not p["tuned_on"]]),
        ) if subset
    }

    return {
        "by_set": by_set,
        "gate_report": gate_report(all_predictions),
        "cost": llm.session_tally(),
        "metrics": metrics,
        "category_accuracy": cat_accuracy,
        "cohens_kappa": kappa,
        "binary_tension": binary,
        "per_domain": per_domain,
        "disagreements": disagreements,
        "predictions": all_predictions,
        "run_time": datetime.now(UTC).isoformat(),
        "gold_file": str(DEFAULT_GOLD),
        "num_pairs": len(gold),
    }


def compute_cohens_kappa(gold_labels: list[str], pred_labels: list[str]) -> float:
    """
    Cohen's kappa: agreement above chance. Robust to class imbalance in a way
    raw accuracy is not. Ranges -1 to 1; >0.6 substantial, >0.8 near-perfect.
    """
    from collections import Counter
    n = len(gold_labels)
    if n == 0:
        return 0.0
    observed = sum(1 for g, p in zip(gold_labels, pred_labels, strict=True) if g == p) / n
    gold_counts = Counter(gold_labels)
    pred_counts = Counter(pred_labels)
    all_labels = set(gold_labels) | set(pred_labels)
    expected = sum(
        (gold_counts.get(lbl, 0) / n) * (pred_counts.get(lbl, 0) / n)
        for lbl in all_labels
    )
    if expected == 1.0:
        return 1.0
    return round((observed - expected) / (1 - expected), 3)


def compute_binary_tension(gold_labels: list[str], pred_labels: list[str]) -> dict:
    """
    Collapse the 4-way problem into the binary the product cares about:
    is there TENSION between the claims or not?
      Tension    = {contradiction, nuance}
      No tension = {support, unrelated}
    Far more stable than 4-way macro-F1 because the hardest boundary
    (contradiction vs nuance) is collapsed into one bucket.
    """
    def to_binary(lbl: str) -> str:
        return "tension" if lbl in ("contradiction", "nuance") else "no_tension"
    gb = [to_binary(g) for g in gold_labels]
    pb = [to_binary(p) for p in pred_labels]
    tp = sum(1 for g, p in zip(gb, pb, strict=True) if g == "tension" and p == "tension")
    fp = sum(1 for g, p in zip(gb, pb, strict=True) if g == "no_tension" and p == "tension")
    fn = sum(1 for g, p in zip(gb, pb, strict=True) if g == "tension" and p == "no_tension")
    tn = sum(1 for g, p in zip(gb, pb, strict=True) if g == "no_tension" and p == "no_tension")
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    accuracy = (tp + tn) / len(gb) if gb else 0.0
    return {
        "tension_precision": round(precision, 3),
        "tension_recall": round(recall, 3),
        "tension_f1": round(f1, 3),
        "binary_accuracy": round(accuracy, 3),
        "confusion": {"tp": tp, "fp": fp, "fn": fn, "tn": tn},
    }


# ── Entry point ──────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Contradiction engine eval harness")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print loaded pairs without calling the LLM",
    )
    parser.add_argument(
        "--gold",
        type=str,
        default=str(DEFAULT_GOLD),
        help="Path to gold claims JSON file",
    )
    parser.add_argument(
        "--split",
        choices=["all", "train", "test", "heldout"],
        default="all",
        help="Evaluate only one split (default: all). 'heldout' is every pair the "
             "prompt was never tuned on; tune on train, report on test.",
    )
    parser.add_argument(
        "--domain",
        type=str,
        default=None,
        help="Filter to a single domain (e.g. negotiation_ai, information_retrieval).",
    )
    args = parser.parse_args()

    gold_path = Path(args.gold)
    if not gold_path.exists():
        print(f"Gold file not found: {gold_path}")
        sys.exit(1)

    gold = load_gold(gold_path)

    if args.split == "heldout":
        gold = [g for g in gold if not g["tuned_on"]]
    elif args.split != "all":
        gold = [g for g in gold if g["split"] == args.split]
    if args.domain:
        gold = [g for g in gold if g["domain"] == args.domain]
    if not gold:
        print(f"No pairs match split={args.split} domain={args.domain}.")
        sys.exit(1)
    print(f"Evaluating {len(gold)} pairs (split={args.split}, domain={args.domain or 'all'})")

    if args.dry_run:
        dry_run(gold)
        return

    # Full eval
    results = run_eval(gold)

    # Print results
    print("\n" + "=" * 60)
    print("RESULTS")
    print("=" * 60 + "\n")

    print(f"Accuracy: {results['metrics']['accuracy']:.1%}  "
          f"({results['metrics']['correct']}/{results['metrics']['total']})")
    print(f"Macro F1: {results['metrics']['macro_f1']:.3f}")
    print(f"Cohen's kappa: {results['cohens_kappa']:.3f}  "
          f"(agreement above chance; >0.6 substantial)\n")

    bt = results["binary_tension"]
    print("Binary tension mode (contradiction+nuance vs support+unrelated):")
    print(f"  tension F1: {bt['tension_f1']:.3f}   "
          f"precision: {bt['tension_precision']:.3f}   "
          f"recall: {bt['tension_recall']:.3f}")
    print(f"  binary accuracy: {bt['binary_accuracy']:.1%}\n")

    print("Confusion matrix (rows=gold, cols=predicted):")
    print_confusion_matrix(results["metrics"]["confusion_matrix"])

    print_per_class(results["metrics"]["per_class"])
    print_category_accuracy(results["category_accuracy"])

    # Per-domain breakdown — shows whether the engine generalizes beyond the
    # domain the prompt was tuned on, or just memorized its quirks.
    if len(results["per_domain"]) > 1:
        print("Per-domain (generalization):")
        for dom, m in sorted(results["per_domain"].items()):
            print(f"  {dom:>22}: macro-F1 {m['macro_f1']:.3f}  "
                  f"acc {m['accuracy']:.1%}  (n={m['n']})")
        print()

    # Tuned vs held-out: the in-sample number is never the headline.
    if len(results["by_set"]) > 1:
        print("By set:")
        for name, sub in results["by_set"].items():
            print(f"  {name:>18}: macro-F1 {sub['metrics']['macro_f1']:.3f}  "
                  f"kappa {sub['cohens_kappa']:.3f}  (n={sub['n']})")
        print()

    report = results["gate_report"]
    if report:
        lo, hi = report["macro_f1_95ci"]
        print(f"Release gates on {report['n_pairs']} held-out pairs: {report['verdict']}  "
              f"(macro-F1 {report['macro_f1']:.3f}, 95% bootstrap {lo:.3f} to {hi:.3f})")
        for g in report["gates"]:
            mark = {True: "pass", False: "FAIL", None: "info"}[g["passed"]]
            print(f"  [{mark}] {g['name']:<24} {g['value']:.3f}  (min {g['threshold']:.2f})  {g['why']}")
        print()

    cost = results["cost"]
    print(f"Cost of this run: ${cost['cost_usd']:.4f} over {cost['calls']} calls "
          f"({cost['input_tokens']:,} input / {cost['output_tokens']:,} output tokens)\n")

    # Disagreements
    n_disagree = len(results["disagreements"])
    if n_disagree > 0:
        print(f"Disagreements: {n_disagree} pairs\n")
        for d in results["disagreements"]:
            print(f"  [{d['id']}] gold={d['gold_label']}  pred={d['pred_label']}")
            print(f"    A: \"{d['claim_a_text'][:80]}...\"")
            print(f"    B: \"{d['claim_b_text'][:80]}...\"")
            print(f"    Engine says: {d['explanation'][:120]}")
            if d["gold_notes"]:
                print(f"    Your note:   {d['gold_notes'][:120]}")
            print()
    else:
        print("No disagreements — perfect run.\n")

    # Save to files
    disagree_path = EVAL_DIR / "disagreements.json"
    with open(disagree_path, "w", encoding="utf-8") as f:
        json.dump(results["disagreements"], f, indent=2, ensure_ascii=False)
    print(f"Disagreements saved to: {disagree_path}")

    results_path = EVAL_DIR / "results.json"
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump({
            "metrics": results["metrics"],
            "category_accuracy": results["category_accuracy"],
            "cohens_kappa": results["cohens_kappa"],
            "binary_tension": results["binary_tension"],
            "by_set": {k: {"metrics": v["metrics"], "cohens_kappa": v["cohens_kappa"], "n": v["n"]}
                       for k, v in results["by_set"].items()},
            "cost": results["cost"],
            "run_time": results["run_time"],
            "num_pairs": results["num_pairs"],
            "num_disagreements": len(results["disagreements"]),
        }, f, indent=2, ensure_ascii=False)
    print(f"Metrics saved to:       {results_path}")

    if report:
        with open(GATE_REPORT, "w", encoding="utf-8") as f:
            json.dump({**report, "model": settings_model(), "run_time": results["run_time"],
                       "cost": results["cost"]}, f, indent=2, ensure_ascii=False)
        print(f"Gate report saved to:   {GATE_REPORT}")


def settings_model() -> str:
    from config import settings
    return settings.anthropic_model


if __name__ == "__main__":
    main()
