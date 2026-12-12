"""The ML gate: may this classifier be deployed? Scores its held-out predictions against fixed thresholds.

The pipeline's evaluate step classifies every message of the held-out users (user_11 and
user_12, never used to tune anything) and saves one JSON line per message
(experiments/classifier_tuning writes predictions.jsonl). This script reads that file, computes
the metrics below and compares each with its threshold. It writes validation.json next to it and
exits 0 only if every check passes; the pipeline's validate step runs it, so a failing check
fails the run and the deploy step never starts. docs/ml_workflow.md explains every number.

Plain Python, standard library only: the pipeline embeds this file's source in the compiled
pipeline (`python -c`), so the gate that ran is always recorded with the run. Locally:

    python gate.py --predictions predictions.jsonl [--out validation.json]
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

LABELS = ["new_request", "proposed_times", "acceptance", "reschedule", "assistant_handoff", "none"]
SCHEDULING_LABELS = [label for label in LABELS if label != "none"]

# Minimum value of each metric for a deploy. Set slightly below today's held-out scores
# (prod_v1, rules 1.5, 150 messages; README "Results" and docs/ml_workflow.md), so a change has
# to be about as good as what runs now, while one unlucky message doesn't block a deploy.
THRESHOLDS = {
    # Correct label on scheduling emails (true label is one of the five scheduling labels).
    # Today 1.000 (131 of 131). 0.95 allows up to 6 mistakes.
    "scheduling_label_recall": 0.95,
    # Label "none" kept on the hard negatives (true label none: cold sales asks, announcements,
    # automated confirmations, "still on?" check-ins, all mentioning dates or times).
    # Today 1.000 (19 of 19). 0.90 allows 1 mistake.
    "hard_negative_accuracy": 0.90,
    # Mean F1 over the six labels, so a rare label (assistant_handoff has 3) counts as much as a
    # common one. Today 1.000. 0.95 allows one rare-label mistake, not two.
    "label_macro_f1": 0.95,
    # Emails that need a reply, flagged as needing one (missing one is Fixture's worst failure).
    # Today 0.961 (49 of 51). 0.94 allows one more miss than today.
    "needs_response_recall": 0.94,
}
# The run must be complete: every held-out message scored, no model call failed.
MIN_MESSAGES = 100
MAX_FAILURES = 0


def read_predictions(path: Path) -> list[dict]:
    """One dict per message; raises ValueError for a file that isn't predictions."""
    predictions = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        record = json.loads(line)
        missing = {"true_label", "label", "true_needs_response", "needs_response"} - set(record)
        if missing:
            raise ValueError(f"line {number}: missing {sorted(missing)}")
        predictions.append(record)
    return predictions


def f1(tp: int, fp: int, fn: int) -> float:
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def ratio(numerator: int, denominator: int) -> float | None:
    """None when there is nothing to measure (counts as a failed check, never a pass)."""
    return numerator / denominator if denominator else None


def metrics(predictions: list[dict]) -> dict:
    """Every number the gate checks, plus the counts behind them (all saved in validation.json)."""
    scored = [p for p in predictions if p.get("error") is None and p["label"] is not None]
    pairs = [(p["true_label"], p["label"]) for p in scored]

    scheduling = [(t, p) for t, p in pairs if t in SCHEDULING_LABELS]
    negatives = [(t, p) for t, p in pairs if t == "none"]

    # Per-label F1, over the labels that occur in the truth or the predictions.
    per_label = {}
    for label in LABELS:
        tp = sum(t == label and p == label for t, p in pairs)
        fp = sum(t != label and p == label for t, p in pairs)
        fn = sum(t == label and p != label for t, p in pairs)
        if tp + fp + fn:
            per_label[label] = {"f1": round(f1(tp, fp, fn), 4), "support": tp + fn,
                                "recall": round(tp / (tp + fn), 4) if tp + fn else None}

    needs = [p for p in scored if p["true_needs_response"]]
    return {
        "messages": len(predictions),
        "scored": len(scored),
        "failures": len(predictions) - len(scored),
        "label_accuracy": ratio(sum(t == p for t, p in pairs), len(pairs)),
        "scheduling_label_recall": ratio(sum(t == p for t, p in scheduling), len(scheduling)),
        "scheduling_messages": len(scheduling),
        "hard_negative_accuracy": ratio(sum(p == "none" for _, p in negatives), len(negatives)),
        "hard_negatives": len(negatives),
        "label_macro_f1": (sum(v["f1"] for v in per_label.values()) / len(per_label)) if per_label else None,
        "per_label": per_label,
        "needs_response_recall": ratio(sum(bool(p["needs_response"]) for p in needs), len(needs)),
        "needs_response_true": len(needs),
        "label_confusion": {f"{t} -> {p}": n for (t, p), n in sorted(Counter(pairs).items()) if t != p},
    }


def validate(predictions: list[dict], thresholds: dict | None = None) -> dict:
    """{"passed": bool, "checks": [...], "metrics": {...}}. Every check must pass."""
    thresholds = {**THRESHOLDS, **(thresholds or {})}
    m = metrics(predictions)
    checks = [{"name": "complete_run", "value": m["scored"], "threshold": MIN_MESSAGES,
               "passed": m["scored"] >= MIN_MESSAGES and m["failures"] <= MAX_FAILURES,
               "detail": f"{m['scored']} scored, {m['failures']} failed (need >= {MIN_MESSAGES} and {MAX_FAILURES} failed)"}]
    for name, minimum in thresholds.items():
        value = m.get(name)
        checks.append({"name": name, "value": None if value is None else round(value, 4), "threshold": minimum,
                       "passed": value is not None and value >= minimum,
                       "detail": "nothing to measure" if value is None else f"{value:.4f} >= {minimum}"})
    return {"passed": all(c["passed"] for c in checks), "checks": checks, "metrics": m}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Fixture's ML gate: pass or fail held-out predictions.")
    parser.add_argument("--predictions", type=Path, required=True, help="predictions.jsonl from the evaluate step")
    parser.add_argument("--out", type=Path, help="write validation.json here (default: next to the predictions)")
    args = parser.parse_args(argv)
    out = args.out or args.predictions.with_name("validation.json")
    try:
        result = validate(read_predictions(args.predictions))
    except (OSError, ValueError) as error:  # no file, bad JSON, wrong fields: never a pass
        result = {"passed": False, "checks": [], "metrics": {}, "error": f"{type(error).__name__}: {error}"}
    result["thresholds"] = THRESHOLDS
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except OSError as error:
        print(f"could not write {out}: {error}", file=sys.stderr)
    for check in result["checks"]:
        print(f"{'PASS' if check['passed'] else 'FAIL'}  {check['name']:<26} {check['detail']}")
    if result.get("error"):
        print(f"FAIL  {result['error']}")
    print("GATE PASSED: the classifier may be deployed" if result["passed"]
          else "GATE FAILED: the classifier is not deployed")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
