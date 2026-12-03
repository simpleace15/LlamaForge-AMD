// Playground tab: chat against the panel's own /v1/chat/completions proxy,
// which streams SSE straight from the llama.cpp router (with the wiki system
// injection applied). Token streaming + usage/timing readout.
import { $, esc, setHTML, api, toast, fmtNum } from "./core.js";

const conv = [];                 // {role, content}
let busy = false;
let controller = null;

export function initPlayground() {
  const view = $("#view-playground");
  if (!view) return;
  view.addEventListener("click", e => {
    if (e.target.closest("#pg-send")) send();
    if (e.target.closest("#pg-stop")) controller?.abort();
    if (e.target.closest("#pg-clear")) { conv.length = 0; render(); }
  });
  $("#pg-input")?.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
  });
  refreshModels();
  render();
}

let modelsLoaded = false;
async function refreshModels() {
  if (modelsLoaded) return;
  let list = [];
  try {
    const s = await api("/v1/models");
    list = (s.data || []).filter(m => m.id && m.id !== "default");
  } catch (e) { /* models select falls back to "manual entry" below */ }
  const sel = $("#pg-model");
  if (!sel) return;
  if (list.length) {
    sel.innerHTML = list.map(m =>
      `<option value="${esc(m.id)}">${esc(m.id)}</option>`).join("");
  } else {
    sel.innerHTML = `<option value="default">default</option>`;
  }
  modelsLoaded = true;
}

function bubble(role, content) {
  return `<div class="pg-msg ${role === "user" ? "pg-user" : "pg-assist"}">
    <div class="pg-role">${esc(role)}</div>
    <div class="pg-body">${content}</div></div>`;
}

function render() {
  const feed = $("#pg-feed");
  if (!feed) return;
  if (!conv.length && !busy) {
    setHTML(feed, `<div style="color:var(--ink-muted,#8a8d95);font-size:12px;padding:6px">
      Ask anything. Requests run on the active router with streaming.</div>`);
    return;
  }
  setHTML(feed, conv.map(m =>
    bubble(m.role, esc(m.content))).join("") +
    (busy ? `<div class="pg-msg pg-assist"><div class="pg-role">assistant</div>
      <div class="pg-body pg-working">.</div></div>` : ""));
  feed.scrollTop = feed.scrollHeight;
}

// Rendered markdown-less: plain text in <pre>-style whitespace. The
// playground stays a diagnostics tool, not a chat app.
async function send() {
  const inp = $("#pg-input");
  const text = (inp?.value || "").trim();
  if (!text || busy) return;
  conv.push({role: "user", content: text});
  if (inp) inp.value = "";
  busy = true;
  render();
  const assistant = {role: "assistant", content: ""};
  controller = new AbortController();
  const t0 = performance.now();
  let tokens = 0, t_first = null;
  try {
    const r = await fetch("/v1/chat/completions", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      signal: controller.signal,
      body: JSON.stringify({
        model: $("#pg-model")?.value || "default",
        messages: [...conv],                       // context so far
        stream: true,
        max_tokens: +( $("#pg-maxtok")?.value || 512),
        temperature: +( $("#pg-temp")?.value ?? 0.8)})});
    if (!r.ok || !r.body) {
      const err = await r.json().catch(() => ({error: {message: "http " + r.status}}));
      throw new Error(err.error?.message || ("http " + r.status));
    }
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream: true});
      const parts = buf.split("\n\n");
      buf = parts.pop() || "";
      for (const part of parts) {
        const line = part.split("\n").find(l => l.startsWith("data:"));
        if (!line) continue;
        const payload = line.slice(5).trim();
        if (payload === "[DONE]") continue;
        let j; try { j = JSON.parse(payload); } catch (e) { continue; }
        if (j.usage) tokens = j.usage.completion_tokens || tokens;
        const d = j.choices?.[0]?.delta?.content;
        if (d) {
          if (t_first === null) t_first = performance.now() - t0;
          assistant.content += d;
          render();
        } else if (j.choices?.[0]?.message?.content) {          // non-stream body
          if (t_first === null) t_first = performance.now() - t0;
          assistant.content += j.choices[0].message.content;
          tokens = j.usage?.completion_tokens || tokens;
          render();
        }
      }
    }
    conv.push(assistant);
    const secs = (performance.now() - t0) / 1000;
    const tps = tokens && t_first !== null
      ? (tokens / Math.max(0.05, (secs - t_first / 1000))).toFixed(1) : "0";
    setHTML($("#pg-meta"),
      `<span>${tokens ? tokens + " tokens" : "stream ended"} </span>
       <span style="color:var(--ink-muted,#8a8d95)"> · TTFT ${t_first ? Math.round(t_first) + " ms" : "-"} · ${tps} tok/s · ${secs.toFixed(1)} s total</span>`);
  } catch (e) {
    if (e.name === "AbortError") {
      if (assistant.content) conv.push(assistant);
      setHTML($("#pg-meta"), `<span style="color:var(--amber)">stopped</span>`);
    } else {
      setHTML($("#pg-meta"), `<span style="color:var(--red)">${esc(e.message)}</span>`);
    }
  } finally {
    busy = false;
    controller = null;
    render();
  }
}
