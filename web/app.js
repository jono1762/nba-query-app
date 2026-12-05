// The webpage's only script: sends the question to POST /api/ask and shows the
// reply (see src/nba_query_app/api/app.py for its shape). No framework.
// Answers and refusals are also kept in this tab's history (sessionStorage: in the
// browser only, gone when the tab closes), listed under the answer and reachable
// with Back and Forward, so seeing one again never asks again.
// Everything from the API is inserted as text (textContent), never as HTML, so
// nothing in a question, answer or row can run as code in the page.

"use strict";

// The API answers within about 25 s (QUESTION_SECONDS); give up a little after.
const TIMEOUT_MS = 40000;
const HISTORY_KEY = "nba-query-app-history";
const HISTORY_MAX = 20;

const form = document.getElementById("ask-form");
const input = document.getElementById("question");
const button = document.getElementById("ask-button");
const result = document.getElementById("result");
const dataThrough = document.getElementById("data-through");
const historySection = document.getElementById("history");
const historyList = document.getElementById("history-list");

let busy = false;

form.addEventListener("submit", (event) => {
  event.preventDefault();
  ask(input.value);
});

for (const example of document.querySelectorAll(".example")) {
  example.addEventListener("click", () => {
    if (busy) return;  // don't change the box while another question is being answered
    input.value = example.textContent;
    ask(example.textContent);
  });
}

// Clear wipes everything asked in this tab, including what's on screen, so nothing
// is left for the next person at this computer. Back and Forward then find no saved
// answers and show a blank page.
document.getElementById("clear-history").addEventListener("click", () => {
  saveHistory([]);
  renderHistory();
  history.replaceState(null, "", location.pathname);
  input.value = "";
  result.hidden = true;
  result.replaceChildren();
  input.focus();
});

// Back and Forward move between answers seen in this tab. The first page (no
// answer) has no state, so going back to it clears the answer.
window.addEventListener("popstate", (event) => {
  const entry = event.state && findEntry(event.state.id);
  if (entry) {
    input.value = entry.question;
    showReply(entry.question, entry.reply, true);
  } else {
    input.value = "";
    result.hidden = true;
    result.replaceChildren();
  }
});

showDataThrough();
renderHistory();

// A link with ?q=... asks that question straight away. It's then taken out of the
// address, so refreshing the page starts clean instead of asking again.
const shared = new URLSearchParams(location.search).get("q");
if (shared) {
  history.replaceState(null, "", location.pathname);
  input.value = shared;
  ask(shared);
}

async function showDataThrough() {
  try {
    const response = await fetch("/api/info");
    const info = await response.json();
    if (info.latest_game_date) {
      dataThrough.textContent =
        `Games up to ${formatDate(info.latest_game_date)}: regular season, ` +
        "NBA Cup final, play-in and playoffs.";
    }
  } catch {
    // Keep the general note already on the page.
  }
}

async function ask(question) {
  question = question.trim();
  if (!question || busy) return;
  busy = true;
  button.disabled = true;

  const started = Date.now();
  const working = element("p", "working", "Working on it…");
  const tick = setInterval(() => {
    const seconds = Math.round((Date.now() - started) / 1000);
    working.textContent = `Working on it… ${seconds} s (usually 5 to 15)`;
  }, 1000);
  show("busy", working);

  try {
    const reply = await post(question);
    showReply(question, reply);
    if (reply.status === "answered" || reply.status === "refused") {
      history.pushState({ id: remember(question, reply) }, "", location.pathname);
    }
  } catch (error) {
    const text = error.name === "AbortError"
      ? "That took too long. Please try again, or try a simpler question."
      : "Couldn't reach the server. Check your connection and try again.";
    showReply(question, { status: "failed", text });
  } finally {
    clearInterval(tick);
    busy = false;
    button.disabled = false;
  }
}

async function post(question) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);
  try {
    const body = JSON.stringify({ question });
    const response = await fetch("/api/ask", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        // On AWS, CloudFront signs each request it passes to the API, and AWS refuses
        // a signed POST without the SHA-256 hash of its body in this header.
        "x-amz-content-sha256": await sha256Hex(body),
      },
      body,
      signal: controller.signal,
    });
    try {
      return await response.json();
    } catch {
      // Not our JSON, e.g. a gateway's own error page.
      return { status: "failed", text: "Something went wrong on our side. Please try again in a minute." };
    }
  } finally {
    clearTimeout(timer);
  }
}

// The SHA-256 hash of `text` (as UTF-8), in lower-case hex.
async function sha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function showReply(question, reply, fromHistory = false) {
  const parts = [element("p", "asked", question)];

  if (reply.status === "answered") {
    parts.push(element("p", "answer", reply.text));
  } else {
    const label = {
      refused: "Can't answer that: ",
      limited: "Limit reached: ",
    }[reply.status] || "";
    const p = element("p", "answer");
    if (label) p.append(element("span", "label", label));
    p.append(reply.text);
    parts.push(p);
    if (reply.status === "limited" && reply.retry_after) {
      parts.push(element("p", "meta", waitText(reply.retry_after)));
    }
  }

  const notes = [];
  if (reply.columns && reply.columns.length) {
    if (reply.rows.length) parts.push(table(reply.columns, reply.rows));
    if (reply.truncated) notes.push(`Showing the first ${reply.rows.length} rows.`);
    if (!reply.rows.length) notes.push("The query returned no rows.");
    if (reply.rows.some((row) => row.includes(null))) notes.push("— means not recorded.");
  }
  if (fromHistory) notes.push("Shown from this tab's history, not asked again.");
  else if (reply.cached) notes.push("Saved answer: this question was asked earlier today.");
  const meta = element("p", "meta");
  if (notes.length) {
    meta.textContent = notes.join(" ");
    parts.push(meta);
  }

  if (reply.sql) {
    const details = element("details");
    details.append(element("summary", null, "Show SQL"), element("pre", null, reply.sql));
    parts.push(details);
  }

  show(reply.status, ...parts);

  // Only now, laid out on the page, can we tell whether the table is too wide.
  const wrap = result.querySelector(".table-wrap");
  if (wrap && wrap.scrollWidth > wrap.clientWidth) {
    const hint = "Scroll the table sideways to see all of it.";
    meta.textContent = meta.textContent ? `${hint} ${meta.textContent}` : hint;
    if (!meta.isConnected) wrap.after(meta);
  }
}

function loadHistory() {
  try {
    return JSON.parse(sessionStorage.getItem(HISTORY_KEY)) || [];
  } catch {
    return [];
  }
}

function saveHistory(entries) {
  try {
    sessionStorage.setItem(HISTORY_KEY, JSON.stringify(entries));
  } catch {
    // Storage full or blocked: the history just isn't kept.
  }
}

function findEntry(id) {
  return loadHistory().find((entry) => entry.id === id);
}

// Keep this answer at the top of the tab's history (replacing the same question
// asked earlier); returns its id for the browser's history entry.
function remember(question, reply) {
  const same = question.toLowerCase();
  const entries = loadHistory().filter((entry) => entry.question.toLowerCase() !== same);
  const id = Date.now();
  entries.unshift({ id, question, reply, at: new Date().toISOString() });
  saveHistory(entries.slice(0, HISTORY_MAX));
  renderHistory();
  return id;
}

function renderHistory() {
  const entries = loadHistory();
  historySection.hidden = entries.length === 0;
  historyList.replaceChildren(...entries.map((entry) => {
    const item = element("button", "history-item");
    item.type = "button";
    item.append(
      element("span", "history-question", entry.question),
      element("span", "history-time", new Date(entry.at).toLocaleTimeString([], {
        hour: "numeric", minute: "2-digit",
      })),
    );
    item.addEventListener("click", () => {
      input.value = entry.question;
      showReply(entry.question, entry.reply, true);
      history.pushState({ id: entry.id }, "", location.pathname);
    });
    const li = element("li");
    li.append(item);
    return li;
  }));
}

function table(columns, rows) {
  const numeric = columns.map((_, i) =>
    rows.length > 0 && rows.every((row) => row[i] === null || typeof row[i] === "number"));
  const head = element("tr");
  columns.forEach((name, i) => {
    head.append(element("th", numeric[i] ? "number" : null, name.replaceAll("_", " ")));
  });
  const body = rows.map((row) => {
    const tr = element("tr");
    row.forEach((value, i) => {
      const cls = [numeric[i] ? "number" : "", value === null ? "missing" : ""].join(" ").trim();
      tr.append(element("td", cls || null, formatValue(value, columns[i])));
    });
    return tr;
  });
  const t = element("table");
  t.append(element("thead"), element("tbody"));
  t.tHead.append(head);
  t.tBodies[0].append(...body);
  const wrap = element("div", "table-wrap");
  wrap.append(t);
  return wrap;
}

function formatValue(value, column) {
  if (value === null) return "—";
  if (typeof value === "number") {
    // IDs and years read wrong with thousands separators (2,544; 1,998).
    if (/(^|_)(id|year)$/i.test(column)) return String(value);
    return value.toLocaleString("en-US", { maximumFractionDigits: 3 });
  }
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)) return formatDate(value);
  return String(value);
}

// "2026-11-20" -> "Nov 20, 2026", read as a calendar date (no time-zone shift).
function formatDate(iso) {
  const [year, month, day] = iso.split("-").map(Number);
  return new Date(year, month - 1, day).toLocaleDateString("en-US", {
    month: "short", day: "numeric", year: "numeric",
  });
}

function waitText(seconds) {
  if (seconds < 90) return "You can ask again in about a minute.";
  if (seconds < 5400) return `You can ask again in about ${Math.round(seconds / 60)} minutes.`;
  return `You can ask again in about ${Math.round(seconds / 3600)} hours.`;
}

function show(status, ...children) {
  result.className = `result ${status}`;
  result.replaceChildren(...children);
  result.hidden = false;
}

function element(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}
