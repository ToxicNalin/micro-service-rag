// Log in, register, log out and restore the session on page load, plus the two auth forms.
// The access token stays in api.js's memory; the refresh token is the httpOnly cookie, so a reload
// gets a new access token from /api/auth/refresh without the password.
//
// Events on window: "auth:login" (detail: the user) after a login or registration; "auth:logout"
// (detail.reason: "logout" | "elsewhere"; no detail when api.js finds the session has ended).
import { apiFetch, apiJson, refreshAccessToken, setAccessToken } from "./api.js";
import { $, $$ } from "./ui.js";

const BUSY_LABELS = { "login-form": "Logging in…", "register-form": "Creating your organization…" };

let currentUser = null; // the /api/auth/me user plus `tenant`: {id, email, full_name, role, ..., tenant: {id, name, slug}}

// One browser holds one refresh cookie, so every tab must follow a logout or a login as someone else.
const authChannel = "BroadcastChannel" in window ? new BroadcastChannel("docmind-auth") : null;

// covers every logout, including api.js finding that the session has ended
window.addEventListener("auth:logout", () => {
  currentUser = null;
});

authChannel?.addEventListener("message", ({ data }) => {
  if (!currentUser) return;
  if (data?.type === "logout" || (data?.type === "login" && data.userId !== currentUser.id)) {
    endSession("elsewhere");
  }
});

/** The logged-in user ({..., role, full_name, tenant: {name}}), or null. */
export function getCurrentUser() {
  return currentUser;
}

function endSession(reason) {
  setAccessToken(null);
  currentUser = null;
  window.dispatchEvent(new CustomEvent("auth:logout", { detail: { reason } }));
}

async function loadCurrentUser() {
  const me = await apiJson("/api/auth/me");
  currentUser = { ...me.user, tenant: me.tenant };
  return currentUser;
}

// Keep a new access token and load who it belongs to; announce the login to the other tabs.
async function startSession(tokens) {
  setAccessToken(tokens.access_token, tokens.expires_in);
  try {
    await loadCurrentUser();
  } catch (err) {
    setAccessToken(null);
    throw err;
  }
  authChannel?.postMessage({ type: "login", userId: currentUser.id });
  return currentUser;
}

/** Log in; resolves to the user. Rejects with ApiError (401 wrong credentials, 423 locked, 429, ...). */
export async function login(email, password) {
  const tokens = await apiJson("/api/auth/login", { method: "POST", body: { email, password } });
  return startSession(tokens);
}

/** Create an organization and its first admin, and log in as them; resolves to the user. */
export async function register(tenantName, fullName, email, password) {
  const tokens = await apiJson("/api/auth/register", {
    method: "POST",
    body: { tenant_name: tenantName, full_name: fullName, email, password },
  });
  return startSession(tokens);
}

/** Revoke the refresh token (the gateway clears the cookie), forget the access token, tell every tab. */
export async function logout() {
  try {
    await apiFetch("/api/auth/logout", { method: "POST" });
  } catch {
    // the gateway answers 204 even when auth is down; only an unreachable gateway lands here
  }
  authChannel?.postMessage({ type: "logout" });
  endSession("logout");
}

/**
 * After the user's own role changed: get a token that carries the new role, reload who they are and
 * fire auth:login, so the app redraws with the right controls. Resolves to the user.
 */
export async function reloadCurrentUser() {
  await refreshAccessToken();
  const user = await loadCurrentUser();
  window.dispatchEvent(new CustomEvent("auth:login", { detail: user }));
  return user;
}

/**
 * On page load: trade the refresh cookie for an access token, then load the user. Resolves to the
 * user, or null when there is no session (401). Other failures (offline, 503) reject with ApiError.
 */
export async function restoreSession() {
  try {
    await refreshAccessToken();
  } catch (err) {
    if (err?.status === 401) return null;
    throw err;
  }
  return loadCurrentUser();
}

// ---------- the forms ----------

/** Show the login form (and clear both forms' errors). */
export function showLogin() {
  switchForm($("#login-form"), $("#register-form"));
}

/** Show the registration form. */
export function showRegister() {
  switchForm($("#register-form"), $("#login-form"));
}

function switchForm(show, hide) {
  hide.hidden = true;
  show.hidden = false;
  for (const form of [show, hide]) setFormError(form, null);
  const first = $("input", show);
  if (first && !first.value) first.focus();
}

function setFormError(form, message) {
  const box = $(".form-error", form);
  box.textContent = message ? sentence(message) : "";
  box.hidden = !message;
}

// server messages are lower-case ("invalid email or password"); show them as sentences
function sentence(text) {
  const s = String(text).trim();
  return s.charAt(0).toUpperCase() + s.slice(1);
}

// Disable the form while `action` runs; show its error, if any, above the submit button.
async function submitWith(form, action) {
  const button = $('button[type="submit"]', form);
  const label = button.textContent;
  setFormError(form, null);
  button.disabled = true;
  button.textContent = BUSY_LABELS[form.id] ?? label;
  form.setAttribute("aria-busy", "true");
  try {
    const user = await action();
    form.reset();
    window.dispatchEvent(new CustomEvent("auth:login", { detail: user }));
  } catch (err) {
    setFormError(form, err?.message || "Something went wrong. Please try again.");
    const password = $('input[type="password"]', form);
    if (password) {
      password.value = "";
      password.focus();
    }
  } finally {
    button.disabled = false;
    button.textContent = label;
    form.removeAttribute("aria-busy");
  }
}

function value(form, name) {
  return form.elements[name].value;
}

/** Attach the form handlers (once, from app.js). */
export function bindAuthForms() {
  const loginForm = $("#login-form");
  const registerForm = $("#register-form");

  loginForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (loginForm.getAttribute("aria-busy")) return;
    const email = value(loginForm, "email").trim();
    submitWith(loginForm, () => login(email, value(loginForm, "password")));
  });

  registerForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (registerForm.getAttribute("aria-busy")) return;
    const tenantName = value(registerForm, "tenant_name").trim();
    const fullName = value(registerForm, "full_name").trim();
    const email = value(registerForm, "email").trim();
    if (tenantName.length < 2 || !fullName) {
      setFormError(registerForm, "Enter your organization's name (2 characters or more) and your name.");
      return;
    }
    submitWith(registerForm, () => register(tenantName, fullName, email, value(registerForm, "password")));
  });

  $("#show-register").addEventListener("click", showRegister);
  $("#show-login").addEventListener("click", showLogin);
  // a stale error message goes away as soon as the user edits the form
  for (const form of [loginForm, registerForm]) {
    form.addEventListener("input", () => {
      if (!$(".form-error", form).hidden) setFormError(form, null);
    });
  }
}

/** Clear both auth forms (used when the app view takes over). */
export function resetAuthForms() {
  for (const form of $$("#auth-view form")) {
    form.reset();
    setFormError(form, null);
  }
}
