// The chat: send a question, stream the answer into a bubble (Markdown with [n] citation chips), show
// the sources as cards, and finish with the cited/uncited sources, a "⚡ cached" badge, timings and a
// warning for invalid citations. Stop aborts the request; the gateway then stops generating, and the
// stopped exchange isn't saved.
//
// sessions.js and this module import each other; both only call the other's functions at run time.
import { streamChat } from "./api.js";
import { selectedDocIds } from "./documents.js";
import { currentSessionId, loadSessions } from "./sessions.js";
import { $, $$, el, formatDate, renderMarkdown, toast } from "./ui.js";

const MAX_MESSAGE_CHARS = 4000; // ChatRequest.message
const HIGHLIGHT_MS = 3000;
const STICK_TO_BOTTOM_PX = 80; // keep following the answer while the reader is this close to the end
const STAGE_TEXT = {
  planning: () => "Understanding your question…",
  retrieving: (data) => (data.query ? `Searching your documents for “${data.query}”…` : "Searching your documents…"),
  generating: () => "Writing the answer…",
  cache_hit: () => "Found this answer in the cache…",
};
const TIMING_LABELS = {
  cache_ms: "cache",
  plan_ms: "plan",
  retrieve_ms: "search",
  first_token_ms: "first token",
  generate_ms: "generate",
  total_ms: "total",
};

let controller = null; // the AbortController of the answer being generated
let generation = 0; // bumped on logout
let emptyState = null; // the "Ask about your documents" placeholder, put back by resetConversation
let highlightTimer = null;

const messagesBox = () => $("#messages");

/** True while an answer is being generated. */
export function isGenerating() {
  return controller !== null;
}

// ---------- rendering ----------

function nearBottom(box) {
  return box.scrollHeight - box.scrollTop - box.clientHeight < STICK_TO_BOTTOM_PX;
}

function scrollToEnd() {
  const box = messagesBox();
  box.scrollTop = box.scrollHeight;
}

function append(node) {
  emptyState?.remove();
  messagesBox().append(node);
}

/** Add the user's question to the chat. */
export function renderUserMessage(text) {
  const msg = el("div", "msg msg-user");
  msg.append(el("div", "bubble", text));
  append(msg);
  scrollToEnd();
  return msg;
}

/** Add an empty answer that is about to stream in; returns its context for handleEvent(). */
export function createBotMessage() {
  const msg = el("div", "msg msg-bot streaming");
  const status = el("div", "status-line", "Thinking…");
  const bubble = el("div", "bubble");
  const sources = el("div", "sources");
  const meta = el("div", "msg-meta");
  sources.hidden = true;
  meta.hidden = true;
  msg.append(status, bubble, sources, meta);
  append(msg);
  scrollToEnd();
  return { msg, status, bubble, sources, meta, text: "", items: [], finished: false, frame: 0, saved: false };
}

// Markdown is re-rendered at most once per animation frame while tokens arrive.
function paint(ctx) {
  const follow = nearBottom(messagesBox());
  ctx.bubble.innerHTML = renderMarkdown(ctx.text);
  if (follow) scrollToEnd();
}

function schedulePaint(ctx) {
  if (!ctx.frame) {
    ctx.frame = requestAnimationFrame(() => {
      ctx.frame = 0;
      paint(ctx);
    });
  }
}

function settle(ctx) {
  if (ctx.frame) cancelAnimationFrame(ctx.frame);
  ctx.frame = 0;
  ctx.finished = true;
  ctx.msg.classList.remove("streaming");
  ctx.status.hidden = true;
}

/** Apply one stream event ({event, data}, see §7.3) to an answer. */
export function handleEvent(ctx, evt) {
  if (ctx.finished) return;
  const data = evt?.data ?? {};
  switch (evt?.event) {
    case "status": {
      const text = STAGE_TEXT[data.stage]?.(data);
      if (text && !ctx.text) ctx.status.textContent = text;
      break;
    }
    case "sources":
      ctx.items = Array.isArray(data.items) ? data.items : [];
      renderSources(ctx.sources, ctx.items);
      break;
    case "token":
      ctx.text += data.text ?? "";
      if (ctx.text) ctx.status.hidden = true;
      schedulePaint(ctx);
      break;
    case "done":
      renderDone(ctx, data);
      break;
    case "error":
      renderError(ctx, data.message || "Something went wrong.");
      break;
    default:
      break; // an event type this page doesn't know: ignore it
  }
}

/** Show the sources as cards: file, page, section, relevance; click a card to expand its snippet. */
export function renderSources(container, items) {
  container.replaceChildren(...items.map(sourceCard));
  container.hidden = !items.length;
}

function sourceCard(item) {
  const card = el("button", "source-card");
  card.type = "button";
  card.dataset.n = String(item.n);
  const head = el("span", "source-head");
  const title = el("span", "source-title", item.source || "Untitled");
  title.title = item.source || "";
  head.append(el("span", "source-n", String(item.n)), title);
  card.append(head);
  const details = [];
  if (item.page !== null && item.page !== undefined) details.push(`p. ${item.page}`);
  if (item.heading) details.push(item.heading);
  if (typeof item.relevance === "number") details.push(`relevance ${item.relevance.toFixed(2)}`);
  if (details.length) card.append(el("span", "source-meta", details.join(" · ")));
  if (item.snippet) {
    card.append(el("span", "source-snippet", item.snippet));
    card.setAttribute("aria-expanded", "false");
  }
  return card;
}

// Dim the sources the answer doesn't cite; mark chips that point at no source.
function markCitations(msg, cited) {
  const citedSet = new Set(cited);
  const cards = $$(".source-card", msg);
  const numbers = new Set(cards.map((card) => Number(card.dataset.n)));
  for (const card of cards) card.classList.toggle("dim", !citedSet.has(Number(card.dataset.n)));
  for (const chip of $$(".bubble .cite", msg)) {
    if (!numbers.has(Number(chip.dataset.n))) {
      chip.classList.add("invalid");
      chip.title = `There is no source ${chip.dataset.n}`;
    }
  }
}

function formatMs(ms) {
  if (typeof ms !== "number") return "";
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} s`;
}

function metaParts(ctx, { cached, similarity, timings, rewrittenQuery, ts }) {
  const parts = [];
  if (cached) {
    const badge = el("span", "badge badge-cached", "⚡ cached");
    badge.title =
      typeof similarity === "number"
        ? `Answered from the semantic cache (similarity ${similarity.toFixed(2)})`
        : "Answered from the semantic cache";
    parts.push(badge);
  }
  if (timings?.total_ms !== undefined) {
    const shown = [`${formatMs(timings.total_ms)}`];
    if (timings.first_token_ms !== undefined && !cached) shown.push(`first token ${formatMs(timings.first_token_ms)}`);
    const span = el("span", "timings", shown.join(" · "));
    const all = Object.entries(TIMING_LABELS)
      .filter(([key]) => typeof timings[key] === "number")
      .map(([key, label]) => `${label} ${formatMs(timings[key])}`);
    if (rewrittenQuery) all.push(`searched for: ${rewrittenQuery}`);
    span.title = all.join("\n");
    parts.push(span);
  }
  if (ts) parts.push(el("span", "msg-time", formatDate(ts)));
  ctx.meta.replaceChildren(...parts);
  ctx.meta.hidden = !parts.length;
}

function addWarning(ctx, text) {
  const warning = el("div", "warning", text);
  ctx.meta.before(warning);
}

/** Finish an answer from its `done` event: final text, cited/uncited sources, badge, timings, warnings. */
export function renderDone(ctx, data) {
  settle(ctx);
  ctx.saved = true;
  paint(ctx);
  markCitations(ctx.msg, data.cited ?? []);
  metaParts(ctx, {
    cached: Boolean(data.cached),
    similarity: data.cache_similarity,
    timings: data.timings,
    rewrittenQuery: data.rewritten_query,
  });
  const invalid = data.invalid_citations ?? [];
  if (invalid.length) {
    const list = invalid.map((n) => `[${n}]`).join(", ");
    addWarning(ctx, `This answer cites sources that don't exist (${list}). Check it against the documents.`);
  }
}

function renderError(ctx, message) {
  settle(ctx);
  if (ctx.text) {
    paint(ctx);
    addWarning(ctx, `The answer was cut off: ${message}`);
  } else {
    ctx.msg.classList.add("error");
    ctx.bubble.textContent = message;
  }
}

function renderStopped(ctx) {
  settle(ctx);
  if (ctx.text) paint(ctx);
  else ctx.bubble.textContent = "Stopped.";
  ctx.meta.replaceChildren(el("span", "msg-note", "Stopped · this answer wasn't saved"));
  ctx.meta.hidden = false;
}

// ---------- sending ----------

function setBusy(busy) {
  $("#stop-btn").hidden = !busy;
  $("#send-btn").hidden = busy;
}

/**
 * Ask a question in the open conversation and stream the answer. Resolves when the answer is complete,
 * stopped or failed; false if nothing was sent (empty, too long, or an answer is still running).
 */
export async function sendMessage(text) {
  const message = String(text ?? "").trim();
  if (!message || controller) return false;
  if (message.length > MAX_MESSAGE_CHARS) {
    toast(`Questions can be at most ${MAX_MESSAGE_CHARS} characters long.`, "warning");
    return false;
  }
  const gen = generation;
  const sessionId = currentSessionId();
  renderUserMessage(message);
  const ctx = createBotMessage();
  const body = { session_id: sessionId, message, doc_ids: selectedDocIds(), use_cache: true };
  const own = new AbortController();
  controller = own;
  setBusy(true);
  let stopped = false;
  try {
    await streamChat(body, (evt) => handleEvent(ctx, evt), own.signal);
    if (!ctx.finished) renderError(ctx, "The connection closed before the answer was complete.");
  } catch (err) {
    stopped = err?.name === "AbortError";
    if (stopped) renderStopped(ctx);
    else if (gen === generation) renderError(ctx, err?.message || "Something went wrong.");
  } finally {
    if (controller === own) {
      controller = null;
      setBusy(false);
    }
  }
  // refresh the list once the exchange is saved (a new chat appears with its title); also after Stop,
  // in case Stop came after the server had already saved the answer
  if ((ctx.saved || stopped) && gen === generation && sessionId === currentSessionId()) loadSessions();
  return true;
}

/** Stop the answer being generated (if any). */
export function stopGeneration() {
  if (!controller) return false;
  controller.abort();
  return true;
}

// ---------- conversations (used by sessions.js) ----------

/** Empty the chat (stopping a running answer) and show the placeholder. */
export function resetConversation() {
  stopGeneration();
  messagesBox().replaceChildren(...(emptyState ? [emptyState] : []));
}

/** Show a saved conversation: [{role, content, ts, sources?, cached?}] from the sessions API. */
export function renderConversation(messages) {
  resetConversation();
  for (const message of messages) {
    if (message.role === "user") {
      renderUserMessage(message.content);
    } else if (message.role === "assistant") {
      const ctx = createBotMessage();
      settle(ctx);
      ctx.text = message.content ?? "";
      ctx.items = message.sources ?? []; // only the cited sources are saved, with their numbers
      paint(ctx);
      renderSources(ctx.sources, ctx.items);
      markCitations(ctx.msg, ctx.items.map((s) => s.n));
      metaParts(ctx, { cached: Boolean(message.cached), ts: message.ts });
    }
  }
  scrollToEnd();
}

// ---------- citations and source cards ----------

function showSource(chip) {
  const msg = chip.closest(".msg");
  const card = msg?.querySelector(`.source-card[data-n="${CSS.escape(chip.dataset.n)}"]`);
  if (!card) {
    toast(`This answer has no source ${chip.dataset.n}.`, "warning");
    return;
  }
  for (const other of $$(".source-card.highlight")) other.classList.remove("highlight");
  card.classList.add("highlight");
  if (card.querySelector(".source-snippet")) {
    card.classList.add("open");
    card.setAttribute("aria-expanded", "true");
  }
  card.scrollIntoView({ block: "nearest", behavior: "smooth" });
  clearTimeout(highlightTimer);
  highlightTimer = setTimeout(() => card.classList.remove("highlight"), HIGHLIGHT_MS);
}

function onMessagesClick(event) {
  const chip = event.target.closest(".cite");
  if (chip) {
    showSource(chip);
    return;
  }
  const card = event.target.closest(".source-card");
  if (card?.querySelector(".source-snippet")) {
    const open = card.classList.toggle("open");
    card.setAttribute("aria-expanded", String(open));
  }
}

// ---------- the composer ----------

function autosize(input) {
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight + 2}px`; // max-height in the CSS caps it
}

function submitComposer() {
  const input = $("#chat-input");
  const text = input.value.trim();
  if (!text) return;
  if (controller) {
    toast("Wait for the answer to finish, or press Stop.", "info");
    return;
  }
  input.value = "";
  autosize(input);
  sendMessage(text);
}

/** Attach the handlers (once, from app.js). */
export function bindChat() {
  emptyState = $("#empty-state");
  const input = $("#chat-input");
  $("#chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    submitComposer();
  });
  input.addEventListener("keydown", (event) => {
    // Enter sends, Shift+Enter starts a new line (and Enter while composing CJK text is left alone)
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      submitComposer();
    }
  });
  input.addEventListener("input", () => autosize(input));
  $("#stop-btn").addEventListener("click", stopGeneration);
  $("#messages").addEventListener("click", onMessagesClick);
  window.addEventListener("auth:logout", () => {
    generation += 1;
    stopGeneration();
  });
}
