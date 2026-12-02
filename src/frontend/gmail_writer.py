"""The only code in Fixture that writes to Gmail, and everything it can do:

  create_reply_draft()     put a reply in the user's Gmail drafts, in the email's thread
  draft_state()            read a draft back: untouched, edited by the user, or gone
  delete_untouched_draft() delete a draft Fixture made, only if nobody has changed it

Fixture never sends email. Nothing here calls a send method (drafts().send or
messages().send), and test_gmail_writer.py fails if any file in the web app
does. The permission this needs, gmail.compose ("Manage drafts and send
emails"), would let an app send, because Google has no drafts-only permission;
never calling send is what keeps Fixture draft-only. Every draft text comes from
the drafter with status "drafted", so it passed every check in code first.

What Fixture remembers about a draft it made (activity_store.py): the Gmail
draft id, the draft's message id and a sha256 fingerprint of the text it wrote,
never the text. A draft counts as edited when its message id or text changed
(Gmail gives a draft a new message id each time it saves an edit). Opening a
draft in Gmail can re-save it with different formatting; that also counts as
edited, which is the safe direction: Fixture then never touches it.
"""

import base64
import hashlib
from email.message import EmailMessage
from email.utils import formataddr, getaddresses

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import google_data


def reply_recipients(target: dict, user_email: str) -> tuple[list[str], list[str]]:
    """(To, Cc) for a reply-all to target, a google_data.format_thread_message() dict.

    To is the Reply-To address if the email has one, else its sender. Cc is
    everyone else the email went to. The user is never a recipient, and nobody
    appears twice.
    """
    headers = target.get("reply_headers", {})
    seen = {user_email.strip().lower()}

    def collect(header_values: list[str]) -> list[str]:
        found = []
        for name, address in getaddresses(header_values):
            if address and "@" in address and address.lower() not in seen:
                seen.add(address.lower())
                found.append(formataddr((name, address)))
        return found

    to = collect([headers.get("reply_to") or target.get("from", "")])
    cc = collect([headers.get("to", ""), headers.get("cc", "")])
    return to, cc


def reply_subject(subject: str) -> str:
    """'Re: <subject>', without stacking another Re:."""
    subject = (subject or "").strip()
    return subject if subject.lower().startswith("re:") else f"Re: {subject}".strip()


def build_reply(target: dict, user_email: str, text: str) -> EmailMessage:
    """The reply as a plain-text email, with the headers Gmail uses to keep it in the thread."""
    to, cc = reply_recipients(target, user_email)
    message = EmailMessage()
    if to:
        message["To"] = ", ".join(to)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = reply_subject(target.get("subject", ""))
    headers = target.get("reply_headers", {})
    if headers.get("message_id"):
        message["In-Reply-To"] = headers["message_id"]
        message["References"] = f"{headers.get('references', '')} {headers['message_id']}".strip()
    message.set_content(text)
    return message


def fingerprint(text: str) -> str:
    """sha256 of the text with line endings and trailing spaces normalized (Gmail may change those)."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return hashlib.sha256("\n".join(lines).strip().encode()).hexdigest()


def create_reply_draft(creds: Credentials, thread_id: str, target: dict, user_email: str, text: str) -> dict:
    """Create a Gmail draft replying to target in its thread. Never sends it.

    Returns {"draft_id", "message_id", "fingerprint"} for activity_store. Raises HttpError.
    """
    raw = base64.urlsafe_b64encode(build_reply(target, user_email, text).as_bytes()).decode()
    service = build("gmail", "v1", credentials=creds)
    created = service.users().drafts().create(
        userId="me", body={"message": {"raw": raw, "threadId": thread_id}}).execute()
    return {"draft_id": created["id"], "message_id": created.get("message", {}).get("id", ""),
            "fingerprint": fingerprint(text)}


def draft_state(creds: Credentials, draft_id: str, message_id: str, text_fingerprint: str) -> str:
    """"untouched" (exactly as Fixture wrote it), "edited", or "gone" (sent or deleted). Raises HttpError."""
    service = build("gmail", "v1", credentials=creds)
    try:
        draft = service.users().drafts().get(userId="me", id=draft_id, format="full").execute()
    except HttpError as error:
        if error.resp.status == 404:
            return "gone"
        raise
    message = draft.get("message", {})
    if message.get("id") != message_id:
        return "edited"
    text = google_data.message_text(message.get("payload", {}))
    return "untouched" if fingerprint(text) == text_fingerprint else "edited"


def delete_untouched_draft(creds: Credentials, draft_id: str, message_id: str, text_fingerprint: str) -> bool:
    """Delete a draft Fixture made, only if it is still exactly as Fixture wrote it. True if deleted."""
    if draft_state(creds, draft_id, message_id, text_fingerprint) != "untouched":
        return False
    service = build("gmail", "v1", credentials=creds)
    service.users().drafts().delete(userId="me", id=draft_id).execute()
    return True
