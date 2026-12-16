# Fixture

An autonomous scheduling assistant for students who are recruiting or networking. After you send the first email, Fixture handles the back-and-forth through a confirmed meeting and updates your calendar, without ever breaking a rule you've set. Harvard AC215 project by Dylan Tellado and Will Sherwood.

Seven Python services (FastAPI), run with Docker Compose on a laptop and on Kubernetes (GKE) in the cloud.

**Live app:** https://34-107-217-80.sslip.io (GKE; [how it's deployed](docs/deployment.md)); QR code in [`docs/ms5/qr.png`](docs/ms5/qr.png). Sign in with any
Google account (Google shows an "unverified app" warning first; see [Known issues](#known-issues-and-limitations)); the first sign-in asks for your hours and rules once ([Usage](#usage)).

## MS5: Kubernetes, CI/CD and the ML workflow

Where each Milestone 5 requirement lives. The earlier milestones are [further down](#earlier-milestones).

| Requirement | Where |
|---|---|
| App deployed to Kubernetes, public URL, QR code | A GKE Autopilot cluster in `us-east1`: [`deploy/k8s/`](deploy/k8s/) (a Deployment and Service per service with probes, requests and limits, a ConfigMap, Secrets by name only, Workload Identity for Vertex AI, an HTTPS Ingress with a Google-managed certificate, the index build as a Job). One-time setup [`deploy/setup_cluster.sh`](deploy/setup_cluster.sh), every deploy [`deploy/deploy.sh`](deploy/deploy.sh). Guide: [`docs/deployment.md`](docs/deployment.md). QR: [`deploy/make_qr.py`](deploy/make_qr.py) → [`docs/ms5/qr.png`](docs/ms5/qr.png) |
| Pulumi to provision the infrastructure and the application | [`deploy/pulumi/`](deploy/pulumi/) (Python): the GKE Autopilot cluster, Artifact Registry, static IP, Workload Identity and its IAM roles, then the namespace and every [`deploy/k8s/`](deploy/k8s/) manifest (Deployments, Services, disks, ConfigMap, Ingress). It adopts the existing resources with `pulumi import`; tests with Pulumi's mocks in CI. Guide: [Provision with Pulumi](docs/deployment.md#provision-with-pulumi) Run against the real project on Dec 15: [`pulumi_import.log`](docs/evidence/ms5/pulumi_import.log) (13 resources adopted) and [`pulumi_preview.log`](docs/evidence/ms5/pulumi_preview.log) (no change to them, no replacement) |
| Manual scaling up and down, with commands and evidence | [`docs/deployment.md#scaling`](docs/deployment.md#scaling) (the exact `kubectl scale` commands; autoscalers on api and chat); [`deploy/scaling_demo.sh`](deploy/scaling_demo.sh) saves every command and its output to [`docs/evidence/ms5/`](docs/evidence/ms5/README.md); [`deploy/load_test.sh`](deploy/load_test.sh) loads the api and records its autoscaler scaling up and back down ([`load_test.log`](docs/evidence/ms5/load_test.log)) |
| CI: unit tests for every container | [`.github/workflows/ci.yml`](.github/workflows/ci.yml) `unit-tests`: all 14 Python projects, in parallel, with coverage |
| CI: integration tests against the exposed API on every pull request | `system-test`: the real images started with Docker Compose, then [`tests/system/test_api.py`](tests/system/test_api.py) (the api's contract against a real ChromaDB) and [`test_stack.py`](tests/system/test_stack.py) over the exposed ports |
| CD: deploy to the cluster on merge to main | `deploy`: Workload Identity Federation (no key file), build and push to Artifact Registry, `kubectl apply`, wait for the rollout ([setup and GitHub secrets](docs/deployment.md#cicd)). The manifests are validated on every pull request (`manifests`) |
| Coverage of at least 70% for API and backend code; what's untested | 75–99% per project, CI fails under 70% ([`docs/testing.md#coverage`](docs/testing.md#coverage)); modules and functions without tests and why: [`docs/testing.md#untested`](docs/testing.md#untested) |
| ML workflow: preprocessing, training, evaluation; automated retraining and deployment; validation against thresholds | The Vertex AI pipeline [`src/pipeline`](src/pipeline/pipeline.py): assemble → ingest → preprocess → evaluate (held-out users) → **validate** ([`gate.py`](src/pipeline/gate.py)) → **deploy** (only if every threshold passes). A code change (classifier, rules, data code or `dvc.lock`) starts it from CI after the merge; the new-data Cloud Function is written but not deployed ([status](docs/ml_workflow.md#what-starts-a-retraining-run)). Metrics, values and reasoning: [`docs/ml_workflow.md`](docs/ml_workflow.md) |
| README: prerequisites, setup, deployment, usage, known issues | [Getting started](#getting-started), [Deploy to the cloud](#deploy-to-the-cloud-gke), [Usage](#usage), [Known issues and limitations](#known-issues-and-limitations) |
| Blog post, video script, diagrams | [`docs/ms5/blog_post.md`](docs/ms5/blog_post.md), [`docs/ms5/video_script.md`](docs/ms5/video_script.md), diagrams from [`docs/design.md`](docs/design.md) as PNGs in [`docs/ms5/img/`](docs/ms5/img/) |

**The gate's thresholds** (held-out users 11–12, 150 messages; [details](docs/ml_workflow.md#metrics-and-thresholds)):

| Metric | Today | Deploy only if |
|---|---|---|
| Recall on scheduling labels | 1.000 | ≥ 0.95 |
| Accuracy on hard negatives (non-scheduling emails that mention dates or times) | 1.000 | ≥ 0.90 |
| Label macro F1 | 1.000 | ≥ 0.95 |
| `needs_response` recall | 0.961 | ≥ 0.94 |

## Getting started

### Prerequisites

- **Docker** with Compose v2 (Docker Desktop on a Mac), and [**uv**](https://docs.astral.sh/uv/)
  (it installs Python 3.12 for each project).
- The **gcloud CLI**, signed in with an account on project `fixture-ac215-96dhbm` that may use
  Vertex AI: `gcloud auth application-default login` (the services call Gemini and embeddings with
  these credentials; there are no API keys).
- **DVC** for the data: `uv tool install "dvc[gs]==3.67.1"` (the bucket is readable by project
  owners and editors).
- `secrets/web_credentials.json`, the "Fixture Web" OAuth client, from a teammate (never commit it).
- To sign in to the web app: any Google account (the app is published but unverified, so Google shows
  a warning first). Every page except sign-in, About and Privacy needs it.
- To deploy: project owner rights, `kubectl` and `gke-gcloud-auth-plugin`
  (`gcloud components install kubectl gke-gcloud-auth-plugin`); see [Deploy to the cloud](#deploy-to-the-cloud-gke).

### Setup

1. Copy the settings template, then fill in `SESSION_SECRET` and `TOKEN_ENCRYPTION_KEY` (`.env.example` shows how):

   ```sh
   cp .env.example .env
   ```

2. Get the data. It's versioned with DVC in our private bucket (setup and rules: [`docs/data/versions.md`](docs/data/versions.md)):

   ```sh
   uv tool install "dvc[gs]==3.67.1"
   gcloud auth application-default login
   dvc pull
   ```

3. For Google sign-in, put `secrets/web_credentials.json` (from a teammate) in `secrets/`. Without
   it only the sign-in, About and Privacy pages work.

### Run locally

Run the whole pipeline and app with one command. `GIT_COMMIT` is recorded in `data/processed/run.json` (not tracked) as the commit the run started from; the exact code for a data version is recorded in `dvc.lock` (see [`docs/data/versions.md`](docs/data/versions.md#which-code-made-this-data)). The input data (data-v1, see `docs/data/corpus_notes.md`) is now in `data/source/`:

```sh
GIT_COMMIT=$(git rev-parse HEAD) docker compose up --build
```

Ran `docker compose` before `dvc pull`? On Linux, Docker created the data folders as root: run `sudo chown -R "$USER" data`, then `dvc pull`.

Startup order: `ingest` → `preprocess` → `rag` run once and exit, each waiting for the previous one to succeed. `rag` also waits for `chromadb` to be healthy. `api` starts after `rag` finishes, and `frontend` starts after `api` is healthy and `drafter`, `tracker` and `chat` have started. `classifier`, `drafter`, `tracker` and `chat` start on their own; until the classifier is up, the dashboard uses keyword tags, until the drafter is up, Draft reply and the settings page say so and the background check retries later, until the tracker is up, scheduling threads say "tracker down" and are retried, and until the chat is up, the chat page shows an error.

`rag`, `api`, `classifier`, `drafter`, `tracker` and `chat` need Google application-default credentials for Vertex AI. Run `gcloud auth application-default login` once; Docker mounts `~/.config/gcloud` read-only into those six services (no API keys, nothing in `.env`). Without credentials `rag` can't embed the messages and exits with an error, so `api` and `frontend` don't start; the classifier alone falls back gracefully (the dashboard uses keyword tags).

**Privacy:** indexing and search send email text to Vertex AI in our own GCP project (`rag` embeds every indexed message, today the fictional data-v1 corpus; `api` embeds each search query). Live classification sends the signed-in user's email text (the 20 most recent inbox emails and their threads, quoted replies and signatures removed) to Gemini in our own GCP project (`fixture-ac215-96dhbm`). **Draft reply**, and the background check for each new email that needs a reply, send that email's thread, the user's free/busy times for their horizon (14 days by default), their events' titles (only to apply their tiers: titles never reach Gemini or a log) and recent emails with the sender to the drafter, Gemini and Vertex AI embeddings in the same project. A Draft reply draft is shown in the browser only; a background draft goes to the user's own Gmail drafts. **Thread tracking** sends each scheduling thread (with To/Cc and cached labels), 60 days of busy times with event titles, ids, attendee addresses and Fixture's marker, and the user's rules to the tracker, and the thread to Gemini in the same project. Fixture never sends email, and it writes to a calendar only to add a meeting the user approved on the dashboard (no guests, no notifications). Email text, subjects, addresses, event titles, times and drafts are never logged; email text and drafts are never saved; `data/fixture.db` keeps, per account (a hash of its email), each message id's label, `needs_response`, reason, model, rules version and time (deleted on sign-out), the user's rules and auto-draft switch, and for each email the background check handled: ids, a status, a short reason Fixture wrote, the rules version and a sha256 fingerprint of the draft text (to tell later whether the user edited it), and for each tracked thread: ids, its stage, failed check names, the agreed meeting's time and label, and the id of the event Fixture added (kept on sign-out, so a thread is never booked twice).

| Service  | Host URL               |
|----------|------------------------|
| frontend | http://localhost:8501  |
| api      | http://localhost:8000  |
| chromadb | http://localhost:8001  |
| classifier | http://localhost:8002 |
| drafter  | http://localhost:8003  |
| tracker  | http://localhost:8004  |
| chat     | http://localhost:8005  |

To work on a single service locally, run it from its folder (e.g. `src/rag`):

```sh
uv run main.py                                      # one-shot jobs (rag needs gcloud application-default credentials)
uv run uvicorn main:app --port 8000 --reload        # api (same credentials, for embedding queries)
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm \
  uv run uvicorn main:app --port 8002 --reload      # classifier (the web app finds it at CLASSIFIER_URL, default http://localhost:8002)
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm \
  uv run uvicorn main:app --port 8003 --reload      # drafter (the web app finds it at DRAFTER_URL, default http://localhost:8003)
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm \
  uv run uvicorn main:app --port 8004 --reload      # tracker (the web app finds it at TRACKER_URL, default http://localhost:8004)
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm \
  uv run uvicorn main:app --port 8005 --reload      # chat (the web app finds it at CHAT_URL, default http://localhost:8005)
uv add <package>                                    # add a dependency
```

## Deploy to the cloud (GKE)

The full guide, with what each script does, scaling, CI/CD, cost and troubleshooting, is
[`docs/deployment.md`](docs/deployment.md). In short, as a project owner, from the repo root:

```sh
deploy/setup_cluster.sh              # once: Autopilot cluster, registry, static IP, Workload Identity, Secrets from .env
#   then add https://<host>/auth/callback to the "Fixture Web" OAuth client (the script prints <host>)
dvc pull && deploy/deploy.sh --index # build and push the images, apply deploy/k8s, wait, build the demo index
kubectl -n fixture get managedcertificate fixture-cert -w   # wait until Active (15-60 min, first time only)
deploy/smoke_test.sh https://<host>  # check the public app, saves docs/evidence/ms5/smoke_test.log
uv run deploy/make_qr.py https://<host>   # docs/ms5/qr.png
deploy/scaling_demo.sh               # scale up and down, saves docs/evidence/ms5/scaling_demo.log
deploy/setup_github_ci.sh            # once: lets GitHub Actions deploy every merge to main
deploy/teardown.sh --yes             # when done: deletes the cluster and the IP (stops the cost)
```

The same infrastructure and app are also code in [`deploy/pulumi/`](deploy/pulumi/) (Pulumi,
Python): the cluster, registry, static IP, Workload Identity, and the `deploy/k8s/` manifests. It
adopts what the scripts created with `pulumi import`; the Secrets and the demo index stay with the
scripts. Setup, import, preview, up and destroy:
[Provision with Pulumi](docs/deployment.md#provision-with-pulumi).

After that, every merge to `main` deploys itself (the CI `deploy` job), and a change to the
classifier, its rules or the data code also starts the ML pipeline, which redeploys the classifier
only if it passes the gate ([`docs/ml_workflow.md`](docs/ml_workflow.md)).

## Usage

Locally the web app is http://localhost:8501; deployed, it's the live URL above. Every example
below works on both (the deployed services other than the web app are internal: reach one with
`kubectl -n fixture port-forward svc/api 8000:8000`).

### Your account

Any Google account can sign in, after Google's "unverified app" warning (see [Known issues](#known-issues-and-limitations)).

1. **Sign in with Google** and allow reading Gmail and Calendar. Optionally allow **Gmail drafts**
   and **adding approved events** (without them Fixture stays read-only).
2. **Setup (first sign-in only):** one page, before anything else. Your hours (the default is 9 AM-6 PM,
   Monday to Friday, shown in your calendar's time zone), which recurring events must never move
   (Fixture suggests titles that repeat on your calendar, like a class), and whether to put replies
   in your Gmail drafts automatically. **Save and start** saves your rules and opens the dashboard;
   later sign-ins go straight there. Change anything later in **Settings** (buffer, notice, how far
   ahead, meeting length, and Fixed, Protected or Flexible events).
3. **Dashboard:** two lists. **Needs you** has one row per thread that still waits on you: emails
   Gemini says need your reply, scheduling threads at "Waiting on you", and any email the
   auto-drafter couldn't handle, with the reason (minus any you already answered in the thread or
   dismissed). When Fixture's reply is already in your Gmail drafts, the row's button is **Review
   draft in Gmail**. Every row names the other person, never you, and dates are in your
   calendar's time zone. Reasons are plain sentences (the labeling rules' ids are left out). **Draft reply** opens a tab that drafts a reply offering only
   times your calendar and rules allow (dinner, lunch, brunch or breakfast invitations only get
   times in that meal's window, cut from your hours), puts it in your Gmail drafts and opens it in
   Gmail (without the Gmail drafts permission it shows the checked text to copy instead). You review
   it and send it yourself: **Fixture never sends email.** Your 20 newest emails,
   next events and Fixture's activity are folded below.
4. With Gmail drafts allowed, new scheduling emails get a checked draft automatically every few
   minutes; **Check now** runs the check while you wait and shows when it last ran.
5. **Scheduling threads** shows where each thread stands and who it's with. **Details** opens the
   tracker's view (it becomes **Hide**; **Check again** refreshes it). When both sides agree on a
   time, click **Review and add to calendar**, then **Add to my calendar** (no guests, no
   notifications). The event is titled for you, e.g. "Project check-in with Alex Kim", with the
   place or service ("Zoom") the thread names.
6. **Chat** about your own account: *"When am I free for 30 minutes this week?"*,
   *"Which scheduling threads are waiting on me?"*
7. **Limits per account** on the clicks that call Gemini: 10 chat questions, 5 drafts and 10 thread
   reviews a minute, and 200, 100 and 200 a day (`src/frontend/usage_limits.py`). Over one, the page
   says when to try again (`429` with `Retry-After`, code `rate_minute` or `rate_day`). The background
   check has its own cap per run.
8. **Delete my data** (bottom of Settings, behind a checkbox): deletes everything Fixture stored about
   you (login, cached labels, rules, activity, tracked threads), revokes its access at Google and signs
   you out. Drafts and events it already made stay in your account.

**About** (`/about`) and **Privacy** (`/privacy`) need no sign-in: what Fixture does, what it never
does, and what it stores.

Details: [Draft reply](#draft-reply), [Gmail drafts](#gmail-drafts-auto-draft),
[Your rules](#your-rules-settings-page), [Scheduling threads](#scheduling-threads-and-approval).

### The services' APIs

Each service serves interactive docs at `/docs` (e.g. http://localhost:8000/docs). Locally, with
Docker Compose running:

```sh
curl -s localhost:8000/health                       # {"status": "ok"}
curl -s localhost:8000/users                        # the indexed demo mailboxes
curl -s -X POST localhost:8000/search -H 'Content-Type: application/json' \
  -d '{"user_id": "user_01", "query": "when is my superday?", "k": 3}'   # one mailbox only
curl -s -X POST localhost:8002/classify -H 'Content-Type: application/json' \
  -d @src/classifier/examples/proposed_times.json   # {"label": "proposed_times", "needs_response": true, ...}
curl -s localhost:8003/rules/defaults               # the default rules (format v2)
curl -s -X POST localhost:8003/rules/validate -H 'Content-Type: application/json' \
  -d '{"rules": {"buffer_minutes": 15}}'            # {"valid": true, ...}
```

Every request and response shape: the [Data contract](#data-contract).

## Known issues and limitations

- **Google sign-in shows an "unverified app" warning.** The OAuth app is published (In production)
  but not verified by Google: anyone with a Google account can sign in after clicking past Google's
  warning, up to a lifetime cap of 100 users. Removing the warning needs Google's verification of the Gmail and Calendar permissions (restricted
  scopes, so a security assessment too), a domain we own and a privacy contact address.
- **The hostname is a placeholder.** `<IP>.sslip.io` depends on a free third-party DNS service, the
  certificate takes up to an hour after the first deploy, and a new cluster gets a new IP, so a new
  hostname and redirect URI. If Google refuses the sslip.io name as a redirect URI, use a domain
  you control (`FIXTURE_HOST`).
- **The grounding checks are literal and only about time.** The chat checks every date, clock time
  and weekday in a reply against its tool results, and the drafter checks every time it offers
  against your free slots. Neither checks names, places or other facts; a bare hour ("at 3"),
  relative words ("tomorrow") and durations aren't checked; and a correct reply that rewrites a
  time in a new form can be rejected (then you get a plain, code-written answer, `grounded: false`).
- **CI never calls Gemini or Vertex AI** (no credentials in the test jobs). Model behavior is
  tested by hand with scenario suites (drafter, tracker, chat) and, for the classifier, by the ML
  gate. In CI the search index is empty, so search results themselves aren't tested there.
- **The ML gate is small.** 150 generated messages from 2 held-out users, and it scores a copy of
  the classifier's prompt (the `prod_v1` harness), which must be kept in sync by hand
  ([details](docs/ml_workflow.md#limitations)). Generated email is cleaner than real email, so
  real-world accuracy is lower than these scores.
- **The web app and ChromaDB don't scale out.** Each keeps its data on a single-node disk (SQLite,
  the vector index), so they run one replica each; the other five services scale.
- **Cost.** The cluster costs about $3 a day while it runs, plus Gemini calls (about $0.003 per
  classified email, about a cent per chat answer). Each account's chat questions, drafts and thread
  reviews are limited per minute and per day ([Usage](#your-account)); the counts are in memory, so a
  restart of the web app resets them. Tear the cluster down after the course (`deploy/teardown.sh --yes`).
- **A deploy takes the web app down for about a minute.** It runs as one pod on a single-node disk
  (`Recreate`), so the old pod stops before the new one starts.
- **Fixture never sends email or invites anyone**, by design: you send the drafts yourself, and
  approved events are added without guests.

## Layout

```
data/        three kinds of files (see docs/data/versions.md):
             - tracked by DVC (`dvc pull`; don't edit by hand): data/source/ (data-v1 inputs),
               data/raw/threads.jsonl, data/processed/messages.jsonl and manifest.json
             - in git: data/eval/ (held-out classifier test set, never tune on it) and data/*.dvc
             - only local: fixture.db, data/processed/run.json, the eval work/ and processed/ folders
dvc.yaml     the data pipeline (ingest -> preprocess) for `dvc repro`; dvc.lock pins every hash
docs/        design, deployment, ML workflow and testing docs, data notes, evidence, the app mock-up, MS5 blog post and video script
tests/system/  system tests and the api's integration tests against the running stack (see docs/testing.md)
.github/     CI and CD (lint, tests with coverage, system and integration tests, manifest check, deploy on merge to main)
deploy/      Kubernetes: manifests (deploy/k8s), cluster setup, deploy, Pulumi (deploy/pulumi), scaling demo, smoke test, QR code (docs/deployment.md)
experiments/ one-off experiments, e.g. gemini_baseline/ (Gemini labeling the training data)
samples/     fake sample data checked into the repo
secrets/     local credentials (git-ignored)
src/
  ingest/      validates and deduplicates generated email threads
  preprocess/  cleans threads into one record per message
  rag/         embeds messages and threads with Vertex AI into ChromaDB (one-shot job)
  api/         HTTP API: health check and search (one user's messages, with thread context); the
               chat service's demo mode uses it, the web app no longer does
  classifier/  labels one email with Gemini (label, needs_response, reason)
  drafter/     drafts a calendar-aware reply to one email; every time in it is checked in code; owns the
               rules format (defaults and validation), stores nothing
  tracker/     follows one scheduling thread to a booked meeting: its stage, and a ready event once both
               sides agreed and the time passes every check (including the user's rules); stores nothing
  chat/        answers questions about the user's emails and schedule: Gemini picks tools, code computes
               every fact, and a grounding check rejects any date or time no tool result named; stores nothing
  pipeline/    the Vertex AI pipeline (data, held-out evaluation, the ML gate, classifier deploy) and its trigger
  frontend/    web app: Google sign-in, a one-time setup page, dashboard with live email labels, Draft reply
               and Fixture's Gmail drafts, each scheduling thread's stage and agreed meetings to approve, a
               settings page for each user's rules (and Delete my data), a background check that stages
               checked replies in Gmail drafts (never sends) and tracks threads, a chat page about the
               user's own account, and per-account usage limits
```

eval-v1 is frozen at tag eval-v1. Never used for tuning. Rule changes create eval-v1.1: `data/eval/v1.1/` is eval-v1 under labeling rules v1.5 (one answer changed).

Each service under `src/` is its own [uv](https://docs.astral.sh/uv/) project with a `pyproject.toml`, `uv.lock`, `Dockerfile`, and `main.py`.

## Earlier milestones

Newest first. MS5 is [at the top](#ms5-kubernetes-cicd-and-the-ml-workflow).

### MS4: design, CI and testing

| Requirement | Where |
|---|---|
| Application design: UI and main user flow, solution and technical architecture, data flow and sequence diagrams, API contract, code organization | [`docs/design.md`](docs/design.md) |
| Frontend and API, containerized, running locally | `docker compose up --build`, then the web app at http://localhost:8501 and the api at http://localhost:8000 ([Getting started](#getting-started)) |
| CI: build, lint and tests on every pull request and push to main | [`.github/workflows/ci.yml`](.github/workflows/ci.yml): ruff, each project's tests with coverage, and the Docker images built and started for the system tests |
| Unit, integration and system tests; coverage at least 50% | Tests next to the code in every project, plus [`tests/system`](tests/system/test_stack.py) against the running stack. Coverage was 68–97% per project; CI failed below 50% (70% since MS5) |
| Test documentation | [`docs/testing.md`](docs/testing.md): strategy, tools and how to run every test yourself |

### MS3: deployment and monitoring

The `classifier` (labels one email with Gemini) runs on **Cloud Run**:
https://fixture-classifier-622192804476.us-east1.run.app (project `fixture-ac215-96dhbm`,
region `us-east1`). It requires authentication: a project owner grants a person
`roles/run.invoker`, and that person sends `Authorization: Bearer $(gcloud auth print-identity-token)`.
Details: [`src/classifier/README.md`](src/classifier/README.md#deployed-service-cloud-run).

| Requirement | Where |
|---|---|
| Serverless deployment, redeploy steps | `src/classifier/deploy.sh`: one command builds the image with Cloud Build and deploys it (first time: `cloud/setup.sh`). It runs as its own service account (Vertex AI user + log writer only), scales 0 to 2 instances, and the image has the exact `docs/data/labeling_rules.md` from the deployed commit inside. See [Deploy and redeploy](src/classifier/README.md#deploy-and-redeploy). |
| Monitoring | Structured JSON logs in Cloud Logging (one line per request: label, latency, tokens, errors; never email text), three log-based metrics, a dashboard (requests, error rate, p50/p95 latency, instances), an authenticated uptime check on `/health` and an error-rate email alert, all created by `src/classifier/cloud/monitoring.sh`. See [Monitoring](src/classifier/README.md#monitoring). |
| Documented, tested API with examples | [`src/classifier/README.md`](src/classifier/README.md#endpoints) (endpoints, JSON, local and deployed examples, auth), fake requests in [`src/classifier/examples/`](src/classifier/examples/), tests in `src/classifier/test_*.py`. |
| Deployed service answering curl | [`docs/evidence/ms3/cloud_run_curl.md`](docs/evidence/ms3/cloud_run_curl.md) (exact commands and responses), screenshots and cost in [`docs/evidence/ms3/`](docs/evidence/ms3/README.md). |

Cost: about $0.003 per classified email (Gemini is ~98% of it; $0.006 from 2027), about $3 a
month at low usage, $0 when idle.

New in MS3 as well: the [`drafter`](src/drafter/README.md) service and the dashboard's **Draft
reply** button ([below](#draft-reply)). The drafter's image is Cloud Run-ready but not deployed;
it runs locally and in Docker Compose.

### MS3: data, classifier tuning and the cloud pipeline

We tune the classifier by changing its **harness** (the prompt, context and model settings
around Gemini) and the **labeling rules**, not its weights. Every run is scored on generated
emails whose correct answers are known, and every run is tracked in Weights & Biases.

| Requirement | Where |
|---|---|
| Data (built and versioned) | [`src/generate`](src/generate/README.md) writes threads state-first: a seeded sampler fixes each thread's true state and labels, then Claude writes emails that must match it (checked in code). 240 new threads; 400 threads and 952 messages in all. The true state after every message is in `data/source/thread_states.jsonl`. Everything is versioned with **DVC** in `gs://fixture-ac215-96dhbm-dvc` (`dvc pull`, `dvc repro`; rules in [`docs/data/versions.md`](docs/data/versions.md)). |
| Train/held-out split | `data/source/splits.json`: users 01–10 train, users 11–12 held out. Held-out runs are only reported, never used to change a harness or rule. |
| Training (tuning) runs, serverless | [`experiments/classifier_tuning`](experiments/classifier_tuning/README.md): one run classifies a split with a harness and scores it. `cloud/run_vertex_job.sh` runs it as a **Vertex AI custom job** (image built with Cloud Build, service account `fixture-tuning`, W&B key from Secret Manager). |
| Experiment tracking | **W&B** project `fixture-classifier`: each run logs the harness file and rules doc as artifacts, their hashes and the data version in its config, scores overall and by email type, and a table of every prediction. |
| Automated pipeline | [`src/pipeline`](src/pipeline/pipeline.py): a **Vertex AI pipeline** `assemble → ingest → preprocess → evaluate`. `run_pipeline.sh --direct` runs it by hand. A Cloud Function trigger that starts it when new data lands in the bucket is built and ready (`deploy_trigger.sh`) but not deployed for MS3. |
| Evidence | Screenshots and run links in [`docs/evidence/ms3/`](docs/evidence/ms3/README.md#classifier-tuning-and-pipeline). |

#### Results

`needs_response` is whether the user has to reply; a false alarm says a reply is needed when it
isn't. The held-out rows are the ones to report: those users were never used to tune anything.

| Run | Where | Split (messages) | needs_response accuracy | Recall | Missed | False alarms | Label accuracy | W&B |
|---|---|---|---|---|---|---|---|---|
| prod_v1, run 1 | local | train (802) | 0.995 | 0.992 | 2 | 2 | 0.985 | [o37rbnbx](https://forge.coreweave.com/wandb/wsherwoodcollege-harvard-university/fixture-classifier/runs/o37rbnbx) |
| prod_v1, run 2 | local | train (792 scored, 10 calls failed) | 0.996 | 1.000 | 0 | 3 | 0.990 | [fkfwzgbd](https://forge.coreweave.com/wandb/wsherwoodcollege-harvard-university/fixture-classifier/runs/fkfwzgbd) |
| prod_v1 | Vertex AI custom job | train (802) | 0.998 | 1.000 | 0 | 2 | 0.989 | [miuw5neq](https://forge.coreweave.com/wandb/wsherwoodcollege-harvard-university/fixture-classifier/runs/miuw5neq) |
| prod_v1 | Vertex AI pipeline (`evaluate` step) | train (802) | 0.996 | 1.000 | 0 | 3 | 0.989 | [bvdtpud4](https://forge.coreweave.com/wandb/wsherwoodcollege-harvard-university/fixture-classifier/runs/bvdtpud4) |
| **prod_v1** | local | **held out (150)** | **0.980** | 0.961 | 2 | **1** | **1.000** | [xradpjzj](https://forge.coreweave.com/wandb/wsherwoodcollege-harvard-university/fixture-classifier/runs/xradpjzj) |
| simple_v1 (six one-line labels, no rules) | local | held out (150) | 0.940 | 0.980 | 1 | 8 | 0.940 | [9lnwy9i1](https://forge.coreweave.com/wandb/wsherwoodcollege-harvard-university/fixture-classifier/runs/9lnwy9i1) |

**What it shows:** on users the harness never saw, the labeling rules cut false alarms from 8 to
1 and lift label accuracy from 0.940 to 1.000. Without the rules, Gemini treats cold sales
emails and introductions between two other people as needing a reply. prod_v1's three held-out
mistakes are two introductions addressed to the user (missed) and one confirmation that also asks
for a phone number, which is a generator issue we are tracking. Full reports:
`experiments/classifier_tuning/runs/*/report.md`.

#### Use the deployed classifier

The dashboard uses the local classifier by default. To label emails with the one on Cloud Run:

1. Sign in once with a Google account that has `roles/run.invoker` on the service (project owners have it):
   ```sh
   gcloud auth application-default login
   ```
2. Add this line to `.env` at the repo root (see `.env.example`):
   ```sh
   CLASSIFIER_URL=https://fixture-classifier-622192804476.us-east1.run.app
   ```
3. Start the web app as usual: `uv run uvicorn main:app --port 8501 --reload` in `src/frontend`, or
   `docker compose up --build` (which mounts `~/.config/gcloud` read-only into the frontend).

For an `https` URL, `src/frontend/classifier_client.py` sends a Google ID token with every request.
It comes from your application-default credentials: refreshing your gcloud login returns one
(its audience is gcloud's client id, which Cloud Run accepts, as with `gcloud auth print-identity-token`);
a service account would instead get one for the service URL. The token is cached until 5 minutes
before it expires (they last an hour), then fetched again. `http` URLs (local, Docker's `classifier`) get none.
With no token (never signed in, expired login, offline) or a `403` from Cloud Run (no
`roles/run.invoker`), the dashboard shows keyword tags and its "isn't reachable" notice, and the
web app logs the error type only. Remove the line to go back to the local classifier.

The [drafter](src/drafter/README.md) reads the same `CLASSIFIER_URL` (from your shell when run
with `uv run`, from `.env` in Docker Compose) for the emails it has to classify itself, through
an identical copy of `classifier_client.py` (a test in each service checks they stay the same).

### Milestone 2 deliverables

Where each Milestone 2 requirement lives in this repo:

| Requirement | Where |
|---|---|
| Environment setup and documentation | [Getting started](#getting-started) (Docker + `uv`). Running containers: `docs/evidence/running_containers.png` and [`compose_ps.txt`](docs/evidence/compose_ps.txt). |
| Containerized pipeline, one command | [`docker-compose.yml`](docker-compose.yml): `ingest` → `preprocess` → `rag` → `api` → `frontend`, started with `docker compose up --build`. Each service has its own `Dockerfile` and `pyproject.toml` (managed with `uv`). |
| Data and version tracking | Every stage logs the sha256 of what it reads and writes; `preprocess` writes `manifest.json` (counts, hashes, git commit); each ChromaDB collection stores its input hash. See the [evidence README](docs/evidence/README.md#data-version). |
| Pipeline logs and sample input/output | [`full_pipeline_run.log`](docs/evidence/full_pipeline_run.log), [`preprocess_examples.json`](docs/evidence/preprocess_examples.json) (before/after), [`samples/`](samples/) (small fake inputs). |
| RAG: collection, chunking, vector database | `ingest` + `preprocess` (collection and cleaning), [`src/rag`](src/rag/README.md) (chunking, embeddings, one ChromaDB collection per user). |
| One end-to-end retrieval example | [`retrieval_example.md`](docs/evidence/retrieval_example.md) (query → retrieved context) and [`api_search_response.json`](docs/evidence/api_search_response.json) (the same through the API). [`retrieval_check.md`](docs/evidence/retrieval_check.md) scores 47 example queries (Will's 15 plus 32 added in Milestone 3) for quality and per-user isolation; [`rag_experiments.md`](docs/evidence/rag_experiments.md) logs every setup we scored. |
| Mock-up and app skeleton | [`docs/mockup/`](docs/mockup/README.md) (screens, Milestone 1 wireframe, what changed). Working skeleton: [`src/frontend`](src/frontend) (search and "How it works" pages) calling [`src/api`](src/api/README.md) (`GET /users`, `POST /search`). |
| Tests | `uv run pytest` in each service folder under `src/`. |

## Draft reply

On the dashboard, open an email marked **Needs response** and click **Draft reply in Gmail**. A new
tab opens, and Fixture
reads the thread, your Calendar free/busy across your checked calendars for as far ahead as your
rules allow (14 days by default), those calendars' event titles (for your tiers) and your
calendar's time zone, and your recent emails with the sender (the last ~10 other threads), all
with read-only permissions. It sends them, with the email's cached label and
[your rules](#your-rules-settings-page), to the [drafter](src/drafter/README.md), which:

- computes the times you can offer **in code** from your busy times and rules (by default 9 AM-6
  PM Monday to Friday, 24 hours' notice, 15 minutes around busy events, 30-minute meetings unless the
  email says otherwise, 14 days ahead; busy events are never offered, whatever their tier),
- picks the 5 most relevant past emails with `gemini-embedding-001`,
- asks Gemini for one reply in JSON: offer 2-3 times on different days, accept one of the
  sender's times only if it's free and allowed, reply to an assistant, answer a question, or
  confirm a meeting only if your calendar shows it,
- **checks every draft in code** (every time is free and follows your rules, the text names no
  other date or time, no contact details from other emails). A failing draft is rewritten once,
  then refused: an unchecked draft is never shown.

The tab (`/draft/<thread>/<email>`, [`static/draft.js`](src/frontend/static/draft.js)) then puts
the checked reply into your Gmail drafts, replying in the thread (`POST /api/draft-reply/save`;
needs the Gmail drafts permission), and opens the thread in Gmail with the draft waiting: edit it
and send it yourself. Without that permission, the tab shows the checked reply with **Copy** and
**Open in Gmail** buttons and a link to allow Gmail drafts. Like the [background check](#gmail-drafts-auto-draft) it never sends, never
adds a second draft to a thread (if one exists, the tab just opens it), refuses if a newer message
arrived, and records the draft so the background check follows it up and never drafts that email
again. When Fixture can't draft a reply, the tab says why instead: no reply needed, the checks
failed twice, or no free time fits your rules (with the events you could move and the times each
would open). The calendar is never changed. Results on 16 fake scenarios, including a
prompt-injection email and a fully booked week: [`docs/evidence/ms3/draft_scenarios.md`](docs/evidence/ms3/draft_scenarios.md).

To run it locally without Docker, start the classifier, the drafter and the web app, each from
its folder (see [Getting started](#getting-started)):

```sh
cd src/classifier && GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8002
cd src/drafter    && GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8003
cd src/frontend   && uv run uvicorn main:app --port 8501
```

## Gmail drafts (auto-draft)

For users who allow it, Fixture stages a checked reply in Gmail for each new email that needs one.
**Fixture never sends email: drafts only**, and the background check never changes your calendar
(meetings are added only when you approve one, see [Scheduling threads](#scheduling-threads-and-approval)).

While the web app runs, a background check ([`src/frontend/auto_drafts.py`](src/frontend/auto_drafts.py))
looks at each signed-in user's inbox every 3 minutes (`AUTO_DRAFT_INTERVAL_SECONDS`; the
dashboard's **Check now** runs it at once). For each email that arrived **since auto-drafting was
turned on** (never older email), oldest first:

| What Fixture finds | What it does |
|---|---|
| your own email, an older message of a thread with newer ones, or the classifier says no reply is needed | **skipped**, with the reason in Fixture activity |
| the thread already has a draft (yours or Fixture's) | **needs your attention**: Fixture never adds a second draft |
| the drafter returns a draft that passed every check | a **Gmail draft** replying in the thread (reply-all, never to you), following your rules |
| no free time fits your rules | **needs your attention** with the reason, plus events you could move (open Draft reply); nothing in Gmail |
| the draft failed its checks twice | **needs your attention**, naming the failed checks; nothing in Gmail |
| the classifier, drafter, Gemini or Gmail is down | tried again on the next check, 3 tries in all, then needs your attention |
| the classifier still can't label it on the 3rd try, and its subject and first lines have no scheduling words | **skipped** (some long receipts time Gemini out every time; they don't belong in Needs you) |

Each email is claimed in `data/fixture.db` before any work starts (an insert only one caller can
win), so **no email is ever drafted twice**, even with two checks at once or after signing in again.
On every check Fixture also follows up its waiting drafts:

| Since Fixture drafted | What Fixture does |
|---|---|
| nothing changed | leaves the draft waiting |
| **you edited the draft** (its text or Gmail message id changed) | marks it "You edited" and **never touches it again** |
| **a newer message arrived** and the draft is untouched | **deletes its own outdated draft** ("Replaced") and handles the newer message like any new email: a fresh draft if it needs a reply, nothing if it was your reply |
| the draft is gone and you replied | "Sent by you" |
| the draft is gone and you didn't reply | "Discarded" |

The top of the dashboard shows the switch and when the last check ran (**Check now** waits up to
25 s for it, then shows the results). Emails needing attention join **Needs you** with the reason
(Draft reply, Open, Dismiss); one you already answered in its thread leaves the list at once
(`google_data.replied_to` reads the thread's ids, labels and dates, never text) and is recorded as
resolved. **Fixture activity** (folded) lists the last 20 outcomes.
`AUTO_DRAFT=off` in `.env` turns the background check off for the whole app.

### Allowing Gmail drafts (Google consent screen and sign-in)

Creating drafts needs one write permission, `https://www.googleapis.com/auth/gmail.compose`. It's
the narrowest Gmail scope that can create drafts; Google has no drafts-only scope, so Google
describes it as **"Manage drafts and send emails"**. Fixture uses it only to create, read and
delete its own untouched drafts, and a test fails if any web app file calls a send method. The
permission is optional: without it Fixture stays read-only (Draft reply in Gmail then asks for it).

One-time setup by a project owner (Google Cloud console, project `fixture-ac215-96dhbm`):

1. **Google Auth Platform → Data Access → Add or remove scopes**: add
   `https://www.googleapis.com/auth/gmail.compose` (filter for "gmail.compose"), click **Update**,
   then **Save**. It's a restricted scope; unverified apps may use it, with Google's warning and a 100-user cap.
2. **Google Auth Platform → Audience**: the publishing status is **In production** (it was **Testing**
   earlier in the course, when only listed test users could sign in).

Each user then signs in again: **Sign out** (top right) and **Continue with Google**, or click
**Allow Gmail drafts** on the dashboard. On Google's screen, tick **"Manage drafts and send
emails"** (plus the read-only Calendar and Gmail ones). Auto-drafting turns on at once, for email
that arrives from then on; pause it on the dashboard or the settings page. If a login expires or
is revoked, auto-drafting stops until you sign in again.

## Your rules (settings page)

**Settings** (top bar) is a checklist of your scheduling rules. Every draft, from Draft reply or
the background check, follows them, and the drafter's checker enforces them in code:

- **Days and hours:** which weekdays you take meetings and the window for each (e.g. 9-5 on
  weekdays, 10-2 on Saturday, never Sunday), in your Google Calendar's time zone.
- **Buffers and notice:** the buffer before and after busy events, minimum notice, how far ahead
  to book, and the default meeting length.
- **Event tiers:** keywords that put your calendar events in a tier, plus a tier for events that
  match none (Protected by default). **No busy event is ever offered or booked over, whatever its
  tier**; Fixture never moves or changes your events. Tiers decide the buffer and what Fixture suggests when nothing is free:

  | Tier | Buffer around it | When no time is free |
  |---|---|---|
  | **Fixed** (e.g. practice, exam) | yes | never suggested for moving |
  | **Protected** (e.g. office hours) | yes | suggested only if moving Flexible events frees nothing, marked as needing your approval |
  | **Flexible** (e.g. gym, lunch) | none: back to back is fine | suggested first, with the times moving it would open |

The drafter checks the rules ([`POST /rules/validate`](src/drafter/README.md#rules)) and the page
shows every problem next to its field; nothing is saved until they're valid. Your rules are kept
in `data/fixture.db` (per account, kept when you sign out; **Reset to defaults** deletes them, and
**Delete my data** deletes everything) and sent with every draft request. Each draft records its
`rules_version` (`2.1+<hash>` for your rules), shown in Fixture activity.

The first time you sign in, a **setup page** (`/setup`) comes before everything else: your hours
(from the defaults, in your calendar's time zone), Fixed keywords (with suggestions from titles that
repeat on your calendar) and the auto-draft switch. Saving it records that setup is done (table
`setup_done`); until then the dashboard and settings redirect to it, and the background check skips
the account. Users who had saved rules before setup existed count as set up.

The same rules apply to a meeting **both sides already agreed** before Fixture offers to add it to
your calendar ([Scheduling threads](#scheduling-threads-and-approval)): your hours and the buffer
around Fixed and Protected events block it, and a clash with any busy event always blocks. Minimum
notice and how far ahead only limit what Fixture *offers*; for an agreed time they're a warning you
confirm when approving.

## Scheduling threads and approval

Fixture follows each scheduling thread to a booked meeting with the
[tracker](src/tracker/README.md). The dashboard's **Scheduling threads** card shows every tracked
thread's stage, what needs you first:

| Stage | Meaning |
|---|---|
| **Time agreed** | Both sides agreed on a time that passed every check; it waits for your approval |
| **Needs review** | Fixture can't safely tell (unclear reply, a clash, your rules), with the reason |
| **Waiting on you** / **Waiting on them** | Who owes the next email |
| **Stalled** | Waiting on them for 4+ days |
| **Booked** | The meeting is on your calendar (Fixture's event, or an invite from someone in the thread) |
| **Meeting passed**, **Cancelled** | Done |

**When threads are tracked.** The background check (every 3 minutes, for every signed-in user,
[`thread_tracking.py`](src/frontend/thread_tracking.py)) starts tracking a thread when the
auto-drafter sees a scheduling email in it or you send Fixture's draft, then tracks it again when a
new message arrives (or every 12 hours while waiting on them or agreed; at most 5 threads per check).
It never writes anything to Google.

**Adding the meeting: only after you approve it.** On a **Time agreed** thread, click **Review and
add to calendar**. Fixture tracks the thread again with fresh Gmail and Calendar data and shows the
event exactly as it would be added: title ("Project check-in with Alex Kim"), time, place (a room, a
link, or the service the thread names, such as "Zoom") and who it's with, said once: no one is
invited. The checks fold into one line ("✓ 9 checks passed") that opens to the list. If the time
breaks your notice or how-far-ahead rule, you tick a box to confirm. **Add to my calendar** then:

- checks once more with fresh data, and adds nothing if the thread or your calendar changed, the
  review is over 15 minutes old, or the event isn't the one you reviewed;
- adds **one** event to your primary calendar **with no guests and `sendUpdates="none"`**: no one
  is invited or notified, and the people in the thread are listed in the description instead
  (Google can put an event with guests on their calendars even without an email, so Fixture adds
  none);
- **never books a thread twice**: a database claim stops two approvals at once, the thread keeps
  its event id, and Fixture's private marker on the event (`fixtureThreadId`) makes the next check
  say Booked, and refuses a second event even if the database forgot.

Nothing in the background adds, moves or deletes events, and only
[`calendar_writer.py`](src/frontend/calendar_writer.py) can write to Calendar (a test fails
otherwise).

### Allowing calendar events (Google consent screen and sign-in)

Adding an approved meeting needs one more write permission,
`https://www.googleapis.com/auth/calendar.events.owned` (Google shows it as **"See, create, change,
and delete events on Google calendars you own"**). It's the narrowest scope that can add an event
to your own primary calendar: `calendar.app.created` only works on calendars the app creates, and
`calendar.events` also covers calendars shared with you. Fixture only ever creates events with it.
It's optional: without it, threads are still tracked and shown, and the dashboard shows **Allow
calendar events**.

One-time setup by a project owner (Google Cloud console, project `fixture-ac215-96dhbm`):

1. **Google Auth Platform → Data Access → Add or remove scopes**: add
   `https://www.googleapis.com/auth/calendar.events.owned` (filter for "calendar.events.owned"),
   click **Update**, then **Save**. It's a sensitive scope; unverified apps may use it,
   with Google's warning.
2. **Google Auth Platform → Audience**: the publishing status is **In production**.

Each user then signs in again (**Sign out**, then **Continue with Google**, or **Allow calendar
events** on the dashboard) and ticks that permission on Google's screen.

## Data contract

This is the source of truth for how the data side (Will) and the search side (Dylan) fit together. Don't change it without telling the other person, and update this section in the same PR as the change.

### Milestone 3 changes

What changed for the search side in Milestone 3 (Will: nothing changes in your files; the one new dependency on your output is the thread-order rule below):

- **Embeddings:** Vertex AI `gemini-embedding-001` (3,072 dimensions, 2,048-token limit, `RETRIEVAL_DOCUMENT` for stored chunks and `RETRIEVAL_QUERY` for searches) replaces the local all-MiniLM-L6-v2. Chroma's default ONNX embedder and the `model_cache` volume are gone. `rag` and `api` need gcloud application-default credentials.
- **Chunks:** each message chunk now starts with the thread subject, sender, date and a `Replying to` excerpt of the previous message, and each thread gets its own chunk. Metadata gains `chunk_type`, `token_count`, and for thread chunks `message_ids`.
- **Search:** still one user's collection only, still returns messages (never threads) in the same request/response shape. **`score` means something new:** `0.5 × the message's own similarity + 0.5 × its thread's` (definition under API below), no longer one chunk's cosine similarity. A collection built with another embedding model is refused (`503`, rerun rag).
- **New rule rag depends on:** `messages.jsonl` lists each thread's messages in thread order (it already does).
- **Data is in DVC (Will):** `data/source/` is no longer in git. Run `dvc pull` after cloning or checking out (needs gcloud application-default credentials). Paths, file shapes and ids don't change. `dvc repro` reruns `generate` → `assemble` → `ingest` → `preprocess` and records every hash in `dvc.lock`; releases are git tags `data-vN` listed in [`docs/data/versions.md`](docs/data/versions.md).
- **Generated data (Will):** `src/generate` writes new users (`user_05` to `user_12`) whose threads are built from ground-truth thread states and written by Claude. `data/source/` is now assembled from `data/base/` (data-v1, unchanged) and `data/generated/`. Two new files in `data/source/`: `splits.json` (which users are `train` and which are held-out `eval`) and `thread_states.jsonl` (the true thread state after every generated message, state schema v0.1). New `user_id`s appear in `messages.jsonl`; rag indexes them like any other user.
- Measurements: [`docs/evidence/retrieval_check.md`](docs/evidence/retrieval_check.md) and [`docs/evidence/rag_experiments.md`](docs/evidence/rag_experiments.md).
- **Auto-drafts and rules (Dylan, after MS3):** the web app stages checked replies in users' Gmail drafts (new scope `gmail.compose`, never sends) and stores each user's rules (rules format version 2, see [Rules](#rules-format-version-2)) in `data/fixture.db` tables `user_rules`, `auto_draft` and `auto_drafts` (ids, statuses and fingerprints only; never email text). The drafter gains `GET /rules/defaults`, `POST /rules/validate`, the `events` request field and `move_suggestions` in the response. No pipeline file changes.
- **Tracker wired in (Dylan, after MS3):** the web app calls the `tracker` service (port 8004, contract under [Tracker](#tracker) below) for scheduling threads, stores each thread's stage in `data/fixture.db` table `tracked_threads` (ids, stage, failed check names, the agreed time, the event id; never email text), and adds an approved meeting to the user's primary calendar (new optional scope `calendar.events.owned`; no guests, `sendUpdates="none"`). The tracker now checks the full rules (format v2, unchanged). No pipeline file changes.
- **New service, `drafter` (Dylan):** `POST /draft` drafts a calendar-aware reply to one live Gmail email for the dashboard's Draft reply button (contract under [Drafter](#drafter) below). It doesn't read or change any pipeline file, and nothing in `data/` changes. It uses the same labels as `messages.jsonl` and the classifier, and the same embedding model and task types as rag and the api, so a per-user inbox index built by rag could later replace its live sender search.

### Pipeline files

| File | Written by | Contents |
|------|------------|----------|
| `data/source/users.json` | data generation | The fake users: a JSON list of `{"user_id", "name", "email"}`. |
| `data/source/generated_threads.jsonl` | data generation | One JSON object per thread: `user_id`, `thread_id`, `subject`, `participants`, `messages` (each: `sender`, `recipients`, `timestamp`, `body`, `label`). `timestamp` is the email "Date" header format, e.g. `Tue, 13 Oct 2026 09:12:00 -0400`. Versioned with DVC (data-v1, fictional, ~300 KB): `dvc pull` fetches it; releases are listed in [`docs/data/versions.md`](docs/data/versions.md). |
| `data/source/annotations.jsonl` | labeling | One line per source message, keyed by `user_id`, `thread_id` and `position` (0-based index in the thread): `needs_response` (bool), the `rule` that set it, `rationale` and `rules_version`, following `docs/data/labeling_rules.md`. Not read by the pipeline; it is the ground truth for scoring `needs_response`. |
| `data/source/splits.json` | `assemble` | `{"train": [user_id, ...], "eval": [user_id, ...]}`. Tuning reads only `train`; `eval` users are held out for final reports. |
| `data/source/thread_states.jsonl` | `generate` | Generated threads only: one line per thread with `flow`, `counterpart`, `seed`, `cards_version`, `participants` (`pid`, `address`, `role`, `timezone`; `P0` is the user) and `states`: per `position`, the `act`, `sender` and the true state after that message (`status`, `proposed`, `confirmed`, `waiting_on`, `scheduler`, `needs_response`; state schema v0.1). Not read by the pipeline. |
| `data/raw/threads.jsonl` | `ingest` | Same shape as the source threads, validated and deduplicated, sorted by `(user_id, thread_id)`, with `user_id` kept. Adds `source` (`"generated"`) and `provenance` (`file`, `line`, `sha256` of the thread). |
| `data/processed/messages.jsonl` | `preprocess` | One JSON object per message (schema below). This is what `rag` indexes. |
| `data/processed/manifest.json` | `preprocess` | Counts, file hashes, and provenance (below). |

`samples/` has small, fake, committed versions of the files the search side reads: `samples/users.json` (the four generated users) and `samples/messages_sample.jsonl` (20 hand-made messages, two users, all six labels). `samples/generated_threads_sample.jsonl` has 16 source threads covering every user and every shared contact. The full corpus is described in `docs/data/corpus_notes.md`.

### `messages.jsonl` schema

One JSON object per line:

| Field | Type | Notes |
|-------|------|-------|
| `message_id` | string | Deterministic, unique across all users (rule below). |
| `user_id` | string | Whose mailbox this is, e.g. `user_01`. |
| `thread_id` | string | Unique within a user. |
| `source` | string | `"generated"` for now. |
| `sender` | string | `"Display Name <placeholder>"`, e.g. `"Jordan Lee <EMAIL_003>"`. |
| `recipients` | list of strings | Same format as `sender`. Always a list, possibly empty. |
| `timestamp` | string | Always `YYYY-MM-DDTHH:MM:SS±HH:MM`, in the sender's offset, e.g. `2026-10-13T09:12:00-04:00`. UTC is `+00:00`, never `Z`. |
| `subject` | string | The thread's subject (the same for every message in a thread). |
| `body` | string | Cleaned text: no quoted replies, signatures, or HTML. |
| `label` | string | One of the labels below. |

Labels:

| Label | Meaning |
|-------|---------|
| `new_request` | Someone asks to set up a meeting. |
| `proposed_times` | Specific times are offered. |
| `acceptance` | A time is confirmed. |
| `reschedule` | A confirmed meeting needs to move. |
| `assistant_handoff` | Someone hands scheduling to an assistant (e.g. a professor copying their assistant). |
| `none` | Not about scheduling. |

[`docs/data/labeling_rules.md`](docs/data/labeling_rules.md) is the source of truth for labels and `needs_response`: the exact definitions, priority rule and edge cases. Any rule change must update that file, bump its version, add a change log entry, and re-check the affected messages.

### Rules the search side depends on

- **`user_id` format:** lowercase letters, digits, and underscores only (e.g. `user_01`), because it becomes part of a ChromaDB collection name.
- **`message_id` is deterministic, never random:** the first 16 hex characters of `sha256("<user_id>|<thread_id>|<position>")`, where `position` is the message's 0-based index in its thread in `data/raw/threads.jsonl` (preprocess never drops a message, so positions never shift). Re-running the pipeline gives the same ids, and ids never collide across users.
- **No nulls:** `message_id`, `user_id`, `thread_id`, `sender`, `timestamp`, `source`, `subject`, and `label` are always strings (`""` if missing). `recipients` is always a list and `body` is always a string.
- **Anonymization:** email addresses become `EMAIL_###` and phone numbers become `PHONE_###`, using one placeholder map shared across all users, so the same address always gets the same placeholder. Display names stay readable. Placeholders are numbered in sorted order of the addresses and numbers in the whole corpus, so they are stable for a given data version but can renumber when data is added (rag rebuilds each collection from scratch, so that's fine). Treat them as opaque strings: there are three digits today, more past 999. An address with no display name is written `<EMAIL_005>`. Phone numbers are normalized before numbering, so every way of writing a number gets one placeholder.
- **Sorting by time:** offsets differ between messages, so sort by parsed time, not by the `timestamp` string (rag stores a numeric timestamp for this).
- **Thread order:** `messages.jsonl` lists each thread's messages together, in thread order (position 0 first), as `preprocess` writes them. rag takes each message's previous message from this order for its reply excerpt.
- **Safe failure:** `preprocess` exits non-zero on any failure and never leaves half-written files (write to a temporary file, then rename).

### `manifest.json`

```json
{
  "created_at": "2026-10-19T14:00:00Z",
  "git_commit": "eed41cd...",
  "counts": {"total": 20, "per_user": {"user_01": 10, "user_02": 10}},
  "sha256": {
    "data/raw/threads.jsonl": "...",
    "data/processed/messages.jsonl": "..."
  }
}
```

`sha256` covers every input and output file of `preprocess`.

### Vector database

- A ChromaDB server container (`chromadb` in `docker-compose.yml`, pinned version).
- One collection per user, named `messages_<user_id>` (e.g. `messages_user_01`), using cosine distance. `rag` rebuilds every collection from scratch on each run and deletes `messages_*` collections for users no longer in `users.json`. Every user in `users.json` gets a collection, even with no messages.
- Collection metadata: `user_id`, `user_name` (display name from `users.json`), `indexed_at` (UTC ISO time), `input_path` and `input_sha256` (the indexed messages file), `used_sample_data` (bool), `manifest_git_commit` and `manifest_created_at` (from `manifest.json`, `""` if absent), `embedding_model`.
- Collection metadata also records how it was embedded: `embedding_model`, `embedding_dimension`, `embedding_task_document` (`RETRIEVAL_DOCUMENT`), `embedding_task_query` (`RETRIEVAL_QUERY`), `embedding_token_limit`, and `chunks_over_token_limit` (always 0). Collections have no Chroma embedding function: `rag` and `api` always pass vectors.
- Two kinds of chunks, told apart by `chunk_type` in the metadata:
  - **`message`**: one per message; a body too long for the model is split into overlapping pieces. Chunk id: `<message_id>-<chunk index>` (index starts at 0). Text: `Subject: <subject>\nFrom: <sender display name>\nDate: <timestamp>`, then on every message but a thread's first, `\nReplying to <previous sender's display name>: <first ~200 characters of the previous message>`, then `\n\n<body>`. These first lines repeat on every piece; names fall back to the raw sender when there is no display name.
  - **`thread`**: one per thread (a thread too long for the model is split into windows of whole messages that overlap by one message). Chunk id: `thread-<thread_id>-<window index>`. Text: `Thread: <subject>\nParticipants: <names>\n\n` then one line per message: `- <sender>, <timestamp>: <first ~300 characters of the body>`.
- Message chunk metadata (all strings or ints, never null): `chunk_type` (`"message"`), `message_id`, `user_id`, `thread_id`, `sender`, `sender_name` (`""` if the sender has no display name), `timestamp`, `timestamp_epoch` (int Unix seconds with the UTC offset applied, `0` if `timestamp` is `""`; use it to sort, never the string), `source`, `subject`, `label`, `chunk_index` (int), `token_count` (int, counted by Vertex AI).
- Thread chunk metadata: `chunk_type` (`"thread"`), `user_id`, `thread_id`, `subject`, `source`, `message_ids` (comma-separated, in thread order), `message_count`, `timestamp` and `timestamp_epoch` (of the window's first message), `chunk_index` (window), `token_count`. No `label`.
- Embeddings: Vertex AI `gemini-embedding-001` in `us-central1` (settings `EMBEDDING_MODEL`, `GOOGLE_CLOUD_PROJECT`, `EMBEDDING_LOCATION`), through google-genai with application-default credentials. Stored chunks use task type `RETRIEVAL_DOCUMENT`, searches `RETRIEVAL_QUERY`. Over-limit text is rejected, never truncated. Indexing and search must use the same model; the api refuses a collection whose `embedding_model` differs.
- `rag` requires timestamps to be ISO 8601 with a UTC offset (or `""`), every message's `user_id` to be in `users.json`, and `user_id`s not to end with `_` (Chroma collection names must end with a letter or digit). Otherwise it exits non-zero without touching the index. A failed embedding call also stops it before the index is touched.
- If `data/processed/messages.jsonl` is missing, `rag` indexes `samples/` instead and logs a warning (`used_sample_data` is then `true`).
- Details: `src/rag/README.md`.

### API

- `GET /health` → `{"status": "ok"}`
- `GET /users` → users that have a `messages_<user_id>` collection, read from collection metadata (`user_name` and `indexed_at`, set by `rag`):

  ```json
  [{"user_id": "user_01", "name": "Priya Shah", "indexed_at": "2026-10-20T01:20:48+00:00"}]
  ```

- `POST /search` with `{"user_id": str, "query": str, "k": int = 5, "label": str | null = null}` returns:

  ```json
  {
    "user_id": "user_01",
    "query": "when is my Northbridge interview?",
    "results": [{"text": "...", "score": 0.82, "metadata": {"message_id": "...", "user_id": "user_01"}}]
  }
  ```

  It only searches `messages_<user_id>`, never another user's collection. Each result is one message (its best message chunk's `text` and `metadata`), never a thread chunk, and no message appears twice. Results come best first. `score` (higher is better, rounded to 3 places) is `0.5 × own + 0.5 × thread`: `own` is the query's similarity (`1 - cosine distance`) to the message's best message chunk, and `thread` is its similarity to the best thread chunk that contains the message (`own` again if there is none). The weight is `THREAD_WEIGHT` in `message_search.py` (identical in rag and api), chosen on the dev queries (see `docs/evidence/rag_experiments.md`). So `score` ranks the results of one search; it is not a raw cosine similarity, can't be compared with Milestone 2 scores (MiniLM, own similarity only), and isn't a calibrated relevance threshold. `k` is 1–20, `query` can't be blank, and the optional `label` (one of the six labels) limits results to that label. A `user_id` that doesn't match `^[a-z0-9_]+$` or has no collection returns `400` `{"detail": "unknown user"}`. Other invalid input returns `422`. `/search` returns `503` if ChromaDB is unreachable (also `/users`), if the user's collection was built with a different embedding model (the detail says to rerun rag), or if Vertex AI can't embed the query.

  See `src/api/README.md` for examples.

### Classifier

Labels live Gmail emails for the web app; it doesn't read the pipeline's files. Details and examples: `src/classifier/README.md`.

- `GET /health` → `{"status": "ok", "model": "gemini-3.8-flash", "rules_version": "1.5"}`. `rules_version` comes from `docs/data/labeling_rules.md`.
- `POST /classify` with `{"thread": [{"from", "date", "subject", "body", "to"?, "from_user"?}], "target_index": int, "message_id"?: str}` returns `{"label", "needs_response", "reason", "model", "rules_version", "latency_ms"}`. `label` is one of the six labels above. Earlier messages are context; messages after `target_index` are ignored. Errors (`422`, `502`, `503`, `500`) never include a label.
- The web app caches answers in `data/fixture.db` (table `classifications`), keyed by account (sha256 of the signed-in email) and Gmail message id, classifies again when `rules_version` changes, and deletes the account's rows on sign-out.
- The prompt includes `docs/data/labeling_rules.md` except its "Not adopted" and "Change log" sections (`docs/data/training_conflicts.md` is never sent); the classifier won't start if one of those headings is missing, so moving a section means updating `EXCLUDED_SECTIONS` in `src/classifier/prompt.py`.

### Drafter

Drafts a reply to one email for the web app; it doesn't read the pipeline's files, Gmail or Calendar (the web app sends everything). Details, full examples and the checks: `src/drafter/README.md`.

- `GET /health` → `{"status": "ok", "model": "gemini-3.8-flash", "embedding_model": "gemini-embedding-001", "rules_version": "2.0"}`. `rules_version` is the version of `src/drafter/rules/default_rules.json`.
- `POST /draft` with `{"thread": [{"from", "to", "date", "subject", "body", "id"?, "from_user"?}], "target_index": int, "user": {"name", "email", "timezone"}, "classification"?: {"label", "needs_response", "reason"}, "busy": [{"start", "end", "calendar"?}], "events"?: [{"start", "end", "title", "calendar"?}], "busy_until"?: str, "past_messages"?: [{"id", "from", "to", "date", "subject", "body", "thread_id"?, "from_user"?}], "now"?: str, "rules"?: {...}, "regenerate"?: bool, "message_id"?: str}`. Times are ISO 8601 with a UTC offset; `timezone` is an IANA name. `busy` (free/busy) is always blocked; `events` (titles) only set each busy event's tier; `calendar` is a short label (`^[A-Za-z0-9_-]{0,20}$`, the web app sends `"0"`, `"1"`, ...), never a calendar id. `rules` is the user's rules (below). Without `classification`, the drafter calls the classifier (`CLASSIFIER_URL`, with a Google ID token when it's an `https://` Cloud Run URL).
- Returns `{"status", "draft_text", "action", "offered_times", "accepted_time", "confirmed_time", "checks", "context_used", "warnings", "move_suggestions", "error", "error_type", "label", "needs_response", "meeting_minutes", "model", "rules_version", "attempts", "latency_ms", "usage"}`. `status` is `drafted`, `no_reply_needed`, `no_free_time` or `error`; `draft_text` is `""` unless `drafted`. Each time is `{"start", "end", "label"}` in the user's time zone. `checks` lists seven checks (`name`, `passed`, `detail`); a draft is returned only if all pass. `context_used` lists the past emails given to the model (`id`, `score`, `cited`, `why`). `move_suggestions` (only with `no_free_time`) lists up to 3 events the user could move: `{"tier", "title", "start", "end", "label", "needs_approval", "opens": [time]}`. Valid requests always get `200`; invalid input (including invalid rules) gets `422`.
- `GET /rules/defaults` → `{"rules_version", "rules", "description", "limits": {name: {"min", "max", "unit", "label"}}, "tiers", "max_keywords", "max_keyword_chars"}`.
- `POST /rules/validate` with `{"rules": {...}}` → always `200`: `{"valid", "errors": [{"field", "message"}], "rules"` (canonical form, or `null`), `"effective", "rules_version", "description"}`. Stores nothing.
- The drafter stores nothing (no database or volume). The web app stores no draft text: drafts, from Draft reply in Gmail or the background check, live in the user's Gmail (Fixture keeps ids and a fingerprint). Logs on both sides hold message ids, statuses, counts, check names, tokens and timing, never email text, event titles, keywords or the draft.

### Tracker

Follows one scheduling thread for the web app; it doesn't read the pipeline's files, Gmail or Calendar (the web app sends everything) and holds no Google credentials. Details, examples and every check: `src/tracker/README.md`.

- `GET /health` → `{"status": "ok", "model": "gemini-3.8-flash", "rules_check": "rules_v2"}`.
- `POST /track` with `{"thread_id", "thread": [{"from", "to", "cc"?, "date", "subject", "body", "from_user", "id"?, "label"?, "needs_response"?}], "user": {"name", "email", "timezone"}, "busy": [{"start", "end", "title"?, "event_id"?, "attendees"?, "fixture_thread_id"?}], "busy_until"?, "rules"?: {...}, "stall_after_days"?, "now"?}`. `rules` is the user's rules (format v2, below); `title` sets a busy event's tier (used in code only); `event_id`, `attendees` and `fixture_thread_id` let the tracker tell that an event **is** this meeting.
- Returns `{"status", "stage", "waiting_on", "next_step", "summary", "reasons", "meeting_time", "evidence", "event", "checks", "warnings", "rules_warnings", "last_message", "idle_days", "decided_by", "error", "error_type", "model", "rules_check", "rules_version", "attempts", "latency_ms", "usage"}`. `stage` is `waiting_on_me`, `waiting_on_them`, `stalled`, `time_agreed`, `booked`, `completed`, `cancelled`, `needs_review` or `not_scheduling`. `event` (only with `time_agreed`) is a Google Calendar `events.insert` body with `extendedProperties.private.fixtureThreadId`. `rules_warnings` lists rules the agreed time breaks that the user may accept (notice, how far ahead). Valid requests always get `200`; invalid input gets `422`.
- The web app keeps, per account and Gmail thread id (`data/fixture.db`, table `tracked_threads`): the stage, `waiting_on`, `next_step`, the newest message id and count, the agreed `meeting_start`/`meeting_end`/`meeting_label`, failed check names, the number of rule warnings, `rules_version`, the last error type and attempts, and `event_id`/`booking` for the event it added. Never the summary, reasons, event title or attendees (they can quote emails). Rows are kept on sign-out.
- The tracker stores nothing. Logs on both sides hold thread ids, stages, counts and check names; never email text, subjects, addresses, event titles or times.

### Chat

Answers questions about the user's emails and schedule for the web app's chat page (`src/chat`, port
8005). Gemini chooses which **tool** to call and phrases the answer; the tools compute times and look
things up from the data in the request, so **code supplies every fact**. A **grounding check** in code
rejects a reply that names a date or time that isn't in a tool result, the user's own messages or `now`
(and a weekday written next to a date must be that date's weekday). The model then gets one retry with
the problem explained; if it still fails, code builds a plain reply from the tool results. Same pattern
as the drafter: the model proposes, code decides. The chat holds **no Google credentials** and stores
nothing; the web app gathers the signed-in user's data and sends it with each request. Details: `src/chat/README.md`.

| Mode | Who | Tools offered |
|---|---|---|
| `demo` | the service only: the web app no longer offers it (removed Dec 14, 2026) | `search_emails` over one fake demo mailbox (through the api's `POST /search`) |
| `account` | the signed-in user | `search_emails` over the recent inbox emails the web app sent, `list_events`, `find_free_times`, `scheduling_threads` |

- `GET /health` → `{"status": "ok", "model": "gemini-3.8-flash"}`.
- `POST /chat` request:

  ```json
  {
    "mode": "demo",
    "messages": [{"role": "user", "content": "when is my Northbridge interview?"}],
    "now": "2026-12-02T16:00:00-05:00",
    "user": {"name": "Priya Shah", "email": "priya.shah@example.com", "timezone": "America/New_York"},
    "mailbox": "user_01",
    "schedule": null,
    "emails": null
  }
  ```

  - `messages`: the conversation so far, oldest first, at most 20. `role` is `user` or `assistant`. The
    last one is the user's. `content` is 1 to 2000 characters.
  - `now`: ISO 8601 with a UTC offset. `user.timezone`: an IANA name.
  - `mailbox`: `demo` only (required there, `null` in account mode). A demo `user_id` (`^[a-z0-9_]+$`).
  - `schedule`: `account` only (required there, `null` in demo):
    `{"events": [{"start", "end", "title"}], "busy_until", "rules": {...}, "threads": [{"thread_id", "subject", "with", "stage", "agreed_start", "agreed_end"}]}`.
    `rules` is the user's rules (format v2, below), as the web app stores them (or `{}` for defaults).
  - `emails`: `account` only (`null` in demo; `null` in account mode means no emails to search). The recent
    inbox, at most 50: `[{"id", "thread_id", "from", "date", "subject", "snippet", "label"?}]`.
- Response: always `200` for a valid request; `422` for invalid input; `503` if Gemini or the api can't be reached.
  Gemini rate limits and server errors are retried 3 times (waits of 2, 4 and 8 s); if Gemini is still rate
  limited, the `503` carries a `Retry-After` header, and the web app tells the user it's busy rather than down.

  ```json
  {
    "reply": "Your Northbridge interview is Thursday, Nov 12 at 3:30 PM.",
    "sources": [{"kind": "email", "id": "abc123", "thread_id": "t1", "title": "Northbridge interview",
                 "detail": "From: recruiter@northbridge.example · Nov 10"}],
    "tools_used": ["search_emails"],
    "grounded": true,
    "gemini_calls": 2
  }
  ```

  - `gemini_calls`: how many Gemini calls the answer made, the grounding retry included (added in MS5;
    the web app used it for the public demo's daily budget, since removed, and never shows it).
  - `sources`: what the reply relied on, from the tool results (never invented by the model), at most 10.
    `kind` is `email`, `event`, `free_time` or `thread`. `id` and `thread_id` are present for emails and
    threads (`null` otherwise); the web app turns a thread id into a Gmail link in account mode.
  - `grounded`: `true` if the reply passed the grounding check (first try or the retry). `false` means the
    reply was built by code from the tool results.
- Tools (inside the chat service):

  | Tool | Arguments | Returns |
  |---|---|---|
  | `search_emails` | `query`, `k` (1–5) | matching emails. Demo mode: the api's `POST /search` for `mailbox`. Account mode: simple keyword scoring over `emails` |
  | `list_events` | `start_date`, `end_date` (YYYY-MM-DD, user's time zone) | events from `schedule.events` in that range |
  | `find_free_times` | `start_date`, `end_date`, `minutes` (optional, default from the rules) | free slots computed in code from `schedule.events` and `schedule.rules` (identical copies of the drafter's `rules.py`, `tiers.py`, `slots.py`, `rules/default_rules.json`; a test fails if they drift, like the tracker's) |
  | `scheduling_threads` | `stage` (optional) | threads from `schedule.threads` |

  At most 2 tool rounds per request; a Gemini call that takes over 15 s is sent again at once. In account mode the web app reads Calendar and Gmail in parallel and reuses them for 2 minutes, in memory only (dropped on sign-out or a rules change).
- **Privacy:** logs hold mode, tool names, counts, statuses, tokens and timing only. Never message text,
  email text, subjects, names, addresses, event titles or times. Nothing is saved.

### Rules (format version 2)

Each user's scheduling rules, owned by the drafter (defaults in `src/drafter/rules/default_rules.json`, validation in `src/drafter/rules.py`), stored by the web app (`data/fixture.db`, table `user_rules`: account hash, rules JSON, `rules_version`, time) and sent as `rules` in every `POST /draft` and `POST /track`. The tracker checks them with identical copies of the drafter's rules code (a test fails if they drift). All keys are optional; a missing key means the default; unknown keys are refused:

```json
{
  "weekly_hours": {"mon": {"start": "09:00", "end": "17:00"}, "tue": {"start": "09:00", "end": "17:00"},
                   "wed": {"start": "09:00", "end": "17:00"}, "thu": {"start": "09:00", "end": "17:00"},
                   "fri": {"start": "09:00", "end": "17:00"}, "sat": {"start": "10:00", "end": "14:00"}, "sun": null},
  "buffer_minutes": 15,
  "min_notice_hours": 24,
  "horizon_days": 14,
  "default_meeting_minutes": 30,
  "slot_step_minutes": 30,
  "event_tiers": {"fixed": ["exam", "practice"], "protected": ["office hours"], "flexible": ["gym", "lunch"],
                  "default": "protected"}
}
```

- `weekly_hours`: all seven days; each a 24-hour `start`/`end` window in the user's calendar time zone (`end` may be `"24:00"`) or `null` for no meetings that day.
- `buffer_minutes` (0-180) applies around Fixed and Protected events only; `min_notice_hours` (0-336); `horizon_days` (1-60); `default_meeting_minutes` (10-240); `slot_step_minutes` (5-120, not on the settings page).
- `event_tiers`: keywords (lowercase, whole words or phrases, at most 30 per tier and 40 characters each, each in one tier only) matched against event titles; the strictest matching tier wins; `default` is the tier of everything else. Busy events are never offered whatever their tier (in code).
- Defaults (version `2.1`, since Dec 14, 2026): 9:00-18:00 Monday to Friday, no weekends, 15-minute buffer, 24 hours' notice, 14 days ahead, 30-minute meetings (version `2.0` was 8:00-20:00 every day).
- `rules_version`: `"2.1"` for the defaults, else `"2.1+"` and 8 hex characters of the sha256 of the canonical rules (what `POST /rules/validate` returns as `rules`). The same rules always give the same version. A change to the format bumps the major version; a change to the defaults bumps the minor one.

Inside Docker, `rag` and `api` reach ChromaDB at `CHROMA_HOST=chromadb`, `CHROMA_PORT=8000`, the frontend reaches the classifier at `CLASSIFIER_URL=http://classifier:8002`, the drafter at `DRAFTER_URL=http://drafter:8003`, the tracker at `TRACKER_URL=http://tracker:8004` and the chat at `CHAT_URL=http://chat:8005`, and the drafter reaches the classifier at `CLASSIFIER_URL=http://classifier:8002`.
