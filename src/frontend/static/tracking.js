// "Scheduling threads" on the dashboard.
//
// "Details" (or "Review and add to calendar") asks the web app (POST /api/tracking/review)
// to track the thread again with fresh Gmail and Calendar data, and becomes "Hide". The panel
// shows where the thread stands, why, a link to Fixture's reply when it's waiting in Gmail
// drafts, and the tracker's checks (folded into one line when they all pass; "Check again"
// reviews once more). When both sides agreed on a time, it shows the event exactly as Fixture
// would add it (no guests: no one is invited or notified) and an "Add to my calendar" button. A time that breaks the user's notice or how-far-ahead rule
// needs a ticked box first. Adding it (POST /api/tracking/approve) is the only way Fixture
// writes to a calendar, and the web app checks the thread once more before it does.
//
// Everything is built with textContent, never innerHTML, so email text can't add markup.
(() => {
  // Plain-English names for the tracker's checks (src/tracker/agreement.py, booking.py).
  const CHECK_NAMES = {
    time_offered: "The time was offered in the thread",
    acceptance_identifies_time: "The reply picks exactly that time",
    nothing_changed_after: "Nothing changed it afterwards",
    in_the_future: "It's still ahead",
    not_on_calendar_yet: "It isn't on your calendar yet",
    no_clash: "It overlaps nothing on your calendar",
    no_other_event_for_thread: "No other Fixture event for this thread",
    calendar_checked_that_far: "Your calendar was read that far ahead",
    user_rules: "It follows your rules",
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(label, className, onClick) {
    const node = el("button", className, label);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
  }

  function list(items, className) {
    const ul = el("ul", className);
    items.forEach((item) => ul.append(typeof item === "string" ? el("li", "", item) : item));
    return ul;
  }

  function section(title, ...children) {
    const box = el("div", "draft-section");
    box.append(el("h4", "", title), ...children);
    return box;
  }

  function loading(text) {
    const box = el("div", "draft-loading");
    box.setAttribute("role", "status");
    box.append(el("span", "spinner"), el("span", "", text));
    return box;
  }

  function checksList(checks) {
    return list(checks.map((c) => {
      const li = el("li", c.passed ? "check-ok" : "check-fail");
      li.append(el("span", "check-mark", c.passed ? "✓" : "✗"), el("span", "", CHECK_NAMES[c.name] || c.name));
      li.title = c.detail;
      if (!c.passed) li.append(el("span", "check-detail", c.detail));
      return li;
    }), "check-list");
  }

  // "✓ 9 checks passed", which opens to the list; failed checks are listed open.
  function checksFold(checks) {
    const failed = checks.filter((c) => !c.passed).length;
    const fold = el("details", failed ? "checks-fold has-failed" : "checks-fold");
    fold.open = failed > 0;
    const n = checks.length;
    fold.append(el("summary", "", failed ? `✗ ${failed} of ${n} checks failed` : `✓ ${n === 1 ? "1 check" : `${n} checks`} passed`),
      checksList(checks));
    return fold;
  }

  function link(text, href) {
    const a = el("a", "link", text);
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener";
    return a;
  }

  async function post(url, body) {
    try {
      const response = await fetch(url, {
        method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      return response.ok ? {ok: true, data} : {ok: false, data: {error: data.error || `Request failed (${response.status}).`, code: data.code}};
    } catch {
      return {ok: false, data: {error: "Couldn't reach Fixture. Check that the web app is running, then try again."}};
    }
  }

  // The event as it would be added, with the approve button (or why it can't be added).
  function eventSection(box, data) {
    const ev = data.event;
    const details = el("div", "event-preview");
    details.append(el("strong", "", ev.title), el("p", "", ev.when));
    if (ev.location) details.append(el("p", "muted", `Where: ${ev.location}`));
    if (ev.with.length) details.append(el("p", "muted", `With: ${ev.with.join(", ")}`));
    ev.details.forEach((line) => details.append(el("p", "muted", line)));
    // Said once: the event goes on the user's calendar only.
    details.append(el("p", "move-note", "Only on your calendar: no one is invited or notified."));

    const actions = el("div", "draft-actions");
    if (!data.can_book) {
      const allow = el("a", "btn-primary btn-small", "Allow calendar events");
      allow.href = "/auth/login";
      actions.append(allow, el("span", "muted", "Fixture needs the calendar permission to add it."));
      return section("Event to add", details, actions);
    }
    let confirm = null;
    const extra = [];
    if (data.rules_warnings.length) {
      extra.push(list(data.rules_warnings, "draft-warnings"));
      const label = el("label", "confirm-rules");
      confirm = el("input");
      confirm.type = "checkbox";
      label.append(confirm, el("span", "", " Add it anyway: both sides already agreed to this time."));
      extra.push(label);
    }
    const status = el("span", "copy-status");
    status.setAttribute("aria-live", "polite");
    const add = button("Add to my calendar", "btn-primary btn-small", () => approve(box, data, confirm, add, status));
    if (confirm) {
      add.disabled = true;
      confirm.addEventListener("change", () => { add.disabled = !confirm.checked; });
    }
    actions.append(add, status);
    return section("Event to add", details, ...extra, actions);
  }

  function render(box, data) {
    const result = el("div", "draft-result");
    const head = el("div", "draft-head");
    head.append(el("strong", "", data.stage_name), el("span", "muted", data.summary));
    result.append(head);
    if (data.reasons.length) result.append(list(data.reasons, "draft-warnings"));
    if (data.warnings.length) result.append(list(data.warnings, "draft-warnings"));
    const grid = el("div", "draft-grid");
    if (box.dataset.draftUrl) {
      grid.append(section("Your reply", el("p", "muted", "Fixture's reply is waiting in your Gmail drafts."),
        link("Review it in Gmail", box.dataset.draftUrl)));
    }
    if (data.event) grid.append(eventSection(box, data));
    else if (data.already_added) grid.append(section("Event", el("p", "muted", "Fixture already added a meeting for this thread to your calendar; it never adds a second one.")));
    if (data.checks.length) grid.append(section("Checks", checksFold(data.checks)));
    result.append(grid);
    const tools = el("div", "panel-tools");
    tools.append(el("span", "draft-note", `Rules v${data.rules_version || "2.1"}`),
      button("Check again", "link-btn", () => review(box)));
    result.append(tools);
    return result;
  }

  function renderError(box, text, again) {
    const result = el("div", "draft-result draft-message");
    result.append(el("strong", "", "Nothing was added"), el("p", "", text));
    const actions = el("div", "draft-actions");
    actions.append(button(again ? "Review again" : "Try again", "btn-ghost", () => review(box)));
    result.append(actions);
    return result;
  }

  // The row's button: its own label and look while the panel is closed; a plain "Hide" while it's open,
  // so the panel's "Add to my calendar" is the only main button.
  function showTrigger(trigger, open) {
    if (!trigger.dataset.closedClass) trigger.dataset.closedClass = trigger.className;
    trigger.className = open ? "btn-ghost btn-small btn-track" : trigger.dataset.closedClass;
    trigger.textContent = open ? "Hide" : trigger.dataset.label || "Details";
  }

  async function review(box) {
    const panel = box.querySelector(".draft-panel");
    const trigger = box.querySelector(".btn-track");
    trigger.disabled = true;
    panel.hidden = false;
    panel.replaceChildren(loading("Checking the thread and your calendar… this takes a few seconds."));
    const {ok, data} = await post("/api/tracking/review", {thread_id: box.dataset.threadId});
    trigger.disabled = false;
    showTrigger(trigger, true);
    panel.replaceChildren(ok ? render(box, data) : renderError(box, data.error, false));
  }

  // The row's button: the first click reviews; then it hides and shows the panel ("Check again" refreshes).
  function toggle(box) {
    const panel = box.querySelector(".draft-panel");
    const trigger = box.querySelector(".btn-track");
    if (!panel.hasChildNodes()) {
      review(box);
    } else {
      panel.hidden = !panel.hidden;
      showTrigger(trigger, !panel.hidden);
    }
  }

  async function approve(box, data, confirm, add, status) {
    add.disabled = true;
    status.textContent = "Checking the thread and your calendar one last time…";
    const {ok, data: answer} = await post("/api/tracking/approve", {
      thread_id: box.dataset.threadId, fingerprint: data.fingerprint, confirmed: Boolean(confirm && confirm.checked),
    });
    const panel = box.querySelector(".draft-panel");
    if (!ok) {
      panel.replaceChildren(renderError(box, answer.error, ["changed", "review_again"].includes(answer.code)));
      return;
    }
    const done = el("div", "draft-result draft-message");
    done.append(el("strong", "", "Added to your calendar"),
      el("p", "", `${answer.when}. No one was invited or notified.`));
    if (answer.html_link && answer.html_link.startsWith("https://")) {
      done.append(link("Open it in Google Calendar", answer.html_link));
    }
    panel.replaceChildren(done);
    box.querySelector(".btn-track").hidden = true;
  }

  document.querySelectorAll(".track").forEach((box) => {
    box.querySelector(".btn-track").addEventListener("click", () => toggle(box));
  });
})();
