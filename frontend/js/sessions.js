// Past conversations in the sidebar: list, open, start a new one, delete. The open conversation's id
// is made here (crypto.randomUUID() without the dashes); the server creates the session when its
// first answer is saved, so a new chat appears in the list after its first answer.
//
// chat.js and this module import each other; both only call the other's functions at run time.
import { apiFetch, apiJson } from "./api.js";
import { renderConversation, resetConversation } from "./chat.js";
import { $, el, formatDate, toast } from "./ui.js";

let sessionId = newId();
let sessions = []; // the last GET /api/sessions: [{session_id, title, updated_at}], newest first
let generation = 0; // bumped on logout: late answers from the previous session are dropped

function newId() {
  if (crypto.randomUUID) return crypto.randomUUID().replaceAll("-", "");
  // crypto.randomUUID needs a secure context (https or localhost); same 32 hex characters otherwise
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

/** The id of the open conversation (sent as ChatRequest.session_id). */
export function currentSessionId() {
  return sessionId;
}

/** Fetch the user's past conversations and show them; resolves to the list ([] on failure). */
export async function loadSessions() {
  const gen = generation;
  let list;
  try {
    list = await apiJson("/api/sessions");
  } catch (err) {
    if (gen === generation && err.status !== 401) toast(`Couldn't load your chats: ${err.message}`, "error");
    return [];
  }
  if (gen !== generation) return [];
  sessions = list;
  renderSessions(list);
  return list;
}

/** Show the conversations; the open one is marked, and its title heads the chat. */
export function renderSessions(list) {
  const box = $("#session-list");
  if (!list.length) {
    box.replaceChildren(el("li", "empty-note", "No chats yet."));
  } else {
    box.replaceChildren(...list.map(sessionItem));
  }
  const current = list.find((s) => s.session_id === sessionId);
  $("#chat-title").textContent = current?.title || "New chat";
}

function sessionItem(session) {
  const title = session.title || "Untitled chat";
  const item = el("li", "item session-item");
  item.dataset.id = session.session_id;
  const open = el("button", "item-main");
  open.type = "button";
  open.title = title;
  open.append(el("span", "item-title", title), el("span", "item-meta", formatDate(session.updated_at)));
  open.addEventListener("click", () => openSession(session.session_id));
  if (session.session_id === sessionId) {
    item.classList.add("active");
    open.setAttribute("aria-current", "true");
  }
  const actions = el("span", "item-actions");
  const del = el("button", "icon-btn danger", "×");
  del.type = "button";
  del.title = "Delete chat";
  del.setAttribute("aria-label", `Delete chat: ${title}`);
  del.addEventListener("click", () => deleteSession(session.session_id));
  actions.append(del);
  item.append(open, actions);
  return item;
}

/** Open a past conversation with all its messages (a running answer is stopped first). */
export async function openSession(id) {
  const gen = generation;
  let messages;
  try {
    messages = await apiJson(`/api/sessions/${encodeURIComponent(id)}/messages`);
  } catch (err) {
    if (gen !== generation || err.status === 401) return false;
    if (err.status === 404) {
      toast("That chat no longer exists.", "warning");
      await loadSessions();
    } else {
      toast(`Couldn't open the chat: ${err.message}`, "error");
    }
    return false;
  }
  if (gen !== generation) return false;
  sessionId = id;
  renderConversation(messages);
  renderSessions(sessions);
  return true;
}

/** Start a new, empty conversation (a running answer is stopped first). */
export function newSession() {
  sessionId = newId();
  resetConversation();
  renderSessions(sessions);
  $("#chat-input").focus();
}

/** Delete a conversation after asking; deleting the open one starts a new chat. */
export async function deleteSession(id) {
  const title = sessions.find((s) => s.session_id === id)?.title || "this chat";
  if (!window.confirm(`Delete the chat "${title}"? Its messages can't be restored.`)) return false;
  const gen = generation;
  try {
    await apiFetch(`/api/sessions/${encodeURIComponent(id)}`, { method: "DELETE" });
  } catch (err) {
    if (gen === generation && err.status !== 401) toast(`Couldn't delete the chat: ${err.message}`, "error");
    return false;
  }
  if (gen !== generation) return false;
  sessions = sessions.filter((s) => s.session_id !== id);
  if (id === sessionId) newSession();
  else renderSessions(sessions);
  toast("Chat deleted.", "success");
  await loadSessions();
  return true;
}

/** Attach the handlers (once, from app.js). */
export function bindSessions() {
  $("#new-chat-btn").addEventListener("click", newSession);
  window.addEventListener("auth:logout", () => {
    generation += 1;
    sessions = [];
    sessionId = newId(); // the next user starts in a fresh conversation
  });
}
