# CLAUDE.md

Guidance for AI coding agents working in this repo.

## Project

Fixture is a Harvard AC215 course project by Dylan Tellado and Will Sherwood. It is an autonomous scheduling assistant for students who are recruiting or building their networks. After the user sends the first email, Fixture handles the back-and-forth through a confirmed meeting and updates the user's calendar on its own, without asking for approval at each step. Users will also be able to text it to ask about their schedule.

**Core goal: trust.** Fixture must never break a rule the user has set, such as moving or booking over a commitment marked as fixed.

**Current thinking:** an AI agent reads and responds to scheduling emails. Separate, predictable logic checks every proposed action against the user's rules before anything changes on the calendar. Models, data, and tools are not decided yet.

## Project status and flexibility

- **Early and exploratory:** the overall goal (a trustworthy, autonomous scheduling assistant) is set. The design, features, data, models, and tools are all open to change.
- **Nothing is final:** that includes existing code, file structure, and past decisions. If a request conflicts with what's already in the repo, follow the request and point out the conflict.
- **Don't lock in on one approach:** for a meaningful design choice, briefly lay out the options and tradeoffs and ask which we want. Don't pick one and build heavily around it.
- **Prefer simple, easy-to-change solutions** so we can pivot without large rewrites.
- **Keep this file current:** if a request changes the project's direction, update CLAUDE.md to match.

**What exists so far:** a Google connection proof of concept and the Milestone 2 search pipeline on fake data. `src/ingest` has a command-line Calendar check, and `src/frontend` has a web app that reads Calendar and Gmail. **First sign-in:** a one-time setup page (`/setup`: hours per weekday from the drafter's defaults, in the calendar's time zone; Fixed keywords with suggestions from recurring event titles; the auto-draft switch) comes before everything; until it's saved, `/` and `/settings` redirect to it and the background check skips the account (table `setup_done`; users with saved rules count as done). **No demo:** the no-sign-in demo chat was removed after the MS5 showcase (Dec 14, 2026); every page but sign-in, `/about`, `/privacy` and `/health` needs sign-in. **Limits:** `usage_limits.py` limits each account's chat questions, Draft reply and thread reviews per minute and per day (in memory; 429 with Retry-After). **Delete my data** (bottom of `/settings`, `POST /settings/delete-account`): deletes every row stored for the account, revokes Fixture's Google access (`google_data.revoke_access`) and signs out. The dashboard labels the signed-in user's 20 most recent emails with the `classifier` service (Gemini on Vertex AI, following `docs/data/labeling_rules.md`): a label, a "Needs response" badge and a one-line reason, cached per account and Gmail message id in `data/fixture.db` (deleted on sign-out), with the old keyword match as a fallback when the classifier is down. Emails that need a response get a "Draft reply" button: the web app gathers the thread, Calendar free/busy for the user's horizon, event titles (for tiers only), the calendar's time zone and recent emails with the sender (read-only), and the `drafter` service returns a reply whose times are computed and checked in code (never an unchecked draft); the draft tab puts it in Gmail drafts (`POST /api/draft-reply/save`: one draft in the thread; never a second draft, never over a newer message; recorded in `activity_store` like a background draft) and opens Gmail, or, without `gmail.compose`, shows the checked text with Copy and Open in Gmail. **Auto-drafts:** for users who granted `gmail.compose`, a background check in the web app (`auto_drafts.py`, every 3 minutes) puts a checked reply in Gmail drafts for each new email that needs one (new email only, once per email, never over a draft the user edited; it deletes its own untouched draft when a newer message arrives), and lists the rest in the dashboard's "Needs you" list with the reason; an email you already answered in its thread leaves that list at once, via `google_data.replied_to`. "Needs you" is one row per thread: those emails, Gemini's needs-response emails, and tracked threads at "Waiting on you" (`main.needs_you`), with "Review draft in Gmail" when Fixture's draft is waiting; rows name the other person (`main.thread_with`), dates are in the calendar's time zone (`google_data.localize_dates`), and the classifier's reasons are shown without rule ids (`live_labels.plain_reason`). If the classifier still fails on an email's last try and its subject and first lines have no scheduling words, the auto-drafter skips it instead of asking the user. `classifier_client.CLASSIFY_TIMEOUT` (135 s) must exceed the classifier's own Gemini retries (4 × 30 s; a test reads `src/classifier/gemini.py`). The dashboard is two lists, "Needs you" and "Scheduling threads", with recent emails, events and activity folded below; `static/busy.js` adds a page loading bar and button spinners on every page. **Tracking:** the same background check follows every signed-in user's scheduling threads with the `tracker` service (port 8004): the dashboard's "Scheduling threads" card shows each one's stage (waiting on you, waiting on them, stalled, time agreed, booked, needs review), and the tracker checks an agreed time against the user's full rules (format v2, identical copies of the drafter's rules code); the event's title is built in code as "<purpose> with <header names>", never the user's name (`booking.compose_title`), and its location can be a service the thread names ("Zoom"). **Fixture never sends email, and writes to a calendar only to add a meeting the user approved on the dashboard** (Review, then "Add to my calendar": a last check with fresh data, one event per thread, no guests, `sendUpdates="none"`; scope `calendar.events.owned`, optional at sign-in). **Rules:** a settings page (`/settings`) where each user sets days and hours per weekday, buffer, notice, horizon, default meeting length and three event tiers (Fixed, Protected, Flexible by title keywords); the drafter owns the format (v2), defaults and validation (`GET /rules/defaults`, `POST /rules/validate`) and stores nothing; the web app stores each user's rules in `data/fixture.db` and sends them with every draft request; `rules_version` (`2.1+<hash>`) records which rules a draft followed; defaults version 2.1 (Dec 14, 2026) are 9:00-18:00 Monday to Friday, no weekends (2.0 was 8:00-20:00 every day). `ingest` and `preprocess` are working one-shot jobs over a generated, fictional email corpus of 4 users (see `docs/data/corpus_notes.md`; plan in `docs/data/generation/`); `rag` embeds each user's messages and threads with Vertex AI (`gemini-embedding-001`) into their own ChromaDB collection (each message chunk carries its thread subject and a "Replying to" excerpt; each thread also gets a chunk); `api` answers `GET /health`, `GET /users`, and `POST /search`, which searches one user's collection only and returns messages (never threads), ranked by their own and their thread's similarity; `src/rag/check_retrieval.py` scores 47 queries split into dev and test and logs every setup to `docs/evidence/rag_experiments.md`; `classifier` answers `GET /health` and `POST /classify`; `drafter` answers `GET /health` and `POST /draft`. **Chat** (MS4): the `chat` service (port 8005) answers `GET /health` and `POST /chat` for the web app's chat page: Gemini function calling over tools that are plain code (`search_emails` over the signed-in user's recent emails, or, in the service's demo mode that the web app no longer uses, over a demo mailbox through the api; `list_events`, `find_free_times` with identical copies of the drafter's rules code, and `scheduling_threads` over data the web app sends), at most 2 tool rounds (Gemini calls over 15 s resent at once; 429/5xx retried with 2, 4, 8 s waits; still rate limited → 503 with Retry-After, shown as "busy"), and a grounding check in code (every date and time in the reply must appear in a tool result, the user's messages or now; one retry, then a plain reply built by code with `grounded: false`). It holds no Google credentials and stores nothing; its response also says how many Gemini calls it made (`gemini_calls`, added in MS5 for the demo's daily budget; unused since the demo was removed); contract in the README's Data contract → "Chat".

**Milestone 3:** the `classifier` is deployed to Cloud Run (`fixture-classifier`, us-east1, https://fixture-classifier-622192804476.us-east1.run.app), authentication required (callers need `roles/run.invoker`), with structured JSON logs, log-based metrics, a Monitoring dashboard, an uptime check and an error-rate alert. The web app uses the local classifier by default; with `CLASSIFIER_URL` set to the Cloud Run URL in `.env` it calls the deployed one with a Google ID token from the gcloud application-default credentials (`src/frontend/classifier_client.py`, cached until shortly before it expires; see the README's "Use the deployed classifier"). Evidence: `docs/evidence/ms3/`. Also in MS3: the `drafter` service (port 8003, Cloud Run-ready image, not deployed) and the dashboard's Draft reply; its 16 fake scenarios run against the real Gemini are in `docs/evidence/ms3/draft_scenarios.md`.

**Milestone 4:** CI on GitHub Actions (`.github/workflows/ci.yml`): ruff with the default rules (`ruff.toml`; `ruff format` is not enforced), every project's tests with coverage (`.coveragerc`, fails under 50%; 70% since MS5), and system tests (`tests/system`) against the Docker Compose stack started without the data jobs. The test jobs have no Google Cloud credentials, so nothing in them calls Gemini or Vertex AI (only MS5's `deploy` job authenticates). Design: `docs/design.md`; testing: `docs/testing.md`. Keep both current when services or tests change.

**Milestone 5:** the whole app is written to run on GKE Autopilot (`fixture-cluster`, us-east1, namespace `fixture`) from `deploy/` (not created yet: the scripts are reviewed, then run by hand; guide in `docs/deployment.md`). `deploy/pulumi/` is the same infrastructure and app as a Pulumi program (MS5 rubric), which adopts the existing resources with `pulumi import`; the shell scripts keep working. `deploy/k8s/` is plain YAML with double-underscore placeholders filled by `deploy/render_manifests.sh`: a Deployment and Service per service with probes on `/health` and requests and limits, ConfigMap `fixture-config`, Secrets `fixture-web-secrets` and `fixture-oauth-client` (created by `setup_cluster.sh` from the local `.env` and `secrets/`; never committed), Workload Identity (KSA `fixture-vertex` → GSA `fixture-gke@` for Vertex AI; the frontend and chromadb run as `fixture-basic`, no Google identity), a GCE Ingress on the static IP `fixture-ip` with a Google-managed certificate for `<ip-with-dashes>.sslip.io`, disks for ChromaDB and the web app's `fixture.db` (so one replica each), autoscalers on api and chat, and the `rag-index` Job that builds the demo index from ConfigMap `rag-corpus`. Images go to Artifact Registry as `us-east1-docker.pkg.dev/fixture-ac215-96dhbm/fixture/<service>:<12-character commit>`, built by `deploy/build_images.sh` with Cloud Build as `fixture-builder@` (`deploy/cloudbuild.yaml`; nothing is built locally) or, with `IMAGE_BUILDER=docker`, with local Docker (CI does that). **The deployed classifier image changes only through the ML gate:** the Vertex AI pipeline (`src/pipeline`) scores the held-out users 11–12, `validate` (`gate.py`, thresholds in `THRESHOLDS`, reasoning in `docs/ml_workflow.md`) fails the run if a metric is under its threshold, and only then `deploy-classifier` rolls it out; `deploy/deploy.sh` keeps the classifier image that is running. CI adds a `manifests` job (render and kubeconform) and a `deploy` job on push to main (Workload Identity Federation as `fixture-github-ci@`, only when the repo variable `DEPLOY_TO_GKE` is `true`), which also starts the pipeline when the classifier, its rules or the data code changed. The web app answers `GET /health` (the load balancer's check). Writing for the showcase is in `docs/ms5/` (blog post, video script, diagrams as PNGs, the QR code from `deploy/make_qr.py`); evidence to capture is listed in `docs/evidence/ms5/README.md`. The MS3 Cloud Run classifier is unchanged; GKE runs its own copy, called inside the cluster without ID tokens.

## Milestone 2

**Scope:** a searchable, per-user email pipeline on fake data. Generated multi-user scheduling emails flow through `ingest` → `preprocess` → `rag`, which indexes each user's messages in ChromaDB. The `api` searches one user's messages at a time, and the frontend gets a search page.

**The contract:** the "Data contract" section of `README.md` is the source of truth for file paths, the message schema, labels, id rules, the vector database layout, and the API. Read it before working on any service. Don't change it without telling the other person, and update it in the same PR as the change.

**Ownership:**
- **Will:** data generation (`src/generate`), `src/ingest`, `src/preprocess`, DVC, labels, test scenarios, `experiments/classifier_tuning` (W&B tuning runs), `src/pipeline` (the Vertex AI pipeline; its MS5 `validate` and `deploy-classifier` steps and `gate.py` came from Dylan's MS5 branch), `src/chat` and the `chat` service
- **Dylan:** `src/rag`, `src/api`, `src/classifier`, `src/drafter`, `src/tracker`, the frontend (search page, then chat page, live labels, Draft reply, auto-drafts, setup and settings pages, scheduling threads and approval), the `chromadb`, `classifier`, `drafter` and `tracker` services, the mockup, `deploy/` (GKE)
- **Both:** `docker-compose.yml` (each edits only their own services), `.github/workflows/`, `README.md`, `docs/` and evidence

Will and Dylan build in parallel with separate Claude Code sessions. Stay inside your owner's area; if a change is needed in the other person's area, say so instead of making it.

## Current structure

This is the starting layout, not a final architecture. Folders and services may be renamed, merged, split, or removed.

```
docker-compose.yml   runs all services together, in pipeline order (see README)
.env.example         template for .env (copy it, never commit .env)
.github/workflows/   ci.yml: lint, unit-tests, system-test, manifests, and deploy (push to main only)
deploy/              GKE (MS5): config.sh (names), k8s/ (manifests with placeholders), render_manifests.sh,
                     setup_cluster.sh (once), build_images.sh, deploy.sh, setup_github_ci.sh (once),
                     scaling_demo.sh, smoke_test.sh, teardown.sh, make_qr.py; see docs/deployment.md
                     pulumi/: the same infrastructure (APIs, registry, Autopilot cluster, static IP,
                     fixture-gke@ and Workload Identity) and the deploy/k8s/ manifests as a Pulumi
                     program (Python, own uv project; state in gs://fixture-ac215-96dhbm-dvc/pulumi;
                     import.json adopts the existing resources). Secrets, the rag-index Job, image
                     builds and CI deploys stay with the scripts. Never run pulumi up/import/destroy
                     from an agent session: a project owner runs them by hand
dvc.yaml, dvc.lock   DVC data pipeline (generate -> assemble -> ingest -> preprocess) and its pinned hashes;
params.yaml          generator settings (seed, threads per user, writer model); rules in docs/data/versions.md
data/                three kinds of files (same list in README and docs/data/versions.md):
                     - tracked by DVC (bucket gs://fixture-ac215-96dhbm-dvc; get them with `dvc pull`, never
                       edit by hand): data/base/ (data-v1), data/generated/ (src/generate's output),
                       data/source/ (both assembled: what ingest reads, plus splits.json and
                       thread_states.jsonl), data/raw/threads.jsonl, data/processed/messages.jsonl and manifest.json
                     - in git: data/eval/ (held-out classifier test set, never tune or train on it, see its
                       README; frozen at tag eval-v1; v1.1/ is it under rules v1.5) and the data/*.dvc pointers
                     - only local: fixture.db (the web app's encrypted logins), data/cache/generate/ (cached
                       Claude writes), data/processed/run.json, and the eval work/ and processed/ folders
experiments/         one-off experiments, each its own uv project (gemini_baseline/: Gemini on the training data;
                     classifier_tuning/ (Will): needs_response tuning runs over harnesses/ + rules, tracked in W&B)
samples/             fake data safe to commit: users.json, messages_sample.jsonl (processed schema)
secrets/             local credentials (git-ignored), see "Google access" below
src/
  generate/     (Will) writes fictional threads state-first: cards/ + seed -> scenarios with true labels,
                needs_response and thread states (acts.py follows labeling_rules.md) -> Claude writes the
                text -> data/generated/; `assemble` builds data/source/. Needs ANTHROPIC_API_KEY
  ingest/       validates and dedups source threads -> data/raw/threads.jsonl; validate.py checks thread files;
                also google_auth.py and list_events.py (Calendar check)
  preprocess/   cleans, anonymizes, flattens -> data/processed/messages.jsonl + manifest.json
  rag/          embeds each user's message and thread chunks with Vertex AI into ChromaDB (messages_<user_id>);
                embeddings.py and message_search.py are copied, identical, into api/ (tests check);
                query.py searches from the command line; check_retrieval.py scores retrieval_cases.json
                (dev/test split, never tune on test) and appends to docs/evidence/rag_experiments.md
  api/          FastAPI app (port 8000): GET /health, GET /users, POST /search; ChromaDB access in chroma_store.py;
                embeds queries with Vertex AI and refuses a collection built with another embedding model
  (chromadb)    ChromaDB server from a pinned image, no folder (host port 8001)
  classifier/   FastAPI service (port 8002, or $PORT): POST /classify labels one email in its thread with
                Gemini on Vertex AI (label, needs_response, reason); prompt.py builds the prompt from
                docs/data/labeling_rules.md minus "Not adopted" and "Change log" (it fails at
                startup if one of those headings is missing; training_conflicts.md is never read),
                gemini.py calls the model, logs.py writes allow-listed JSON log fields only; uses
                gcloud application-default credentials locally, never logs or saves email text.
                deploy.sh deploys to Cloud Run; cloud/ has setup.sh, build_context.sh (image =
                committed code + exact rules file), monitoring.sh and its configs; examples/ has
                fake requests
  drafter/      FastAPI service (port 8003, or $PORT), stateless (no database, no volume): POST /draft
                drafts a reply to one email from the request alone (thread, user, busy times, event titles,
                past emails, the user's rules, optional classification; no Google user credentials);
                GET /rules/defaults and POST /rules/validate (the rules format v2: defaults and validation
                with messages for people, the single source of truth). pipeline.py runs the steps:
                classification (or a call to the classifier
                through classifier_client.py, an identical copy of the frontend's: ID token if CLASSIFIER_URL
                is https; tests check the copies match), rules.py (format v2: weekly_hours per weekday,
                buffer, notice, horizon, meeting length, event_tiers; rules/default_rules.json + the
                request's rules, versioned "2.1+<hash>"; busy events never offered, in code), tiers.py
                (Fixed/Protected/Flexible: which busy time gets a buffer, and move_suggestions when
                nothing is free), slots.py
                (free slots/windows, DST-safe), meals.py (a breakfast/brunch/lunch/dinner invitation only gets
                times in that meal's window, intersected with the user's hours; never widens them), context.py (top 5 past emails by gemini-embedding-001),
                draft.py (one Gemini call, JSON, picks slot ids), checker.py + mentions.py (every time and
                every date/time in the text checked in code; one retry, then status error, no draft);
                logs.py allow-lists log fields. scenarios/ + run_scenarios.py write
                docs/evidence/ms3/draft_scenarios.md
  tracker/      FastAPI service (port 8004, or $PORT), stateless, no Google credentials: POST /track says
                where one scheduling thread stands (stage, waiting_on, next_step) and, when both sides
                agreed and every check passes, returns a ready events.insert body (with the private
                fixtureThreadId marker); it never writes anything. facts.py + the label fast path, then
                at most one Gemini read (reader.py); agreement.py and booking.py check the agreement and
                the calendar in code; booking_rules.py (UserRules, "rules_v2") checks the user's rules
                with identical copies of the drafter's rules.py, rules/default_rules.json, tiers.py and
                slots.py (test_rules_check.py fails if they drift): hours, tier buffers, busy clashes
                and invalid rules block; notice and horizon only warn (rules_warnings). logs.py
                allow-lists log fields; scenarios/ + run_scenarios.py write
                docs/evidence/tracker_scenarios.md
  chat/         (Will) FastAPI service (port 8005, or $PORT), stateless, no Google credentials: POST /chat answers
                a question about the user's emails and schedule. chat.py runs the loop: Gemini (gemini.py,
                function calling, automatic calling off) picks tools from tools.py (demo: search_emails through
                the api's POST /search for one mailbox; account: search_emails keyword scoring over the sent
                emails, list_events, find_free_times, scheduling_threads), at most 2 rounds; grounding.py checks
                every date, time and weekday in the reply against the tool results, the user's messages and now
                (one retry, then a code-built reply, grounded=false); sources come only from tool results.
                rules.py, tiers.py, slots.py and rules/default_rules.json are identical copies of the drafter's
                (test_rules_copies.py fails if they drift). logs.py allow-lists log fields; run_scenarios.py
                writes docs/evidence/chat_scenarios.md
  pipeline/     (Will; gate and deploy step from MS5) Vertex AI pipeline: assemble -> ingest -> preprocess ->
                evaluate (held-out users 11-12 with an experiments/classifier_tuning harness) -> validate
                (gate.py: fails the run under any threshold, writes eval/validation.json) -> deploy-classifier
                (kubectl set image on GKE, only if validate passed). run_pipeline.sh uploads the data version,
                builds images, compiles and starts a run; deploy_trigger.sh + trigger/ start one when a
                data version lands (READY object); see docs/ml_workflow.md
  frontend/     FastAPI web app (port 8501): Sign in with Google, the one-time /setup page, then a dashboard of
                upcoming events (all checked calendars) and recent emails labeled by
                the classifier (keyword fallback when it's down), with Scheduling and
                Needs response filters and a "Draft reply in Gmail" link on emails that need a response
                (opens /draft/<thread>/<email> in a new tab: POST /api/draft-reply, then
                POST /api/draft-reply/save puts the checked reply in Gmail drafts, then the tab opens Gmail), "Needs you" and
                "Fixture activity"; /settings is the rules checklist, the auto-draft switch and Delete my data;
                a background thread (auto_drafts.py, AUTO_DRAFT=off turns it off) stages checked
                replies in Gmail drafts and tracks scheduling threads; the "Scheduling threads" card
                (POST /api/tracking/review and /api/tracking/approve) adds an agreed meeting
                only after the user approves it; /chat asks the chat service about the user's own
                account (sign-in required) and replaced the search page (/search redirects
                to it); /about and /privacy need no sign-in; /health for probes; one shared top bar (templates/_nav.html)
```

Inside `src/frontend/`: `main.py` (routes and sign-in), `google_data.py` (Google API calls and formatting), `credential_store.py` (encrypted SQLite storage for users' Google logins), `classifier_client.py` (calls to the classifier, with a Google ID token for Cloud Run; an identical copy is in `src/drafter`, tests check), `labels.py` (the six labels and the names people see), `live_labels.py` (labels the dashboard's emails: cache, parallel calls, fallback), `classification_cache.py` (the label cache in `data/fixture.db`: a hash of the account's email, message id, label, needs_response, reason, model, rules version, time; never email text; deleted on sign-out), `cleaning.py` (copied from `src/preprocess/cleaning.py`; keep in sync by hand), `draft_inputs.py` (gathers the drafter's inputs for Draft reply: thread, free/busy, time zone, past emails with the sender, cached label; stores nothing), `drafter_client.py` (calls to the drafter, including the rules endpoints), `auto_drafts.py` (the background check: follow-ups of Fixture's drafts, then new email, then thread tracking; Watcher thread), `thread_tracking.py` (which threads to track and when, the dashboard's words for each stage, and review/approve: the only path to a calendar write), `track_inputs.py` (gathers the tracker's inputs: cleaned thread with To/Cc and cached labels, 60 days of busy events with titles, ids, attendees and Fixture's marker, the user's rules; stores nothing), `tracker_client.py` (calls to the tracker), `tracking_store.py` (table `tracked_threads`: per account and thread id, the stage, failed check names, agreed time, event id and the booking claim; never text), `calendar_writer.py` (the only Calendar writer: create one approved event with no guests and `sendUpdates="none"`, refusing if the thread's marker event exists; nothing updates, moves or deletes events, `test_calendar_writer.py` scans for it), `gmail_writer.py` (the only Gmail writer: create a reply draft, read it back, delete it only if untouched; no send method anywhere, a test scans for one), `activity_store.py` (table `auto_drafts`: one row per account and message id, claimed before any work so nothing is drafted twice; ids, status, reason, rules version, draft fingerprint, never text), `user_settings.py` (tables `user_rules`, `auto_draft` and `setup_done`: each user's rules as the drafter's canonical JSON plus rules_version, the auto-draft switch, and when setup was finished), `settings_form.py` (the settings and setup forms to and from the rules format; `suggest_fixed` picks Fixed keyword suggestions from repeated event titles), `usage_limits.py` (per-account limits: chat 10 a minute and 200 a day, Draft reply 5 and 100, thread reviews 10 and 200; in memory, keyed by the account hash; over a limit 429 with Retry-After), `chat_inputs.py` (gathers the chat's account-mode inputs), `templates/` (Jinja HTML, including `setup.html`, `settings.html` and their shared `_rules_fields.html`), `static/` (CSS, `draft.js` for the Draft reply panel and its Save to Gmail drafts button, and `tracking.js` for the review and approve panel), `test_*.py` (tests), and `conftest.py` (throwaway settings for tests; AUTO_DRAFT=off; a fake of the drafter's rule defaults).

For Milestone 2, the pipeline is ingest → preprocess → rag (one-shot jobs) → api → frontend, as described in the README's Data contract.

Each service under `src/` is currently self-contained, with its own `Dockerfile`, `pyproject.toml`, `uv.lock`, `.python-version` (3.12), and `main.py`. Services don't import from each other, so `ingest` and `frontend` each have their own Google sign-in code.

## Google access

- Google Cloud project: `fixture-ac215-96dhbm`. Calendar and Gmail APIs are enabled.
- The OAuth consent screen is in Testing mode, so only listed test users can sign in, and logins expire after about 7 days.
- Cloud Run (classifier): the service runs as `fixture-classifier@` (only `roles/aiplatform.user` and `roles/logging.logWriter`) and Cloud Build as `fixture-builder@`; both are created by `src/classifier/cloud/setup.sh`. Ask before granting anyone `roles/run.invoker` or creating alerts that email anyone other than Dylan.
- GKE and CI (MS5; written, not created yet): pods that call Vertex AI run as the Kubernetes service account `fixture-vertex`, bound by Workload Identity to `fixture-gke@` (only `roles/aiplatform.user` and `roles/logging.logWriter`; `deploy/setup_cluster.sh`), which also gives the pipeline's runner `fixture-tuning@` `roles/container.developer` for its deploy step. GitHub Actions deploys as `fixture-github-ci@` through Workload Identity Federation (pool `github`, provider `github-actions`, accepted only for `dylantellado/fixture` on `refs/heads/main`; `deploy/setup_github_ci.sh`): Artifact Registry writer on the `fixture` repository, `roles/container.developer`, `roles/aiplatform.user`, `roles/iam.serviceAccountUser` on `fixture-tuning@` only, and `roles/storage.objectUser` on the DVC bucket limited to objects under `pipeline-`, plus `roles/storage.objectViewer` there limited to listing with a `pipeline-` prefix (`storage.googleapis.com/objectListPrefix`; listing is checked on the bucket, so the object condition can't allow it). No JSON keys anywhere. The "Fixture Web" OAuth client also needs the redirect URI `https://<host>/auth/callback` for the deployed app. Ask before widening any of these roles.
- Permissions are listed in one `SCOPES` list per service: `src/ingest/google_auth.py` (read-only Calendar) and `src/frontend/main.py` (read-only Calendar and Gmail, basic profile, and two optional write scopes: `gmail.compose` for Gmail drafts, agreed 2026-12-02, and `calendar.events.owned` for meetings the user approves, agreed 2026-12-02; `OPTIONAL_SCOPES`). `gmail.compose` is the narrowest scope that can create drafts; Google shows it as "Manage drafts and send emails" because it would also allow sending. **Fixture never sends:** only `gmail_writer.py` writes to Gmail, it never calls a send method, and `test_gmail_writer.py` fails if any web app file does or if `SCOPES` changes. The consent screen must list `gmail.compose` and `calendar.events.owned` (Google Auth Platform → Data Access); users re-sign in and tick them. `calendar.events.owned` ("See, create, change, and delete events on Google calendars you own") is the narrowest scope that can add an event to the user's primary calendar (`calendar.app.created` only covers calendars the app creates); only `calendar_writer.py` uses it, to create events, and `test_gmail_writer.py` fails if `SCOPES` changes. Ask before adding any other write permission. Draft reply uses only the read-only ones (free/busy, event titles and the calendar's time zone come from `calendar.readonly`, the sender search from `gmail.readonly`); the drafter and the tracker have no Google user permissions and use application-default credentials for Vertex AI only. The classifier uses no Google user permissions: it gets email text from the web app and calls Vertex AI with gcloud application-default credentials (`aiplatform.googleapis.com` is enabled; Docker mounts `~/.config/gcloud` read-only). `rag` and `api` use the same credentials for Vertex AI embeddings (`EMBEDDING_MODEL`, default `gemini-embedding-001`; `EMBEDDING_LOCATION`, default `us-central1`; on this project `gemini-embedding-2` only works in `global` and ignores task types). Indexing and search send email text to Vertex AI in our own GCP project; never log it.
- Files in `secrets/` (never commit them; get them from a teammate privately):
  - `credentials.json`: "Fixture Desktop" OAuth client, used by `src/ingest`
  - `web_credentials.json`: "Fixture Web" OAuth client, used by `src/frontend` (redirect URI `http://localhost:8501/auth/callback`)
  - `token.json`: your personal login for `src/ingest`, created on first run
- The web app saves each user's Google login, encrypted, in `data/fixture.db` (keyed by email), so logins survive server restarts. The browser cookie holds only the signed-in email. Expired access tokens are refreshed and saved; revoked or expired logins are deleted and the user signs in again. Logging out deletes the stored login.
- The web app needs two values in `.env` at the repo root (each person generates their own; `.env.example` shows how):
  - `SESSION_SECRET`: signs the browser cookie. Changing it signs everyone out.
  - `TOKEN_ENCRYPTION_KEY`: encrypts stored logins. Changing it makes old records unreadable, so everyone signs in again.

## Commands

Whole stack (from the repo root):

```sh
cp .env.example .env
docker compose up --build
```

Single service (from its folder, e.g. `src/api`):

```sh
uv run main.py
uv add <package>   # adds a dependency and updates uv.lock
```

Calendar check (from `src/ingest`; opens a browser to sign in the first time):

```sh
uv run python list_events.py
```

Web app (from `src/frontend`; needs `SESSION_SECRET` and `TOKEN_ENCRYPTION_KEY` in `.env`; then open http://localhost:8501). The background auto-drafter starts with it (`AUTO_DRAFT=off` in `.env` turns it off; `AUTO_DRAFT_INTERVAL_SECONDS`, default 180); the settings page and drafting need the drafter running:

```sh
uv run uvicorn main:app --port 8501 --reload
```

rag (from `src/rag`; needs `gcloud auth application-default login` once and ChromaDB on localhost:8001, e.g. `docker compose up -d chromadb`):

```sh
uv run main.py                                  # index data/processed (or samples/) with Vertex AI
uv run python check_retrieval.py                # score the dev queries (add --split all --record "name" to log a row)
```

API (from `src/api`; same credentials; then open http://localhost:8000/health):

```sh
uv run uvicorn main:app --port 8000 --reload
```

Classifier (from `src/classifier`; needs `gcloud auth application-default login` once; then open http://localhost:8002/health). Run the web app as above and it finds the classifier at `CLASSIFIER_URL` (default `http://localhost:8002`):

```sh
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8002 --reload
```

Drafter (from `src/drafter`; same credentials; then open http://localhost:8003/health). The web app finds it at `DRAFTER_URL` (default `http://localhost:8003`); it calls the classifier at `CLASSIFIER_URL` (default `http://localhost:8002`) when the web app has no cached label:

```sh
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8003 --reload
uv run python run_scenarios.py   # 16 fake scenarios against the real Gemini; rewrites docs/evidence/ms3/draft_scenarios.md
```

Tracker (from `src/tracker`; same credentials; then open http://localhost:8004/health). The web app finds it at `TRACKER_URL` (default `http://localhost:8004`):

```sh
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8004 --reload
uv run python run_scenarios.py   # 22 fake scenarios against the real Gemini; rewrites docs/evidence/tracker_scenarios.md
```

Chat (from `src/chat`; same credentials; then open http://localhost:8005/health). Demo mode searches through the api at `API_URL` (default `http://localhost:8000`); the web app finds the chat at `CHAT_URL` (default `http://localhost:8005`):

```sh
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8005 --reload
uv run python run_scenarios.py   # fictional scenarios against the real Gemini; rewrites docs/evidence/chat_scenarios.md
```

Deploy the classifier to Cloud Run (commit first; it builds from the last commit with Cloud Build, no local Docker needed):

```sh
src/classifier/deploy.sh
```

Deploy everything to GKE (MS5; project owners only; this creates and changes Google Cloud resources, so
run it by hand, never from an agent session; full order in `docs/deployment.md`):

```sh
deploy/setup_cluster.sh                # once: cluster, registry, static IP, Workload Identity, Secrets
dvc pull && deploy/deploy.sh --index   # build, push, apply, wait; --index also builds the demo index
deploy/smoke_test.sh https://<host>    # check the public app (saves docs/evidence/ms5/smoke_test.log)
deploy/teardown.sh --yes               # delete the cluster and IP when done
```

Retrain, validate and redeploy the classifier (from the repo root; `docs/ml_workflow.md`):

```sh
src/pipeline/run_pipeline.sh --direct              # runs the pipeline; deploys only if the gate passes
src/pipeline/run_pipeline.sh --direct --no-deploy  # score and validate only
```

Data (from the repo root; needs `uv tool install "dvc[gs]==3.67.1"` and gcloud application-default credentials; rules in `docs/data/versions.md`):

```sh
dvc pull     # fetch the data for this commit
dvc repro    # rerun ingest -> preprocess if inputs or code changed; commit dvc.lock with the code
dvc push     # upload new data before pushing the commit
```

Tests (from any service folder: `src/ingest`, `src/preprocess`, `src/rag`, `src/api`, `src/classifier`, `src/drafter`, `src/tracker`, `src/chat`, `src/pipeline`, or `src/frontend`):

```sh
uv run pytest
```

Lint (from the repo root) and system tests (start the stack first; see `docs/testing.md`):

```sh
uvx ruff@0.17.6 check .
docker compose up --build --detach --wait --no-deps chromadb api classifier drafter tracker chat frontend
cd tests/system && uv run pytest
```

## Working rules

- **Never commit secrets:** that includes `.env`, credentials, API keys, tokens, and personal email or calendar data. Use fake data in `samples/`.
- **Real email stays private:** live classification and Draft reply send the signed-in user's email text (and, for drafts, free/busy times) to Gemini in our own GCP project. The services never log or save real email bodies, subjects, senders or drafts (logs may hold message ids, labels, statuses, counts and timing), and real email never goes in git, tests, samples or commits.
- **The one place real email may be stored:** Will's and Dylan's own inbox emails (agreed 2026-11-09, e.g. for a real eval set) may be saved only under `data/real/`, tracked by DVC in the private bucket `gs://fixture-ac215-96dhbm-dvc`, which only project owners and editors can read (no project viewers). Anonymize it with preprocess before upload where possible, keep it separate from generated data (`real-vN` versions), and never log it. Details: rule 6 in `docs/data/versions.md`.
- **Drafts are checked in code:** the drafter returns a draft only when every check in `src/drafter/checker.py` passes. Don't add a path that returns or shows an unchecked draft, or puts one in Gmail, and keep "busy events are never offered" in code, not in the editable rules (no tier can make a busy event bookable).
- **Fixture never sends email:** drafts only. Never call `drafts().send` or `messages().send`, never overwrite or delete a draft the user edited (only Fixture's own untouched drafts, via `gmail_writer.delete_untouched_draft`), and never draft the same email twice (claim it in `activity_store` first).
- **Calendar events only after the user approves them:** the background check never writes to Google. Only `calendar_writer.create_event`, called only from `thread_tracking.approve` (the dashboard's "Add to my calendar"), writes to Calendar, and only after a last `/track` with fresh data returns the event the user reviewed. Create events with no guests and `sendUpdates="none"` (never invite or notify anyone), one event per thread (claim it in `tracking_store` first; the `fixtureThreadId` marker is the last guard), and never update, move or delete events. A clash with a busy time or a Fixed event always blocks.
- **The rules format belongs to the drafter:** defaults in `src/drafter/rules/default_rules.json`, validation in `src/drafter/rules.py`, documented in the README's Data contract ("Rules (format version 2)"). The drafter stays stateless; the web app stores each user's rules and sends them in every request. The tracker receives the same JSON from the web app and checks it with identical copies of the drafter's rules code (a test fails if they drift). A format change bumps the major version and updates the Data contract.
- **Keep code simple, readable, and commented:** both team members must be able to explain any part of it.
- **Add tests for new features.**
- **Work on a feature branch in its own git worktree:** Will and Dylan each work in a separate worktree so parallel sessions don't collide. Merge into `main` only through a pull request.
- **Don't change the Data contract without telling the other person** (see "Milestone 2" above).
- **`docs/data/labeling_rules.md` is the source of truth for labels and `needs_response`:** any rule change must update that file, bump its version, add a change log entry, and re-check the affected messages.
- **The deployed classifier changes only through the gate:** don't `kubectl set image` the classifier or deploy one by hand; a classifier, rules or data change goes through the pipeline (`validate` must pass). Changing a threshold in `src/pipeline/gate.py` is a reviewed code change that also updates `docs/ml_workflow.md` and `test_gate.py`.
- **Ask before making major design decisions:** see "Project status and flexibility" above.
