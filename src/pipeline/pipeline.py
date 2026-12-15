"""The Vertex AI pipeline: rebuild the processed data from a data version, score the classifier on the
held-out users, and deploy it only if it clears the gate.

  assemble    data/base + data/generated -> data/source     (src/generate)
  ingest      data/source -> data/raw                       (src/ingest)
  preprocess  data/raw -> data/processed                    (src/preprocess)
  evaluate    classify every held-out message (users 11-12), score, log to W&B
              (experiments/classifier_tuning); saves eval/predictions.jsonl in the run folder
  validate    the ML gate (gate.py): every metric must clear its threshold, or the run fails here
  deploy      only if validate passed (and the run's `deploy` parameter is true): set the GKE
              classifier Deployment to the classifier image this pipeline was compiled with, and
              wait for the rollout

Every data step reads and writes one run folder in the DVC bucket through Vertex AI's Cloud Storage
mount (/gcs/<bucket>/...), using the same code and Data contract paths as `dvc repro` locally.
Images (and the gate's code and thresholds) are fixed when the pipeline is compiled
(run_pipeline.sh builds the images and passes their tags), so a compiled pipeline always names the
exact code it runs and the exact classifier it may deploy. docs/ml_workflow.md has the details.

Usually run through run_pipeline.sh, which builds the images, uploads the data version and calls these:
  uv run python pipeline.py compile --data-image ... --tuning-image ... --classifier-image ... --out pipeline.json
  uv run python pipeline.py submit --template pipeline.json --inputs gs://... --run-name ... [--no-deploy]
"""

import argparse
from pathlib import Path

from kfp import compiler, dsl

PROJECT_ID = "fixture-ac215-96dhbm"
WANDB_SECRET = f"projects/{PROJECT_ID}/secrets/wandb-api-key/versions/latest"
WANDB_BASE_URL = "https://api.forge.coreweave.com"

# The GKE deployment the deploy step updates (deploy/config.sh has the same names).
GKE_CLUSTER = "fixture-cluster"
GKE_REGION = "us-east1"
GKE_NAMESPACE = "fixture"
# Google's gcloud image; the deploy step installs kubectl and the GKE sign-in plugin from Google's
# apt repository if they're missing. Since late 2026 the image is slim: it ships the repository's key
# but neither the repository nor CA certificates (apt-get exited 100: "certificate verify failed",
# then "Unable to locate package"), so the script installs ca-certificates and adds the repository.
GCLOUD_IMAGE = "gcr.io/google.com/cloudsdktool/google-cloud-cli:stable"

# The gate's code (standard library only), embedded in the compiled pipeline and run with `python -c`.
GATE_SOURCE = (Path(__file__).parent / "gate.py").read_text(encoding="utf-8")

# Held-out users only, then keep the predictions and report where the validate step reads them.
# main.py exits non-zero if any model call failed, which stops the run before validate.
EVALUATE_SCRIPT = """set -e
python main.py --data-root "$0" --split eval --harness "$1" --notes "$2"
run="$(ls -td runs/*/ | head -1)"
mkdir -p "$0/eval"
cp "$run/predictions.jsonl" "$run/report.md" "$0/eval/"
"""

# Point the classifier Deployment at the validated image and wait until it serves.
DEPLOY_SCRIPT = """set -euo pipefail
image="$0"; cluster="$1"; region="$2"; project="$3"; namespace="$4"; run="$5"
if ! command -v kubectl >/dev/null || ! command -v gke-gcloud-auth-plugin >/dev/null; then
  apt-get update -qq && apt-get install -y -qq ca-certificates >/dev/null  # for https package sources
  if ! grep -rqs packages.cloud.google.com /etc/apt/sources.list /etc/apt/sources.list.d; then
    echo "deb [signed-by=/etc/apt/keyrings/google-cloud-cli.gpg] https://packages.cloud.google.com/apt cloud-sdk main" \
      > /etc/apt/sources.list.d/google-cloud-sdk.list
  fi
  apt-get update -qq && apt-get install -y -qq kubectl google-cloud-cli-gke-gcloud-auth-plugin >/dev/null
fi
gcloud container clusters get-credentials "$cluster" --region "$region" --project "$project"
kubectl -n "$namespace" set image deployment/classifier classifier="$image"
kubectl -n "$namespace" annotate deployment/classifier --overwrite \
  "fixture/validated-by=$run" "fixture/validated-image=$image"
kubectl -n "$namespace" rollout status deployment/classifier --timeout=600s
echo "deployed $image (validated by $run)"
"""


def make_pipeline(data_image: str, tuning_image: str, classifier_image: str,
                  cluster: str = GKE_CLUSTER, region: str = GKE_REGION, namespace: str = GKE_NAMESPACE):
    """The pipeline function, with the images and the deploy target fixed."""

    def uv_step(directory: str, data_dir: str, extra: str = "") -> dsl.ContainerSpec:
        # DATA_DIR points the service at the run folder, exactly as docker compose does.
        script = f'export DATA_DIR="$0" GIT_COMMIT="$1"; exec uv run --no-sync --directory /app/src/{directory} python main.py {extra}'
        return dsl.ContainerSpec(image=data_image, command=["sh", "-c", script], args=[data_dir, dsl.PIPELINE_JOB_NAME_PLACEHOLDER])

    @dsl.container_component
    def assemble(base: str, generated: str, data_dir: str):
        return dsl.ContainerSpec(
            image=data_image,
            command=["uv", "run", "--no-sync", "--directory", "/app/src/generate", "python", "main.py", "assemble"],
            args=["--base", base, "--generated", generated, "--out", dsl.ConcatPlaceholder([data_dir, "/source"])])

    @dsl.container_component
    def ingest(data_dir: str):
        return uv_step("ingest", data_dir)

    @dsl.container_component
    def preprocess(data_dir: str):
        return uv_step("preprocess", data_dir)

    @dsl.container_component
    def evaluate(data_dir: str, harness: str, notes: str):
        return dsl.ContainerSpec(image=tuning_image, command=["sh", "-c", EVALUATE_SCRIPT],
                                 args=[data_dir, harness, notes])

    @dsl.container_component
    def validate(data_dir: str):
        # Any image with Python 3.12 runs the gate; the data image is already pulled for this run.
        return dsl.ContainerSpec(image=data_image, command=["python", "-c", GATE_SOURCE],
                                 args=["--predictions", dsl.ConcatPlaceholder([data_dir, "/eval/predictions.jsonl"]),
                                       "--out", dsl.ConcatPlaceholder([data_dir, "/eval/validation.json"])])

    @dsl.container_component
    def deploy_classifier():
        return dsl.ContainerSpec(image=GCLOUD_IMAGE, command=["bash", "-c", DEPLOY_SCRIPT],
                                 args=[classifier_image, cluster, region, PROJECT_ID, namespace,
                                       dsl.PIPELINE_JOB_NAME_PLACEHOLDER])

    @dsl.pipeline(name="fixture-data-eval-deploy",
                  description="Rebuild processed data, score the classifier on held-out users, deploy it if it passes the gate")
    def fixture_pipeline(inputs: str, run_dir: str, harness: str = "harnesses/prod_v1.yaml",
                         notes: str = "pipeline run", deploy: bool = True):
        # inputs and run_dir are /gcs/<bucket>/... paths (Vertex AI mounts Cloud Storage there).
        a = assemble(base=f"{inputs}/base", generated=f"{inputs}/generated", data_dir=run_dir)
        i = ingest(data_dir=run_dir).after(a)
        p = preprocess(data_dir=run_dir).after(i)
        e = evaluate(data_dir=run_dir, harness=harness, notes=notes).after(p)
        e.set_env_variable("WANDB_API_KEY_SECRET", WANDB_SECRET)
        e.set_env_variable("WANDB_BASE_URL", WANDB_BASE_URL)
        e.set_env_variable("GOOGLE_CLOUD_PROJECT", PROJECT_ID)
        v = validate(data_dir=run_dir).after(e)
        tasks = [a, i, p, e, v]
        # A failed gate fails `validate`, and the run stops there: deploy never starts.
        with dsl.If(deploy == True, name="deploy-requested"):  # noqa: E712  (a pipeline condition, not Python)
            d = deploy_classifier().after(v)
            tasks.append(d)
        for task in tasks:
            task.set_caching_options(False)  # every run must really rebuild, rescore and recheck

    return fixture_pipeline


def submit(template: str, inputs: str, run_name: str, harness: str, notes: str, bucket: str,
           service_account: str, region: str, wait: bool, deploy: bool = True) -> str:
    """Start one pipeline run on Vertex AI. inputs is a gs:// folder holding base/ and generated/."""
    from google.cloud import aiplatform
    to_mount = lambda uri: "/gcs/" + uri.removeprefix("gs://")  # noqa: E731  (Vertex mounts buckets at /gcs)
    job = aiplatform.PipelineJob(
        display_name=run_name, template_path=template, pipeline_root=f"{bucket}/pipeline-root",
        parameter_values={"inputs": to_mount(inputs), "run_dir": to_mount(f"{bucket}/pipeline-runs/{run_name}/data"),
                          "harness": harness, "notes": notes, "deploy": deploy},
        enable_caching=False, project=PROJECT_ID, location=region)
    job.submit(service_account=service_account)
    print(f"submitted {job.resource_name}\n{job._dashboard_uri()}")
    if wait:
        job.wait()
    return job.resource_name


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("compile")
    c.add_argument("--data-image", required=True)
    c.add_argument("--tuning-image", required=True)
    c.add_argument("--classifier-image", required=True, help="the classifier image the deploy step may roll out")
    c.add_argument("--cluster", default=GKE_CLUSTER)
    c.add_argument("--cluster-region", default=GKE_REGION)
    c.add_argument("--namespace", default=GKE_NAMESPACE)
    c.add_argument("--out", default="pipeline.json")
    s = sub.add_parser("submit")
    s.add_argument("--template", required=True, help="compiled pipeline.json (local or gs://)")
    s.add_argument("--inputs", required=True, help="gs:// folder with base/ and generated/")
    s.add_argument("--run-name", required=True)
    s.add_argument("--harness", default="harnesses/prod_v1.yaml")
    s.add_argument("--notes", default="pipeline run")
    s.add_argument("--bucket", default="gs://fixture-ac215-96dhbm-dvc")
    s.add_argument("--service-account", default=f"fixture-tuning@{PROJECT_ID}.iam.gserviceaccount.com")
    s.add_argument("--region", default="us-east1")
    s.add_argument("--wait", action="store_true")
    s.add_argument("--no-deploy", action="store_true", help="score and validate only; never deploy")
    args = p.parse_args(argv)
    if args.command == "compile":
        pipeline_func = make_pipeline(args.data_image, args.tuning_image, args.classifier_image,
                                      args.cluster, args.cluster_region, args.namespace)
        compiler.Compiler().compile(pipeline_func, args.out)
        print(f"compiled {args.out}")
    else:
        submit(args.template, args.inputs, args.run_name, args.harness, args.notes, args.bucket,
               args.service_account, args.region, args.wait, deploy=not args.no_deploy)


if __name__ == "__main__":
    main()
