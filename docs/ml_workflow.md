# ML workflow: retraining, validation and deployment

How the classifier gets from new data or new code to the running app, and the gate it must pass on
the way. The classifier labels every email on the dashboard (label, `needs_response`, reason), so
it is the model whose mistakes users see first.

**What "the model" is here.** Fixture doesn't train weights. The classifier is Gemini plus a
**harness** (instructions, context window, model settings) and the **labeling rules**
(`docs/data/labeling_rules.md`). "Training" means changing the rules or the harness, and scoring the
change on generated emails whose right answers are known
([`experiments/classifier_tuning`](../experiments/classifier_tuning/README.md), tracked in W&B).
"Retraining" means running the whole pipeline again: rebuild the data from a data version, rescore
the classifier, check it against the thresholds below, and deploy it only if every check passes.

## The pipeline

[`src/pipeline/pipeline.py`](../src/pipeline/pipeline.py), a Vertex AI (Kubeflow) pipeline. Diagram:
[`design.md`](design.md#cicd-and-the-ml-gate-ms5) ([PNG](ms5/img/cicd_ml_gate.png)).

| Step | Image | What it does | Output (in `gs://fixture-ac215-96dhbm-dvc/pipeline-runs/<run>/data/`) |
|---|---|---|---|
| `assemble` | data | `data/base` + `data/generated` → `data/source` (`src/generate`) | `source/` |
| `ingest` | data | validate and dedup the threads (`src/ingest`) | `raw/threads.jsonl` |
| `preprocess` | data | clean, anonymize, one row per message (`src/preprocess`) | `processed/messages.jsonl`, `manifest.json` |
| `evaluate` | tuning | classify every message of the **held-out users** (user_11, user_12; 150 messages) with `harnesses/prod_v1.yaml`, score it, log the run to W&B (`job_type=final_eval`) | `eval/predictions.jsonl`, `eval/report.md` |
| `validate` | data | **the gate**: [`src/pipeline/gate.py`](../src/pipeline/gate.py) computes the metrics below and fails the step if any is under its threshold | `eval/validation.json` |
| `deploy` | gcloud | only if `validate` passed and the run's `deploy` parameter is true (the default): `kubectl set image deployment/classifier` to the classifier image the pipeline was compiled with, annotate it with the run's name, wait for the rollout | the GKE classifier |

Images are fixed when the pipeline is compiled (`run_pipeline.sh`): the data and tuning images by
content hash, the classifier image by commit (`deploy/build_images.sh classifier`: that commit's
code and its exact `labeling_rules.md`). The gate's code is embedded in the compiled pipeline
(`python -c <gate.py>`), so every run records exactly which gate and thresholds it used. Every
step runs with caching off: a run always rebuilds, rescores and rechecks.

The `evaluate` step scores `harnesses/prod_v1.yaml`, a copy of the production classifier's prompt
and settings (see "Limitations"). A test (`src/pipeline/test_gate.py`) fails if the cluster's
classifier settings (`deploy/k8s/configmap.yaml`: model, location, thinking budget) differ from
that harness.

## Metrics and thresholds

All four are computed on the held-out users only. Thresholds are set **slightly below today's
scores**, so a change must be about as good as what runs now, while a single unlucky message
doesn't block a deploy. "Today" is the last held-out run of the production harness (prod_v1, rules
1.5, 150 messages; README [Results](../README.md#results), W&B run `xradpjzj`): every label was
right, 2 of the 51 emails that need a reply were missed, and there was 1 false alarm.

| Metric | Definition | Today | Threshold | Allows | Why this metric |
|---|---|---|---|---|---|
| `scheduling_label_recall` | Of the emails whose true label is a scheduling label (`new_request`, `proposed_times`, `acceptance`, `reschedule`, `assistant_handoff`), the share given the right label | **1.000** (131 of 131) | **≥ 0.95** | 6 mistakes | A scheduling email with the wrong label gets the wrong next step (or none). |
| `hard_negative_accuracy` | Of the hard negatives (true label `none`: cold sales asks, event announcements, automated confirmations, "still on?" check-ins and info emails, all mentioning dates or times), the share labeled `none` | **1.000** (19 of 19) | **≥ 0.90** | 1 mistake | Treating a sales pitch as a meeting request is the classic failure without the rules (simple_v1 made 8 false alarms). Each of the 19 is worth 0.053, hence the wider margin. |
| `label_macro_f1` | Mean F1 over the six labels | **1.000** | **≥ 0.95** | one mistake on the rarest label (assistant_handoff has 3), not two | Weighs rare labels like common ones; recall alone hides a label that's over-predicted. |
| `needs_response_recall` | Of the emails that need a reply, the share flagged as needing one | **0.961** (49 of 51) | **≥ 0.94** | 3 misses (one more than today) | A missed reply is Fixture's worst failure: the user never hears about the email. |
| `complete_run` | Every held-out message scored, at least 100, no failed model call | 150, 0 failed | all scored | none | A partial run proves nothing. (`evaluate` also stops the run if any call failed.) |

Since every held-out label was right today, the three label metrics are all 1.000; the thresholds
encode "at most a handful of label mistakes, and almost none on the rare or tricky groups".

**Not gated:** false alarms (`needs_response` predicted true when it isn't). They cost the user a
glance, not a missed email; they are reported in `validation.json`, `report.md` and W&B. Overall
label accuracy is reported too, but the per-group checks above are stricter.

`gate.py` writes every metric, the per-label F1 and recall, the label confusions and each check's
result to `eval/validation.json`, and prints one PASS or FAIL line per check (visible in the Vertex
AI console's step logs). The thresholds live in one place, `THRESHOLDS` in `gate.py`; changing one
is a code change reviewed in a pull request, and `test_gate.py` checks each boundary.

**Held-out data stays held out.** The gate reads the held-out users' scores as pass or fail. If a
change fails the gate, investigate with train-split runs (`experiments/classifier_tuning`, users
01–10), never by tuning against the held-out mistakes.

## What starts a retraining run

| Trigger | How | What runs |
|---|---|---|
| **New data version** | `dvc repro` makes a new version of `data/generated` (commit `dvc.lock`, `dvc push`). Then `src/pipeline/run_pipeline.sh` (no `--direct`) uploads `data/base` and `data/generated` to `gs://…-dvc/pipeline-inputs/<version>/`, compiles the pipeline as `pipeline-templates/latest.json` and writes `<version>/READY` last. | Writing `READY` fires the Cloud Function `fixture-pipeline-trigger` (`src/pipeline/deploy_trigger.sh` deploys it once; code in `src/pipeline/trigger/main.py`), which starts `latest.json` on that data version: rebuild → evaluate → validate → deploy if it passes. |
| **Code change** (rules, harness, classifier, data code) | A pull request merged into main. The CI `deploy` job ([`.github/workflows/ci.yml`](../.github/workflows/ci.yml)) deploys the app, then checks whether the push touched `src/classifier`, `docs/data/labeling_rules.md`, `experiments/classifier_tuning`, `src/pipeline`, `src/generate`, `src/ingest`, `src/preprocess`, `dvc.lock` or `data/base.dvc`. | If it did: `run_pipeline.sh --direct --no-upload --classifier-image …/classifier:<commit>` compiles the pipeline with the classifier built from that commit and submits it on the current data version (already in the bucket). The pipeline validates and deploys that classifier only if it passes. If the data version isn't uploaded yet, the job warns and skips. |
| **By hand** | `src/pipeline/run_pipeline.sh --direct [--wait]`, or with `--no-deploy` to score and validate without deploying. | The same pipeline. |

**Status (Dec 15, 2026):** the code-change trigger is live in CI. The new-data trigger is written
and tested (`src/pipeline/trigger/`) but **not deployed**: the Cloud Functions API isn't enabled in
the project and `deploy_trigger.sh` hasn't been run, so a new data version starts a run through CI
(commit `dvc.lock`) or by hand, not by itself. The MS5 runs on Dec 15 were started by hand
(`run_pipeline.sh --direct`); the first two passed the gate and then failed in `deploy-classifier`
(Google's gcloud image no longer installed `kubectl`), fixed in #44. The run with that fix,
`fixture-data-eval-deploy-20261215154733`, passed the gate and deployed the classifier: all 7 steps
green ([evidence](evidence/ms5/README.md)).

The rest of the app deploys on every merge without the gate (its correctness is covered by the
tests in CI). The classifier's Deployment is the exception: `deploy/deploy.sh` keeps whatever image
it runs, so **only a pipeline run that passed the gate changes the classifier** (the very first
deploy, when there is no classifier yet, uses the image of the deployed commit).

When the gate fails, the run stops at `validate` (red in Vertex AI → Pipelines), the classifier
keeps running its last validated image, and `eval/validation.json` says which check failed.

## Where to see a run

- **Vertex AI → Pipelines** (project `fixture-ac215-96dhbm`, `us-east1`): each step, its logs (the
  gate's PASS/FAIL lines) and status. CI prints the run's link.
- **The run folder**: `gs://fixture-ac215-96dhbm-dvc/pipeline-runs/<run>/data/eval/`:
  `predictions.jsonl`, `report.md`, `validation.json`.
- **W&B** project `fixture-classifier`: the evaluate step's run (`final_eval`), with the harness and
  rules as artifacts and every prediction in a table.
- **The cluster**: which run deployed the classifier, and which image it runs:
  ```sh
  kubectl -n fixture get deployment classifier \
    -o jsonpath='{.metadata.annotations.fixture/validated-by}{"\n"}{.spec.template.spec.containers[0].image}{"\n"}'
  ```

Check a predictions file against the gate locally (no cloud access needed):

```sh
cd src/pipeline
uv run python gate.py --predictions ../../experiments/classifier_tuning/runs/<run>/predictions.jsonl
```

## Roll back the classifier

```sh
kubectl -n fixture rollout undo deployment/classifier                          # the previous image
deploy/deploy.sh --no-build --classifier-image <registry>/classifier:<commit>  # a specific one
```

## One-time setup (1, 3 and 4 done; 2, the new-data trigger, not deployed)

1. `experiments/classifier_tuning/cloud/setup.sh`: the `fixture-tuning@` service account the
   pipeline runs as (Vertex AI, the DVC bucket, the W&B key in Secret Manager).
2. `src/pipeline/deploy_trigger.sh`: the Cloud Function that starts a run on new data.
3. `deploy/setup_cluster.sh` (step 6): `fixture-tuning@` may update Deployments in the cluster
   (`roles/container.developer`), for the deploy step.
4. `deploy/setup_github_ci.sh`: lets the CI deploy job start pipeline runs (Vertex AI user, act as
   `fixture-tuning@`, the bucket's `pipeline-*` folders only).

## Cost

One run classifies 150 held-out messages: about $0.45 of Gemini, plus a few cents of pipeline
compute. CI starts a run only when classifier-related code changed.

## Limitations

- The gate scores the **harness** (`prod_v1.yaml`), a copy of the classifier's prompt, not the
  classifier container itself. If `src/classifier/prompt.py` changes, the harness must be updated
  in the same pull request (a new harness file, since harnesses with W&B runs are never edited).
  Model, location and thinking budget are checked by a test; the instructions are not.
- 150 held-out messages from 2 generated users: each mistake moves a metric by 0.7 to 5 points,
  and generated email is cleaner than real email (`docs/data/corpus_notes.md`). The gate catches
  regressions, not real-world accuracy.
- A new data version is gated, but the same classifier image is redeployed (data doesn't change
  the classifier); a failing gate on new data flags the problem and leaves the running classifier as is.
- Gemini itself can change behind the same model name; rerun `run_pipeline.sh --direct --no-deploy`
  to recheck without deploying.
