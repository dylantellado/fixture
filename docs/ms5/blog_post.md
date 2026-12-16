# Fixture: a scheduling assistant you can trust with your calendar

*Dylan Tellado and Will Sherwood · Harvard AC215, Fall 2026*

**Live app:** [34-107-217-80.sslip.io](https://34-107-217-80.sslip.io)

## The problem

If you've recruited for a job or an internship or tried to set up a meeting with a professor, the following experience might be familiar to you: An assistant offers three times
and two of them overlap with class. You propose others, they reply with new ones, then something comes up, and the time moves again. Being a full-time student while looking for a job means you're juggling multiple of these threads at once, and you know you have to be on your toes if you want to stay in the game.

AI assistants can already generate a polite reply. What they haven't earned is the trust to act totally on your behalf or manage these threads actively. A language model that *usually* respects your calendar will, sooner or later, offer a time that actually doesn't work. For a scheduling assistant, "usually" isn't good enough.

## What Fixture does

Fixture handles the back-and-forth of scheduling emails, from the first reply to a meeting on your
calendar. Sign in with Google and tell it what hours you want open and which events can never be move (like a recital or practice). The dashboard presents two lists: **Needs you**, emails awaiting your reply, each with a reason and a button that drafts one; and **Scheduling threads**, where each conversation stands (waiting on you, waiting on them, stalled, or a time agreed). Upcoming events and Fixture's activity are also included.

![The Fixture dashboard for a made-up student](img/blog_dashboard.png)

*The dashboard for a made-up student. Two emails need a reply (Fixture has already drafted one), a
coffee chat with an agreed time is ready to approve, and the week's events are on the right.*

With your permission, Fixture checks your inbox every three minutes and drafts a reply in Gmail for
each new email that needs one. Once both sides agree on a time, you review the meeting and click
"Add to my calendar". **Ask Fixture** opens a chat about your schedule.

We have two rules to prevent anything from ever going wrong. **Fixture never sends email:** you press Send. **Fixture never breaks
your rules:** your hours, buffers, notice, and the events that shouldn't be moved.

![Fixture's settings page](img/blog_settings.png)

*Settings: hours for each weekday, buffer and notice, and three tiers for the events already on the
calendar (here exams, interviews and lectures are Fixed). Delete my data is at the bottom.*

## How it works: Gemini proposes, code checks

Gemini, Google's AI language model, reads and drafts. Ordinary code, which behaves deterministically, checks its work.

![What happens when a scheduling email arrives](img/live_email_flow.png)

*What happens to a new email. The web app reads your inbox and calendar; the classifier labels the
email; the drafter returns a checked reply (or the reason it couldn't), which goes to Gmail drafts;
the tracker follows the thread. Nothing reaches your calendar until you approve it.*

A *classifier* has Gemini label each email, for example "proposed times" or "nothing to do". For a reply, the *drafter* checks for your free slots using code; Gemini may only choose from them, and a another verifier compares every date and time in the text with them. If there's ever a mismatch, the drafter is allowed to try once more, then give up instead of presenting an unchecked draft. Answers using the LLM chat functionality (described below) get the same treatment: one whose dates and times all match what Fixture looked up earns a ✓ Checked badge.

![A checked answer in Ask Fixture](img/blog_chat.png)

*Ask Fixture, with the same made-up account. Every date and time in the answer was found in the
calendar Fixture looked up, so it is marked ✓ Checked.*

Fixture is read-only by default; writing Gmail drafts and adding approved meetings are optional
permissions. Before adding a meeting it checks your calendar again, invites no one, and never moves
or deletes events. We literally have a test fail the build if any code calls Gmail's send function.

## Deploying it

Fixture runs on Google Cloud with Kubernetes, software that keeps its seven small services running
and restarts any that fail. Those that call Gemini get their identity from the cloud, so there are
no secret keys to leak.

![Fixture's services: the web app, the classifier, drafter, tracker and chat, and Gmail and Calendar](img/solution_architecture.png)

*Fixture's parts. Only the web app talks to your Google account; the services behind it call Gemini.
The api and chromadb boxes serve an older search feature that the web app no longer uses.*

Every change is tested automatically with CI/CD: style rules, unit tests covering at least 70% of the code, and tests of the whole running app. Merging to the main branch deploys the new version. A new classifier ships only if it passes every threshold on two fictional students held out from all tuning, such as catching at least 94% of emails that need a reply.

## Impact and what we learned

We tested on generated data, not real inboxes: twelve fictional students and about 950 emails with
known labels. On the two held-out students, the classifier gets every label right and catches 49 of
51 emails that need a reply. Users can go through their email and see what certain emails were classified. In 16 drafting scenarios, all 29 times Fixture offered or accepted
passed an independent re-check, as did all six meetings the tracker proposed.

The biggest lesson was how to responsibly use a stateless LLM. A language model reads a messy thread and writes a friendly reply well, but it can't be trusted to calculate free time. So we kept its job narrow (read, label, choose among options we computed) and made every claim it produces checkable in code. Writing the rules themselves helped better harness the model: on held-out emails, a plain prompt flagged 8 as needing a reply when they didn't; ours flagged one.

## Privacy

Fixture also never saves or logs your email text, and **Delete my data** erases everything it stored
and revokes its access.

## Try it

Visit [34-107-217-80.sslip.io](https://34-107-217-80.sslip.io). **How it works** and **Privacy**
need no sign-in; to use Fixture on your own calendar, sign in with Google. As this class project
isn't verified, Google shows a warning and limits sign-ins. The showcase's no-sign-in demo is
retired, so the screenshots show a made-up student.
