// The admin panel: the organization's users (add, change role, deactivate, reactivate) and clearing
// the answer cache. app.js shows it to admins only; the gateway enforces the same rule (I10), and the
// auth service keeps at least one active admin (its 409 message is shown as is).
import { apiFetch, apiJson } from "./api.js";
import { getCurrentUser, reloadCurrentUser } from "./auth.js";
import { $, el, formatDate, toast } from "./ui.js";

const ROLE_LABELS = { member: "Member", admin: "Admin" };

let users = []; // the last GET /api/users
let generation = 0; // bumped on logout: late answers from the previous session are dropped

const isAdmin = () => getCurrentUser()?.role === "admin";

// server messages are lower-case ("a tenant needs at least one active admin"); show them as sentences
function sentence(text) {
  const s = String(text ?? "").trim();
  return s.charAt(0).toUpperCase() + s.slice(1);
}

// ---------- users ----------

/** Fetch the organization's users and show them (admins only); resolves to the list. */
export async function loadUsers() {
  if (!isAdmin()) return [];
  const gen = generation;
  let list;
  try {
    list = await apiJson("/api/users");
  } catch (err) {
    if (gen === generation && err.status !== 401) toast(`Couldn't load the users: ${err.message}`, "error");
    return [];
  }
  if (gen !== generation) return [];
  users = list;
  renderUsers(list);
  return list;
}

/** Show the users: name and email, a role picker, and deactivate (or reactivate) buttons. */
export function renderUsers(list) {
  const me = getCurrentUser()?.id;
  $("#user-list").replaceChildren(...list.map((user) => userItem(user, user.id === me)));
}

function userItem(user, isMe) {
  const item = el("li", "item user-item");
  item.dataset.id = user.id;
  item.classList.toggle("inactive", !user.is_active);

  const main = el("span", "item-main");
  main.append(
    el("span", "item-title", isMe ? `${user.full_name} (you)` : user.full_name),
    el("span", "item-meta", user.email),
  );
  const lastLogin = user.last_login_at ? `last login ${formatDate(user.last_login_at)}` : "never logged in";
  main.title = `${user.full_name} <${user.email}>\nadded ${formatDate(user.created_at)} · ${lastLogin}`;
  item.append(main);

  if (user.is_active) {
    const select = el("select", "role-select");
    select.setAttribute("aria-label", `Role of ${user.full_name}`);
    for (const [value, label] of Object.entries(ROLE_LABELS)) {
      const option = el("option", null, label);
      option.value = value;
      option.selected = user.role === value;
      select.append(option);
    }
    select.addEventListener("change", () => {
      select.disabled = true;
      updateUser(user.id, { role: select.value }); // re-renders the list, success or not
    });
    item.append(select);
  } else {
    item.append(el("span", "badge badge-inactive", "inactive"));
  }

  const actions = el("span", "item-actions");
  const button = el("button", "icon-btn", user.is_active ? "⊘" : "↺");
  button.type = "button";
  if (user.is_active) {
    button.classList.add("danger");
    button.title = isMe ? "You can't deactivate your own account" : "Deactivate";
    button.disabled = isMe;
    button.setAttribute("aria-label", `Deactivate ${user.full_name}`);
    button.addEventListener("click", () => deactivateUser(user.id));
  } else {
    button.title = "Reactivate";
    button.setAttribute("aria-label", `Reactivate ${user.full_name}`);
    button.addEventListener("click", () => updateUser(user.id, { is_active: true }));
  }
  actions.append(button);
  item.append(actions);
  return item;
}

function setFormError(form, message) {
  const box = $(".form-error", form);
  box.textContent = message ? sentence(message) : "";
  box.hidden = !message;
}

/** Add a user from the "Add a user" form; resolves to the new user, or null (the error is shown in the form). */
export async function createUser(form) {
  const body = {
    email: form.elements.email.value.trim(),
    full_name: form.elements.full_name.value.trim(),
    password: form.elements.password.value,
    role: form.elements.role.value,
  };
  const button = $('button[type="submit"]', form);
  const gen = generation;
  setFormError(form, null);
  button.disabled = true;
  try {
    const user = await apiJson("/api/users", { method: "POST", body });
    if (gen !== generation) return null;
    form.reset();
    toast(`Added ${user.full_name} as ${ROLE_LABELS[user.role]?.toLowerCase() ?? user.role}.`, "success");
    await loadUsers();
    return user;
  } catch (err) {
    if (gen === generation && err.status !== 401) setFormError(form, err.message);
    return null;
  } finally {
    button.disabled = false;
  }
}

/**
 * Change a user's role or reactivate them ({role} or {is_active: true}); resolves to the updated user,
 * or null with the server's message in a toast (e.g. the last admin can't be demoted).
 */
export async function updateUser(id, patch) {
  const gen = generation;
  const before = users.find((u) => u.id === id);
  let updated;
  try {
    updated = await apiJson(`/api/users/${encodeURIComponent(id)}`, { method: "PATCH", body: patch });
  } catch (err) {
    if (gen !== generation) return null;
    if (err.status !== 401) toast(sentence(err.message), "error");
    renderUsers(users); // puts a role picker back to the role the user still has
    return null;
  }
  if (gen !== generation) return null;
  users = users.map((u) => (u.id === id ? updated : u));
  renderUsers(users);
  if (patch.role && patch.role !== before?.role) {
    toast(`${updated.full_name} is now ${ROLE_LABELS[updated.role]?.toLowerCase() ?? updated.role}.`, "success");
  } else if (patch.is_active && !before?.is_active) {
    toast(`${updated.full_name} can log in again.`, "success");
  }
  // you changed your own role: get a token with the new role and redraw (a member loses this panel)
  if (id === getCurrentUser()?.id && updated.role !== getCurrentUser().role) {
    try {
      await reloadCurrentUser();
    } catch {
      // the next request that gets a 401 or 403 sorts it out
    }
  }
  return updated;
}

/** Deactivate a user after asking: they are logged out everywhere and can't log in until reactivated. */
export async function deactivateUser(id) {
  const name = users.find((u) => u.id === id)?.full_name ?? "this user";
  const question = `Deactivate ${name}? They are logged out everywhere and can't log in until reactivated.`;
  if (!window.confirm(question)) return false;
  const gen = generation;
  try {
    await apiFetch(`/api/users/${encodeURIComponent(id)}`, { method: "DELETE" });
  } catch (err) {
    if (gen === generation && err.status !== 401) toast(sentence(err.message), "error");
    return false;
  }
  if (gen !== generation) return false;
  toast(`${name} was deactivated.`, "success");
  await loadUsers();
  return true;
}

// ---------- the answer cache ----------

/** Delete the organization's cached answers; shows (and resolves to) how many were deleted. */
export async function clearCache() {
  const button = $("#clear-cache-btn");
  const status = $("#cache-status");
  const gen = generation;
  button.disabled = true;
  try {
    const { deleted } = await apiJson("/api/cache", { method: "DELETE" });
    if (gen !== generation) return null;
    const text = `Cleared ${deleted} cached ${deleted === 1 ? "answer" : "answers"}.`;
    status.textContent = text;
    toast(text, "success");
    return deleted;
  } catch (err) {
    if (gen === generation && err.status !== 401) toast(`Couldn't clear the cache: ${err.message}`, "error");
    return null;
  } finally {
    button.disabled = false;
  }
}

// ---------- setup ----------

/** Attach the handlers (once, from app.js). */
export function bindAdmin() {
  const form = $("#create-user-form");
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    createUser(form);
  });
  form.addEventListener("input", () => {
    if (!$(".form-error", form).hidden) setFormError(form, null);
  });
  $("#clear-cache-btn").addEventListener("click", clearCache);
  window.addEventListener("auth:logout", () => {
    generation += 1;
    users = [];
    form.reset();
    setFormError(form, null);
    $("#cache-status").textContent = "";
  });
}
