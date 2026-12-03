# Testing

What we test, how, and how to run it yourself. Everything here also runs in CI
([`.github/workflows/ci.yml`](../.github/workflows/ci.yml)) on every pull request and every push to
`main` or a milestone branch.

## Strategy

Fixture's promise is that it never breaks a user's rule, and that a model mistake can't reach the
user's inbox unchecked. So most tests target the code that decides: free-slot computation, the
draft checker, rules validation, the auto-draft state machine, per-user search isolation, and the
chat's grounding check (pass, retry, fallback) and tool loop limit.
Model calls are faked in automated tests (fast, free, repeatable). The real models are tested
separately, by hand, with scenario suites whose correct answers are known.

| Level | What it covers | Where | Runs in CI |
|---|---|---|---|
| **Unit** | One function or module: slot math, rules validation, checker, parsing, cleaning, chunking, label caching, log fields | `test_*.py` next to the code in each `src/` and `experiments/` folder | yes |
| **Integration** | Several parts of one service together through its real HTTP interface (FastAPI `TestClient`), with Google, Gemini and other services faked. For example: the web app's Draft reply route with fake Gmail and Calendar, the api with a real in-memory ChromaDB, the auto-draft check end to end with a fake Gmail | the same `test_*.py` files (`test_main.py`, `test_auto_drafts.py`, `test_draft_reply.py`, `test_search_page.py`, ...) | yes |
| **System** | The real Docker images running together: every service healthy, containers reach each other (frontend → api → ChromaDB), signed-out users can't reach anyone's data, the drafter's rules checks over HTTP, and the chat refusing an invalid request (no model call) | [`tests/system/test_stack.py`](../tests/system/test_stack.py) | yes |
| **Model scenarios** | The real Gemini on fictional scenarios with known right answers: 16 drafter, 22 tracker and 9 chat scenarios (the chat's in demo and account mode, re-checking every grounded reply's dates and times and every source against the recorded tool results), plus classifier tuning runs on generated data | `src/drafter/run_scenarios.py`, `src/tracker/run_scenarios.py`, `src/chat/run_scenarios.py`, `experiments/classifier_tuning` | no: run by hand (they need Google Cloud access and cost a few cents). Results in `docs/evidence/` |

**Not tested automatically:** Google sign-in itself (it needs a real Google account), and the
model's writing quality (covered by the scenario suites, not by CI).

## Tools

- **pytest** for every test, with FastAPI's `TestClient` (httpx) for HTTP tests.
- **pytest-cov** for coverage. Settings in [`.coveragerc`](../.coveragerc): test files and
  hand-run scenario scripts are excluded, and a project under **50%** fails CI.
- **ruff** for linting (settings in [`ruff.toml`](../ruff.toml): real errors such as unused
  imports and undefined names).
- **Docker Compose** and **httpx** for the system tests.
- **GitHub Actions** runs all of it.

## CI

Three jobs, on every pull request and every push to `main` or a `milestone*` branch (or by hand
from the Actions tab):

1. **lint:** `ruff check .` over the whole repo.
2. **unit-tests:** for each of the 13 Python projects, in parallel: `uv sync --locked` (fails if
   `uv.lock` is out of date), then pytest with coverage. Each project's coverage table is on the
   run's summary page.
3. **system-test:** builds every Docker image (all Compose services), starts `chromadb`, `api`, `classifier`, `drafter`,
   `tracker`, `chat` and `frontend` with `docker compose up --wait`, runs `tests/system`, then prints the container logs
   if anything failed.

CI has no Google Cloud credentials, so no job calls Gemini or Vertex AI, and the one-shot data
jobs (`ingest`, `preprocess`, `rag`) aren't started there (they need the DVC data and embeddings).
Their code is covered by their unit tests.

## Coverage (Dec 2, 2026)

Code only, tests excluded:

| Project | Coverage | | Project | Coverage |
|---|---|---|---|---|
| api | 76% | | rag | 86% |
| classifier | 97% | | ingest | 68% |
| drafter | 91% | | preprocess | 92% |
| frontend | 89% | | generate | 89% |
| tracker | 85% | | pipeline | 78% |
| chat | 91% | | | |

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

System tests: start the stack from the repo root (needs `.env`, see the README), then run the tests:

```sh
docker compose up --build --detach --wait --no-deps chromadb api classifier drafter tracker chat frontend
cd tests/system && uv run pytest
docker compose down
```

Point them at another host with `FRONTEND_URL`, `API_URL`, `CLASSIFIER_URL`, `DRAFTER_URL`, `TRACKER_URL`, `CHAT_URL` or `CHROMA_URL`.
