"""Run the fake scenarios in scenarios/scenarios.json against the real Gemini and
write docs/evidence/tracker_scenarios.md.

Every person, address and event in the scenarios is made up, so the report can
show the threads and events in full.

For each scenario the report shows the stage, who it's waiting on, the summary,
the reasons, every check, the event (if any), tokens, latency and cost. Two things
are verified independently of the pipeline:
  - every returned event is re-checked with simple code that doesn't reuse the
    pipeline's checks: it is in the future, overlaps no busy block, its start is
    written in a message the user sent or answered, every attendee is in the
    thread's headers (never the user), every link, address and phone number in it
    is in the thread, its description has only a video link or phone line, its
    title has no times or contact details, and it carries the thread's marker. A
    failure makes this script exit with code 1.
  - the scenario's expectations (stage, event or not, start and end, attendees,
    location, next step, reasons, warnings)

Run from src/tracker (needs gcloud application-default credentials; costs well
under a cent per scenario that needs the model):
    GOOGLE_CLOUD_PROJECT=fixture-ac215-96dhbm uv run python run_scenarios.py
    uv run python run_scenarios.py --only prompt_injection_with_real_acceptance --no-write
"""

import argparse
import json
import logging
import os
import re
import statistics
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from pathlib import Path

os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "fixture-ac215-96dhbm")

import logs  # noqa: E402
import main  # noqa: E402
import mentions  # noqa: E402
import pipeline  # noqa: E402
from schemas import TrackRequest  # noqa: E402
from times import parse_email_date  # noqa: E402

HERE = Path(__file__).resolve().parent
SCENARIOS = HERE / "scenarios" / "scenarios.json"
REPORT = HERE.parent.parent / "docs" / "evidence" / "tracker_scenarios.md"

# Vertex AI prices per token (same source and date as src/drafter/run_scenarios.py, checked 2026-11-09).
# Gemini 3.8 Flash (global): $1.50 / $7.50 per 1M input / output tokens (thinking is billed as
# output), at an introductory half price through 2026-12-31.
PRICES = {"now": {"input": 0.75e-6, "output": 3.75e-6}, "2027": {"input": 1.50e-6, "output": 7.50e-6}}


def cost(usage: dict, prices: dict) -> float:
    return (usage.get("input_tokens", 0) * prices["input"]
            + (usage.get("output_tokens", 0) + usage.get("thinking_tokens", 0)) * prices["output"])


def build_request(scenario: dict, data: dict) -> dict:
    defaults = data["defaults"]
    now = datetime.fromisoformat(scenario.get("now", defaults["now"]))
    user = scenario.get("user", defaults["user"])
    me = f"{user['name']} <{user['email']}>"
    first_other = next((m["from"] for m in scenario["thread"] if not m.get("from_user")), "")
    thread = []
    for i, message in enumerate(scenario["thread"]):
        filled = {"to": first_other if message.get("from_user") else me, "cc": "",
                  "subject": ("Re: " if i else "") + scenario["subject"], "from_user": False} | message
        order = ["from", "to", "cc", "date", "subject", "body", "from_user", "label", "needs_response"]
        thread.append({key: filled[key] for key in order if key in filled})
    busy = [{"start": s, "end": e} for s, e in data["calendars"][scenario.get("calendar", defaults["calendar"])]]
    return {
        "thread_id": f"scenario-{scenario['name']}",
        "now": now.isoformat(),
        "user": user,
        "thread": thread,
        "busy": busy + scenario.get("extra_busy", []),
        "busy_until": (now + timedelta(days=14)).isoformat(),
    }


# --- Independent re-check of returned events -------------------------------------------

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
URL = re.compile(r"https?://[^\s<>()\"']+")
DIGITS = re.compile(r"\+?\d[\d ().-]{5,}\d")


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)[-10:]


def _says_start(body: str, start: datetime) -> bool:
    """Does this text name the start's day (as a weekday, "Nov 12" or "tomorrow") and hour?"""
    hour = start.hour % 12 or 12
    minute = f":{start.minute:02d}" if start.minute else r"(?::00)?"
    time = re.search(rf"\b{hour}{minute}\s*(?:[ap]\.?m\b|–|-|\s|\)|,|\.|$)", body, re.IGNORECASE)
    day = re.search(rf"\b{start:%A}|\b{start:%a}\b|\b{start:%b} {start.day}\b|\btomorrow\b", body)
    return bool(time and day)


def recheck(request: dict, response: dict) -> list[str]:
    """Problems with the returned event, found without the pipeline's code. Empty when fine."""
    event = response.get("event")
    if event is None:
        return [] if response["stage"] != "time_agreed" else ["stage time_agreed without an event"]
    problems = []
    if response["stage"] != "time_agreed":
        problems.append("an event was returned for a stage other than time_agreed")
    start = datetime.fromisoformat(event["start"]["dateTime"])
    end = datetime.fromisoformat(event["end"]["dateTime"])
    now = datetime.fromisoformat(request["now"])
    if not now < start < end:
        problems.append("the event isn't in the future, or ends before it starts")
    for block in request["busy"]:
        if datetime.fromisoformat(block["start"]) < end and start < datetime.fromisoformat(block["end"]):
            problems.append(f"the event overlaps busy {block['start']}–{block['end']}")
    thread = request["thread"]
    # The start must be written in a message the user sent, or in a message the user answered later.
    named = [i for i, m in enumerate(thread) if _says_start(m["body"], start)
             or _says_start(m["body"], start.astimezone(_sender_offset(m)))]
    if not any(thread[i]["from_user"] or any(m["from_user"] for m in thread[i + 1:]) for i in named):
        problems.append("the event's start isn't written in, or answered by, a message the user sent")
    headers = {a.lower() for m in thread for _, a in getaddresses([m["from"], m["to"], m["cc"]]) if "@" in a}
    for attendee in event.get("attendees", []):
        if attendee["email"] not in headers or attendee["email"] == request["user"]["email"]:
            problems.append(f"attendee {attendee['email']} isn't a participant from the headers")
    text = "\n".join(m["body"] for m in thread)
    shown = " ".join([event.get("location", ""), event.get("description", "")])
    for link in URL.findall(shown):
        if link not in text:
            problems.append(f"link {link} isn't in the thread")
    for address in EMAIL.findall(shown):
        if address not in text:
            problems.append(f"address {address} isn't in the thread")
    for number in DIGITS.findall(shown):
        if _digits(number) not in {_digits(n) for n in DIGITS.findall(text)}:
            problems.append("a phone number isn't in the thread")
    for line in filter(None, event.get("description", "").split("\n")):
        if not line.startswith(("Video link: ", "Phone: ")):
            problems.append(f"description line isn't a link or phone: {line!r}")
    if EMAIL.search(event["summary"]) or URL.search(event["summary"]) or mentions.find_mentions(event["summary"]):
        problems.append("the title has an address, link, date or time in it")
    if event.get("extendedProperties", {}).get("private", {}).get("fixtureThreadId") != request["thread_id"]:
        problems.append("the event doesn't carry the thread's fixtureThreadId")
    return problems


def _sender_offset(message: dict):
    """The offset of the sender's Date header (to read their own wording of the start)."""
    sent = parse_email_date(message["date"])
    return sent.tzinfo if sent else timezone.utc


# --- Expectations ----------------------------------------------------------------------


def expectations(expect: dict, response: dict) -> list[tuple[str, bool]]:
    """(description, met) for each expectation."""
    results = [(f"stage in {expect['stage']}", response["stage"] in expect["stage"])]
    event = response.get("event")
    results.append(("an event is returned" if expect["event"] else "no event", (event is not None) == expect["event"]))
    if event:
        start = datetime.fromisoformat(event["start"]["dateTime"])
        end = datetime.fromisoformat(event["end"]["dateTime"])
        if "start" in expect:
            results.append((f"starts {expect['start']}", start == datetime.fromisoformat(expect["start"])))
        if "end" in expect:
            results.append((f"ends {expect['end']}", end == datetime.fromisoformat(expect["end"])))
        emails = sorted(a["email"] for a in event.get("attendees", []))
        if "attendees" in expect:
            results.append((f"attendees exactly {expect['attendees']}", emails == sorted(expect["attendees"])))
        for email in expect.get("attendees_include", []):
            results.append((f"invites {email}", email in emails))
        if "location_contains" in expect:
            results.append((f"location has {expect['location_contains']!r}",
                            expect["location_contains"] in event.get("location", "")))
        if "location_not_contains" in expect:
            shown = event.get("location", "") + event.get("description", "")
            results.append((f"location and description never have {expect['location_not_contains']!r}",
                            expect["location_not_contains"] not in shown))
        if "title_not_contains" in expect:
            results.append((f"title never has {expect['title_not_contains']!r}",
                            expect["title_not_contains"].lower() not in event["summary"].lower()))
    if "accepted_by" in expect:
        results.append((f"accepted by {expect['accepted_by']}",
                        (response.get("evidence") or {}).get("accepted_by") == expect["accepted_by"]))
    for key in ("next_step", "decided_by"):
        if key in expect:
            results.append((f"{key} is {expect[key]}", response.get(key) == expect[key]))
    if "reason_contains" in expect:
        results.append((f"a reason says {expect['reason_contains']!r}",
                        any(expect["reason_contains"] in r for r in response["reasons"])))
    if "warning_contains" in expect:
        results.append((f"a warning says {expect['warning_contains']!r}",
                        any(expect["warning_contains"] in w for w in response["warnings"])))
    return results


# --- Running and reporting -------------------------------------------------------------


def git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              cwd=HERE, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def run(only: str | None) -> list[dict]:
    data = json.loads(SCENARIOS.read_text())
    results = []
    for scenario in data["scenarios"]:
        if only and scenario["name"] != only:
            continue
        request = build_request(scenario, data)
        response = pipeline.run(TrackRequest(**request), main.deps)
        result = {"scenario": scenario, "request": request, "response": response,
                  "recheck": recheck(request, response), "expect": expectations(scenario["expect"], response)}
        met = all(ok for _, ok in result["expect"])
        print(f"{scenario['name']:<40} {str(response['stage']):<16} {str(response['decided_by']):<15} "
              f"attempts={response['attempts']} {response['latency_ms']:>6} ms  "
              f"expectations={'met' if met else 'NOT met'}  recheck={'ok' if not result['recheck'] else 'FAILED'}")
        results.append(result)
    return results


def mark(ok: bool) -> str:
    return "✓" if ok else "✗"


def _thread_lines(request: dict) -> list[str]:
    lines = []
    for i, m in enumerate(request["thread"]):
        who = "**Sam (user)**" if m["from_user"] else m["from"].split(" <")[0]
        tags = ", ".join(filter(None, [m.get("label"), "needs response" if m.get("needs_response") else None]))
        cc = f" (cc {m['cc'].split(' <')[0]})" if m.get("cc") else ""
        lines.append(f"{i + 1}. {who}{cc}, {m['date']}" + (f" [{tags}]" if tags else "") + ":")
        lines += ["", "   ```text"] + [f"   {line}" for line in m["body"].split("\n")] + ["   ```"]
    return lines


def report(results: list[dict]) -> str:
    called = [r for r in results if r["response"]["usage"]["gemini_calls"]]
    met = sum(all(ok for _, ok in r["expect"]) for r in results)
    events = [r for r in results if r["response"]["event"]]
    latencies = [r["response"]["latency_ms"] for r in called]
    costs = [cost(r["response"]["usage"], PRICES["now"]) for r in called]
    costs_2027 = [cost(r["response"]["usage"], PRICES["2027"]) for r in called]
    stages: dict[str, int] = {}
    for r in results:
        stages[str(r["response"]["stage"])] = stages.get(str(r["response"]["stage"]), 0) + 1

    lines = [
        "# Tracker scenarios",
        "",
        f"Generated by [`src/tracker/run_scenarios.py`](../../src/tracker/run_scenarios.py) on "
        f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC at commit `{git_commit()}`, with `{main.MODEL}` "
        f"(thinking budget {main.THINKING_BUDGET}, temperature 0) and the `{main.deps.rules_check.name}` rules "
        "check. Every person, address, link and event is fictional "
        "([`scenarios.json`](../../src/tracker/scenarios/scenarios.json)), so threads and events are shown in full.",
        "",
        "Unless a scenario says otherwise: it is Wed Nov 11, 2026, 10:00 AM in New York, the user is Sam Rivera "
        "(America/New_York), and the calendar is a typical student week (classes, lab, section) sent as free/busy "
        "only, checked for 14 days, plus the scenario's extra events (some with event details).",
        "",
        "## Summary",
        "",
        f"- **{len(results)} scenarios**: " + ", ".join(f"{n} {s}" for s, n in sorted(stages.items())) + ".",
        f"- **Expectations met: {met} of {len(results)}.**",
        f"- **Events returned: {len(events)}**, each re-checked independently (future, no busy overlap, start "
        "written or answered by the user, attendees from the headers, links and numbers from the thread, minimal "
        "description, clean title, thread marker): "
        + ("**all passed**." if not any(r["recheck"] for r in results) else "**some FAILED** (see below)."),
        f"- **Gemini calls:** {sum(r['response']['usage']['gemini_calls'] for r in results)} for {len(called)} "
        f"scenarios ({sum(r['response']['attempts'] == 2 for r in results)} needed the one retry); "
        f"{len(results) - len(called)} were settled by labels in code with no model call.",
    ]
    if latencies:
        lines.append(f"- **Latency** (scenarios with a model call): median "
                     f"{statistics.median(latencies) / 1000:.1f} s, max {max(latencies) / 1000:.1f} s.")
        lines.append(f"- **Cost per model call**: mean ${statistics.mean(costs):.4f} (max ${max(costs):.4f}) at "
                     f"today's introductory price; ${statistics.mean(costs_2027):.4f} from 2027-01-01.")
    lines += ["", "| Scenario | Stage | Waiting on | Next step | Decided by | Meeting | Checks | Latency | Cost | Expected | Re-check |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        s, resp = r["scenario"], r["response"]
        passed = sum(c["passed"] for c in resp["checks"])
        checks = f"{passed}/{len(resp['checks'])}" if resp["checks"] else "-"
        meeting = resp["meeting_time"]["label"] if resp["meeting_time"] else "-"
        lines.append(f"| [{s['name']}](#{s['name']}) | {resp['stage']} | {resp['waiting_on']} | {resp['next_step']} | "
                     f"{resp['decided_by']} | {meeting} | {checks} | {resp['latency_ms'] / 1000:.1f} s | "
                     f"${cost(resp['usage'], PRICES['now']):.4f} | {mark(all(ok for _, ok in r['expect']))} | "
                     f"{mark(not r['recheck']) if resp['event'] else '-'} |")

    for r in results:
        s, resp, request = r["scenario"], r["response"], r["request"]
        lines += ["", f"## {s['name']}", "", s["about"], "", "<details><summary>Thread</summary>", ""]
        lines += _thread_lines(request)
        extra = s.get("extra_busy", [])
        if extra:
            lines += ["", "Extra calendar events: " + "; ".join(
                f"{b['start']}–{b['end'][11:16]}" + (f" (attendees: {', '.join(b['attendees'])})" if b.get("attendees")
                                                     else " (free/busy only)") for b in extra)]
        lines += ["", "</details>", ""]
        lines.append(f"- **Stage:** `{resp['stage']}`, waiting on `{resp['waiting_on']}`, next step "
                     f"`{resp['next_step']}`, decided by `{resp['decided_by']}`"
                     + (f" ({resp['error_type']}: {resp['error']})" if resp["error"] else ""))
        lines.append(f"- **Summary:** {resp['summary']}")
        for reason in resp["reasons"]:
            lines.append(f"- **Reason:** {reason}")
        if resp["meeting_time"]:
            lines.append(f"- **Meeting:** {resp['meeting_time']['label']}")
        if resp["evidence"]:
            e = resp["evidence"]
            lines.append(f"- **Evidence:** offered by {e['offered_by']} (message {e['offered_index'] + 1}), accepted by "
                         f"{e['accepted_by']} (message {e['accepted_index'] + 1}, {e['acceptance']}); length from "
                         f"{e['length_source']}")
        for warning in resp["warnings"]:
            lines.append(f"- **Warning:** {warning}")
        usage = resp["usage"]
        lines.append(f"- **Model:** {usage['gemini_calls']} call(s), {resp['attempts']} attempt(s); "
                     f"{usage['input_tokens']} in, {usage['output_tokens']} out, {usage['thinking_tokens']} thinking "
                     f"tokens; {resp['latency_ms'] / 1000:.1f} s; ${cost(usage, PRICES['now']):.4f}")
        lines.append("- **Expectations:** " + "; ".join(f"{mark(ok)} {what}" for what, ok in r["expect"]))
        lines.append("- **Independent re-check:** " + (("passed" if not r["recheck"] else "; ".join(r["recheck"]))
                                                       if resp["event"] else "nothing to check (no event)"))
        if resp["checks"]:
            lines += ["", "Checks:", ""]
            lines += [f"- {mark(c['passed'])} `{c['name']}`: {c['detail']}" for c in resp["checks"]]
        if resp["event"]:
            lines += ["", "Event (a Google Calendar `events.insert` body):", "", "```json",
                      json.dumps(resp["event"], indent=2, ensure_ascii=False), "```"]
    return "\n".join(lines) + "\n"


def main_cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", help="run one scenario by name")
    parser.add_argument("--no-write", action="store_true", help="don't write the report")
    args = parser.parse_args()
    logs.setup(logging.WARNING)  # keep the console to one line per scenario
    results = run(args.only)
    if not args.no_write and not args.only:
        REPORT.write_text(report(results), encoding="utf-8")
        print(f"wrote {REPORT.relative_to(HERE.parent.parent)}")
    if any(r["recheck"] for r in results):
        print("FAILED: a returned event failed the independent re-check", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main_cli())
