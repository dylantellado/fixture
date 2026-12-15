# Testing

What we test, how, and how to run it yourself. Everything here also runs in CI
([`.github/workflows/ci.yml`](../.github/workflows/ci.yml)) on every pull request and every push to
`main` or a milestone branch; a push to `main` then deploys to GKE ([`deployment.md`](deployment.md)).

## Strategy

Fixture's promise is that it never breaks a user's rule, and that a model mistake can't reach the
user's inbox unchecked. So most tests target the code that decides: free-slot computation, the
draft checker, rules validation, the auto-draft state machine, per-user search isolation, the
chat's grounding check (pass, retry, fallback) and tool loop limit, and the web app's account
boundaries (the one-time setup gate, per-account usage limits, and Delete my data removing every
stored row and revoking Google access).
Model calls are faked in automated tests (fast, free, repeatable). The real models are tested
separately, by hand, with scenario suites whose correct answers are known.

| Level | What it covers | Where | Runs in CI |
|---|---|---|---|
| **Unit** | One function or module: slot math, rules validation, checker, parsing, cleaning, chunking, label caching, log fields | `test_*.py` next to the code in each `src/` and `experiments/` folder | yes |
| **Integration** | Several parts of one service together through its real HTTP interface (FastAPI `TestClient`), with Google, Gemini and other services faked. For example: the web app's Draft reply route with fake Gmail and Calendar, the api with a real in-memory ChromaDB, the auto-draft check end to end with a fake Gmail | the same `test_*.py` files (`test_main.py`, `test_auto_drafts.py`, `test_draft_reply.py`, `test_setup.py`, `test_chat.py`, ...) | yes |
| **System** | The real Docker images running together: every service healthy (the web app's `/health` too), containers reach each other (api → ChromaDB), the About and Privacy pages load without sign-in, signed-out users can't reach anyone's data or the chat, the drafter's rules checks over HTTP, and the chat refusing an invalid request (no model call) | [`tests/system/test_stack.py`](../tests/system/test_stack.py) | yes, every pull request |
| **API integration** | The api's HTTP contract against its running container and a real ChromaDB: exactly the three endpoints, `/users` listing a collection created the way rag names them (and ignoring others), sorted ids, `/search` refusing unknown and malformed user ids with the same 400, and invalid bodies with 422, all before any model call | [`tests/system/test_api.py`](../tests/system/test_api.py) | yes, every pull request |
| **ML gate** | The deploy gate's metrics, every threshold's boundary, incomplete runs, and the exact command the pipeline runs; the compiled pipeline's step order and its deploy condition | `src/pipeline/test_gate.py`, `src/pipeline/test_pipeline.py` | yes |
| **Deployment** | The Kubernetes manifests rendered and validated (strict) against the Kubernetes and GKE schemas; every deploy script parses. After a real deploy, `deploy/smoke_test.sh` checks the public URL (health, the sign-in, About and Privacy pages, the chat needing sign-in, http → https; no model call) | the `manifests` CI job; [`deploy/smoke_test.sh`](../deploy/smoke_test.sh) | manifests yes; the smoke test by hand after a deploy |
| **Model scenarios** | The real Gemini on fictional scenarios with known right answers: 16 drafter, 22 tracker and 9 chat scenarios (the chat service's, in demo and account mode, re-checking every grounded reply's dates and times and every source against the recorded tool results), plus classifier tuning runs on generated data | `src/drafter/run_scenarios.py`, `src/tracker/run_scenarios.py`, `src/chat/run_scenarios.py`, `experiments/classifier_tuning` | no: run by hand (they need Google Cloud access and cost a few cents). Results in `docs/evidence/` |

**Not tested automatically:** Google sign-in itself (it needs a real Google account), the
model's writing quality (covered by the scenario suites, not by CI), and anything that needs the
real cluster (see [Untested](#untested)).

## Tools

- **pytest** for every test, with FastAPI's `TestClient` (httpx) for HTTP tests.
- **pytest-cov** for coverage. Settings in [`.coveragerc`](../.coveragerc): test files and
  hand-run scenario scripts are excluded, and a project under **70%** fails CI.
- **ruff** for linting (settings in [`ruff.toml`](../ruff.toml): real errors such as unused
  imports and undefined names).
- **Docker Compose** and **httpx** for the system and API integration tests.
- **kubeconform** for the Kubernetes manifests, **actionlint** and **shellcheck** by hand for the
  workflow and scripts.
- **GitHub Actions** runs all of it, and deploys.

## CI

Five jobs. The first four run on every pull request and every push to `main` or a `milestone*`
branch (or by hand from the Actions tab):

1. **lint:** `ruff check .` over the whole repo.
2. **unit-tests:** for each of the 14 Python projects (every container, the two experiments and the Pulumi program),
   in parallel: `uv sync --locked` (fails if `uv.lock` is out of date), then pytest with coverage;
   a project under 70% fails. Each project's coverage table is on the run's summary page.
3. **system-test (integration tests against the running stack):** builds every Docker image (all
   Compose services), starts `chromadb`, `api`, `classifier`, `drafter`, `tracker`, `chat` and
   `frontend` with `docker compose up --wait`, runs `tests/system` (the system tests and the api's
   integration tests over its exposed port), then prints the container logs if anything failed.
4. **manifests:** renders `deploy/k8s/` with placeholder values and validates every object with
   kubeconform (strict, including GKE's ManagedCertificate, BackendConfig and FrontendConfig);
   checks that every deploy script parses.
5. **deploy:** only on a push to `main` (a merged pull request) after the four jobs pass, and only
   when the repository variable `DEPLOY_TO_GKE` is `true`. Builds and pushes the images, applies the
   manifests to GKE and waits for the rollout; starts the ML pipeline when classifier-related files
   changed ([`deployment.md`](deployment.md#cicd), [`ml_workflow.md`](ml_workflow.md)).

The first four jobs have no Google Cloud credentials, so none calls Gemini or Vertex AI, and the
one-shot data jobs (`ingest`, `preprocess`, `rag`) aren't started there (they need the DVC data and
embeddings). Their code is covered by their unit tests. Only the deploy job gets credentials,
through Workload Identity Federation (no key file), and only on `main`.

## Coverage

Dec 11, 2026, code only (tests, `conftest.py` and hand-run scenario scripts excluded), measured the
way CI does. MS5 requires 70% of lines for API and backend code; CI fails any project under 70%.

| Project | Coverage | | Project | Coverage |
|---|---|---|---|---|
| api | 76% | | rag | 86% |
| classifier | 97% | | ingest | 99% (68% before MS5) |
| drafter | 91% | | preprocess | 92% |
| tracker | 85% | | generate | 90% |
| chat | 91% | | pipeline | 97% |
| frontend (not required) | 94% | | experiments: classifier_tuning, gemini_baseline | 80%, 75% |
| | | | deploy/pulumi (with Pulumi's mocks) | 90% |

New in MS5: real tests for `ingest` (the thread-file checker's command line, every contract rule,
the Google sign-in for the Calendar check with fakes, the run's exit codes), the ML gate, the
pipeline's deploy condition and trigger, the web app's `/health` and its drafter and tracker HTTP
clients, and the api's integration tests.

## Untested

What still has no test, and why. Most of it is code that calls a paid model or a real Google
service, which CI can't (no credentials) and shouldn't (cost, flakiness); those paths are faked in
the tests around them and exercised for real by the scenario suites and the deployed app.

| Module or function | Coverage | Why it has no test of its own |
|---|---|---|
| `drafter/gemini.py`, `tracker/gemini.py`: `GeminiClient.client`, `generate_json`; `classifier/gemini.py` (mostly tested) | 42% | The real Vertex AI call. Every caller is tested with a fake client; the real one is exercised by `run_scenarios.py` (16 drafter, 22 tracker scenarios) by hand. |
| `api/embeddings.py`: `VertexEmbeddingFunction` (real embedding calls), `with_retries`, `describe` | 52% | An identical copy of `rag/embeddings.py` (a test fails if they drift), whose tests cover it (97%). The api's own tests use a fake embedding function. |
| `drafter/embeddings.py`: `VertexEmbedder.client`, `_call`, `embed` | 39% | The real embedding call for "past emails" context; the drafter's tests fake it. |
| `drafter/classifier_client.py`: `health`, `_fetch_id_token` | 69% | An identical copy of the web app's `classifier_client.py`, tested there (`test_classifier_client.py`); fetching a real ID token needs gcloud credentials. |
| `tracker/slots.py`, `tiers.py`, `rules.py`; `chat/rules.py`, `tiers.py`, `slots.py` | 52–85% | Identical copies of the drafter's rules code (`test_rules_check.py` and `test_rules_copies.py` fail if they drift); the drafter's tests (91%) cover them. Each copy's own tests cover what that service uses. |
| `rag/query.py`, `rag/check_retrieval.py`, `rag/index.py: connect` | 62–79% | Command-line tools and the connection retry loop: they need Vertex AI and a running ChromaDB. Run by hand (retrieval scores in `docs/evidence/rag_experiments.md`), and `connect` runs in every rag job (Compose, the GKE `rag-index` Job). |
| `generate/writer.py: write_thread` | 67% | Calls Claude to write a thread; its prompt and the checks on what comes back are tested. |
| `experiments/classifier_tuning/main.py`: `classify`, `run_predictions`, the W&B logging | 65% | Real Gemini calls and W&B. The scoring and the harness are tested; the pipeline's evaluate step runs it for real. |
| `experiments/gemini_baseline` | 75% | A one-off experiment calling Gemini. |
| `ingest`: `LLMCollector.users()`; the `if __name__ == "__main__"` lines (here and in most services) | — | A placeholder that only raises "not implemented"; the `__main__` lines only call the tested `main()`. |
| `pipeline.py`: `job.wait()` in `submit --wait` | — | Waits on a real Vertex AI run. |
| `deploy/pulumi/__main__.py` | 0% | Only wires the tested modules together and reads the stack's config; Pulumi runs it with `pulumi preview`/`up`, which need the state bucket and Google Cloud (a project owner, by hand). |
| `frontend/main.py`: the Google sign-in callback with a real Google reply | 91% overall | Needs a real Google account and consent screen. |
| `deploy/*.sh`, `deploy/make_qr.py`, the pipeline's `deploy` step, Kubernetes probes and autoscaling | n/a | Need a real cluster and Google Cloud. CI validates the manifests and that the scripts parse; after a deploy, `deploy/smoke_test.sh` and `deploy/scaling_demo.sh` check the running app and save their output to `docs/evidence/ms5/`. |

## Run the tests yourself

Unit and integration tests, from any project folder (for example `src/drafter`):

```sh
uv run pytest
```

With coverage, the way CI does it:

```sh
uv run --with pytest-cov pytest --cov=. --cov-config=../../.coveragerc
```

Lint, from the repo root:

```sh
uvx ruff@0.17.6 check .
```

System and API integration tests: start the stack from the repo root (needs `.env`, see the README), then run the tests:

```sh
docker compose up --build --detach --wait --no-deps chromadb api classifier drafter tracker chat frontend
cd tests/system && uv run pytest
docker compose down
```

Point them at another host with `FRONTEND_URL`, `API_URL`, `CLASSIFIER_URL`, `DRAFTER_URL`, `TRACKER_URL`, `CHAT_URL` or `CHROMA_URL`.

The ML gate on a predictions file, and the Kubernetes manifests (from the repo root):

```sh
cd src/pipeline && uv run python gate.py --predictions <predictions.jsonl>
TAG=test HOST=0-0-0-0.sslip.io deploy/render_manifests.sh /tmp/k8s
docker run --rm -v /tmp/k8s:/m:ro ghcr.io/yannh/kubeconform:v0.7.0 -strict -summary -ignore-missing-schemas /m /m/jobs
```

After a deploy, check the public app (saves `docs/evidence/ms5/smoke_test.log`):

```sh
deploy/smoke_test.sh https://<host>
```
