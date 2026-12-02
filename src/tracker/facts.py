"""What code alone can tell about a thread (no LLM): who is in it, who wrote last
and when, how to read times written without a time zone, and, from the
classifier's labels, whether the stage is already clear.

  participants()   everyone in the From/To/Cc headers except the user, as P1, P2, ...
                   The model may invite only these people (by id), so an address
                   written in an email body can never become an attendee.
  message_infos()  per message: who sent it, when, and its date/time mentions
  fast_path()      the stage from the latest message's label, when it can't lead to
                   a booking (e.g. they proposed times: waiting on me). No model call.
"""

from dataclasses import dataclass, field
from datetime import datetime
from email.utils import getaddresses
from zoneinfo import ZoneInfo

import mentions
from times import parse_email_date

# Labels on their latest email that always mean "your reply is needed" (with needs_response).
REPLY_NEEDED_LABELS = {"new_request", "proposed_times", "reschedule", "assistant_handoff"}
# Labels on the user's latest email that always mean "waiting for them".
WAITING_LABELS = {"new_request", "proposed_times", "reschedule"}


@dataclass
class Participant:
    id: str  # "P1", "P2", ... in order of first appearance
    name: str  # display name from the headers ("" if none)
    email: str  # lowercase
    wrote: list[int] = field(default_factory=list)  # 0-based positions of the messages they sent

    @property
    def display(self) -> str:
        return self.name or self.email


@dataclass
class MessageInfo:
    index: int
    from_user: bool
    sent_at: datetime | None  # the Date header, in the sender's offset (None if unreadable)
    # The zone to read a clock time written without one ("2pm"): the user's zone for the
    # user's own emails and for senders on the user's UTC offset; None when the sender's
    # email came from another offset, because "2pm" could then mean either.
    zoneless_tz: ZoneInfo | None
    sender: str  # display name or address of the sender
    label: str | None
    mentions: list[mentions.Mention]


def _addresses(*headers: str) -> list[tuple[str, str]]:
    """(name, lowercase address) pairs from email headers; entries without an @ are skipped."""
    found = []
    for name, address in getaddresses([h for h in headers if h]):
        address = address.strip().lower()
        if "@" in address:
            found.append((name.strip().strip('"'), address))
    return found


def user_addresses(thread: list[dict], user_email: str) -> set[str]:
    """The user's address, plus the From address of every message the user sent (aliases)."""
    mine = {user_email.strip().lower()}
    for message in thread:
        if message["from_user"]:
            mine |= {address for _, address in _addresses(message["from"])}
    return mine


def participants(thread: list[dict], user_email: str) -> list[Participant]:
    """Everyone in the From, To and Cc headers except the user, in order of first appearance."""
    mine = user_addresses(thread, user_email)
    by_address: dict[str, Participant] = {}
    for index, message in enumerate(thread):
        senders = _addresses(message["from"])
        for name, address in senders + _addresses(message["to"], message["cc"]):
            if address in mine:
                continue
            person = by_address.get(address)
            if person is None:
                person = by_address[address] = Participant(f"P{len(by_address) + 1}", name, address)
            elif name and not person.name:
                person.name = name
        for _, address in senders:
            if address in by_address and not message["from_user"]:
                by_address[address].wrote.append(index)
    return list(by_address.values())


def sender_name(message: dict) -> str:
    found = _addresses(message["from"])
    if not found:
        return "the sender"
    name, address = found[0]
    return name or address


def zone_for_times_without_one(message: dict, sent_at: datetime | None, user_tz: ZoneInfo) -> ZoneInfo | None:
    """How to read "2pm" in this email (see MessageInfo.zoneless_tz)."""
    if message["from_user"] or sent_at is None:
        # The user writes in their own zone. A message with no readable date gives no
        # better hint, so the user's zone is assumed (the web app always sends dates).
        return user_tz
    if sent_at.utcoffset() == sent_at.astimezone(user_tz).utcoffset():
        return user_tz
    return None


def message_infos(thread: list[dict], user_tz: ZoneInfo) -> list[MessageInfo]:
    infos = []
    for index, message in enumerate(thread):
        sent_at = parse_email_date(message["date"])
        infos.append(MessageInfo(
            index=index, from_user=message["from_user"], sent_at=sent_at,
            zoneless_tz=zone_for_times_without_one(message, sent_at, user_tz),
            sender="you" if message["from_user"] else sender_name(message), label=message.get("label"),
            mentions=mentions.find_mentions(message["body"])))
    return infos


def counterpart(thread: list[dict], people: list[Participant]) -> str:
    """Who the user is talking to, for summaries: the latest sender who isn't the user."""
    for message in reversed(thread):
        if not message["from_user"]:
            return sender_name(message)
    return people[0].display if people else "them"


def fast_path(thread: list[dict]) -> tuple[str, str] | None:
    """(waiting_on, label) when the latest message's label settles the stage, else None.

    Only labels that can never lead to a booking qualify: their request, proposal,
    reschedule or handoff that needs the user's reply ("me"), or the user's own request,
    offer or reschedule ("them"). Acceptances, "none" and unlabeled emails go to the model.
    """
    last = thread[-1]
    label = last.get("label")
    if not last["from_user"] and label in REPLY_NEEDED_LABELS and last.get("needs_response") is True:
        return "me", label
    if last["from_user"] and label in WAITING_LABELS:
        return "them", label
    return None
