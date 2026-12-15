// "Draft reply in Gmail": the page that opens in a new tab from the dashboard (/draft/<thread>/<email>).
//
// It asks the web app to draft a reply (POST /api/draft-reply: the thread, your free/busy times
// and past emails with the sender go to the drafter, which checks every time in code), then puts
// that checked reply into your Gmail drafts in the email's thread (POST /api/draft-reply/save)
// and sends this tab on to the thread in Gmail, where the draft is waiting. Nothing is ever sent.
// If the thread already has a draft, the tab just opens it. Without the Gmail draft permission
// (data-can-save="false", or the save is refused for it) the tab shows the checked reply with Copy
// and "Open in Gmail" instead, so the draft is never lost. When Fixture can't draft a reply
// (no reply needed, no free time, checks failed, no permission), the tab says why instead; for no
// free time it lists calendar events you could move yourself. Fixture never moves an event.
//
// Everything is built with textContent, never innerHTML, so email text can't add markup.
(() => {
  // Plain-English names for the drafter's checks (src/drafter/checker.py).
  const CHECK_NAMES = {
    answer_well_formed: "The answer is complete",
    offered_times_allowed: "Offered times are free and follow your rules",
    accepted_time_allowed: "An accepted time is free and follows your rules",
    confirmed_time_on_calendar: "A confirmed meeting is on your calendar",
    no_other_times_in_text: "No other dates or times in the text",
    times_written_in_text: "The text names exactly the chosen times",
    no_outside_contact_details: "No contact details from other emails",
  };
  const LABEL_NAMES = {
    new_request: "new request", proposed_times: "proposed times", acceptance: "acceptance",
    reschedule: "reschedule", assistant_handoff: "assistant handoff", none: "not scheduling",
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

  function loading() {
    const box = el("div", "draft-loading");
    box.setAttribute("role", "status");
    box.append(el("span", "spinner"),
      el("span", "", "Drafting… reading the thread, your calendar and past emails with this sender. This takes a few seconds."));
    return box;
  }

  function checksList(checks, onlyFailed) {
    const shown = onlyFailed ? checks.filter((c) => !c.passed) : checks;
    return list(shown.map((c) => {
      const li = el("li", c.passed ? "check-ok" : "check-fail");
      li.append(el("span", "check-mark", c.passed ? "✓" : "✗"), el("span", "", CHECK_NAMES[c.name] || c.name));
      li.title = c.detail;  // the exact detail on hover
      if (!c.passed) li.append(el("span", "check-detail", c.detail));
      return li;
    }), "check-list");
  }

  const TIER_NAMES = {fixed: "Fixed", protected: "Protected", flexible: "Flexible"};

  // Events the user could move to make room (no_free_time only). Titles come from the user's
  // own calendar; they're set with textContent like everything else.
  function moveSuggestions(suggestions) {
    if (!suggestions || !suggestions.length) return [];
    const items = suggestions.map((s) => {
      const li = el("li", "move");
      const head = el("div", "move-head");
      head.append(el("span", `tier-name tier-${s.tier}`, TIER_NAMES[s.tier] || s.tier),
        el("strong", "", s.title || "(busy)"), el("span", "muted", s.label));
      li.append(head);
      if (s.needs_approval) {
        li.append(el("p", "move-note", "Protected: move it only if you're sure. Fixture won't offer these times unless you do."));
      }
      if (s.opens.length) {
        li.append(el("p", "move-opens", `Moving it would free: ${s.opens.map((t) => t.label).join(" · ")}`));
      }
      return li;
    });
    return [el("p", "muted", "If you move one of these events yourself, Fixture can offer the times it frees:"),
      list(items, "move-list")];
  }

  function renderMessage(title, text, extra, retry) {
    const box = el("div", "draft-result draft-message");
    box.append(el("strong", "", title), el("p", "", text), ...extra);
    if (retry) {
      const actions = el("div", "draft-actions");
      actions.append(button("Try again", "btn-ghost", () => retry(false)));
      box.append(actions);
    }
    return box;
  }

  function render(data, retry) {
    const warnings = data.warnings && data.warnings.length ? [list(data.warnings, "draft-warnings")] : [];
    switch (data.status) {
      case "no_reply_needed":
        return renderMessage("No reply needed",
          `Fixture doesn't think this email needs a reply from you (label: ${LABEL_NAMES[data.label] || data.label}), so it didn't draft one.`,
          warnings, null);
      case "no_free_time":
        return renderMessage("No free time",
          "None of your free time fits your rules, so Fixture didn't draft a reply. Busy events are never offered.",
          [...warnings, ...moveSuggestions(data.move_suggestions)], null);
      case "error": {
        const failed = (data.checks || []).filter((c) => !c.passed);
        const extra = [...warnings];
        if (failed.length) extra.push(el("p", "muted", "These checks failed on both tries:"), checksList(data.checks, true));
        return renderMessage("Couldn't write a reply Fixture could verify",
          `${data.error || "Something went wrong."} Fixture never shows a draft that failed a check.`, extra, retry);
      }
      default:
        return renderMessage("Couldn't draft a reply", data.error || "Something went wrong.", [], retry);
    }
  }

  async function post(path, body) {
    try {
      const response = await fetch(path, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      return {ok: response.ok, data};
    } catch {
      return {ok: false, data: {error: "Couldn't reach Fixture. Check that the web app is running, then try again."}};
    }
  }

  // An error from saving the draft (not a missing permission: that shows the reply to copy).
  function saveError(data) {
    return renderMessage("Couldn't put the reply in Gmail drafts", data.error || "Something went wrong.", [],
      () => window.location.reload());
  }

  // The checked reply to copy into Gmail, for users who didn't allow Gmail drafts.
  function copyPanel(text, warnings, gmailUrl) {
    const box = el("div", "draft-result");
    box.append(el("strong", "", "Your checked reply"),
      el("p", "muted", "Every time in it is free and follows your rules. Copy it, then reply in Gmail and paste it."));
    const area = el("textarea", "draft-text");
    area.value = text;
    area.rows = Math.min(16, Math.max(6, text.split("\n").length + 1));
    area.setAttribute("aria-label", "Your reply");
    box.append(area);
    if (warnings && warnings.length) box.append(list(warnings, "draft-warnings"));
    const actions = el("div", "draft-actions");
    const copy = button("Copy", "btn-primary", async () => {
      try {
        await navigator.clipboard.writeText(area.value);
      } catch {
        area.select();
        document.execCommand("copy");  // older browsers, or no clipboard permission
      }
      copy.textContent = "Copied";
    });
    const open = el("a", "btn-ghost", "Open in Gmail");
    open.href = gmailUrl;
    open.target = "_blank";
    open.rel = "noopener";
    actions.append(copy, open);
    box.append(actions);
    const allow = el("p", "muted small");
    const link = el("a", "", "Allow Gmail drafts");
    link.href = "/auth/login";
    allow.append(link, document.createTextNode(" and Fixture puts replies in your drafts for you."));
    box.append(allow);
    return box;
  }

  async function draftInGmail(tab) {
    const ids = {message_id: tab.dataset.messageId, thread_id: tab.dataset.threadId};
    const panel = tab.querySelector(".draft-panel");
    panel.replaceChildren(loading());

    // 1. Draft a checked reply.
    const drafted = await post("/api/draft-reply", {...ids, regenerate: false});
    if (!drafted.ok || drafted.data.status !== "drafted") {
      const data = drafted.ok ? drafted.data : {status: "failed", error: drafted.data.error};
      panel.replaceChildren(render(data, () => window.location.reload()));
      return;
    }

    // 2. Without the Gmail draft permission: show the reply to copy.
    const showCopy = () => panel.replaceChildren(
      copyPanel(drafted.data.draft_text, drafted.data.warnings, tab.dataset.gmailUrl));
    if (tab.dataset.canSave !== "true") {
      showCopy();
      return;
    }

    // 3. Put it in Gmail drafts, then open the thread there.
    panel.replaceChildren(el("p", "muted", "Putting the reply in your Gmail drafts…"));
    const saved = await post("/api/draft-reply/save", {...ids, text: drafted.data.draft_text});
    if (saved.data.gmail_url && (saved.ok || saved.data.code === "has_draft")) {
      panel.replaceChildren(el("p", "muted", saved.ok ? "Opening your draft in Gmail…" : saved.data.error));
      window.location.replace(saved.data.gmail_url);
      return;
    }
    if (saved.data.code === "no_permission") {  // the permission was removed at Google since this tab opened
      showCopy();
      return;
    }
    panel.replaceChildren(saveError(saved.data));
  }

  const tab = document.querySelector(".draft-tab");
  if (tab) draftInGmail(tab);
})();
