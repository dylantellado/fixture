"""Fixture chat: answer a question about the user's emails and schedule, with every time checked.

Endpoints (see src/chat/README.md and the README's Data contract → "Chat"):
    GET  /health   is the service up? Also reports the model. Never calls a model.
    POST /chat     the conversation, plus the user's data for this mode, in;
                   a reply, its sources, the tools used and whether it passed the grounding check out

The chat holds no Google user credentials and stores nothing: the web app sends the
data with each request. In demo mode it searches one fake mailbox through the api's
POST /search. It calls Gemini on Vertex AI with application-default credentials.

Settings (environment variables):
    GOOGLE_CLOUD_PROJECT      GCP project for Vertex AI (required for /chat)
    GOOGLE_CLOUD_LOCATION     Gemini location, default "global"
    GEMINI_MODEL              default "gemini-3.8-flash"
    CHAT_THINKING_BUDGET      max thinking tokens per call, default 512 (the chat's own variable)
    API_URL                   the api, for demo search; default http://localhost:8000
    PORT                      only read by the Docker image's start command (Cloud Run sets 8080)

Privacy: logs hold the mode, tool names, counts, statuses, tokens and timing only.
Never message text, the reply, email text, subjects, names, addresses, event titles or times.

Run from src/chat with:
    GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8005 --reload
"""

import logging
import os
import time

from fastapi import Depends, FastAPI, HTTPException

import chat
import logs
from api_client import ApiUnavailable, SearchApi
from gemini import GeminiClient, GeminiError
from schemas import ChatRequest, ChatResponse

logs.setup()
log = logging.getLogger("chat")

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
LOCATION = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
THINKING_BUDGET = int(os.environ.get("CHAT_THINKING_BUDGET", "512"))
API_URL = os.environ.get("API_URL", "http://localhost:8000")

deps = chat.Deps(
    gemini=GeminiClient(MODEL, PROJECT, LOCATION, THINKING_BUDGET),
    search_api=SearchApi(API_URL),
    model=MODEL,
)

log.info("chat starting: model=%s", MODEL,
         extra={"fields": {"event": "startup", "model": MODEL, "project": PROJECT, "location": LOCATION,
                           "thinking_budget": THINKING_BUDGET, "api_url": API_URL}})

app = FastAPI(title="Fixture chat")


def get_deps() -> chat.Deps:
    """FastAPI injects this into /chat. Tests override it with fakes."""
    return deps


@app.get("/health")
def health():
    """Doesn't call any model or the api, so it's fast and free."""
    return {"status": "ok", "model": MODEL}


# Seconds a caller should wait after Gemini rate limited every attempt (the Retry-After header).
RATE_LIMIT_RETRY_AFTER = 10


@app.post("/chat", response_model=ChatResponse)
def post_chat(request: ChatRequest, deps: chat.Deps = Depends(get_deps)):
    """Valid requests get 200 (grounded or the code-built fallback); invalid input gets 422;
    503 if Gemini or the api can't be reached (with
    Retry-After when Gemini is only rate limited); a bug gets 500 with no details."""
    started = time.monotonic()
    base = {"event": "chat", "mode": request.mode, "messages": len(request.messages), "model": deps.model}
    try:
        response, fields = chat.run(request, deps)
    except (GeminiError, ApiUnavailable) as error:
        kind = error.kind if isinstance(error, GeminiError) else "api_unavailable"
        log.warning("chat failed: %s", kind, extra={"fields": {
            **base, "status": "error", "error_type": kind, "gemini_code": getattr(error, "code", None),
            "latency_ms": round((time.monotonic() - started) * 1000)}})
        if kind == "rate_limited":
            # Still 503, with Retry-After so the web app can say "busy" rather than "down".
            raise HTTPException(status_code=503, detail="the chat model is busy (rate limited); try again shortly",
                                headers={"Retry-After": str(RATE_LIMIT_RETRY_AFTER)})
        what = "the chat model" if isinstance(error, GeminiError) else "the search api"
        raise HTTPException(status_code=503, detail=f"{what} is unavailable; try again in a moment")
    except Exception as error:
        log.error("chat failed: unexpected %s", type(error).__name__, exc_info=True, extra={"fields": {
            **base, "status": "error", "error_type": type(error).__name__}})
        raise HTTPException(status_code=500, detail="chat failed: internal error")
    latency = round((time.monotonic() - started) * 1000)
    log.info("chat: status=ok mode=%s grounded=%s latency_ms=%d", request.mode, fields["grounded"], latency,
             extra={"fields": {**base, **fields, "status": "ok", "latency_ms": latency}})
    return response
