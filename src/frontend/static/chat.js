// The chat page (templates/chat.html).
//
// The conversation lives only in this tab, in `history` below: nothing is saved, and
// reloading the page starts over. Each question sends the last 20 messages to the web app
// (POST /api/chat), which adds the data to ask about (the signed-in user's calendar, inbox
// and tracked threads, read-only) and asks the chat service.
// The answer is revealed as if typed (the server doesn't stream), with the sources it
// relied on underneath and a "Checked" marker when it passed the grounding check.
//
// Everything is built with textContent, never innerHTML, so email text can't add markup.
(() => {
  const root = document.getElementById("chat");
  if (!root) return;

  const MAX_SENT = 20; // the contract's limit
  const SOURCE_KINDS = { email: "Email", event: "Event", free_time: "Free time", thread: "Thread" };
  const config = JSON.parse(document.getElementById("chat-config").textContent);

  const log = document.getElementById("chat-log");
  const empty = document.getElementById("chat-empty");
  const examples = document.getElementById("chat-examples");
  const form = document.getElementById("chat-form");
  const input = document.getElementById("chat-input");
  const send = document.getElementById("chat-send");
  const errorBox = document.getElementById("chat-error");

  let history = []; // [{role, content}], oldest first
  let busy = false;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function scrollDown() {
    log.scrollTop = log.scrollHeight;
  }

  // --- Empty state: a few example questions to click ----------------------------------------

  function showExamples() {
    examples.replaceChildren();
    config.examples.forEach((question) => {
      const chip = el("button", "chip", question);
      chip.type = "button";
      chip.addEventListener("click", () => ask(question));
      examples.appendChild(chip);
    });
  }

  // Start over ("New chat"): forget the conversation.
  function reset() {
    history = [];
    log.replaceChildren(empty);
    empty.hidden = false;
    errorBox.hidden = true;
    showExamples();
  }

  // --- Messages --------------------------------------------------------------------------

  function addMessage(role, text) {
    empty.hidden = true;
    const wrap = el("div", `msg msg-${role}`);
    const bubble = el("div", "bubble", text);
    wrap.appendChild(bubble);
    log.appendChild(wrap);
    scrollDown();
    return { wrap, bubble };
  }

  function addTyping() {
    empty.hidden = true;
    const wrap = el("div", "msg msg-assistant");
    const dots = el("div", "bubble typing");
    dots.setAttribute("aria-label", "Fixture is thinking");
    dots.append(el("span"), el("span"), el("span"));
    wrap.appendChild(dots);
    log.appendChild(wrap);
    scrollDown();
    return wrap;
  }

  // Reveal the reply a few characters at a time (about a second and a half in all).
  function typeOut(bubble, text) {
    const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced || !text) {
      bubble.textContent = text;
      return Promise.resolve();
    }
    // Go by elapsed time, not by ticks: browsers slow timers down in background tabs, and the
    // reveal must still finish in about 1.5 seconds.
    const duration = 1500;
    const start = Date.now();
    return new Promise((resolve) => {
      const timer = setInterval(() => {
        const shown = Math.min(text.length, Math.ceil(text.length * (Date.now() - start) / duration));
        bubble.textContent = text.slice(0, shown);
        scrollDown();
        if (shown >= text.length) {
          clearInterval(timer);
          resolve();
        }
      }, 16);
    });
  }

  function sourceList(sources) {
    const list = el("ul", "sources");
    sources.forEach((s) => {
      const item = el("li", "source-item");
      item.appendChild(el("span", "source-kind", SOURCE_KINDS[s.kind] || s.kind));
      const text = el("div", "source-text");
      const title = el("span", "source-title");
      if (s.url) {
        const link = el("a", "", s.title || "Open in Gmail");
        link.href = s.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.title = "Open this thread in Gmail";
        title.appendChild(link);
      } else {
        title.textContent = s.title || "(untitled)";
      }
      text.appendChild(title);
      if (s.detail) text.appendChild(el("span", "source-detail", s.detail));
      item.appendChild(text);
      list.appendChild(item);
    });
    return list;
  }

  function addFooter(wrap, answer) {
    const meta = el("div", "msg-meta");
    if (answer.grounded) {
      const checked = el("span", "checked", "✓ Checked");
      checked.title = "Every date and time in this answer was found in the data Fixture looked up.";
      meta.appendChild(checked);
    } else {
      const note = el("span", "unchecked", "Built from the lookup results");
      note.title = "The model's answer didn't pass the check, so Fixture wrote this one from the data directly.";
      meta.appendChild(note);
    }
    wrap.appendChild(meta);
    // Sources start folded: the answer is what matters, the list is there to check it.
    if (answer.sources.length) {
      const details = el("details", "sources-toggle");
      const n = answer.sources.length;
      details.appendChild(el("summary", "", `Show ${n} source${n === 1 ? "" : "s"}`));
      details.appendChild(sourceList(answer.sources));
      wrap.appendChild(details);
    }
    scrollDown();
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  // --- Asking -----------------------------------------------------------------------------

  async function ask(question) {
    question = question.trim();
    if (!question || busy) return;
    busy = true;
    send.disabled = true;
    errorBox.hidden = true;
    input.value = "";
    autosize();

    const asked = addMessage("user", question);
    history.push({ role: "user", content: question });
    const typing = addTyping();

    let answer = null;
    let error = null;
    try {
      const response = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ messages: history.slice(-MAX_SENT) }),
      });
      const data = await response.json().catch(() => ({}));
      if (response.ok) answer = data;
      else error = data.error || (response.status === 422
        ? "That question couldn't be sent (questions are up to 2,000 characters)."
        : "Something went wrong. Try again in a moment.");
    } catch (e) {
      error = "Couldn't reach Fixture. Check your connection, then try again.";
    }
    typing.remove();

    if (answer) {
      history.push({ role: "assistant", content: answer.reply });
      const { wrap, bubble } = addMessage("assistant", "");
      await typeOut(bubble, answer.reply);
      addFooter(wrap, answer);
    } else {
      // Take the question back, so it can be sent again without a gap in the conversation.
      history.pop();
      asked.wrap.remove();
      if (!history.length) empty.hidden = false;
      input.value = question;
      autosize();
      showError(error);
    }
    busy = false;
    send.disabled = false;
    input.focus();
  }

  // Grow the text box with its text, up to the CSS max-height.
  function autosize() {
    input.style.height = "auto";
    input.style.height = `${input.scrollHeight}px`;
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    ask(input.value);
  });
  // Enter sends; Shift+Enter starts a new line.
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      ask(input.value);
    }
  });
  input.addEventListener("input", autosize);
  document.getElementById("chat-new").addEventListener("click", () => { if (!busy) reset(); });

  showExamples();
})();
