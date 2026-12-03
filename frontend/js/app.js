// Entry point, loaded by index.html as a module: restore the session, then show the app or the
// login screen; switch views on the auth:login / auth:logout events.
import { bindAdmin, loadUsers } from "./admin.js";
import { bindAuthForms, logout, resetAuthForms, restoreSession, showLogin } from "./auth.js";
import { bindChat, resetConversation } from "./chat.js";
import { bindDocuments, loadDocuments } from "./documents.js";
import { bindSessions, loadSessions } from "./sessions.js";
import { $, $$, toast } from "./ui.js";

const ROLE_LABELS = { admin: "Admin", member: "Member" };
const LOGOUT_MESSAGES = {
  elsewhere: "You were logged out in another tab.",
  expired: "Your session has ended. Please log in again.",
};
// lists and the chat that hold one user's data; emptied whenever the user changes
const USER_DATA_LISTS = ["#session-list", "#job-list", "#document-list", "#user-list"];

/** Show the app for a logged-in user; admin-only controls are hidden for members. */
export function showApp(user) {
  const isAdmin = user.role === "admin";
  clearUserData();
  resetAuthForms();
  $("#user-name").textContent = user.full_name;
  $("#tenant-name").textContent = user.tenant?.name ?? "";
  $("#user-role").textContent = ROLE_LABELS[user.role] ?? user.role;
  document.body.classList.toggle("is-admin", isAdmin);
  for (const el of $$(".admin-only")) el.hidden = !isAdmin;
  $("#auth-view").hidden = true;
  $("#app-view").hidden = false;
  $("#chat-input").focus();
  loadSessions(); // each shows its own error toast
  loadDocuments();
  if (isAdmin) loadUsers();
}

/** Show the login screen; nothing from the previous user stays on the page. */
export function showAuth() {
  closeSidebar();
  clearUserData();
  $("#toasts").replaceChildren(); // they can name the previous user's files
  document.body.classList.remove("is-admin");
  for (const el of $$(".admin-only")) el.hidden = true;
  for (const id of ["#user-name", "#tenant-name", "#user-role"]) $(id).textContent = "";
  $("#app-view").hidden = true;
  $("#auth-view").hidden = false;
  showLogin();
}

function clearUserData() {
  for (const selector of USER_DATA_LISTS) $(selector).replaceChildren();
  resetConversation(); // also stops an answer that is still streaming
  $("#chat-title").textContent = "New chat";
  $("#chat-input").value = "";
}

// ---------- the sidebar on small screens ----------

function openSidebar() {
  $("#app-view").classList.add("sidebar-open");
  $("#sidebar-backdrop").hidden = false;
  $("#sidebar-close").focus();
}

function closeSidebar() {
  $("#app-view").classList.remove("sidebar-open");
  $("#sidebar-backdrop").hidden = true;
}

function bindShell() {
  const logoutButton = $("#logout-btn");
  logoutButton.addEventListener("click", async () => {
    logoutButton.disabled = true;
    try {
      await logout();
    } finally {
      logoutButton.disabled = false;
    }
  });
  $("#sidebar-open").addEventListener("click", openSidebar);
  $("#sidebar-close").addEventListener("click", closeSidebar);
  $("#sidebar-backdrop").addEventListener("click", closeSidebar);
  // on a phone, picking a chat or starting a new one goes back to the conversation
  $("#sidebar").addEventListener("click", (event) => {
    if (event.target.closest("#session-list .item-main, #new-chat-btn")) closeSidebar();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && $("#app-view").classList.contains("sidebar-open")) closeSidebar();
  });
}

// ---------- start ----------

/** Start the UI: attach handlers, restore the session (refresh cookie), show the right view. */
export async function boot() {
  bindChat();
  bindAuthForms();
  bindDocuments();
  bindSessions();
  bindAdmin();
  bindShell();
  window.addEventListener("auth:login", (event) => showApp(event.detail));
  window.addEventListener("auth:logout", (event) => {
    const wasInApp = !$("#app-view").hidden;
    showAuth();
    const reason = event.detail?.reason ?? "expired"; // no detail: api.js found the session had ended
    if (wasInApp && LOGOUT_MESSAGES[reason]) toast(LOGOUT_MESSAGES[reason], "warning");
  });

  let user = null;
  try {
    user = await restoreSession();
  } catch (err) {
    toast(err.message, "error"); // e.g. the gateway or auth is down; the login form is still usable
  }
  if (user) showApp(user);
  else showAuth();
}

boot();
