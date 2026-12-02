"""The only code in Fixture that writes to Google Calendar, and everything it can do:

  create_event()   add one agreed meeting to the user's primary calendar, after the
                   user approved it on the dashboard (thread_tracking.approve)

Nothing else: no updates, moves or deletes, and test_calendar_writer.py fails if
any other web app file writes to Calendar. Three promises, each enforced here:

  - No one is invited or notified. The event is created with no guests
    (private_event() removes them, listing their names in the description,
    which only the user sees) and with sendUpdates="none". Google can put an
    event with guests on their Google Calendars even when it sends no email, so
    Fixture doesn't add guests at all; sending invitations would be a separate,
    explicit choice.
  - One event per thread. The event carries Fixture's private marker
    (extendedProperties.private.fixtureThreadId = the Gmail thread id), and
    create_event() refuses if the calendar already has an event with that marker.
    (tracking_store's claim stops two requests at once; this stops a second one later.)
  - Only after approval. Nothing in the background check calls this module; only
    the dashboard's approve endpoint does, for an event the user reviewed.

The permission: calendar.events.owned ("See, create, change, and delete events on
Google calendars you own"), the narrowest one that can add an event to the user's
primary calendar. It's optional at sign-in; without it Fixture reads only.
"""

import copy

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from google_data import FIXTURE_MARKER

EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
CALENDAR_ID = "primary"
# Fields of an events.insert body that would involve other people. All are removed.
GUEST_FIELDS = ("attendees", "guestsCanInviteOthers", "guestsCanModify", "guestsCanSeeOtherGuests",
                "conferenceData", "organizer", "creator")


class AlreadyBooked(Exception):
    """The calendar already has an event Fixture created for this thread."""

    def __init__(self, event_id: str):
        super().__init__("already booked")
        self.event_id = event_id


def can_book(creds) -> bool:
    """True if this login includes the calendar write permission (logins keep their granted scopes)."""
    return EVENTS_SCOPE in (getattr(creds, "scopes", None) or [])


def thread_marker(event: dict) -> str:
    return event.get("extendedProperties", {}).get("private", {}).get(FIXTURE_MARKER, "")


def private_event(event: dict) -> dict:
    """The tracker's event as Fixture creates it: no guests, their names in the description instead."""
    body = copy.deepcopy(event)
    guests = body.get("attendees", [])
    for name in GUEST_FIELDS:
        body.pop(name, None)
    lines = [body["description"]] if body.get("description") else []
    if guests:
        names = [f"{g['displayName']} <{g['email']}>" if g.get("displayName") else g["email"] for g in guests]
        lines.append("With: " + ", ".join(names))
    lines.append("Added by Fixture after you approved it. No one was invited or notified.")
    body["description"] = "\n".join(lines)
    return body


def existing_event(creds: Credentials, thread_id: str) -> str | None:
    """The id of an event on the primary calendar that Fixture created for this thread, if any."""
    service = build("calendar", "v3", credentials=creds)
    found = service.events().list(calendarId=CALENDAR_ID, privateExtendedProperty=f"{FIXTURE_MARKER}={thread_id}",
                                  showDeleted=False, maxResults=5, fields="items(id,status)").execute()
    live = [e["id"] for e in found.get("items", []) if e.get("status") != "cancelled"]
    return live[0] if live else None


def create_event(creds: Credentials, event: dict, thread_id: str) -> dict:
    """Add the approved event to the user's primary calendar. Returns {"event_id", "html_link"}.

    Raises AlreadyBooked if the thread already has its event, ValueError if the event
    isn't marked for this thread, HttpError for Google errors.
    """
    if thread_marker(event) != thread_id:
        raise ValueError("the event isn't marked for this thread")
    found = existing_event(creds, thread_id)
    if found:
        raise AlreadyBooked(found)
    service = build("calendar", "v3", credentials=creds)
    created = service.events().insert(calendarId=CALENDAR_ID, body=private_event(event),
                                      sendUpdates="none").execute()
    return {"event_id": created["id"], "html_link": created.get("htmlLink", "")}
