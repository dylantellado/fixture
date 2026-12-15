# Deploying Fixture to Kubernetes (GKE)

Fixture runs on a **GKE Autopilot** cluster in project `fixture-ac215-96dhbm`, region `us-east1`:
the same images as Docker Compose, from Artifact Registry, behind an HTTPS load balancer. Only the
web app is public; every other service is reachable inside the cluster only. Diagram and object
list: [`design.md`](design.md#deployment-on-kubernetes-ms5) ([PNG](ms5/img/deployment_gke.png)).

| Piece | Where |
|---|---|
| Manifests | [`deploy/k8s/`](../deploy/k8s/): one file per service (Deployment, Service, probes, requests and limits; HPAs on api and chat; disks for chromadb and the web app), `configmap.yaml`, `serviceaccounts.yaml` (Workload Identity), `ingress.yaml` (HTTPS), `jobs/rag-index.yaml` |
| One-time setup | [`deploy/setup_cluster.sh`](../deploy/setup_cluster.sh) (cluster, registry, IP, IAM, Workload Identity, Secrets), [`deploy/setup_github_ci.sh`](../deploy/setup_github_ci.sh) (deploys from GitHub Actions) |
| Deploy | [`deploy/deploy.sh`](../deploy/deploy.sh): build, push, `kubectl apply`, wait for the rollout; `--index` builds the demo search index |
| Check, scale, QR | [`deploy/smoke_test.sh`](../deploy/smoke_test.sh), [`deploy/scaling_demo.sh`](../deploy/scaling_demo.sh), [`deploy/make_qr.py`](../deploy/make_qr.py) |
| Tear down | [`deploy/teardown.sh`](../deploy/teardown.sh) |
| Pulumi (same infrastructure and app, as code) | [`deploy/pulumi/`](../deploy/pulumi/); see [Provision with Pulumi](#provision-with-pulumi) |
| Shared names | [`deploy/config.sh`](../deploy/config.sh) (project, region, cluster, namespace, registry, accounts) |

**Choices** (the simplest that works; each easy to change): Autopilot rather than a Standard
cluster (Google manages and scales the nodes; Workload Identity is always on); one namespace,
`fixture`; plain YAML with a few `__PLACEHOLDERS__` filled by `sed` (`deploy/render_manifests.sh`)
rather than Helm or Kustomize; the free hostname `<static IP with dashes>.sslip.io` so the
Google-managed certificate can be issued without buying a domain (set `FIXTURE_HOST` to use a real
one); the demo corpus reaches the index job through a ConfigMap (it's 600 KB of fictional email)
rather than a bucket the cluster could read.

## Prerequisites

On the machine you deploy from (a project owner's):

- `gcloud`, signed in: `gcloud auth login` and `gcloud config set project fixture-ac215-96dhbm`
- `kubectl` and the GKE auth plugin: `gcloud components install kubectl gke-gcloud-auth-plugin`
- Nothing to build images with: `deploy/deploy.sh` builds them with **Cloud Build** in the project
  (as `fixture-builder@`, set up for the classifier in MS3; about 2–4 minutes per image the first
  time), so only the source leaves your machine. `IMAGE_BUILDER=docker deploy/deploy.sh` builds
  with local Docker `buildx` instead (needs a few GB of disk; emulated and slower on an Apple
  Silicon Mac); CI uses that.
- `uv`, and DVC with the data pulled (`dvc pull`, see [`data/versions.md`](data/versions.md)), for
  the demo index
- `.env` with `SESSION_SECRET` and `TOKEN_ENCRYPTION_KEY`, and `secrets/web_credentials.json` (the
  "Fixture Web" OAuth client), as for running locally

## First deployment, in order

```sh
# 1. Cluster, registry, static IP, Workload Identity, Secrets (5-10 minutes; safe to rerun).
deploy/setup_cluster.sh
```

2. In the Google Cloud console, **Google Auth Platform → Clients → Fixture Web**, add the
   authorized redirect URI the script printed: `https://<a-b-c-d>.sslip.io/auth/callback`. If
   Google asks, add the hostname under **Branding → Authorized domains**.

```sh
# 3. Build, push and deploy every service, then build the demo search index (needs dvc pull).
dvc pull
deploy/deploy.sh --index

# 4. Wait for the certificate to become Active (15-60 minutes after the first deploy).
kubectl -n fixture get managedcertificate fixture-cert -w

# 5. Check the public app the way a visitor uses it, and save the evidence.
deploy/smoke_test.sh https://<a-b-c-d>.sslip.io

# 6. The QR code for the poster and slides (docs/ms5/qr.png).
uv run deploy/make_qr.py https://<a-b-c-d>.sslip.io

# 7. Scaling evidence (docs/evidence/ms5/scaling_demo.log).
deploy/scaling_demo.sh

# 8. Deploys from GitHub Actions on every merge to main (see "CI/CD" below).
deploy/setup_github_ci.sh
```

What `deploy/deploy.sh` does: tags every image with the commit (12 characters) and builds only
committed code (`git archive`) with Cloud Build (or `IMAGE_BUILDER=docker`), skips images that already exist, points `kubectl` at the cluster,
renders `deploy/k8s/` and applies it, then waits for each Deployment's rollout. The classifier
keeps the image it runs: only the ML gate changes it ([`ml_workflow.md`](ml_workflow.md)); on the
very first deploy it gets the deployed commit's image. With `--index`, it loads
`data/processed/messages.jsonl`, `manifest.json` and `data/source/users.json` (fictional emails)
into the ConfigMap `rag-corpus`, recreates the `rag-index` Job and waits for it.

### Sign-in and the demo mode

Google sign-in on the deployed app works only for the OAuth consent screen's **test users**
(Testing mode), and logins expire after about 7 days. Everyone else (showcase visitors) uses the
**demo mode**: open the app, choose **Chat** (or "Ask the chat about a demo mailbox" on the sign-in
page) and ask about one of the fake mailboxes. No sign-in, nothing stored. It goes frontend → chat
→ api → ChromaDB (the index the `rag-index` Job built) and Gemini, all inside the cluster.

Because anyone with the link can use it, the demo is **rate limited** by the web app
(`src/frontend/demo_limits.py`): 10 questions a minute and 100 a day per visitor (IP address), and
2,000 Gemini calls a day for all visitors together; over a limit the chat page says so and when to
try again. The limits are in the ConfigMap (`DEMO_CHAT_PER_MINUTE`, `DEMO_CHAT_PER_DAY`,
`DEMO_GEMINI_CALLS_PER_DAY`). At an event where many visitors share one Wi-Fi address, raise the
per-visitor ones:

```sh
kubectl -n fixture patch configmap fixture-config --type merge \
  -p '{"data": {"DEMO_CHAT_PER_MINUTE": "60", "DEMO_CHAT_PER_DAY": "1000"}}'
kubectl -n fixture rollout restart deployment/frontend   # the web app reads them at startup
```

(The next `deploy/deploy.sh` puts the ConfigMap's committed values back.) Today's demo usage, counts
only: `kubectl -n fixture exec deploy/frontend -- python -c "import sqlite3; print(sqlite3.connect('/data/fixture.db').execute('SELECT * FROM demo_usage ORDER BY day DESC LIMIT 3').fetchall())"`.

## Provision with Pulumi

[`deploy/pulumi/`](../deploy/pulumi/) is a Pulumi program (Python, its own uv project) that
provisions the same infrastructure as `deploy/setup_cluster.sh` and deploys the same app as
`deploy/deploy.sh`, with the same names and IAM roles. The shell scripts keep working; use either.

| Module | What it manages |
|---|---|
| `infrastructure.py` | The APIs, Artifact Registry repository `fixture`, GKE Autopilot cluster `fixture-cluster` (regular channel), global static IP `fixture-ip`, service account `fixture-gke@` with only `roles/aiplatform.user` and `roles/logging.logWriter`, the Workload Identity binding for `fixture/fixture-vertex`, and `roles/container.developer` for the pipeline's `fixture-tuning@` (setup_cluster.sh steps 1–6) |
| `application.py` | The namespace, then every `deploy/k8s/*.yaml` (Deployments, Services, HPAs, disks, ConfigMap, service accounts, Ingress and certificate) through `pulumi_kubernetes` (deploy.sh step 6) |
| `manifests.py` | Fills the YAML's placeholders exactly as `render_manifests.sh` does; the hostname comes from the static IP |
| `settings.py`, `Pulumi.dev.yaml` | The stack's config: project, region and names (nothing secret) |
| `import.json` | The existing Google Cloud resources, for `pulumi import` |

**What stays with the scripts, and why:**

- **The two Secrets** (`fixture-web-secrets`, `fixture-oauth-client`): `setup_cluster.sh` step 7
  creates them from `.env` and `secrets/`. Kept out of Pulumi because its state would then hold the
  session key, the token encryption key and the OAuth client secret (encrypted, but one more place
  to protect and one passphrase to share); the script already does this and nothing else needs them.
- **The demo index** (ConfigMap `rag-corpus` and Job `rag-index`): `deploy/deploy.sh --index`. A Job
  can't be changed in place and the corpus comes from `dvc pull`.
- **Image builds** (`deploy/build_images.sh`), **GitHub Actions setup** (`setup_github_ci.sh`) and
  **per-merge deploys**: CI still runs `deploy/deploy.sh` (CI has no access to the Pulumi state).
- **The classifier's image**: only the ML gate changes it. Pulumi needs `classifier_image` set to the
  image that runs (no default), and once the Deployment exists it ignores changes to that image.

State lives in the project's private DVC bucket, under `gs://fixture-ac215-96dhbm-dvc/pulumi`
(set in `Pulumi.yaml`; owners and editors only). It holds no secret values, so the stack uses an
empty passphrase.

### Setup (once per machine)

```sh
brew install pulumi/tap/pulumi                 # or https://www.pulumi.com/docs/install/
gcloud auth application-default login          # Pulumi's Google provider uses these credentials
gcloud components install gke-gcloud-auth-plugin
cd deploy/pulumi
export PULUMI_CONFIG_PASSPHRASE=""             # no secrets in this stack
pulumi stack select dev || pulumi stack init dev   # the backend comes from Pulumi.yaml
```

### Adopt what the scripts created (import, then preview)

The cluster and everything else already exist, so Pulumi must adopt them, not create new ones:

```sh
# 1. Google Cloud resources: read each one into the state (changes nothing in Google Cloud).
pulumi import --file import.json --generate-code=false --protect=false --yes

# 2. Pin the app to what runs now.
pulumi config set image_tag "$(kubectl -n fixture get deployment api \
  -o jsonpath='{.spec.template.spec.containers[0].image}' | sed 's/.*://')"
pulumi config set classifier_image "$(kubectl -n fixture get deployment classifier \
  -o jsonpath='{.spec.template.spec.containers[0].image}')"

# 3. See what `pulumi up` would do.
pulumi preview --diff
```

Expected preview: the Google Cloud resources show no change, or an in-place update (`~`) of a
detail such as a description or label; the Kubernetes objects show as `create` (`+`), which with
server-side apply is an **upsert of the existing object** (same name, same spec), not a new one.
There must be **no replacement** (`+-` or `replace`) anywhere. If one appears (most likely on the
cluster), stop: change `infrastructure.py` to match the real setting, or add that field to
`ignore_changes`, and preview again. Then `pulumi up`. Kubernetes objects are adopted without
`pulumi import`: the provider uses server-side apply, and `pulumi.com/patchForce` lets it take over
fields that `kubectl apply` set.

### Everyday use

```sh
cd deploy/pulumi && export PULUMI_CONFIG_PASSPHRASE=""
pulumi config set image_tag <12-character commit>   # images must exist (build_images.sh --tag)
pulumi preview --diff
pulumi up
```

CI keeps deploying each merge with `deploy/deploy.sh`, so before a preview set `image_tag` to the
commit that runs (step 2 above); otherwise the preview shows Pulumi rolling the images back to the
older tag. `pulumi config set` writes the value into `Pulumi.dev.yaml`.

### A new project from scratch

```sh
pulumi config set deploy_app false && pulumi up     # 1. infrastructure only (5-10 minutes)
deploy/setup_cluster.sh                              # 2. adds the Secrets (finds the rest already there)
deploy/build_images.sh --tag "$(git rev-parse --short=12 HEAD)"   # 3. images
pulumi config set deploy_app true
pulumi config set image_tag "$(git rev-parse --short=12 HEAD)"
pulumi config set classifier_image us-east1-docker.pkg.dev/fixture-ac215-96dhbm/fixture/classifier:<that tag>
pulumi up                                            # 4. the app; prints the url and redirect_uri
deploy/deploy.sh --no-build --index                  # 5. the demo index
```

Then add the printed `redirect_uri` to the OAuth client and validate the classifier with the
pipeline, as in "First deployment" above.

### Destroy

```sh
gh variable set DEPLOY_TO_GKE --body false           # or CI's next deploy fails
pulumi config set cluster_deletion_protection false && pulumi up
pulumi destroy
```

Like `deploy/teardown.sh`, this deletes the app (including both disks: the demo index and signed-in
users' logins and rules), the cluster and the static IP, and keeps the registry with its images, the
service account and the IAM bindings (`retain_on_delete`), and leaves the APIs on.

## Scaling

Every service but two is stateless and scales by changing its replica count. The **frontend** and
**chromadb** stay at one replica: each keeps data on a ReadWriteOnce disk (the web app's SQLite
database, the vector index), which attaches to one node, and the web app runs the background check
in-process. The **api** and **chat** have HorizontalPodAutoscalers (1 to 3 replicas at 70% CPU).

Manual scaling, up and back down (the exact commands `deploy/scaling_demo.sh` runs):

```sh
kubectl -n fixture get deployments                          # current replicas
kubectl -n fixture scale deployment/tracker --replicas=3    # scale up
kubectl -n fixture rollout status deployment/tracker
kubectl -n fixture get pods -l app=tracker -o wide          # three pods, spread over nodes
kubectl -n fixture get endpointslices -l kubernetes.io/service-name=tracker   # the Service uses all three
kubectl -n fixture scale deployment/tracker --replicas=1    # scale down
kubectl -n fixture get pods -l app=tracker                  # back to one
```

The same works for `drafter` and `classifier`. On Autopilot, new pods may wait a minute in
`Pending` while Google adds a node; that is the cluster scaling with them.

Autoscaled services: a manual `kubectl scale` on api or chat is undone by its autoscaler, so change
the autoscaler's range instead:

```sh
kubectl -n fixture get hpa                                  # current and target CPU, replicas
kubectl -n fixture patch hpa chat -p '{"spec":{"minReplicas":2}}'   # keep at least 2 (showcase)
kubectl -n fixture patch hpa chat -p '{"spec":{"minReplicas":1}}'   # back to normal
```

`deploy/scaling_demo.sh [deployment ...]` scales `tracker` and `drafter` (by default) to 3 and back
to 1, waits for each step, and saves every command and its output to
`docs/evidence/ms5/scaling_demo.log`, ending with `kubectl get hpa` and `kubectl describe hpa chat`.

## CI/CD

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs lint, every project's unit tests with
coverage, the system and API integration tests, and a manifest check on every pull request. On a
push to main (a merged pull request), once those pass, the **deploy** job:

1. gets short-lived Google credentials through **Workload Identity Federation** (no key file; the
   provider only accepts tokens for this repository's main branch);
2. runs `deploy/deploy.sh --tag <commit>`: builds and pushes the images, applies the manifests,
   waits for every rollout;
3. if the push changed the classifier, its rules or the data code, starts the Vertex AI pipeline,
   which retrains, validates and deploys the classifier only if it passes the gate
   ([`ml_workflow.md`](ml_workflow.md#what-starts-a-retraining-run)).

One-time setup, as a project owner: `deploy/setup_github_ci.sh`. It creates the workload identity
pool `github` with provider `github-actions` and the service account `fixture-github-ci@`
(Artifact Registry writer on the `fixture` repository, Kubernetes Engine developer, Vertex AI user,
may act as `fixture-tuning@`, and read/write only under `pipeline-*` in the DVC bucket), then
prints these to set in GitHub (**Settings → Secrets and variables → Actions**):

| Name | Kind | Value |
|---|---|---|
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | secret | `projects/<project number>/locations/global/workloadIdentityPools/github/providers/github-actions` |
| `GCP_SERVICE_ACCOUNT` | secret | `fixture-github-ci@fixture-ac215-96dhbm.iam.gserviceaccount.com` |
| `DEPLOY_TO_GKE` | variable | `true` (the deploy job is skipped otherwise; set it to `false` before deleting the cluster) |
| `FIXTURE_HOST` | variable | the public hostname, e.g. `34-107-217-80.sslip.io` (the CI account can't look up the static IP; a new IP after a teardown means a new value) |

## Everyday operations

```sh
kubectl -n fixture get pods,deployments,hpa                 # what runs
kubectl -n fixture logs deployment/frontend --tail 50       # a service's logs (ids and statuses, never email text)
kubectl -n fixture describe pod <pod>                       # why a pod isn't ready
kubectl -n fixture rollout undo deployment/<name>           # back to the previous image
deploy/deploy.sh --index                                    # after a new data version (dvc pull first)
```

Re-run the index whenever the demo corpus changes; the app keeps working meanwhile (the job only
replaces the collections once every embedding succeeded).

## Cost and teardown

While it runs: Autopilot bills the pods' requests (about 2 vCPU and 4 GiB in all, roughly $2.50 a
day), plus the load balancer (about $0.60 a day), two small disks and Gemini calls (about $0.003 per
classified email, about a cent per chat answer). One Autopilot cluster's management fee is covered
by GKE's free tier. Check the billing report for the real numbers.

```sh
deploy/teardown.sh --yes    # deletes the cluster, its disks and load balancer, and the static IP
```

It keeps the images, service accounts and GitHub setup; `deploy/setup_cluster.sh` and
`deploy/deploy.sh --index` bring everything back (with a new IP, so a new hostname and redirect URI).

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `https://` fails, `http://` redirects | The certificate is still `Provisioning` (`kubectl -n fixture describe managedcertificate fixture-cert`); it needs the hostname to resolve to the IP and can take an hour. |
| 502 from the load balancer | The frontend isn't ready yet, or its health check (`/health`) fails: `kubectl -n fixture get pods`, then the frontend's logs. |
| `ImagePullBackOff` | The image tag doesn't exist (run `deploy/deploy.sh` without `--no-build`) or was built for the wrong architecture (it must be `linux/amd64`). |
| `PermissionDenied` or 403 from Vertex AI in a pod | Workload Identity isn't bound yet: rerun `deploy/setup_cluster.sh` (step 5) and wait a minute; check the pod runs as `fixture-vertex`. |
| `redirect_uri_mismatch` at sign-in | The OAuth client lacks `https://<host>/auth/callback` exactly. |
| Chat says the demo mailboxes are unavailable | The index is empty: `deploy/deploy.sh --index`, then `kubectl -n fixture logs job/rag-index`. |
| `rag-corpus` too large | ConfigMaps hold at most 1 MiB; the corpus is 600 KB today. A much larger corpus needs a bucket instead. |
