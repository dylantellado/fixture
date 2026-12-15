"""Fixture web app: sign in with Google, then see your calendar and inbox, with
each recent email labeled by the classifier service (Gemini). Emails that need a
response get a "Draft reply" button (POST /api/draft-reply), which asks the
drafter service for a calendar-aware reply shown in the browser.

With the Gmail draft permission (gmail.compose), a background check
(auto_drafts.py) stages a checked reply in Gmail drafts for each new email that
needs one. Fixture never sends email. The dashboard shows what it did and what
needs your attention.

The same background check follows scheduling threads with the tracker service
(thread_tracking.py) and the dashboard shows each thread's stage. When both sides
agreed on a time, the user reviews the event and, with the optional calendar
permission (calendar.events.owned), approves it: only then does Fixture add it to
their primary calendar (calendar_writer.py), with no guests and no notifications. /settings is the rules checklist (days and hours, buffers,
notice, event tiers): saved per user here, validated by the drafter, and sent
with every draft request. The first time someone signs in, /setup asks for the
essentials (hours, events that can never move, auto-drafts) before anything else:
the dashboard waits for it and the background check does nothing for them until then.

/chat asks the chat service (POST /api/chat) about the signed-in user's own calendar,
inbox and tracked threads (read-only; nothing is stored). It replaced the old search
page: /search redirects to it. Chat, Draft reply and thread reviews are limited per
account (usage_limits.py). /about explains how Fixture works and /privacy what it
keeps, no sign-in needed. /health answers Kubernetes probes and the load balancer
(it reads nothing).

Run from src/frontend with:
    uv run uvicorn main:app --port 8501 --reload
"""

import json
import logging
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.errors import HttpError
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.sessions import SessionMiddleware

import auto_drafts
import calendar_writer
import chat_client
import chat_inputs
import draft_inputs
import drafter_client
import gmail_writer
import google_data
import live_labels
import settings_form
import thread_tracking
import usage_limits
from activity_store import ActivityStore
from classification_cache import ClassificationCache
from credential_store import CredentialStore
from tracking_store import TrackingStore
from user_settings import UserSettings

# This file lives in src/frontend/, so the repo root is three levels up.
# In Docker the file is /app/main.py and this resolves to "/" (parents[2]
# would crash there); that's fine because Docker sets every path and secret
# through environment variables instead.
REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# Read settings from .env at the repo root. Docker passes them in directly instead.
load_dotenv(REPO_ROOT / ".env")

# Our own log lines (e.g. which message ids were classified) at INFO. Never log email text.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("fixture")


def require_env(name: str, how_to_generate: str) -> str:
    """Return a required setting, or stop with a message saying how to create it."""
    value = os.environ.get(name)
    if not value:
        sys.exit(
            f"Missing {name}. Add it to .env at the repo root (see .env.example).\n"
            f"Generate one from src/frontend with:\n  {how_to_generate}"
        )
    return value


SESSION_SECRET = require_env(
    "SESSION_SECRET", 'uv run python -c "import secrets; print(secrets.token_urlsafe(32))"'
)
TOKEN_ENCRYPTION_KEY = require_env(
    "TOKEN_ENCRYPTION_KEY",
    'uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"',
)

# The Google OAuth library refuses plain http by default. Locally the app runs on
# http://localhost; deployed, the load balancer serves https and uvicorn's
# --proxy-headers (deploy/k8s/frontend.yaml) makes the callback URL https.
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
# Google adds "openid" and reorders scopes in its reply; don't treat that as an error.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

# Everything the web app asks permission for. All read-only, except two optional ones:
#   gmail.compose           create Gmail drafts (Google shows it as "Manage drafts and send
#                           emails"; there is no drafts-only permission). Fixture never
#                           sends; see gmail_writer.py.
#   calendar.events.owned   add a meeting the user approved to their primary calendar, the
#                           narrowest permission that can; see calendar_writer.py. No guests,
#                           no notifications, never without approval.
# Without them the app works read-only: nothing is drafted in Gmail or added to Calendar.
REQUIRED_SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.readonly",
]
SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    *REQUIRED_SCOPES,
    auto_drafts.DRAFT_SCOPE,
    calendar_writer.EVENTS_SCOPE,
]
OPTIONAL_SCOPES = {auto_drafts.DRAFT_SCOPE, calendar_writer.EVENTS_SCOPE}
# Turn the background auto-drafter off for this app (e.g. AUTO_DRAFT=off in .env; tests do).
AUTO_DRAFT_ON = os.environ.get("AUTO_DRAFT", "on").strip().lower() not in {"off", "0", "false", "no"}

# secrets/ and data/ at the repo root. Docker overrides both.
SECRETS_DIR = Path(os.environ.get("SECRETS_DIR", REPO_ROOT / "secrets"))
DATA_DIR = Path(os.environ.get("DATA_DIR", REPO_ROOT / "data"))
CLIENT_FILE = SECRETS_DIR / "web_credentials.json"  # "Fixture Web" OAuth client
REDIRECT_URI = os.environ.get("REDIRECT_URI", "http://localhost:8501/auth/callback")

APP_DIR = Path(__file__).resolve().parent

# Short codes passed in the URL as ?error=..., shown on the sign-in page.
ERRORS = {
    "cancelled": "Sign-in was cancelled.",
    "expired": "Your sign-in expired. Please try again.",
    "scopes": "Fixture needs to read your Calendar and Gmail. Please allow both.",
}

# Signed-in users' Google credentials, encrypted in data/fixture.db.
try:
    store = CredentialStore(DATA_DIR / "fixture.db", TOKEN_ENCRYPTION_KEY)
except ValueError:
    sys.exit("TOKEN_ENCRYPTION_KEY is not a valid key. Generate a new one (see .env.example).")
# Gemini's labels for real emails, by account and Gmail message id (no email text), in the same file.
label_cache = ClassificationCache(DATA_DIR / "fixture.db")
# Each user's rules and auto-draft switch, and what the auto-drafter did (ids and statuses only).
user_settings = UserSettings(DATA_DIR / "fixture.db")
activity = ActivityStore(DATA_DIR / "fixture.db")
# Per-account limits on chat questions, Draft reply and thread reviews (in memory).
limiter = usage_limits.UsageLimiter()
# Where each scheduling thread stands (ids, stages and agreed times; never email text).
tracking = TrackingStore(DATA_DIR / "fixture.db")
stores = auto_drafts.Stores(credentials=store, settings=user_settings, activity=activity, labels=label_cache,
                            tracking=tracking)
watcher = auto_drafts.Watcher(stores)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start the background auto-drafter with the app, and stop it when the app stops."""
    if AUTO_DRAFT_ON:
        watcher.start()
    yield
    watcher.stop()


app = FastAPI(title="Fixture", lifespan=lifespan)
# The signed browser cookie holds only the user's email; Google tokens stay in the database.
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, same_site="lax")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")


def make_flow(**kwargs) -> Flow:
    return Flow.from_client_secrets_file(
        str(CLIENT_FILE), scopes=SCOPES, redirect_uri=REDIRECT_URI, **kwargs
    )


def current_credentials(request: Request) -> Credentials | None:
    """Return the signed-in user's Google credentials, or None if signed out.

    Expired access tokens are refreshed and the new version saved back.
    """
    email = request.session.get("email")
    creds = store.load(email) if email else None
    if creds is None:
        return None

    if not creds.valid and creds.refresh_token:
        try:
            creds.refresh(GoogleRequest())
        except RefreshError:
            # Access was revoked or the login expired (Testing mode: ~7 days).
            store.delete(email)
            user_settings.signed_out(email)
            return None
        store.save(email, creds)

    return creds if creds.valid else None


def nav_context(request: Request, active: str) -> dict:
    """What the shared top bar (_nav.html) needs: which page is open, and the
    signed-in user's saved profile (None if signed out). Reads only our own
    database, never Google, so it's fast and works when Google logins expire."""
    email = request.session.get("email")
    return {"active": active, "nav_user": store.load_profile(email) if email else None}


@app.get("/")
def home(request: Request):
    creds = current_credentials(request)
    if not creds:
        error = ERRORS.get(request.query_params.get("error", ""))
        notice = SIGNED_OUT_NOTICES.get(request.query_params.get("notice", ""))
        return templates.TemplateResponse(request, "login.html", {"error": error, "notice": notice})
    if not user_settings.setup_done(request.session["email"]):
        return RedirectResponse("/setup", status_code=303)

    # Load each service separately so one failing doesn't hide the other.
    calendar = {"items": [], "calendars": [], "skipped": [], "error": None}
    inbox = {"items": [], "error": None, "labels": None}
    # Calendar and Gmail are read at the same time: neither waits for the other.
    with ThreadPoolExecutor(max_workers=2) as pool:
        events_job = pool.submit(google_data.fetch_events, creds)
        emails_job = pool.submit(google_data.fetch_emails, creds)
    try:
        calendar.update(events_job.result())
    except HttpError as e:
        calendar["error"] = e.reason
    try:
        inbox["items"] = emails_job.result()
    except HttpError as e:
        inbox["error"] = e.reason
    # Dates in the user's own time zone (their calendar's), not the server's (UTC).
    google_data.localize_dates(inbox["items"], calendar.get("timezone"))
    if inbox["items"]:
        # Label each email with Gemini (cached), or fall back to keywords if the classifier is down.
        inbox["labels"] = live_labels.label_emails(creds, inbox["items"], label_cache, request.session["email"])

    tracked = tracking_summary(creds, request.session["email"], inbox["items"])
    # Threads waiting on the user go to "Needs you" too, unless the user already replied in them.
    waiting = [{"id": t["last_message_id"], "thread_id": t["thread_id"]} for t in tracked["threads"]
               if t["shown_stage"] == "waiting_on_me" and t["last_message_id"]]
    auto = auto_draft_summary(creds, request.session["email"], inbox["items"], waiting)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            **nav_context(request, "dashboard"),
            "user": store.load_profile(request.session["email"]),
            "calendar": calendar,
            "inbox": inbox,
            "auto": auto,
            "tracking": tracked,
            "needs_you": needs_you(request.session["email"], inbox["items"], auto["attention"], tracked["threads"],
                                   auto["drafted_threads"], auto["replied"]),
            "notice": NOTICES.get(request.query_params.get("notice", "")),
        },
    )


def needs_you(email: str, inbox_items: list[dict], attention: list[dict], threads: list[dict],
              drafted_threads: dict[str, str] | None = None, replied: set[str] | None = None) -> list[dict]:
    """The dashboard's one to-do list: what still needs the user, one row per thread, most urgent first.

    1. Emails the auto-drafter couldn't handle ("Needs your attention", with its reason).
    2. Recent emails Gemini marked Needs response that the user hasn't answered (replied_to) or
       dismissed. An email in a tracked thread is left to step 3 once the tracker has read it
       (it's the thread's last message); a newer one the tracker hasn't read yet is listed here.
    3. Tracked threads waiting on the user ("Waiting on you" in Scheduling threads), unless the
       user already replied or dismissed the thread's last message.
    Each row says why in one line and has one main button: "Review draft" when Fixture's reply is
    waiting in Gmail drafts (drafted_threads: thread id -> Gmail link), else "Draft reply".
    """
    drafted_threads = drafted_threads or {}
    replied = replied or set()
    closed = {r["message_id"] for r in activity.with_status(email, ("dismissed", "resolved"), 200)}
    tracked = {t["thread_id"]: t for t in threads}
    rows: dict[str, dict] = {}  # by thread id: one row per thread

    def add(thread_id: str, row: dict) -> None:
        if thread_id not in rows:
            rows[thread_id] = {"thread_id": thread_id, "draft_url": drafted_threads.get(thread_id), **row}

    for a in attention:
        add(a["thread_id"], {"id": a["message_id"], "sender": a["sender"], "subject": a["subject"],
                             "why": a["reason"], "when": a["when"], "gmail_url": a["gmail_url"]})
    for m in inbox_items:
        if not m.get("needs_response") or m["id"] in closed:
            continue
        thread = tracked.get(m["thread_id"])
        if thread is not None and thread["last_message_id"] == m["id"]:
            continue  # the tracker has read it: step 3 decides
        ai = m.get("ai") or {}
        add(m["thread_id"], {"id": m["id"], "sender": m["sender"], "subject": m["subject"],
                             "why": ai.get("reason") or "Needs your reply.", "when": m["date"],
                             "gmail_url": gmail_link(email, m["thread_id"]),
                             "draft_url": m.get("gmail_draft_url") or drafted_threads.get(m["thread_id"])})
    for t in threads:
        message_id = t["last_message_id"]
        if t["shown_stage"] != "waiting_on_me" or not message_id or message_id in closed or message_id in replied:
            continue
        draft = drafted_threads.get(t["thread_id"])
        add(t["thread_id"], {"id": message_id, "sender": t["with"], "subject": t["subject"],
                             "why": ("Fixture's reply is waiting in your Gmail drafts." if draft
                                     else "Waiting on your reply."), "when": t["when"],
                             "gmail_url": t["gmail_url"]})
    return list(rows.values())


# How long "Check now" waits for the check before showing the dashboard (it keeps running after).
CHECK_NOW_WAIT_SECONDS = 25

# Short codes passed as ?notice=... after a dashboard or settings action.
NOTICES = {
    "checked": "Checked your inbox just now.",
    "checking": "Still checking your inbox: this page shows the results so far. Reload in a moment for the rest.",
    "dismissed": "Dismissed.",
    "auto_on": "Auto-drafting is on: Fixture will draft replies to new email from now on.",
    "auto_off": "Auto-drafting is paused. Nothing new will be drafted in Gmail.",
    "saved": "Your rules are saved. Every draft from now on follows them.",
    "reset": "Your rules are back to the defaults.",
    "delete_unconfirmed": "Nothing was deleted. Tick the box to confirm, then click the button again.",
    "setup_done": "You're all set. Fixture follows these rules from now on; change them any time in Settings.",
}

# Shown on the sign-in page (?notice=...).
SIGNED_OUT_NOTICES = {
    "deleted": "Everything Fixture stored about you is deleted, and its access to your Google account is removed.",
    "deleted_keep_access": "Everything Fixture stored about you is deleted. To remove its access to your Google "
                           "account too, go to myaccount.google.com/connections.",
}


def ago(iso: str | None) -> str:
    """'just now', '5 min ago', '3 h ago', '2 days ago' for a UTC ISO time."""
    if not iso:
        return ""
    seconds = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    days = int(seconds // 86400)
    return f"{days} day{'s' if days != 1 else ''} ago"


templates.env.filters["ago"] = ago


def gmail_link(email: str, thread_id: str) -> str:
    """Opens the thread in Gmail, in the right account if several are signed in."""
    return f"https://mail.google.com/mail/?authuser={email}#all/{thread_id}"


def auto_draft_summary(creds, email: str, inbox_items: list[dict], also_waiting: list[dict] | None = None) -> dict:
    """What the dashboard shows about auto-drafting: the switch, what needs attention, recent activity,
    which threads have Fixture's draft waiting in Gmail, and which emails the user already answered
    (the recent ones that need a response, attention rows, and also_waiting: [{"id", "thread_id"}]).

    Rows hold only ids and statuses; senders and subjects are read live from Gmail
    (most are already in the 20 recent emails).
    """
    state = user_settings.auto_draft(email)
    attention = activity.with_status(email, ("needs_attention",), 20)
    recent = activity.recent(email, 20)
    known = {m["id"]: m for m in inbox_items}
    missing = list({r["message_id"] for r in attention + recent} - set(known))[:25]
    if missing:
        try:
            known.update(google_data.fetch_email_headers(creds, missing))
        except HttpError:
            pass

    def shown(row: dict) -> dict:
        email_info = known.get(row["message_id"], {})
        return {**row, "sender": email_info.get("sender") or "(email no longer in your inbox)",
                "subject": email_info.get("subject", ""), "when": ago(row["updated_at"]),
                "gmail_url": gmail_link(email, row["thread_id"])}

    drafted_rows = activity.with_status(email, ("drafted",))
    drafted = {r["message_id"]: gmail_link(email, r["thread_id"]) for r in drafted_rows}
    drafted_threads = {r["thread_id"]: gmail_link(email, r["thread_id"]) for r in drafted_rows}
    for item in inbox_items:
        item["gmail_draft_url"] = drafted.get(item["id"])

    # An email you already answered no longer needs a response: check its thread for a later message
    # you sent (the labels judge each email alone, and the background check only runs every few minutes).
    waiting = [m for m in inbox_items if m.get("needs_response")]
    waiting += [{"id": r["message_id"], "thread_id": r["thread_id"]} for r in attention]
    waiting += also_waiting or []
    try:
        replied = google_data.replied_to(creds, waiting)
    except HttpError:
        replied = set()
    for item in inbox_items:
        if item["id"] in replied:
            item["replied"], item["needs_response"] = True, False
    for row in attention:
        if row["message_id"] in replied:
            activity.finish(email, row["message_id"], "resolved", "you_replied", "You replied in this thread.")
    attention = [r for r in attention if r["message_id"] not in replied]
    counts = activity.counts_since(email, datetime.now(timezone.utc) - timedelta(days=1))
    return {
        "can_draft": auto_drafts.can_draft(creds),
        "app_on": AUTO_DRAFT_ON,
        "interval_minutes": max(1, auto_drafts.INTERVAL_SECONDS // 60),
        **state,
        "last_check": ago(state["last_check_at"]),
        "attention": [shown(r) for r in attention],
        "recent": [shown(r) for r in recent],
        "counts": counts,
        "drafted_threads": drafted_threads,
        "replied": replied,
    }


def thread_with(header: dict, email: str) -> str:
    """Who a thread is with, from its last message's headers: the sender, or for the user's own
    email, who it went to. Never the user themself."""
    if not header:
        return "(email no longer in your inbox)"
    if header.get("sent") or header.get("address", "").lower() == email.lower():
        return header.get("to") or "(no recipient)"
    return header.get("sender") or "(unknown sender)"


# Order of the "Scheduling threads" card: what needs the user first.
STAGE_ORDER = ["time_agreed", "needs_review", "waiting_on_me", "stalled", "waiting_on_them", "booked", "completed",
               "cancelled"]


def tracking_summary(creds, email: str, inbox_items: list[dict]) -> dict:
    """What the dashboard shows about tracked threads: each one's stage, and what needs approval.

    Rows hold ids, stages and agreed times; senders and subjects are read live from Gmail.
    """
    rows = []
    for row in tracking.threads(email, 60):
        stage = thread_tracking.shown_stage(row)
        if stage in STAGE_ORDER or (stage is None and row["error_type"]):
            rows.append({**row, "shown_stage": stage or "needs_review"})
    rows.sort(key=lambda r: STAGE_ORDER.index(r["shown_stage"]))
    rows = rows[:20]
    known = {m["id"]: m for m in inbox_items}
    missing = list({r["last_message_id"] for r in rows if r["last_message_id"]} - set(known))
    if missing:
        try:
            known.update(google_data.fetch_email_headers(creds, missing))
        except HttpError:
            pass
    can_book = calendar_writer.can_book(creds)
    threads = []
    for row in rows:
        header = known.get(row["last_message_id"] or "", {})
        threads.append({
            **row, "stage_name": thread_tracking.STAGE_NAMES.get(row["shown_stage"], row["shown_stage"]),
            "with": thread_with(header, email), "subject": header.get("subject", ""),
            "why": thread_tracking.why(row), "when": ago(row["tracked_at"] or row["updated_at"]),
            "gmail_url": gmail_link(email, row["thread_id"]),
            "approvable": row["shown_stage"] == "time_agreed" and not row["event_id"],
        })
    return {"threads": threads, "can_book": can_book,
            "to_approve": sum(t["approvable"] for t in threads)}


@app.get("/search")
def search_page():
    """The old search page. The chat answers questions about your emails now, so old links open it."""
    return RedirectResponse("/chat", status_code=308)


@app.get("/health")
def health():
    """For Kubernetes probes and the load balancer's health check: is the web app up? It reads
    nothing (no Google, no database, no other service), so it's fast and never reveals data."""
    return {"status": "ok"}


@app.get("/about")
def about_page(request: Request):
    """How Fixture works, for people deciding whether to use it. No sign-in, reads nothing."""
    return templates.TemplateResponse(request, "about.html", nav_context(request, "about"))


@app.get("/privacy")
def privacy_page(request: Request):
    """The privacy policy Google's consent screen links to. No sign-in, reads nothing."""
    return templates.TemplateResponse(request, "privacy.html", nav_context(request, "privacy"))


# Gmail ids are hex today; allow the URL-safe characters Google could use, nothing else.
GMAIL_ID = r"^[A-Za-z0-9_-]{1,64}$"

# Messages for the draft panel when the reply couldn't be drafted at all.
DRAFT_ERRORS = {
    "signed_out": "Your Google sign-in expired. Reload the page and sign in again.",
    "not_found": "That email isn't in its thread anymore. Reload the page and try again.",
    "google": "Couldn't read your Gmail or Calendar just now. Try again in a moment.",
    "drafter_down": "Fixture can't draft replies right now. Try again in a minute.",
}


class DraftReplyRequest(BaseModel):
    message_id: str = Field(pattern=GMAIL_ID)
    thread_id: str = Field(pattern=GMAIL_ID)
    regenerate: bool = False


@app.post("/api/draft-reply")
def draft_reply(request: Request, body: DraftReplyRequest):
    """Draft a reply to one of the signed-in user's emails (the dashboard's "Draft reply" button).

    Reads the thread, free/busy and past emails with the sender (read-only),
    asks the drafter, and returns its answer as JSON. Nothing is sent, saved or
    put in Gmail drafts. Errors come back as {"error": message} with an HTTP status.
    """
    creds = current_credentials(request)
    if not creds:
        return JSONResponse({"error": DRAFT_ERRORS["signed_out"]}, status_code=401)
    email = request.session["email"]
    refusal = limiter.admit(email, "draft")
    if refusal:
        return limit_refusal(refusal)
    profile = store.load_profile(email) or {}
    # load_profile falls back to the address when Google gave no name; don't sign a draft with it.
    name = profile.get("name") if profile.get("name") != email else ""
    user = {"name": name or "", "email": email}
    user_rules = (user_settings.rules(email) or {}).get("rules")
    try:
        return draft_inputs.draft_reply(creds, label_cache, user, body.message_id, body.thread_id, body.regenerate,
                                        user_rules)
    except LookupError:
        return JSONResponse({"error": DRAFT_ERRORS["not_found"]}, status_code=404)
    except HttpError as e:
        log.warning("draft failed message_id=%s google_status=%s", body.message_id, e.resp.status)
        return JSONResponse({"error": DRAFT_ERRORS["google"]}, status_code=502)
    except drafter_client.DrafterUnavailable as e:
        log.warning("draft failed message_id=%s drafter=%s", body.message_id, e)
        return JSONResponse({"error": DRAFT_ERRORS["drafter_down"]}, status_code=503)


class SaveDraftRequest(BaseModel):
    message_id: str = Field(pattern=GMAIL_ID)
    thread_id: str = Field(pattern=GMAIL_ID)
    text: str = Field(min_length=1, max_length=10_000)


# Messages for "Save to Gmail drafts" when the draft couldn't be saved.
SAVE_ERRORS = {
    "no_permission": "Fixture doesn't have permission to create Gmail drafts. Use \"Allow on Google\" "
                     "on the dashboard, then try again.",
    "has_draft": "This thread already has a draft in Gmail, so Fixture didn't add another. Opening it.",
    "newer_message": "A newer message arrived in this thread. Click \"Draft again\" for an up-to-date reply.",
}


@app.post("/api/draft-reply/save")
def save_draft_reply(request: Request, body: SaveDraftRequest):
    """Put a checked reply into Gmail drafts, in its thread. Never sends it. The draft tab
    (/draft/<thread>/<email>, static/draft.js) calls it with the drafter's reply from /api/draft-reply.

    Like the background check, it never adds a second draft to a thread that already has one, and
    it refuses if a newer message arrived since the user opened the email.
    """
    creds = current_credentials(request)
    if not creds:
        return JSONResponse({"error": DRAFT_ERRORS["signed_out"], "code": "signed_out"}, status_code=401)
    if not auto_drafts.can_draft(creds):
        return JSONResponse({"error": SAVE_ERRORS["no_permission"], "code": "no_permission"}, status_code=403)
    email = request.session["email"]
    try:
        messages, drafts = google_data.fetch_thread_and_drafts(creds, body.thread_id)
        target = next((m for m in messages if m["id"] == body.message_id), None)
        if target is None:
            return JSONResponse({"error": DRAFT_ERRORS["not_found"], "code": "not_found"}, status_code=404)
        if drafts:  # the draft tab opens the existing draft instead
            return JSONResponse({"error": SAVE_ERRORS["has_draft"], "code": "has_draft",
                                 "gmail_url": gmail_link(email, body.thread_id)}, status_code=409)
        if auto_drafts.newer_messages(messages, body.message_id):
            return JSONResponse({"error": SAVE_ERRORS["newer_message"], "code": "newer_message"}, status_code=409)
        created = gmail_writer.create_reply_draft(creds, body.thread_id, target, email, body.text)
    except HttpError as e:
        log.warning("save draft failed message_id=%s google_status=%s", body.message_id, e.resp.status)
        if e.resp.status == 403:
            return JSONResponse({"error": SAVE_ERRORS["no_permission"], "code": "no_permission"}, status_code=403)
        return JSONResponse({"error": DRAFT_ERRORS["google"], "code": "google"}, status_code=502)
    # Record it like a background draft, so the background check never drafts this email again and
    # follows this draft up the same way (edited by you, sent, replaced by a newer message).
    if activity.claim(email, body.message_id, body.thread_id):
        activity.finish(email, body.message_id, "drafted", "saved_by_you",
                        "You saved this reply to Gmail drafts from Draft reply.", gmail_draft_id=created["draft_id"],
                        draft_message_id=created["message_id"], draft_fingerprint=created["fingerprint"])
    log.info("saved draft to gmail message_id=%s", body.message_id)
    return {"saved": True, "gmail_url": gmail_link(email, body.thread_id)}


@app.get("/draft/{thread_id}/{message_id}")
def draft_tab(request: Request, thread_id: str, message_id: str):
    """The tab the dashboard's "Draft reply in Gmail" opens. Its script (static/draft.js) drafts a
    checked reply, puts it in Gmail drafts and sends the tab on to the thread in Gmail."""
    if not (re.fullmatch(GMAIL_ID, thread_id) and re.fullmatch(GMAIL_ID, message_id)):
        return RedirectResponse("/", status_code=303)
    creds = current_credentials(request)
    if not creds:
        return RedirectResponse("/", status_code=303)
    email = request.session["email"]
    if not user_settings.setup_done(email):
        return RedirectResponse("/setup", status_code=303)
    # Without the Gmail draft permission the tab shows the checked reply to copy instead of saving it.
    return templates.TemplateResponse(request, "draft_tab.html", {
        **nav_context(request, "dashboard"), "thread_id": thread_id, "message_id": message_id,
        "can_save": auto_drafts.can_draft(creds), "gmail_url": gmail_link(email, thread_id)})


def limit_refusal(refusal: usage_limits.Refusal) -> JSONResponse:
    """A per-account limit was reached (usage_limits.py): 429, with when to try again."""
    return JSONResponse({"error": refusal.message, "code": refusal.code}, status_code=429,
                        headers={"Retry-After": str(refusal.retry_after)})


@app.get("/auth/login")
def login(request: Request):
    """Send the browser to Google's sign-in page."""
    flow = make_flow()
    url, state = flow.authorization_url(access_type="offline", prompt="consent")
    # Remember these to verify Google's reply in the callback.
    request.session["state"] = state
    request.session["code_verifier"] = flow.code_verifier
    return RedirectResponse(url)


@app.get("/auth/callback")
def callback(request: Request):
    """Google sends the browser back here after sign-in."""
    if request.query_params.get("error"):
        return RedirectResponse("/?error=cancelled")
    state = request.session.get("state")
    if not state or request.query_params.get("state") != state:
        return RedirectResponse("/?error=expired")

    flow = make_flow(state=state, code_verifier=request.session["code_verifier"])
    flow.fetch_token(authorization_response=str(request.url))
    creds, granted = with_granted_scopes(flow.credentials)

    # Google lets people untick permissions. Reading Calendar and Gmail is required;
    # Gmail drafts and adding approved events are optional (without them Fixture stays read-only).
    if not set(REQUIRED_SCOPES) <= granted:
        return RedirectResponse("/?error=scopes")

    profile = google_data.fetch_profile(creds)
    store.save(profile["email"], creds, name=profile["name"], picture=profile["picture"])
    # Granting Gmail drafts turns auto-drafting on, for email that arrives from now on.
    user_settings.signed_in(profile["email"], auto_drafts.DRAFT_SCOPE in granted)
    request.session.clear()
    request.session["email"] = profile["email"]
    # The first time ever, set up the rules before anything else; after that, straight to the dashboard.
    return RedirectResponse("/" if user_settings.setup_done(profile["email"]) else "/setup")


def with_granted_scopes(creds: Credentials) -> tuple[Credentials, set[str]]:
    """The login, set to the scopes Google actually granted (not the ones requested), and those scopes.

    The library records the requested scopes; saving the granted ones means a
    stored login says whether the user allowed Gmail drafts, and refreshing it
    never asks for more than was granted.
    """
    granted = set(creds.granted_scopes or [])
    if not granted:  # no list from Google: assume only the read-only permissions, never a write one
        log.warning("sign-in: Google returned no granted scopes; assuming read-only")
        granted = set(SCOPES) - OPTIONAL_SCOPES
    info = json.loads(creds.to_json()) | {"scopes": sorted(granted)}
    return Credentials.from_authorized_user_info(info), granted


@app.get("/auth/logout")
def logout(request: Request):
    """Sign out and delete this user's stored credentials (in every browser) and cached labels."""
    email = request.session.get("email")
    if email:
        store.delete(email)
        label_cache.delete_account(email)
        chat_inputs.forget(email)  # the chat's in-memory copy of their calendar and inbox
        # Auto-drafting stops (no login); signing in again starts it fresh, for new email only.
        # Rules and the activity log (ids only) are kept, so nothing is drafted twice.
        user_settings.signed_out(email)
    request.session.clear()
    return RedirectResponse("/")


# --- Settings: the rules checklist and the auto-draft switch --------------------------------

SETTINGS_ERRORS = {
    "drafter_down": "Fixture can't load your rules right now. Reload in a minute.",
}


def settings_page(request: Request, email: str, creds, submitted: dict | None = None,
                  errors: list[dict] | None = None, status_code: int = 200):
    """The settings page: the user's rules (or what they just submitted, with errors) and the switch."""
    saved = user_settings.rules(email)
    page = {**nav_context(request, "settings"), "saved": saved, "errors": errors or [],
            "field_errors": settings_form.errors_by_field(errors or []), "error": None, "defaults": None,
            "auto": {**user_settings.auto_draft(email), "can_draft": auto_drafts.can_draft(creds),
                     "app_on": AUTO_DRAFT_ON},
            "notice": NOTICES.get(request.query_params.get("notice", "")), "form": None}
    try:
        page["defaults"] = drafter_client.rules_defaults()
    except drafter_client.DrafterUnavailable:
        page["error"] = SETTINGS_ERRORS["drafter_down"]
    if page["defaults"]:
        rules = submitted or settings_form.effective(page["defaults"]["rules"], saved["rules"] if saved else None)
        page["form"] = settings_form.form_values(rules)
    return templates.TemplateResponse(request, "settings.html", page, status_code=status_code)


@app.get("/settings")
def settings(request: Request):
    creds = current_credentials(request)
    if not creds:
        return RedirectResponse("/")
    if not user_settings.setup_done(request.session["email"]):
        return RedirectResponse("/setup", status_code=303)
    return settings_page(request, request.session["email"], creds)


@app.post("/settings")
async def save_settings(request: Request):
    """Validate the submitted rules with the drafter; save its canonical form only if valid."""
    creds = current_credentials(request)
    if not creds:
        return RedirectResponse("/", status_code=303)
    email = request.session["email"]
    submitted = settings_form.rules_from_form(await request.form())
    try:
        result = drafter_client.validate_rules(submitted)
    except drafter_client.DrafterUnavailable:
        return settings_page(request, email, creds, submitted, [], status_code=503)
    if not result["valid"]:
        return settings_page(request, email, creds, submitted, result["errors"], status_code=422)
    user_settings.save_rules(email, result["rules"], result["rules_version"])
    log.info("rules saved rules_version=%s", result["rules_version"])
    return RedirectResponse("/settings?notice=saved", status_code=303)


@app.post("/settings/reset")
def reset_settings(request: Request):
    email = request.session.get("email")
    if email and current_credentials(request):
        user_settings.delete_rules(email)
    return RedirectResponse("/settings?notice=reset", status_code=303)


@app.post("/settings/auto-draft")
def set_auto_draft(request: Request, enabled: str = Form(...), back: str = Form("/settings")):
    """The auto-draft switch. Turning it on drafts replies to email that arrives from now on."""
    email = request.session.get("email")
    if email and current_credentials(request):
        on = enabled == "on"
        user_settings.set_enabled(email, on)
    page = back if back in ("/", "/settings") else "/settings"
    return RedirectResponse(f"{page}?notice={'auto_on' if enabled == 'on' else 'auto_off'}", status_code=303)


@app.post("/auto-drafts/check-now")
def check_now(request: Request):
    """Run this user's auto-draft check right away (instead of waiting for the next one), and wait for it
    (up to CHECK_NOW_WAIT_SECONDS) so the page that comes back already shows what it did."""
    email = request.session.get("email")
    finished = True
    if email and current_credentials(request) and AUTO_DRAFT_ON:
        finished = watcher.check_now(email, wait=CHECK_NOW_WAIT_SECONDS)
    return RedirectResponse(f"/?notice={'checked' if finished else 'checking'}", status_code=303)


@app.post("/auto-drafts/{message_id}/dismiss")
def dismiss(request: Request, message_id: str, thread_id: str = Form("")):
    """Take an email off the dashboard's "Needs you" list. One the auto-drafter hasn't seen yet is
    claimed and closed as dismissed, so it won't be drafted later either."""
    email = request.session.get("email")
    if email and current_credentials(request) and re.fullmatch(GMAIL_ID, message_id):
        if not activity.dismiss(email, message_id) and re.fullmatch(GMAIL_ID, thread_id):
            if activity.claim(email, message_id, thread_id):
                activity.finish(email, message_id, "dismissed", "dismissed", "You dismissed this email.")
    return RedirectResponse("/?notice=dismissed", status_code=303)


@app.post("/settings/delete-account")
def delete_account(request: Request, confirm: str = Form("")):
    """"Delete my data": remove everything Fixture stored about this user and disconnect Google.

    Deletes the stored login, cached labels, rules, auto-draft switch, setup record, the
    auto-drafter's activity and tracked threads, and revokes Fixture's access at Google (so it
    can't read or draft anything until the user signs in again). Gmail drafts and calendar
    events Fixture made stay: they're the user's now. A thread is still never booked twice:
    calendar_writer refuses if the thread's marker event exists.
    """
    creds = current_credentials(request)
    if not creds:
        return RedirectResponse("/", status_code=303)
    if confirm != "delete":
        return RedirectResponse("/settings?notice=delete_unconfirmed#delete", status_code=303)
    email = request.session["email"]
    revoked = google_data.revoke_access(creds)
    store.delete(email)
    label_cache.delete_account(email)
    user_settings.delete_account(email)
    activity.delete_account(email)
    tracking.delete_account(email)
    chat_inputs.forget(email)  # the chat's in-memory copy of their calendar and inbox
    request.session.clear()
    log.info("account deleted revoked=%s", revoked)
    return RedirectResponse(f"/?notice={'deleted' if revoked else 'deleted_keep_access'}", status_code=303)


# --- First-run setup: the essentials, once, before anything else ------------------------------

SETUP_ERRORS = {
    "drafter_down": "Fixture can't load the setup right now. Reload in a minute.",
    "drafter_down_save": "Fixture couldn't check your rules just now, so nothing was saved. Try again in a minute.",
}


def setup_page(request: Request, email: str, creds, submitted: dict | None = None, auto_on: bool = True,
               errors: list[dict] | None = None, error: str | None = None, status_code: int = 200):
    """The setup page: the drafter's defaults (or what was just submitted, with errors), the user's
    time zone, and keyword suggestions from their own recurring events."""
    page = {**nav_context(request, "setup"), "errors": errors or [], "error": error,
            "field_errors": settings_form.errors_by_field(errors or []), "defaults": None, "form": None,
            "can_draft": auto_drafts.can_draft(creds), "auto_on": auto_on, "timezone": None, "suggestions": []}
    try:
        page["defaults"] = drafter_client.rules_defaults()
    except drafter_client.DrafterUnavailable:
        page["error"] = error or SETUP_ERRORS["drafter_down"]
    if page["defaults"]:
        page["form"] = settings_form.form_values(submitted or page["defaults"]["rules"])
    try:
        # Titles stay here: they only become suggestions on this page (never sent to Gemini or saved).
        calendar = google_data.fetch_calendar_context(creds)
        page["timezone"] = calendar["timezone"]
        page["suggestions"] = settings_form.suggest_fixed([e.get("title") or "" for e in calendar["events"]])
    except HttpError:
        pass  # setup still works: no time zone line and no suggestions
    return templates.TemplateResponse(request, "setup.html", page, status_code=status_code)


@app.get("/setup")
def setup(request: Request):
    """First-run setup. Asked once per account, ever: after that it's the settings page."""
    creds = current_credentials(request)
    if not creds:
        return RedirectResponse("/", status_code=303)
    if user_settings.setup_done(request.session["email"]):
        return RedirectResponse("/", status_code=303)
    return setup_page(request, request.session["email"], creds)


@app.post("/setup")
async def finish_setup(request: Request):
    """Save the rules (validated by the drafter, like /settings), set auto-drafts, and open the dashboard."""
    creds = current_credentials(request)
    if not creds:
        return RedirectResponse("/", status_code=303)
    email = request.session["email"]
    if user_settings.setup_done(email):
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    submitted = settings_form.rules_from_form(form)
    auto_on = form.get("auto_draft") == "on"
    try:
        result = drafter_client.validate_rules(submitted)
    except drafter_client.DrafterUnavailable:
        return setup_page(request, email, creds, submitted, auto_on, error=SETUP_ERRORS["drafter_down_save"],
                          status_code=503)
    if not result["valid"]:
        return setup_page(request, email, creds, submitted, auto_on, result["errors"], status_code=422)
    user_settings.save_rules(email, result["rules"], result["rules_version"])
    if auto_drafts.can_draft(creds):
        # Starts now: only email that arrives after setup is drafted. Without the permission the
        # switch keeps what sign-in set, so allowing Gmail drafts later turns it on.
        user_settings.set_enabled(email, auto_on)
    user_settings.finish_setup(email)
    log.info("setup finished rules_version=%s auto_draft=%s", result["rules_version"], auto_on)
    return RedirectResponse("/?notice=setup_done", status_code=303)


# --- Tracked threads: review an agreed meeting, and add it to the calendar after approval ------

# Messages for the tracking panel (static/tracking.js), by thread_tracking.TrackingError code.
TRACKING_ERRORS = {
    "signed_out": "Your Google sign-in expired. Reload the page and sign in again.",
    "not_tracked": "Fixture isn't tracking that thread. Reload the page.",
    "tracker_down": "Fixture can't check this thread right now. Try again in a minute.",
    "tracker_unavailable": "Fixture couldn't double-check the thread, so nothing was added. Try again in a moment.",
    "tracker_error": "Fixture couldn't read this thread just now. Try again in a moment.",
    "google_error": "Couldn't reach your Gmail or Google Calendar just now, so nothing was added. Try again.",
    "thread_gone": "That thread is no longer in Gmail.",
    "no_permission": "Fixture doesn't have permission to add events to your calendar. Click \"Allow on "
                     "Google\" on the dashboard, tick that permission on Google's screen, then try again.",
    "review_again": "This review expired or doesn't match the event anymore. Review it again before adding it.",
    "confirm_rules": "This time breaks your notice or how-far-ahead rule. Tick the box to confirm, then add it.",
    "already_added": "Fixture already added a meeting for this thread to your calendar, so it won't add another.",
    "in_progress": "Fixture is already adding this meeting. Reload the page in a moment.",
    "changed": "The thread or your calendar changed since you reviewed it, so nothing was added. Review it again.",
}


class TrackedThread(BaseModel):
    thread_id: str = Field(pattern=GMAIL_ID)


class ApproveEvent(TrackedThread):
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")  # of the event the user reviewed
    confirmed: bool = False  # the user ticked "add it anyway" for rule warnings (notice, how far ahead)


def tracking_error(error: thread_tracking.TrackingError) -> JSONResponse:
    return JSONResponse({"error": TRACKING_ERRORS.get(error.code, "Something went wrong."), "code": error.code},
                        status_code=error.status)


@app.post("/api/tracking/review")
def tracking_review(request: Request, body: TrackedThread):
    """Track one thread again with fresh data and return its stage, reasons and, when a time
    was agreed, the event exactly as it would be added (held for approval). Writes nothing to Google."""
    creds = current_credentials(request)
    if not creds:
        return JSONResponse({"error": TRACKING_ERRORS["signed_out"], "code": "signed_out"}, status_code=401)
    refusal = limiter.admit(request.session["email"], "review")
    if refusal:
        return limit_refusal(refusal)
    try:
        return thread_tracking.review(stores, creds, request.session["email"], body.thread_id)
    except thread_tracking.TrackingError as error:
        return tracking_error(error)


@app.post("/api/tracking/approve")
def tracking_approve(request: Request, body: ApproveEvent):
    """The user approved the event they reviewed: add it to their primary calendar (no guests,
    sendUpdates="none"), after a last check. The only route that writes to Google Calendar."""
    creds = current_credentials(request)
    if not creds:
        return JSONResponse({"error": TRACKING_ERRORS["signed_out"], "code": "signed_out"}, status_code=401)
    try:
        return thread_tracking.approve(stores, creds, request.session["email"], body.thread_id, body.fingerprint,
                                       body.confirmed)
    except thread_tracking.TrackingError as error:
        return tracking_error(error)


# --- Chat: questions about the signed-in user's own schedule ----------------------------------

# Friendly messages for the chat page (static/chat.js). Never a stack trace.
CHAT_ERRORS = {
    "signed_out": "Your Google sign-in expired. Reload the page and sign in again.",
    "chat_down": "Fixture's chat isn't answering right now. Try again in a minute.",
    "chat_busy": "Fixture is busy right now (too many questions at once). Wait a few seconds and ask again.",
    "chat_error": "Fixture couldn't answer that. Try asking another way.",
    "google": "Couldn't read your Gmail or Calendar just now. Try again in a moment.",
}

# Clickable example questions on the chat page.
ACCOUNT_QUESTIONS = ["What's on my calendar tomorrow?", "When am I free for 30 minutes this week?",
                     "Which scheduling threads are waiting on me?", "Did anyone email me about an interview?"]


@app.get("/chat")
def chat_page(request: Request):
    """The chat page, for signed-in users. The conversation lives in the browser (static/chat.js)."""
    if current_credentials(request) is None:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "chat.html",
                                      {**nav_context(request, "chat"), "examples": ACCOUNT_QUESTIONS})


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class ChatRequest(BaseModel):
    # The browser sends the last 20; a few more are accepted and trimmed to the newest 20.
    messages: list[ChatMessage] = Field(min_length=1, max_length=100)

    @field_validator("messages")
    @classmethod
    def ends_with_user(cls, messages: list[ChatMessage]) -> list[ChatMessage]:
        if messages[-1].role != "user":
            raise ValueError("the last message must be the user's")
        return messages


def chat_error(code: str, status_code: int) -> JSONResponse:
    return JSONResponse({"error": CHAT_ERRORS[code], "code": code}, status_code=status_code)


@app.post("/api/chat")
def chat(request: Request, body: ChatRequest):
    """Answer the newest message in the conversation (the chat page's Send button).

    Reads the signed-in user's calendar, inbox and tracked threads (read-only) for this one
    request. Returns {"reply", "sources", "tools_used", "grounded"}; errors come back as
    {"error", "code"} with an HTTP status. Limited per account (usage_limits.py): over a limit,
    429 with a Retry-After header. Nothing is stored, and only counts, statuses and timing are
    logged.
    """
    started = datetime.now(timezone.utc)
    messages = [m.model_dump() for m in body.messages]
    creds = current_credentials(request)
    if not creds:
        return chat_error("signed_out", 401)
    email = request.session["email"]
    refusal = limiter.admit(email, "chat")
    if refusal:
        log.info("chat refused code=%s", refusal.code)
        return limit_refusal(refusal)
    profile = store.load_profile(email) or {}
    # load_profile falls back to the address when Google gave no name.
    name = profile.get("name") if profile.get("name") != email else ""
    user_rules = (user_settings.rules(email) or {}).get("rules")
    try:
        payload = chat_inputs.account_payload(creds, label_cache, tracking, {"name": name or "", "email": email},
                                              messages, user_rules)
    except HttpError as e:
        log.warning("chat failed google_status=%s", e.resp.status)
        return chat_error("google", 502)
    try:
        answer = chat_client.chat(payload)
    except chat_client.ChatBusy:
        log.warning("chat failed chat=rate_limited")
        return chat_error("chat_busy", 503)
    except chat_client.ChatUnavailable as e:
        log.warning("chat failed chat=%s", e)
        return chat_error("chat_down", 503)
    except chat_client.ChatError as e:
        log.warning("chat failed chat_status=%s", e.status_code)
        return chat_error("chat_error", 502)
    shown = chat_inputs.shown_answer(answer)
    schedule = payload["schedule"] or {}
    log.info("chat messages=%d events=%d threads=%d emails=%d tools=%s grounded=%s sources=%d total_ms=%d",
             len(payload["messages"]), len(schedule.get("events", [])), len(schedule.get("threads", [])),
             len(payload["emails"] or []), ",".join(shown["tools_used"]), shown["grounded"], len(shown["sources"]),
             (datetime.now(timezone.utc) - started).total_seconds() * 1000)
    return shown
