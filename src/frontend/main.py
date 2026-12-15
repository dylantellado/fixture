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
with every draft request.

/chat asks the chat service (POST /api/chat) about a demo mailbox (no sign-in) or,
signed in, about the user's own calendar, inbox and tracked threads (read-only;
nothing is stored). It replaced the old search page: /search redirects to it. /about
explains the pipeline with live status, no sign-in needed. /health answers
Kubernetes probes and the load balancer (it reads nothing).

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

import api_client
import auto_drafts
import calendar_writer
import chat_client
import chat_inputs
import demo_limits
import draft_inputs
import drafter_client
import gmail_writer
import google_data
import live_labels
import settings_form
import thread_tracking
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

# The Google OAuth library refuses plain http by default. That's right for
# production, but this demo only runs on http://localhost.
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

# Clickable example questions on the chat page, per demo mailbox. They come
# from the retrieval demo in docs/data/corpus_notes.md (data-v1). Mailboxes not
# listed here get the general ones.
EXAMPLE_QUESTIONS = {
    "user_01": ["When and where do I meet my career advisor?", "How does Rohan like to meet?",
                "When is my Larkmoor superday?"],
    "user_02": ["When does Professor Osei meet?", "Who schedules meetings with Tom Haskell?",
                "When was my Larkmoor first round moved to?"],
    "user_03": ["Where does Hannah Cho like to meet?", "When is the TA meeting when Prof. Vasquez travels?",
                "When is my Brightwater final round?"],
    "user_04": ["What time is my Oct 26 advising in London time?", "How does Rohan like to meet?",
                "When and where do I meet my career advisor?"],
}
GENERAL_QUESTIONS = ["Who wants to reschedule?", "Which meetings are confirmed?", "Who handed scheduling to an assistant?"]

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
# The public demo chat's rate limits and daily Gemini budget (DEMO_CHAT_* in .env or the ConfigMap).
demo_limiter = demo_limits.DemoLimiter(DATA_DIR / "fixture.db", demo_limits.Limits.from_env())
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
        return templates.TemplateResponse(request, "login.html", {"error": error})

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
    if inbox["items"]:
        # Label each email with Gemini (cached), or fall back to keywords if the classifier is down.
        inbox["labels"] = live_labels.label_emails(creds, inbox["items"], label_cache, request.session["email"])

    auto = auto_draft_summary(creds, request.session["email"], inbox["items"])
    tracked = tracking_summary(creds, request.session["email"], inbox["items"])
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
            "needs_you": needs_you(request.session["email"], inbox["items"], auto["attention"], tracked["threads"]),
            "notice": NOTICES.get(request.query_params.get("notice", "")),
        },
    )


def needs_you(email: str, inbox_items: list[dict], attention: list[dict], threads: list[dict]) -> list[dict]:
    """The dashboard's one to-do list: emails that still need your reply, once each, newest first.

    From the 20 recent emails: the ones Gemini marked Needs response that you haven't answered
    (replied_to) or dismissed. From the auto-drafter: the ones it couldn't draft ("Needs your
    attention", with its reason). A thread already in "Scheduling threads" is left to that list.
    Each row says why in one line and has one main button.
    """
    tracked = {t["thread_id"] for t in threads}
    closed = {r["message_id"] for r in activity.with_status(email, ("dismissed", "resolved"), 200)}
    rows: dict[str, dict] = {}
    for a in attention:
        rows[a["message_id"]] = {"id": a["message_id"], "thread_id": a["thread_id"], "sender": a["sender"],
                                 "subject": a["subject"], "why": a["reason"], "when": a["when"],
                                 "gmail_url": a["gmail_url"], "draft_url": None}
    for m in inbox_items:
        if (not m.get("needs_response") or m["id"] in rows or m["id"] in closed
                or m["thread_id"] in tracked):
            continue
        ai = m.get("ai") or {}
        rows[m["id"]] = {"id": m["id"], "thread_id": m["thread_id"], "sender": m["sender"], "subject": m["subject"],
                         "why": ai.get("reason") or "Needs your reply.", "when": m["date"],
                         "gmail_url": gmail_link(email, m["thread_id"]), "draft_url": m.get("gmail_draft_url")}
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


def auto_draft_summary(creds, email: str, inbox_items: list[dict]) -> dict:
    """What the dashboard shows about auto-drafting: the switch, what needs attention, recent activity.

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

    drafted = {r["message_id"]: gmail_link(email, r["thread_id"]) for r in activity.with_status(email, ("drafted",))}
    for item in inbox_items:
        item["gmail_draft_url"] = drafted.get(item["id"])

    # An email you already answered no longer needs a response: check its thread for a later message
    # you sent (the labels judge each email alone, and the background check only runs every few minutes).
    waiting = [m for m in inbox_items if m.get("needs_response")]
    waiting += [{"id": r["message_id"], "thread_id": r["thread_id"]} for r in attention]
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
    }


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
            "sender": header.get("sender") or "(email no longer in your inbox)", "subject": header.get("subject", ""),
            "why": thread_tracking.why(row), "when": ago(row["tracked_at"] or row["updated_at"]),
            "gmail_url": gmail_link(email, row["thread_id"]),
            "approvable": row["shown_stage"] == "time_agreed" and not row["event_id"],
        })
    return {"threads": threads, "can_book": can_book,
            "to_approve": sum(t["approvable"] for t in threads)}


@app.get("/search")
def search_page(user_id: str = ""):
    """The old search page. The chat does search now (it searches the demo mailboxes and cites the
    emails), so old links open the chat on the same mailbox."""
    mailbox = user_id if re.fullmatch(r"[a-z0-9_]+", user_id) else ""
    return RedirectResponse(f"/chat?mode=demo&mailbox={mailbox}" if mailbox else "/chat", status_code=308)


@app.get("/health")
def health():
    """For Kubernetes probes and the load balancer's health check: is the web app up? It reads
    nothing (no Google, no database, no other service), so it's fast and never reveals data."""
    return {"status": "ok"}


@app.get("/about")
def about_page(request: Request):
    """How Fixture works, with the live status of the API and the indexed mailboxes."""
    status = {"api_ok": api_client.is_healthy(), "users": [], "error": None}
    if status["api_ok"]:
        try:
            status["users"] = [api_client.format_user(u) for u in api_client.list_users()]
        except (api_client.ApiUnavailable, api_client.ApiError):
            # /health answers without ChromaDB; /users needs it.
            status["error"] = "The API is up, but its search database (ChromaDB) can't be reached."
    return templates.TemplateResponse(request, "about.html", {**nav_context(request, "about"), "status": status})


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
    "no_permission": "Fixture doesn't have permission to create Gmail drafts. Use \"Allow Gmail drafts\" "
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
    if not current_credentials(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "draft_tab.html", {
        **nav_context(request, "dashboard"), "thread_id": thread_id, "message_id": message_id})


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
    return RedirectResponse("/")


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
    "no_permission": "Fixture doesn't have permission to add events to your calendar. Click \"Allow calendar "
                     "events\", tick that permission on Google's screen, then try again.",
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


# --- Chat: questions about a demo mailbox, or the signed-in user's own schedule ---------------

# Friendly messages for the chat page (static/chat.js). Never a stack trace.
CHAT_ERRORS = {
    "signed_out": "Your Google sign-in expired. Reload the page and sign in again, or switch to a demo mailbox.",
    "chat_down": "Fixture's chat isn't answering right now. Try again in a minute.",
    "chat_busy": "Fixture is busy right now (too many questions at once). Wait a few seconds and ask again.",
    "chat_error": "Fixture couldn't answer that. Try asking another way.",
    "api_down": "The demo mailboxes aren't available right now. Try again in a minute.",
    "no_users": "The demo mailboxes aren't set up yet. Try again later.",
    "unknown_mailbox": "That demo mailbox isn't available. Pick another one from the list.",
    "google": "Couldn't read your Gmail or Calendar just now. Try again in a moment.",
}

# Clickable example questions for the signed-in user's own data.
ACCOUNT_QUESTIONS = ["What's on my calendar tomorrow?", "When am I free for 30 minutes this week?",
                     "Which scheduling threads are waiting on me?", "Did anyone email me about an interview?"]


@app.get("/chat")
def chat_page(request: Request, mode: str = "", mailbox: str = ""):
    """The chat page. Signed in, it starts on the user's own account and can switch to a
    demo mailbox; signed out, it offers the demo mailboxes only. The conversation lives in
    the browser (static/chat.js); this page only lists what can be asked about."""
    signed_in = current_credentials(request) is not None
    page = {
        **nav_context(request, "chat"),
        "signed_in": signed_in,
        "mode": "account" if signed_in and mode != "demo" else "demo",
        "users": [],
        "mailbox": "",
        "error": None,  # only about the demo mailboxes
        "account_examples": ACCOUNT_QUESTIONS,
        "demo_examples": {},
    }
    try:
        page["users"] = [api_client.format_user(u) for u in api_client.list_users()]
    except (api_client.ApiUnavailable, api_client.ApiError):
        page["error"] = CHAT_ERRORS["api_down"]
    else:
        if not page["users"]:
            page["error"] = CHAT_ERRORS["no_users"]
    ids = [u["user_id"] for u in page["users"]]
    if ids:
        page["mailbox"] = mailbox if mailbox in ids else ids[0]
        page["demo_examples"] = {i: EXAMPLE_QUESTIONS.get(i, GENERAL_QUESTIONS) for i in ids}
    return templates.TemplateResponse(request, "chat.html", page)


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class ChatRequest(BaseModel):
    mode: Literal["demo", "account"]
    mailbox: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,64}$")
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

    Demo mode works signed out. Account mode reads the signed-in user's calendar, inbox
    and tracked threads (read-only) for this one request. Returns {"reply", "sources",
    "tools_used", "grounded"}; errors come back as {"error", "code"} with an HTTP status.
    Demo mode is rate limited (demo_limits.py): over a limit, 429 with a Retry-After header.
    Nothing is stored but the demo's daily counts, and only the mode, counts, statuses and timing
    are logged (never a visitor's address).
    """
    started = datetime.now(timezone.utc)
    messages = [m.model_dump() for m in body.messages]
    if body.mode == "account":
        creds = current_credentials(request)
        if not creds:
            return chat_error("signed_out", 401)
        email = request.session["email"]
        profile = store.load_profile(email) or {}
        # load_profile falls back to the address when Google gave no name.
        name = profile.get("name") if profile.get("name") != email else ""
        user_rules = (user_settings.rules(email) or {}).get("rules")
        try:
            payload = chat_inputs.account_payload(creds, label_cache, tracking, {"name": name or "", "email": email},
                                                  messages, user_rules)
        except HttpError as e:
            log.warning("chat failed mode=account google_status=%s", e.resp.status)
            return chat_error("google", 502)
    else:
        visitor = demo_limits.visitor_address(request.headers, request.client.host if request.client else None,
                                              demo_limiter.limits.forwarded_client_index)
        refusal = demo_limiter.admit(visitor)
        if refusal:
            log.info("chat refused mode=demo code=%s", refusal.code)
            return JSONResponse({"error": refusal.message, "code": refusal.code}, status_code=429,
                                headers={"Retry-After": str(refusal.retry_after)})
        try:
            payload = chat_inputs.demo_payload(messages, body.mailbox)
        except chat_inputs.NoMailboxes:
            return chat_error("no_users", 503)
        except chat_inputs.UnknownMailbox:
            return chat_error("unknown_mailbox", 400)
        except (api_client.ApiUnavailable, api_client.ApiError):
            return chat_error("api_down", 503)
    answer = None
    try:
        answer = chat_client.chat(payload)
    except chat_client.ChatBusy:
        log.warning("chat failed mode=%s chat=rate_limited", body.mode)
        return chat_error("chat_busy", 503)
    except chat_client.ChatUnavailable as e:
        log.warning("chat failed mode=%s chat=%s", body.mode, e)
        return chat_error("chat_down", 503)
    except chat_client.ChatError as e:
        log.warning("chat failed mode=%s chat_status=%s", body.mode, e.status_code)
        return chat_error("chat_error", 502)
    finally:
        # Every demo question sent to the chat service counts against today's Gemini budget, with
        # the calls its answer reports (or a safe guess when it failed or didn't say).
        if body.mode == "demo":
            demo_limiter.charge(answer.get("gemini_calls") if isinstance(answer, dict) else None)
    shown = chat_inputs.shown_answer(answer, body.mode)
    schedule = payload["schedule"] or {}
    log.info("chat mode=%s messages=%d events=%d threads=%d emails=%d tools=%s grounded=%s sources=%d total_ms=%d",
             body.mode, len(payload["messages"]), len(schedule.get("events", [])), len(schedule.get("threads", [])),
             len(payload["emails"] or []), ",".join(shown["tools_used"]), shown["grounded"], len(shown["sources"]),
             (datetime.now(timezone.utc) - started).total_seconds() * 1000)
    return shown
