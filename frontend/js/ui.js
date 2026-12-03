// Small helpers shared by every module: DOM lookups, escaping, Markdown rendering, toasts, formatting.
import { marked } from "../vendor/marked.esm.js";
import DOMPurify from "../vendor/purify.es.js";

/** The first element matching `selector` inside `root` (default: the document), or null. */
export const $ = (selector, root = document) => root.querySelector(selector);

/** Every element matching `selector` inside `root` (default: the document), as an array. */
export const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

/** A new element with an optional class and text (set as textContent, so it is never parsed as HTML). */
export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

/** Escape text for use inside HTML element content or a quoted attribute value. */
export function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => HTML_ESCAPES[c]);
}

// ---------- Markdown ----------

// Answers are untrusted (an LLM that read untrusted documents): plain HTML only (no SVG/MathML), and
// nothing that loads a URL on its own (a classic way to leak data) or imitates a form.
const PURIFY_CONFIG = {
  USE_PROFILES: { html: true },
  FORBID_TAGS: ["img", "picture", "video", "audio", "source", "track", "style", "form", "input", "button", "textarea", "select", "option"],
  FORBID_ATTR: ["style"],
  RETURN_DOM_FRAGMENT: true,
};
// [3] or a group like [1, 3]: the same forms the gateway's citations.py counts
const CITATION = /\[(\d{1,4}(?:\s*,\s*\d{1,4})*)\]/g;
const HAS_CITATION = new RegExp(CITATION.source); // no /g flag, so test() keeps no state
const NO_CITATIONS_INSIDE = "code, pre, a";

/**
 * Render untrusted Markdown to safe HTML: marked.parse -> DOMPurify.sanitize -> every [n] outside
 * code becomes <button class="cite" data-n="n">n</button>. Links open in a new tab without an opener.
 */
export function renderMarkdown(md) {
  const text = String(md ?? "");
  let html;
  try {
    html = marked.parse(text, { async: false });
  } catch {
    html = `<p>${esc(text)}</p>`;
  }
  const fragment = DOMPurify.sanitize(html, PURIFY_CONFIG);
  linkCitations(fragment);
  for (const a of fragment.querySelectorAll("a[href]")) {
    a.setAttribute("target", "_blank");
    a.setAttribute("rel", "noopener noreferrer");
  }
  const box = document.createElement("template");
  box.content.append(fragment);
  return box.innerHTML;
}

function linkCitations(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const found = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.parentElement?.closest(NO_CITATIONS_INSIDE)) continue;
    if (HAS_CITATION.test(node.data)) found.push(node);
  }
  for (const node of found) node.replaceWith(...citationParts(node.data));
}

// "see [1, 3]." -> ["see ", <button 1>, <button 3>, "."]
function citationParts(text) {
  const parts = [];
  let last = 0;
  for (const match of text.matchAll(CITATION)) {
    if (match.index > last) parts.push(text.slice(last, match.index));
    for (const n of match[1].split(",")) parts.push(citeButton(Number(n.trim())));
    last = match.index + match[0].length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}

function citeButton(n) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "cite";
  button.dataset.n = String(n);
  button.textContent = String(n);
  button.title = `Show source ${n}`;
  return button;
}

// ---------- toasts ----------

const TOAST_KINDS = new Set(["info", "success", "warning", "error"]);
const TOAST_MS = { info: 4000, success: 3500, warning: 6000, error: 7000 };
const MAX_TOASTS = 4;

/** Show a short message in the corner; kind is info, success, warning or error. Click to dismiss. */
export function toast(msg, kind = "info") {
  const box = $("#toasts");
  if (!box) return null;
  const level = TOAST_KINDS.has(kind) ? kind : "info";
  const el = document.createElement("div");
  el.className = `toast toast-${level}`;
  el.textContent = String(msg ?? "");
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    el.classList.add("leaving");
    setTimeout(() => el.remove(), 200);
  };
  el.addEventListener("click", close);
  box.append(el);
  while (box.children.length > MAX_TOASTS) box.firstElementChild.remove();
  setTimeout(close, TOAST_MS[level]);
  return el;
}

// ---------- formatting ----------

const BYTE_UNITS = ["B", "KB", "MB", "GB", "TB"];

/** 1536 -> "1.5 KB"; 26214400 -> "25 MB". Returns "" for anything that isn't a non-negative number. */
export function formatBytes(n) {
  let value = Number(n);
  if (n === null || n === "" || !Number.isFinite(value) || value < 0) return "";
  let unit = 0;
  while (value >= 1024 && unit < BYTE_UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const shown = unit > 0 && value < 10 ? Math.round(value * 10) / 10 : Math.round(value);
  return `${shown} ${BYTE_UNITS[unit]}`;
}

/**
 * A short local date: the time for today, "Mar 4, 14:05" this year, "Mar 4, 2025" before that.
 * Numbers are unix seconds (chat sessions and messages); strings are ISO dates (documents, jobs, users).
 */
export function formatDate(ts) {
  if (ts === null || ts === undefined || ts === "") return "";
  const date = typeof ts === "number" ? new Date(ts * 1000) : new Date(ts);
  if (Number.isNaN(date.getTime())) return "";
  const now = new Date();
  let options;
  if (date.toDateString() === now.toDateString()) {
    options = { hour: "2-digit", minute: "2-digit" };
  } else if (date.getFullYear() === now.getFullYear()) {
    options = { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" };
  } else {
    options = { year: "numeric", month: "short", day: "numeric" };
  }
  return date.toLocaleString(undefined, options);
}
