"""Tests for the ML gate (gate.py): the metrics, every threshold's boundary, and the command line
the pipeline's validate step runs. Predictions are made up here; no model is called."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent))

import gate  # noqa: E402

REPO = Path(__file__).resolve().parents[2]

# Today's held-out run (prod_v1, rules 1.5, users 11-12; README "Results", W&B xradpjzj): every
# label right, 2 of the 51 emails that need a reply missed, 1 false alarm.
TODAY = {"scheduling_label_recall": 1.0, "hard_negative_accuracy": 1.0, "label_macro_f1": 1.0,
         "needs_response_recall": 49 / 51}
# Its true labels: 131 scheduling emails and 19 hard negatives.
HELD_OUT = {"acceptance": 49, "proposed_times": 44, "new_request": 25, "reschedule": 10,
            "assistant_handoff": 3, "none": 19}


def held_out_run(nr_missed: int = 2, false_alarms: int = 1) -> list[dict]:
    """150 predictions shaped like today's held-out run, all labels right."""
    predictions = []
    for label, count in HELD_OUT.items():
        for _ in range(count):
            predictions.append({"true_label": label, "label": label, "error": None,
                                "true_needs_response": False, "needs_response": False})
    # 51 emails need a reply (all scheduling ones here, like most of the real ones).
    needing = [p for p in predictions if p["true_label"] != "none"][:51]
    for i, p in enumerate(needing):
        p["true_needs_response"] = True
        p["needs_response"] = i >= nr_missed
    for p in [p for p in predictions if not p["true_needs_response"]][:false_alarms]:
        p["needs_response"] = True
    return predictions


def mislabel(predictions: list[dict], true_label: str, count: int, as_label: str) -> list[dict]:
    """Change the prediction of `count` messages with this true label to `as_label`."""
    for p in [p for p in predictions if p["true_label"] == true_label][:count]:
        p["label"] = as_label
    return predictions


def check(result: dict, name: str) -> dict:
    return next(c for c in result["checks"] if c["name"] == name)


# --- Today's model passes, with the numbers we documented -----------------------------------

def test_todays_held_out_run_passes():
    result = gate.validate(held_out_run())
    assert result["passed"], [c for c in result["checks"] if not c["passed"]]
    m = result["metrics"]
    assert (m["scheduling_messages"], m["hard_negatives"], m["needs_response_true"]) == (131, 19, 51)
    for name, value in TODAY.items():
        assert m[name] == pytest.approx(value)


def test_every_threshold_is_below_todays_score_but_close():
    # "Slightly below today's": a change must be about as good as what runs now. The hard
    # negatives are the widest margin (0.10) because each of their 19 emails is worth 0.053.
    assert set(gate.THRESHOLDS) == set(TODAY)
    for name, threshold in gate.THRESHOLDS.items():
        assert TODAY[name] - 0.101 <= threshold < TODAY[name], name


# --- Each threshold's boundary ----------------------------------------------------------------

@pytest.mark.parametrize("mistakes, passed", [(6, True), (7, False)])
def test_scheduling_label_recall_allows_six_mistakes_of_131(mistakes, passed):
    predictions = mislabel(held_out_run(), "proposed_times", mistakes, "acceptance")
    assert check(gate.validate(predictions), "scheduling_label_recall")["passed"] is passed


def test_a_scheduling_email_called_none_counts_against_scheduling_recall():
    predictions = mislabel(held_out_run(), "reschedule", 7, "none")
    result = gate.validate(predictions)
    assert result["metrics"]["scheduling_label_recall"] == pytest.approx(124 / 131)
    assert not result["passed"]


@pytest.mark.parametrize("mistakes, passed", [(1, True), (2, False)])
def test_hard_negative_accuracy_allows_one_mistake_of_19(mistakes, passed):
    # A cold sales ask labeled as a meeting request is exactly the mistake this check is for.
    predictions = mislabel(held_out_run(), "none", mistakes, "new_request")
    assert check(gate.validate(predictions), "hard_negative_accuracy")["passed"] is passed


@pytest.mark.parametrize("mistakes, passed", [(1, True), (2, False)])
def test_macro_f1_allows_one_mistake_on_the_rarest_label(mistakes, passed):
    # assistant_handoff has 3 messages: macro F1 weighs it like a common label.
    predictions = mislabel(held_out_run(), "assistant_handoff", mistakes, "new_request")
    result = gate.validate(predictions)
    assert check(result, "label_macro_f1")["passed"] is passed
    assert result["metrics"]["per_label"]["assistant_handoff"]["support"] == 3


@pytest.mark.parametrize("missed, passed", [(3, True), (4, False)])
def test_needs_response_recall_allows_one_more_miss_than_today(missed, passed):
    assert check(gate.validate(held_out_run(nr_missed=missed)), "needs_response_recall")["passed"] is passed


def test_false_alarms_alone_do_not_block_a_deploy():
    # Telling the user to reply when they needn't is annoying, not unsafe: not a gate metric.
    assert gate.validate(held_out_run(false_alarms=10))["passed"]


# --- Incomplete or empty runs never pass -------------------------------------------------------

def test_a_failed_model_call_fails_the_gate():
    predictions = held_out_run()
    predictions[0].update(label=None, needs_response=None, error="APIError: 503")
    result = gate.validate(predictions)
    assert not check(result, "complete_run")["passed"] and not result["passed"]
    assert result["metrics"]["failures"] == 1


def test_too_few_messages_fails_the_gate():
    result = gate.validate(held_out_run()[:60])
    assert not check(result, "complete_run")["passed"]


def test_nothing_to_measure_is_a_failure_not_a_pass():
    no_negatives = [p for p in held_out_run() if p["true_label"] != "none"]
    result = gate.validate(no_negatives)
    hard = check(result, "hard_negative_accuracy")
    assert hard["value"] is None and not hard["passed"] and not result["passed"]


def test_confusion_lists_only_mistakes():
    predictions = mislabel(held_out_run(), "none", 1, "new_request")
    assert gate.metrics(predictions)["label_confusion"] == {"none -> new_request": 1}


# --- The command line the pipeline runs ---------------------------------------------------------

def write(path: Path, predictions: list[dict]) -> Path:
    path.write_text("".join(json.dumps(p) + "\n" for p in predictions))
    return path


def test_cli_passes_and_writes_validation_json(tmp_path, capsys):
    predictions = write(tmp_path / "predictions.jsonl", held_out_run())
    assert gate.main(["--predictions", str(predictions)]) == 0
    saved = json.loads((tmp_path / "validation.json").read_text())
    assert saved["passed"] is True and saved["thresholds"] == gate.THRESHOLDS
    assert "GATE PASSED" in capsys.readouterr().out


def test_cli_fails_with_exit_1_and_says_which_check(tmp_path, capsys):
    predictions = write(tmp_path / "predictions.jsonl", mislabel(held_out_run(), "none", 5, "new_request"))
    assert gate.main(["--predictions", str(predictions), "--out", str(tmp_path / "v.json")]) == 1
    out = capsys.readouterr().out
    assert "FAIL  hard_negative_accuracy" in out and "GATE FAILED" in out
    assert json.loads((tmp_path / "v.json").read_text())["passed"] is False


@pytest.mark.parametrize("content", [None, "not json\n", '{"label": "none"}\n'],
                         ids=["missing-file", "bad-json", "missing-fields"])
def test_cli_fails_on_unusable_predictions(tmp_path, content):
    path = tmp_path / "predictions.jsonl"
    if content is not None:
        path.write_text(content)
    assert gate.main(["--predictions", str(path)]) == 1
    saved = json.loads((tmp_path / "validation.json").read_text())
    assert saved["passed"] is False and saved["error"]


def test_the_embedded_source_runs_like_the_pipeline_runs_it(tmp_path):
    # The validate step runs `python -c <gate.py source> --predictions ... --out ...`.
    source = (Path(__file__).parent / "gate.py").read_text()
    good = write(tmp_path / "good.jsonl", held_out_run())
    bad = write(tmp_path / "bad.jsonl", held_out_run(nr_missed=10))
    run = lambda path: subprocess.run([sys.executable, "-c", source, "--predictions", str(path)],  # noqa: E731
                                      capture_output=True, text=True)
    assert run(good).returncode == 0
    failed = run(bad)
    assert failed.returncode == 1 and "needs_response_recall" in failed.stdout


# --- The gate scores what is deployed ------------------------------------------------------------

def test_gate_harness_matches_the_deployed_classifier_settings():
    # evaluate scores harnesses/prod_v1.yaml; the cluster's classifier must use the same model and
    # thinking budget, or the gate would be checking a different model than the one it deploys.
    harness = yaml.safe_load((REPO / "experiments/classifier_tuning/harnesses/prod_v1.yaml").read_text())
    config = yaml.safe_load((REPO / "deploy/k8s/configmap.yaml").read_text())["data"]
    assert config["GEMINI_MODEL"] == harness["model"]
    assert config["GOOGLE_CLOUD_LOCATION"] == harness["location"]
    assert int(config["CLASSIFIER_THINKING_BUDGET"]) == harness["thinking_budget"]
    assert harness["rules_path"] == "docs/data/labeling_rules.md"  # the file baked into the classifier image
