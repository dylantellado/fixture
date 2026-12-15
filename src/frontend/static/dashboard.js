// Enhance the server-rendered lists without fetching or modifying any Google data.
function setupThreads() {
  const tabs = document.querySelector(".thread-tabs");
  if (!tabs) return;

  const search = document.getElementById("thread-search");
  const toggle = document.getElementById("find-thread");
  const buttons = tabs.querySelectorAll("button");
  const rows = Array.from(document.querySelectorAll(".track-row"));
  let stages = ["all"];

  function filter() {
    const query = search.value.trim().toLowerCase();
    for (const row of rows) {
      const matches = stages.includes("all") || stages.includes(row.dataset.stage);
      row.hidden = !matches || !row.querySelector(".title").textContent.toLowerCase().includes(query);
    }
    document.getElementById("no-threads").hidden = rows.some(row => !row.hidden);
  }

  for (const button of buttons) {
    button.addEventListener("click", () => {
      stages = button.dataset.stages.split(" ");
      for (const tab of buttons) tab.setAttribute("aria-pressed", String(tab === button));
      filter();
    });
  }
  search.addEventListener("input", filter);
  toggle.addEventListener("click", () => {
    search.hidden = !search.hidden;
    toggle.setAttribute("aria-expanded", String(!search.hidden));
    if (search.hidden) {
      search.value = "";
      filter();
    } else {
      search.focus();
    }
  });
  tabs.hidden = toggle.hidden = false;
}

function setupAgenda() {
  const zone = document.querySelector(".welcome").dataset.zone;
  const now = new Date();
  const options = {year: "numeric", month: "numeric", day: "numeric", hour: "numeric", hourCycle: "h23"};
  if (zone) options.timeZone = zone;
  let clock;
  try {
    clock = new Intl.DateTimeFormat("en-US", options);
  } catch {
    // Fall back to the device clock for an unsupported calendar timezone.
    delete options.timeZone;
    clock = new Intl.DateTimeFormat("en-US", options);
  }
  const parts = Object.fromEntries(clock.formatToParts(now).map(p => [p.type, p.value]));
  // Use UTC for date arithmetic only, so a DST transition never skips a day.
  const today = new Date(Date.UTC(parts.year, parts.month - 1, parts.day));
  const format = (date, fields) => date.toLocaleDateString("en-US", {...fields, timeZone: "UTC"});
  const fullDate = {weekday: "long", month: "long", day: "numeric"};
  const greeting = document.getElementById("greeting");
  const period = parts.hour < 12 ? "morning" : parts.hour < 18 ? "afternoon" : "evening";
  greeting.textContent = "Good " + period + ", " + greeting.dataset.name;
  document.getElementById("local-date").textContent = format(today, fullDate);

  const rows = Array.from(document.querySelectorAll(".agenda [data-day]"));
  if (!rows.length) return;
  const week = document.querySelector(".week");
  const all = document.getElementById("all-events");
  const label = document.getElementById("agenda-label");
  const month = document.getElementById("month");
  const buttons = [];
  // Match the existing format_day labels; retain the full list for later events.
  const key = date => format(date, {weekday: "short", month: "short", day: "numeric"});
  function show(selected) {
    document.querySelector(".agenda").classList.toggle("single-day", !!selected);
    for (const row of rows) row.hidden = !!selected && row.dataset.day !== selected.dataset.day;
    for (const button of buttons) button.setAttribute("aria-pressed", String(button === selected));
    all.setAttribute("aria-pressed", String(!selected));
    month.textContent = selected ? selected.dataset.month : "Upcoming events";
    label.textContent = selected ? selected.getAttribute("aria-label") : "All upcoming events";
    document.getElementById("no-events").hidden = rows.some(row => !row.hidden);
  }

  for (let i = 0; i < 7; i++) {
    const date = new Date(today);
    date.setUTCDate(today.getUTCDate() + i);
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.day = key(date);
    button.dataset.month = format(date, {month: "long", year: "numeric"});
    button.setAttribute("aria-label", format(date, fullDate));
    button.textContent = format(date, {weekday: "short"});
    const number = document.createElement("strong");
    number.textContent = date.getUTCDate();
    button.append(number);
    if (rows.some(row => row.dataset.day === button.dataset.day)) button.classList.add("has-events");
    button.addEventListener("click", () => show(button));
    week.append(button);
    buttons.push(button);
  }
  all.addEventListener("click", () => show(null));
  week.hidden = all.hidden = label.hidden = false;
  // Start with every upcoming event; picking a day narrows the list to that day.
  show(null);
}

setupThreads();
setupAgenda();
