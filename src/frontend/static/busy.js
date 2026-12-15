// Loading states for every page (base.html loads this).
//
// 1. A thin bar at the top while the next page loads: clicking a link to another Fixture page or
//    submitting a form (the dashboard reads Gmail, Calendar and Gemini labels before it answers,
//    which can take a few seconds).
// 2. The submit button of a form shows a spinner and is disabled, so it isn't pressed twice.
//    A form's data-busy attribute sets the button's text meanwhile (e.g. "Checking…").
//
// Nothing is sent anywhere: this only changes what's on screen.
(() => {
  const bar = document.createElement("div");
  bar.className = "page-loading";
  bar.setAttribute("role", "progressbar");
  bar.setAttribute("aria-label", "Loading");
  bar.hidden = true;
  document.body.prepend(bar);

  function startLoading() {
    bar.hidden = false;
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button !== 0) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;  // opens elsewhere
    if (link.target === "_blank" || link.hasAttribute("download")) return;
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin) return;                                    // Google, Gmail
    if (url.pathname === location.pathname && url.hash) return;                     // same-page anchor
    startLoading();
  });

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.target === "_blank") return;
    const button = event.submitter || form.querySelector("button[type=submit], button:not([type])");
    startLoading();
    if (!button) return;
    // Disable after the browser has read the form, so the button's own name/value still goes with it.
    setTimeout(() => {
      button.disabled = true;
      button.classList.add("is-busy");
      if (form.dataset.busy) button.textContent = form.dataset.busy;
      button.prepend(Object.assign(document.createElement("span"), { className: "spinner spinner-inline" }));
    }, 0);
  });

  // Coming back with the browser's Back button can show the page as it was left: reset it.
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    bar.hidden = true;
    document.querySelectorAll("button.is-busy").forEach((b) => {
      b.disabled = false;
      b.classList.remove("is-busy");
      b.querySelector(".spinner-inline")?.remove();
    });
  });
})();
