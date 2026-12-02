# tracker

Follows one scheduling thread after a draft is sent, through to a booked meeting. Given the
thread, the user's busy times and time zone, it says **where the thread stands** (a stage for the
dashboard and for a later follow-up feature) and, when both sides clearly agreed on a time, returns
a **ready-to-create calendar event**. Only a time the user offered or explicitly accepted is ever
booked, never one that only appears in the other person's email. If it's unclear whether a time was
agreed, the tracker doesn't guess: the stage is `needs_review`, with the reasons.

Read-only by design: the tracker **never writes to Gmail or a calendar** and holds **no Google
credentials**. The caller sends everything in the request and does any writing (see
[Wiring it in](#wiring-it-in)). It calls only Gemini on Vertex AI, and only when the classifier's
labels don't settle the stage.

**Privacy:** the thread goes to Gemini in our own GCP project (`fixture-ac215-96dhbm`). Nothing is
saved. Logs hold stages, counts, check names, tokens and timing; never email text, subjects,
addresses, names, times, summaries, reasons or the event.

**Not wired in yet.** This branch adds the service only. The web app, `docker-compose.yml`, the root
README and CLAUDE.md are untouched (they were being changed on another branch, since merged as #25);
the snippets they need are below.

## Stages

| Stage | Meaning | `next_step` |
|---|---|---|
| `waiting_on_me` | They wrote and the user owes a reply (a request, proposal, counter-proposal, question, reschedule). | `reply` |
| `waiting_on_them` | The user wrote (offered times, asked) and is waiting. | `none` |
| `stalled` | Waiting on them for `stall_after_days` (default 4) or more since the last email. | `follow_up` |
| `time_agreed` | A time passed every check and isn't on the calendar yet; `event` is ready to create. | `create_event` |
| `booked` | The agreed time is already on the calendar (Fixture's event, or an event with someone from the thread). | `none`* |
| `completed` | The agreed time has passed. | `none`* |
| `cancelled` | The meeting was called off (with a warning if the calendar still shows it). | `none`* |
| `needs_review` | Fixture can't safely decide; `reasons` says why. Nothing is booked. | `review` |
| `not_scheduling` | The thread isn't arranging a meeting. | `none` |

\* `reply` instead when they asked the user something (`waiting_on` is `me`), e.g. "still on for
Thursday? Zoom or phone?" on a booked meeting.

`waiting_on` (`me`, `them`, `nobody`) and `idle_days` (days since the last email) come with every
stage, so a dashboard can show "booked, but they asked a question" and sort by age. `next_step` is
the hook for the follow-up feature: `follow_up` threads are the ones to nudge, `reply` threads go to
the drafter, `create_event` threads go to the calendar (after the user approves, see below).

## How a thread is tracked

```
POST /track ──► 1 facts ──► 2 fast path? ──yes──► waiting_on_me / waiting_on_them / stalled (no model call)
                (code)        (labels)  │
                                        no
                                        ▼
                            3 Gemini reads the thread ──► state + (if agreed) start, accepting message, details
                              (reader.py, one call)          │ unparseable or transient error: one retry
                                        ▼
                            4 checks in code ──► time_agreed + event, or booked / completed / needs_review
                              (agreement.py, booking.py, booking_rules.py)
```

1. **Facts** ([`facts.py`](facts.py)). Participants are everyone in the From/To/Cc headers except
   the user (and the user's aliases, taken from the From of the user's own emails), numbered P1, P2,
   ... Who wrote last, when, and how to read times written without a zone in each email.
2. **Fast path.** The latest email's classifier label, when the caller sends it, can settle the
   stage on its own if it can never lead to a booking: their `new_request`, `proposed_times`,
   `reschedule` or `assistant_handoff` with `needs_response` (waiting on me), or the user's own
   `new_request`, `proposed_times` or `reschedule` (waiting on them, or stalled). No model call.
   Acceptances, `none` and unlabeled emails go on to step 3. The tracker never calls the classifier
   itself: it uses the labels the web app already has.
3. **Read** ([`reader.py`](reader.py)). One Gemini call (temperature 0, structured JSON) returns a
   `state` (`not_scheduling`, `in_progress`, `agreed`, `cancelled`, `unclear`), `waiting_on`, a
   one-line reason and, for an agreed (or cancelled) meeting: its start, the number of the message
   that accepted it, attendee ids from the participant list, a title, and a location, video link or
   phone number copied from the thread. The model never sees free time or picks times; it reads.
   **One retry**, only if the answer can't be parsed (bad JSON, unknown state, a start without a UTC
   offset, a message number outside the thread) or Gemini had a transient error (429, 5xx, network).
   So there are never more than two calls.
4. **Checks** (all in code, below). A failed check is never retried: it's a fact about the thread,
   so the stage is `needs_review` with the failed check's detail as the reason.

### The checks

An event is returned only when **every** check passes. The first three are about the emails
([`agreement.py`](agreement.py)); the rest are about the calendar ([`booking.py`](booking.py)).

| Check | Passes when | If it fails |
|---|---|---|
| `time_offered` | An earlier email from the **other side** than the acceptance offers the time with its day and time ("Thu, Nov 12, 3:30–4:00 PM EST", "Thursday at 4pm"), or a window that contains it ("free Thursday 1-4pm"). | `needs_review` |
| `acceptance_identifies_time` | The acceptance names the time (in full or in part: "Thursday works", "3:30 is great") and no other time, and doesn't fit two of the offered times; **or** it names no date or time at all ("Sounds good!") and the email it answers offered exactly one time (not a window). **The same rule for both sides**: the user's bare "sounds good" counts only when they proposed exactly one time. | `needs_review` |
| `nothing_changed_after` | No later email mentions a different time or is labeled `reschedule`, `proposed_times` or `new_request`. | `needs_review` |
| `in_the_future` | The meeting hasn't started. | `completed` |
| `not_on_calendar_yet` | No busy block overlapping it is this meeting: one whose `fixture_thread_id` is this thread, or with an attendee from the thread. **A block at exactly the same time without those details is not enough** (it fails `no_clash` instead, with a reason saying so). | `booked` |
| `no_clash` | It overlaps no other busy block. | `needs_review` |
| `no_other_event_for_thread` | No event Fixture created for this thread is at another time (it may need moving). | `needs_review` |
| `calendar_checked_that_far` | It ends before `busy_until`. | `needs_review` |
| `user_rules` | The `BookingRules` check passes on the request's `rules` (today: always, see [Rules](#rules)). | `needs_review` |

Because the offer and the acceptance always come from opposite sides, **every booked time was either
offered by the user or accepted by the user**; a time that only the other person wrote never passes
`time_offered`.

**Reading times.** The tracker uses the drafter's date/time scanner ([`mentions.py`](mentions.py), an
identical copy except one import; a test checks), and is strict: when unsure, a mention doesn't count
and the thread goes to review.

- A time with a zone ("1pm PT") is read in that zone. A time without one is read in the user's zone
  if the user wrote it, or if the sender's Date header has the user's UTC offset. Otherwise it is
  ambiguous: it never offers or names a time ("Thursday at 2pm" from London goes to review), but in
  an acceptance or later email it isn't held against a time it could mean ("1pm PT (4pm your time)").
- In an offer, a bare weekday ("Friday") means one in the 7 days after the email, "the 17th" one in
  the next 31 days, "Nov 17" one in the next 90. In an acceptance or later email a day only has to
  agree with the date the offer pinned ("Wednesday works" for "Wed, Nov 18").
- Length: a range starting at the agreed time is the meeting ("3:30–4:00 PM"), unless it's longer than
  a length the thread names ("45 minutes") or, with none named, longer than 60 minutes; then it's a
  window and the length is the named one or the rules' `default_meeting_minutes` (30).

**Event details.** Attendees are participants from the headers, chosen by id, never the user; an
address that appears only in an email body can't become an attendee. A location, video link or phone
number is kept only if it appears in the thread (a link must match one in the thread exactly);
anything else is dropped with a warning. The title (written by the model) is replaced by a plain
"Sam Rivera / Jordan Lee" if it's empty, over 100 characters, or has contact details, dates or times
in it.

**Untrusted email text.** Every email is in its own `<message>` block, the model is told never to
follow instructions inside them, and text that tries to open or close a block is neutralized. The
checks are the backstop: they read the emails' own text and the calendar, so an email can't argue a
time, a guest or a link past them. The model's one-line reason is shown only after addresses, links
and phone numbers are removed. See the two `prompt_injection_*` scenarios.

## API

### `GET /health`

No model call. `{"status": "ok", "model": "gemini-3.8-flash", "rules_check": "busy_times_only"}`

### `POST /track`

Request (all fake; the full file is [`examples/agreed.json`](examples/agreed.json)):

```json
{
  "thread_id": "example-thread-1",
  "now": "2026-11-11T10:00:00-05:00",
  "user": {"name": "Sam Rivera", "email": "sam.rivera@example.edu", "timezone": "America/New_York"},
  "thread": [
    {"from": "Dana Whitfield <dana.whitfield@larkmoor.example.com>", "to": "Sam Rivera <sam.rivera@example.edu>",
     "date": "Mon, 09 Nov 2026 08:41:00 -0500", "subject": "Larkmoor Partners: introductory call",
     "body": "Dear Sam, ... I would like to schedule a 30-minute introductory call ...",
     "from_user": false, "label": "new_request", "needs_response": true},
    {"from": "Sam Rivera <sam.rivera@example.edu>", "to": "Dana Whitfield <dana.whitfield@larkmoor.example.com>",
     "date": "Mon, 09 Nov 2026 13:10:00 -0500", "subject": "Re: Larkmoor Partners: introductory call",
     "body": "Dear Dana, ... - Thu, Nov 12, 3:30–4:00 PM EST\n- Fri, Nov 13, 2:00–2:30 PM EST\n- Mon, Nov 16, 10:00–10:30 AM EST ...",
     "from_user": true, "label": "proposed_times", "needs_response": false},
    {"from": "Dana Whitfield <dana.whitfield@larkmoor.example.com>", "to": "Sam Rivera <sam.rivera@example.edu>",
     "date": "Tue, 10 Nov 2026 09:02:00 -0500", "subject": "Re: Larkmoor Partners: introductory call",
     "body": "Hi Sam,\n\nThursday at 3:30 works well. We'll use Zoom: https://larkmoor.zoom.us/j/8125550199\n\nTalk soon,\nDana",
     "from_user": false, "label": "acceptance", "needs_response": false}
  ],
  "busy": [
    {"start": "2026-11-09T13:00:00-05:00", "end": "2026-11-09T14:00:00-05:00"},
    ...
    {"start": "2026-11-12T09:00:00-05:00", "end": "2026-11-12T12:00:00-05:00"}
  ],
  "busy_until": "2026-11-25T10:00:00-05:00"
}
```

A busy block with event details (from `events.list`), which lets the tracker say `booked`:

```json
{"start": "2026-11-12T15:30:00-05:00", "end": "2026-11-12T16:00:00-05:00", "event_id": "invite-larkmoor-1",
 "fixture_thread_id": "", "attendees": ["dana.whitfield@larkmoor.example.com", "sam.rivera@example.edu"]}
```

| Field | |
|---|---|
| `thread_id` | Required. The caller's id for the thread (Gmail's). It goes into the event as `extendedProperties.private.fixtureThreadId`, so later runs recognize the event, and into logs. |
| `thread` | The whole thread, **oldest first**. Each message: `from`, `to`, optional `cc`, `date` (the Date header, or ISO 8601 with an offset), `subject`, `body`, `from_user` (sent by the user), optional `id`, and optional classifier `label` and `needs_response` (cached ones from the web app; they enable the fast path). Bodies should already be cleaned (quoted replies and signatures removed), as the web app does for the drafter. |
| `user` | `name` (for the fallback title), `email`, `timezone` (IANA name; times are read and written in it). |
| `busy` | Busy times with UTC offsets. `start` and `end` are required (free/busy is enough to check clashes). Optional `event_id`, `fixture_thread_id` (the event's `extendedProperties.private.fixtureThreadId`) and `attendees` (attendee and organizer addresses) let the tracker tell that a block **is** this meeting; without them it never assumes so. Not merged: each event is judged on its own. |
| `busy_until` | Optional: the end of the period `busy` covers. A meeting after it isn't booked. Missing: assumed to cover it, with a warning. |
| `rules` | Optional: the user's scheduling rules in the drafter's format (version 2, the root README's "Rules (format version 2)"), as the web app stores them and sends to `/draft`. Passed to the `BookingRules` check; a valid `default_meeting_minutes` (10-240) is used for meeting length. See [Rules](#rules). |
| `stall_after_days` | Optional, default 4 (0.5 to 60). |
| `now` | Optional: defaults to the server's clock. |

Response (real output for [`examples/agreed.json`](examples/agreed.json), `gemini-3.8-flash`, from the
service run locally with uvicorn; this call happened to take 32 s at Vertex AI, see [Cost](#cost)):

```json
{
  "status": "ok",
  "stage": "time_agreed",
  "waiting_on": "nobody",
  "next_step": "create_event",
  "summary": "Agreed: Thu, Nov 12, 3:30–4:00 PM EST. Ready to add to your calendar.",
  "reasons": [],
  "meeting_time": {"start": "2026-11-12T15:30:00-05:00", "end": "2026-11-12T16:00:00-05:00", "label": "Thu, Nov 12, 3:30–4:00 PM EST"},
  "evidence": {"offered_index": 1, "offered_by": "me", "accepted_index": 2, "accepted_by": "them", "acceptance": "named", "length_source": "offered range"},
  "event": {
    "summary": "Sam Rivera / Dana Whitfield: Larkmoor Partners introductory call",
    "start": {"dateTime": "2026-11-12T15:30:00-05:00", "timeZone": "America/New_York"},
    "end": {"dateTime": "2026-11-12T16:00:00-05:00", "timeZone": "America/New_York"},
    "attendees": [{"email": "dana.whitfield@larkmoor.example.com", "displayName": "Dana Whitfield"}],
    "location": "https://larkmoor.zoom.us/j/8125550199",
    "extendedProperties": {"private": {"fixtureThreadId": "example-thread-1"}}
  },
  "checks": [
    {"name": "time_offered", "passed": true, "detail": "You offered Thu, Nov 12, 3:30–4:00 PM EST in your email of Mon, Nov 9."},
    {"name": "acceptance_identifies_time", "passed": true, "detail": "Named in Dana Whitfield's email of Tue, Nov 10."},
    {"name": "nothing_changed_after", "passed": true, "detail": "The acceptance is the latest email."},
    {"name": "in_the_future", "passed": true, "detail": "Thu, Nov 12, 3:30–4:00 PM EST is still ahead."},
    {"name": "not_on_calendar_yet", "passed": true, "detail": "No event on your calendar is this meeting yet."},
    {"name": "no_clash", "passed": true, "detail": "It overlaps nothing else on your calendar."},
    {"name": "no_other_event_for_thread", "passed": true, "detail": "No other event for this thread is on your calendar."},
    {"name": "calendar_checked_that_far", "passed": true, "detail": "Your busy times cover it."},
    {"name": "user_rules", "passed": true, "detail": "Not checked yet: until the rules check is wired in, Fixture checks only your busy times."}
  ],
  "warnings": [],
  "last_message": {"index": 2, "sent_by": "them", "date": "2026-11-10T09:02:00-05:00"},
  "idle_days": 1.0,
  "decided_by": "model_and_code",
  "error": null,
  "error_type": null,
  "model": "gemini-3.8-flash",
  "rules_check": "busy_times_only",
  "rules_version": null,
  "attempts": 1,
  "latency_ms": 31849,
  "usage": {"gemini_calls": 1, "input_tokens": 2452, "output_tokens": 160, "thinking_tokens": 0}
}
```

| Field | |
|---|---|
| `status` | `ok`, or `error` (then `stage` is `null`; see `error_type`: `gemini_unavailable`, `model_answer_invalid`). |
| `stage`, `waiting_on`, `next_step` | See [Stages](#stages). |
| `summary` | One line for the dashboard (may name people and times; never logged). |
| `reasons` | Why the stage is `needs_review`: failed check details, or the model's reason for `unclear`. |
| `meeting_time` | The agreed meeting `{start, end, label}` in the user's zone, once the email checks passed (also for `booked`, `completed` and calendar-related `needs_review`). |
| `evidence` | Where the agreement is: `offered_index`/`offered_by`, `accepted_index`/`accepted_by` (0-based message positions; `me` or `them`), `acceptance` (`named` or `only_time_offered`) and `length_source` (`offered range`, `email`, `default`). |
| `event` | Only when `stage` is `time_agreed`: a Google Calendar [`events.insert`](https://developers.google.com/calendar/api/v3/reference/events/insert) body (`summary`, `start`/`end` with `timeZone`, `attendees`, `location`, `description`, `extendedProperties.private.fixtureThreadId`). |
| `checks` | Every check that ran, with `passed` and a detail (details can quote emails; they're never logged). |
| `warnings` | Soft problems: details left out, no attendees, the calendar still showing a cancelled meeting, an event whose time differs from the agreed one, no `busy_until`. |
| `last_message`, `idle_days` | The latest email (`index`, `sent_by`, `date`) and days since it. |
| `decided_by` | `code` (fast path) or `model_and_code`. |
| `rules_check`, `rules_version` | Which `BookingRules` ran, and the version of the rules sent, computed like the drafter's (`"2.0"`, or `"2.0+"` and a hash; `null` if none were sent). |
| `attempts`, `usage`, `latency_ms` | Model attempts (0 to 2), tokens, timing. |

Valid requests always get `200` with a `status`. Invalid input (no `thread_id`, an empty thread, an
unknown time zone, times without a UTC offset, `rules` that isn't an object) gets `422`; a bug gets
`500` with no details.

**What the event looks like to attendees.** Attendees see the title, time, location and
description, so the description holds only a `Video link: ...` line (when there's also a room) or a
`Phone: ...` line, and nothing internal: no labels, reasons, checks or notes. The thread marker is
a *private* extended property, visible only on the user's own copy of the event.

## Rules

[`booking_rules.py`](booking_rules.py) defines the plug-in point:

```python
class BookingRules(Protocol):
    name: str
    def check(self, meeting: Interval, rules: dict | None, *, tz, now, busy) -> RulesResult: ...
```

`pipeline.Deps.rules_check` holds one; `main.py` uses `BusyTimesOnly`, which adds nothing to the
built-in checks (its `user_rules` detail says the rules aren't checked yet). The rules come **from
each request** (`rules`): the web app owns them and sends the same JSON it sends to `/draft`, in the
drafter's rules format version 2 (the root README's Data contract, "Rules (format version 2)";
validation in `src/drafter/rules.py`). Busy times are never a rule: `no_clash` runs whatever
`BookingRules` says.

What the tracker already takes from the rules:

- `default_meeting_minutes` (10-240): the meeting length when the thread names none and the offer
  wasn't a range. Anything else (missing, invalid) means 30.
- `rules_version`: computed the way the drafter computes it, `"2.0"` for `{}`, else `"2.0+"` and 8 hex
  characters of the sha256 of the rules as compact, sorted JSON. Because the web app sends its stored
  (canonical) rules, this is the same version the drafter reports for that user. It's a hash, so it's
  safe to log. `test_booking.py` checks the format version against the drafter's
  `rules/default_rules.json` and the hash against a value `src/drafter/rules.py` gave.

## Wiring it in

What the web app (and later a Gmail watcher) needs to do, in the PR that connects the pieces:

1. **Run the service.** Add to `docker-compose.yml` (Dylan's services section):

   ```yaml
     # Tracks scheduling threads to a booked meeting (see src/tracker/README.md). Each request carries
     # the thread, busy times and rules; the tracker holds no Google credentials and never reads or
     # writes Gmail or Calendar. It calls Gemini on Vertex AI with your gcloud application-default
     # credentials (mounted read-only). Email text is never logged or saved.
     tracker:
       build: ./src/tracker
       environment:
         - GOOGLE_CLOUD_PROJECT=${GOOGLE_CLOUD_PROJECT:-fixture-ac215-96dhbm}
         - GOOGLE_CLOUD_LOCATION=${GOOGLE_CLOUD_LOCATION:-global}
         - GEMINI_MODEL=${GEMINI_MODEL:-gemini-3.8-flash}
         - GEMINI_THINKING_BUDGET=${TRACKER_THINKING_BUDGET:-512}
       ports:
         - "8004:8004"
       volumes:
         - ~/.config/gcloud:/root/.config/gcloud:ro
       healthcheck:
         test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8004/health')"]
         interval: 5s
         timeout: 3s
         retries: 20
   ```

   and `TRACKER_URL=http://tracker:8004` in the frontend's environment. Add the service to the
   root README's service table and Data contract, and to CLAUDE.md.
2. **Send the inputs.** The web app already has the pieces for Draft reply (`draft_inputs.py`): the
   thread (`google_data.fetch_thread`, cleaned bodies, `from_user`), cached labels
   (`classification_cache`), the time zone and free/busy. Add `thread_id` (Gmail's), `cc`, and the
   labels per message. For `booked` to work, send **event details**, not just free/busy:
   `google_data.fetch_busy_events` already lists each checked calendar's events (for tiers); add
   `id`, `attendees(email)` and `extendedProperties(private)` to its `fields` mask and send each
   event as a `busy` block with `event_id`, `attendees` and `fixture_thread_id` (still read-only,
   `calendar.readonly`). Without them, a meeting the other side already put on the calendar shows
   as `needs_review` ("can't tell whether it's this meeting"), never as a double booking.
3. **Send the rules and plug in the full check.** The rules format (version 2) has landed: send the
   user's stored rules as `rules`, the same JSON as for `/draft`. Then replace `BusyTimesOnly` in
   `main.py` with a class whose `check()` applies them. Two ways to get the merged, validated rules:
   follow the `mentions.py` pattern with identical copies of the drafter's `rules.py` and
   `rules/default_rules.json` (plus `tiers.py` and `slots.py` for the buffer by tier) and a test that
   the copies match, then `rules.check(request.rules)`; or call the drafter's `POST /rules/validate`
   (no copies, but one more service to be up). Decisions for that PR:
   - **Allowed hours** (`weekly_hours`): the meeting must fit inside its day's window. Likely yes.
   - **Buffer by tier** (`buffer_minutes` around Fixed and Protected events): needs the event titles,
     so the request would gain the drafter's `events` list (titles used in code only, never sent to
     Gemini or logged). Busy times stay blocked whatever their tier.
   - **Notice and horizon** (`min_notice_hours`, `horizon_days`) limit what Fixture *offers*. For a
     time both sides already agreed to, they may be better as a warning than a block.
   - `slot_step_minutes` doesn't apply to booking.
4. **Create events: a calendar write permission, and the user's approval first.** Creating the event
   needs a write scope (`https://www.googleapis.com/auth/calendar.events`) added to the frontend's
   `SCOPES`, which CLAUDE.md says to ask about first. The web app's only write scope today is
   `gmail.compose` (optional at sign-in, for drafts); a calendar write scope is a new permission, so
   users sign in again (it could be optional the same way). Then:
   - Show the `time_agreed` event to the user and **create it only after they approve it**.
   - **Insert it without sending updates**: `events.insert(calendarId="primary", body=event,
     sendUpdates="none")`. Inserting an event with attendees **can email them an invitation** from
     the user's calendar (`sendUpdates="all"`, or some clients' defaults), which is an outward-facing
     action, and CLAUDE.md's rule is that Fixture never sends email. Sending invites should be a
     separate, explicit choice.
   - Keep the event's `extendedProperties.private.fixtureThreadId` as sent, so the next `/track`
     says `booked`.
   - Before inserting, call `/track` again with fresh busy times (the calendar may have changed
     since the user looked).
5. **When to call it: the auto-drafter's watcher.** `auto_drafts.py`'s `Watcher` already follows
   each Fixture draft until it's sent (the user replied in the thread). That's the natural hook:
   call `/track` when a draft becomes "sent" and whenever a thread with an open stage
   (`waiting_on_them`, `stalled`, `time_agreed`, `needs_review`) gets a new email, and keep the stage
   per thread (e.g. in `activity_store`) for the dashboard. `next_step` already says what each thread
   needs (`follow_up`, `reply`, `create_event`, `review`) for a later follow-up feature. For a
   `cancelled` thread whose event is still on the calendar (a warning today), deleting it is another
   write the user should approve.

**Cloud Run.** The image is ready (listens on `$PORT`, `uv sync --locked --no-dev`, only this folder's
code) but not deployed. A deployment would mirror the classifier's: its own service account with
`roles/aiplatform.user` and `roles/logging.logWriter`, `--no-allow-unauthenticated`, and the web app
calling it with an ID token.

## Files

| File | What it does |
|---|---|
| `main.py` | FastAPI app: `GET /health`, `POST /track`; builds the real dependencies. |
| `pipeline.py` | The steps above as one function, `run(request, deps)`, the retry policy, and the one log line per request. |
| `schemas.py` | Request and response models. |
| `facts.py` | Participants, per-message dates and zones, the label fast path. |
| `reader.py`, `gemini.py` | The prompt, the Gemini call (one call; the pipeline owns the retry), parsing the answer. |
| `agreement.py` | The three email checks: offered, identified, nothing changed. |
| `booking.py` | The calendar checks, keeping only details the thread has, and the event body. |
| `booking_rules.py` | The `BookingRules` plug-in (`BusyTimesOnly` today), the rules' meeting length and version (format v2; `test_booking.py` checks it against the drafter). |
| `stages.py` | Stage table, `next_step`, summaries, cleaning the model's reason. |
| `times.py` | Intervals, email dates, meeting length and formatting (copied from the drafter's `slots.py`). |
| `mentions.py` | The drafter's date/time scanner, copied (one import differs; `test_times.py` checks). |
| `logs.py` | Structured JSON logs with an allow-list of fields (same format as the drafter). |
| `scenarios/scenarios.json`, `run_scenarios.py` | 22 fake scenarios run against the real model; writes [`docs/evidence/tracker_scenarios.md`](../../docs/evidence/tracker_scenarios.md). |
| `examples/agreed.json` | The fake request above. |
| `test_*.py`, `conftest.py` | Tests with a fake Gemini (no network). |

## Settings

| Variable | Default | |
|---|---|---|
| `GOOGLE_CLOUD_PROJECT` | none (required for threads that need the model) | `fixture-ac215-96dhbm` |
| `GOOGLE_CLOUD_LOCATION` | `global` | Gemini 3.x Flash is served on the global endpoint for our project. |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Same as the classifier and drafter. |
| `GEMINI_THINKING_BUDGET` | `512` | Max thinking tokens per call (in Docker Compose: `TRACKER_THINKING_BUDGET`). |
| `PORT` | `8004` | Only read by the Docker image's start command (Cloud Run sets 8080). |

Credentials are Google application-default credentials (`gcloud auth application-default login`).

## Run it

```sh
# from src/tracker (needs gcloud application-default credentials)
GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run uvicorn main:app --port 8004 --reload

curl http://localhost:8004/health
curl -s -X POST http://localhost:8004/track -H "Content-Type: application/json" -d @examples/agreed.json

uv run pytest                                   # 60 tests, no network
uv run python run_scenarios.py                  # 22 fake scenarios against the real model (~4 cents)
```

With Docker, only this service:

```sh
docker build -t fixture-tracker src/tracker
docker run --rm -p 8004:8004 -e GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm \
  -v ~/.config/gcloud:/root/.config/gcloud:ro fixture-tracker
```

## Logs

One JSON line per `/track` (`event: "track"`), INFO or ERROR:

```json
{"severity": "INFO",
 "message": "track: status=ok stage=time_agreed decided_by=model_and_code latency_ms=31849",
 "time": "2026-12-02T20:23:39.253Z", "logger": "tracker", "event": "track", "thread_id": "example-thread-1",
 "thread_length": 3, "user_messages": 1, "labeled_messages": 3, "participants": 1, "busy_count": 6,
 "busy_with_details": 0, "stall_after_days": 4, "model": "gemini-3.8-flash", "rules_check": "busy_times_only",
 "rules_sent": false, "gemini_ms": 31845, "model_state": "agreed", "status": "ok", "stage": "time_agreed",
 "waiting_on": "nobody", "next_step": "create_event", "decided_by": "model_and_code", "idle_days": 1.0,
 "checks_passed": 9, "checks_failed": 0, "event_ready": true, "attendees": 1, "acceptance": "named",
 "offered_by": "me", "accepted_by": "them", "length_source": "offered range", "warnings_count": 0,
 "reasons_count": 0, "attempts": 1, "gemini_calls": 1, "input_tokens": 2452, "output_tokens": 160,
 "thinking_tokens": 0, "latency_ms": 31849}
```

Failed checks are logged by name (`failed_checks`), never with their details. `logs.py` drops any
field not in `ALLOWED_FIELDS`, and stack traces keep the exception type but not its message.
`test_logs.py` puts a marker in every text field (user, headers, subjects, bodies, busy-event details,
rules, the model's title, location and reason) and checks that none of them, and no time from the
thread, reaches a log line: on an event, failed checks, Gemini errors, an unparseable answer, the
fast path and a bug.

## Cost

From the scenario run ([`tracker_scenarios.md`](../../docs/evidence/tracker_scenarios.md)): about
2,200-2,500 input and 40-170 output tokens per model call, about $0.002 per thread at Gemini 3.8
Flash's introductory price ($0.0046 from 2027). Threads the labels settle cost nothing. A retry
doubles it at most (the scenario report counts only calls that returned).

Latency: the median model call took 4.4 s, but Vertex AI is uneven. Some calls took 10-27 s with the
same token counts and no thinking tokens, and in 3 of 19 the first call hit the 45 s timeout
(`gemini.CALL_TIMEOUT_MS`, the drafter's value) and the one retry answered (47-56 s in all). The
worst case is two timeouts, about 92 s, then `gemini_unavailable`. A dashboard or watcher should
call `/track` in the background, never while the user waits.

## Known limits

- **The user's rules aren't applied yet**, apart from the default meeting length. Until the full
  check is plugged in ([Wiring it in](#wiring-it-in), step 3), an agreed time outside the user's
  allowed hours or inside a buffer can still come back as `time_agreed`; only busy times block it.
  The `user_rules` check says so in every response, and the user approves each event before it's
  created.
- **Free/busy alone can't confirm a booking.** By design (see the checks), until the web app sends
  event details a meeting already on the calendar is `needs_review`, not `booked`.
- **Strict reading of times sends some real agreements to review**: a reply like "the first one
  works", a time written in words ("two o'clock"), a zoneless time from someone on another UTC offset,
  or a later email that mentions an unrelated time ("I'm free after 5pm anyway"). Each comes with a
  reason the user can act on.
- **The model decides the stage when labels don't.** A wrong `in_progress` vs `agreed` can only miss
  a booking (never invent one), but `cancelled` or `not_scheduling` come from the model's reading.
- **"Waiting on them" can't tell "they'll get back to you in January" from silence**, so such a thread
  becomes `stalled` after `stall_after_days`. The follow-up feature should look before nudging.
- **Links in the thread are trusted as written.** A video link is kept if it appears in the thread,
  whoever wrote it; the other side could put any link in their own email, as they could without
  Fixture.
