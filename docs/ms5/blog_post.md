# Fixture: a scheduling assistant you can trust with your calendar

*Dylan Tellado and Will Sherwood · Harvard AC215, Fall 2026*

**Live app:** [34-107-217-80.sslip.io](https://34-107-217-80.sslip.io)

## The problem

If you've recruited for a job or an internship, you know the thread. A recruiter offers three times
and two clash with class. You propose others, they reply with new ones, an assistant joins, and the
time moves again. Recruiting with several firms means a dozen such threads at once, and one slip, a
double booking or a forgotten reply, costs more than the typing it saved.

AI assistants can already write a polite reply. What they haven't earned is the trust to act for
you. A language model that *usually* respects your calendar will, sooner or later, offer the hour of
your midterm. For a scheduling assistant, "usually" isn't good enough.

## What Fixture does

Fixture handles the back-and-forth of scheduling emails, from the first reply to a meeting on your
calendar. Sign in with Google and tell it, once, your hours and which events can never move. The
dashboard greets you with two lists: **Needs you**, emails awaiting your reply, each with a reason
and a button that drafts one; and **Scheduling threads**, where each conversation stands (waiting on
you, waiting on them, stalled, or a time agreed). Upcoming events and Fixture's activity sit
alongside.

![The Fixture dashboard for a made-up student](img/blog_dashboard.png)

*The dashboard for a made-up student. Two emails need a reply (Fixture has already drafted one), a
coffee chat with an agreed time is ready to approve, and the week's events are on the right.*

With your permission, Fixture checks your inbox every three minutes and drafts a reply in Gmail for
each new email that needs one. Once both sides agree on a time, you review the meeting and click
"Add to my calendar". **Ask Fixture** opens a chat about your schedule.

Two promises shape everything. **Fixture never sends email:** you press Send. **Fixture never breaks
your rules:** your hours, buffers, notice, and the events that can never move.

![Fixture's settings page](img/blog_settings.png)

*Settings: hours for each weekday, buffer and notice, and three tiers for the events already on the
calendar (here exams, interviews and lectures are Fixed). Delete my data is at the bottom.*

## How it works: Gemini proposes, code checks

Gemini, Google's AI language model, reads and writes. Ordinary code, which behaves the same way
every time, checks its work.

![What happens when a scheduling email arrives](img/live_email_flow.png)

*What happens to a new email. The web app reads your inbox and calendar; the classifier labels the
email; the drafter returns a checked reply (or the reason it couldn't), which goes to Gmail drafts;
the tracker follows the thread. Nothing reaches your calendar until you approve it.*

A *classifier* (a service that sorts emails into categories) has Gemini label each email, for
example "proposed times" or "nothing to do". For a reply, the *drafter* computes your free slots in
code; Gemini may only choose among them, and a checker compares every date and time in the text with
them. On a mismatch, the drafter tries once more, then gives up rather than show an unchecked draft.
Chat answers get the same treatment: one whose dates and times all match what Fixture looked up
earns a ✓ Checked badge.

![A checked answer in Ask Fixture](img/blog_chat.png)

*Ask Fixture, with the same made-up account. Every date and time in the answer was found in the
calendar Fixture looked up, so it is marked ✓ Checked.*

Fixture is read-only by default; writing Gmail drafts and adding approved meetings are optional
permissions. Before adding a meeting it checks your calendar again, invites no one, and never moves
or deletes events. A test fails the build if any code calls Gmail's send function.

## Running it for real

Fixture runs on Google Cloud with Kubernetes, software that keeps its seven small services running
and restarts any that fail. Those that call Gemini get their identity from the cloud, so there are
no secret keys to leak.

![Fixture's services: the web app, the classifier, drafter, tracker and chat, and Gmail and Calendar](img/solution_architecture.png)

*Fixture's parts. Only the web app talks to your Google account; the services behind it call Gemini.
The api and chromadb boxes serve an older search feature that the web app no longer uses.*

Every change is tested automatically: style rules, unit tests covering at least 70% of the code, and
tests of the whole running app. Merging to the main branch deploys the new version. A new classifier
ships only if it passes every threshold on two fictional students held out from all tuning, such as
catching at least 94% of emails that need a reply.

## Impact and what we learned

We tested on generated data, not real inboxes: twelve fictional students and about 950 emails with
known labels. On the two held-out students, the classifier gets every label right and catches 49 of
51 emails that need a reply. In 16 drafting scenarios, all 29 times Fixture offered or accepted
passed an independent re-check, as did all six meetings the tracker proposed.

The biggest lesson was where to put trust. A language model reads a messy thread and writes a
friendly reply well, but it can't be trusted to calculate free time. So we kept its job narrow
(read, label, choose among options we computed) and made every claim it produces checkable in code.
When a check fails, Fixture does less, never something unchecked. Writing the rules down helped too:
on held-out emails, a plain prompt flagged 8 as needing a reply when they didn't; ours flagged one.

Fixture also never saves or logs your email text, and **Delete my data** erases everything it stored
and revokes its access.

## Try it

Visit [34-107-217-80.sslip.io](https://34-107-217-80.sslip.io). **How it works** and **Privacy**
need no sign-in; to use Fixture on your own calendar, sign in with Google. As this class project
isn't verified, Google shows a warning and limits sign-ins. The showcase's no-sign-in demo is
retired, so the screenshots show a made-up student.
