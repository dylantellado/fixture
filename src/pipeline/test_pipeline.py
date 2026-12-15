"""Tests for the pipeline definition and the trigger. Nothing is submitted."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "trigger"))

import pipeline  # noqa: E402
from main import inputs_for  # noqa: E402  (trigger/main.py)


def compile_spec(tmp_path) -> dict:
    out = tmp_path / "p.json"
    pipeline.main(["compile", "--data-image", "img/data:1", "--tuning-image", "img/tuning:1",
                   "--classifier-image", "img/classifier:abc", "--out", str(out)])
    return json.loads(out.read_text())


def test_pipeline_compiles_with_its_steps_in_order(tmp_path):
    spec = compile_spec(tmp_path)
    tasks = spec["root"]["dag"]["tasks"]
    assert set(tasks) == {"assemble", "ingest", "preprocess", "evaluate", "validate", "condition-1"}
    assert tasks["ingest"]["dependentTasks"] == ["assemble"]
    assert tasks["preprocess"]["dependentTasks"] == ["ingest"]
    assert tasks["evaluate"]["dependentTasks"] == ["preprocess"]
    assert tasks["validate"]["dependentTasks"] == ["evaluate"]
    executors = spec["deploymentSpec"]["executors"]
    assert executors["exec-evaluate"]["container"]["image"] == "img/tuning:1"
    assert executors["exec-ingest"]["container"]["image"] == "img/data:1"
    env = {e["name"] for e in executors["exec-evaluate"]["container"]["env"]}
    assert {"WANDB_API_KEY_SECRET", "WANDB_BASE_URL"} <= env


def test_deploy_runs_only_after_the_gate_and_only_when_asked(tmp_path):
    spec = compile_spec(tmp_path)
    condition = spec["root"]["dag"]["tasks"]["condition-1"]
    # The deploy step sits under a condition that waits for validate: a failed gate fails validate,
    # which stops the run, so deploy never starts.
    assert condition["dependentTasks"] == ["validate"]
    assert condition["triggerPolicy"]["condition"] == "inputs.parameter_values['pipelinechannel--deploy'] == true"
    inner = spec["components"]["comp-condition-1"]["dag"]["tasks"]
    assert set(inner) == {"deploy-classifier"}
    # deploy defaults to true, so the trigger function's runs deploy; submit --no-deploy turns it off.
    assert spec["root"]["inputDefinitions"]["parameters"]["deploy"]["defaultValue"] is True


def test_deploy_step_rolls_out_exactly_the_compiled_classifier_image(tmp_path):
    container = compile_spec(tmp_path)["deploymentSpec"]["executors"]["exec-deploy-classifier"]["container"]
    image, cluster, region, project, namespace, _run = container["args"]
    assert (image, cluster, region, project, namespace) == (
        "img/classifier:abc", "fixture-cluster", "us-east1", "fixture-ac215-96dhbm", "fixture")
    script = container["command"][2]
    assert "set image deployment/classifier classifier=" in script and "rollout status" in script
    assert "delete" not in script  # the deploy step only ever changes the classifier's image


def test_deploy_step_can_install_kubectl_in_the_slim_gcloud_image():
    """Google's gcloud image has no CA certificates and no Google apt source (Dec 2026): apt-get
    exited 100 three times and Vertex AI reported an "internal error". The script installs
    ca-certificates first, then adds the source with the key the image ships, then installs."""
    script = pipeline.DEPLOY_SCRIPT
    certs = script.index("install -y -qq ca-certificates")
    source = script.index("https://packages.cloud.google.com/apt cloud-sdk main")
    tools = script.index("install -y -qq kubectl google-cloud-cli-gke-gcloud-auth-plugin")
    assert certs < source < tools
    assert "signed-by=/etc/apt/keyrings/google-cloud-cli.gpg" in script
    assert script.index("install -y -qq kubectl") < script.index("get-credentials")


def test_evaluate_scores_the_held_out_split_and_keeps_the_predictions(tmp_path):
    container = compile_spec(tmp_path)["deploymentSpec"]["executors"]["exec-evaluate"]["container"]
    script = container["command"][2]
    assert "--split eval" in script  # users 11-12, never used for tuning
    assert 'cp "$run/predictions.jsonl"' in script and '"$0/eval/"' in script


def test_validate_runs_the_gate_file_unchanged(tmp_path):
    container = compile_spec(tmp_path)["deploymentSpec"]["executors"]["exec-validate"]["container"]
    assert container["command"][:2] == ["python", "-c"]
    assert container["command"][2] == (Path(__file__).parent / "gate.py").read_text()


def test_submit_passes_the_deploy_switch(monkeypatch):
    captured = {}

    class FakeJob:
        resource_name = "projects/p/locations/l/pipelineJobs/x"

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def submit(self, service_account):
            captured["service_account"] = service_account

        def _dashboard_uri(self):
            return "https://console.cloud.google.com/x"

    from google.cloud import aiplatform
    monkeypatch.setattr(aiplatform, "PipelineJob", FakeJob)
    pipeline.main(["submit", "--template", "p.json", "--inputs", "gs://b/pipeline-inputs/v1", "--run-name", "r1",
                   "--no-deploy"])
    assert captured["parameter_values"]["deploy"] is False
    assert captured["parameter_values"]["inputs"] == "/gcs/b/pipeline-inputs/v1"
    assert captured["parameter_values"]["run_dir"] == "/gcs/fixture-ac215-96dhbm-dvc/pipeline-runs/r1/data"
    assert captured["service_account"].startswith("fixture-tuning@")


def test_trigger_reacts_only_to_ready_markers():
    assert inputs_for("b", "pipeline-inputs/abc-def/READY") == "gs://b/pipeline-inputs/abc-def"
    for name in ("pipeline-inputs/abc/UPLOADED", "pipeline-inputs/abc/base/users.json", "dvcstore/files/md5/ab/cd",
                 "pipeline-runs/x/data/source/READY", "pipeline-inputs//READY"):
        assert inputs_for("b", name) is None


def test_trigger_starts_the_latest_pipeline_on_a_new_data_version(monkeypatch):
    import main as trigger
    captured = {}

    class FakeJob:
        resource_name = "projects/p/locations/l/pipelineJobs/auto"

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def submit(self, service_account):
            captured["service_account"] = service_account

    from google.cloud import aiplatform
    monkeypatch.setattr(aiplatform, "PipelineJob", FakeJob)

    class Event:
        data = {"bucket": "b", "name": "pipeline-inputs/abc-def/READY"}

    trigger.on_new_data(Event())
    assert captured["template_path"] == "gs://b/pipeline-templates/latest.json"
    assert captured["parameter_values"]["inputs"] == "/gcs/b/pipeline-inputs/abc-def"
    # No "deploy" value: the pipeline's default (true) applies, so a new data version that passes
    # the gate redeploys the classifier, and one that fails stops before the deploy step.
    assert "deploy" not in captured["parameter_values"]
    assert captured["service_account"].startswith("fixture-tuning@")


def test_trigger_ignores_every_other_object(monkeypatch):
    import main as trigger
    from google.cloud import aiplatform
    monkeypatch.setattr(aiplatform, "PipelineJob", lambda **kwargs: pytest.fail("started a run"))

    class Event:
        data = {"bucket": "b", "name": "dvcstore/files/md5/ab/cdef"}

    trigger.on_new_data(Event())

