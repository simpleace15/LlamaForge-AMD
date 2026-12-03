// Logs tab: live router log over SSE (/api/router/log/stream — seed frame
// then frames whenever the tail changes), filterable client-side.
import { $, esc, setHTML, api } from "./core.js";

let src = null;
let lines = [];
let filter = "";

export function initLogs() {
  const view = $("#view-logs");
  if (!view) return;
  view.addEventListener("input", e => {
    if (e.target.id === "logs-filter") {
      filter = e.target.value.toLowerCase();
      draw();
    }
  });
  view.addEventListener("click", e => {
    if (e.target.closest("[data-logsrcear]")) {
      setHTML($("#logs-body"), "");
    }
  });
}

export function loadLogs() {
  if (!src) open();
}

function open() {
  const el = $("#logs-body");
  if (el) el.textContent = "CONNECTING...";
  try {
    src = new EventSource("/api/router/log/stream?lines=120");
  } catch (e) {
    src = null;
    return;
  }
  src.onmessage = e => {
    let d; try { d = JSON.parse(e.data); } catch (err) { return; }
    (d.lines || []).forEach(l => push(l));
    draw();
    status("live");
  };
  src.onerror = () => status("reconnecting...");  // EventSource auto-retries
  status("live");
}

function status(s) {
  const el = $("#logs-status");
  if (el) el.textContent = s;
}

function push(line) {
  lines.push(line);
  if (lines.length > 800) lines = lines.slice(-600);
}

function draw() {
  const el = $("#logs-body");
  if (!el) return;
  const show = filter
    ? lines.filter(l => l.toLowerCase().includes(filter))
    : lines;
  const wasBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 24;
  setHTML(el, show.length
    ? show.map(l => `<div class="log-line">${esc(l)}</div>`).join("")
    : `<div class="log-line" style="color:var(--ink-muted,#8a8d95)">no lines match</div>`);
  if (wasBottom) el.scrollTop = el.scrollHeight;
}
