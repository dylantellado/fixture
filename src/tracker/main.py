"""Fixture tracker: where does one scheduling thread stand, and is a meeting ready to book?

Endpoints (see src/tracker/README.md):
    GET  /health   is the service up? Also reports the model and the rules check.
    POST /track    thread, user, busy times and rules in; stage, checks and (when it's
                   safe) a ready-to-create calendar event out

The tracker holds no Google user credentials and never reads or writes Gmail or
Calendar: the caller sends everything and does any writing. It calls only Gemini
on Vertex AI, and only when the classifier's labels don't settle the stage.

Settings (environment variables):
    GOOGLE_CLOUD_PROJECT      GCP project for Vertex AI (required for threads that need the model)
    GOOGLE_CLOUD_LOCATION     Gemini location, default "global"
    GEMINI_MODEL              default "gemini-3.8-flash"
    GEMINI_THINKING_BUDGET    max thinking tokens per call, default 512
    PORT                      only read by the Docker image's start command (Cloud Run sets 8080)

Privacy: email text goes to Vertex AI in our own GCP project and is never logged
or saved. Logs hold stages, counts, check names, tokens and timing only.

Run from src/tracker with:
    GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8004 --reload
"""

import logging
import os

from fastapi import Depends, FastAPI, HTTPException

import logs
import pipeline
from booking_rules import BusyTimesOnly
from gemini import GeminiClient
from schemas import TrackRequest, TrackResponse

logs.setup()
log = logging.getLogger("tracker")

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
LOCATION = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
THINKING_BUDGET = int(os.environ.get("GEMINI_THINKING_BUDGET", "512"))

deps = pipeline.Deps(
    gemini=GeminiClient(MODEL, PROJECT, LOCATION, THINKING_BUDGET),
    model=MODEL,
    rules_check=BusyTimesOnly(),  # SWAP LATER: the full rules check (README "Wiring it in")
)

log.info("tracker starting: model=%s rules_check=%s", MODEL, deps.rules_check.name,
         extra={"fields": {"event": "startup", "model": MODEL, "project": PROJECT, "location": LOCATION,
                           "thinking_budget": THINKING_BUDGET, "rules_check": deps.rules_check.name}})

app = FastAPI(title="Fixture tracker")


def get_deps() -> pipeline.Deps:
    """FastAPI injects this into /track. Tests override it with fakes."""
    return deps


@app.get("/health")
def health():
    """Doesn't call any model, so it's fast and free."""
    return {"status": "ok", "model": MODEL, "rules_check": deps.rules_check.name}


@app.post("/track", response_model=TrackResponse)
def track(request: TrackRequest, deps: pipeline.Deps = Depends(get_deps)):
    """Where does this thread stand? Valid requests always get 200 with a status;
    see the README for the stages. Invalid input gets 422; a bug gets 500 with no details."""
    try:
        return pipeline.run(request, deps)
    except Exception as error:
        log.error("track failed: unexpected %s", type(error).__name__, exc_info=True,
                  extra={"fields": {"event": "track", "status": "error", "error_type": type(error).__name__,
                                    "thread_id": request.thread_id}})
        raise HTTPException(status_code=500, detail="track failed: internal error")
