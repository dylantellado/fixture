# Fixture: 6-minute video script

Two speakers (Dylan and Will; swap parts as you like). Times are from the start of the video. The
narration is about 650 words, roughly 4½ minutes at a calm pace, which leaves about 1½ minutes
for clicks and page loads in the demo.

## Before recording

- The cluster is up and `deploy/smoke_test.sh https://<host>` passes (certificate Active, demo index
  built). Have the live URL and `docs/ms5/qr.png` ready.
- Sign in as a test user who granted **Allow Gmail drafts** and **Allow calendar events**. Use
  an inbox with only your own and your teammate's test emails, and close every other tab. **Never
  show someone else's real email**; blur anything that slips in.
- About 10 minutes before recording, have the teammate send a new email proposing three times next
  week, e.g. *"Coffee next week? I could do Tue 2 PM, Wed 11 AM or Thu 4 PM."* Leave a second
  thread where both sides already agreed on a time (for the Review step).
- Have these open in tabs: a green GitHub Actions run on `main` with the `deploy` job, the Vertex
  AI pipeline run with its `validate` step passed, a terminal with `kubectl -n fixture get pods`,
  and `docs/ms5/img/` (the diagrams).

## Script

### 0:00–0:40 · The problem (Dylan)

| On screen | Narration |
|---|---|
| Title card: "Fixture: a scheduling assistant you can trust". Then a long scheduling thread (fake), scrolling. | "If you've recruited for an internship, you know this thread. A recruiter offers three times, two clash with class, you counter, they move it, someone's assistant joins. Students recruiting with several firms juggle a dozen of these at once." |
| Highlight a fictional double booking in a calendar. | "AI can already write a polite reply. But an assistant that *usually* respects your calendar will eventually book over your midterm. For scheduling, usually isn't good enough. Trust is the whole product." |

### 0:40–1:20 · The solution (Will)

| On screen | Narration |
|---|---|
| The dashboard (signed in): labeled emails, "Needs response" badges. | "Fixture reads your scheduling emails, labels them, drafts replies that offer only times you're free, follows each thread, and when both sides agree, offers to add the meeting to your calendar." |
| The Settings page: days and hours, buffers, event tiers. | "Two promises. Fixture never sends email: replies wait in your Gmail drafts. And it never breaks your rules: your hours, buffers, notice, and the events that can't move. Code enforces those rules, not the model." |

### 1:20–2:30 · Architecture (Dylan)

| On screen | Narration |
|---|---|
| `img/solution_architecture.png` | "The web app talks to four services. A classifier labels each email with Gemini. A drafter writes the reply. A tracker follows threads. A chat service answers questions. Gemini reads and writes, and code checks." |
| `img/live_email_flow.png` | "For a draft, code computes your free slots from Calendar and your rules. Gemini can only pick among them, and a checker reads every date and time in the text. One failure means one retry, then no draft at all." |
| `img/deployment_gke.png` | "For this milestone everything runs on Kubernetes on Google Cloud: seven services behind one HTTPS address. Services that call Gemini get their identity through Workload Identity, so there are no keys in the cluster." |
| `img/cicd_ml_gate.png` | "Every pull request runs lint, unit tests with a 70% coverage floor, and integration tests against the whole stack. A merge to main deploys. A classifier change also runs a Vertex AI pipeline that only redeploys if the held-out scores clear our thresholds." |

### 2:30–4:45 · Live demo (Will drives, Dylan narrates)

| Time | On screen | Narration |
|---|---|---|
| 2:30 | Phone scans the QR code; the live URL opens on the sign-in page. Click **Ask the chat about a demo mailbox**. | "This is the deployed app. Showcase visitors aren't Google test users, so they start in demo mode on fake mailboxes." |
| 2:45 | Chat, **Demo mailbox** `user_01`. Ask *"When is my Larkmoor superday?"*, then *"Who wants to reschedule?"* | "The chat searches only this mailbox. Every answer lists its sources, and **✓ Checked** means every date and time in it was found in those emails, checked in code." |
| 3:15 | Back to the signed-in dashboard. Point at the teammate's new email: label `proposed_times`, **Needs response**. | "Now a real test account. Will just emailed me three times for coffee. The classifier labeled it and flagged that it needs a reply." |
| 3:30 | Click **Draft reply in Gmail**. The draft tab works, then Gmail opens with the draft. | "Fixture computed my free times, Gemini wrote the reply, the checker verified each time, and it's in my Gmail drafts. It didn't send anything. I read it and press Send myself." |
| 3:55 | Dashboard: **Gmail drafts**, **Fixture activity**, **Needs your attention**. | "With drafts allowed, this happens on its own every few minutes. Anything it can't handle safely lands here, with the reason." |
| 4:05 | **Scheduling threads** card: the agreed thread. Click **Review and add to calendar**, then **Add to my calendar**. Show the event in Google Calendar. | "Here both sides agreed on a time. Review runs one last check with fresh calendar data. Then one click adds it: no guests, no invitations sent." |
| 4:25 | Terminal: `kubectl -n fixture get pods`, then `kubectl -n fixture get hpa`. Cut to the green Actions run and the Vertex pipeline graph with its `validate` and `deploy-classifier` steps. | "Behind it: the pods on GKE, autoscalers on the api and chat, the deploy job from our last merge, and the pipeline where the gate decided whether the classifier ships." |

### 4:45–5:40 · Challenges and fixes (Dylan, then Will)

| On screen | Narration |
|---|---|
| A scenario's checks in `docs/evidence/ms3/draft_scenarios.md` (every offered time re-checked). | "Challenge one: models get times wrong. They shift a day, mix up time zones, or offer a busy hour. Our fix was to never let the model invent a time, and to check every date and time in the text in code." |
| `docs/data/labeling_rules.md`, then the W&B runs table. | "Challenge two: sales emails and event announcements full of dates look like meeting requests. We wrote labeling rules into the prompt. On our held-out users, false alarms dropped from 8 to 1." |
| `docs/data/corpus_notes.md` | "Challenge three: we couldn't build on real inboxes. So we generated a fictional corpus of twelve students, with the right answer decided before the text was written, and held two students out as the exam." |
| `docs/ml_workflow.md` thresholds table. | "Challenge four: a retrained model can quietly get worse. Now the pipeline scores it on those held-out students, and it only deploys if scheduling recall, hard negatives, macro F1 and reply recall all clear their thresholds." |

### 5:40–6:00 · Close (Will)

| On screen | Narration |
|---|---|
| The QR code and the live URL. Then the team names. | "Fixture: autonomous where it's safe, checked in code everywhere else. Scan the code to try the demo chat. Thanks for watching." |

## After recording

Check the video for anything private (inbox rows, other calendars, email addresses), then add its
link to the README's MS5 section.
