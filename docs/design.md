# Application design

How Fixture is put together: what each piece does, how data moves through it, and where to find
the details. This page is the overview. The exact file paths, schemas and API shapes live in the
README's [Data contract](../README.md#data-contract), and each service's own README.

**Fixture's one rule:** it must never break a rule the user set. So the model (Gemini) only writes
text. Plain Python code computes every time Fixture offers and checks every draft and every
meeting against the user's calendar and rules before anyone sees it. Fixture never sends email:
replies go to the user's own Gmail drafts. It writes to a calendar only to add a meeting the user
approved on the dashboard (no guests, no notifications).

## User interface

| Screen | What it's for | Picture |
|---|---|---|
| Sign in | Google sign-in (read Calendar and Gmail; optionally create Gmail drafts and add approved events) | |
| Setup (`/setup`) | Shown once, at the first sign-in, before anything else: hours per weekday (defaults 9-6, Monday to Friday, in the calendar's time zone), Fixed keywords with suggestions from recurring event titles, and the auto-draft switch | |
| Dashboard | **Needs you** (emails still waiting on your reply, already-answered ones removed, each with Draft reply / Open / Dismiss) and **Scheduling threads** (each thread's stage, with Review and "Add to my calendar" for an agreed meeting); recent emails with live labels, upcoming events and Fixture activity folded below; a loading bar and button spinners on every page | [MS1 wireframe](mockup/ms1_wireframe.png) |
| Settings (`/settings`) | The user's rules: hours for each weekday, buffer, notice, horizon, meeting length, and Fixed / Protected / Flexible event tiers; **Delete my data** (deletes everything Fixture stored and revokes its Google access) | |
| Chat (`/chat`) | Ask about your own schedule and emails (sign-in required); answers cite their sources. It replaced the MS2 search page (`/search` redirects here); the no-sign-in demo mailboxes were removed for the product | [MS2 search page](mockup/search_page.png) |
| Draft tab (`/draft/<thread>/<email>`) | Opened in a new tab by "Draft reply in Gmail": drafts a checked reply, puts it in Gmail drafts and opens the thread in Gmail (without the drafts permission: the text with Copy and Open in Gmail), or says why it couldn't | |
| About (`/about`), Privacy (`/privacy`) | No sign-in: what Fixture does step by step, what it never does, and what it stores | [how it works (MS2)](mockup/how_it_works.png) |

**Main user flow:** sign in → set your hours, Fixed events and Gmail drafts on the one-time setup page → new scheduling
emails get a checked reply waiting in Gmail drafts (or show up under "Needs you" with
the reason) → you review and send it yourself from Gmail → when both sides agree on a time, the
thread shows "time agreed" → you review the event and click "Add to my calendar".

What changed since the Milestone 1 wireframe: [`mockup/README.md`](mockup/README.md).

## Solution architecture

```mermaid
flowchart LR
    user([Student in a browser])
    google[(Google: Gmail and Calendar)]
    gemini[(Vertex AI: Gemini and embeddings)]

    subgraph app [Fixture: Docker Compose on a laptop, GKE in the cloud]
        frontend[frontend<br/>web app :8501]
        classifier[classifier<br/>:8002]
        drafter[drafter<br/>:8003]
        api[api<br/>:8000]
        chroma[(chromadb<br/>:8001)]
        tracker[tracker<br/>:8004]
        chat[chat<br/>:8005]
        db[(fixture.db<br/>logins, rules, activity)]
    end

    user --> frontend
    frontend <-->|read mail and calendar,<br/>create drafts, add approved events| google
    frontend --> classifier
    frontend --> drafter
    frontend --> tracker
    frontend --> chat
    chat -->|demo search, not used by the web app| api
    frontend --- db
    drafter --> classifier
    api --> chroma
    classifier --> gemini
    drafter --> gemini
    api --> gemini
    tracker --> gemini
    chat --> gemini
```

| Component | Job | Owner |
|---|---|---|
| `frontend` | The only part that holds Google credentials. Signs users in, reads their mail and calendar, stores rules and logins (encrypted), runs the background check (auto-drafts and thread tracking; only for accounts that finished setup), writes Gmail drafts, and adds meetings the user approved. Limits each account's Gemini-backed clicks (chat, Draft reply, review) per minute and per day, and deletes everything it stored on "Delete my data". | Dylan |
| `classifier` | Labels one email in its thread: label, `needs_response`, one-line reason. Runs in GKE with the rest (MS5); its image changes only through the ML gate. The MS3 Cloud Run service still exists. | Dylan |
| `drafter` | Drafts a reply to one email. Code computes the free times from the calendar and rules; Gemini writes the text; code checks it. It owns the rules format and stores nothing. | Dylan |
| `tracker` | Says where each scheduling thread stands (waiting on you, waiting on them, time agreed, ...) and, when both sides agreed, returns an event checked against the user's full rules. Holds no Google credentials. | Dylan |
| `chat` | Answers questions about the user's emails and schedule. Gemini picks tools; the tools (code) look things up and compute free times with the drafter's rules code; a grounding check rejects any date or time no tool result named. Holds no Google credentials, stores nothing. | Will |
| `api` + `chromadb` | Search over each user's past messages (one ChromaDB collection per user, never mixed). | Dylan |
| `generate` → `ingest` → `preprocess` → `rag` | The data pipeline: generate fictional threads with known answers, validate, clean and anonymize, then embed into ChromaDB. Versioned with DVC. | Will (`rag`: Dylan) |
| `experiments/classifier_tuning` | Scores classifier prompt and rule changes on the generated data, tracked in W&B; runs on Vertex AI. | Will |
| `src/pipeline` | The Vertex AI pipeline: rebuilds the data, scores the classifier on held-out users, and deploys it only if it passes the gate (`gate.py`). | Will (gate and deploy step: Dylan) |
| `deploy/` | Kubernetes manifests and the scripts that create the cluster, deploy, scale and smoke-test it. | Dylan |

## Technical architecture

- **Language and services:** Python 3.12. Each service is a FastAPI app (or a one-shot job) with
  its own `pyproject.toml`, `uv.lock` and `Dockerfile`. Services talk over HTTP and JSON only and
  never import each other's code, so each can be deployed or replaced on its own.
- **Web app:** server-rendered Jinja templates and plain CSS, no JavaScript framework. A little
  plain JavaScript (`static/draft.js` for the draft tab, `static/chat.js`, `static/tracking.js`)
  handles drafting, the chat and loading states.
- **Models:** Gemini on Vertex AI (classifier, drafter, tracker, chat) and `gemini-embedding-001`
  (search). Calls use Google application-default credentials: no API keys in the repo.
- **Storage:** SQLite (`data/fixture.db`) for logins (encrypted with Fernet), rules, label cache and
  auto-draft activity. ChromaDB for vectors. DVC with a GCS bucket for datasets.
- **Cloud:** GKE Autopilot runs the whole app (MS5): images in Artifact Registry, an HTTPS load
  balancer with a Google-managed certificate in front of the web app, Workload Identity for Vertex AI
  (no key files), and GitHub Actions deploying through Workload Identity Federation. Also Cloud Run
  (the MS3 classifier), Cloud Logging and Monitoring, Vertex AI custom jobs and pipelines, a Cloud
  Function that starts the pipeline on new data, and Secret Manager (W&B key).
- **Patterns:**
  - **Model proposes, code decides.** The model never chooses a time; code computes free slots,
    and a checker rejects any draft that offers a time outside them. A failed draft is retried
    once, then turned into "needs your attention", never shown unchecked.
  - **Read-only by default.** The only Google writes are Fixture's own Gmail drafts (from the
    background check or "Draft reply in Gmail"; deleted only if untouched) and one calendar event per thread after the user approves it. Each
    has exactly one writer module (`gmail_writer.py`, `calendar_writer.py`), and tests fail if any
    other file sends email or changes events.
  - **Privacy in logs.** Services log counts, ids, statuses and timing, never email text.
  - **Graceful fallback.** If the classifier is down the dashboard uses keyword tags; if the
    drafter is down the page says so and the background check retries.

### The chat: tools and the grounding check

The chat service (`src/chat`) applies the same rule to questions. Gemini may call tools, but only
the ones the mode allows. The web app uses account mode only: `search_emails` over the signed-in
user's recent emails, `list_events`, `find_free_times` and `scheduling_threads`, all over data the
web app sends with the request (the service's demo mode, `search_emails` over one fake mailbox
through the api's `POST /search`, is no longer offered in the web app). The tools are plain code:
free times come from identical copies of the drafter's rules code, so the chat never calls a time
free that the drafter wouldn't offer, and every date and time in a tool result is written by code.
At most 2 tool rounds per question (the model is told to call the tools it needs together). Before a reply goes back, a **grounding check** in code finds
every date, clock time and weekday it names and requires each one to appear in a tool result, the
user's own messages or the current time, and a weekday written next to a date to match it. A
failing reply gets one retry with the problems listed; if it still fails, code writes a plain reply
from the tool results and marks it `grounded: false`. The `sources` under a reply come only from
tool results. Details: [`src/chat/README.md`](../src/chat/README.md).

## Deployment on Kubernetes (MS5)

The same images as Docker Compose, on a GKE Autopilot cluster (project `fixture-ac215-96dhbm`,
`us-east1`). Only the web app is public; every other service has a cluster-internal address. How to
create, deploy, scale and tear it down: [`deployment.md`](deployment.md).

```mermaid
flowchart LR
    visitor([Browser or phone])
    google[(Gmail and Calendar)]
    vertex[(Vertex AI:<br/>Gemini, embeddings)]
    registry[(Artifact Registry<br/>images tagged by commit)]

    subgraph gke [GKE Autopilot cluster, namespace fixture]
        lb[Ingress: HTTPS load balancer<br/>managed certificate, static IP]
        fe[frontend :8501<br/>1 replica, disk for fixture.db]
        api[api :8000<br/>autoscaled 1-3]
        chat[chat :8005<br/>autoscaled 1-3]
        cls[classifier :8002]
        dr[drafter :8003]
        tr[tracker :8004]
        chroma[(chromadb :8001<br/>persistent disk)]
        job[[rag-index Job<br/>builds the demo index]]
    end

    visitor -->|https| lb --> fe
    fe --> chat
    fe --> cls
    fe --> dr
    fe --> tr
    chat -->|demo search, not used by the web app| api
    dr --> cls
    api --> chroma
    job --> chroma
    fe <-->|each user's own OAuth login| google
    wi[Workload Identity<br/>fixture-vertex = fixture-gke@<br/>no key files]
    api & chat & cls & dr & tr & job --> wi
    wi --> vertex
    registry -.->|images| gke
```

| Kubernetes object | What it does |
|---|---|
| Deployment + Service per service | Readiness and liveness probes on `/health` (ChromaDB: its heartbeat), CPU and memory requests and limits |
| HorizontalPodAutoscaler (api, chat) | 1 to 3 replicas at 70% CPU (set up for the MS5 showcase's public demo chat, which the web app no longer offers) |
| PersistentVolumeClaim (chromadb, frontend) | ChromaDB's index and the web app's SQLite database survive restarts. One replica each (a disk attaches to one node) |
| ConfigMap `fixture-config` | Every non-secret setting (model names, service URLs, redirect URI) |
| Secrets `fixture-web-secrets`, `fixture-oauth-client` | Created from local files by `deploy/setup_cluster.sh`; only their names are in git |
| Job `rag-index` | Embeds the fictional demo corpus into ChromaDB (from the ConfigMap `rag-corpus`) |
| Ingress + ManagedCertificate + FrontendConfig + BackendConfig | Public HTTPS (Google sign-in requires it), http to https redirect, a 180 s timeout for slow model calls |
| ServiceAccount `fixture-vertex` | Workload Identity to `fixture-gke@` (Vertex AI user, log writer). The web app and ChromaDB run as `fixture-basic`, with no Google identity |

## CI/CD and the ML gate (MS5)

Every pull request is linted and tested; a merge to main deploys. The classifier is the one service
whose behavior depends on a model and rules, so its image only changes after the Vertex AI pipeline
has scored it on the held-out users and every threshold passed. Details:
[`ml_workflow.md`](ml_workflow.md) and [`testing.md`](testing.md).

```mermaid
flowchart LR
    pr([Pull request]) --> ci[CI: lint, unit tests,<br/>coverage of at least 70%,<br/>API integration tests,<br/>manifest check]
    ci -->|merge to main| deployjob[deploy job:<br/>build and push images,<br/>kubectl apply, rollout]
    deployjob --> cluster[(GKE: every service<br/>but the classifier)]
    deployjob -->|classifier, rules or<br/>data code changed| a
    data([New data version<br/>uploaded]) --> trigger[Cloud Function<br/>trigger] --> a

    subgraph pipeline [Vertex AI pipeline]
        direction LR
        a[assemble] --> i[ingest] --> p[preprocess] --> e[evaluate<br/>held-out users<br/>11 and 12] --> v{validate:<br/>4 thresholds}
    end

    v -->|all pass| d[deploy step:<br/>set the classifier's<br/>image, rollout] --> classifier[(GKE classifier)]
    v -->|any fails| stop[run fails,<br/>classifier unchanged]
```

## Data flow

Two flows: the search pipeline over fake data, and live email for a signed-in user.

**Search pipeline** (one-shot jobs over the fictional corpus, versioned with DVC):

```mermaid
flowchart TB
    gen[generate<br/>fictional threads with true labels] --> src[(data/source)]
    src --> ingest[ingest<br/>validate and dedup] --> raw[(data/raw/threads.jsonl)]
    raw --> pre[preprocess<br/>clean, anonymize, one row per message] --> proc[(data/processed/messages.jsonl)]
    proc --> rag[rag<br/>chunk and embed with Vertex AI] --> chroma[(ChromaDB<br/>one collection per user)]
    chroma --> api[api<br/>POST /search, one user only] --> chatpage[chat service, demo mode<br/>search_emails tool; not used by the web app]
```

**Live email** (a signed-in user's real Gmail and Calendar; nothing here is stored except labels,
rules and outcomes in `fixture.db`):

```mermaid
flowchart LR
    gmail[(Gmail inbox)] --> fe[frontend]
    cal[(Calendar free/busy)] --> fe
    rules[(rules in fixture.db)] --> fe
    fe -->|email + thread| cls[classifier]
    cls -->|label, needs_response| fe
    fe -->|thread, busy times, rules| dr[drafter]
    dr -->|checked draft or reason| fe
    fe -->|create draft| drafts[(Gmail drafts)]
    fe -->|thread, busy times, rules| tr[tracker]
    tr -->|stage, checked event| fe
    fe -->|after the user approves| calw[(Calendar event)]
```

## Sequence: a new email gets a checked reply in Gmail drafts

The main flow. It runs in the web app's background check every 3 minutes for each signed-in user
with Gmail drafts turned on.

```mermaid
sequenceDiagram
    participant W as frontend (background check)
    participant G as Gmail / Calendar
    participant C as classifier
    participant D as drafter
    participant M as Gemini

    W->>G: list inbox emails since auto-drafting was turned on
    W->>W: claim the email in fixture.db (handled once, ever)
    W->>C: POST /classify (email + thread)
    C->>M: label this email
    C-->>W: label, needs_response, reason
    alt no reply needed, or the thread already has a draft
        W->>W: record "skipped" or "needs your attention"
    else needs a reply
        W->>G: free/busy for the user's horizon, event titles
        W->>D: POST /draft (thread, busy times, rules)
        D->>D: compute free slots from rules and calendar
        alt no free time
            D-->>W: no_free_time + events the user could move
        else
            D->>M: write a reply offering these slots
            D->>D: check every time in the draft against the slots
            D-->>W: checked draft (or the failed checks)
        end
        W->>G: create a Gmail draft (only if every check passed)
        W->>W: record the outcome and the rules version
    end
```

## API contract summary

Every service also serves interactive OpenAPI docs at `/docs` (for example
http://localhost:8003/docs). Full request and response shapes: the README's
[Data contract](../README.md#data-contract) and each service's README.

| Service | Method and path | Request | Response |
|---|---|---|---|
| api | `GET /health` | | `{"status": "ok"}` |
| api | `GET /users` | | indexed demo users with message counts |
| api | `POST /search` | `user_id`, `query`, `k`, optional `label` | ranked messages from that user only |
| classifier | `GET /health` | | status, model, rules version |
| classifier | `POST /classify` | one email and its thread | `label`, `needs_response`, `reason` |
| drafter | `GET /health` | | status, models, default rules version |
| drafter | `POST /draft` | thread, user, busy times, events, past emails, rules | `status` (`drafted`, `no_free_time`, `no_reply_needed`, `error`), draft text, offered times, checks |
| drafter | `GET /rules/defaults` | | default rules, limits and tiers for the settings page |
| drafter | `POST /rules/validate` | a user's rules | `valid`, field errors, canonical rules |
| tracker | `GET /health` | | status, model |
| tracker | `POST /track` | thread, busy times (with titles), user, rules | stage, next step, checked event when a time was agreed |
| chat | `GET /health` | | status, model |
| chat | `POST /chat` | mode, conversation, now, user; demo: a mailbox; account: events, rules, threads, recent emails | `reply`, `sources` (from tool results only), `tools_used`, `grounded` |
| frontend | `GET /`, `/setup`, `/settings`, `/chat`, `/about`, `/privacy`, `/draft/<thread>/<email>` | | HTML pages (`/search` redirects to `/chat`; until setup is done, `/` and `/settings` redirect to `/setup`) |
| frontend | `POST /setup` | hours, Fixed keywords, auto-draft switch | saves the rules (checked by the drafter) and marks setup done |
| frontend | `POST /settings/delete-account` | `confirm=delete` | deletes everything stored for the account, revokes Google access, signs out |
| frontend | `POST /api/draft-reply` | `message_id`, `thread_id` | the drafter's answer as JSON (sign-in required; per-account limits, `429` over them) |
| frontend | `POST /api/draft-reply/save` | `message_id`, `thread_id`, `text` | puts the panel's reply into Gmail drafts in the thread; never a second draft (sign-in and the drafts permission required) |
| frontend | review and approve routes for tracked threads | thread id | the event to review; approving adds it to the calendar (sign-in required) |

## Code organization

```
src/                 one folder per service; each is a uv project with its own Dockerfile and tests
  frontend/          the web app (UI, Google access, storage, background check)
  api/ classifier/ drafter/ tracker/ chat/    backend services (HTTP + JSON)
  generate/ ingest/ preprocess/ rag/ pipeline/    data science: data generation and the data pipeline
experiments/         one-off experiments and tuning runs, each its own uv project
tests/system/        system tests and API integration tests against the running Docker Compose stack
deploy/              Kubernetes manifests (deploy/k8s) and the setup, deploy, scaling and smoke-test scripts
docs/                design (this page), deployment, ML workflow, testing, data notes, mockups, evidence
data/ samples/       DVC-tracked datasets; small fake samples safe to commit
.github/workflows/   CI and the deploy on merge to main (see testing.md and deployment.md)
```

Frontend, backend and data science code are separate folders and separate containers. Shared logic
is copied, not imported (for example `embeddings.py` in `rag` and `api`), and a test in each copy
fails if the copies drift apart.
