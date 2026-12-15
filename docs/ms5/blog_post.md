# Fixture: a scheduling assistant you can trust with your calendar

*Dylan Tellado and Will Sherwood · Harvard AC215, Fall 2026*

## The problem

If you've recruited for a job or an internship, you know the thread. A recruiter offers three times
and two of them clash with class. You propose others, they come back with new ones, someone's
assistant joins, and the time moves again. Recruiting with several firms means a dozen such threads
at once, and one slip, a double booking or a forgotten reply, costs more than the typing it saved.

AI assistants can already write a polite reply. What they haven't earned is the trust to act for
you. A language model that *usually* respects your calendar will, sooner or later, offer the hour of
your midterm. For a scheduling assistant, "usually" isn't good enough.

## Our solution

Fixture handles the back-and-forth of scheduling emails up to a confirmed meeting. Sign in with
Google and it labels your newest emails (a new request, proposed times, an acceptance, a reschedule,
or nothing to do). It drafts replies that offer only times when you're actually free, follows each
thread to see whose turn it is, and when both sides agree, offers to put the meeting on your
calendar.

Two promises shape everything else. **Fixture never sends email:** its replies wait in your Gmail
drafts until you press Send. **Fixture never breaks your rules:** your hours for each weekday, the
buffer between meetings, the notice you need, and the events that can never move. Ordinary code
checks those rules, not the model.

![Fixture's services: the web app, the classifier, drafter, tracker and chat, and Gmail and Calendar](img/solution_architecture.png)

## How it works

Gemini, Google's language model, does the reading; code checks what it says. A classifier labels
each email in the context of its thread, following a written labeling guide. A drafter asks Gemini
to write the reply, but the model never makes up a time. Code works out your free slots from your
calendar and your rules, Gemini can only choose among them, and a checker compares every date and
time in the finished text with those slots. If anything doesn't match, the drafter tries once more,
and then gives up rather than show an unchecked draft. A meeting goes on your calendar only after
you click "Add to my calendar" and a final check against fresh calendar data passes. The chat page
works the same way: an answer whose dates its tools didn't return is rejected.

![What happens when a scheduling email arrives: classify, draft, check, save to Gmail drafts](img/live_email_flow.png)

To avoid testing on anyone's real inbox, we generated a fictional corpus: twelve students and about
950 emails, each written from a scenario whose correct label we decided first. Two students are held
out and never used for tuning. They are the exam the classifier must pass.

For the final milestone we moved Fixture to Kubernetes on Google Cloud: seven services, each in its
own container, behind one secure web address. The services that call Gemini get a Google identity
from the cluster itself, so there are no keys to leak, and the busiest ones add copies when traffic
rises.

![Fixture on Google Kubernetes Engine: one HTTPS entry point, seven services, Workload Identity for Vertex AI](img/deployment_gke.png)

Every change runs a linter, each project's unit tests (covering at least 70% of the code) and
integration tests against the full stack. A merge to the main branch deploys itself. A change to the
classifier or its data also starts a pipeline that scores the new classifier on the held-out
students. It ships only if it labels at least 95% of scheduling emails correctly, leaves at least
90% of "hard negatives" (sales pitches that mention times) alone, stays accurate on rare labels, and
catches at least 94% of emails that need a reply. Today's classifier gets every held-out label right
and catches 96% of those emails.

![CI/CD and the ML gate: tests, deploy on merge, and a pipeline that redeploys the classifier only when it passes](img/cicd_ml_gate.png)

## Impact and what we learned

In our test suites, the checks held. Across 16 fictional drafting scenarios, every one of the 30
times Fixture offered passed an independent re-check against that calendar, and so did all six
meetings the tracker proposed.

The biggest lesson was where to put trust. A language model is very good at reading a messy thread
and writing a friendly reply, but it is not a reliable calculator of free time. So we kept its job
narrow (read, label, choose among options we computed) and made every claim it produces checkable in
code. When a check fails, Fixture does less, never something unchecked. Writing the rules down paid
off too: on the held-out students, a plain prompt flagged 8 emails as needing a reply when they
didn't, and our rules-based prompt flagged one.

Fixture is a course project: only listed test users can sign in with Google, and generated emails
are tidier than real ones. At our showcase, visitors tried a demo chat over fictional mailboxes;
since then the app only works on your own account. Sign in, ask "When am I free on Thursday
afternoon?" and every date and time in the answer is checked against your calendar and emails before
you see it.
